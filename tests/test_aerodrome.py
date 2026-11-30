"""Aerodrome salt okunur fiyat kaynağı testleri. Ağ yok: kaydedilmiş RPC yanıtları (FakeRpcTransport)."""

import json
import math

import pytest

from conftest import NOW, FakeRpcTransport
from keccak_ref import keccak256, sel
from stonk_scout import aerodrome as aero
from stonk_scout import cli
from stonk_scout.nav_gap import AerodromePriceSource, compute_nav_gap
from stonk_scout.rpc import (BaseRpc, ReadOnlyViolation, RpcError, dec_address, dec_int_array, enc_address,
                             enc_bool, enc_int, to_signed)
from stonk_scout.stocks_client import TokenizedStocksClient

NVDA_POOL = "0x853f5f1b92b16714fe6cda67caad0856b83c7ab9"
TSLA_POOL = "0x469337fdcc5e8f38e2e4b670b04f57865d13a7bb"


# --- ABI / seçiciler ---------------------------------------------------------------

def test_keccak_reference():
    assert keccak256(b"").hex() == "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"


@pytest.mark.parametrize("sig", sorted(aero.SEL))
def test_selectors_match_keccak(sig):
    assert aero.SEL[sig] == sel(sig)


def test_abi_helpers():
    assert enc_address("0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913") == "0" * 24 + "833589fcd6edb6e08f4c7c32d4f71b54bda02913"
    assert enc_int(-1) == "f" * 64 and enc_int(10) == "0" * 63 + "a"
    assert enc_bool(True)[-1] == "1"
    assert to_signed(int("f" * 64, 16)) == -1
    arr = "0x" + enc_int(32) + enc_int(3) + enc_int(1) + enc_int(-10) + enc_int(2000)
    assert dec_int_array(arr) == [1, -10, 2000]
    assert dec_address("0x" + enc_address(aero.USDC_BASE)) == aero.USDC_BASE.lower()
    with pytest.raises(ValueError):
        enc_address("0x123")


# --- salt okunur RPC güvencesi --------------------------------------------------------

@pytest.mark.parametrize("method", ["eth_sendRawTransaction", "eth_sendTransaction", "eth_sign", "personal_sign",
                                    "eth_signTypedData_v4", "wallet_sendCalls"])
def test_rpc_rejects_write_methods(method):
    called = []
    rpc = BaseRpc(transport=lambda p: called.append(p))
    with pytest.raises(ReadOnlyViolation):
        rpc.request(method, [])
    assert called == []


def test_eth_call_sends_only_to_and_data(fake_rpc):
    AerodromePriceSource(rpc=fake_rpc).get_price(_stock("NVDAc"))
    calls = [p for p in fake_rpc.fake.log if p["method"] == "eth_call"]
    assert calls and all(set(p["params"][0]) == {"to", "data"} for p in calls)
    assert {p["method"] for p in fake_rpc.fake.log} <= {"eth_call", "eth_getBlockByNumber"}


def test_rpc_retries_rate_limit():
    state = {"n": 0}

    def transport(payload):
        state["n"] += 1
        if state["n"] == 1:
            return [{"jsonrpc": "2.0", "id": p["id"], "error": {"code": -32007, "message": "25/second"}} for p in payload]
        return [{"jsonrpc": "2.0", "id": p["id"], "result": "0x01"} for p in payload]

    rpc = BaseRpc(transport=transport, retry_sleep=0)
    assert rpc.eth_call_many([("0x" + "1" * 40, "0x")] * 3) == ["0x01"] * 3 and state["n"] == 2


def test_rpc_gives_up_after_retries():
    rpc = BaseRpc(transport=lambda p: {"error": {"code": -32007}}, retry_sleep=0, max_retries=1)
    with pytest.raises(RpcError):
        rpc.eth_call("0x" + "1" * 40, "0x")


# --- fiyat matematiği ----------------------------------------------------------------

@pytest.mark.parametrize("usdc_is_token0", [True, False])
def test_price_from_sqrt_roundtrip_decimals(usdc_is_token0):
    usd = 136.25  # token başına; B20 8 ondalık, USDC 6
    usdc_per_stock_raw = usd / 10 ** (8 - 6)
    p_raw = (1 / usdc_per_stock_raw) if usdc_is_token0 else usdc_per_stock_raw  # token1/token0
    sqrtp = int(math.sqrt(p_raw) * 2 ** 96)
    assert aero.price_from_sqrt(sqrtp, usdc_is_token0, 8) == pytest.approx(usd, rel=1e-9)


def test_price_from_reserves():
    # 13 625 USDC / 100 token → 136.25
    assert aero.price_from_reserves(13_625 * 10 ** 6, 100 * 10 ** 8, True, 8) == pytest.approx(136.25)
    assert aero.price_from_reserves(100 * 10 ** 8, 13_625 * 10 ** 6, False, 8) == pytest.approx(136.25)
    assert aero.price_from_reserves(0, 5, True, 8) is None


def test_depth_formula():
    assert aero.depth_for_move(10_000) == pytest.approx(10_000 * (math.sqrt(1.01) - 1))


