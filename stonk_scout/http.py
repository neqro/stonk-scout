"""Ortak, salt okunur HTTP katmanı (yalnızca stdlib).

- Sadece GET isteği yapar; POST/imza/işlem yoktur.
- Testlerde `HttpClient` yerine sahte (fake) bir nesne enjekte edilir, böylece ağ çağrısı olmaz.
- Basit bir TTL önbelleği içerir (bellek içi, isteğe bağlı disk).
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

USER_AGENT = "StonkScout/0.1 (+research-only; read-only)"


class HttpError(Exception):
    """HTTP hata durumu (4xx/5xx) veya ağ hatası."""

    def __init__(self, url: str, status: Optional[int], body: str = ""):
        self.url = url
        self.status = status
        self.body = body
        super().__init__(f"HTTP {status} for {url}: {body[:200]}")


@dataclass
class TTLCache:
    """Anahtar → (zaman damgası, değer) önbelleği. `disk_dir` verilirse JSON olarak da saklar."""

    ttl_seconds: float = 300.0
    disk_dir: Optional[Path] = None
    _mem: dict = field(default_factory=dict)

    def _disk_path(self, key: str) -> Optional[Path]:
        if not self.disk_dir:
            return None
        return Path(self.disk_dir) / (hashlib.sha256(key.encode()).hexdigest()[:32] + ".json")

    def get(self, key: str) -> Any:
        now = time.time()
        hit = self._mem.get(key)
        if hit and now - hit[0] < self.ttl_seconds:
            return hit[1]
        p = self._disk_path(key)
        if p and p.exists():
            try:
                blob = json.loads(p.read_text())
                if now - blob["ts"] < self.ttl_seconds:
                    self._mem[key] = (blob["ts"], blob["value"])
                    return blob["value"]
            except (ValueError, KeyError):
                pass
        return None

    def set(self, key: str, value: Any) -> None:
        ts = time.time()
        self._mem[key] = (ts, value)
        p = self._disk_path(key)
        if p:
            p.parent.mkdir(parents=True, exist_ok=True)
            try:
                p.write_text(json.dumps({"ts": ts, "value": value}))
            except TypeError:
                pass  # JSON'a çevrilemeyen değerler sadece bellekte kalır

    def clear(self) -> None:
        self._mem.clear()


class HttpClient:
    """urllib tabanlı salt okunur GET istemcisi."""

    def __init__(self, timeout: float = 20.0, cache: Optional[TTLCache] = None):
        self.timeout = timeout
        self.cache = cache

    def _get(self, url: str, params: Optional[dict] = None, headers: Optional[dict] = None) -> str:
        if params:
            q = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
            url = f"{url}{'&' if '?' in url else '?'}{q}"
        key = "GET " + url + " " + json.dumps(sorted((headers or {}).keys()))
        if self.cache is not None:
            cached = self.cache.get(key)
            if cached is not None:
                return cached
        req = urllib.request.Request(url, method="GET", headers={"User-Agent": USER_AGENT, **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            raise HttpError(url, e.code, e.read().decode("utf-8", errors="replace")) from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise HttpError(url, None, str(e)) from None
        if self.cache is not None:
            self.cache.set(key, body)
        return body

    def get_text(self, url: str, params: Optional[dict] = None, headers: Optional[dict] = None) -> str:
        return self._get(url, params, headers)

    def get_json(self, url: str, params: Optional[dict] = None, headers: Optional[dict] = None) -> Any:
        return json.loads(self._get(url, params, headers))


def default_cache_dir() -> Path:
    return Path(os.environ.get("STONK_SCOUT_CACHE", Path.home() / ".cache" / "stonk_scout"))
