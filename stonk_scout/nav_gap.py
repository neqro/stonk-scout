"""NAV referansı ile piyasa fiyatı arasındaki prim/iskonto hesabı.

    prim_% = (piyasa_fiyatı - NAV) / NAV * 100     (pozitif = prim, negatif = iskonto)

NAV: Coinbase API'deki `nav_price` (Chainlink "total-return" referansı) TOKEN BAŞINADIR
(2026-11-23 doğrulandı): Base dokümanına göre besleme "underlying price × multiplier"
yayınlar; API `nav_price` zincir üstü `latestRoundData()` ile birebir aynı; SNDKc
(8:1 split sonrası multiplier = 8) için nav 680.84 ≈ SNDK ~$85 × 8 ve Aerodrome havuz
fiyatı ~678.6. Bu yüzden multiplier İKİNCİ KEZ UYGULANMAZ; havuz fiyatı da token
başınadır, iki taraf aynı birimde karşılaştırılır.

Piyasa fiyatı: soyut `PriceSource`. Varsayılan kaynak `AerodromePriceSource`
(Base RPC'de salt okunur eth_call ile Aerodrome Slipstream/v2 USDC havuzları);
ayrıca `StubPriceSource` / `FixturePriceSource` ve FD tabanlı "dayanak × multiplier".
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from .stocks_client import TokenizedStock

# Besleme hafta sonu/tatilde son kapanışı tutar; Cuma kapanışından Pazartesi açılışına ~65 saat.
DEFAULT_MAX_NAV_AGE = timedelta(hours=72)


@dataclass
class PriceQuote:
    price: float  # USD, token başına
    source: str  # ör. "aerodrome:0xpool..." veya "stub"
    as_of: datetime
    venue: str = ""  # ör. "Aerodrome (Base)"
    is_stub: bool = False  # test/yer tutucu fiyatı mı?
    note: str = ""
    liquidity_usd: Optional[float] = None  # havuz TVL (USD)
    depth_1pct_usd: Optional[float] = None  # fiyatı %1 itmek için yaklaşık USDC
    details: Optional[dict] = None  # havuz adresi, fabrika, tick spacing, blok, alternatifler…


class PriceSource(ABC):
    name = "abstract"
    last_note: str = ""  # get_price None dönerse nedeni (ör. "havuz yok", "RPC hatası")

    @abstractmethod
    def get_price(self, stock: TokenizedStock) -> Optional[PriceQuote]:
        """Token başına piyasa fiyatı; bilinmiyorsa None."""


class StubPriceSource(PriceSource):
    """Sabit fiyat sözlüğü (sembol → fiyat). Dry-run ve testler için."""

    name = "stub"

    def __init__(self, prices: Optional[dict[str, float]] = None, as_of: Optional[datetime] = None):
        self.prices = prices or {}
        self.as_of = as_of

    def get_price(self, stock: TokenizedStock) -> Optional[PriceQuote]:
        p = self.prices.get(stock.symbol)
        if p is None:
            return None
        return PriceQuote(price=float(p), source="stub", as_of=self.as_of or datetime.now(timezone.utc),
                          venue="stub (gerçek piyasa fiyatı değil)", is_stub=True)


class FixturePriceSource(StubPriceSource):
    """JSON fixture: {"NVDAc": {"price": 136.5, "as_of": "...", "venue": "..."}}."""

    name = "fixture"

    def __init__(self, path: str | Path):
        self.data = json.loads(Path(path).read_text())
        super().__init__({k: v["price"] for k, v in self.data.items()})

    def get_price(self, stock: TokenizedStock) -> Optional[PriceQuote]:
        row = self.data.get(stock.symbol)
        if not row:
            return None
        as_of = datetime.fromisoformat(row.get("as_of", "1970-01-01T00:00:00+00:00").replace("Z", "+00:00"))
        return PriceQuote(price=float(row["price"]), source=f"fixture:{stock.symbol}", as_of=as_of,
                          venue=row.get("venue", "fixture"), is_stub=True)


class AerodromePriceSource(PriceSource):
    """Aerodrome (Base) USDC havuzlarından token başına piyasa fiyatı — SALT OKUNUR.

    Base JSON-RPC'ye yalnızca eth_call / eth_getBlockByNumber gönderir (bkz. rpc.py).
    Slipstream (3 CL fabrikası × tüm tick spacing'ler) ve v2 (volatile/stable) üzerinden
    `getPool(token, USDC, …)` ile havuzları bulur, slot0/getReserves okur, aktif likiditesi
    olan ve TVL eşiğini geçen havuzlar arasından %1 derinliği en yüksek olanı seçer.
    Havuz yoksa/hepsi boşsa None döner → NavGap.status = no_market_price.
    """

    name = "aerodrome"

    def __init__(self, rpc_url: Optional[str] = None, rpc=None, min_tvl_usd: Optional[float] = None,
                 now_fn=None):
        from .aerodrome import DEFAULT_MIN_TVL_USD, AerodromeReader
        from .rpc import DEFAULT_BASE_RPC, BaseRpc

        self.rpc_url = rpc_url or DEFAULT_BASE_RPC
        self.rpc = rpc or BaseRpc(self.rpc_url)
        self.reader = AerodromeReader(self.rpc, min_tvl_usd=DEFAULT_MIN_TVL_USD if min_tvl_usd is None else min_tvl_usd)
        self.last_note = ""
        self.last_readings: list = []

    def get_price(self, stock: TokenizedStock) -> Optional[PriceQuote]:
        from .rpc import RpcError

        self.last_note, self.last_readings = "", []
        try:
            readings, meta = self.reader.scan(stock.contract_address, dec_stock_fallback=stock.decimals or 8)
        except RpcError as e:
            self.last_note = f"Base RPC okunamadı ({e}); piyasa fiyatı yok"
            return None
        self.last_readings = readings
        best = self.reader.best(readings)
        if best is None:
            if not readings:
                self.last_note = "Aerodrome'da bu token için USDC havuzu bulunamadı"
            else:
                why = "; ".join(f"{r.pool} ({r.factory}/{r.param}): {r.reject_reason}" for r in readings)
                self.last_note = f"Aerodrome USDC havuzları kullanılamaz durumda: {why}"
            if meta["errors"]:
                self.last_note += " · RPC hataları: " + "; ".join(meta["errors"])
            return None
        as_of = datetime.fromtimestamp(meta["timestamp"], tz=timezone.utc)
        label = f"tick spacing {best.param}" if best.kind == "cl" else best.param
        fee = f", ücret %{best.fee_pips / 1e4:g}" if best.fee_pips is not None else ""
        others = [r for r in readings if r is not best]
        details = {
            "pool": best.pool, "factory": best.factory, "factory_address": best.factory_address, "kind": best.kind,
            "param": best.param, "block": meta["block"], "rpc": self.rpc_url, "token_decimals": meta["decimals"],
            "selected": best.to_dict(), "alternatives": [r.to_dict() for r in others],
            "method": "slot0.sqrtPriceX96" if best.kind == "cl" else "getReserves",
        }
        details["quotes"] = best.quotes
        q1k = best.quotes.get("1000") or {}
        impact = ""
        if q1k:
            f = lambda v: f"{v:+.2f}%" if v is not None else "n/a"
            impact = f" $1.000 alış etkisi {f(q1k.get('buy_impact_pct'))}, satış {f(q1k.get('sell_impact_pct'))};"
        return PriceQuote(
            price=float(best.price_usd), source=f"aerodrome:{best.pool}", as_of=as_of,
            venue=f"Aerodrome {'Slipstream' if best.kind == 'cl' else 'v2'} {stock.symbol}/USDC ({label}{fee})",
            liquidity_usd=best.tvl_usd, depth_1pct_usd=best.depth_1pct_usd, details=details,
            note=(f"Aerodrome {best.factory} {label} havuzu {best.pool}; TVL ≈ ${best.tvl_usd:,.0f}, "
                  f"%1 derinlik ≈ ${best.depth_1pct_usd:,.0f};{impact} blok {meta['block']}. Havuz fiyatı spot orta fiyattır, "
                  f"işlem fiyatı (kayma/ücret) değildir."),
        )


class CrossVenuePriceSource(PriceSource):
    """Çapraz venue: birden çok kaynağı aynı koşuda çalıştırır (ör. Aerodrome + Uniswap).

    Birincil fiyat, verilen sırada ilk fiyat dönen kaynağınkidir (varsayılan akışta
    Aerodrome birincildir; mevcut tek-venue davranışı bozulmaz). Tüm venue'lerin
    fiyatı/venue/likidite/etki bilgisi `details["venues"]` altında, iki venue de
    fiyat verdiyse aralarındaki sapma `details["divergence_pct"]` olarak taşınır:
    sapma_% = (ikinci_fiyat − birincil_fiyat) / birincil_fiyat × 100.
    Hiçbir venue fiyat vermezse None döner → no_market_price (nedenler last_note'da)."""

    name = "cross"

    def __init__(self, sources: dict[str, PriceSource]):
        if not sources:
            raise ValueError("CrossVenuePriceSource en az bir kaynak ister")
        self.sources = dict(sources)
        self.last_note = ""
        self.last_quotes: dict[str, PriceQuote] = {}

    def get_price(self, stock: TokenizedStock) -> Optional[PriceQuote]:
        self.last_note, self.last_quotes = "", {}
        venues: dict[str, dict] = {}
        missing: list[str] = []
        primary_name: Optional[str] = None
        primary: Optional[PriceQuote] = None
        for name, src in self.sources.items():
            q = src.get_price(stock)
            if q is None:
                missing.append(f"{name}: {getattr(src, 'last_note', '') or 'fiyat yok'}")
                continue
            self.last_quotes[name] = q
            det = q.details or {}
            venues[name] = {
                "price": q.price, "source": q.source, "venue": q.venue,
                "liquidity_usd": q.liquidity_usd, "depth_1pct_usd": q.depth_1pct_usd,
                "pool": det.get("pool"), "quotes": det.get("quotes") or {},
                "note": q.note,
            }
            if primary is None:
                primary_name, primary = name, q
        if primary is None:
            self.last_note = "Hiçbir venue fiyat vermedi — " + "; ".join(missing)
            return None
        details = dict(primary.details or {})
        details["venues"] = venues
        details["primary_venue"] = primary_name
        others = [v for n, v in venues.items() if n != primary_name]
        if others:
            details["divergence_pct"] = (others[0]["price"] - primary.price) / primary.price * 100.0
        note = primary.note
        if others:
            parts = "; ".join(f"{n} ${v['price']:,.4f}" for n, v in venues.items())
            note = (f"Çapraz venue: {parts}; sapma %{details['divergence_pct']:+.2f} "
                    f"(birincil: {primary_name}). " + note)
        return PriceQuote(
            price=primary.price, source=primary.source, as_of=primary.as_of, venue=primary.venue,
            is_stub=primary.is_stub, note=note, liquidity_usd=primary.liquidity_usd,
            depth_1pct_usd=primary.depth_1pct_usd, details=details,
        )


class UnderlyingImpliedPriceSource(PriceSource):
    """Çapraz kontrol: dayanak hisse fiyatı (FD /prices/snapshot) × shares_per_token.
    Bu bir HAVUZ fiyatı değildir; NAV'ın tazeliğini sınamak için referanstır. FD anahtarı ister."""

    name = "underlying_implied"

    def __init__(self, fd_client):
        self.fd = fd_client

    def get_price(self, stock: TokenizedStock) -> Optional[PriceQuote]:
        snap = self.fd.price_snapshot(stock.underlying_ticker)
        if not snap or snap.get("price") is None:
            return None
        ms = snap.get("time_milliseconds")
        as_of = datetime.fromtimestamp(ms / 1000, tz=timezone.utc) if ms else datetime.now(timezone.utc)
        return PriceQuote(price=float(snap["price"]) * stock.multiplier, source="financialdatasets:/prices/snapshot",
                          as_of=as_of, venue="dayanak hisse × multiplier (havuz fiyatı değil)",
                          note=f"{stock.underlying_ticker} {snap['price']} × {stock.multiplier}")


@dataclass
class NavGap:
    symbol: str
    nav_price: Optional[float]
    nav_updated_at: Optional[datetime]
    market_price: Optional[float]
    market_source: Optional[str]
    market_as_of: Optional[datetime]
    premium_pct: Optional[float]  # + prim, - iskonto
    nav_age_hours: Optional[float]
    nav_stale: bool
    market_is_stub: bool
    status: str  # ok | no_nav | no_market_price | invalid_nav
    note: str = ""
    market_venue: Optional[str] = None
    market_liquidity_usd: Optional[float] = None  # havuz TVL
    market_depth_1pct_usd: Optional[float] = None
    market_details: Optional[dict] = None

    def to_dict(self) -> dict:
        d = asdict(self)
        for k in ("nav_updated_at", "market_as_of"):
            d[k] = d[k].isoformat() if d[k] else None
        return d

    @property
    def label(self) -> str:
        if self.premium_pct is None:
            return "n/a"
        word = "prim" if self.premium_pct > 0 else "iskonto" if self.premium_pct < 0 else "parite"
        return f"{self.premium_pct:+.2f}% ({word})"


def premium_pct(market_price: float, nav: float) -> float:
    if nav <= 0:
        raise ValueError("NAV pozitif olmalı")
    return (market_price - nav) / nav * 100.0


def compute_nav_gap(stock: TokenizedStock, source: Optional[PriceSource], now: Optional[datetime] = None,
                    max_nav_age: timedelta = DEFAULT_MAX_NAV_AGE) -> NavGap:
    now = now or datetime.now(timezone.utc)
    nav = stock.nav_price
    nav_at = stock.nav_price_updated_at
    age_h = (now - nav_at).total_seconds() / 3600 if nav_at else None
    stale = age_h is None or age_h > max_nav_age.total_seconds() / 3600
    base = dict(symbol=stock.symbol, nav_price=nav, nav_updated_at=nav_at, nav_age_hours=age_h, nav_stale=stale)

    if nav is None:
        return NavGap(**base, market_price=None, market_source=None, market_as_of=None, premium_pct=None,
                      market_is_stub=False, status="no_nav", note="API bu token için nav_price vermiyor")
    if nav <= 0:
        return NavGap(**base, market_price=None, market_source=None, market_as_of=None, premium_pct=None,
                      market_is_stub=False, status="invalid_nav")
    quote = source.get_price(stock) if source else None
    if quote is None:
        return NavGap(**base, market_price=None, market_source=source.name if source else None, market_as_of=None,
                      premium_pct=None, market_is_stub=False, status="no_market_price",
                      note=(getattr(source, "last_note", "") if source else "") or "Piyasa fiyatı kaynağı yok")
    return NavGap(**base, market_price=quote.price, market_source=quote.source, market_as_of=quote.as_of,
                  premium_pct=premium_pct(quote.price, nav), market_is_stub=quote.is_stub, status="ok",
                  note=quote.note or ("STUB fiyat — gerçek piyasa verisi değil" if quote.is_stub else ""),
                  market_venue=quote.venue or None, market_liquidity_usd=quote.liquidity_usd,
                  market_depth_1pct_usd=quote.depth_1pct_usd, market_details=quote.details)
