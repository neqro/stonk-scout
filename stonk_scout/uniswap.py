"""Uniswap v3 (Base) havuz keşfi ve fiyat okuma — yalnızca salt okunur `eth_call`.

Adresler:
- Uniswap v3 Factory (Base) 0x33128a8fC17869897dcE68Ed026d694621f6FDfD
  (docs.uniswap.org/contracts/v3/reference/deployments/base-deployments)
- Base USDC: aerodrome.USDC_BASE (6 ondalık) — tek kaynak orası, buradan ithal edilir.

Fonksiyon seçicileri keccak256 ile hesaplandı (tests/test_uniswap.py saf-Python keccak ile yeniden doğrular).

Fiyat: Uniswap v3 havuzu da Slipstream gibi konsantre likiditelidir;
slot0().sqrtPriceX96 → aerodrome.price_from_sqrt ile token başına USD.
Derinlik: aerodrome.cl_virtual_usdc + depth_for_move (x·y=k yaklaşık, TVL ile sınırlı).

Fiyat etkisi: QuoterV2 (Base) 0x3d4e44Eb1374240CE5F1B871ab261CD16335B76a
(developers.uniswap.org Base Deployments sayfası, 2026-12-04 doğrulandı).
quoteExactInputSingle struct'ı **fee (uint24)** kullanır; Aerodrome Slipstream
quoter'ı tickSpacing (int24) kullanır — seçici ve encoding ayrıdır, karıştırma.
Quoter yalnızca eth_call ile simüle edilir (kontrat swap deneyip revert eder;
zincire hiçbir şey yazılmaz). Dönüş: (amountOut, sqrtPriceX96After,
initializedTicksCrossed, gasEstimate) — ilk kelime amountOut.

Havuz seçimi: aktif likiditesi (liquidity()) en yüksek kullanılabilir havuz;
likiditesi 0 olan veya TVL'si eşiğin altındaki havuzlar elenir.
Havuz yoksa/hepsi elenirse fiyat UYDURULMAZ: UniswapPriceSource None döner
→ NavGap.status = no_market_price (Aerodrome kaynağıyla aynı davranış).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from .aerodrome import (DEFAULT_MIN_TVL_USD, QUOTE_SIZES_USD, USDC_BASE, USDC_DECIMALS, PoolCandidate, PoolReading,
                        _impact, cl_virtual_usdc, depth_for_move, price_from_sqrt)
from .nav_gap import PriceQuote, PriceSource
from .rpc import BaseRpc, RpcError, dec_address, dec_uint, enc_address, enc_int, is_zero_address, to_signed, words
from .stocks_client import TokenizedStock

UNISWAP_V3_FACTORY = "0x33128a8fC17869897dcE68Ed026d694621f6FDfD"
QUOTER_V2 = "0x3d4e44Eb1374240CE5F1B871ab261CD16335B76a"  # Uniswap v3 QuoterV2 (Base)
FACTORY_LABEL = "uniswap-v3"
# Uniswap v3 standart ücret kademeleri (1e6 = %100): %0.01, %0.05, %0.3, %1
FEE_TIERS = (100, 500, 3000, 10000)

SEL = {
    "decimals()": "0x313ce567",
    "token0()": "0x0dfe1681",
    "token1()": "0xd21220a7",
    "slot0()": "0x3850c7bd",
    "liquidity()": "0x1a686502",
    "fee()": "0xddca3f43",
    "balanceOf(address)": "0x70a08231",
    "getPool(address,address,uint24)": "0x1698ee82",
    # DİKKAT: fee uint24 (Aerodrome Slipstream'de int24 tickSpacing — farklı seçici)
    "quoteExactInputSingle((address,address,uint256,uint24,uint160))": "0xc6a5026a",
}


class UniswapReader:
    def __init__(self, rpc: BaseRpc, usdc: str = USDC_BASE, factory: str = UNISWAP_V3_FACTORY,
                 fee_tiers: tuple[int, ...] = FEE_TIERS, min_tvl_usd: float = DEFAULT_MIN_TVL_USD,
                 quoter: str = QUOTER_V2):
        self.rpc = rpc
        self.usdc = usdc
        self.factory = factory
        self.fee_tiers = tuple(fee_tiers)
        self.min_tvl_usd = min_tvl_usd
        self.quoter = quoter
        self._decimals: dict[str, int] = {}

    # --- keşif --------------------------------------------------------------
    def find_pools(self, token: str) -> list[PoolCandidate]:
        queries: list[tuple[PoolCandidate, str, str]] = []
        for fee in self.fee_tiers:
            data = SEL["getPool(address,address,uint24)"] + enc_address(token) + enc_address(self.usdc) + enc_int(fee)
            queries.append((PoolCandidate(FACTORY_LABEL, self.factory, "cl", str(fee), ""), self.factory, data))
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
        calls = [(p, SEL["token0()"]), (p, SEL["token1()"]), (self.usdc, bal(p)), (token, bal(p)),
                 (p, SEL["slot0()"]), (p, SEL["liquidity()"]), (p, SEL["fee()"])]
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
        reading = PoolReading(pool=p, factory=cand.factory, factory_address=cand.factory_address, kind=cand.kind,
                              param=cand.param, price_usd=price, usdc_balance=usdc_bal, token_balance=tok_bal,
                              tvl_usd=tvl, depth_1pct_usd=depth, active_liquidity=liq, sqrt_price_x96=sqrtp,
                              tick=tick, fee_pips=fee, usdc_is_token0=usdc_is_token0,
                              block=None if block == "latest" else int(block, 16))
        if liq == 0:
            reading.usable, reading.reject_reason = False, "aktif likidite 0 (fiyat aralık dışı/boş havuz)"
        if reading.usable and reading.tvl_usd < self.min_tvl_usd:
            reading.usable, reading.reject_reason = False, f"TVL {reading.tvl_usd:.2f} USD < eşik {self.min_tvl_usd:g}"
        return reading

    def scan(self, token: str, dec_stock_fallback: Optional[int] = 8, quote_best: bool = True) -> tuple[list[PoolReading], dict]:
        """Tüm ücret kademelerindeki USDC havuzlarını okur. Dönüş: (okumalar, meta{block, timestamp, errors})."""
        blk = self.rpc.latest_block()
        tag = hex(blk["number"])
        dec_stock = self.decimals(token, dec_stock_fallback)
        readings, errors = [], []
        for cand in self.find_pools(token):
            try:
                readings.append(self.read_pool(cand, token, dec_stock, block=tag))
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

        QuoterV2.quoteExactInputSingle((tokenIn, tokenOut, amountIn, fee, sqrtPriceLimitX96))
        eth_call ile simüle edilir. fee, havuzun ücret kademesidir (uint24; Aerodrome'daki
        tickSpacing ile karıştırma). Dönüş şekli Aerodrome ile birebir aynı:
        {"100": {"buy_price", "sell_price", "buy_impact_pct", "sell_impact_pct"}, "1000": {...}}"""
        mid = reading.price_usd
        if not mid:
            return {}
        sel = SEL["quoteExactInputSingle((address,address,uint256,uint24,uint160))"]
        fee = int(reading.param)
        calls, plan = [], []
        for usd in sizes:
            buy_in = int(usd * 10 ** USDC_DECIMALS)
            sell_in = int(usd / mid * 10 ** dec_stock)
            calls.append((self.quoter, sel + enc_address(self.usdc) + enc_address(token) + enc_int(buy_in) + enc_int(fee) + enc_int(0)))
            calls.append((self.quoter, sel + enc_address(token) + enc_address(self.usdc) + enc_int(sell_in) + enc_int(fee) + enc_int(0)))
            plan.append((usd, buy_in, sell_in))
        res = self.rpc.eth_call_many(calls, block)
        out: dict = {}
        for k, (usd, buy_in, sell_in) in enumerate(plan):
            b, sl = res[2 * k], res[2 * k + 1]
            # QuoterV2 dönüşü: (amountOut, sqrtPriceX96After, ticksCrossed, gasEstimate) — ilk kelime amountOut
            tok_out = dec_uint(b) / 10 ** dec_stock if isinstance(b, str) and len(b) >= 66 else None
            usdc_out = dec_uint(sl) / 10 ** USDC_DECIMALS if isinstance(sl, str) and len(sl) >= 66 else None
            out[f"{usd:g}"] = _impact(usd, mid, tok_out, usdc_out, sell_in / 10 ** dec_stock)
        return out

    @staticmethod
    def best(readings: list[PoolReading]) -> Optional[PoolReading]:
        """Kullanılabilir havuzlar arasından aktif likiditesi en yüksek olanı seçer
        (eşitlikte %1 derinlik, sonra TVL)."""
        usable = [r for r in readings if r.usable and r.price_usd]
        return max(usable, key=lambda r: (r.active_liquidity or 0, r.depth_1pct_usd, r.tvl_usd)) if usable else None


