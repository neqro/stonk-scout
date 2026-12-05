/**
 * Stonk Scout — Bankr x402 Cloud servisi (stonk-note).
 * Tek dosya: handler.ts + aerodrome.ts + uniswap.ts birleştirildi (deploy artefaktı).
 * Kaynak: x402/handler.ts, x402/aerodrome.ts ve x402/uniswap.ts — değişiklikleri orada yapıp burayı yenileyin.
 * Ödeme katmanını Bankr sarar; burada x402/cüzdan/imza kodu YOKTUR. Her zaman Response döner.
 * Ortam değişkenleri (isteğe bağlı): FINANCIAL_DATASETS_API_KEY, STONK_SCOUT_BASE_RPC
 */


const USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913";
const USDC_DECIMALS = 6;
const V2_FACTORY = "0x420DD381b31aEf6683db6B902084cB0FFECe40Da";
const CL_FACTORIES: Record<string, string> = {
  "slipstream-initial": "0x5e7BB104d84c7CB9B682AaC2F3d509f5F406809A",
  "slipstream-gaugecaps": "0xaDe65c38CD4849aDBA595a4323a8C7DdfE89716a",
  "slipstream-gaugev3": "0xf8f2eB4940CFE7d13603DDDD87f123820Fc061Ef",
};
const DEFAULT_TICK_SPACINGS = [1, 10, 50, 80, 100, 150, 200, 500, 2000];
const DEFAULT_BASE_RPC = "https://mainnet.base.org";
const DEFAULT_MIN_TVL_USD = 100;

const SEL = {
  decimals: "0x313ce567",
  token0: "0x0dfe1681",
  token1: "0xd21220a7",
  slot0: "0x3850c7bd",
  liquidity: "0x1a686502",
  fee: "0xddca3f43",
  getReserves: "0x0902f1ac",
  balanceOf: "0x70a08231",
  tickSpacings: "0x9cbbbe86",
  getPoolCl: "0x28af8d0b",
  getPoolV2: "0x79bc57d5",
} as const;

const ALLOWED_METHODS = new Set(["eth_call", "eth_getBlockByNumber"]);

// --- ABI yardımcıları --------------------------------------------------------
const encAddress = (a: string) => a.toLowerCase().replace(/^0x/, "").padStart(64, "0");
const encInt = (v: number | bigint) => {
  const b = BigInt(v);
  return (b < 0n ? (1n << 256n) + b : b).toString(16).padStart(64, "0");
};
const encBool = (b: boolean) => encInt(b ? 1 : 0);

function words(hex: string): bigint[] {
  const h = hex.replace(/^0x/, "");
  const out: bigint[] = [];
  for (let i = 0; i + 64 <= h.length; i += 64) out.push(BigInt("0x" + h.slice(i, i + 64)));
  return out;
}
const decUint = (hex: string) => words(hex)[0] ?? 0n;
const decAddress = (hex: string) => "0x" + hex.replace(/^0x/, "").slice(-40);
const isZeroAddress = (a: string) => /^0x0{40}$/i.test(a);

// --- fiyat matematiği (Python ile birebir) -----------------------------------
function priceFromSqrt(sqrtPriceX96: bigint, usdcIsToken0: boolean, decStock: number, decUsdc = USDC_DECIMALS): number {
  const s = Number(sqrtPriceX96) / 2 ** 96;
  const pRaw = s * s; // token1_raw / token0_raw
  if (pRaw === 0) return 0;
  const usdcPerStockRaw = usdcIsToken0 ? 1 / pRaw : pRaw;
  return usdcPerStockRaw * 10 ** (decStock - decUsdc);
}

function priceFromReserves(r0: bigint, r1: bigint, usdcIsToken0: boolean, decStock: number, decUsdc = USDC_DECIMALS): number | null {
  const [usdcRaw, stockRaw] = usdcIsToken0 ? [r0, r1] : [r1, r0];
  if (stockRaw === 0n || usdcRaw === 0n) return null;
  return (Number(usdcRaw) / Number(stockRaw)) * 10 ** (decStock - decUsdc);
}

