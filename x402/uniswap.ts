/**
 * Uniswap v3 (Base) havuz keşfi ve fiyat okuma — yalnızca salt okunur `eth_call`.
 * Python `stonk_scout/uniswap.py`'nin bağımlılıksız TypeScript portu (Bankr x402 handler için).
 * ABI yardımcıları ve fiyat matematiği `aerodrome.ts`'ten ithal edilir (kopya yok).
 *
 * Adresler (Python tarafında doğrulandı, bkz. uniswap.py başlığı):
 * - Uniswap v3 Factory (Base): 0x33128a8fC17869897dcE68Ed026d694621f6FDfD
 * - QuoterV2 (Base): 0x3d4e44Eb1374240CE5F1B871ab261CD16335B76a
 *
 * KRİTİK: QuoterV2.quoteExactInputSingle struct'ı **fee (uint24)** kullanır;
 * Aerodrome Slipstream quoter'ı tickSpacing (int24) kullanır — seçici ve
 * encoding ayrıdır, karıştırma (0xc6a5026a ≠ 0x9e7defe6).
 */

import {
  USDC_BASE, USDC_DECIMALS, DEFAULT_BASE_RPC, DEFAULT_MIN_TVL_USD,
  encAddress, encInt, words, decUint, decAddress, isZeroAddress,
  priceFromSqrt, clVirtualUsdc, depthForMove, rpcBatch, ethCallMany,
} from "./aerodrome.ts";

export const UNISWAP_V3_FACTORY = "0x33128a8fC17869897dcE68Ed026d694621f6FDfD";
export const QUOTER_V2 = "0x3d4e44Eb1374240CE5F1B871ab261CD16335B76a";
export const FACTORY_LABEL = "uniswap-v3";
// Uniswap v3 standart ücret kademeleri (1e6 = %100): %0.01, %0.05, %0.3, %1
export const FEE_TIERS = [100, 500, 3000, 10000];
export const QUOTE_SIZES_USD = [100, 1000];

export const SEL_U = {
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
export type ImpactQuote = {
  buy_price: number | null;
  sell_price: number | null;
  buy_impact_pct: number | null;
  sell_impact_pct: number | null;
};

export function impact(usd: number, mid: number, tokOut: number | null, usdcOut: number | null, sellTok: number): ImpactQuote {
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
export function encodeQuoteCall(tokenIn: string, tokenOut: string, amountIn: bigint, fee: number): string {
  return SEL_U.quoteExactInputSingle + encAddress(tokenIn) + encAddress(tokenOut) + encInt(amountIn) + encInt(fee) + encInt(0);
}

// --- okuyucu ------------------------------------------------------------------
export type UniswapPoolReading = {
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

export type UniswapQuote = {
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

export class UniswapReader {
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
export async function uniswapPrice(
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
