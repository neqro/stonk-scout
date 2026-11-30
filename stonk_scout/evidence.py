"""Tarihli ve kaynaklı kanıt toplama.

- `EvidenceSource`: soyut arayüz. Her kaynak `Evidence` listesi döndürür;
  her kanıtın bir URL'si, kaynağı ve yayın zamanı (UTC) olmak ZORUNDADIR.
- `GoogleNewsRSSSource`: anahtarsız haber kaynağı (Google News RSS arama).
- `FinancialDatasetsClient`: https://api.financialdatasets.ai istemcisi.
    * `/tokenized-stocks` ücretsiz, anahtarsız (sembol → ticker + shares_per_token).
    * `/news`, `/prices/snapshot` X-API-KEY ister; anahtar yoksa ZARİFÇE atlanır
      (x402 ile ödeme yapılmaz — bu paket hiçbir şey imzalamaz/ödemez).
- `FinancialDatasetsNewsSource`: FD şirket haberlerini `EvidenceSource` olarak sunar.
"""

from __future__ import annotations

import logging
import os
import re
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional
from urllib.parse import quote_plus

from .http import HttpClient, HttpError, TTLCache

log = logging.getLogger(__name__)

FD_BASE_URL = "https://api.financialdatasets.ai"


@dataclass
class Evidence:
    """Tek bir kanıt parçası."""

    title: str
    url: str
    source: str  # yayıncı (ör. "Reuters")
    published_at: datetime  # UTC
    kind: str = "news"  # news | earnings | filing | corporate_action | insider | price
    provider: str = ""  # kanıtı getiren adaptör (ör. "google_news_rss")
    ticker: str = ""
    summary: str = ""
    raw: dict = field(default_factory=dict, repr=False)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["published_at"] = self.published_at.isoformat()
        d.pop("raw", None)
        return d


class EvidenceSource(ABC):
    """Kanıt kaynağı arayüzü."""

    name: str = "abstract"

    def available(self) -> bool:
        """Kaynak kullanılabilir mi (ör. API anahtarı var mı)? Değilse atlanır."""
        return True

    @abstractmethod
    def fetch(self, ticker: str, company_name: str = "", since: Optional[datetime] = None, limit: int = 20) -> list[Evidence]:
        ...


def collect_evidence(sources: list[EvidenceSource], ticker: str, company_name: str = "",
                     since: Optional[datetime] = None, limit_per_source: int = 20) -> tuple[list[Evidence], list[str]]:
    """Tüm kaynaklardan kanıt toplar. Hatalı/kullanılamayan kaynaklar atlanır ve uyarı olarak döner."""
    out: list[Evidence] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for src in sources:
        if not src.available():
            warnings.append(f"{src.name}: atlandı (anahtar/yapılandırma yok)")
            continue
        try:
            items = src.fetch(ticker, company_name, since=since, limit=limit_per_source)
        except HttpError as e:
            warnings.append(f"{src.name}: HTTP hata {e.status}")
            continue
        except Exception as e:  # kaynak hatası tüm notu düşürmesin
            warnings.append(f"{src.name}: {type(e).__name__}: {e}")
            continue
        for ev in items:
            key = ev.url or ev.title.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(ev)
    out.sort(key=lambda e: e.published_at, reverse=True)
    return out, warnings


# --- Google News RSS ----------------------------------------------------------

class GoogleNewsRSSSource(EvidenceSource):
    """Google News RSS arama beslemesi (anahtarsız).

    Not: Google'ın besleme koşulları kişisel/ticari olmayan kullanım içindir;
    ücretli x402 ürününde lisanslı bir kaynakla (ör. FD /news) değiştirilmesi önerilir.
    Bağlantılar news.google.com yönlendirme URL'leridir.
    """

    name = "google_news_rss"
    url = "https://news.google.com/rss/search"

    def __init__(self, http: Optional[HttpClient] = None, days: int = 7, lang: str = "en-US", country: str = "US"):
        self.http = http or HttpClient(cache=TTLCache(ttl_seconds=600))
        self.days = days
        self.lang = lang
        self.country = country

    def build_query(self, ticker: str, company_name: str) -> str:
        name = re.sub(r"\b(Inc|Corp|Corporation|Ltd|PLC|N\.V|S\.A|Holdings?|Group|Co)\b\.?,?", "", company_name).strip(" ,.")
        parts = [f'"{name}"'] if name else []
        parts.append(f"{ticker} stock")
        return " OR ".join(parts) + f" when:{self.days}d"

    def fetch(self, ticker: str, company_name: str = "", since: Optional[datetime] = None, limit: int = 20) -> list[Evidence]:
        q = self.build_query(ticker, company_name)
        params = {"q": q, "hl": self.lang, "gl": self.country, "ceid": f"{self.country}:{self.lang.split('-')[0]}"}
        xml_text = self.http.get_text(self.url, params=params)
        return self.parse(xml_text, ticker=ticker, since=since, limit=limit)

    def parse(self, xml_text: str, ticker: str = "", since: Optional[datetime] = None, limit: int = 20) -> list[Evidence]:
        root = ET.fromstring(xml_text)
        items: list[Evidence] = []
        for it in root.iter("item"):
            title = (it.findtext("title") or "").strip()
            link = (it.findtext("link") or "").strip()
            pub = it.findtext("pubDate")
            src_el = it.find("source")
            publisher = (src_el.text or "").strip() if src_el is not None else ""
            if not (title and link and pub):
                continue  # tarihsiz/kaynaksız kanıt kabul edilmez
            try:
                published = parsedate_to_datetime(pub).astimezone(timezone.utc)
            except (TypeError, ValueError):
                continue
            if since and published < since:
                continue
            # Google başlığa " - Yayıncı" ekler; temizle
            if publisher and title.endswith(" - " + publisher):
                title = title[: -len(" - " + publisher)]
            items.append(Evidence(title=title, url=link, source=publisher or "Google News", published_at=published,
                                  kind="news", provider=self.name, ticker=ticker,
                                  raw={"source_url": src_el.get("url") if src_el is not None else None}))
        items.sort(key=lambda e: e.published_at, reverse=True)
        return items[:limit]