function clVirtualUsdc(liquidity: bigint, sqrtPriceX96: bigint, usdcIsToken0: boolean, decUsdc = USDC_DECIMALS): number {
  if (sqrtPriceX96 === 0n) return 0;
  const s = Number(sqrtPriceX96) / 2 ** 96;
  const raw = usdcIsToken0 ? Number(liquidity) / s : Number(liquidity) * s;
  return raw / 10 ** decUsdc;
}

const depthForMove = (usdcReserve: number, move = 0.01) => usdcReserve * (Math.sqrt(1 + move) - 1);

// --- salt okunur RPC ----------------------------------------------------------
type RpcResult = string | Error;

async function rpcBatch(rpcUrl: string, calls: { method: string; params: unknown[] }[]): Promise<RpcResult[]> {
  for (const c of calls) {
    if (!ALLOWED_METHODS.has(c.method)) throw new Error(`salt okunur ihlali: ${c.method} yasak`);
  }
  const body = calls.map((c, i) => ({ jsonrpc: "2.0", id: i, method: c.method, params: c.params }));
  const r = await fetch(rpcUrl, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!r.ok) throw new Error(`RPC HTTP ${r.status}`);
  const data = (await r.json()) as { id: number; result?: string; error?: { message?: string } }[];
  const byId = new Map(data.map((d) => [d.id, d]));
  return calls.map((_, i) => {
    const d = byId.get(i);
    if (!d) return new Error("RPC yanıtı eksik");
    if (d.error) return new Error(d.error.message ?? "RPC hatası");
    return d.result ?? "";
  });
}

const ethCallMany = (rpcUrl: string, calls: [string, string][], block = "latest") =>
  rpcBatch(rpcUrl, calls.map(([to, data]) => ({ method: "eth_call", params: [{ to, data }, block] })));

// --- okuyucu ------------------------------------------------------------------
type PoolReading = {
  pool: string;
  factory: string;
  kind: "cl" | "v2";
  param: string;
  priceUsd: number | null;
  tvlUsd: number;
  depth1pctUsd: number;
  usable: boolean;
  rejectReason: string;
};

type AerodromeQuote = {
  price: number;
  pool: string;
  factory: string;
  kind: "cl" | "v2";
  param: string;
  tvlUsd: number;
  depth1pctUsd: number;
  block: number;
  timestamp: number;
  note: string;
};

class AerodromeReader {
  private spacings: Record<string, number[]> | null = null;
  private rpcUrl: string;
  private minTvlUsd: number;
  private usdc: string;

  constructor(rpcUrl: string = DEFAULT_BASE_RPC, minTvlUsd: number = DEFAULT_MIN_TVL_USD, usdc: string = USDC_BASE) {
    this.rpcUrl = rpcUrl;
    this.minTvlUsd = minTvlUsd;
    this.usdc = usdc;
  }

  private async tickSpacings(): Promise<Record<string, number[]>> {
    if (this.spacings) return this.spacings;
    const names = Object.keys(CL_FACTORIES);
    const res = await ethCallMany(this.rpcUrl, names.map((n) => [CL_FACTORIES[n], SEL.tickSpacings]));
    const out: Record<string, number[]> = {};
    names.forEach((n, i) => {
      const r = res[i];
      let ts: number[] = [];
      if (typeof r === "string" && r.length >= 130) {
        const w = words(r);
        const len = Number(w[1] ?? 0n);
        ts = w.slice(2, 2 + len).map((x) => Number(x > 2n ** 255n ? x - 2n ** 256n : x));
      }
      out[n] = ts.length ? [...new Set(ts)].sort((a, b) => a - b) : DEFAULT_TICK_SPACINGS;
    });
    this.spacings = out;
    return out;
  }

