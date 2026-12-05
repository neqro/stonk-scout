# Uniswap Developer Feedback — Stonk Scout (ETHGlobal Agentic Markets)

## What we built

Stonk Scout is an open-source, read-only agent that reports whether tokenized
stocks on Base (NVDAc, AAPLc, …) trade at a premium or discount to their Chainlink
NAV. During Agentic Markets we added a Uniswap v3 price source next to the
existing Aerodrome source, so every note now reports the NAV gap per venue
(Aerodrome vs. Uniswap) and flags venue divergence. The same comparison ships in
the CLI and in the live x402 endpoint that other agents pay per request.

## How we integrated Uniswap

- Pool discovery for tokenized-stock/USDC pairs on Base: Uniswap v3 factory
  `getPool(token, USDC, fee)` across the four fee tiers (100/500/3000/10000),
  best pool selected by active liquidity.
- Spot price from `slot0` (sqrtPriceX96, token-order aware) + `liquidity()`
  reads, TVL and 1%-depth estimates. Live check found the NVDAc/USDC fee-3000
  pool `0x60661b315553eb81872deea9a66d567cf0ccd33b` (~$109k TVL on 3 Dec).
- Quoter-based $100/$1k buy/sell impact via QuoterV2 on Base
  (`0x3d4e44Eb1374240CE5F1B871ab261CD16335B76a`, `quoteExactInputSingle`,
  selector `0xc6a5026a`) through plain `eth_call` simulation; results use the
  same `quotes` shape as the Aerodrome source so the CLI impact column fills
  for Uniswap too.
- Cross-venue mode in the CLI (`--price-source cross`): Aerodrome + Uniswap in
  one run, per-venue NAV gap + divergence. Live dual-venue runs (4–5 Dec):
  NVDAc Aerodrome $143.3653 (−0.03% vs NAV) vs. Uniswap $143.6066 (+0.14%),
  divergence +0.17% (4 Dec), −0.21% (5 Dec); AAPLc divergence −0.30% / −0.21%.
  TSLAc has no live Uniswap pool yet, so the Uniswap side honestly reports empty.
- TypeScript port for the paid x402 endpoint (`x402/uniswap.ts` + dual-venue
  handler output: `venues` + `venue_divergence_pct`), same dependency-free,
  read-only `eth_call` pattern as the Python source. Live check (5 Dec):
  NVDAc Uniswap $133.34 vs. Aerodrome $133.67, divergence −0.24%.
- Read-only `eth_call` only, hand-rolled ABI codec, no SDK dependency (same
  pattern as the Aerodrome source), in both Python and TypeScript.
- Tests on recorded Base mainnet fixtures: 116 pytest tests green (88
  pre-hackathon + 28 Uniswap/quoter/cross-venue), TS smoke test + `tsc` clean.

## What worked well

- Pool discovery across the four v3 fee tiers reliably surfaced the one liquid
  NVDAc/USDC pool; slot0 price + liquidity reads matched the Aerodrome-implied
  level within the NAV-gap tolerance.
- QuoterV2 via plain `eth_call` worked first try once the struct encoding was
  right; the returned tuple's first word is `amountOut`, so the same
  hand-rolled decoder as the Aerodrome quoter applies.
- The cross-venue comparison surfaced a real, decision-relevant contrast: for
  NVDAc, a $1k trade moves Aerodrome by +7.77% / −59.54% (thin pool) but
  Uniswap by only ±0.4% — the per-venue gap + impact view is exactly what an
  agent needs before routing size. Divergence stayed small (±0.3%) where both
  venues have pools, which cross-validates the slot0 reads.

## Friction / bugs / docs gaps

- Base RPC connections occasionally drop mid-read (IncompleteRead); the source
  now degrades gracefully to "no price" instead of failing the note. Worth
  noting for integrators: single-call reads need retry/fallback handling.
- QuoterV2 struct differs subtly between Uniswap v3 and Aerodrome Slipstream
  forks: Uniswap uses `fee (uint24)`, Slipstream uses `tickSpacing (int24)` —
  same function name, different selector (0xc6a5026a vs 0x9e7defe6). Easy to
  mix up when porting code between the two; a docs note calling this out would help.
- Public Base RPC endpoints (mainnet.base.org, base-rpc.publicnode.com)
  repeatedly cut connections mid-batch from our VM, so a live dual-venue
  (Aerodrome+Uniswap) run could not complete there — each venue succeeded
  individually across retries, and the same code completed the dual-venue run
  on the laptop. Integrators doing wide pool scans should expect to retry
  whole scans, not just single calls.
- Empty-pool handling: for TSLAc there is no live Uniswap pool yet; discovery
  returns no candidate and the source reports "no price" rather than a stale
  or zero price. That behavior is deliberate, but integrators should not
  assume every listed tokenized stock has a Uniswap pool on Base.

## Suggestions for the Uniswap developer experience

- Add a short docs note on the QuoterV2 struct difference between Uniswap v3
  (`fee uint24`) and Aerodrome Slipstream (`tickSpacing int24`) — same
  function name, different selector; porting code between the two is a common
  Base pattern and an easy trap.
- For read-only integrators, a documented, retry-friendly batching pattern (or
  an official multicall example for pool discovery across fee tiers) would
  reduce the IncompleteRead-style failures we hit on public RPCs.

## Links

- Repo: https://github.com/neqro/stonk-scout
- Live x402 service: https://x402.bankr.bot/0x84cf9069960a1a7cda8c028f9d20c57344ec200f/stonk-note?ticker=NVDAc
