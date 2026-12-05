/**
 * Stonk Scout — Bankr x402 Cloud handler TASLAĞI (DEPLOY EDİLMEDİ).
 *
 * Docs: https://docs.bankr.bot/x402-cloud/overview , /x402-cloud/quick-start
 * Bankr sözleşmesi: `export default async function handler(req: Request): Promise<Response>`
 * Ödeme katmanını (402 + USDC/Base) Bankr sarar; burada x402/cüzdan/imza kodu YOKTUR.
 * Her zaman `Response` döndürülmeli (düz nesne → boş 500, çağıran ücretlendirilmez).
 *
 * Python paketinin (stonk_scout) mantığının hafif bir TypeScript portu:
 *   GET ?ticker=NVDAc[&format=md|json][&days=7]
 *   → Coinbase Tokenized Stocks API (anahtarsız) + Google News RSS + (varsa) FD /news
 *   → NAV gap (piyasa fiyatı: Aerodrome + Uniswap v3 USDC havuzları, çapraz venue;
 *     salt okunur eth_call; bkz. aerodrome.ts, uniswap.ts)
 *   → puanlanmış, tarihli, kaynaklı not + "Not financial advice, research only".
 *
 * Ortam değişkenleri (isteğe bağlı): FINANCIAL_DATASETS_API_KEY, STONK_SCOUT_BASE_RPC
 * Yerel deneme: `node --experimental-strip-types x402/local_test.ts`
 */

import { aerodromePrice, DEFAULT_BASE_RPC, type AerodromeQuote } from "./aerodrome.ts";
import { uniswapPrice, type UniswapQuote, type ImpactQuote } from "./uniswap.ts";

const CB_URL = "https://api.coinbase.com/v1/tokenized-stocks";
const FD_URL = "https://api.financialdatasets.ai";
const DISCLAIMER = "Not financial advice, research only. / Yatırım tavsiyesi değildir, yalnızca araştırmadır.";
const TICKER_RE = /^[A-Za-z0-9.]{1,12}$/;

type Token = {
  contract_address: string;
  symbol: string;
  name: string;
  isin?: string;
  adgm_isin?: string;
  multiplier?: number;
  total_supply?: number;
  nav_price?: number;
  nav_price_updated_at?: string;
};

type Evidence = { title: string; url: string; source: string; published_at: string; provider: string };
type Scored = Evidence & { novelty: number; impact: number; score: number; tags: string[] };

// Bellek içi önbellek (sıcak örnekte istekler arası kalabilir; garanti değil).
let tokenCache: { at: number; tokens: Token[] } | null = null;
const TOKEN_TTL_MS = 5 * 60 * 1000;

async function getJson(url: string, headers: Record<string, string> = {}): Promise<any> {
  const r = await fetch(url, { headers: { "User-Agent": "StonkScout/0.1 (research-only)", ...headers } });
  if (!r.ok) throw new Error(`HTTP ${r.status} ${url}`);
  return r.json();
}

export async function listTokens(): Promise<Token[]> {
  if (tokenCache && Date.now() - tokenCache.at < TOKEN_TTL_MS) return tokenCache.tokens;
  const tokens: Token[] = [];
  let pageToken: string | undefined;
  for (let i = 0; i < 20; i++) {
    const u = new URL(CB_URL);
    u.searchParams.set("page_size", "1000");
    if (pageToken) u.searchParams.set("page_token", pageToken);
    const data = await getJson(u.toString());
    tokens.push(...(data.tokens ?? []));
    pageToken = data.next_page_token;
    if (!pageToken) break;
  }
  tokenCache = { at: Date.now(), tokens };
  return tokens;
}

function underlying(symbol: string): string {
  return symbol.endsWith("c") ? symbol.slice(0, -1) : symbol;
}

function decodeXml(s: string): string {
  return s
    .replace(/<!\[CDATA\[([\s\S]*?)\]\]>/g, "$1")
    .replace(/&amp;/g, "&").replace(/&lt;/g, "<").replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"').replace(/&#39;/g, "'");
}

export function parseRss(xml: string, sinceMs: number): Evidence[] {
  const out: Evidence[] = [];
  for (const m of xml.matchAll(/<item>([\s\S]*?)<\/item>/g)) {
    const block = m[1];
    const pick = (tag: string) => block.match(new RegExp(`<${tag}[^>]*>([\\s\\S]*?)</${tag}>`))?.[1];
    let title = decodeXml(pick("title") ?? "").trim();
    const link = decodeXml(pick("link") ?? "").trim();
    const pub = pick("pubDate");
    const source = decodeXml(pick("source") ?? "Google News").trim();
    if (!title || !link || !pub) continue; // tarihsiz/kaynaksız kanıt alınmaz
    const t = Date.parse(pub);
    if (Number.isNaN(t) || t < sinceMs) continue;
    if (title.endsWith(` - ${source}`)) title = title.slice(0, -(source.length + 3));
    out.push({ title, url: link, source, published_at: new Date(t).toISOString(), provider: "google_news_rss" });
  }
  return out;
}

