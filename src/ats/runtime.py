"""Messages between the trading process and the dashboard, through a small database."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

COMMANDS = ("cancel_pending", "close", "close_all", "acknowledge_losses")


class Runtime:
    def __init__(self, path: Path | str) -> None:
        self._db = sqlite3.connect(str(path), isolation_level=None, timeout=30)
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS state (one INTEGER PRIMARY KEY CHECK (one=1), body TEXT);
            CREATE TABLE IF NOT EXISTS commands (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT,
                argument TEXT, asked_at TEXT, result TEXT);
            """
        )

    def publish(self, state: dict[str, Any]) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO state VALUES (1,?)", (json.dumps(state, default=str),)
        )

    def state(self) -> dict[str, Any] | None:
        row = self._db.execute("SELECT body FROM state").fetchone()
        return dict(json.loads(row[0])) if row else None

    def ask(self, name: str, argument: str = "") -> int:
        if name not in COMMANDS:
            raise ValueError(f"unknown command {name!r}")
        cursor = self._db.execute(
            "INSERT INTO commands (name, argument, asked_at) VALUES (?,?,?)",
            (name, argument, datetime.now(UTC).isoformat()),
        )
        return int(cursor.lastrowid or 0)

    def waiting(self) -> list[tuple[int, str, str]]:
        rows = self._db.execute(
            "SELECT id, name, argument FROM commands WHERE result IS NULL ORDER BY id"
        )
        return [(int(i), str(n), str(a)) for i, n, a in rows]

    def finish(self, command: int, result: str) -> None:
        self._db.execute("UPDATE commands SET result=? WHERE id=?", (result, command))

    def recent(self, count: int = 5) -> list[dict[str, str | None]]:
        rows = self._db.execute(
            "SELECT name, argument, asked_at, result FROM commands ORDER BY id DESC LIMIT ?",
            (count,),
        )
        names = ("name", "argument", "asked_at", "result")
        return [dict(zip(names, row, strict=True)) for row in rows]

    def close(self) -> None:
        self._db.close()
