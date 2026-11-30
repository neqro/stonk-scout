"""Kurumsal işlem adaptörü testleri. Ağ yok: GOOGLc temettü logları (Base mainnet'ten kaydedildi) + FakeLogsTransport."""

from __future__ import annotations

import json

import pytest

from conftest import FIX, FakeHttp, FakeLogsTransport, load, stocks_router
from keccak_ref import keccak256
from stonk_scout import cli
from stonk_scout.corporate_actions import (ANNOUNCEMENT_SIG, ANNOUNCEMENT_TOPIC, MULTIPLIER_UPDATED_TOPIC,
                                           OnchainAnnouncement, block_at_time, dec_string,
                                           recent_corporate_actions, scan_announcement_logs)
from stonk_scout.note import build_note
from stonk_scout.rpc import BaseRpc, ReadOnlyViolation
from stonk_scout.stocks_client import TokenizedStock, TokenizedStocksClient

GOOGL = "0xb2000000000000000000002D0BA3164cc74f58B7"
LOGS = load("logs_googl_announcement.json")["logs"]
UUID = "e82812a6-0b24-41c4-8ed1-322d1b466d33"


def _hex(b) -> str:
    return "0x" + (b.hex() if isinstance(b, (bytes, bytearray)) else str(b).removeprefix("0x"))


def test_topics_match_keccak():
    assert _hex(keccak256(ANNOUNCEMENT_SIG.encode())) == ANNOUNCEMENT_TOPIC
    assert _hex(keccak256(b"MultiplierUpdated(uint256)")) == MULTIPLIER_UPDATED_TOPIC


def test_decode_recorded_announcements():
    anns = [OnchainAnnouncement.from_log(l) for l in LOGS if l["topics"][0] == ANNOUNCEMENT_TOPIC]
    assert [a.announcement_id for a in anns] == ["2097", UUID]
    assert {a.description for a in anns} == {"Cash Dividend"}
    assert all(a.uuid == UUID for a in anns)  # kısa id'li duyuru da aynı uri'yi taşır
    assert anns[0].block_number == 51305497
    assert anns[0].block_time.isoformat().startswith("2026-09-14")
    assert anns[0].announcer == "0x5da41bddc73406f246d73cbe2e319f3cfc814d9a"
    assert anns[1].tx_hash == "0xcd45e69e5b84d3f1808fe832d73c1ff7f332c7447bdf9c87925f196240ffeb00"


def test_multiplier_updated_log_matches_api():
    lg = next(l for l in LOGS if l["topics"][0] == MULTIPLIER_UPDATED_TOPIC)
    api = load("corporate_action_googl.json")
    assert int(lg["data"], 16) / 1e18 == pytest.approx(api["multiplier_after"], rel=1e-12)


def test_non_announcement_log_rejected():
    with pytest.raises(ValueError):
        OnchainAnnouncement.from_log(next(l for l in LOGS if l["topics"][0] == MULTIPLIER_UPDATED_TOPIC))


def test_dec_string_roundtrip():
    data = "0x" + (32).to_bytes(32, "big").hex() + (5).to_bytes(32, "big").hex() + b"hello".ljust(32, b"\0").hex()
    assert dec_string(data, 0) == "hello"


def _rpc(t):
    return BaseRpc(url="fake://logs", transport=t, retry_sleep=0, batch_size=25)


def test_block_at_time_binary_search():
    t = FakeLogsTransport(bps=5.0)
    rpc = _rpc(t)
    latest = rpc.latest_block()
    target = latest["timestamp"] - 86400
    b = block_at_time(rpc, target, latest)
    assert t.ts(b) >= target > t.ts(b - 1)
    assert latest["number"] - b == pytest.approx(5 * 86400, abs=5)


def test_scan_chunks_respect_max_range_and_read_only():
    t = FakeLogsTransport(logs=LOGS, latest=51_320_000, latest_ts=1_788_000_000, bps=1.7)
    rpc = _rpc(t)
    logs = scan_announcement_logs(rpc, GOOGL, 51_200_000, 51_320_000)
    assert len(logs) == 2
    gl = [p for p in t.log if p["method"] == "eth_getLogs"]
    assert len(gl) == 3  # 120 001 blok → 50k + 50k + 20 001
    assert all(set(p["params"][0]) == {"address", "topics", "fromBlock", "toBlock"} for p in gl)
    with pytest.raises(ReadOnlyViolation):
        rpc.request("eth_sendRawTransaction", ["0x00"])


