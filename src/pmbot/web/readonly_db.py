from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote


class ReadOnlySQLite:
    def __init__(self, path: str | Path, *, timeout_s: float = 1.5) -> None:
        self.path = Path(path)
        self.timeout_s = timeout_s
        uri = f"file:{quote(str(self.path.resolve()))}?mode=ro"
        self.conn = sqlite3.connect(uri, uri=True, timeout=timeout_s, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA query_only = ON")
        self.conn.execute(f"PRAGMA busy_timeout = {int(timeout_s * 1000)}")

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, tuple(params)).fetchall()

    def one(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, tuple(params)).fetchone()

    def get_state(self, key: str, default: Any = None) -> Any:
        row = self.one("SELECT value FROM kv WHERE key = ?", [key])
        if row is None:
            return default
        return json.loads(row["value"])

    def close(self) -> None:
        self.conn.close()


@contextmanager
def open_readonly(path: str | Path, *, timeout_s: float = 1.5):
    db = ReadOnlySQLite(path, timeout_s=timeout_s)
    try:
        yield db
    finally:
        db.close()
