"""Kurumsal işlem adaptörü: B20 token'ların zincir üstü `Announcement` loglarını salt okunur okur.

Coinbase API'de kurumsal işlemleri listeleyen bir uç YOK; yalnızca `/corporate-actions/{uuid}` var.
UUID, token kontratının yaydığı `Announcement` olayının `uri` alanının son parçasıdır.

2026-11-24'te Base mainnet'ten `eth_getLogs` ile doğrulanan olaylar (GOOGLc, temettü, blok 51305497 / 51310619):
- `Announcement(address indexed announcer, string id, string description, string uri)`
  topic0 = keccak256("Announcement(address,string,string,string)") = 0xccebf821…13f7 (test keccak ile doğrular).
  Aynı işlem için genelde iki duyuru yayınlanır: önce kısa sayısal id ("2097"), sonra UUID id; ikisi de aynı uri'yi taşır.
- `MultiplierUpdated(uint256)` topic0 = 0x4dbe4840… (veri: yeni multiplier × 1e18). Uygulanma anında yayınlanır.
- topic0 = 0x96d64daf… tek `string id` taşıyan bir olay (adı doğrulanmadı) — duyuru ile aynı işlemde görülür.

GÜVENLİK: yalnızca `eth_getLogs`, `eth_getBlockByNumber`, `eth_blockNumber` (rpc.BaseRpc beyaz listesi).

RPC notu: herkese açık uçların log sınırları farklıdır. base-rpc.publicnode.com en fazla 50 000 blokluk aralık
ve istek başına en fazla 10 adres kabul eder, adres zorunludur; mainnet.base.org sık sık `-32011` hız sınırı döner.
Bu yüzden log okuması için ayrı bir URL kullanılır (`STONK_SCOUT_LOGS_RPC`, varsayılan publicnode).
Base'de blok süresi sabit varsayılmaz (2026-09 ≈1,7, 2026-11 ≈5 blok/sn); başlangıç bloğu zaman damgasına göre ikili aramayla bulunur.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Optional

from .http import HttpError
from .rpc import BaseRpc, RpcError, words
from .stocks_client import CorporateAction, TokenizedStock, TokenizedStocksClient

DEFAULT_LOGS_RPC = os.environ.get("STONK_SCOUT_LOGS_RPC", "https://base-rpc.publicnode.com")
ANNOUNCEMENT_SIG = "Announcement(address,string,string,string)"
ANNOUNCEMENT_TOPIC = "0xccebf8218a62875909564adef86a6f4df81503cb617221e793357d62f8e813f7"
MULTIPLIER_UPDATED_TOPIC = "0x4dbe4840d7465bd162f67814cea0b519567a2e0e578bcde61e7f4ced361e5a3d"
MAX_LOG_RANGE = 50_000
UUID_IN_URI = re.compile(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})/?$")
BASESCAN_TX = "https://basescan.org/tx/"


# --- ABI çözme ------------------------------------------------------------------

def dec_string(hexdata: str, word_index: int) -> str:
    """ABI dinamik string: `word_index` konumundaki ofsetten uzunluk + bayt okunur."""
    raw = bytes.fromhex(hexdata[2:] if hexdata.startswith("0x") else hexdata)
    off = int.from_bytes(raw[32 * word_index:32 * word_index + 32], "big")
    n = int.from_bytes(raw[off:off + 32], "big")
    return raw[off + 32:off + 32 + n].decode("utf-8", errors="replace")


@dataclass
class OnchainAnnouncement:
    token: str
    block_number: int
    block_time: Optional[datetime]
    tx_hash: str
    log_index: int
    announcer: str
    announcement_id: str
    description: str
    uri: str

    @property
    def uuid(self) -> Optional[str]:
        m = UUID_IN_URI.search(self.uri or "")
        return m.group(1).lower() if m else None

    @classmethod
    def from_log(cls, log: dict) -> "OnchainAnnouncement":
        topics = log.get("topics") or []
        if not topics or topics[0].lower() != ANNOUNCEMENT_TOPIC:
            raise ValueError("Announcement logu değil")
        ts = log.get("blockTimestamp")
        return cls(
            token=(log.get("address") or "").lower(),
            block_number=int(log["blockNumber"], 16),
            block_time=datetime.fromtimestamp(int(ts, 16), timezone.utc) if ts else None,
            tx_hash=log.get("transactionHash", ""),
            log_index=int(log.get("logIndex", "0x0"), 16),
            announcer="0x" + topics[1][-40:] if len(topics) > 1 else "",
            announcement_id=dec_string(log["data"], 0),
            description=dec_string(log["data"], 1),
            uri=dec_string(log["data"], 2),
        )


@dataclass
class CorporateActionEntry:
    """Bir kurumsal işlem: zincir üstü duyurular (aynı uuid) + varsa API kaydı."""

    uuid: str
    description: str
    first_seen: Optional[datetime]
    tx_hashes: list[str] = field(default_factory=list)
    status: Optional[str] = None
    applied_at: Optional[datetime] = None
    multiplier_before: Optional[float] = None
    multiplier_after: Optional[float] = None
    api_error: Optional[str] = None

    @property
    def multiplier_change_pct(self) -> Optional[float]:
        if self.multiplier_before and self.multiplier_after:
            return (self.multiplier_after / self.multiplier_before - 1) * 100
        return None

    @property
    def status_label(self) -> str:
        return {"CORPORATE_ACTION_STATUS_APPLIED": "uygulandı",
                "CORPORATE_ACTION_STATUS_ANNOUNCED": "duyuruldu",
                "CORPORATE_ACTION_STATUS_PENDING": "beklemede"}.get(self.status or "", self.status or "bilinmiyor")

    def to_dict(self) -> dict:
        d = asdict(self)
        for k in ("first_seen", "applied_at"):
            d[k] = d[k].isoformat() if d[k] else None
        d["multiplier_change_pct"] = self.multiplier_change_pct
        return d


@dataclass
class CorporateActionsResult:
    symbol: str
    from_block: int
    to_block: int
    lookback_days: float
    entries: list[CorporateActionEntry] = field(default_factory=list)
    announcements: list[OnchainAnnouncement] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    complete: bool = True

    def to_dict(self) -> dict:
        return {"symbol": self.symbol, "from_block": self.from_block, "to_block": self.to_block,
                "lookback_days": self.lookback_days, "complete": self.complete,
                "entries": [e.to_dict() for e in self.entries], "warnings": self.warnings}


# --- Okuma -----------------------------------------------------------------------

def _block_ts(rpc: BaseRpc, number: int) -> int:
    r = rpc.request("eth_getBlockByNumber", [hex(number), False])
    if isinstance(r, Exception) or not r:
        raise RpcError(f"blok {number} okunamadı: {r}")
    return int(r["timestamp"], 16)


MAX_BLOCKS_PER_SECOND = 6  # ikili arama alt sınırı; 2026-11-24 ölçümü ≈5 blok/sn

def block_at_time(rpc: BaseRpc, target_ts: int, latest: dict) -> int:
    """Zaman damgası >= target_ts olan ilk blok (ikili arama; Base blok süresi zamanla değişti).
    Arama, arşiv isteği gerektirmesin diye en fazla MAX_BLOCKS_PER_SECOND varsayımıyla bulunan alt sınırdan başlar."""
    if target_ts >= latest["timestamp"]:
        return latest["number"]
    lo = max(1, latest["number"] - (latest["timestamp"] - target_ts) * MAX_BLOCKS_PER_SECOND)
    if _block_ts(rpc, lo) >= target_ts:
        return lo
    hi = latest["number"]
    while lo < hi:
        mid = (lo + hi) // 2
        if _block_ts(rpc, mid) < target_ts:
            lo = mid + 1
        else:
            hi = mid
    return lo


def scan_announcement_logs(rpc: BaseRpc, address: str, from_block: int, to_block: int,
                           chunk: int = MAX_LOG_RANGE) -> list[dict]:
    """[from, to] aralığını ≤chunk parçalara bölüp toplu eth_getLogs atar (en yeni parça önce)."""
    calls, b = [], to_block
    while b >= from_block:
        lo = max(from_block, b - chunk + 1)
        calls.append(("eth_getLogs", [{"address": address, "topics": [ANNOUNCEMENT_TOPIC],
                                       "fromBlock": hex(lo), "toBlock": hex(b)}]))
        b = lo - 1
    logs: list[dict] = []
    for r in rpc.batch(calls):
        if isinstance(r, Exception):
            raise r
        logs += r or []
    return logs


def recent_corporate_actions(stock: TokenizedStock, rpc: BaseRpc, client: Optional[TokenizedStocksClient] = None,
                             days: float = 14, chunk: int = MAX_LOG_RANGE, latest: Optional[dict] = None,
                             from_block: Optional[int] = None, fetch_details: bool = True) -> CorporateActionsResult:
    """Son `days` gündeki kurumsal işlemler. Hata olursa fırlatmaz; uyarı + complete=False döner."""
    res = CorporateActionsResult(symbol=stock.symbol, from_block=0, to_block=0, lookback_days=days)
    try:
        latest = latest or rpc.latest_block()
        res.to_block = latest["number"]
        res.from_block = from_block or block_at_time(rpc, latest["timestamp"] - int(days * 86400), latest)
        logs = scan_announcement_logs(rpc, stock.contract_address, res.from_block, res.to_block, chunk)
    except RpcError as e:
        res.complete = False
        res.warnings.append(f"Kurumsal işlem logları okunamadı ({e}); bölüm eksik.")
        return res
    anns = []
    for lg in logs:
        try:
            anns.append(OnchainAnnouncement.from_log(lg))
        except (ValueError, KeyError, IndexError):
            continue
    anns.sort(key=lambda a: (a.block_number, a.log_index))
    res.announcements = anns
    by_uuid: dict[str, CorporateActionEntry] = {}
    for a in anns:
        key = a.uuid or f"no-uuid:{a.announcement_id}"
        e = by_uuid.get(key)
        if e is None:
            e = by_uuid[key] = CorporateActionEntry(uuid=key, description=a.description, first_seen=a.block_time)
        if a.tx_hash and a.tx_hash not in e.tx_hashes:
            e.tx_hashes.append(a.tx_hash)
    for e in by_uuid.values():
        if not fetch_details or client is None or e.uuid.startswith("no-uuid:"):
            continue
        try:
            ca: CorporateAction = client.corporate_action(e.uuid)
            e.status, e.applied_at = ca.status, ca.applied_at
            e.multiplier_before, e.multiplier_after = ca.multiplier_before, ca.multiplier_after
            e.description = ca.description or e.description
        except (HttpError, ValueError) as err:
            e.api_error = str(err)[:200]
    res.entries = sorted(by_uuid.values(), key=lambda e: e.first_seen or datetime.min.replace(tzinfo=timezone.utc),
                         reverse=True)
    return res
