"""Append-only, hash-chained audit log. Editing or deleting a past row is detectable."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

GENESIS = "0" * 64
SECRET_MARKERS = ("password", "secret", "api_key", "apikey", "token", "passphrase")


def redact(value: Any) -> Any:
    """Blank anything stored under a credential-looking key before it is written."""
    if isinstance(value, dict):
        return {
            k: "[redacted]" if any(m in str(k).lower() for m in SECRET_MARKERS) else redact(v)
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact(v) for v in value]
    return value


@dataclass(frozen=True)
class AuditEvent:
    seq: int
    at: str
    kind: str
    payload: dict[str, Any]


def _digest(previous: str, at: str, kind: str, body: str) -> str:
    return hashlib.sha256("\x1f".join((previous, at, kind, body)).encode()).hexdigest()


class AuditLog:
    def __init__(self, path: Path | str) -> None:
        self._db = sqlite3.connect(str(path), isolation_level=None)
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS audit (seq INTEGER PRIMARY KEY AUTOINCREMENT,"
            " at TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL, hash TEXT NOT NULL)"
        )

    def record(self, kind: str, payload: dict[str, Any], at: datetime | None = None) -> int:
        body = json.dumps(redact(payload), sort_keys=True, default=str)
        when = (at or datetime.now(UTC)).isoformat()
        self._db.execute("BEGIN IMMEDIATE")
        try:
            row = self._db.execute("SELECT hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
            digest = _digest(row[0] if row else GENESIS, when, kind, body)
            cursor = self._db.execute(
                "INSERT INTO audit (at, kind, body, hash) VALUES (?,?,?,?)",
                (when, kind, body, digest),
            )
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        return int(cursor.lastrowid or 0)

    def events(self, kind: str | None = None) -> list[AuditEvent]:
        rows = self._db.execute("SELECT seq, at, kind, body FROM audit ORDER BY seq")
        return [
            AuditEvent(seq, at, k, json.loads(body))
            for seq, at, k, body in rows
            if kind is None or k == kind
        ]

    def latest(self, count: int) -> list[AuditEvent]:
        """Newest first."""
        rows = self._db.execute(
            "SELECT seq, at, kind, body FROM audit ORDER BY seq DESC LIMIT ?", (count,)
        )
        return [AuditEvent(seq, at, kind, json.loads(body)) for seq, at, kind, body in rows]

    def verify(self) -> bool:
        """True when every row still matches the chain. Trailing deletions need a backup to spot."""
        previous = GENESIS
        for at, kind, body, digest in self._db.execute(
            "SELECT at, kind, body, hash FROM audit ORDER BY seq"
        ):
            if _digest(previous, at, kind, body) != digest:
                return False
            previous = digest
        return True

    def close(self) -> None:
        self._db.close()
