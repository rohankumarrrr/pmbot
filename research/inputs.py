from __future__ import annotations

import pickle
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pmbot import catalog
from pmbot.kalshi import KalshiClient
from pmbot.ledger.db import Ledger

OUT = Path("research/out")


def saved(path: Path, fetch: Callable[[], Any], refresh: bool) -> Any:
    if path.exists() and not refresh:
        return pickle.loads(path.read_bytes())
    data = fetch()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(pickle.dumps(data))
    return data


def series(client: KalshiClient, out: Path = OUT, refresh: bool = False) -> list[dict]:
    return saved(out / "series.pkl", client.series_list, refresh)


def liquidity_programs(client: KalshiClient, out: Path = OUT, refresh: bool = False) -> list[dict]:
    def fetch() -> list[dict]:
        programs, cursor = [], None
        while True:
            page = client.get("/incentive_programs", status="active", type="liquidity", limit=1000, cursor=cursor)
            programs += page.get("incentive_programs") or []
            cursor = page.get("next_cursor")
            if not cursor:
                return programs
    return saved(out / "incentives.pkl", fetch, refresh)


def open_quotes(client: KalshiClient, out: Path = OUT, refresh: bool = False) -> list[catalog.Quote]:
    return saved(out / "quotes.pkl", lambda: catalog.pull_open_quotes(client, Ledger(":memory:")), refresh)


def order_books(client: KalshiClient, tickers: list[str], out: Path = OUT, refresh: bool = False) -> dict[str, dict]:
    def fetch() -> dict[str, dict]:
        books = {}
        for i in range(0, len(tickers), 100):
            data = client.request("GET", "/markets/orderbooks", params={"tickers": tickers[i:i + 100]})
            for ob in data.get("orderbooks") or []:
                books[ob["ticker"]] = ob.get("orderbook_fp") or ob.get("orderbook") or ob
        return books
    return saved(out / "lip_books.pkl", fetch, refresh)
