"""Tek hisse için araştırma notu (Markdown + JSON).

Her not: oluşturulma tarihi, token kimliği, NAV gap, puanlanmış ve kaynaklı kanıtlar,
uyarılar ve "not financial advice, research only" ibaresi içerir.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

from . import DISCLAIMER, __version__
from .evidence import EvidenceSource, collect_evidence, since_days
from .nav_gap import NavGap, PriceSource, compute_nav_gap
from .scorer import EvidenceScorer, ScoredEvidence
from .stocks_client import TokenizedStock, TokenizedStocksClient
from .corporate_actions import BASESCAN_TX, CorporateActionsResult

COINBASE_SOURCE = "https://api.coinbase.com/v1/tokenized-stocks"
BASESCAN = "https://basescan.org/token/"


@dataclass
class ResearchNote:
    stock: TokenizedStock
    generated_at: datetime
    nav_gap: NavGap
    evidence: list[ScoredEvidence]
    warnings: list[str] = field(default_factory=list)
    dry_run: bool = True
    lookback_days: int = 7
    disclaimer: str = DISCLAIMER
    corporate_actions: Optional[CorporateActionsResult] = None

    # --- JSON ---------------------------------------------------------------
    def to_dict(self) -> dict:
        return {
            "schema": "stonk_scout.note/v1",
            "version": __version__,
            "generated_at": self.generated_at.isoformat(),
            "dry_run": self.dry_run,
            "lookback_days": self.lookback_days,
            "token": self.stock.to_dict(),
            "nav_gap": self.nav_gap.to_dict(),
            "evidence": [s.to_dict() for s in self.evidence],
            "corporate_actions": self.corporate_actions.to_dict() if self.corporate_actions else None,
            "sources": self.sources(),
            "warnings": self.warnings,
            "disclaimer": self.disclaimer,
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=False)

    def sources(self) -> list[str]:
        urls = [COINBASE_SOURCE, BASESCAN + self.stock.contract_address]
        pool = (self.nav_gap.market_details or {}).get("pool")
        if pool:
            urls.append("https://basescan.org/address/" + pool)
        if self.corporate_actions:
            for e in self.corporate_actions.entries:
                urls += [BASESCAN_TX + h for h in e.tx_hashes[:1]]
        urls += [s.evidence.url for s in self.evidence]
        seen, out = set(), []
        for u in urls:
            if u not in seen:
                seen.add(u)
                out.append(u)
        return out

    # --- Markdown -----------------------------------------------------------
    def to_markdown(self, top_n: int = 10) -> str:
        s, g = self.stock, self.nav_gap
        ts = lambda d: d.strftime("%Y-%m-%d %H:%M UTC") if d else "—"
        lines = [
            f"# {s.symbol} — {s.name}: araştırma notu",
            "",
            f"> **{self.disclaimer}**",
            "",
            f"- Oluşturulma: {ts(self.generated_at)}" + (" · dry-run" if self.dry_run else ""),
            f"- Dayanak: {s.underlying_ticker} · ISIN {s.isin or '—'} · ADGM ISIN {s.adgm_isin or '—'}",
            f"- Kontrat (Base): `{s.contract_address}` · [BaseScan]({BASESCAN}{s.contract_address})",
            f"- Multiplier (hisse/token): {s.multiplier:.10g} · Toplam arz: {s.total_supply if s.total_supply is not None else '—'}",
            "",
            "## NAV gap",
            "",
            f"- NAV (Chainlink referansı, token başına): {self._money(g.nav_price)} · güncelleme {ts(g.nav_updated_at)}"
            + (f" ({g.nav_age_hours:.1f} sa önce{', BAYAT' if g.nav_stale else ''})" if g.nav_age_hours is not None else ""),
            f"- Piyasa fiyatı: {self._money(g.market_price)} · kaynak {g.market_source or '—'}"
            + (" · **STUB**" if g.market_is_stub else ""),
            f"- Prim/iskonto: **{g.label}** · durum `{g.status}`",
        ]
        if g.market_venue and not g.market_is_stub:
            lines.append(f"- Piyasa: {g.market_venue}")
        if g.market_liquidity_usd is not None:
            lines.append(f"- Likidite: TVL ≈ ${g.market_liquidity_usd:,.0f} · %1 fiyat etkisi için ≈ "
                         f"${(g.market_depth_1pct_usd or 0):,.0f} USDC")
        if g.note:
            lines.append(f"- Not: {g.note}")
        ca = self.corporate_actions
        if ca is not None:
            lines += ["", f"## Kurumsal işlemler (son {ca.lookback_days:g} gün, zincir üstü Announcement)", ""]
            if not ca.complete:
                lines.append("_Okunamadı; bkz. uyarılar._")
            elif not ca.entries:
                lines.append(f"_Bloklar {ca.from_block}–{ca.to_block} arasında duyuru yok._")
            else:
                lines.append("| İlk duyuru (UTC) | İşlem | Durum | Multiplier önce → sonra | Değişim | İşlem (tx) |")
                lines.append("|---|---|---|---|---|---|")
                for e in ca.entries:
                    mult = (f"{e.multiplier_before:.10g} → {e.multiplier_after:.10g}"
                            if e.multiplier_before is not None and e.multiplier_after is not None else "—")
                    chg = f"{e.multiplier_change_pct:+.4f}%" if e.multiplier_change_pct is not None else "—"
                    tx = f"[{e.tx_hashes[0][:10]}…]({BASESCAN_TX}{e.tx_hashes[0]})" if e.tx_hashes else "—"
                    lines.append(f"| {ts(e.first_seen)} | {e.description} | {e.status_label} | {mult} | {chg} | {tx} |")
        lines += ["", f"## Kanıtlar (son {self.lookback_days} gün, puana göre ilk {min(top_n, len(self.evidence))})", ""]
        if not self.evidence:
            lines.append("_Kanıt bulunamadı._")
        else:
            lines.append("| # | Tarih (UTC) | Başlık | Kaynak | Yenilik | Etki | Puan | Etiketler |")
            lines.append("|---|---|---|---|---|---|---|---|")
            for i, se in enumerate(self.evidence[:top_n], 1):
                e = se.evidence
                title = e.title.replace("|", "\\|")
                lines.append(f"| {i} | {e.published_at.strftime('%Y-%m-%d %H:%M')} | [{title}]({e.url}) | {e.source} | "
                             f"{se.novelty:.2f} | {se.impact:.2f} | {se.score:.2f} | {', '.join(se.tags) or '—'}"
                             f"{' (tekrar)' if se.duplicate_of is not None else ''} |")
        if self.warnings:
            lines += ["", "## Uyarılar", ""] + [f"- {w}" for w in self.warnings]
        lines += ["", "## Kaynaklar", ""] + [f"- {u}" for u in self.sources()[:2 + top_n]]
        lines += ["", "---", f"_{self.disclaimer} Puanlar sezgiseldir; yön/fiyat tahmini içermez._", ""]
        return "\n".join(lines)

    @staticmethod
    def _money(v: Optional[float]) -> str:
        return f"${v:,.4f}" if v is not None else "—"


def build_note(symbol: str, client: TokenizedStocksClient, sources: list[EvidenceSource],
               price_source: Optional[PriceSource], scorer: Optional[EvidenceScorer] = None,
               lookback_days: int = 7, now: Optional[datetime] = None, dry_run: bool = True,
               max_evidence_per_source: int = 50,
               corporate_actions_fn: Optional[Callable[[TokenizedStock], CorporateActionsResult]] = None) -> ResearchNote:
    now = now or datetime.now(timezone.utc)
    stock = client.get(symbol)
    warnings: list[str] = []
    gap = compute_nav_gap(stock, price_source, now=now)
    if gap.market_is_stub:
        warnings.append("Piyasa fiyatı STUB/fixture: NAV gap gösterim amaçlıdır, gerçek değildir.")
    if gap.market_depth_1pct_usd is not None and gap.market_depth_1pct_usd < 1000:
        warnings.append(f"Havuz sığ: fiyatı %1 oynatmak için ≈ ${gap.market_depth_1pct_usd:,.0f} yeterli; "
                        "gap küçük işlemlerle bozulabilir.")
    if gap.nav_stale and gap.nav_price is not None:
        warnings.append("NAV referansı bayat görünüyor (hafta sonu/tatil veya besleme donması olabilir).")
    ca = corporate_actions_fn(stock) if corporate_actions_fn else None
    if ca is not None:
        warnings += ca.warnings
        pending = [e for e in ca.entries if e.status and e.status != "CORPORATE_ACTION_STATUS_APPLIED"]
        if pending:
            warnings.append(f"Bekleyen kurumsal işlem ({', '.join(e.description for e in pending)}): uygulanınca "
                            "multiplier ve NAV değişir; uygulama sırasında NAV beslemesi donabilir.")
    evidence, ev_warn = collect_evidence(sources, stock.underlying_ticker, stock.name,
                                         since=since_days(lookback_days, now), limit_per_source=max_evidence_per_source)
    warnings += ev_warn
    scored = (scorer or EvidenceScorer()).score(evidence, now=now)
    return ResearchNote(stock=stock, generated_at=now, nav_gap=gap, evidence=scored, warnings=warnings,
                        dry_run=dry_run, lookback_days=lookback_days, corporate_actions=ca)
