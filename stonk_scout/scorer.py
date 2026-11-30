"""Kanıt puanlama: yenilik (novelty) + beklenen etki (impact).

Tamamen sezgisel (heuristic), açıklanabilir ve deterministik; LLM yok.
    novelty  ∈ [0,1]: yaş (yarı ömürlü üstel azalma) × tekrar cezası (başlık benzerliği)
    impact   ∈ [0,1]: olay türü anahtar kelimeleri + kaynak güvenilirliği + kanıt türü
    score    = w_n * novelty + w_i * impact
Yön (olumlu/olumsuz) tahmini YAPILMAZ; yalnızca "ne kadar önemli/yeni" sorusuna bakılır.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from .evidence import Evidence

# (desen, ağırlık, etiket) — en yüksek eşleşme kullanılır, ikincil eşleşmeler küçük bonus ekler
EVENT_PATTERNS: list[tuple[str, float, str]] = [
    (r"\b(earnings|quarterly results|q[1-4] results|eps|revenue (beat|miss)|beats?|misses?)\b", 0.9, "earnings"),
    (r"\b(guidance|outlook|forecast)\b", 0.85, "guidance"),
    (r"\b(acquir\w*|merger|buyout|takeover|to buy)\b", 0.85, "m&a"),
    (r"\b(stock split|split|dividend|buyback|repurchase)\b", 0.75, "capital_return"),
    (r"\b(sec|doj|ftc|antitrust|lawsuit|probe|investigation|fine[ds]?|ban|export control|tariff)\b", 0.8, "regulatory_legal"),
    (r"\b(downgrade[sd]?|upgrade[sd]?|price target|initiat\w* coverage)\b", 0.6, "analyst"),
    (r"\b(ceo|cfo|resign\w*|steps? down|appoint\w*)\b", 0.65, "management"),
    (r"\b(plunge[sd]?|soar\w*|surge[sd]?|tumble[sd]?|crash\w*|rall(y|ies)|sell-?off|selloff|losing streak|climb\w*|jump\w*|slid\w*|slip\w*|drop\w*|52-week)\b", 0.55, "price_move"),
    (r"\b(launch\w*|unveil\w*|partnership|contract|deal)\b", 0.5, "product_deal"),
]

SOURCE_TIERS: dict[str, float] = {
    "reuters": 1.0, "bloomberg": 1.0, "wall street journal": 1.0, "wsj": 1.0, "financial times": 1.0,
    "cnbc": 0.9, "associated press": 0.9, "barron's": 0.85, "marketwatch": 0.8, "yahoo finance": 0.75,
    "the motley fool": 0.5, "benzinga": 0.6, "seeking alpha": 0.55, "investopedia": 0.6,
    "sec.gov": 1.0, "financial datasets": 0.8, "coinbase": 1.0,
}
DEFAULT_SOURCE_WEIGHT = 0.6

KIND_WEIGHTS = {"filing": 1.0, "earnings": 1.0, "corporate_action": 0.95, "insider": 0.7, "news": 0.6, "price": 0.4}


@dataclass
class ScoredEvidence:
    evidence: Evidence
    novelty: float
    impact: float
    score: float
    tags: list[str] = field(default_factory=list)
    duplicate_of: Optional[int] = None  # daha eski/benzer kanıtın indeksi

    def to_dict(self) -> dict:
        d = self.evidence.to_dict()
        d.update(novelty=round(self.novelty, 3), impact=round(self.impact, 3), score=round(self.score, 3),
                 tags=self.tags, duplicate_of=self.duplicate_of)
        return d


def _tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2}


def jaccard(a: str, b: str) -> float:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def source_weight(source: str) -> float:
    s = source.lower()
    for k, w in SOURCE_TIERS.items():
        if k in s:
            return w
    return DEFAULT_SOURCE_WEIGHT


def classify(title: str) -> tuple[float, list[str]]:
    hits = [(w, tag) for pat, w, tag in EVENT_PATTERNS if re.search(pat, title, re.IGNORECASE)]
    if not hits:
        return 0.3, []
    hits.sort(reverse=True)
    top = hits[0][0] + 0.05 * (len(hits) - 1)
    return min(top, 1.0), [t for _, t in hits]


class EvidenceScorer:
    def __init__(self, half_life_hours: float = 48.0, dup_threshold: float = 0.6,
                 w_novelty: float = 0.4, w_impact: float = 0.6):
        self.half_life_hours = half_life_hours
        self.dup_threshold = dup_threshold
        self.w_novelty = w_novelty
        self.w_impact = w_impact

    def recency(self, published_at: datetime, now: datetime) -> float:
        age_h = max((now - published_at).total_seconds() / 3600, 0.0)
        return math.pow(0.5, age_h / self.half_life_hours)

    def impact(self, ev: Evidence) -> tuple[float, list[str]]:
        event_w, tags = classify(ev.title + " " + ev.summary)
        kind_w = KIND_WEIGHTS.get(ev.kind, 0.6)
        src_w = source_weight(ev.source)
        # olay türü baskın; kaynak ve kanıt türü çarpan gibi davranır
        val = event_w * (0.5 + 0.5 * src_w) * (0.7 + 0.3 * kind_w)
        return max(0.0, min(val, 1.0)), tags

    def score(self, evidence: list[Evidence], now: Optional[datetime] = None) -> list[ScoredEvidence]:
        now = now or datetime.now(timezone.utc)
        # eski → yeni sırala ki "ilk haber" yeni sayılsın, sonraki benzerleri tekrar olsun
        ordered = sorted(enumerate(evidence), key=lambda p: p[1].published_at)
        scored: dict[int, ScoredEvidence] = {}
        earlier: list[tuple[int, Evidence]] = []
        for idx, ev in ordered:
            dup_of, max_sim = None, 0.0
            for j, prev in earlier:
                s = jaccard(ev.title, prev.title)
                if s > max_sim:
                    max_sim, dup_of = s, j
            novelty = self.recency(ev.published_at, now)
            if max_sim >= self.dup_threshold:
                novelty *= 0.25
            else:
                dup_of = None
                novelty *= (1.0 - 0.5 * max_sim)
            imp, tags = self.impact(ev)
            scored[idx] = ScoredEvidence(ev, novelty, imp, self.w_novelty * novelty + self.w_impact * imp,
                                         tags, dup_of)
            earlier.append((idx, ev))
        return sorted(scored.values(), key=lambda s: s.score, reverse=True)
