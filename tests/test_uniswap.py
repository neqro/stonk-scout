"""Uniswap v3 salt okunur fiyat kaynağı testleri. Ağ yok: FakeRpcTransport + kod içi fixture'lar."""

import dataclasses
import math

import pytest

from conftest import NOW, FakeRpcTransport
from keccak_ref import sel
from stonk_scout import aerodrome as aero
from stonk_scout import uniswap as uni
from stonk_scout.nav_gap import compute_nav_gap
from stonk_scout.rpc import BaseRpc, RpcError, enc_address, enc_int
from stonk_scout.stocks_client import TokenizedStocksClient

USDC = aero.USDC_BASE
NVDA = "0xb20000000000000000000078ee7ce2fE4908108C"  # NVDAc (stocks fixture), 8 ondalık
POOL_A = "0x" + "aa" * 20
POOL_B = "0x" + "bb" * 20
ZERO = "0x" + "0" * 40
PRICE = 150.0  # token başına USD


def _stock(sym="NVDAc"):
    from conftest import FakeHttp, stocks_router
    http = FakeHttp({"https://api.coinbase.com/v1/tokenized-stocks": stocks_router})
    return TokenizedStocksClient(http=http).get(sym)


def _sqrtp(price: float, usdc_is_token0: bool, dec_stock: int = 8) -> int:
    usdc_per_stock_raw = price / 10 ** (dec_stock - aero.USDC_DECIMALS)
    p_raw = (1 / usdc_per_stock_raw) if usdc_is_token0 else usdc_per_stock_raw  # token1/token0
    return int(math.sqrt(p_raw) * 2 ** 96)


def _pool_calls(pool: str, token: str, usdc_is_token0: bool, price: float, liquidity: int, fee: int,
                usdc_bal_usd: float, dec_stock: int = 8) -> dict:
    t0, t1 = (USDC, token) if usdc_is_token0 else (token, USDC)
    slot0 = ("0x" + enc_int(_sqrtp(price, usdc_is_token0, dec_stock)) + enc_int(-12345)
             + enc_int(0) * 4 + enc_int(1))
    bal = lambda who: uni.SEL["balanceOf(address)"] + enc_address(who)
    return {
        f"{pool.lower()}:{uni.SEL['token0()']}": "0x" + enc_address(t0),
        f"{pool.lower()}:{uni.SEL['token1()']}": "0x" + enc_address(t1),
        f"{pool.lower()}:{uni.SEL['slot0()']}": slot0,
        f"{pool.lower()}:{uni.SEL['liquidity()']}": "0x" + enc_int(liquidity),
        f"{pool.lower()}:{uni.SEL['fee()']}": "0x" + enc_int(fee),
        f"{USDC.lower()}:{bal(pool)}": "0x" + enc_int(int(usdc_bal_usd * 10 ** aero.USDC_DECIMALS)),
        f"{token.lower()}:{bal(pool)}": "0x" + enc_int(int(usdc_bal_usd / price * 10 ** dec_stock)),
    }


def _factory_calls(token: str, pools_by_fee: dict) -> dict:
    out = {f"{token.lower()}:{uni.SEL['decimals()']}": "0x" + enc_int(8)}
    for fee in uni.FEE_TIERS:
        data = uni.SEL["getPool(address,address,uint24)"] + enc_address(token) + enc_address(USDC) + enc_int(fee)
        out[f"{uni.UNISWAP_V3_FACTORY.lower()}:{data}"] = "0x" + enc_address(pools_by_fee.get(fee, ZERO))
    return out


def _rpc(calls: dict) -> BaseRpc:
    t = FakeRpcTransport(overrides=calls)
    rpc = BaseRpc(url="fake://base", transport=t, retry_sleep=0)
    rpc.fake = t
    return rpc


def _two_pool_rpc() -> BaseRpc:
    calls = _factory_calls(NVDA, {500: POOL_A, 3000: POOL_B})
    calls.update(_pool_calls(POOL_A, NVDA, True, PRICE, liquidity=3 * 10 ** 18, fee=500, usdc_bal_usd=50_000))
    calls.update(_pool_calls(POOL_B, NVDA, True, PRICE, liquidity=1 * 10 ** 18, fee=3000, usdc_bal_usd=50_000))
    return _rpc(calls)


# --- seçiciler -------------------------------------------------------------------