async function googleNews(company: string, ticker: string, days: number, sinceMs: number): Promise<Evidence[]> {
  const name = company.replace(/\b(Inc|Corp|Corporation|Ltd|PLC|Holdings?|Group|Co)\b\.?,?/g, "").trim();
  const q = `${name ? `"${name}" OR ` : ""}${ticker} stock when:${days}d`;
  const u = `https://news.google.com/rss/search?q=${encodeURIComponent(q)}&hl=en-US&gl=US&ceid=US:en`;
  const r = await fetch(u, { headers: { "User-Agent": "Mozilla/5.0 StonkScout/0.1" } });
  if (!r.ok) throw new Error(`google news HTTP ${r.status}`);
  return parseRss(await r.text(), sinceMs);
}

async function fdNews(ticker: string, sinceMs: number): Promise<Evidence[] | null> {
  const key = (globalThis as any).process?.env?.FINANCIAL_DATASETS_API_KEY;
  if (!key) return null; // anahtar yoksa zarifçe atla
  const data = await getJson(`${FD_URL}/news?ticker=${encodeURIComponent(ticker)}&limit=10`, { "X-API-KEY": key });
  return (data.news ?? [])
    .filter((n: any) => n.url && n.title && Date.parse(n.date) >= sinceMs)
    .map((n: any) => ({ title: n.title, url: n.url, source: n.source ?? "Financial Datasets",
      published_at: new Date(Date.parse(n.date)).toISOString(), provider: "financial_datasets_news" }));
}

// --- puanlama (Python scorer.py'nin sadeleştirilmiş eşi) ---------------------
const PATTERNS: [RegExp, number, string][] = [
  [/\b(earnings|quarterly results|eps|beats?|misses?)\b/i, 0.9, "earnings"],
  [/\b(guidance|outlook|forecast)\b/i, 0.85, "guidance"],
  [/\b(acquir\w*|merger|buyout|takeover)\b/i, 0.85, "m&a"],
  [/\b(sec|doj|ftc|antitrust|lawsuit|probe|investigation|export control|tariff)\b/i, 0.8, "regulatory_legal"],
  [/\b(stock split|split|dividend|buyback)\b/i, 0.75, "capital_return"],
  [/\b(ceo|cfo|resign\w*|steps? down|appoint\w*)\b/i, 0.65, "management"],
  [/\b(downgrade[sd]?|upgrade[sd]?|price target)\b/i, 0.6, "analyst"],
  [/\b(plunge[sd]?|soar\w*|surge[sd]?|tumble[sd]?|rall(y|ies)|sell-?off|selloff|climb\w*|jump\w*|slid\w*|slip\w*|drop\w*|52-week)\b/i, 0.55, "price_move"],
];
const TIERS: [string, number][] = [["reuters", 1], ["bloomberg", 1], ["wall street journal", 1], ["financial times", 1],
  ["cnbc", 0.9], ["barron", 0.85], ["marketwatch", 0.8], ["yahoo", 0.75], ["benzinga", 0.6], ["motley fool", 0.5]];

const words = (s: string) => new Set((s.toLowerCase().match(/[a-z0-9]+/g) ?? []).filter((w) => w.length > 2));
function jaccard(a: string, b: string): number {
  const A = words(a), B = words(b);
  if (!A.size || !B.size) return 0;
  let inter = 0;
  A.forEach((w) => { if (B.has(w)) inter++; });
  return inter / (A.size + B.size - inter);
}

export function score(items: Evidence[], nowMs: number): Scored[] {
  const asc = [...items].sort((a, b) => Date.parse(a.published_at) - Date.parse(b.published_at));
  const out: Scored[] = [];
  asc.forEach((e, i) => {
    const ageH = Math.max((nowMs - Date.parse(e.published_at)) / 3.6e6, 0);
    let novelty = Math.pow(0.5, ageH / 48);
    const maxSim = Math.max(0, ...asc.slice(0, i).map((p) => jaccard(e.title, p.title)));
    novelty *= maxSim >= 0.6 ? 0.25 : 1 - 0.5 * maxSim;
    const hits = PATTERNS.filter(([re]) => re.test(e.title));
    const eventW = hits.length ? Math.min(Math.max(...hits.map((h) => h[1])) + 0.05 * (hits.length - 1), 1) : 0.3;
    const src = TIERS.find(([k]) => e.source.toLowerCase().includes(k))?.[1] ?? 0.6;
    const impact = Math.min(eventW * (0.5 + 0.5 * src) * (0.7 + 0.3 * 0.6), 1);
    const r3 = (x: number) => Math.round(x * 1000) / 1000;
    out.push({ ...e, novelty: r3(novelty), impact: r3(impact), score: r3(0.4 * novelty + 0.6 * impact), tags: hits.map((h) => h[2]) });
  });
  return out.sort((a, b) => b.score - a.score);
}