def test_v2_analytic_quotes():
    r = aero.PoolReading(pool="0xp", factory="v2", factory_address=aero.V2_FACTORY, kind="v2", param="volatile",
                         price_usd=100.0, usdc_balance=100_000, token_balance=1000, tvl_usd=200_000,
                         depth_1pct_usd=0, reserves=(100_000 * 10 ** 6, 1000 * 10 ** 8), usdc_is_token0=True)
    q = aero.AerodromeReader(BaseRpc(transport=lambda p: [])).quote(r, "0xb2", 8)
    assert q["1000"]["buy_impact_pct"] == pytest.approx(1.0, abs=0.01)  # 1% havuz → ~%1 etki
    assert q["1000"]["sell_impact_pct"] < 0


# --- kaynak: kaydedilmiş canlı Base verisi --------------------------------------------

def _stock(sym, fake_http=None):
    from conftest import FakeHttp, load, stocks_router
    http = fake_http or FakeHttp({"https://api.coinbase.com/v1/tokenized-stocks": stocks_router})
    return TokenizedStocksClient(http=http).get(sym)


def test_nvdac_selects_deepest_live_pool(fake_rpc):
    src = AerodromePriceSource(rpc=fake_rpc)
    q = src.get_price(_stock("NVDAc"))
    assert q is not None and not q.is_stub
    assert q.source == f"aerodrome:{NVDA_POOL}"
    assert 100 < q.price < 200  # token başına USD (8/6 ondalık doğru ele alındı)
    d = q.details
    assert d["factory"] == "slipstream-gaugev3" and d["param"] == "10" and d["kind"] == "cl"
    assert d["factory_address"] == aero.CL_FACTORIES["slipstream-gaugev3"]
    assert q.liquidity_usd > 1000 and q.depth_1pct_usd > 0
    # boş/aralık dışı havuzlar elendi, gerekçesiyle raporlandı
    rejected = {a["pool"]: a["reject_reason"] for a in d["alternatives"]}
    assert len(rejected) == 3 and all(rejected.values())
    # quoter simülasyonu
    assert set(d["quotes"]) == {"100", "1000"}
    assert d["quotes"]["100"]["buy_price"] > q.price > d["quotes"]["100"]["sell_price"]


def test_tslac_gap_ok(fake_rpc):
    stock = _stock("TSLAc")
    g = compute_nav_gap(stock, AerodromePriceSource(rpc=fake_rpc), now=NOW)
    assert g.status == "ok" and g.market_source == f"aerodrome:{TSLA_POOL}"
    assert g.market_liquidity_usd is not None and g.market_details["pool"] == TSLA_POOL
    if stock.nav_price:
        assert g.premium_pct == pytest.approx((g.market_price - stock.nav_price) / stock.nav_price * 100)
    json.dumps(g.to_dict())


def test_no_pool_gives_no_market_price(fake_rpc):
    import dataclasses
    # APPc'nin fixture'da NAV'ı yok; havuz yolunu sınamak için NAV ekliyoruz (kayıtta havuzu yok)
    stock = dataclasses.replace(_stock("APPc"), nav_price=500.0, nav_price_updated_at=NOW)
    g = compute_nav_gap(stock, AerodromePriceSource(rpc=fake_rpc), now=NOW)
    assert g.status == "no_market_price" and g.premium_pct is None
    assert "bulunamadı" in g.note


def test_rpc_down_gives_no_market_price():
    def boom(payload):
        raise RpcError("bağlantı reddedildi")
    g = compute_nav_gap(_stock("NVDAc"), AerodromePriceSource(rpc=BaseRpc(transport=boom)), now=NOW)
    assert g.status == "no_market_price" and "RPC" in g.note


def test_min_tvl_filters_everything(fake_rpc):
    src = AerodromePriceSource(rpc=fake_rpc, min_tvl_usd=1e12)
    assert src.get_price(_stock("NVDAc")) is None and "kullanılamaz" in src.last_note


# --- CLI: varsayılan kaynak Aerodrome -------------------------------------------------

def test_cli_note_defaults_to_aerodrome(fake_http, fake_rpc, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_http", lambda no_cache: fake_http)
    monkeypatch.setattr(cli, "_rpc", lambda url: fake_rpc)
    assert cli.main(["note", "NVDAc", "--dry-run", "--format", "json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["nav_gap"]["status"] == "ok" and d["nav_gap"]["market_source"] == f"aerodrome:{NVDA_POOL}"
    assert d["nav_gap"]["market_is_stub"] is False
    assert f"https://basescan.org/address/{NVDA_POOL}" in d["sources"]


def test_cli_gap_table(fake_http, fake_rpc, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_http", lambda no_cache: fake_http)
    monkeypatch.setattr(cli, "_rpc", lambda url: fake_rpc)
    assert cli.main(["gap", "NVDAc", "TSLAc", "APPc"]) == 0
    out = capsys.readouterr().out
    assert NVDA_POOL in out and TSLA_POOL in out and "| APPc |" in out and "no_nav" in out


def test_cli_price_source_none(fake_http, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_http", lambda no_cache: fake_http)
    assert cli.main(["note", "NVDAc", "--dry-run", "--price-source", "none"]) == 0
    assert "no_market_price" in capsys.readouterr().out