@pytest.mark.parametrize("sig", sorted(uni.SEL))
def test_selectors_match_keccak(sig):
    assert uni.SEL[sig] == sel(sig)


# --- keşif -----------------------------------------------------------------------

def test_find_pools_discovers_fee_tiers():
    reader = uni.UniswapReader(_two_pool_rpc())
    found = reader.find_pools(NVDA)
    assert [(c.param, c.address) for c in found] == [("500", POOL_A), ("3000", POOL_B)]
    assert all(c.factory == "uniswap-v3" and c.kind == "cl" for c in found)


def test_no_pool_gives_no_market_price():
    src = uni.UniswapPriceSource(rpc=_rpc(_factory_calls(NVDA, {})))
    g = compute_nav_gap(_stock(), src, now=NOW)
    assert g.status == "no_market_price" and g.premium_pct is None
    assert "bulunamadı" in g.note


# --- fiyat matematiği --------------------------------------------------------------

def test_price_math_usdc_is_token0():
    src = uni.UniswapPriceSource(rpc=_two_pool_rpc())
    q = src.get_price(_stock())
    assert q is not None and not q.is_stub
    assert q.price == pytest.approx(PRICE, rel=1e-6)
    assert q.source == f"uniswap:{POOL_A}" and "Uniswap v3" in q.venue
    assert q.liquidity_usd == pytest.approx(100_000, rel=1e-6)  # 50k USDC + 50k token karşılığı
    assert q.details["method"] == "slot0.sqrtPriceX96"
    assert q.details["factory_address"] == uni.UNISWAP_V3_FACTORY


def test_price_math_stock_is_token0():
    # USDC'den küçük adresli sahte hisse token'ı → token0 = hisse, usdc_is_token0=False
    low_token = "0x" + "11" * 20
    calls = _factory_calls(low_token, {500: POOL_A})
    calls.update(_pool_calls(POOL_A, low_token, False, PRICE, liquidity=2 * 10 ** 18, fee=500, usdc_bal_usd=30_000))
    stock = dataclasses.replace(_stock(), contract_address=low_token)
    q = uni.UniswapPriceSource(rpc=_rpc(calls)).get_price(stock)
    assert q is not None and q.price == pytest.approx(PRICE, rel=1e-6)
    assert q.details["selected"]["usdc_is_token0"] is False


# --- havuz seçimi ------------------------------------------------------------------

def test_best_picks_highest_liquidity():
    calls = _factory_calls(NVDA, {500: POOL_A, 3000: POOL_B})
    # POOL_B'nin TVL'si daha yüksek ama aktif likiditesi düşük → likiditesi yüksek POOL_A seçilmeli
    calls.update(_pool_calls(POOL_A, NVDA, True, PRICE, liquidity=5 * 10 ** 18, fee=500, usdc_bal_usd=20_000))
    calls.update(_pool_calls(POOL_B, NVDA, True, PRICE, liquidity=1 * 10 ** 18, fee=3000, usdc_bal_usd=200_000))
    q = uni.UniswapPriceSource(rpc=_rpc(calls)).get_price(_stock())
    assert q is not None and q.source == f"uniswap:{POOL_A}"


def test_zero_liquidity_pool_rejected():
    calls = _factory_calls(NVDA, {500: POOL_A})
    calls.update(_pool_calls(POOL_A, NVDA, True, PRICE, liquidity=0, fee=500, usdc_bal_usd=50_000))
    src = uni.UniswapPriceSource(rpc=_rpc(calls))
    assert src.get_price(_stock()) is None and "kullanılamaz" in src.last_note
    assert src.last_readings and src.last_readings[0].reject_reason.startswith("aktif likidite 0")


def test_min_tvl_filters_everything():
    src = uni.UniswapPriceSource(rpc=_two_pool_rpc(), min_tvl_usd=1e12)
    assert src.get_price(_stock()) is None and "kullanılamaz" in src.last_note


# --- hata davranışı / salt okunurluk -------------------------------------------------

def test_rpc_down_gives_no_market_price():
    def boom(payload):
        raise RpcError("bağlantı reddedildi")
    g = compute_nav_gap(_stock(), uni.UniswapPriceSource(rpc=BaseRpc(transport=boom)), now=NOW)
    assert g.status == "no_market_price" and "RPC" in g.note