type VenueEntry = {
  price: number;
  premium_pct: number;
  tvl: number;
  depth_1pct: number;
  impact_100: ImpactQuote | null;
  impact_1000: ImpactQuote | null;
  pool: string;
  source: string;
};

const pct2 = (price: number, nav: number) => Math.round(((price - nav) / nav) * 100 * 100) / 100;

function venueEntry(q: AerodromeQuote | UniswapQuote, nav: number, source: string): VenueEntry {
  const quotes = (q as UniswapQuote).quotes ?? {};
  return {
    price: q.price,
    premium_pct: pct2(q.price, nav),
    tvl: q.tvlUsd,
    depth_1pct: q.depth1pctUsd,
    impact_100: quotes["100"] ?? null,
    impact_1000: quotes["1000"] ?? null,
    pool: q.pool,
    source,
  };
}

async function navGap(t: Token, nowMs: number) {
  const nav = t.nav_price ?? null;
  const at = t.nav_price_updated_at ?? null;
  const ageH = at ? (nowMs - Date.parse(at)) / 3.6e6 : null;
  const base = {
    nav_price: nav,
    nav_updated_at: at,
    nav_age_hours: ageH === null ? null : Math.round(ageH * 10) / 10,
    nav_stale: ageH === null || ageH > 72,
  };
  if (nav === null) return { ...base, market_price: null, premium_pct: null, status: "no_nav", market_note: "API bu token için nav_price vermiyor" };
  const rpcUrl = (globalThis as any).process?.env?.STONK_SCOUT_BASE_RPC || DEFAULT_BASE_RPC;
  // Çapraz venue: Aerodrome + Uniswap paralel; tek venue hatası notu düşürmez.
  // Birincil fiyat ilk cevap veren venue'nindir (Aerodrome öncelikli; mevcut davranış korunur).
  const [aRes, uRes] = await Promise.allSettled([
    aerodromePrice(t.contract_address, 8, rpcUrl),
    uniswapPrice(t.contract_address, 8, rpcUrl),
  ]);
  const a = aRes.status === "fulfilled" ? aRes.value : { quote: null, note: String(aRes.reason) };
  const u = uRes.status === "fulfilled" ? uRes.value : { quote: null, note: String(uRes.reason) };
  const venues: Record<string, VenueEntry> = {};
  if (a.quote) venues.aerodrome = venueEntry(a.quote, nav, `aerodrome:${a.quote.pool}`);
  if (u.quote) venues.uniswap = venueEntry(u.quote, nav, `uniswap:${u.quote.pool}`);
  const primary = a.quote ?? u.quote;
  if (!primary) {
    return {
      ...base, market_price: null, premium_pct: null, status: "no_market_price",
      market_note: `Hiçbir venue fiyat vermedi — aerodrome: ${a.note}; uniswap: ${u.note}`,
      venues, venue_divergence_pct: null,
    };
  }
  const primaryName = a.quote ? "aerodrome" : "uniswap";
  const other = primaryName === "aerodrome" ? u.quote : a.quote;
  const divergence = other ? Math.round(((other.price - primary.price) / primary.price) * 100 * 100) / 100 : null;
  let note = primary.note;
  if (other && divergence !== null) {
    const parts = Object.entries(venues).map(([n, v]) => `${n} $${v.price.toFixed(4)}`).join("; ");
    note = `Çapraz venue: ${parts}; sapma %${divergence >= 0 ? "+" : ""}${divergence.toFixed(2)} (birincil: ${primaryName}). ` + note;
  }
  return {
    ...base,
    market_price: primary.price,
    market_source: `${primaryName}:${primary.pool}`,
    market_as_of: new Date(primary.timestamp * 1000).toISOString(),
    market_liquidity_usd: primary.tvlUsd,
    market_depth_1pct_usd: primary.depth1pctUsd,
    premium_pct: pct2(primary.price, nav),
    status: "ok",
    market_note: note,
    venues,
    venue_divergence_pct: divergence,
  };
}

