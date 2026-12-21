"""Uploaded strategies: every version is kept, and exactly one is active.

A strategy file is data. It can combine the rule blocks but never carries code, and
it cannot change the risk limits.
"""

from __future__ import annotations

import difflib
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import yaml
from pydantic import ValidationError

from ats.audit import AuditLog
from ats.blocks import problems
from ats.strategy import StrategySpec

MAX_BYTES = 200_000


class LibraryError(ValueError):
    pass


@dataclass(frozen=True)
class Entry:
    hash: str
    id: str
    version: str
    uploaded_at: str
    uploaded_by: str
    active: bool
    problems: tuple[str, ...]


def parse(text: str) -> StrategySpec:
    if len(text.encode()) > MAX_BYTES:
        raise LibraryError("the file is too large")
    try:
        # Aliases can make a tiny file expand without limit, and no strategy needs them.
        if any(isinstance(event, yaml.AliasEvent) for event in yaml.parse(text)):
            raise LibraryError("YAML aliases (*name) are not allowed")
        data = yaml.safe_load(text)
    except (yaml.YAMLError, RecursionError) as error:
        raise LibraryError(f"this is not a readable strategy file: {error}") from None
    if not isinstance(data, dict):
        raise LibraryError("this is not a strategy file; start from config/templates/smc.yaml")
    try:
        return StrategySpec.model_validate(data)
    except ValidationError as error:
        lines = [
            f"{'.'.join(str(p) for p in item['loc'])}: {item['msg']}"
            for item in error.errors(include_url=False)
        ]
        raise LibraryError("; ".join(lines)) from None


class StrategyLibrary:
    def __init__(self, path: Path | str, audit: AuditLog) -> None:
        self._audit = audit
        # The web server may use the connection from another thread; calls are serialised there.
        self._db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS strategies (seq INTEGER PRIMARY KEY, hash TEXT UNIQUE,"
            " id TEXT NOT NULL, version TEXT NOT NULL, at TEXT NOT NULL, actor TEXT NOT NULL,"
            " source TEXT NOT NULL, UNIQUE (id, version))"
        )
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS active (one INTEGER PRIMARY KEY CHECK (one=1), hash TEXT)"
        )

    def upload(self, text: str, actor: str) -> Entry:
        """Store a version. Incomplete files are kept as drafts; nothing is activated."""
        spec = parse(text)
        digest = spec.content_hash
        known = self._db.execute(
            "SELECT hash FROM strategies WHERE id=? AND version=?", (spec.id, spec.version)
        ).fetchone()
        if known and known[0] != digest:
            raise LibraryError(
                f"version {spec.version} already exists with different rules; "
                "change the version number in the file"
            )
        if not known:
            self._db.execute(
                "INSERT INTO strategies (hash, id, version, at, actor, source)"
                " VALUES (?,?,?,?,?,?)",
                (digest, spec.id, spec.version, datetime.now(UTC).isoformat(), actor, text),
            )
            self._audit.record(
                "strategy.uploaded",
                {"id": spec.id, "version": spec.version, "hash": digest, "actor": actor},
            )
        return self.find(digest)

    def entries(self) -> list[Entry]:
        row = self._db.execute("SELECT hash FROM active").fetchone()
        current = row[0] if row else None
        rows = self._db.execute(
            "SELECT hash, id, version, at, actor, source FROM strategies ORDER BY seq DESC"
        ).fetchall()
        return [
            Entry(h, i, v, at, actor, h == current, tuple(problems(parse(source))))
            for h, i, v, at, actor, source in rows
        ]

    def find(self, reference: str) -> Entry:
        """By version number, or by the first characters of the hash (six or more)."""
        matches = [
            e
            for e in self.entries()
            if e.version == reference or (len(reference) >= 6 and e.hash.startswith(reference))
        ]
        if len(matches) != 1:
            why = "matches several strategies" if matches else "was not found"
            raise LibraryError(f"{reference!r} {why}")
        return matches[0]

    def source(self, reference: str) -> str:
        entry = self.find(reference)
        row = self._db.execute("SELECT source FROM strategies WHERE hash=?", (entry.hash,))
        return str(row.fetchone()[0])

    def diff(self, old: str, new: str) -> str:
        before, after = self.source(old), self.source(new)
        return "\n".join(
            difflib.unified_diff(before.splitlines(), after.splitlines(), old, new, lineterm="")
        )

    def activate(self, reference: str, actor: str) -> StrategySpec:
        """Going back to an old version is the same call with the old reference."""
        entry = self.find(reference)
        if entry.problems:
            raise LibraryError("cannot activate yet: " + "; ".join(entry.problems))
        self._db.execute("INSERT OR REPLACE INTO active VALUES (1, ?)", (entry.hash,))
        self._audit.record(
            "strategy.activated", {"version": entry.version, "hash": entry.hash, "actor": actor}
        )
        return parse(self.source(entry.hash))

    def active(self) -> StrategySpec | None:
        row = self._db.execute("SELECT source FROM strategies JOIN active USING (hash)").fetchone()
        return parse(row[0]) if row else None

    def close(self) -> None:
        self._db.close()
