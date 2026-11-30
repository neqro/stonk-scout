from datetime import datetime, timedelta, timezone

import pytest

from conftest import FIX, NOW
from stonk_scout.evidence import FinancialDatasetsClient
from stonk_scout.nav_gap import (
    FixturePriceSource, StubPriceSource, UnderlyingImpliedPriceSource,
    compute_nav_gap, premium_pct,
)
from stonk_scout.stocks_client import TokenizedStock, TokenizedStocksClient


def _stock(nav=100.0, updated=NOW - timedelta(hours=1)):
    return TokenizedStock("0xb2", "TESTc", "Test Inc", "US0", 1.0, 10.0, nav_price=nav, nav_price_updated_at=updated)


def test_premium_math():
    assert premium_pct(101, 100) == pytest.approx(1.0)
    assert premium_pct(98, 100) == pytest.approx(-2.0)
    with pytest.raises(ValueError):
        premium_pct(1, 0)


def test_gap_ok_with_stub():
    g = compute_nav_gap(_stock(), StubPriceSource({"TESTc": 102.5}), now=NOW)
    assert g.status == "ok" and g.premium_pct == pytest.approx(2.5)
    assert g.market_is_stub and not g.nav_stale
    assert "prim" in g.label


def test_gap_discount_label():
    g = compute_nav_gap(_stock(), StubPriceSource({"TESTc": 97}), now=NOW)
    assert g.premium_pct == pytest.approx(-3.0) and "iskonto" in g.label


def test_gap_no_nav():
    g = compute_nav_gap(_stock(nav=None, updated=None), StubPriceSource({"TESTc": 1}), now=NOW)
    assert g.status == "no_nav" and g.premium_pct is None


def test_gap_no_market_price():
    g = compute_nav_gap(_stock(), None, now=NOW)
    assert g.status == "no_market_price" and g.label == "n/a"


def test_gap_stale_nav():
    g = compute_nav_gap(_stock(updated=NOW - timedelta(days=5)), StubPriceSource({"TESTc": 100}), now=NOW)
    assert g.nav_stale and g.nav_age_hours == pytest.approx(120)


def test_fixture_source_with_real_nvdac(fake_http):
    nv = TokenizedStocksClient(http=fake_http).get("NVDAc")
    g = compute_nav_gap(nv, FixturePriceSource(FIX / "prices.json"), now=NOW)
    assert g.status == "ok"
    assert g.premium_pct == pytest.approx((137.40 - 136.04814633) / 136.04814633 * 100)
    assert g.to_dict()["market_as_of"].startswith("2026-11-23")


def test_underlying_implied(fake_http):
    nv = TokenizedStocksClient(http=fake_http).get("NVDAc")
    q = UnderlyingImpliedPriceSource(FinancialDatasetsClient(api_key="k", http=fake_http)).get_price(nv)
    assert q.price == pytest.approx(136.0 * nv.multiplier)
    assert not q.is_stub
    # anahtarsız → None
    assert UnderlyingImpliedPriceSource(FinancialDatasetsClient(api_key="", http=fake_http)).get_price(nv) is None
