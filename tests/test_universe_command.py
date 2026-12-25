from __future__ import annotations

import sys
from pathlib import Path

import pytest

from pmbot import catalog, cli
from pmbot.kalshi.client import DEMO, PROD


@pytest.mark.parametrize("mode, exchange", [("demo", DEMO), ("shadow", PROD), ("live", PROD)])
def test_the_universe_command_reads_the_exchange_its_ledger_belongs_to(tmp_path, monkeypatch, capsys, mode, exchange):
    settings = tmp_path / "bot.yaml"
    base = Path("config/settings.yaml").resolve()
    settings.write_text(f"extends: {base}\nmode: {mode}\nledger_path: {tmp_path / 'ledger.sqlite'}\n")
    asked = []
    monkeypatch.setattr(catalog, "pull_open_quotes", lambda client, ledger: asked.append(client.base_url) or [])
    monkeypatch.setattr(sys, "argv", ["pmbot", "--config", str(settings), "universe"])
    cli.main()
    assert asked == [exchange]
