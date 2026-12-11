"""Tests for the shared record of the last restart of each application."""

from __future__ import annotations

import json
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from freeunit_ui.restarts import (
    OUTCOME_UNKNOWN,
    RESTARTED,
    LastRestart,
    RestartLog,
    RestartLogError,
)

NOW = datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)


def _entry(**changes: object) -> LastRestart:
    values: dict[str, object] = {"at": NOW, "via": "hook:shop-deploy", "outcome": RESTARTED}
    values.update(changes)
    return LastRestart(**values)  # type: ignore[arg-type]


def test_an_absent_file_reads_as_empty(tmp_path: Path) -> None:
    assert RestartLog(tmp_path / "missing").read() == {}


def test_a_recorded_restart_survives_a_new_instance(tmp_path: Path) -> None:
    RestartLog(tmp_path).record("shop", _entry(health="ok"))
    again = RestartLog(tmp_path).read()
    assert again == {"shop": _entry(health="ok")}


def test_the_file_is_private_and_plain_json(tmp_path: Path) -> None:
    log = RestartLog(tmp_path / "state")
    log.record("shop", _entry())
    assert stat.S_IMODE(log.path.stat().st_mode) == 0o600
    stored = json.loads(log.path.read_text())
    assert stored["version"] == 1
    assert stored["applications"]["shop"]["via"] == "hook:shop-deploy"
    assert stored["applications"]["shop"]["at"] == NOW.isoformat()
    # No staging file is left behind once the replace is done.
    assert sorted(p.name for p in log.path.parent.iterdir()) == [".restarts.lock", "restarts.json"]


def _change_then_fail(log: RestartLog) -> None:
    with log.transaction() as entries:
        entries["shop"] = _entry()
        raise RuntimeError


def test_nothing_is_stored_when_the_body_raises(tmp_path: Path) -> None:
    log = RestartLog(tmp_path)
    with pytest.raises(RuntimeError):
        _change_then_fail(log)
    assert log.read() == {}


def test_an_unchanged_transaction_writes_nothing(tmp_path: Path) -> None:
    log = RestartLog(tmp_path)
    with log.transaction():
        pass
    assert not log.path.exists()


def test_settle_fills_in_the_health_of_the_same_restart(tmp_path: Path) -> None:
    log = RestartLog(tmp_path)
    entry = _entry()
    log.record("shop", entry)
    log.settle("shop", entry, "failed")
    assert log.read()["shop"].health == "failed"


def test_settle_leaves_a_newer_restart_alone(tmp_path: Path) -> None:
    log = RestartLog(tmp_path)
    first = _entry()
    newer = _entry(at=NOW + timedelta(seconds=5), via="ui:alice", health="skipped")
    log.record("shop", newer)
    log.settle("shop", first, "failed")
    assert log.read()["shop"] == newer


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[]",
        '{"applications": []}',
        '{"applications": {"shop": "yesterday"}}',
        '{"applications": {"shop": {"at": "noon", "via": "ui", "outcome": "restarted"}}}',
        '{"applications": {"shop": {"at": "2026-12-11T10:00:00", "via": "ui", "outcome": "x"}}}',
        '{"applications": {"shop": {"at": "2026-12-11T10:00:00+00:00", "via": 1}}}',
    ],
)
def test_a_damaged_file_reads_as_empty(tmp_path: Path, content: str) -> None:
    log = RestartLog(tmp_path)
    log.path.write_text(content)
    assert log.read() == {}


def test_an_unreadable_file_reads_as_empty(tmp_path: Path) -> None:
    log = RestartLog(tmp_path)
    log.path.mkdir()  # reading a directory fails with an OSError other than "missing"
    assert log.read() == {}


def test_timestamps_with_another_offset_are_shown_in_utc(tmp_path: Path) -> None:
    log = RestartLog(tmp_path)
    stored = {"at": "2026-12-11T11:00:00+01:00", "via": "ui", "outcome": RESTARTED, "health": 3}
    log.path.write_text(json.dumps({"applications": {"shop": stored}}))
    entry = log.read()["shop"]
    assert entry.at == NOW
    assert entry.at.utcoffset() == timedelta(0)
    assert entry.health is None


def test_a_lock_that_cannot_be_taken_is_an_error(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("")
    with pytest.raises(RestartLogError, match="Cannot lock"):
        RestartLog(blocker / "state").record("shop", _entry())


def test_a_state_that_cannot_be_written_is_an_error(tmp_path: Path) -> None:
    log = RestartLog(tmp_path)
    (tmp_path / ".restarts.json.tmp").mkdir()  # the staging name is taken by a directory
    with pytest.raises(RestartLogError, match="Cannot write"):
        log.record("shop", _entry())


# --- rate limit and display -------------------------------------------------


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        (0.0, 30),
        (0.4, 30),
        (10.0, 20),
        (29.5, 1),
        (30.0, None),
        (3600.0, None),
        (-60.0, None),  # the clock went backwards: no reason to refuse a deploy
    ],
)
def test_blocks_for(age: float, expected: int | None) -> None:
    now = NOW + timedelta(seconds=age)
    assert _entry().blocks_for(30, now) == expected


def test_an_unknown_outcome_counts_towards_the_limit() -> None:
    assert _entry(outcome=OUTCOME_UNKNOWN).blocks_for(30, NOW) == 30


def test_any_other_outcome_does_not() -> None:
    assert _entry(outcome="rejected").blocks_for(30, NOW) is None


def test_no_interval_never_blocks() -> None:
    assert _entry().blocks_for(0, NOW) is None


@pytest.mark.parametrize(
    ("entry", "result", "troubled"),
    [
        (_entry(health="ok"), "healthy", False),
        (_entry(health="failed"), "health check failed", True),
        (_entry(health="skipped"), "no health check", False),
        (_entry(health=None), "health check pending", False),
        (_entry(outcome=OUTCOME_UNKNOWN), OUTCOME_UNKNOWN, True),
    ],
)
def test_how_a_restart_is_described(entry: LastRestart, result: str, troubled: bool) -> None:
    assert entry.result == result
    assert entry.troubled is troubled