  private async findPools(token: string) {
    const spacings = await this.tickSpacings();
    const queries: { factory: string; kind: "cl" | "v2"; param: string; to: string; data: string }[] = [];
    for (const [name, fac] of Object.entries(CL_FACTORIES)) {
      for (const ts of spacings[name]) {
        queries.push({ factory: name, kind: "cl", param: String(ts), to: fac, data: SEL.getPoolCl + encAddress(token) + encAddress(this.usdc) + encInt(ts) });
      }
    }
    for (const stable of [false, true]) {
      queries.push({ factory: "v2", kind: "v2", param: stable ? "stable" : "volatile", to: V2_FACTORY, data: SEL.getPoolV2 + encAddress(token) + encAddress(this.usdc) + encBool(stable) });
    }
    const res = await ethCallMany(this.rpcUrl, queries.map((q) => [q.to, q.data]));
    return queries.flatMap((q, i) => {
      const r = res[i];
      if (typeof r !== "string" || r.length < 66) return [];
      const addr = decAddress(r);
      return isZeroAddress(addr) ? [] : [{ ...q, address: addr }];
    });
  }

  private async readPool(
    cand: { factory: string; kind: "cl" | "v2"; param: string; address: string },
    token: string,
    decStock: number,
    block: string,
  ): Promise<PoolReading> {
    const p = cand.address;
    const bal = (who: string) => SEL.balanceOf + encAddress(who);
    const calls: [string, string][] = [[p, SEL.token0], [p, SEL.token1], [this.usdc, bal(p)], [token, bal(p)]];
    if (cand.kind === "cl") calls.push([p, SEL.slot0], [p, SEL.liquidity], [p, SEL.fee]);
    else calls.push([p, SEL.getReserves]);
    const r = await ethCallMany(this.rpcUrl, calls, block);
    for (const x of r.slice(0, 4)) if (x instanceof Error) throw x;
    const t0 = decAddress(r[0] as string).toLowerCase();
    const usdcIsToken0 = t0 === this.usdc.toLowerCase();
    const usdcBal = Number(decUint(r[2] as string)) / 10 ** USDC_DECIMALS;
    const tokBal = Number(decUint(r[3] as string)) / 10 ** decStock;
    const base = { pool: p, factory: cand.factory, kind: cand.kind, param: cand.param, usable: true, rejectReason: "" };
    let reading: PoolReading;
    if (cand.kind === "cl") {
      if (r[4] instanceof Error || r[5] instanceof Error) throw (r[4] instanceof Error ? r[4] : r[5]) as Error;
      const w = words(r[4] as string);
      const sqrtp = w[0] ?? 0n;
      const liq = decUint(r[5] as string);
      const price = sqrtp ? priceFromSqrt(sqrtp, usdcIsToken0, decStock) : null;
      const tvl = usdcBal + tokBal * (price ?? 0);
      const depth = Math.min(depthForMove(clVirtualUsdc(liq, sqrtp, usdcIsToken0)), tvl);
      reading = { ...base, priceUsd: price, tvlUsd: tvl, depth1pctUsd: depth };
      if (liq === 0n) reading = { ...reading, usable: false, rejectReason: "aktif likidite 0" };
    } else {
      if (r[4] instanceof Error) throw r[4];
      const w = words(r[4] as string);
      const [r0, r1] = [w[0] ?? 0n, w[1] ?? 0n];
      const price = priceFromReserves(r0, r1, usdcIsToken0, decStock);
      const usdcRes = Number(usdcIsToken0 ? r0 : r1) / 10 ** USDC_DECIMALS;
      const tvl = usdcBal + tokBal * (price ?? 0);
      reading = { ...base, priceUsd: price, tvlUsd: tvl, depth1pctUsd: Math.min(depthForMove(usdcRes), tvl) };
      if (price === null) reading = { ...reading, usable: false, rejectReason: "rezerv 0" };
    }
    if (reading.usable && reading.tvlUsd < this.minTvlUsd) {
      reading = { ...reading, usable: false, rejectReason: `TVL ${reading.tvlUsd.toFixed(2)} USD < eşik ${this.minTvlUsd}` };
    }
    return reading;
  }

