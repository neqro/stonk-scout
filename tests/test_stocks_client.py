from datetime import datetime, timezone

import pytest

from stonk_scout.http import HttpError, TTLCache
from stonk_scout.stocks_client import StockNotFound, TokenizedStock, TokenizedStocksClient, parse_ts


def test_list_paginates_and_parses(fake_http):
    c = TokenizedStocksClient(http=fake_http)
    stocks = c.list_stocks()
    assert [s.symbol for s in stocks] == ["NVDAc", "APPc", "BRK.Bc", "TSLAc"]
    # ikinci sayfa page_token ile istendi
    assert fake_http.calls[1][1]["page_token"] == "PAGE2"
    nv = c.get("NVDAc")
    assert nv.contract_address.lower() == "0xb20000000000000000000078ee7ce2fe4908108c"
    assert nv.isin == "US67066G1040"
    assert nv.multiplier == pytest.approx(1.00053794, rel=1e-6)
    assert nv.nav_price == pytest.approx(136.04814633)
    assert nv.nav_price_updated_at.tzinfo is not None
    assert nv.total_supply > 0
    assert nv.underlying_ticker == "NVDA"


def test_list_is_cached_in_object(fake_http):
    c = TokenizedStocksClient(http=fake_http)
    c.list_stocks()
    n = len(fake_http.calls)
    c.list_stocks()
    c.get("TSLAc")
    assert len(fake_http.calls) == n


def test_missing_nav_is_none(fake_http):
    c = TokenizedStocksClient(http=fake_http)
    assert c.get("APPc").nav_price is None
    assert c.get("BRK.Bc").underlying_ticker == "BRK.B"


def test_get_by_address_and_case_sensitive(fake_http):
    c = TokenizedStocksClient(http=fake_http)
    assert c.get("0XB20000000000000000000078EE7CE2FE4908108C".lower()).symbol == "NVDAc"
    with pytest.raises(StockNotFound):
        c.get("NVDAC")  # sembol büyük/küçük harf duyarlı


def test_metadata(fake_http):
    md = TokenizedStocksClient(http=fake_http).metadata("NVDAc")
    assert md.symbol == "NVDAc"
    assert md.prospectus_url.endswith("/prospectus/NVDAc.pdf")


def test_metadata_unknown_raises(fake_http):
    with pytest.raises(HttpError):
        TokenizedStocksClient(http=fake_http).metadata("NVDA")


def test_corporate_action(fake_http):
    c = TokenizedStocksClient(http=fake_http)
    ca = c.corporate_action("e82812a6-0b24-41c4-8ed1-322d1b466d33")
    assert ca.symbol == "GOOGLc" and ca.description == "Cash Dividend"
    assert ca.is_applied
    assert ca.multiplier_after > ca.multiplier_before
    assert len(ca.announcements) == 2


def test_corporate_action_rejects_non_uuid(fake_http):
    with pytest.raises(ValueError):
        TokenizedStocksClient(http=fake_http).corporate_action("2097")


def test_parse_ts():
    assert parse_ts("2026-11-09T21:52:18Z") == datetime(2026, 11, 9, 21, 52, 18, tzinfo=timezone.utc)
    assert parse_ts(None) is None and parse_ts("garbage") is None


def test_to_dict_serializable(fake_http):
    import json
    d = TokenizedStocksClient(http=fake_http).get("NVDAc").to_dict()
    json.dumps(d)
    assert "description" not in d and d["underlying_ticker"] == "NVDA"


def test_ttl_cache(tmp_path):
    c = TTLCache(ttl_seconds=60, disk_dir=tmp_path)
    c.set("k", {"a": 1})
    c2 = TTLCache(ttl_seconds=60, disk_dir=tmp_path)
    assert c2.get("k") == {"a": 1}
    assert TTLCache(ttl_seconds=0, disk_dir=tmp_path).get("k") is None
