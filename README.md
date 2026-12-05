# Stonk Scout 🛰️📈

**Base Stocks Maxxing — Agentic Stock Finance track**

An off-chain agent that produces **dated, sourced research notes** for Coinbase's tokenized stocks on Base
(`NVDAc`, `AAPLc`, `ANTc` … — note the trailing lowercase `c`). Each note includes the token identity, the
Chainlink-based NAV reference, the premium/discount between NAV and market price (NAV gap), and news evidence
ranked by novelty + impact score.

> **Not financial advice, research only.** This package gives no investment advice and makes no directional or price predictions.

## Safety boundary (for now)

- ✅ **Read-only HTTP GET only**: Coinbase Tokenized Stocks API, Google News RSS, Financial Datasets.
- ✅ Base JSON-RPC (default `https://mainnet.base.org`, override with `STONK_SCOUT_BASE_RPC`): only
  `eth_call`, `eth_getBlockByNumber`, `eth_blockNumber`, `eth_chainId`, `eth_getCode`, `eth_getLogs`.
  Every other method (`eth_sendRawTransaction`, `eth_sign*`, `personal_*`, `wallet_*` …) is rejected
  client-side (`rpc.ReadOnlyViolation`); `eth_call` carries only `to` + `data` (no `from`/`value`).
- ❌ No wallet, no private keys, no signatures, no on-chain transactions, no x402 payments, no deploy.
- If a keyed Financial Datasets endpoint returns `402 Payment Required`, the package **does not attempt
  payment**; it skips that source.

## Quick start

```bash
cd stonk-scout
python -m stonk_scout note NVDAc --dry-run              # markdown note (stdout), price: Aerodrome
python -m stonk_scout gap NVDAc AAPLc TSLAc INTCc       # NAV vs Aerodrome table (+ liquidity, $1k impact)
python -m stonk_scout note NVDAc --price-source none     # without reading a market price
python -m stonk_scout note NVDAc --dry-run --format json --out ../work/notes
python -m stonk_scout note NVDAc --price-fixture tests/fixtures/prices.json   # NAV gap demo with stub price
python -m stonk_scout actions NVDAc AAPLc --days 14     # on-chain corporate actions (Announcement logs)
python -m stonk_scout note NVDAc --actions-days 0       # corporate-actions section off (faster)
python -m stonk_scout list --limit 20                   # all tokenized stocks + NAV
pip install pytest && python -m pytest -q               # tests (network off)
cd x402 && npm test                                      # TS handler smoke test (node 22+, network off)
```

Optional environment variables:

| Variable | Effect |
|---|---|
| `FINANCIAL_DATASETS_API_KEY` | Enables the FD `/news` evidence source and (outside dry-run) the `/prices/snapshot` cross-check |
| `STONK_SCOUT_CACHE` | Disk cache directory (default `~/.cache/stonk_scout`, TTL 5 min) |
| `STONK_SCOUT_BASE_RPC` | Base JSON-RPC URL (default `https://mainnet.base.org`, ~25 req/s limit) |
| `STONK_SCOUT_LOGS_RPC` | RPC for `eth_getLogs` (default `https://base-rpc.publicnode.com`: ≤50k block range, ≤10 addresses, address required, old blocks need an archive token) |

## Architecture

```
                ┌──────────────────────────┐
  cli.py ──────▶│ note.build_note(symbol)  │──▶ ResearchNote ──▶ .md / .json
                └──────────┬───────────────┘
        ┌──────────────────┼────────────────────┬─────────────────────┐
        ▼                  ▼                    ▼                     ▼
 stocks_client.py     evidence.py           nav_gap.py            scorer.py
 Coinbase API         EvidenceSource ABC    PriceSource ABC       novelty × impact
 (list, metadata,    ├ GoogleNewsRSS       ├ Stub / Fixture      (half-life, duplicate
  corporate action)   ├ FD /news (keyed)    ├ Aerodrome (default) penalty, event type,
                      └ FD /tokenized-stocks└ FD underlying×mult   source reliability)
                         (free)
                           │
                    http.py: stdlib urllib GET + TTL cache (FakeHttp in tests)
                    rpc.py + aerodrome.py: read-only Base eth_call (FakeRpcTransport in tests)

 x402/handler.ts — TypeScript port of the same flow for Bankr x402 Cloud (Request → Response)
 x402/aerodrome.ts — dependency-free TS port of aerodrome.py (read-only eth_call)
 x402/uniswap.ts — dependency-free TS port of uniswap.py (Uniswap v3 + QuoterV2, read-only eth_call)
 x402/stonk-note/index.ts — single-file deploy bundle (handler + aerodrome + uniswap inlined)
 bankr.x402.json — service config draft (price 0.01 USDC, schema)
```

