"""Make sure only one trading process uses a state folder."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def single_process(path: Path) -> Iterator[None]:
    """Hold a database lock for as long as the process lives. A crash releases it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), isolation_level=None, timeout=0)
    try:
        db.execute("BEGIN EXCLUSIVE")
    except sqlite3.OperationalError:
        db.close()
        raise RuntimeError("the bot is already running with this state folder") from None
    try:
        yield
    finally:
        db.close()
