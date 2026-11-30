"""Aerodrome (Base) havuz keşfi ve fiyat okuma — yalnızca salt okunur `eth_call`.

Adresler (2026-11-23 doğrulandı):
- v2 PoolFactory 0x420DD381b31aEf6683db6B902084cB0FFECe40Da
  (github.com/aerodrome-finance/contracts README "Deployment")
- Slipstream (CL) PoolFactory'leri (github.com/aerodrome-finance/slipstream README):
    * Initial      0x5e7BB104d84c7CB9B682AaC2F3d509f5F406809A
    * Gauge Caps   0xaDe65c38CD4849aDBA595a4323a8C7DdfE89716a
    * Gauges V3    0xf8f2eB4940CFE7d13603DDDD87f123820Fc061Ef  ← B20 hisse havuzlarının hepsi burada bulundu
- Base USDC 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913 (6 ondalık)

Fonksiyon seçicileri keccak256 ile hesaplandı (tests/test_aerodrome.py saf-Python keccak ile yeniden doğrular).

Fiyat:
- CL: slot0().sqrtPriceX96 → P_raw = (sqrtPriceX96 / 2^96)^2 = token1_raw / token0_raw
- v2: getReserves() → P_raw = reserve1 / reserve0
- USD / token = (usdc_raw / stock_raw) × 10^(dec_stock − dec_usdc)   (B20 = 8, USDC = 6 → ×100)

Derinlik (`depth_1pct_usd`): fiyatı %1 yukarı itmek için gereken yaklaşık USDC miktarı.
x·y=k ile: ΔUSDC = R_usdc × (√1.01 − 1). CL'de R_usdc sanal rezervdir (L/√P veya L·√P);
tick geçişi hesaba katılmaz, bu yüzden havuzdaki gerçek TVL ile sınırlandırılır.
En derin havuz bu değere göre seçilir; aktif likiditesi 0 olan veya TVL'si eşiğin
altındaki havuzlar (boş/terk edilmiş) elenir.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, asdict, field
from typing import Optional

from .rpc import (BaseRpc, RpcError, dec_address, dec_int_array, dec_uint, enc_address, enc_bool, enc_int,
                  is_zero_address, to_signed, words)

USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
USDC_DECIMALS = 6
V2_FACTORY = "0x420DD381b31aEf6683db6B902084cB0FFECe40Da"
CL_FACTORIES = {
    "slipstream-initial": "0x5e7BB104d84c7CB9B682AaC2F3d509f5F406809A",
    "slipstream-gaugecaps": "0xaDe65c38CD4849aDBA595a4323a8C7DdfE89716a",
    "slipstream-gaugev3": "0xf8f2eB4940CFE7d13603DDDD87f123820Fc061Ef",
}
# Her CL fabrikasının kendi quoter'ı (aynı README). quoteExactInputSingle((tokenIn,tokenOut,amountIn,tickSpacing,sqrtPriceLimitX96))
# eth_call ile simüle edilir (kontrat içinde swap deneyip revert eder; zincire hiçbir şey yazılmaz).
CL_QUOTERS = {
    "slipstream-initial": "0x254cF9E1E6e233aa1AC962CB9B05b2cfeAaE15b0",  # QuoterV2
    "slipstream-gaugecaps": "0x3d4C22254F86f64B7eC90ab8F7aeC1FBFD271c6C",
    "slipstream-gaugev3": "0x514c8B5f54112481E28028F1166Bd78501089259",
}
QUOTE_SIZES_USD = (100.0, 1000.0)

# Fabrikaların tickSpacings() ile döndürdüğü birleşik liste (2026-11-23); canlıda yeniden okunur.
DEFAULT_TICK_SPACINGS = (1, 10, 50, 80, 100, 150, 200, 500, 2000)

SEL = {
    "decimals()": "0x313ce567",
    "token0()": "0x0dfe1681",
    "token1()": "0xd21220a7",
    "slot0()": "0x3850c7bd",
    "liquidity()": "0x1a686502",
    "fee()": "0xddca3f43",
    "getReserves()": "0x0902f1ac",
    "balanceOf(address)": "0x70a08231",
    "tickSpacings()": "0x9cbbbe86",
    "getPool(address,address,int24)": "0x28af8d0b",
    "getPool(address,address,bool)": "0x79bc57d5",
    "quoteExactInputSingle((address,address,uint256,int24,uint160))": "0x9e7defe6",
}

DEPTH_MOVE = 0.01
DEFAULT_MIN_TVL_USD = 100.0


@dataclass
class PoolCandidate:
    factory: str  # etiket, ör. "slipstream-gaugev3" | "v2"
    factory_address: str
    kind: str  # "cl" | "v2"
    param: str  # tick spacing (CL) veya "stable"/"volatile" (v2)
    address: str


@dataclass
class PoolReading:
    pool: str
    factory: str
    factory_address: str
    kind: str
    param: str
    price_usd: Optional[float]  # token başına USD
    usdc_balance: float
    token_balance: float
    tvl_usd: float
    depth_1pct_usd: float
    active_liquidity: Optional[int] = None  # CL: liquidity()
    sqrt_price_x96: Optional[int] = None
    tick: Optional[int] = None
    fee_pips: Optional[int] = None  # CL fee, 1e6 = %100
    reserves: Optional[tuple[int, int]] = None  # v2 (r0, r1)
    usdc_is_token0: bool = True
    block: Optional[int] = None
    usable: bool = True
    reject_reason: str = ""
    # Quoter/analitik simülasyon: {"100": {"buy_price":…, "sell_price":…, "buy_impact_pct":…, "sell_impact_pct":…}}
    quotes: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = asdict(self)
        if d["reserves"] is not None:
            d["reserves"] = [str(x) for x in d["reserves"]]
        for k in ("active_liquidity", "sqrt_price_x96"):
            if d[k] is not None:
                d[k] = str(d[k])  # JSON'da büyük tamsayı hassasiyeti kaybolmasın
        return d


def price_from_sqrt(sqrt_price_x96: int, usdc_is_token0: bool, dec_stock: int, dec_usdc: int = USDC_DECIMALS) -> float:
    p_raw = (sqrt_price_x96 / 2 ** 96) ** 2  # token1_raw / token0_raw
    if p_raw == 0:
        return 0.0
    usdc_per_stock_raw = (1 / p_raw) if usdc_is_token0 else p_raw
    return usdc_per_stock_raw * 10 ** (dec_stock - dec_usdc)


def price_from_reserves(r0: int, r1: int, usdc_is_token0: bool, dec_stock: int, dec_usdc: int = USDC_DECIMALS) -> Optional[float]:
    usdc_raw, stock_raw = (r0, r1) if usdc_is_token0 else (r1, r0)
    if stock_raw == 0 or usdc_raw == 0:
        return None
    return usdc_raw / stock_raw * 10 ** (dec_stock - dec_usdc)


def cl_virtual_usdc(liquidity: int, sqrt_price_x96: int, usdc_is_token0: bool, dec_usdc: int = USDC_DECIMALS) -> float:
    """Aktif tick'teki sanal USDC rezervi (insan birimi)."""
    if sqrt_price_x96 == 0:
        return 0.0
    s = sqrt_price_x96 / 2 ** 96
    raw = liquidity / s if usdc_is_token0 else liquidity * s
    return raw / 10 ** dec_usdc


