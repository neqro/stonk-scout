"""Ortak test yardımcıları. Ağ çağrısı YAPILMAZ: tüm HTTP, FakeHttp ile taklit edilir.

Ek güvence: `socket.socket` testler sırasında engellenir; yanlışlıkla gerçek ağa çıkan
bir kod yolu testi düşürür.
"""

from __future__ import annotations

import json
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from stonk_scout.http import HttpError  # noqa: E402

FIX = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 11, 23, 10, 15, tzinfo=timezone.utc)


def load(name: str):
    p = FIX / name
    return p.read_text() if p.suffix == ".xml" else json.loads(p.read_text())


class FakeHttp:
    """URL önekine göre yanıt döndüren sahte HttpClient. Çağrıları `calls` içinde kaydeder."""

    def __init__(self, routes: dict):
        self.routes = routes  # önek → değer | callable(url, params, headers) | HttpError
        self.calls: list[tuple] = []

    def _resolve(self, url, params, headers):
        self.calls.append((url, dict(params or {}), dict(headers or {})))
        for prefix in sorted(self.routes, key=len, reverse=True):
            if url.startswith(prefix):
                val = self.routes[prefix]
                if callable(val):
                    val = val(url, params or {}, headers or {})
                if isinstance(val, HttpError):
                    raise val
                return val
        raise HttpError(url, 404, "FakeHttp: rota yok")

    def get_json(self, url, params=None, headers=None):
        return self._resolve(url, params, headers)

    def get_text(self, url, params=None, headers=None):
        return self._resolve(url, params, headers)


def stocks_router(url, params, headers):
    return load("stocks_page2.json") if params.get("page_token") == "PAGE2" else load("stocks_page1.json")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def guard(*a, **k):
        raise RuntimeError("Testlerde gerçek ağ erişimi yasak")
    monkeypatch.setattr(socket, "socket", guard)
    monkeypatch.delenv("FINANCIAL_DATASETS_API_KEY", raising=False)


@pytest.fixture
def fake_http():
    return FakeHttp({
        "https://api.coinbase.com/v1/tokenized-stocks/metadata/NVDAc": load("metadata_nvdac.json"),
        "https://api.coinbase.com/v1/tokenized-stocks/metadata/": HttpError("x", 404, '{"code":5}'),
        "https://api.coinbase.com/v1/tokenized-stocks/corporate-actions/": load("corporate_action_googl.json"),
        "https://api.coinbase.com/v1/tokenized-stocks": stocks_router,
        "https://news.google.com/rss/search": load("google_news_nvda.xml"),
        "https://api.financialdatasets.ai/tokenized-stocks": load("fd_tokenized_nvdac.json"),
        "https://api.financialdatasets.ai/news": {"news": [
            {"ticker": "NVDA", "title": "Nvidia beats earnings estimates, raises guidance", "source": "Reuters",
             "date": "2026-11-19", "url": "https://example.com/reuters-nvda"}]},
        "https://api.financialdatasets.ai/prices/snapshot": {"snapshot": {
            "ticker": "NVDA", "price": 136.0, "time_milliseconds": 1795000000000}},
    })


class FakeRpcTransport:
    """Kaydedilmiş Base RPC yanıtlarıyla (tests/fixtures/rpc_aerodrome.json) çalışan sahte JSON-RPC.
    Anahtar: "<to küçük harf>:<data>"; blok etiketi yok sayılır. Kayıtta olmayan eth_call → revert."""

    def __init__(self, path=None, overrides=None):
        rec = json.loads((path or FIX / "rpc_aerodrome.json").read_text())
        self.calls = dict(rec["calls"], **(overrides or {}))
        self.block = rec["block"]
        self.log: list[dict] = []

    def __call__(self, payload):
        out = []
        for p in payload if isinstance(payload, list) else [payload]:
            self.log.append(p)
            if p["method"] == "eth_getBlockByNumber":
                out.append({"jsonrpc": "2.0", "id": p["id"], "result": self.block})
            elif p["method"] == "eth_call":
                k = p["params"][0]["to"].lower() + ":" + p["params"][0]["data"]
                v = self.calls.get(k)
                if v is None or isinstance(v, dict):
                    out.append({"jsonrpc": "2.0", "id": p["id"], "error": {"code": 3, "message": "execution reverted"}})
                else:
                    out.append({"jsonrpc": "2.0", "id": p["id"], "result": v})
            else:
                out.append({"jsonrpc": "2.0", "id": p["id"], "error": {"code": -32601, "message": "not found"}})
        return out


@pytest.fixture
def fake_rpc():
    from stonk_scout.rpc import BaseRpc
    t = FakeRpcTransport()
    rpc = BaseRpc(url="fake://base", transport=t, retry_sleep=0)
    rpc.fake = t
    return rpc


class FakeLogsTransport:
    """eth_getLogs / eth_getBlockByNumber taklidi. `logs`: kaydedilmiş log listesi; aralık ve adres filtrelenir.
    Bloklar: numara n'nin zaman damgası = t0 + n / bps (sabit hız; ikili arama testleri için)."""

    def __init__(self, logs=None, latest=61_666_708, latest_ts=1_795_523_717, bps=5.0, max_range=50_000):
        self.logs = logs or []
        self.latest, self.latest_ts, self.bps, self.max_range = latest, latest_ts, bps, max_range
        self.log: list[dict] = []

    def ts(self, n):
        return int(self.latest_ts - (self.latest - n) / self.bps)

    def __call__(self, payload):
        out = []
        for p in payload if isinstance(payload, list) else [payload]:
            self.log.append(p)
            m, prm = p["method"], p["params"]
            if m == "eth_getBlockByNumber":
                n = self.latest if prm[0] == "latest" else int(prm[0], 16)
                out.append({"jsonrpc": "2.0", "id": p["id"], "result": {"number": hex(n), "timestamp": hex(self.ts(n))}})
            elif m == "eth_getLogs":
                f = prm[0]
                lo, hi = int(f["fromBlock"], 16), int(f["toBlock"], 16)
                if hi - lo + 1 > self.max_range:
                    out.append({"jsonrpc": "2.0", "id": p["id"], "error": {"code": -32701, "message": "exceed maximum block range: 50000"}})
                    continue
                res = [lg for lg in self.logs if lo <= int(lg["blockNumber"], 16) <= hi
                       and lg["address"].lower() == f["address"].lower()
                       and (not f.get("topics") or lg["topics"][0] == f["topics"][0])]
                out.append({"jsonrpc": "2.0", "id": p["id"], "result": res})
            else:
                out.append({"jsonrpc": "2.0", "id": p["id"], "error": {"code": -32601, "message": "not found"}})
        return out


@pytest.fixture(autouse=True)
def _fake_logs_rpc(monkeypatch):
    """CLI'nin kurumsal işlem log okuması testlerde boş sahte RPC'ye gider."""
    from stonk_scout import cli
    from stonk_scout.rpc import BaseRpc
    t = FakeLogsTransport()
    monkeypatch.setattr(cli, "_logs_rpc", lambda url: BaseRpc(url="fake://logs", transport=t, retry_sleep=0, batch_size=25))
    return t
