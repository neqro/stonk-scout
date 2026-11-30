from datetime import timedelta

from conftest import NOW
from stonk_scout.evidence import Evidence
from stonk_scout.scorer import EvidenceScorer, classify, jaccard, source_weight


def ev(title, hours_ago, source="Reuters", kind="news"):
    return Evidence(title, f"https://x/{abs(hash(title))}", source, NOW - timedelta(hours=hours_ago), kind=kind)


def test_classify_tags():
    w, tags = classify("Nvidia beats earnings, raises guidance")
    assert "earnings" in tags and "guidance" in tags and w > 0.9
    assert classify("Nice weather today") == (0.3, [])


def test_source_weight():
    assert source_weight("Reuters") == 1.0
    assert source_weight("Some Blog") == 0.6


def test_recency_decay():
    s = EvidenceScorer(half_life_hours=48)
    assert s.recency(NOW, NOW) == 1.0
    assert abs(s.recency(NOW - timedelta(hours=48), NOW) - 0.5) < 1e-9


def test_fresh_high_impact_ranks_first():
    s = EvidenceScorer()
    items = [ev("Company launches new mug", 2, source="Some Blog"),
             ev("SEC opens accounting probe into Nvidia", 3),
             ev("Nvidia stock rallies", 150)]
    ranked = s.score(items, now=NOW)
    assert ranked[0].evidence.title.startswith("SEC")
    assert all(0 <= r.novelty <= 1 and 0 <= r.impact <= 1 for r in ranked)


def test_duplicate_penalised():
    s = EvidenceScorer()
    a = ev("Nvidia shares fall after SEC accounting probe report", 10)
    b = ev("Nvidia shares fall after SEC accounting probe report deepens", 5)
    ranked = {r.evidence.title: r for r in s.score([a, b], now=NOW)}
    later = ranked[b.title]
    assert later.duplicate_of == 0
    assert later.novelty < ranked[a.title].novelty
    assert jaccard(a.title, b.title) > 0.6


def test_deterministic():
    items = [ev("Nvidia earnings beat", 1), ev("Nvidia CEO steps down", 20)]
    s = EvidenceScorer()
    assert [r.score for r in s.score(items, now=NOW)] == [r.score for r in s.score(items, now=NOW)]
