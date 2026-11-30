/**
 * Handler'ın yerel duman testi — ağ YOK, `fetch` sahte. Deploy/ödeme yok.
 * Çalıştır: node --experimental-strip-types x402/local_test.ts
 */
import { readFileSync } from "node:fs";
import handler from "./handler.ts";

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

const r1 = await handler(new Request("https://x/stonk-note?ticker=NVDAc"));
assert(r1.status === 200, "200 bekleniyor");
const j = await r1.json();
assert(j.token.symbol === "NVDAc" && j.token.underlying_ticker === "NVDA", "token");
assert(j.nav_gap.nav_price > 0 && j.nav_gap.status === "no_market_price", "nav gap");
assert(j.evidence.length > 0 && j.evidence.every((e: any) => e.url && e.published_at && e.source), "kanıt");
assert(j.disclaimer.includes("Not financial advice"), "disclaimer");

const r2 = await handler(new Request("https://x/stonk-note?ticker=NVDAc&format=md"));
assert(r2.headers.get("content-type")?.startsWith("text/markdown"), "md content-type");
assert((await r2.text()).includes("# NVDAc"), "md başlık");

assert((await handler(new Request("https://x/stonk-note"))).status === 400, "400 ticker yok");
assert((await handler(new Request("https://x/stonk-note?ticker=NOPEc"))).status === 404, "404 bilinmeyen");

console.log(`OK — handler duman testi geçti (${j.evidence.length} kanıt, en yüksek puan ${j.evidence[0].score})`);