def test_truncated_http_response_gives_no_market_price():
    # Canlıda görüldü: public RPC'nin chunked yanıtı kesilince http.client.IncompleteRead
    # fırlıyor; bu RpcError'a çevrilmeli, ham istisna olarak patlamamalı.
    import http.client

    def truncated(payload):
        raise http.client.IncompleteRead(b"partial")
    g = compute_nav_gap(_stock(), uni.UniswapPriceSource(rpc=BaseRpc(transport=truncated)), now=NOW)
    assert g.status == "no_market_price" and "RPC" in g.note


def test_eth_call_sends_only_to_and_data():
    rpc = _two_pool_rpc()
    uni.UniswapPriceSource(rpc=rpc).get_price(_stock())
    calls = [p for p in rpc.fake.log if p["method"] == "eth_call"]
    assert calls and all(set(p["params"][0]) == {"to", "data"} for p in calls)
    assert {p["method"] for p in rpc.fake.log} <= {"eth_call", "eth_getBlockByNumber"}


def test_gap_ok_end_to_end():
    stock = _stock()
    g = compute_nav_gap(stock, uni.UniswapPriceSource(rpc=_two_pool_rpc()), now=NOW)
    assert g.status == "ok" and g.market_source == f"uniswap:{POOL_A}"
    assert g.market_price == pytest.approx(PRICE, rel=1e-6)
    if stock.nav_price:
        assert g.premium_pct == pytest.approx((PRICE - stock.nav_price) / stock.nav_price * 100, rel=1e-6)


# --- QuoterV2 fiyat etkisi ---------------------------------------------------------

QSEL = "quoteExactInputSingle((address,address,uint256,uint24,uint160))"


def _quoter_calls(token: str, fee: int, price: float, buy_prices: dict, sell_prices: dict,
                  dec_stock: int = 8) -> dict:
    """QuoterV2 dönüşü: (amountOut, sqrtPriceX96After, ticksCrossed, gasEstimate) — 4 kelime."""
    out = {}
    for usd, bp in buy_prices.items():
        buy_in = int(usd * 10 ** aero.USDC_DECIMALS)
        data = uni.SEL[QSEL] + enc_address(USDC) + enc_address(token) + enc_int(buy_in) + enc_int(fee) + enc_int(0)
        tok_out = int(usd / bp * 10 ** dec_stock)
        out[f"{uni.QUOTER_V2.lower()}:{data}"] = "0x" + enc_int(tok_out) + enc_int(0) * 3
    for usd, sp in sell_prices.items():
        sell_in = int(usd / price * 10 ** dec_stock)
        data = uni.SEL[QSEL] + enc_address(token) + enc_address(USDC) + enc_int(sell_in) + enc_int(fee) + enc_int(0)
        usdc_out = int(sell_in / 10 ** dec_stock * sp * 10 ** aero.USDC_DECIMALS)
        out[f"{uni.QUOTER_V2.lower()}:{data}"] = "0x" + enc_int(usdc_out) + enc_int(0) * 3
    return out


def _quoted_rpc() -> BaseRpc:
    calls = _factory_calls(NVDA, {500: POOL_A, 3000: POOL_B})
    calls.update(_pool_calls(POOL_A, NVDA, True, PRICE, liquidity=3 * 10 ** 18, fee=500, usdc_bal_usd=50_000))
    calls.update(_pool_calls(POOL_B, NVDA, True, PRICE, liquidity=1 * 10 ** 18, fee=3000, usdc_bal_usd=50_000))
    # En iyi havuz POOL_A (fee 500): $100 → ±%0.2, $1000 → ±%1.0 etki
    calls.update(_quoter_calls(NVDA, 500, PRICE,
                               buy_prices={100.0: 150.3, 1000.0: 151.5},
                               sell_prices={100.0: 149.7, 1000.0: 148.5}))
    return _rpc(calls)


def test_quoter_selector_is_uint24_fee_not_tick_spacing():
    # Uniswap v3 QuoterV2 fee (uint24) kullanır; Aerodrome Slipstream tickSpacing (int24) — seçiciler farklı olmalı
    assert uni.SEL[QSEL] == sel(QSEL) == "0xc6a5026a"
    assert uni.SEL[QSEL] != aero.SEL["quoteExactInputSingle((address,address,uint256,int24,uint160))"]