  /** En derin kullanılabilir USDC havuzundan fiyat; yoksa null + neden. */
  async quote(token: string, decFallback = 8): Promise<{ quote: AerodromeQuote | null; note: string }> {
    const [blkRes] = await rpcBatch(this.rpcUrl, [{ method: "eth_getBlockByNumber", params: ["latest", false] }]);
    if (blkRes instanceof Error) throw blkRes;
    const blk = JSON.parse(JSON.stringify(blkRes)) as unknown as { number: string; timestamp: string };
    const blockNum = parseInt(blk.number, 16);
    const timestamp = parseInt(blk.timestamp, 16);
    const tag = blk.number;

    let decStock = decFallback;
    const [decRes] = await ethCallMany(this.rpcUrl, [[token, SEL.decimals]], tag);
    if (typeof decRes === "string" && decRes.length >= 66) decStock = Number(decUint(decRes));

    const readings: PoolReading[] = [];
    const errors: string[] = [];
    for (const cand of await this.findPools(token)) {
      try {
        readings.push(await this.readPool(cand, token, decStock, tag));
      } catch (e) {
        errors.push(`${cand.address}: ${String(e)}`);
      }
    }
    const usable = readings.filter((x) => x.usable && x.priceUsd);
    if (!usable.length) {
      const why = readings.length
        ? readings.map((x) => `${x.pool} (${x.factory}/${x.param}): ${x.rejectReason}`).join("; ")
        : "Aerodrome'da bu token için USDC havuzu bulunamadı";
      return { quote: null, note: why + (errors.length ? " · RPC hataları: " + errors.join("; ") : "") };
    }
    const best = usable.sort((a, b) => b.depth1pctUsd - a.depth1pctUsd || b.tvlUsd - a.tvlUsd)[0];
    const label = best.kind === "cl" ? `tick spacing ${best.param}` : best.param;
    return {
      quote: {
        price: best.priceUsd as number,
        pool: best.pool,
        factory: best.factory,
        kind: best.kind,
        param: best.param,
        tvlUsd: best.tvlUsd,
        depth1pctUsd: best.depth1pctUsd,
        block: blockNum,
        timestamp,
        note: `Aerodrome ${best.factory} ${label} havuzu ${best.pool}; TVL ≈ $${Math.round(best.tvlUsd).toLocaleString("en-US")}, %1 derinlik ≈ $${Math.round(best.depth1pctUsd).toLocaleString("en-US")}; blok ${blockNum}. Havuz fiyatı spot orta fiyattır, işlem fiyatı değildir.`,
      },
      note: "",
    };
  }
}

/** Handler için kolay yol: hata durumunda fırlatmaz, null + neden döner. */
async function aerodromePrice(
  tokenAddress: string,
  decFallback = 8,
  rpcUrl: string = DEFAULT_BASE_RPC,
): Promise<{ quote: AerodromeQuote | null; note: string }> {
  try {
    return await new AerodromeReader(rpcUrl).quote(tokenAddress, decFallback);
  } catch (e) {
    return { quote: null, note: `Base RPC okunamadı (${String(e)}); piyasa fiyatı yok` };
  }
}

// --- uniswap -----------------------------------------------------------------
const UNISWAP_V3_FACTORY = "0x33128a8fC17869897dcE68Ed026d694621f6FDfD";
const QUOTER_V2 = "0x3d4e44Eb1374240CE5F1B871ab261CD16335B76a";
const FACTORY_LABEL = "uniswap-v3";
// Uniswap v3 standart ücret kademeleri (1e6 = %100): %0.01, %0.05, %0.3, %1
const FEE_TIERS = [100, 500, 3000, 10000];
const QUOTE_SIZES_USD = [100, 1000];

const SEL_U = {
  decimals: "0x313ce567",
  token0: "0x0dfe1681",
  token1: "0xd21220a7",
  slot0: "0x3850c7bd",
  liquidity: "0x1a686502",
  fee: "0xddca3f43",
  balanceOf: "0x70a08231",
  getPool: "0x1698ee82", // getPool(address,address,uint24)
  // DİKKAT: fee uint24 (Aerodrome Slipstream'de int24 tickSpacing — farklı seçici)
  quoteExactInputSingle: "0xc6a5026a", // quoteExactInputSingle((address,address,uint256,uint24,uint160))
} as const;

