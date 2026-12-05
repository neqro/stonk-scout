"""Komut satırı arayüzü.

Örnekler:
    python -m stonk_scout note NVDAc --dry-run
    python -m stonk_scout note NVDAc --dry-run --format json --out notes/
    python -m stonk_scout note NVDAc --price-fixture tests/fixtures/prices.json
    python -m stonk_scout list --limit 20
    python -m stonk_scout gap NVDAc AAPLc TSLAc       # NAV vs Aerodrome tablo
    python -m stonk_scout actions NVDAc AAPLc --days 14   # zincir üstü kurumsal işlemler

Varsayılan piyasa fiyatı kaynağı: Aerodrome (Base RPC'de salt okunur eth_call).
--dry-run: yalnızca salt okunur okumalar yapılır (Coinbase API, haber kaynakları, Base RPC
eth_call); hiçbir şey yayınlanmaz/gönderilmez. Havuz yoksa durum `no_market_price` olur.
Bu paket hiçbir modda cüzdan kullanmaz, imza atmaz, işlem göndermez.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional

from .evidence import FinancialDatasetsClient, default_sources
from .http import HttpClient, HttpError, TTLCache, default_cache_dir
from .nav_gap import (AerodromePriceSource, CrossVenuePriceSource, FixturePriceSource, PriceSource, StubPriceSource,
                      UnderlyingImpliedPriceSource, compute_nav_gap)
from .uniswap import UniswapPriceSource
from .corporate_actions import DEFAULT_LOGS_RPC, block_at_time, recent_corporate_actions
from .note import build_note
from .rpc import DEFAULT_BASE_RPC, BaseRpc
from .stocks_client import StockNotFound, TokenizedStocksClient


def _http(no_cache: bool) -> HttpClient:
    return HttpClient(cache=None if no_cache else TTLCache(ttl_seconds=300, disk_dir=default_cache_dir()))


def _rpc(url: str) -> BaseRpc:
    return BaseRpc(url)


def _logs_rpc(url: str) -> BaseRpc:
    return BaseRpc(url, timeout=60, batch_size=25)


def _price_source(args: argparse.Namespace, fd: FinancialDatasetsClient, symbol: Optional[str] = None) -> Optional[PriceSource]:
    if getattr(args, "price_fixture", None):
        return FixturePriceSource(args.price_fixture)
    if getattr(args, "stub_price", None) is not None:
        return StubPriceSource({symbol or args.symbol: args.stub_price})
    if args.price_source == "aerodrome":
        return AerodromePriceSource(rpc_url=args.rpc_url, rpc=_rpc(args.rpc_url), min_tvl_usd=args.min_tvl)
    if args.price_source == "uniswap":
        return UniswapPriceSource(rpc_url=args.rpc_url, rpc=_rpc(args.rpc_url), min_tvl_usd=args.min_tvl)
    if args.price_source == "cross":
        rpc = _rpc(args.rpc_url)
        return CrossVenuePriceSource({
            "aerodrome": AerodromePriceSource(rpc_url=args.rpc_url, rpc=rpc, min_tvl_usd=args.min_tvl),
            "uniswap": UniswapPriceSource(rpc_url=args.rpc_url, rpc=rpc, min_tvl_usd=args.min_tvl),
        })
    if args.price_source == "underlying":
        return UnderlyingImpliedPriceSource(fd) if fd.has_key else None
    return None


def cmd_note(args: argparse.Namespace) -> int:
    http = _http(args.no_cache)
    client = TokenizedStocksClient(http=http)
    fd = FinancialDatasetsClient(http=http)
    price = _price_source(args, fd)
    ca_fn = None
    if args.actions_days > 0:
        logs_rpc = _logs_rpc(args.logs_rpc)
        ca_fn = lambda st: recent_corporate_actions(st, logs_rpc, client, days=args.actions_days)
    try:
        note = build_note(args.symbol, client, default_sources(http=http, fd_client=fd), price,
                          lookback_days=args.days, dry_run=args.dry_run, corporate_actions_fn=ca_fn)
    except StockNotFound as e:
        print(f"Hata: {e}", file=sys.stderr)
        return 2
    except HttpError as e:
        print(f"Hata: Coinbase API'ye ulaşılamadı: {e}", file=sys.stderr)
        return 3
    md, js = note.to_markdown(top_n=args.top), note.to_json()
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        stamp = note.generated_at.strftime("%Y%m%dT%H%MZ")
        (out / f"{args.symbol}_{stamp}.md").write_text(md)
        (out / f"{args.symbol}_{stamp}.json").write_text(js)
        print(f"Yazıldı: {out / f'{args.symbol}_{stamp}.md'} ve .json", file=sys.stderr)
    print(js if args.format == "json" else md)
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    client = TokenizedStocksClient(http=_http(args.no_cache))
    stocks = client.list_stocks()
    print(f"# {len(stocks)} tokenize hisse")
    for s in stocks[: args.limit]:
        nav = f"{s.nav_price:.4f}" if s.nav_price is not None else "—"
        print(f"{s.symbol:10} {s.underlying_ticker:8} NAV {nav:>12}  mult {s.multiplier:.6f}  {s.name}")
    return 0


def cmd_gap(args: argparse.Namespace) -> int:
    http = _http(args.no_cache)
    client = TokenizedStocksClient(http=http)
    fd = FinancialDatasetsClient(http=http)
    price = _price_source(args, fd, symbol=args.symbols[0])
    rows = []
    for sym in args.symbols:
        try:
            stock = client.get(sym)
        except StockNotFound as e:
            print(f"Hata: {e}", file=sys.stderr)
            continue
        rows.append(compute_nav_gap(stock, price))
    if args.format == "json":
        print(json.dumps([g.to_dict() for g in rows], indent=2, ensure_ascii=False))
        return 0
    money = lambda v: f"{v:,.4f}" if v is not None else "—"
    usd0 = lambda v: f"{v:,.0f}" if v is not None else "—"
    pct = lambda v: f"{v:+.2f}%" if v is not None else "—"
    print("| Sembol | NAV | Piyasa | Gap | TVL $ | %1 derinlik $ | $1k alış / satış etkisi | Havuz | Durum |")
    print("|---|---|---|---|---|---|---|---|---|")
    for g in rows:
        det = g.market_details or {}
        q = (det.get("quotes") or {}).get("1000") or {}
        imp = f"{pct(q.get('buy_impact_pct'))} / {pct(q.get('sell_impact_pct'))}" if q else "—"
        pool = f"{det['pool']} ({det['factory']}, {det['param']})" if det.get("pool") else "—"
        print(f"| {g.symbol} | {money(g.nav_price)} | {money(g.market_price)} | {g.label} | {usd0(g.market_liquidity_usd)} | "
              f"{usd0(g.market_depth_1pct_usd)} | {imp} | {pool} | {g.status} |")
    for g in rows:
        det = g.market_details or {}
        venues = det.get("venues") or {}
        if len(venues) > 1 and g.nav_price:
            parts = []
            for name, v in venues.items():
                gap_pct = (v["price"] - g.nav_price) / g.nav_price * 100
                q = (v.get("quotes") or {}).get("1000") or {}
                imp = f", $1k alış {pct(q.get('buy_impact_pct'))} / satış {pct(q.get('sell_impact_pct'))}" if q else ""
                parts.append(f"{name} ${v['price']:,.4f} (gap {gap_pct:+.2f}%{imp})")
            div = det.get("divergence_pct")
            div_s = f"; venue sapması {div:+.2f}%" if div is not None else ""
            print(f"- {g.symbol} çapraz venue: " + " · ".join(parts) + div_s)
    for g in rows:
        if g.status != "ok" and g.note:
            print(f"- {g.symbol}: {g.note}")
    return 0


def cmd_actions(args: argparse.Namespace) -> int:
    client = TokenizedStocksClient(http=_http(args.no_cache))
    rpc = _logs_rpc(args.logs_rpc)
    try:
        latest = rpc.latest_block()
        start = block_at_time(rpc, latest["timestamp"] - int(args.days * 86400), latest)
    except Exception as e:  # noqa: BLE001
        print(f"Hata: log RPC'ye ulaşılamadı: {e}", file=sys.stderr)
        return 3
    results = []
    for sym in args.symbols:
        try:
            stock = client.get(sym)
        except StockNotFound as e:
            print(f"Hata: {e}", file=sys.stderr)
            continue
        results.append(recent_corporate_actions(stock, rpc, client, days=args.days, latest=latest, from_block=start))
    if args.format == "json":
        print(json.dumps([r.to_dict() for r in results], indent=2, ensure_ascii=False))
        return 0
    print(f"Bloklar {start}–{latest['number']} (son {args.days:g} gün)\n")
    print("| Sembol | İlk duyuru (UTC) | İşlem | Durum | Multiplier değişimi | tx |")
    print("|---|---|---|---|---|---|")
    for r in results:
        if not r.complete:
            print(f"| {r.symbol} | — | okunamadı | — | — | — |")
        elif not r.entries:
            print(f"| {r.symbol} | — | duyuru yok | — | — | — |")
        for e in r.entries:
            chg = f"{e.multiplier_change_pct:+.4f}%" if e.multiplier_change_pct is not None else "—"
            when = e.first_seen.strftime("%Y-%m-%d %H:%M") if e.first_seen else "—"
            print(f"| {r.symbol} | {when} | {e.description} | {e.status_label} | {chg} | {e.tx_hashes[0] if e.tx_hashes else '—'} |")
    for r in results:
        for w in r.warnings:
            print(f"- {r.symbol}: {w}")
    return 0


def _add_price_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--price-source", choices=["aerodrome", "uniswap", "cross", "underlying", "none"], default="aerodrome",
                   help="piyasa fiyatı kaynağı (varsayılan: aerodrome; cross = Aerodrome + Uniswap yan yana, salt okunur Base RPC)")
    p.add_argument("--rpc-url", default=DEFAULT_BASE_RPC, help="Base JSON-RPC (varsayılan $STONK_SCOUT_BASE_RPC veya mainnet.base.org)")
    p.add_argument("--min-tvl", type=float, default=100.0, help="bu USD TVL'nin altındaki havuzları yok say")
    p.add_argument("--price-fixture", help="piyasa fiyatı için JSON fixture")
    p.add_argument("--stub-price", type=float, help="piyasa fiyatı olarak sabit değer (test)")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="stonk_scout", description="Coinbase tokenize hisseleri için araştırma notu (salt okunur).")
    p.add_argument("--no-cache", action="store_true", help="HTTP önbelleğini kapat")
    sub = p.add_subparsers(dest="cmd", required=True)

    n = sub.add_parser("note", help="tek hisse için araştırma notu")
    n.add_argument("symbol", help="tokenize sembol, büyük/küçük harf duyarlı (ör. NVDAc)")
    n.add_argument("--dry-run", action="store_true", help="yayın/ödeme yok; yalnızca salt okunur okumalar")
    n.add_argument("--format", choices=["md", "json"], default="md")
    n.add_argument("--out", help="notu bu dizine .md + .json olarak da yaz")
    n.add_argument("--days", type=int, default=7, help="kanıt geriye bakış (gün)")
    n.add_argument("--top", type=int, default=10, help="markdown'da gösterilecek kanıt sayısı")
    n.add_argument("--actions-days", type=float, default=14,
                   help="zincir üstü kurumsal işlem geriye bakışı (gün; 0 = kapalı)")
    n.add_argument("--logs-rpc", default=DEFAULT_LOGS_RPC, help="eth_getLogs için RPC ($STONK_SCOUT_LOGS_RPC)")
    _add_price_args(n)
    n.set_defaults(func=cmd_note)

    a = sub.add_parser("actions", help="zincir üstü kurumsal işlem duyuruları (Announcement logları)")
    a.add_argument("symbols", nargs="+")
    a.add_argument("--days", type=float, default=14)
    a.add_argument("--format", choices=["md", "json"], default="md")
    a.add_argument("--logs-rpc", default=DEFAULT_LOGS_RPC)
    a.set_defaults(func=cmd_actions)

    g = sub.add_parser("gap", help="birden çok sembol için NAV vs piyasa fiyatı tablosu")
    g.add_argument("symbols", nargs="+")
    g.add_argument("--format", choices=["md", "json"], default="md")
    _add_price_args(g)
    g.set_defaults(func=cmd_gap)

    l = sub.add_parser("list", help="tokenize hisseleri listele")
    l.add_argument("--limit", type=int, default=50)
    l.set_defaults(func=cmd_list)
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