def test_quoter_impact_math_and_shape():
    q = uni.UniswapPriceSource(rpc=_quoted_rpc()).get_price(_stock())
    assert q is not None
    quotes = q.details["quotes"]  # cmd_gap etki sütunu bu şekli okur (Aerodrome ile aynı)
    assert quotes["100"]["buy_impact_pct"] == pytest.approx(0.2, abs=0.01)
    assert quotes["100"]["sell_impact_pct"] == pytest.approx(-0.2, abs=0.01)
    assert quotes["1000"]["buy_impact_pct"] == pytest.approx(1.0, abs=0.01)
    assert quotes["1000"]["sell_impact_pct"] == pytest.approx(-1.0, abs=0.01)
    assert quotes["1000"]["buy_price"] == pytest.approx(151.5, rel=1e-6)
    assert "$1.000 alış etkisi" in q.note


def test_quoter_calldata_carries_pool_fee():
    rpc = _quoted_rpc()
    uni.UniswapPriceSource(rpc=rpc).get_price(_stock())
    qcalls = [p["params"][0] for p in rpc.fake.log
              if p["method"] == "eth_call" and p["params"][0]["to"].lower() == uni.QUOTER_V2.lower()]
    assert len(qcalls) == 4  # 2 boyut × alış/satış
    for c in qcalls:
        assert c["data"].startswith(uni.SEL[QSEL])
        assert enc_int(500) in c["data"]  # fee (uint24) kelimesi calldata'da


def test_quoter_revert_keeps_spot_price():
    # Quoter kaydı yok → revert; spot fiyat yine de dönmeli, etkiler None olmalı
    q = uni.UniswapPriceSource(rpc=_two_pool_rpc()).get_price(_stock())
    assert q is not None and q.price == pytest.approx(PRICE, rel=1e-6)
    assert q.details["quotes"]["1000"]["buy_impact_pct"] is None


# --- çapraz venue --------------------------------------------------------------------

def test_cross_venue_divergence():
    from stonk_scout.nav_gap import CrossVenuePriceSource, StubPriceSource
    src = CrossVenuePriceSource({
        "aerodrome": StubPriceSource({"NVDAc": 150.0}),
        "uniswap": StubPriceSource({"NVDAc": 153.0}),
    })
    q = src.get_price(_stock())
    assert q is not None and q.price == 150.0  # birincil: ilk kaynak
    assert q.details["primary_venue"] == "aerodrome"
    assert set(q.details["venues"]) == {"aerodrome", "uniswap"}
    assert q.details["divergence_pct"] == pytest.approx(2.0)
    assert "sapma" in q.note


def test_cross_venue_falls_back_to_second():
    from stonk_scout.nav_gap import CrossVenuePriceSource, StubPriceSource
    src = CrossVenuePriceSource({
        "aerodrome": StubPriceSource({}),
        "uniswap": StubPriceSource({"NVDAc": 151.0}),
    })
    q = src.get_price(_stock())
    assert q is not None and q.price == 151.0 and q.details["primary_venue"] == "uniswap"
    assert "divergence_pct" not in q.details


def test_cross_venue_none_when_all_missing():
    from stonk_scout.nav_gap import CrossVenuePriceSource, StubPriceSource
    src = CrossVenuePriceSource({"aerodrome": StubPriceSource({}), "uniswap": StubPriceSource({})})
    assert src.get_price(_stock()) is None and "Hiçbir venue" in src.last_note


# --- CLI seçimi ------------------------------------------------------------------------

def test_cli_price_source_choices(monkeypatch):
    from stonk_scout import cli
    from stonk_scout.nav_gap import CrossVenuePriceSource
    fake = _quoted_rpc()
    monkeypatch.setattr(cli, "_rpc", lambda url: fake)
    parser = cli.build_parser()
    for choice, expect in [("uniswap", uni.UniswapPriceSource), ("cross", CrossVenuePriceSource)]:
        args = parser.parse_args(["gap", "NVDAc", "--price-source", choice])
        assert isinstance(cli._price_source(args, fd=None, symbol="NVDAc"), expect)
    args = parser.parse_args(["gap", "NVDAc"])  # varsayılan aerodrome bozulmadı
    assert args.price_source == "aerodrome"
    from stonk_scout.nav_gap import AerodromePriceSource
    assert isinstance(cli._price_source(args, fd=None, symbol="NVDAc"), AerodromePriceSource)
