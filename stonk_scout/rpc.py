"""Salt okunur Base JSON-RPC istemcisi + elle ABI kodlama (yalnızca stdlib).

GÜVENLİK SINIRI
- JSON-RPC bir POST isteğidir, ama yalnızca `READ_ONLY_METHODS` listesindeki okuma
  yöntemleri gönderilebilir (eth_call, eth_getLogs, eth_blockNumber, eth_getBlockByNumber,
  eth_chainId, eth_getCode). `eth_sendRawTransaction`, `eth_sendTransaction`, `eth_sign*`,
  `personal_*` vb. her şey istemci tarafında REDDEDİLİR (`ReadOnlyViolation`).
- `eth_call` çağrılarında `from`, `value`, `gas` alanı gönderilmez; yalnızca `to` + `data`.
- Cüzdan, özel anahtar, imza yoktur.

Herkese açık RPC (https://mainnet.base.org) saniyede ~25 istek sınırı uygular; istemci
toplu (batch) istek atar, `-32007` (hız sınırı) hatası alan alt istekleri bekleyip yeniden dener.
"""

from __future__ import annotations

import http.client
import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Iterable, Optional, Sequence

from .http import USER_AGENT

DEFAULT_BASE_RPC = os.environ.get("STONK_SCOUT_BASE_RPC", "https://mainnet.base.org")
BASE_CHAIN_ID = 8453

READ_ONLY_METHODS = frozenset({
    "eth_call", "eth_getLogs", "eth_blockNumber", "eth_getBlockByNumber", "eth_chainId", "eth_getCode",
})

RATE_LIMIT_CODES = {-32007, -32005, -32011, 429}


class RpcError(Exception):
    """RPC/ağ hatası veya kontrat revert'i."""


class ReadOnlyViolation(RpcError):
    """Salt okunur olmayan bir yöntem denendi."""


# --- ABI yardımcıları (elle) ---------------------------------------------------

def enc_address(addr: str) -> str:
    a = addr.lower().removeprefix("0x")
    if len(a) != 40 or any(c not in "0123456789abcdef" for c in a):
        raise ValueError(f"geçersiz adres: {addr}")
    return a.rjust(64, "0")


def enc_int(v: int) -> str:
    """int24/int256/uint* → 32 baytlık ikiye tümleyen hex."""
    return format(v & ((1 << 256) - 1), "064x")


def enc_bool(b: bool) -> str:
    return enc_int(1 if b else 0)


def words(hexdata: str) -> list[int]:
    h = (hexdata or "0x").removeprefix("0x")
    return [int(h[i:i + 64], 16) for i in range(0, len(h) - len(h) % 64, 64)]


def to_signed(v: int, bits: int = 256) -> int:
    v &= (1 << bits) - 1
    return v - (1 << bits) if v >= 1 << (bits - 1) else v


def dec_address(hexdata: str) -> str:
    w = words(hexdata)
    return "0x" + format(w[0], "064x")[-40:] if w else "0x" + "0" * 40


def dec_uint(hexdata: str, index: int = 0) -> int:
    return words(hexdata)[index]


def dec_int_array(hexdata: str) -> list[int]:
    """Dinamik `int24[]` dönüşü: [offset, length, e0, e1, ...]."""
    w = words(hexdata)
    if len(w) < 2:
        return []
    start = w[0] // 32
    n = w[start]
    return [to_signed(x) for x in w[start + 1:start + 1 + n]]


def is_zero_address(a: str) -> bool:
    return int(a, 16) == 0


# --- İstemci -------------------------------------------------------------------

Transport = Callable[[Any], Any]  # JSON yükü (dict | list) → çözümlenmiş JSON yanıt