# --- Financial Datasets -------------------------------------------------------

class FinancialDatasetsClient:
    """api.financialdatasets.ai istemcisi. Anahtar: FINANCIAL_DATASETS_API_KEY ortam değişkeni.

    Anahtar yoksa anahtarlı uçlar `None` döndürür (402/401 alınırsa da `None`);
    asla x402 ile ödeme denemez.
    """

    def __init__(self, api_key: Optional[str] = None, http: Optional[HttpClient] = None, base_url: str = FD_BASE_URL):
        self.api_key = api_key if api_key is not None else os.environ.get("FINANCIAL_DATASETS_API_KEY")
        self.http = http or HttpClient(cache=TTLCache(ttl_seconds=300))
        self.base_url = base_url.rstrip("/")

    @property
    def has_key(self) -> bool:
        return bool(self.api_key)

    def _keyed(self, path: str, params: dict) -> Optional[dict]:
        if not self.has_key:
            log.info("FD %s atlandı: API anahtarı yok", path)
            return None
        try:
            return self.http.get_json(f"{self.base_url}{path}", params=params, headers={"X-API-KEY": self.api_key})
        except HttpError as e:
            if e.status in (401, 402, 403):
                log.warning("FD %s yetkisiz/ödeme gerekli (%s); atlandı", path, e.status)
                return None
            raise

    def tokenized_stock(self, symbol: str) -> Optional[dict]:
        """Ücretsiz uç: {'ticker','symbol','address','shares_per_token','datasets',...}."""
        data = self.http.get_json(f"{self.base_url}/tokenized-stocks", params={"ticker": symbol})
        rows = data.get("tokenized_stocks") or []
        return rows[0] if rows else None

    def price_snapshot(self, ticker: str) -> Optional[dict]:
        data = self._keyed("/prices/snapshot", {"ticker": ticker})
        return (data or {}).get("snapshot") if data else None

    def company_news(self, ticker: str, limit: int = 10) -> Optional[list[dict]]:
        data = self._keyed("/news", {"ticker": ticker, "limit": limit})
        return (data or {}).get("news") if data else None


class FinancialDatasetsNewsSource(EvidenceSource):
    """FD /news'i kanıt kaynağı olarak sarar. Anahtar yoksa `available()` False döner."""

    name = "financial_datasets_news"

    def __init__(self, client: Optional[FinancialDatasetsClient] = None):
        self.client = client or FinancialDatasetsClient()

    def available(self) -> bool:
        return self.client.has_key

    def fetch(self, ticker: str, company_name: str = "", since: Optional[datetime] = None, limit: int = 20) -> list[Evidence]:
        rows = self.client.company_news(ticker, limit=limit) or []
        out = []
        for r in rows:
            d = r.get("date")
            try:
                published = datetime.fromisoformat(str(d).replace("Z", "+00:00"))
            except ValueError:
                continue
            if published.tzinfo is None:
                published = published.replace(tzinfo=timezone.utc)
            if since and published < since:
                continue
            if not r.get("url") or not r.get("title"):
                continue
            out.append(Evidence(title=r["title"], url=r["url"], source=r.get("source") or "Financial Datasets",
                                published_at=published, kind="news", provider=self.name, ticker=ticker, raw=r))
        return out


def default_sources(http: Optional[HttpClient] = None, fd_client: Optional[FinancialDatasetsClient] = None) -> list[EvidenceSource]:
    return [GoogleNewsRSSSource(http=http), FinancialDatasetsNewsSource(fd_client or FinancialDatasetsClient(http=http))]


def since_days(days: int, now: Optional[datetime] = None) -> datetime:
    return (now or datetime.now(timezone.utc)) - timedelta(days=days)
