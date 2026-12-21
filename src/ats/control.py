"""Operating modes, activation gates and emergency controls. State survives restarts.

Any change to the strategy, the risk limits or the code changes the fingerprint,
and a changed fingerprint drops the system out of live modes and voids old
evidence. Updates therefore cannot silently re-enable live trading.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from ats.audit import AuditLog
from ats.risk import RiskLimits
from ats.strategy import StrategySpec


class Mode(StrEnum):
    RESEARCH = "research"
    PAPER = "paper"
    SUPERVISED_LIVE = "supervised_live"
    AUTONOMOUS_LIVE = "autonomous_live"

    @property
    def is_live(self) -> bool:
        return self in (Mode.SUPERVISED_LIVE, Mode.AUTONOMOUS_LIVE)


class Gate(StrEnum):
    STRATEGY_VALIDATED = "strategy_validated"
    PAPER_EVALUATED = "paper_evaluated"
    VENUE_VERIFIED = "venue_verified"
    SHUTDOWN_TESTED = "shutdown_tested"


# Live venue adapters shipped in this build. Empty means live modes cannot be
# entered at all, whatever evidence is recorded.
LIVE_ADAPTERS: tuple[str, ...] = ()

CONFIRMATIONS = {
    Mode.SUPERVISED_LIVE: "ENABLE SUPERVISED LIVE TRADING",
    Mode.AUTONOMOUS_LIVE: "ENABLE AUTONOMOUS LIVE TRADING",
}


class ControlError(RuntimeError):
    pass


def code_hash(root: Path | None = None) -> str:
    base = root or Path(__file__).parent
    digest = hashlib.sha256()
    for path in sorted(base.rglob("*.py")):
        digest.update(path.relative_to(base).as_posix().encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def fingerprint(spec: StrategySpec, limits: RiskLimits, code: str) -> str:
    parts = (spec.content_hash, limits.model_dump_json(), code)
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


class SystemControl:
    def __init__(
        self,
        path: Path | str,
        audit: AuditLog,
        spec: StrategySpec,
        limits: RiskLimits,
        *,
        code: str | None = None,
        live_adapters: tuple[str, ...] = LIVE_ADAPTERS,
    ) -> None:
        self._audit = audit
        self._spec = spec
        self._limits = limits
        self._live_adapters = live_adapters
        self._db = sqlite3.connect(str(path), isolation_level=None)
        self._db.execute("CREATE TABLE IF NOT EXISTS control (key TEXT PRIMARY KEY, value TEXT)")
        current = fingerprint(spec, limits, code or code_hash())
        self._fingerprint = current
        known = self._get("fingerprint")
        if known != current:
            self._db.execute("BEGIN IMMEDIATE")
            old_mode = Mode(self._get("mode", Mode.RESEARCH))
            self._set("fingerprint", current)
            self._set("evidence", {})
            self._set("mode", Mode.RESEARCH)
            self._db.execute("COMMIT")
            if known is not None:
                audit.record(
                    "mode.reset",
                    {
                        "from": old_mode,
                        "to": Mode.RESEARCH,
                        "why": "strategy, risk or code changed",
                    },
                )

    def _get(self, key: str, default: Any = None) -> Any:
        row = self._db.execute("SELECT value FROM control WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def _set(self, key: str, value: Any) -> None:
        self._db.execute("INSERT OR REPLACE INTO control VALUES (?,?)", (key, json.dumps(value)))

    # Read from disk every time, so a stop issued by another process takes effect at once.
    @property
    def mode(self) -> Mode:
        return Mode(self._get("mode", Mode.RESEARCH))

    @property
    def paused(self) -> bool:
        return bool(self._get("paused", False))

    @property
    def halt_reason(self) -> str | None:
        reason: str | None = self._get("halt")
        return reason

    @property
    def entries_allowed(self) -> bool:
        # Another process may have switched strategy; this one still holds the old rules.
        current = self._get("fingerprint") == self._fingerprint
        return current and not self.paused and self.halt_reason is None

    def pause(self, actor: str) -> None:
        self._set("paused", True)
        self._audit.record("entries.paused", {"actor": actor})

    def resume(self, actor: str) -> None:
        if self.halt_reason is not None:
            raise ControlError("system is halted; clear the halt first")
        self._set("paused", False)
        self._audit.record("entries.resumed", {"actor": actor})

    def halt(self, reason: str) -> None:
        """Stop new entries and leave live mode. Open positions are not touched."""
        if self.halt_reason is None:
            self._set("halt", reason)
        if self.mode.is_live:
            self._set("mode", Mode.PAPER)
        self._audit.record("system.halted", {"reason": reason})

    def clear_halt(self, actor: str) -> None:
        """Entries stay paused afterwards: resuming is a second, separate decision."""
        self._set("paused", True)
        self._set("halt", None)
        self._audit.record("system.halt_cleared", {"actor": actor})

    def record_evidence(self, gate: Gate, reference: str, actor: str) -> None:
        if not reference.strip():
            raise ControlError("evidence needs a reference to the report or test")
        evidence = self._get("evidence", {})
        evidence[gate] = {"ref": reference, "by": actor, "at": datetime.now(UTC).isoformat()}
        self._set("evidence", evidence)
        self._audit.record("gate.evidence", {"gate": gate, "ref": reference, "actor": actor})

    def blockers(self, target: Mode) -> list[str]:
        found: list[str] = []
        if target is Mode.RESEARCH:
            return found
        if gaps := self._spec.missing():
            found.append(f"strategy has {len(gaps)} unanswered items")
        if not target.is_live:
            return found
        if not self._live_adapters:
            found.append("this build has no live venue adapter")
        if not self._spec.owner_approved:
            found.append("strategy is not approved by its owner")
        if not self._limits.owner_confirmed:
            found.append("risk limits are not confirmed by their owner")
        if not self.entries_allowed:
            found.append("entries are paused or the system is halted")
        evidence = self._get("evidence", {})
        found += [f"no evidence for {gate}" for gate in Gate if gate not in evidence]
        if target is Mode.AUTONOMOUS_LIVE and self.mode is not Mode.SUPERVISED_LIVE:
            found.append("autonomous mode can only be entered from supervised live")
        return found

    def set_mode(self, target: Mode, actor: str, confirmation: str = "") -> None:
        if problems := self.blockers(target):
            raise ControlError("; ".join(problems))
        if target.is_live and confirmation != CONFIRMATIONS[target]:
            raise ControlError(f'type exactly "{CONFIRMATIONS[target]}" to confirm')
        previous = self.mode
        self._set("mode", target)
        self._audit.record("mode.changed", {"from": previous, "to": target, "actor": actor})

    def close(self) -> None:
        self._db.close()
