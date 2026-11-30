"""Coinbase Tokenized Stocks API istemcisi (anahtarsız, salt okunur).

Kaynak: https://api.coinbase.com/v1/tokenized-stocks
Dokümantasyon: https://docs.base.org/sdks/tokenized-stocks/overview

2026-11-23 tarihinde curl ile doğrulanan liste kaydı alanları:
    contract_address, symbol, name, decimals, icon_url, total_supply, isin,
    multiplier, nav_price, nav_price_updated_at, description, first_mint_date, adgm_isin
Sayfalama: yanıt `{"tokens": [...], "next_page_token": "..."}`; `page_token` ile devam,
`page_size` (ör. 1000) ile tek seferde alınabilir. O gün toplam 415 kayıt vardı
(varsayılan sayfa 100 kayıt döndürür).

NAV / Chainlink referansı: `nav_price` alanı. Base dokümanına göre bu, token'ın Base
üzerindeki Chainlink fiyat beslemesinden okunan, beslemenin ondalıklarına göre
ayarlanmış "total-return" NAV/referans değeridir; canlı alış/satış fiyatı DEĞİLDİR.
`nav_price_updated_at` beslemenin `updatedAt` zamanıdır. Besleme 24/5 çalışır, hafta
sonu son kapanışı tutar, kurumsal işlem sırasında donar. Bazı token'larda `nav_price` yoktur.

Kurumsal işlemler: API'de listeleme ucu YOK; yalnızca `/corporate-actions/{uuid}` var.
UUID, token kontratının zincir üstü `Announcement` olayındaki `uri`'nin son parçasıdır
(bunu okumak için ileride salt okunur RPC log okuması gerekecek).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Optional

from .http import HttpClient, HttpError, TTLCache

BASE_URL = "https://api.coinbase.com/v1/tokenized-stocks"
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def parse_ts(value: Any) -> Optional[datetime]:
    """ISO-8601 ('2026-11-09T21:52:18Z') zaman damgasını UTC datetime'a çevirir."""
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _float(v: Any) -> Optional[float]:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


@dataclass
class TokenizedStock:
    """Tek bir tokenize hisse kaydı."""

    contract_address: str
    symbol: str  # ör. "NVDAc" (büyük/küçük harf duyarlı)
    name: str
    isin: Optional[str]
    multiplier: float  # token başına dayanak hisse oranı (1.0 = ayar yok)
    total_supply: Optional[float]
    decimals: Optional[int] = None
    nav_price: Optional[float] = None  # Chainlink tabanlı NAV/referans değeri (USD)
    nav_price_updated_at: Optional[datetime] = None
    adgm_isin: Optional[str] = None
    first_mint_date: Optional[datetime] = None
    icon_url: Optional[str] = None
    description: Optional[str] = field(default=None, repr=False)

    @property
    def underlying_ticker(self) -> str:
        """'NVDAc' → 'NVDA', 'BRK.Bc' → 'BRK.B' (sondaki küçük 'c' atılır)."""
        return self.symbol[:-1] if self.symbol.endswith("c") else self.symbol

    @classmethod
    def from_api(cls, d: dict) -> "TokenizedStock":
        return cls(
            contract_address=d["contract_address"],
            symbol=d["symbol"],
            name=d.get("name", ""),
            isin=d.get("isin"),
            multiplier=_float(d.get("multiplier")) or 1.0,
            total_supply=_float(d.get("total_supply")),
            decimals=d.get("decimals"),
            nav_price=_float(d.get("nav_price")),
            nav_price_updated_at=parse_ts(d.get("nav_price_updated_at")),
            adgm_isin=d.get("adgm_isin"),
            first_mint_date=parse_ts(d.get("first_mint_date")),
            icon_url=d.get("icon_url"),
            description=d.get("description"),
        )

    def to_dict(self, include_description: bool = False) -> dict:
        out = asdict(self)
        for k in ("nav_price_updated_at", "first_mint_date"):
            out[k] = out[k].isoformat() if out[k] else None
        if not include_description:
            out.pop("description", None)
        out["underlying_ticker"] = self.underlying_ticker
        return out


@dataclass
class TokenMetadata:
    """`/metadata/{ticker}` yanıtı (contractURI tarzı)."""

    contract_address: str
    symbol: str
    name: str
    image: Optional[str] = None
    prospectus_url: Optional[str] = None
    adgm_isin: Optional[str] = None
    description: Optional[str] = field(default=None, repr=False)

    @classmethod
    def from_api(cls, d: dict) -> "TokenMetadata":
        return cls(
            contract_address=d.get("contract_address", ""),
            symbol=d.get("symbol", ""),
            name=d.get("name", ""),
            image=d.get("image"),
            prospectus_url=d.get("prospectus_url"),
            adgm_isin=d.get("adgm_isin"),
            description=d.get("description"),
        )