def _stock():
    return TokenizedStock.from_api({"contract_address": GOOGL, "symbol": "GOOGLc", "name": "Alphabet Inc.",
                                    "multiplier": "1.0003771186767842", "nav_price": "300"})


def test_recent_corporate_actions_groups_by_uuid_and_reads_api(fake_http):
    t = FakeLogsTransport(logs=LOGS, latest=51_320_000, latest_ts=1_788_000_000, bps=1.7)
    client = TokenizedStocksClient(http=fake_http)
    res = recent_corporate_actions(_stock(), _rpc(t), client, days=1)
    assert res.complete and len(res.announcements) == 2
    assert len(res.entries) == 1
    e = res.entries[0]
    assert e.uuid == UUID and e.status_label == "uygulandı"
    assert len(e.tx_hashes) == 2
    assert e.multiplier_change_pct == pytest.approx(0.03771186767842, rel=1e-6)
    assert any(c[0].endswith("/corporate-actions/" + UUID) for c in fake_http.calls)


def test_rpc_failure_is_warning_not_crash(fake_http):
    def broken(payload):
        raise __import__("stonk_scout.rpc", fromlist=["RpcError"]).RpcError("RPC HTTP 403")
    res = recent_corporate_actions(_stock(), _rpc(broken), TokenizedStocksClient(http=fake_http), days=1)
    assert not res.complete and res.entries == [] and "okunamadı" in res.warnings[0]


def test_note_includes_section_and_pending_warning(fake_http, monkeypatch):
    t = FakeLogsTransport(logs=LOGS, latest=51_320_000, latest_ts=1_788_000_000, bps=1.7)
    client = TokenizedStocksClient(http=fake_http)
    rpc = _rpc(t)
    note = build_note("NVDAc", client, [], None,
                      corporate_actions_fn=lambda st: recent_corporate_actions(_stock(), rpc, client, days=1))
    md = note.to_markdown()
    assert "## Kurumsal işlemler" in md and "Cash Dividend" in md and "uygulandı" in md
    assert "https://basescan.org/tx/0xb5aa54fb" in md
    d = json.loads(note.to_json())
    assert d["corporate_actions"]["entries"][0]["uuid"] == UUID
    assert not any("Bekleyen" in w for w in note.warnings)

    pending = dict(load("corporate_action_googl.json"), status="CORPORATE_ACTION_STATUS_ANNOUNCED",
                   multiplier_after=None, applied_at=None)
    fake_http.routes["https://api.coinbase.com/v1/tokenized-stocks/corporate-actions/"] = pending
    note2 = build_note("NVDAc", client, [], None,
                       corporate_actions_fn=lambda st: recent_corporate_actions(_stock(), rpc, client, days=1))
    assert any("Bekleyen kurumsal işlem" in w for w in note2.warnings)
    assert "duyuruldu" in note2.to_markdown()


def test_cli_actions_command(fake_http, monkeypatch, capsys):
    t = FakeLogsTransport(logs=LOGS, latest=51_320_000, latest_ts=1_788_000_000, bps=1.7)
    monkeypatch.setattr(cli, "_http", lambda no_cache: fake_http)
    monkeypatch.setattr(cli, "_logs_rpc", lambda url: _rpc(t))
    # fixture listesinde GOOGLc yoksa NVDAc'yi GOOGL adresine yönlendirmek yerine doğrudan liste kaydını kontrol et
    syms = [s.symbol for s in TokenizedStocksClient(http=fake_http).list_stocks()]
    sym = "GOOGLc" if "GOOGLc" in syms else syms[0]
    assert cli.main(["actions", sym, "--days", "1"]) == 0
    out = capsys.readouterr().out
    assert "| Sembol |" in out and sym in out


def test_cli_note_actions_disabled(fake_http, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_http", lambda no_cache: fake_http)
    assert cli.main(["note", "NVDAc", "--dry-run", "--price-source", "none", "--actions-days", "0"]) == 0
    assert "Kurumsal işlemler" not in capsys.readouterr().out