// --- fiyat etkisi (Python aerodrome._impact ile birebir) ---------------------
type ImpactQuote = {
  buy_price: number | null;
  sell_price: number | null;
  buy_impact_pct: number | null;
  sell_impact_pct: number | null;
};

function impact(usd: number, mid: number, tokOut: number | null, usdcOut: number | null, sellTok: number): ImpactQuote {
  const buy = tokOut ? usd / tokOut : null;
  const sell = usdcOut !== null && sellTok ? usdcOut / sellTok : null;
  return {
    buy_price: buy,
    sell_price: sell,
    buy_impact_pct: buy ? (buy / mid - 1) * 100 : null,
    sell_impact_pct: sell !== null ? (sell / mid - 1) * 100 : null,
  };
}

/** QuoterV2 çağrı verisi: seçici + (tokenIn, tokenOut, amountIn, fee uint24, sqrtPriceLimitX96=0). */
function encodeQuoteCall(tokenIn: string, tokenOut: string, amountIn: bigint, fee: number): string {
  return SEL_U.quoteExactInputSingle + encAddress(tokenIn) + encAddress(tokenOut) + encInt(amountIn) + encInt(fee) + encInt(0);
}

// --- okuyucu ------------------------------------------------------------------
type UniswapPoolReading = {
  pool: string;
  fee: number;
  priceUsd: number | null;
  tvlUsd: number;
  depth1pctUsd: number;
  activeLiquidity: bigint;
  usable: boolean;
  rejectReason: string;
  quotes: Record<string, ImpactQuote>;
};

type UniswapQuote = {
  price: number;
  pool: string;
  fee: number;
  tvlUsd: number;
  depth1pctUsd: number;
  quotes: Record<string, ImpactQuote>;
  block: number;
  timestamp: number;
  note: string;
};

class UniswapReader {
  private rpcUrl: string;
  private minTvlUsd: number;
  private usdc: string;
  private factory: string;
  private quoter: string;

  constructor(
    rpcUrl: string = DEFAULT_BASE_RPC,
    minTvlUsd: number = DEFAULT_MIN_TVL_USD,
    usdc: string = USDC_BASE,
    factory: string = UNISWAP_V3_FACTORY,
    quoter: string = QUOTER_V2,
  ) {
    this.rpcUrl = rpcUrl;
    this.minTvlUsd = minTvlUsd;
    this.usdc = usdc;
    this.factory = factory;
    this.quoter = quoter;
  }

  private async findPools(token: string): Promise<{ fee: number; address: string }[]> {
    const res = await ethCallMany(
      this.rpcUrl,
      FEE_TIERS.map((fee) => [this.factory, SEL_U.getPool + encAddress(token) + encAddress(this.usdc) + encInt(fee)] as [string, string]),
    );
    return FEE_TIERS.flatMap((fee, i) => {
      const r = res[i];
      if (typeof r !== "string" || r.length < 66) return [];
      const addr = decAddress(r);
      return isZeroAddress(addr) ? [] : [{ fee, address: addr }];
    });
  }