@dataclass
class CorporateAction:
    """`/corporate-actions/{id}` yanıtı. applied_* alanları uygulanana kadar boştur."""

    id: str
    symbol: str
    contract_address: str
    description: str
    status: str
    uri: Optional[str] = None
    announced_at: Optional[datetime] = None
    applied_at: Optional[datetime] = None
    multiplier_before: Optional[float] = None
    multiplier_after: Optional[float] = None
    announcements: list = field(default_factory=list)

    @property
    def is_applied(self) -> bool:
        return self.status == "CORPORATE_ACTION_STATUS_APPLIED"

    @classmethod
    def from_api(cls, d: dict) -> "CorporateAction":
        return cls(
            id=d.get("id", ""),
            symbol=d.get("symbol", ""),
            contract_address=d.get("contract_address", ""),
            description=d.get("description", ""),
            status=d.get("status", "CORPORATE_ACTION_STATUS_UNSPECIFIED"),
            uri=d.get("uri"),
            announced_at=parse_ts(d.get("announced_at")),
            applied_at=parse_ts(d.get("applied_at")),
            multiplier_before=_float(d.get("multiplier_before")),
            multiplier_after=_float(d.get("multiplier_after")),
            announcements=list(d.get("announcements") or []),
        )


class StockNotFound(KeyError):
    pass


class TokenizedStocksClient:
    """Coinbase Tokenized Stocks API için önbellekli, salt okunur istemci."""

    def __init__(self, http: Optional[HttpClient] = None, base_url: str = BASE_URL, ttl_seconds: float = 300.0):
        self.http = http or HttpClient(cache=TTLCache(ttl_seconds=ttl_seconds))
        self.base_url = base_url.rstrip("/")
        self._stocks: Optional[list[TokenizedStock]] = None
        self._by_symbol: dict[str, TokenizedStock] = {}

    # --- liste ---------------------------------------------------------------
    def list_stocks(self, refresh: bool = False, page_size: int = 1000, max_pages: int = 20) -> list[TokenizedStock]:
        """Tüm kayıtları sayfalayarak getirir; sonuç nesne içinde önbelleklenir."""
        if self._stocks is not None and not refresh:
            return self._stocks
        stocks: list[TokenizedStock] = []
        token: Optional[str] = None
        for _ in range(max_pages):
            params: dict = {"page_size": page_size}
            if token:
                params["page_token"] = token
            data = self.http.get_json(self.base_url, params=params)
            stocks.extend(TokenizedStock.from_api(t) for t in data.get("tokens", []))
            token = data.get("next_page_token")
            if not token:
                break
        self._stocks = stocks
        self._by_symbol = {s.symbol: s for s in stocks}
        return stocks

    def get(self, symbol: str) -> TokenizedStock:
        """Sembolle (tam eşleşme, ör. 'NVDAc') veya kontrat adresiyle kayıt bulur."""
        self.list_stocks()
        if symbol in self._by_symbol:
            return self._by_symbol[symbol]
        low = symbol.lower()
        for s in self._stocks or []:
            if s.contract_address.lower() == low:
                return s
        raise StockNotFound(f"{symbol!r} listede yok (sembol büyük/küçük harf duyarlıdır, ör. 'NVDAc')")

    # --- tekil uçlar -------------------------------------------------------
    def metadata(self, ticker: str) -> TokenMetadata:
        return TokenMetadata.from_api(self.http.get_json(f"{self.base_url}/metadata/{ticker}"))

    def corporate_action(self, action_id: str) -> CorporateAction:
        if not UUID_RE.match(action_id):
            raise ValueError("corporate action id bir UUID olmalı (Announcement uri'sinin son parçası)")
        return CorporateAction.from_api(self.http.get_json(f"{self.base_url}/corporate-actions/{action_id}"))

    def total_supply(self, contract_address: str) -> Any:
        return self.http.get_json(f"{self.base_url}/total-supply/{contract_address}")

    def chains(self) -> Any:
        return self.http.get_json(f"{self.base_url}/chains")

    def prospectus_url(self, ticker: str) -> str:
        """Prospektüs PDF'ine 302 yönlendiren URL (indirme yapılmaz)."""
        return f"{self.base_url}/prospectus/{ticker}"


__all__ = [
    "TokenizedStock",
    "TokenMetadata",
    "CorporateAction",
    "TokenizedStocksClient",
    "StockNotFound",
    "HttpError",
    "parse_ts",
]
