import json

import pytest

from conftest import FIX, NOW
from stonk_scout import DISCLAIMER, cli
from stonk_scout.evidence import FinancialDatasetsClient, default_sources
from stonk_scout.nav_gap import FixturePriceSource
from stonk_scout.note import build_note
from stonk_scout.stocks_client import TokenizedStocksClient


def _note(fake_http, price=None):
    client = TokenizedStocksClient(http=fake_http)
    fd = FinancialDatasetsClient(api_key="", http=fake_http)
    return build_note("NVDAc", client, default_sources(http=fake_http, fd_client=fd), price, now=NOW)


def test_note_json_has_required_fields(fake_http):
    d = _note(fake_http, FixturePriceSource(FIX / "prices.json")).to_dict()
    assert d["schema"] == "stonk_scout.note/v1"
    assert d["generated_at"].startswith("2026-11-23")
    assert d["token"]["symbol"] == "NVDAc"
    assert d["nav_gap"]["status"] == "ok"
    assert d["disclaimer"] == DISCLAIMER and "Not financial advice" in d["disclaimer"]
    assert d["sources"][0] == "https://api.coinbase.com/v1/tokenized-stocks"
    for e in d["evidence"]:
        assert e["url"] and e["source"] and e["published_at"]
    assert any("STUB" in w for w in d["warnings"])
    json.dumps(d)


def test_note_markdown(fake_http):
    md = _note(fake_http).to_markdown()
    assert md.startswith("# NVDAc — NVIDIA Corporation")
    assert "Not financial advice, research only" in md
    assert "## NAV gap" in md and "no_market_price" in md
    assert "## Kaynaklar" in md and "basescan.org" in md


def test_cli_dry_run_md(fake_http, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_http", lambda no_cache: fake_http)
    assert cli.main(["note", "NVDAc", "--dry-run", "--price-source", "none"]) == 0
    out = capsys.readouterr().out
    assert "NVDAc" in out and "Not financial advice" in out and "dry-run" in out


def test_cli_json_out_dir(fake_http, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(cli, "_http", lambda no_cache: fake_http)
    assert cli.main(["note", "NVDAc", "--dry-run", "--format", "json", "--out", str(tmp_path),
                     "--price-fixture", str(FIX / "prices.json")]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["nav_gap"]["status"] == "ok" and d["dry_run"] is True
    assert len(list(tmp_path.glob("NVDAc_*.md"))) == 1 and len(list(tmp_path.glob("NVDAc_*.json"))) == 1


def test_cli_unknown_symbol(fake_http, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_http", lambda no_cache: fake_http)
    assert cli.main(["note", "NOPEc", "--dry-run", "--price-source", "none"]) == 2


def test_cli_list(fake_http, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_http", lambda no_cache: fake_http)
    assert cli.main(["list", "--limit", "2"]) == 0
    assert "4 tokenize hisse" in capsys.readouterr().out