class BaseRpc:
    """Salt okunur JSON-RPC istemcisi. Testlerde `transport` sahte bir fonksiyonla değiştirilir."""

    def __init__(self, url: str = DEFAULT_BASE_RPC, timeout: float = 20.0, transport: Optional[Transport] = None,
                 batch_size: int = 10, max_retries: int = 4, retry_sleep: float = 1.1):
        self.url = url
        self.timeout = timeout
        self.transport = transport or self._urllib_transport
        self.batch_size = batch_size
        self.max_retries = max_retries
        self.retry_sleep = retry_sleep
        self._id = 0

    # gerçek ağ
    def _urllib_transport(self, payload: Any) -> Any:
        body = json.dumps(payload).encode()
        req = urllib.request.Request(self.url, data=body, method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 429:
                return {"error": {"code": 429, "message": "HTTP 429"}}
            raise RpcError(f"RPC HTTP {e.code}: {e.read()[:200]!r}") from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, http.client.HTTPException) as e:
            raise RpcError(f"RPC ağ hatası: {e}") from None

    @staticmethod
    def _guard(method: str) -> None:
        if method not in READ_ONLY_METHODS:
            raise ReadOnlyViolation(f"'{method}' salt okunur değil; yalnızca {sorted(READ_ONLY_METHODS)} izinli")

    def request(self, method: str, params: list) -> Any:
        return self.batch([(method, params)])[0]

    def batch(self, calls: Sequence[tuple[str, list]]) -> list[Any]:
        """Çağrıları toplu gönderir; sonuçları aynı sırada döndürür. Revert → RpcError nesnesi (fırlatılmaz)."""
        for m, _ in calls:
            self._guard(m)
        results: list[Any] = [None] * len(calls)
        pending = list(range(len(calls)))
        for attempt in range(self.max_retries + 1):
            limited: list[int] = []
            for i in range(0, len(pending), self.batch_size):
                chunk = pending[i:i + self.batch_size]
                payload = []
                ids = {}
                for idx in chunk:
                    self._id += 1
                    ids[self._id] = idx
                    m, p = calls[idx]
                    payload.append({"jsonrpc": "2.0", "id": self._id, "method": m, "params": p})
                try:
                    resp = self.transport(payload)
                except RpcError:
                    raise
                except (OSError, ValueError, http.client.HTTPException) as e:
                    raise RpcError(f"RPC ağ hatası: {e}") from None
                if isinstance(resp, dict):  # sunucu toplu isteği tek hata olarak döndürdü
                    err = resp.get("error") or {}
                    if err.get("code") in RATE_LIMIT_CODES:
                        limited += chunk
                        continue
                    raise RpcError(f"RPC hatası: {err or resp}")
                for item in resp:
                    idx = ids.get(item.get("id"))
                    if idx is None:
                        continue
                    if "error" in item:
                        err = item["error"] or {}
                        if err.get("code") in RATE_LIMIT_CODES:
                            limited.append(idx)
                        else:
                            results[idx] = RpcError(f"{calls[idx][0]}: {err.get('message', err)}")
                    else:
                        results[idx] = item.get("result")
                missing = [idx for idx in chunk if results[idx] is None and idx not in limited]
                limited += missing
            if not limited:
                return results
            pending = sorted(set(limited))
            if attempt < self.max_retries:
                time.sleep(self.retry_sleep * (attempt + 1))
        raise RpcError(f"RPC hız sınırı: {len(pending)} çağrı {self.max_retries + 1} denemede tamamlanamadı")

    # kısayollar
    def eth_call_many(self, calls: Iterable[tuple[str, str]], block: str = "latest") -> list[Any]:
        """[(to, data)] → [hex | RpcError]. Yalnızca `to` + `data` gönderilir."""
        return self.batch([("eth_call", [{"to": to, "data": data}, block]) for to, data in calls])

    def eth_call(self, to: str, data: str, block: str = "latest") -> str:
        r = self.eth_call_many([(to, data)], block)[0]
        if isinstance(r, Exception):
            raise r
        return r

    def latest_block(self) -> dict:
        r = self.request("eth_getBlockByNumber", ["latest", False])
        if isinstance(r, Exception) or not r:
            raise RpcError(f"blok okunamadı: {r}")
        return {"number": int(r["number"], 16), "timestamp": int(r["timestamp"], 16)}