class UniswapPriceSource(PriceSource):
    """Uniswap v3 (Base) USDC havuzlarından token başına piyasa fiyatı — SALT OKUNUR.

    Base JSON-RPC'ye yalnızca eth_call / eth_getBlockByNumber gönderir (bkz. rpc.py).
    Factory'nin `getPool(token, USDC, fee)` çağrısıyla 4 ücret kademesi taranır,
    slot0 okunur, aktif likiditesi olan ve TVL eşiğini geçen havuzlar arasından
    likiditesi en yüksek olan seçilir. Havuz yoksa/hepsi boşsa None döner
    → NavGap.status = no_market_price.
    """

    name = "uniswap"

    def __init__(self, rpc_url: Optional[str] = None, rpc=None, min_tvl_usd: Optional[float] = None,
                 now_fn=None):
        from .rpc import DEFAULT_BASE_RPC

        self.rpc_url = rpc_url or DEFAULT_BASE_RPC
        self.rpc = rpc or BaseRpc(self.rpc_url)
        self.reader = UniswapReader(self.rpc, min_tvl_usd=DEFAULT_MIN_TVL_USD if min_tvl_usd is None else min_tvl_usd)
        self.last_note = ""
        self.last_readings: list = []

    def get_price(self, stock: TokenizedStock) -> Optional[PriceQuote]:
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
                self.last_note = "Uniswap v3'te bu token için USDC havuzu bulunamadı"
            else:
                why = "; ".join(f"{r.pool} (fee {r.param}): {r.reject_reason}" for r in readings)
                self.last_note = f"Uniswap v3 USDC havuzları kullanılamaz durumda: {why}"
            if meta["errors"]:
                self.last_note += " · RPC hataları: " + "; ".join(meta["errors"])
            return None
        as_of = datetime.fromtimestamp(meta["timestamp"], tz=timezone.utc)
        fee = f", ücret %{best.fee_pips / 1e4:g}" if best.fee_pips is not None else ""
        others = [r for r in readings if r is not best]
        details = {
            "pool": best.pool, "factory": best.factory, "factory_address": best.factory_address, "kind": best.kind,
            "param": best.param, "block": meta["block"], "rpc": self.rpc_url, "token_decimals": meta["decimals"],
            "selected": best.to_dict(), "alternatives": [r.to_dict() for r in others],
            "method": "slot0.sqrtPriceX96",
        }
        details["quotes"] = best.quotes
        q1k = best.quotes.get("1000") or {}
        impact = ""
        if q1k:
            f = lambda v: f"{v:+.2f}%" if v is not None else "n/a"
            impact = f" $1.000 alış etkisi {f(q1k.get('buy_impact_pct'))}, satış {f(q1k.get('sell_impact_pct'))};"
        return PriceQuote(
            price=float(best.price_usd), source=f"uniswap:{best.pool}", as_of=as_of,
            venue=f"Uniswap v3 {stock.symbol}/USDC (fee {best.param}{fee})",
            liquidity_usd=best.tvl_usd, depth_1pct_usd=best.depth_1pct_usd, details=details,
            note=(f"Uniswap v3 fee {best.param} havuzu {best.pool}; TVL ≈ ${best.tvl_usd:,.0f}, "
                  f"%1 derinlik ≈ ${best.depth_1pct_usd:,.0f};{impact} blok {meta['block']}. Havuz fiyatı spot orta fiyattır, "
                  f"işlem fiyatı (kayma/ücret) değildir."),
        )
