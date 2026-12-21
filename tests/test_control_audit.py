import sqlite3

import pytest
from conftest import limits, spec

from ats.audit import AuditLog
from ats.cli import main
from ats.control import CONFIRMATIONS, ControlError, Gate, Mode, SystemControl


def build(path, audit, code="v1", adapters=("x",), s=None, lim=None):
    lim = lim or limits(owner_confirmed=True)
    return SystemControl(path, audit, s or spec(), lim, code=code, live_adapters=adapters)


def go_live(control):
    for gate in Gate:
        control.record_evidence(gate, "report-1", "me")
    for mode in (Mode.SUPERVISED_LIVE, Mode.AUTONOMOUS_LIVE):
        control.set_mode(mode, "me", CONFIRMATIONS[mode])


def test_this_build_cannot_go_live(audit):
    control = SystemControl(":memory:", audit, spec(), limits(owner_confirmed=True), code="v1")
    with pytest.raises(ControlError, match="no live venue adapter"):
        go_live(control)


def test_each_gate_and_confirmation_is_required(audit):
    control = build(":memory:", audit)
    for gate in list(Gate)[:-1]:
        control.record_evidence(gate, "r", "me")
    phrase = CONFIRMATIONS[Mode.SUPERVISED_LIVE]
    with pytest.raises(ControlError, match="shutdown_tested"):
        control.set_mode(Mode.SUPERVISED_LIVE, "me", phrase)
    control.record_evidence(Gate.SHUTDOWN_TESTED, "r", "me")
    with pytest.raises(ControlError, match="type exactly"):
        control.set_mode(Mode.SUPERVISED_LIVE, "me", "yes")
    with pytest.raises(ControlError, match="supervised"):
        control.set_mode(Mode.AUTONOMOUS_LIVE, "me", CONFIRMATIONS[Mode.AUTONOMOUS_LIVE])
    control.set_mode(Mode.SUPERVISED_LIVE, "me", phrase)
    assert control.mode is Mode.SUPERVISED_LIVE


@pytest.mark.parametrize(
    "change",
    [
        dict(code="v2"),
        dict(s=spec(version="2")),
        dict(lim=limits(owner_confirmed=True, daily_loss="0.02")),
    ],
)
def test_any_change_drops_live_mode_and_evidence(tmp_path, audit, change):
    path = tmp_path / "c.db"
    go_live(build(path, audit))
    assert build(path, audit).mode is Mode.AUTONOMOUS_LIVE  # a plain restart keeps it
    changed = build(path, audit, **change)
    assert changed.mode is Mode.RESEARCH
    assert any("no evidence" in b for b in changed.blockers(Mode.SUPERVISED_LIVE))


def test_halt_leaves_live_survives_restart_and_needs_two_steps(tmp_path, audit):
    path = tmp_path / "c.db"
    control = build(path, audit)
    go_live(control)
    other = build(path, audit)  # a second process sees the stop immediately
    control.halt("test")
    assert not other.entries_allowed and other.mode is Mode.PAPER
    again = build(path, audit)
    with pytest.raises(ControlError):
        again.resume("me")
    again.clear_halt("me")
    assert not again.entries_allowed
    again.resume("me")
    assert again.entries_allowed


def test_audit_detects_tampering_and_redacts_secrets(tmp_path):
    path = tmp_path / "a.db"
    log = AuditLog(path)
    log.record("x", {"api_key": "abc", "nested": [{"Password": "p", "n": 1}]})
    log.record("y", {"n": 2})
    assert log.events("x")[0].payload == {
        "api_key": "[redacted]",
        "nested": [{"Password": "[redacted]", "n": 1}],
    }
    assert log.verify()
    db = sqlite3.connect(path)
    db.execute("UPDATE audit SET body='{\"n\": 3}' WHERE seq=2")
    db.commit()
    assert not log.verify()


def test_cli(tmp_path, capsys):
    state = ["--state", str(tmp_path)]
    assert main([*state, "strategy"]) == 1
    assert main([*state, "mode", "paper"]) == 1
    assert main([*state, "halt", "drill"]) == 0
    assert "halted: drill" in capsys.readouterr().out
    assert main([*state, "resume"]) == 1
    assert main([*state, "clear-halt"]) == 0
    assert main([*state, "resume"]) == 0
    assert main([*state, "audit-verify"]) == 0
    size = ["size", "--equity", "500", "--contract-size", "100", "--min-size", "0.01"]
    assert main([*size, "--stop-distance", "10"]) == 1
    assert main([*size, "--stop-distance", "2"]) == 0
    assert "size 0.02, risking 4.00" in capsys.readouterr().out