  private async readPool(
    cand: { fee: number; address: string },
    token: string,
    decStock: number,
    block: string,
  ): Promise<UniswapPoolReading> {
    const p = cand.address;
    const bal = (who: string) => SEL_U.balanceOf + encAddress(who);
    const calls: [string, string][] = [
      [p, SEL_U.token0], [p, SEL_U.token1], [this.usdc, bal(p)], [token, bal(p)],
      [p, SEL_U.slot0], [p, SEL_U.liquidity], [p, SEL_U.fee],
    ];
    const r = await ethCallMany(this.rpcUrl, calls, block);
    for (const x of r.slice(0, 4)) if (x instanceof Error) throw x;
    const t0 = decAddress(r[0] as string).toLowerCase();
    const t1 = decAddress(r[1] as string).toLowerCase();
    const pair = new Set([t0, t1]);
    if (!pair.has(token.toLowerCase()) || !pair.has(this.usdc.toLowerCase())) {
      throw new Error(`havuz ${p} token çifti beklenmedik: ${t0}/${t1}`);
    }
    const usdcIsToken0 = t0 === this.usdc.toLowerCase();
    const usdcBal = Number(decUint(r[2] as string)) / 10 ** USDC_DECIMALS;
    const tokBal = Number(decUint(r[3] as string)) / 10 ** decStock;
    if (r[4] instanceof Error || r[5] instanceof Error) throw (r[4] instanceof Error ? r[4] : r[5]) as Error;
    const w = words(r[4] as string);
    const sqrtp = w[0] ?? 0n;
    const liq = decUint(r[5] as string);
    const price = sqrtp ? priceFromSqrt(sqrtp, usdcIsToken0, decStock) : null;
    const tvl = usdcBal + tokBal * (price ?? 0);
    const depth = Math.min(depthForMove(clVirtualUsdc(liq, sqrtp, usdcIsToken0)), tvl);
    let reading: UniswapPoolReading = {
      pool: p, fee: cand.fee, priceUsd: price, tvlUsd: tvl, depth1pctUsd: depth,
      activeLiquidity: liq, usable: true, rejectReason: "", quotes: {},
    };
    if (liq === 0n) reading = { ...reading, usable: false, rejectReason: "aktif likidite 0 (fiyat aralık dışı/boş havuz)" };
    if (reading.usable && reading.tvlUsd < this.minTvlUsd) {
      reading = { ...reading, usable: false, rejectReason: `TVL ${reading.tvlUsd.toFixed(2)} USD < eşik ${this.minTvlUsd}` };
    }
    return reading;
  }

  /** USD boyutlu alış (USDC→token) ve satış (token→USDC) için efektif fiyat + mid'e göre etki %.
   *  QuoterV2 yalnızca eth_call ile simüle edilir; zincire hiçbir şey yazılmaz. */
  async quoteImpact(
    reading: UniswapPoolReading,
    token: string,
    decStock: number,
    block: string,
    sizes: number[] = QUOTE_SIZES_USD,
  ): Promise<Record<string, ImpactQuote>> {
    const mid = reading.priceUsd;
    if (!mid) return {};
    const calls: [string, string][] = [];
    const plan: { usd: number; buyIn: bigint; sellIn: bigint }[] = [];
    for (const usd of sizes) {
      const buyIn = BigInt(Math.round(usd * 10 ** USDC_DECIMALS));
      const sellIn = BigInt(Math.round((usd / mid) * 10 ** decStock));
      calls.push([this.quoter, encodeQuoteCall(this.usdc, token, buyIn, reading.fee)]);
      calls.push([this.quoter, encodeQuoteCall(token, this.usdc, sellIn, reading.fee)]);
      plan.push({ usd, buyIn, sellIn });
    }
    const res = await ethCallMany(this.rpcUrl, calls, block);
    const out: Record<string, ImpactQuote> = {};
    plan.forEach(({ usd, sellIn }, k) => {
      const b = res[2 * k], sl = res[2 * k + 1];
      // QuoterV2 dönüşü: (amountOut, sqrtPriceX96After, ticksCrossed, gasEstimate) — ilk kelime amountOut
      const tokOut = typeof b === "string" && b.length >= 66 ? Number(decUint(b)) / 10 ** decStock : null;
      const usdcOut = typeof sl === "string" && sl.length >= 66 ? Number(decUint(sl)) / 10 ** USDC_DECIMALS : null;
      out[String(usd)] = impact(usd, mid, tokOut, usdcOut, Number(sellIn) / 10 ** decStock);
    });
    return out;
  }

  static best(readings: UniswapPoolReading[]): UniswapPoolReading | null {
    const usable = readings.filter((x) => x.usable && x.priceUsd);
    if (!usable.length) return null;
    return usable.sort((a, b) =>
      (b.activeLiquidity > a.activeLiquidity ? 1 : b.activeLiquidity < a.activeLiquidity ? -1 : 0) ||
      b.depth1pctUsd - a.depth1pctUsd || b.tvlUsd - a.tvlUsd)[0];
  }

