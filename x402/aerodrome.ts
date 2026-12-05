/**
 * Aerodrome (Base) havuz keşfi ve fiyat okuma — yalnızca salt okunur `eth_call`.
 * Python `stonk_scout/aerodrome.py`'nin bağımlılıksız TypeScript portu (Bankr x402 handler için).
 * Quoter simülasyonu port edilmedi; %1 derinlik tahmini Python ile aynı formülle hesaplanır.
 *
 * Adresler/seçiciler Python tarafında 2026-11-23'te doğrulandı (bkz. aerodrome.py başlığı).
 */

export const USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913";
export const USDC_DECIMALS = 6;
export const V2_FACTORY = "0x420DD381b31aEf6683db6B902084cB0FFECe40Da";
export const CL_FACTORIES: Record<string, string> = {
  "slipstream-initial": "0x5e7BB104d84c7CB9B682AaC2F3d509f5F406809A",
  "slipstream-gaugecaps": "0xaDe65c38CD4849aDBA595a4323a8C7DdfE89716a",
  "slipstream-gaugev3": "0xf8f2eB4940CFE7d13603DDDD87f123820Fc061Ef",
};
export const DEFAULT_TICK_SPACINGS = [1, 10, 50, 80, 100, 150, 200, 500, 2000];
export const DEFAULT_BASE_RPC = "https://mainnet.base.org";
export const DEFAULT_MIN_TVL_USD = 100;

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
export const encAddress = (a: string) => a.toLowerCase().replace(/^0x/, "").padStart(64, "0");
export const encInt = (v: number | bigint) => {
  const b = BigInt(v);
  return (b < 0n ? (1n << 256n) + b : b).toString(16).padStart(64, "0");
};
export const encBool = (b: boolean) => encInt(b ? 1 : 0);

export function words(hex: string): bigint[] {
  const h = hex.replace(/^0x/, "");
  const out: bigint[] = [];
  for (let i = 0; i + 64 <= h.length; i += 64) out.push(BigInt("0x" + h.slice(i, i + 64)));
  return out;
}
export const decUint = (hex: string) => words(hex)[0] ?? 0n;
export const decAddress = (hex: string) => "0x" + hex.replace(/^0x/, "").slice(-40);
export const isZeroAddress = (a: string) => /^0x0{40}$/i.test(a);

// --- fiyat matematiği (Python ile birebir) -----------------------------------
export function priceFromSqrt(sqrtPriceX96: bigint, usdcIsToken0: boolean, decStock: number, decUsdc = USDC_DECIMALS): number {
  const s = Number(sqrtPriceX96) / 2 ** 96;
  const pRaw = s * s; // token1_raw / token0_raw
  if (pRaw === 0) return 0;
  const usdcPerStockRaw = usdcIsToken0 ? 1 / pRaw : pRaw;
  return usdcPerStockRaw * 10 ** (decStock - decUsdc);
}

export function priceFromReserves(r0: bigint, r1: bigint, usdcIsToken0: boolean, decStock: number, decUsdc = USDC_DECIMALS): number | null {
  const [usdcRaw, stockRaw] = usdcIsToken0 ? [r0, r1] : [r1, r0];
  if (stockRaw === 0n || usdcRaw === 0n) return null;
  return (Number(usdcRaw) / Number(stockRaw)) * 10 ** (decStock - decUsdc);
}

export function clVirtualUsdc(liquidity: bigint, sqrtPriceX96: bigint, usdcIsToken0: boolean, decUsdc = USDC_DECIMALS): number {
  if (sqrtPriceX96 === 0n) return 0;
  const s = Number(sqrtPriceX96) / 2 ** 96;
  const raw = usdcIsToken0 ? Number(liquidity) / s : Number(liquidity) * s;
  return raw / 10 ** decUsdc;
}

export const depthForMove = (usdcReserve: number, move = 0.01) => usdcReserve * (Math.sqrt(1 + move) - 1);

// --- salt okunur RPC ----------------------------------------------------------
type RpcResult = string | Error;

export async function rpcBatch(rpcUrl: string, calls: { method: string; params: unknown[] }[]): Promise<RpcResult[]> {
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

export const ethCallMany = (rpcUrl: string, calls: [string, string][], block = "latest") =>
  rpcBatch(rpcUrl, calls.map(([to, data]) => ({ method: "eth_call", params: [{ to, data }, block] })));

// --- okuyucu ------------------------------------------------------------------
export type PoolReading = {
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

export type AerodromeQuote = {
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

export class AerodromeReader {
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
export async function aerodromePrice(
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