### Components

| File | Role |
|---|---|
| `stonk_scout/stocks_client.py` | Client for `https://api.coinbase.com/v1/tokenized-stocks`. `TokenizedStock` dataclass (contract_address, symbol, name, isin, multiplier, total_supply, nav_price, nav_price_updated_at, adgm_isin, …), pagination (`page_size`/`page_token`), `/metadata/{ticker}`, `/corporate-actions/{uuid}`, `/total-supply/{addr}`, `/chains`, cache. |
| `stonk_scout/evidence.py` | `Evidence` + `EvidenceSource` interface; `GoogleNewsRSSSource`; `FinancialDatasetsClient` (`/tokenized-stocks` free; `/news`, `/prices/snapshot` keyed, skipped gracefully without a key); `collect_evidence` (dedup, fault tolerance). |
| `stonk_scout/nav_gap.py` | `premium_% = (market − NAV) / NAV × 100`; NAV staleness check (default 72 h); `PriceSource` ABC + `StubPriceSource`, `FixturePriceSource`, `AerodromePriceSource` (default; spot price of the deepest Aerodrome USDC pool + TVL, 1% depth, $100/$1k buy/sell impact), `UnderlyingImpliedPriceSource`. |
| `stonk_scout/rpc.py` | Read-only JSON-RPC client (method whitelist, batched requests, retry on `-32007` rate limit) + hand-rolled ABI encode/decode. |
| `stonk_scout/aerodrome.py` | Pool discovery (`getPool` × 3 Slipstream factories × all tick spacings + v2 volatile/stable), `slot0`/`liquidity`/`getReserves`/`balanceOf` reads, decimal-adjusted price, empty-pool elimination, quoter simulation. |
| `stonk_scout/uniswap.py` | Uniswap v3 price source (Base): pool discovery across 4 fee tiers, `slot0` spot price + active liquidity, QuoterV2 `quoteExactInputSingle` $100/$1k impact (`QUOTER_V2 = 0x3d4e44Eb1374240CE5F1B871ab261CD16335B76a`, selector `0xc6a5026a`). Read-only `eth_call`, hand-rolled ABI, no SDK. Added during ETHGlobal Agentic Markets (Dec 3–5, PR #5). |
| `stonk_scout/corporate_actions.py` | Read-only scan of the token contract's `Announcement(address indexed,string id,string description,string uri)` logs in 50k-block chunks; start block found by binary search on timestamp; merges announcements sharing a UUID, reads status + multiplier before/after from `/corporate-actions/{uuid}`. A pending action adds a warning to the note. |
| `stonk_scout/scorer.py` | Deterministic heuristic score: `score = 0.4·novelty + 0.6·impact`. |
| `stonk_scout/note.py` | `ResearchNote` → Markdown/JSON (schema `stonk_scout.note/v1`), source list, warnings, disclaimer. |
| `stonk_scout/cli.py` | `note <SYM> [--dry-run] [--format md\|json] [--out DIR] [--price-source aerodrome\|uniswap\|cross\|underlying\|none] [--rpc-url] [--min-tvl] [--actions-days N] [--logs-rpc]`, `gap <SYM…>`, `actions <SYM…> [--days N]`, `list` |
| `x402/handler.ts` | Bankr x402 Cloud handler draft (`?ticker=NVDAc&format=json\|md&days=7`). **Not deployed.** |
| `tests/` | 116 pytest tests (88 pre-hackathon + 28 Uniswap/quoter/cross-venue; corporate actions: recorded GOOGLc dividend logs `fixtures/logs_googl_announcement.json` + `FakeLogsTransport`); all HTTP via `FakeHttp`, all RPC via `FakeRpcTransport` (recorded from Base mainnet, `fixtures/rpc_aerodrome.json`), `socket` blocked. Selectors re-verified in tests with a pure-Python keccak256. |

### Verified on-chain facts (2026-11-23, read-only eth_call)

- **NAV unit = per token.** Per Base docs, the feed publishes "underlying price × multiplier"
  (Token Price = Underlying × Multiplier). API `nav_price` matches the on-chain Chainlink
  `latestRoundData()` exactly (NVDA 136.11318129, AAPL 347.90525373, SNDK 680.84). Decisive example SNDKc:
  after an 8:1 split `multiplier()` = 8.0, `nav_price` 680.84 ≈ SNDK ~$85 × 8, Aerodrome pool price ~677–679.
  The multiplier is NOT applied twice; the pool price is also per token.
- B20 tokens are precompiles (no bytecode), `decimals()` = 8. Base USDC has 6 decimals; by address
  ordering USDC is always `token0`, the stock `token1`.
- Aerodrome factories: v2 `0x420DD381b31aEf6683db6B902084cB0FFECe40Da`; Slipstream `0x5e7BB104…809A` (initial),
  `0xaDe65c38…716a` (gauge caps), `0xf8f2eB49…61Ef` (gauges v3; all stock pools are here, mostly tick spacing 10).
  Source: github.com/aerodrome-finance/contracts and /slipstream READMEs.
- Uniswap v3 on Base (verified 2026-12-03…05, read-only eth_call): factory
  `0x33128a8fC17869897dcE68Ed026d694621f6FDfD`, QuoterV2 `0x3d4e44Eb1374240CE5F1B871ab261CD16335B76a`.
  NVDAc/USDC fee-3000 pool `0x60661b315553eb81872deea9a66d567cf0ccd33b` is the liquid venue (~$109k TVL on 3 Dec).
  Cross-venue check 4 Dec: NVDAc Aerodrome $143.3653 (−0.03% vs NAV) vs Uniswap $143.6066 (+0.14%);
  $1k impact ±0.4% on Uniswap vs +7.77%/−59.54% on Aerodrome. Code: `stonk_scout/uniswap.py`
  (`UniswapPriceSource`, `UniswapReader`), `CrossVenuePriceSource` in `stonk_scout/nav_gap.py`,
  TS port in `x402/uniswap.ts` + `x402/handler.ts` (`venues`, `venue_divergence_pct`).

### Corporate-action events (2026-11-24, read-only eth_getLogs)

- `Announcement(address indexed announcer, string id, string description, string uri)` topic0 `0xccebf821…13f7`.
  One action usually emits two announcements (short id or `<uuid>:pre`, then the uuid); all carry the same `uri`.
- `MultiplierUpdated(uint256)` topic0 `0x4dbe4840…` (new multiplier × 1e18; matches API `multiplier_after` for GOOGLc).
- `0x96d64daf…` — an unverified event carrying a single `string id`.
- Base block rate varies: ≈1.7 blocks/s on average since 2026-09, ≈5 blocks/s over the last 1M blocks →
  14 days ≈ 6M blocks ≈ 121 getLogs calls (7–40 s on publicnode).
- Live example: NVDAc Cash Dividend announced 2026-11-19 01:36 UTC (not yet applied); AAPLc Cash Dividend
  applied 2026-11-12, multiplier 1.0 → 1.00050.

### Verified API facts (2026-11-23, curl)

- List record fields: `contract_address, symbol, name, decimals, icon_url, total_supply, isin, multiplier,
  nav_price, nav_price_updated_at, description, first_mint_date, adgm_isin`.
- **NAV/Chainlink reference field = `nav_price`** (+ `nav_price_updated_at`). Per Base docs: the total-return
  reference value read from the Chainlink feed, not a live bid/ask. The feed runs 24/5, holds the last close
  over weekends, and freezes during corporate actions.
- **415** records total (default page 100 → `next_page_token`; `page_size=1000` returns all at once).
  The "100 records" figure in `docs/research.md` is stale. **87 records have no `nav_price`** → the note shows `no_nav`.
- No list endpoint for `/corporate-actions` (404); only `/corporate-actions/{uuid}`. The UUID comes from the
  `uri` in the token contract's on-chain `Announcement` event.
- `/metadata/{ticker}` is case-sensitive (`NVDA` → 404, `NVDAc` → 200); includes `prospectus_url`.
- Financial Datasets `/tokenized-stocks?ticker=NVDAc` works without a key (`shares_per_token` = Coinbase
  `multiplier`); `/news` returns `402` without a key.

## How it works (`note NVDAc`)

1. The `NVDAc` record is found in the Coinbase list (exact symbol match or contract address).
2. NAV gap: `nav_price` is taken and its age computed; the market price is read read-only from Aerodrome
   (deepest USDC pool). If there is no pool / all are empty / the RPC is unreachable, `status=no_market_price`
   with the reason in the `note` field. No fabricated prices; use `--price-fixture`/`--stub-price` for demos.
3. Evidence: Google News RSS (last 7 days) by underlying ticker (`NVDA`) + company name, plus FD `/news`
   if a key is set. Items without a date, URL, or source are rejected; deduped by URL.
4. Scoring: age (48 h half-life) × duplicate penalty (title Jaccard ≥ 0.6) = novelty;
   event type (earnings, guidance, M&A, SEC/legal, dividend/split, management, analyst, price move)
   × source reliability × evidence kind = impact.
5. Note: Markdown + JSON, source list (Coinbase API, BaseScan, news URLs), warnings, disclaimer.

## Deploy steps after Nov 26 (NOT done yet)

> These are on-chain/paid steps; each requires separate approval.

1. **Bankr account + CLI**: `bankr login` (the Bankr wallet receives x402 revenue). Add the Builder Code.
2. **Project scaffold**: `bankr x402 init` at the repo root, then `bankr x402 add stonk-note`
   (scaffolds `x402/stonk-note/index.ts`) → replace its contents with the prepared single-file bundle
   `x402/stonk-note/index.ts` (already in this repo). Merge the ready `bankr.x402.json`
   (price `0.01` USDC, schema, tags).
3. **Secrets** (optional): `bankr x402 env set FINANCIAL_DATASETS_API_KEY=...`
   (switching to FD `/news` for the paid product is recommended due to Google News RSS commercial-use terms).
4. **Local check**: `cd x402 && npm test && npx tsc -p .`
5. **Deploy**: `bankr x402 deploy` → `https://x402.bankr.bot/<wallet>/stonk-note`.
6. **Verify**: `curl -i ".../stonk-note?ticker=NVDAc"` → expect `402`;
   paid call via `bankr x402 call ".../stonk-note?ticker=NVDAc"` (spends a small amount of USDC — get approval).
7. **Discovery**: ask Bankr to enable marketplace listing; build-in-public post on X.

## Known gaps / next work

- **Aerodrome price = spot mid price**: not an executable price. Pools can be very shallow (2026-11-23: NVDAc
  ≈ +12% impact on a $1k buy, ≈ −59% on a $1k sell); the note warns when 1% depth < $1k. 1% depth on CL is
  estimated from active-tick liquidity (no tick crossing); see quoter results for real impact.
- **USDC pairs only**: WETH/cbBTC etc. pairs are not scanned. Uniswap v3 is scanned (Dec 2026);
  v4 pools are discovered where they exist, but no live tokenized-stock/USDC v4 pool was found yet
  (TSLAc has no live Uniswap pool at all — the source reports "no price", never a stale one).
- **TS quoter coverage**: `x402/handler.ts` reads Aerodrome spot price + TVL + 1% depth
  (`x402/aerodrome.ts`) and Uniswap spot + QuoterV2 $100/$1k impact (`x402/uniswap.ts`), both
  read-only eth_call; the Aerodrome $100/$1k quoter impact stays Python-only.
- **Corporate actions** are slow: the publicnode 50k-block limit means 14 days ≈ 121 log requests; a bulk
  scan/cache across all 415 tokens is needed. Not yet in the TS handler.
- **Scorer is heuristic**: keyword-based; false positives possible (e.g. "Forecast 2027" → `guidance`).
  No directional/sentiment analysis.
- **Google News RSS**: links are `news.google.com` redirects; full text is not read; commercial-use terms are restrictive.
- **FD**: without a key only the free `/tokenized-stocks` is used; earnings/financials/insider evidence sources are not wired yet.
- **TS handler** is a simplified port of the Python logic; the two scorers should eventually be generated from one source.
- In-memory cache is not guaranteed across requests in a serverless environment.