  /** Aktif likiditesi en yüksek kullanılabilir USDC havuzundan fiyat; yoksa null + neden. */
  async quote(token: string, decFallback = 8): Promise<{ quote: UniswapQuote | null; note: string }> {
    const [blkRes] = await rpcBatch(this.rpcUrl, [{ method: "eth_getBlockByNumber", params: ["latest", false] }]);
    if (blkRes instanceof Error) throw blkRes;
    const blk = JSON.parse(JSON.stringify(blkRes)) as unknown as { number: string; timestamp: string };
    const blockNum = parseInt(blk.number, 16);
    const timestamp = parseInt(blk.timestamp, 16);
    const tag = blk.number;

    let decStock = decFallback;
    const [decRes] = await ethCallMany(this.rpcUrl, [[token, SEL_U.decimals]], tag);
    if (typeof decRes === "string" && decRes.length >= 66) decStock = Number(decUint(decRes));

    const readings: UniswapPoolReading[] = [];
    const errors: string[] = [];
    for (const cand of await this.findPools(token)) {
      try {
        readings.push(await this.readPool(cand, token, decStock, tag));
      } catch (e) {
        errors.push(`${cand.address}: ${String(e)}`);
      }
    }
    const best = UniswapReader.best(readings);
    if (!best) {
      const why = readings.length
        ? `Uniswap v3 USDC havuzları kullanılamaz durumda: ` +
          readings.map((x) => `${x.pool} (fee ${x.fee}): ${x.rejectReason}`).join("; ")
        : "Uniswap v3'te bu token için USDC havuzu bulunamadı";
      return { quote: null, note: why + (errors.length ? " · RPC hataları: " + errors.join("; ") : "") };
    }
    try {
      best.quotes = await this.quoteImpact(best, token, decStock, tag);
    } catch (e) {
      errors.push(`quoter ${best.pool}: ${String(e)}`);
    }
    const q1k = best.quotes["1000"];
    const f = (v: number | null | undefined) => (v === null || v === undefined ? "n/a" : `${v >= 0 ? "+" : ""}${v.toFixed(2)}%`);
    const impactNote = q1k ? ` $1.000 alış etkisi ${f(q1k.buy_impact_pct)}, satış ${f(q1k.sell_impact_pct)};` : "";
    return {
      quote: {
        price: best.priceUsd as number,
        pool: best.pool,
        fee: best.fee,
        tvlUsd: best.tvlUsd,
        depth1pctUsd: best.depth1pctUsd,
        quotes: best.quotes,
        block: blockNum,
        timestamp,
        note: `Uniswap v3 fee ${best.fee} havuzu ${best.pool}; TVL ≈ $${Math.round(best.tvlUsd).toLocaleString("en-US")}, %1 derinlik ≈ $${Math.round(best.depth1pctUsd).toLocaleString("en-US")};${impactNote} blok ${blockNum}. Havuz fiyatı spot orta fiyattır, işlem fiyatı (kayma/ücret) değildir.`,
      },
      note: errors.length ? "RPC hataları: " + errors.join("; ") : "",
    };
  }
}

/** Handler için kolay yol: hata durumunda fırlatmaz, null + neden döner. */
async function uniswapPrice(
  tokenAddress: string,
  decFallback = 8,
  rpcUrl: string = DEFAULT_BASE_RPC,
): Promise<{ quote: UniswapQuote | null; note: string }> {
  try {
    return await new UniswapReader(rpcUrl).quote(tokenAddress, decFallback);
  } catch (e) {
    return { quote: null, note: `Base RPC okunamadı (${String(e)}); piyasa fiyatı yok` };
  }
}

// --- handler -----------------------------------------------------------------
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

const titleWords = (s: string) => new Set((s.toLowerCase().match(/[a-z0-9]+/g) ?? []).filter((w) => w.length > 2));
function jaccard(a: string, b: string): number {
  const A = titleWords(a), B = titleWords(b);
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
