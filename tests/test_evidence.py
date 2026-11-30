from datetime import datetime, timezone

from conftest import NOW, load
from stonk_scout.evidence import (
    Evidence, EvidenceSource, FinancialDatasetsClient, FinancialDatasetsNewsSource,
    GoogleNewsRSSSource, collect_evidence, since_days,
)
from stonk_scout.http import HttpError


def test_google_news_parse(fake_http):
    src = GoogleNewsRSSSource(http=fake_http)
    items = src.fetch("NVDA", "NVIDIA Corporation", limit=50)
    assert 1 <= len(items) <= 6
    for e in items:
        assert e.url.startswith("https://news.google.com/")
        assert e.published_at.tzinfo is not None
        assert e.source and not e.title.endswith(" - " + e.source)
    # yeniden eskiye sıralı
    assert items == sorted(items, key=lambda e: e.published_at, reverse=True)
    q = fake_http.calls[0][1]["q"]
    assert '"NVIDIA"' in q and "NVDA stock" in q and "when:7d" in q


def test_google_news_since_filter(fake_http):
    src = GoogleNewsRSSSource(http=fake_http)
    future = datetime(2030, 1, 1, tzinfo=timezone.utc)
    assert src.fetch("NVDA", "NVIDIA", since=future) == []


def test_fd_without_key_skips_gracefully(fake_http):
    fd = FinancialDatasetsClient(api_key="", http=fake_http)
    assert not fd.has_key
    assert fd.company_news("NVDA") is None
    assert fd.price_snapshot("NVDA") is None
    # anahtarsız uçlara istek gitmemeli
    assert not any("/news" in c[0] or "/prices" in c[0] for c in fake_http.calls)
    assert FinancialDatasetsNewsSource(fd).available() is False


def test_fd_free_tokenized_endpoint(fake_http):
    row = FinancialDatasetsClient(api_key="", http=fake_http).tokenized_stock("NVDAc")
    assert row["ticker"] == "NVDA" and row["symbol"] == "NVDAc"
    assert row["shares_per_token"] > 1


def test_fd_with_key_sends_header_and_parses(fake_http):
    fd = FinancialDatasetsClient(api_key="test-key", http=fake_http)
    items = FinancialDatasetsNewsSource(fd).fetch("NVDA")
    assert items[0].source == "Reuters" and items[0].published_at.tzinfo is not None
    assert fake_http.calls[-1][2]["X-API-KEY"] == "test-key"


def test_fd_402_returns_none(fake_http):
    fake_http.routes["https://api.financialdatasets.ai/news"] = HttpError("u", 402, "Payment required")
    assert FinancialDatasetsClient(api_key="k", http=fake_http).company_news("NVDA") is None


class BoomSource(EvidenceSource):
    name = "boom"

    def fetch(self, *a, **k):
        raise HttpError("u", 500, "boom")


def test_collect_dedupes_and_survives_errors(fake_http):
    g = GoogleNewsRSSSource(http=fake_http)
    fd = FinancialDatasetsNewsSource(FinancialDatasetsClient(api_key="", http=fake_http))
    ev, warns = collect_evidence([g, g, BoomSource(), fd], "NVDA", "NVIDIA Corporation")
    urls = [e.url for e in ev]
    assert len(urls) == len(set(urls))
    assert any("boom" in w for w in warns)
    assert any("financial_datasets_news" in w and "atlandı" in w for w in warns)


def test_evidence_to_dict():
    e = Evidence("t", "https://x", "Reuters", NOW)
    d = e.to_dict()
    assert d["published_at"].startswith("2026-11-23") and "raw" not in d


def test_since_days():
    assert (NOW - since_days(7, NOW)).days == 7