def depth_for_move(usdc_reserve: float, move: float = DEPTH_MOVE) -> float:
    return usdc_reserve * (math.sqrt(1 + move) - 1)


def _impact(usd: float, mid: float, tok_out: Optional[float], usdc_out: Optional[float], sell_tok: float) -> dict:
    buy = usd / tok_out if tok_out else None
    sell = usdc_out / sell_tok if usdc_out is not None and sell_tok else None
    return {
        "buy_price": buy, "sell_price": sell,
        "buy_impact_pct": (buy / mid - 1) * 100 if buy else None,
        "sell_impact_pct": (sell / mid - 1) * 100 if sell is not None else None,
    }


class AerodromeReader:
    def __init__(self, rpc: BaseRpc, usdc: str = USDC_BASE, cl_factories: Optional[dict] = None,
                 v2_factory: Optional[str] = V2_FACTORY, min_tvl_usd: float = DEFAULT_MIN_TVL_USD,
                 discover_tick_spacings: bool = True):
        self.rpc = rpc
        self.usdc = usdc
        self.cl_factories = dict(CL_FACTORIES if cl_factories is None else cl_factories)
        self.v2_factory = v2_factory
        self.min_tvl_usd = min_tvl_usd
        self.discover_tick_spacings = discover_tick_spacings
        self._spacings: Optional[dict[str, tuple[int, ...]]] = None
        self._decimals: dict[str, int] = {}

    # --- keşif --------------------------------------------------------------
    def tick_spacings(self) -> dict[str, tuple[int, ...]]:
        if self._spacings is None:
            out: dict[str, tuple[int, ...]] = {}
            names = list(self.cl_factories)
            res = (self.rpc.eth_call_many([(self.cl_factories[n], SEL["tickSpacings()"]) for n in names])
                   if self.discover_tick_spacings and names else [None] * len(names))
            for n, r in zip(names, res):
                ts = dec_int_array(r) if isinstance(r, str) else []
                out[n] = tuple(sorted(set(ts))) or DEFAULT_TICK_SPACINGS
            self._spacings = out
        return self._spacings

    def find_pools(self, token: str) -> list[PoolCandidate]:
        queries: list[tuple[PoolCandidate, str, str]] = []
        for name, fac in self.cl_factories.items():
            for ts in self.tick_spacings()[name]:
                data = SEL["getPool(address,address,int24)"] + enc_address(token) + enc_address(self.usdc) + enc_int(ts)
                queries.append((PoolCandidate(name, fac, "cl", str(ts), ""), fac, data))
        if self.v2_factory:
            for stable in (False, True):
                data = SEL["getPool(address,address,bool)"] + enc_address(token) + enc_address(self.usdc) + enc_bool(stable)
                queries.append((PoolCandidate("v2", self.v2_factory, "v2", "stable" if stable else "volatile", ""),
                                self.v2_factory, data))
        res = self.rpc.eth_call_many([(to, d) for _, to, d in queries])
        found = []
        for (cand, _, _), r in zip(queries, res):
            if isinstance(r, str) and len(r) >= 66:
                addr = dec_address(r)
                if not is_zero_address(addr):
                    cand.address = addr
                    found.append(cand)
        return found

    def decimals(self, token: str, fallback: Optional[int] = None) -> int:
        key = token.lower()
        if key not in self._decimals:
            try:
                self._decimals[key] = dec_uint(self.rpc.eth_call(token, SEL["decimals()"]))
            except (RpcError, IndexError):
                if fallback is None:
                    raise
                self._decimals[key] = fallback
        return self._decimals[key]

    # --- okuma --------------------------------------------------------------
    def read_pool(self, cand: PoolCandidate, token: str, dec_stock: int, block: str = "latest") -> PoolReading:
        p = cand.address
        bal = lambda who: SEL["balanceOf(address)"] + enc_address(who)
        calls = [(p, SEL["token0()"]), (p, SEL["token1()"]), (self.usdc, bal(p)), (token, bal(p))]
        if cand.kind == "cl":
            calls += [(p, SEL["slot0()"]), (p, SEL["liquidity()"]), (p, SEL["fee()"])]
        else:
            calls += [(p, SEL["getReserves()"])]
        r = self.rpc.eth_call_many(calls, block)
        for x in r[:4]:
            if isinstance(x, Exception):
                raise x
        t0, t1 = dec_address(r[0]).lower(), dec_address(r[1]).lower()
        if {t0, t1} != {token.lower(), self.usdc.lower()}:
            raise RpcError(f"havuz {p} token çifti beklenmedik: {t0}/{t1}")
        usdc_is_token0 = t0 == self.usdc.lower()
        usdc_bal = dec_uint(r[2]) / 10 ** USDC_DECIMALS
        tok_bal = dec_uint(r[3]) / 10 ** dec_stock
        base = dict(pool=p, factory=cand.factory, factory_address=cand.factory_address, kind=cand.kind,
                    param=cand.param, usdc_balance=usdc_bal, token_balance=tok_bal, usdc_is_token0=usdc_is_token0,
                    block=None if block == "latest" else int(block, 16))
        if cand.kind == "cl":
            if isinstance(r[4], Exception) or isinstance(r[5], Exception):
                raise r[4] if isinstance(r[4], Exception) else r[5]
            w = words(r[4])
            sqrtp, tick = w[0], to_signed(w[1])
            liq = dec_uint(r[5])
            fee = dec_uint(r[6]) if isinstance(r[6], str) else None
            price = price_from_sqrt(sqrtp, usdc_is_token0, dec_stock) if sqrtp else None
            virt = cl_virtual_usdc(liq, sqrtp, usdc_is_token0)
            tvl = usdc_bal + tok_bal * (price or 0.0)
            depth = min(depth_for_move(virt), tvl)
            reading = PoolReading(**base, price_usd=price, tvl_usd=tvl, depth_1pct_usd=depth, active_liquidity=liq,
                                  sqrt_price_x96=sqrtp, tick=tick, fee_pips=fee)
            if liq == 0:
                reading.usable, reading.reject_reason = False, "aktif likidite 0 (fiyat aralık dışı/boş havuz)"
        else:
            if isinstance(r[4], Exception):
                raise r[4]
            w = words(r[4])
            r0, r1 = w[0], w[1]
            price = price_from_reserves(r0, r1, usdc_is_token0, dec_stock)
            usdc_res = (r0 if usdc_is_token0 else r1) / 10 ** USDC_DECIMALS
            tvl = usdc_bal + tok_bal * (price or 0.0)
            reading = PoolReading(**base, price_usd=price, tvl_usd=tvl, depth_1pct_usd=min(depth_for_move(usdc_res), tvl),
                                  reserves=(r0, r1))
            if price is None:
                reading.usable, reading.reject_reason = False, "rezerv 0"
        if reading.usable and reading.tvl_usd < self.min_tvl_usd:
            reading.usable, reading.reject_reason = False, f"TVL {reading.tvl_usd:.2f} USD < eşik {self.min_tvl_usd:g}"
        return reading

    def scan(self, token: str, dec_stock_fallback: Optional[int] = 8, quote_best: bool = True) -> tuple[list[PoolReading], dict]:
        """Tüm USDC havuzlarını okur. Dönüş: (okumalar, meta{block, timestamp, errors})."""
        blk = self.rpc.latest_block()
        tag = hex(blk["number"])
        dec_stock = self.decimals(token, dec_stock_fallback)
        readings, errors = [], []
        for cand in self.find_pools(token):
            try:
                rd = self.read_pool(cand, token, dec_stock, block=tag)
                readings.append(rd)
            except RpcError as e:
                errors.append(f"{cand.address}: {e}")
        best = self.best(readings)
        if quote_best and best is not None:
            try:
                best.quotes = self.quote(best, token, dec_stock, block=tag)
            except RpcError as e:
                errors.append(f"quoter {best.pool}: {e}")
        return readings, {"block": blk["number"], "timestamp": blk["timestamp"], "errors": errors,
                          "decimals": dec_stock}

    # --- fiyat etkisi -------------------------------------------------------
    def quote(self, reading: PoolReading, token: str, dec_stock: int, sizes=QUOTE_SIZES_USD,
              block: str = "latest") -> dict:
        """USD boyutlu alış (USDC→token) ve satış (token→USDC) için efektif fiyat + mid'e göre etki %.
        CL: fabrikanın quoter'ı (eth_call simülasyonu). v2: x·y=k analitik (ücret hariç)."""
        mid = reading.price_usd
        if not mid:
            return {}
        out: dict = {}
        if reading.kind == "cl":
            q = CL_QUOTERS.get(reading.factory)
            if not q:
                return {}
            sel = SEL["quoteExactInputSingle((address,address,uint256,int24,uint160))"]
            ts = int(reading.param)
            calls, plan = [], []
            for usd in sizes:
                buy_in = int(usd * 10 ** USDC_DECIMALS)
                sell_in = int(usd / mid * 10 ** dec_stock)
                calls.append((q, sel + enc_address(self.usdc) + enc_address(token) + enc_int(buy_in) + enc_int(ts) + enc_int(0)))
                calls.append((q, sel + enc_address(token) + enc_address(self.usdc) + enc_int(sell_in) + enc_int(ts) + enc_int(0)))
                plan.append((usd, buy_in, sell_in))
            res = self.rpc.eth_call_many(calls, block)
            for k, (usd, buy_in, sell_in) in enumerate(plan):
                b, sl = res[2 * k], res[2 * k + 1]
                tok_out = dec_uint(b) / 10 ** dec_stock if isinstance(b, str) and len(b) >= 66 else None
                usdc_out = dec_uint(sl) / 10 ** USDC_DECIMALS if isinstance(sl, str) and len(sl) >= 66 else None
                out[f"{usd:g}"] = _impact(usd, mid, tok_out, usdc_out, sell_in / 10 ** dec_stock)
            return out
        # v2 analitik
        r0, r1 = reading.reserves or (0, 0)
        ux, tx = ((r0, r1) if reading.usdc_is_token0 else (r1, r0))
        ux, tx = ux / 10 ** USDC_DECIMALS, tx / 10 ** dec_stock
        for usd in sizes:
            tok_out = tx - ux * tx / (ux + usd) if ux else None
            sell_tok = usd / mid
            usdc_out = ux - ux * tx / (tx + sell_tok) if tx else None
            out[f"{usd:g}"] = _impact(usd, mid, tok_out, usdc_out, sell_tok)
        return out

    @staticmethod
    def best(readings: list[PoolReading]) -> Optional[PoolReading]:
        usable = [r for r in readings if r.usable and r.price_usd]
        return max(usable, key=lambda r: (r.depth_1pct_usd, r.tvl_usd)) if usable else None