function toMarkdown(note: any): string {
  const t = note.token, g = note.nav_gap;
  const rows = note.evidence.slice(0, 10).map((e: Scored, i: number) =>
    `| ${i + 1} | ${e.published_at.slice(0, 16).replace("T", " ")} | [${e.title.replace(/\|/g, "\\|")}](${e.url}) | ${e.source} | ${e.score} | ${e.tags.join(", ") || "—"} |`);
  return [
    `# ${t.symbol} — ${t.name}: araştırma notu`, "", `> **${DISCLAIMER}**`, "",
    `- Oluşturulma: ${note.generated_at}`,
    `- Dayanak: ${t.underlying_ticker} · ISIN ${t.isin ?? "—"} · Kontrat \`${t.contract_address}\``,
    `- NAV: ${g.nav_price ?? "—"} (güncelleme ${g.nav_updated_at ?? "—"}) · Piyasa: ${g.market_price ?? "—"} · Prim/iskonto: ${g.premium_pct === null || g.premium_pct === undefined ? `n/a (${g.status})` : `${g.premium_pct > 0 ? "+" : ""}${g.premium_pct}%`}`,
    ...(g.venues?.aerodrome && g.venues?.uniswap
      ? [`- Çapraz venue: Aerodrome $${g.venues.aerodrome.price.toFixed(4)} (${g.venues.aerodrome.premium_pct > 0 ? "+" : ""}${g.venues.aerodrome.premium_pct}%) · Uniswap $${g.venues.uniswap.price.toFixed(4)} (${g.venues.uniswap.premium_pct > 0 ? "+" : ""}${g.venues.uniswap.premium_pct}%) · sapma ${g.venue_divergence_pct > 0 ? "+" : ""}${g.venue_divergence_pct}%`]
      : []), "",
    "| # | Tarih (UTC) | Başlık | Kaynak | Puan | Etiketler |", "|---|---|---|---|---|---|", ...rows, "",
    ...note.warnings.map((w: string) => `- ⚠️ ${w}`), "", `_${DISCLAIMER}_`,
  ].join("\n");
}

export default async function handler(req: Request): Promise<Response> {
  try {
    const url = new URL(req.url);
    const symbol = (url.searchParams.get("ticker") ?? "").trim();
    const format = url.searchParams.get("format") === "md" ? "md" : "json";
    const days = Math.min(Math.max(parseInt(url.searchParams.get("days") ?? "7", 10) || 7, 1), 30);
    if (!TICKER_RE.test(symbol)) {
      return Response.json({ error: "ticker gerekli, ör. ?ticker=NVDAc" }, { status: 400 });
    }
    const tokens = await listTokens();
    const t = tokens.find((x) => x.symbol === symbol) ??
      tokens.find((x) => x.contract_address.toLowerCase() === symbol.toLowerCase());
    if (!t) {
      // 4xx → Bankr "settle-after-response" gereği çağıran ücretlendirilmez
      return Response.json({ error: `${symbol} bulunamadı (büyük/küçük harf duyarlı, ör. NVDAc)` }, { status: 404 });
    }
    const nowMs = Date.now();
    const sinceMs = nowMs - days * 864e5;
    const ticker = underlying(t.symbol);
    const warnings: string[] = [];
    const gap = await navGap(t, nowMs);
    if (gap.status !== "ok") warnings.push(`NAV gap: ${gap.market_note}`);
    const results = await Promise.allSettled([googleNews(t.name, ticker, days, sinceMs), fdNews(ticker, sinceMs)]);
    const evidence: Evidence[] = [];
    const seen = new Set<string>();
    results.forEach((r, i) => {
      const name = i === 0 ? "google_news_rss" : "financial_datasets_news";
      if (r.status === "rejected") { warnings.push(`${name}: ${String(r.reason)}`); return; }
      if (r.value === null) { warnings.push(`${name}: atlandı (anahtar yok)`); return; }
      for (const e of r.value) if (!seen.has(e.url)) { seen.add(e.url); evidence.push(e); }
    });
    const note = {
      schema: "stonk_scout.note/v1",
      generated_at: new Date(nowMs).toISOString(),
      lookback_days: days,
      token: { ...t, underlying_ticker: ticker },
      nav_gap: gap,
      evidence: score(evidence, nowMs),
      sources: [CB_URL, `https://basescan.org/token/${t.contract_address}`],
      warnings,
      disclaimer: DISCLAIMER,
    };
    if (format === "md") {
      return new Response(toMarkdown(note), { headers: { "content-type": "text/markdown; charset=utf-8" } });
    }
    return Response.json(note);
  } catch (err) {
    // 5xx → ödeme alınmaz
    return Response.json({ error: "upstream hata", detail: String(err) }, { status: 502 });
  }
}
