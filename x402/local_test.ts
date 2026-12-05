/**
 * Handler'ın yerel duman testi — ağ YOK, `fetch` sahte. Deploy/ödeme yok.
 * Çalıştır: node --experimental-strip-types x402/local_test.ts
 */
import { readFileSync } from "node:fs";
import handler from "./handler.ts";
import { priceFromSqrt, priceFromReserves, clVirtualUsdc, depthForMove } from "./aerodrome.ts";
import { encodeQuoteCall, impact, SEL_U } from "./uniswap.ts";

const fx = (p: string) => readFileSync(new URL(`../tests/fixtures/${p}`, import.meta.url), "utf8");
const page1 = JSON.parse(fx("stocks_page1.json"));
const page2 = JSON.parse(fx("stocks_page2.json"));
// RSS fixture tarihleri geçmişte kalabilir; testte "şimdi"yi 2026-11-23'e sabitle
const FIXED_NOW = Date.parse("2026-11-23T10:15:00Z");
Date.now = () => FIXED_NOW;

(globalThis as any).fetch = async (input: string) => {
  const u = String(input);
  if (u.startsWith("https://api.coinbase.com/v1/tokenized-stocks")) {
    const body = u.includes("page_token=PAGE2") ? page2 : page1;
    return new Response(JSON.stringify(body), { headers: { "content-type": "application/json" } });
  }
  if (u.startsWith("https://news.google.com/rss/search")) return new Response(fx("google_news_nvda.xml"));
  return new Response("not found", { status: 404 });
};

function assert(c: unknown, msg: string) {
  if (!c) { console.error("FAIL:", msg); process.exit(1); }
}

// Aerodrome fiyat matematiği (Python aerodrome.py ile aynı formüller)
const Q96 = 2n ** 96n;
assert(Math.abs(priceFromSqrt(Q96, true, 8) - 100) < 1e-9, "sqrt fiyat: parite ×10^(8-6)");
// NVDA-benzeri: fiyat 136.11 → p_raw = 1/(136.11/100), sqrt = sqrt(p_raw)·2^96 (USDC token0)
const sqrt136 = BigInt(Math.round(Math.sqrt(100 / 136.11) * 2 ** 96));
assert(Math.abs(priceFromSqrt(sqrt136, true, 8) - 136.11) < 0.01, "sqrt fiyat: 136.11");
assert(Math.abs((priceFromReserves(136_110_000n, 100_000_000n, true, 8) ?? 0) - 136.11) < 1e-9, "rezerv fiyatı");
assert(priceFromReserves(0n, 5n, true, 8) === null, "sıfır rezerv → null");
assert(Math.abs(clVirtualUsdc(1_000_000_000n, Q96, true) - 1000) < 1e-6, "sanal USDC");
assert(Math.abs(depthForMove(10000) - 10000 * (Math.sqrt(1.01) - 1)) < 1e-9, "derinlik");

// Uniswap fiyat matematiği: NVDAc fee-3000 havuzu (4 Aralık canlı: $143.6066, USDC token0 varsayımı)
const sqrtUni = BigInt(Math.round(Math.sqrt(100 / 143.6066) * 2 ** 96));
assert(Math.abs(priceFromSqrt(sqrtUni, true, 8) - 143.6066) < 0.01, "uniswap sqrt fiyat: 143.6066");
// QuoterV2 encoding: seçici fee (uint24) — Aerodrome int24 tickSpacing seçicisinden ayrı olmalı
const qcall = encodeQuoteCall("0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", "0x1111111111111111111111111111111111111111", 1000_000_000n, 3000);
assert(qcall.startsWith(SEL_U.quoteExactInputSingle) && SEL_U.quoteExactInputSingle === "0xc6a5026a", "quoter seçici uint24");
assert((SEL_U.quoteExactInputSingle as string) !== "0x9e7defe6", "quoter seçici Aerodrome int24'ten ayrı");
assert(qcall.length === 10 + 5 * 64, "quoter calldata uzunluğu");
assert(BigInt("0x" + qcall.slice(10 + 64 * 2, 10 + 64 * 3)) === 1000_000_000n, "quoter amountIn kelimesi");
assert(BigInt("0x" + qcall.slice(10 + 64 * 3, 10 + 64 * 4)) === 3000n, "quoter fee kelimesi (uint24)");
assert(BigInt("0x" + qcall.slice(10 + 64 * 4)) === 0n, "quoter sqrtPriceLimit 0");
// Etki matematiği (Python _impact ile aynı): mid 100, $1000 alış 9.9 token, satış 10 token → 990 USDC
const imp = impact(1000, 100, 9.9, 990, 10);
assert(Math.abs((imp.buy_impact_pct ?? 0) - (1000 / 9.9 / 100 - 1) * 100) < 1e-9, "alış etkisi");
assert(Math.abs((imp.sell_impact_pct ?? 0) + 1) < 1e-9, "satış etkisi");
assert(impact(100, 100, null, null, 1).buy_price === null, "quoter yok → null");

const r1 = await handler(new Request("https://x/stonk-note?ticker=NVDAc"));
assert(r1.status === 200, "200 bekleniyor");
const j = await r1.json();
assert(j.token.symbol === "NVDAc" && j.token.underlying_ticker === "NVDA", "token");
assert(j.nav_gap.nav_price > 0 && j.nav_gap.status === "no_market_price", "nav gap");
assert(j.nav_gap.venues && Object.keys(j.nav_gap.venues).length === 0 && j.nav_gap.venue_divergence_pct === null, "çapraz venue: iki venue de yok → boş + sapma null");
assert(j.evidence.length > 0 && j.evidence.every((e: any) => e.url && e.published_at && e.source), "kanıt");
assert(j.disclaimer.includes("Not financial advice"), "disclaimer");

const r2 = await handler(new Request("https://x/stonk-note?ticker=NVDAc&format=md"));
assert(r2.headers.get("content-type")?.startsWith("text/markdown"), "md content-type");
assert((await r2.text()).includes("# NVDAc"), "md başlık");

assert((await handler(new Request("https://x/stonk-note"))).status === 400, "400 ticker yok");
assert((await handler(new Request("https://x/stonk-note?ticker=NOPEc"))).status === 404, "404 bilinmeyen");

console.log(`OK — handler duman testi geçti (${j.evidence.length} kanıt, en yüksek puan ${j.evidence[0].score})`);
