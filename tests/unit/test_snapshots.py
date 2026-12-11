"""Tests for the configuration snapshot store."""

from __future__ import annotations

import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from freeunit_ui.snapshots import SnapshotError, SnapshotNotFoundError, SnapshotStore

DOC = {"listeners": {"*:8080": {"pass": "applications/blog"}}}


def test_save_then_load_round_trips(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    snapshot = store.save(DOC)
    assert snapshot.load() == DOC


def test_snapshot_is_not_world_readable(tmp_path: Path) -> None:
    # Snapshots hold the entire configuration, including application paths.
    store = SnapshotStore(tmp_path / "snaps")
    snapshot = store.save(DOC)
    assert stat.S_IMODE(snapshot.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(snapshot.path.parent.stat().st_mode) == 0o700


def test_a_preexisting_loose_directory_is_tightened(tmp_path: Path) -> None:
    # mkdir's mode only applies to a directory it actually creates; a
    # directory left behind more loosely permissioned - by an older version
    # of this code, or by something else entirely - must still end up 0700
    # rather than keeping whatever it already had.
    directory = tmp_path / "snaps"
    directory.mkdir()
    directory.chmod(0o755)
    store = SnapshotStore(directory)
    store.save(DOC)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_listing_is_newest_first(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    for offset in range(3):
        store.save({"n": offset}, now=base + timedelta(minutes=offset))
    listed = store.list()
    assert [snap.load()["n"] for snap in listed] == [2, 1, 0]


def test_listing_is_empty_before_the_directory_exists(tmp_path: Path) -> None:
    assert SnapshotStore(tmp_path / "absent").list() == []


def test_unrelated_files_are_ignored(tmp_path: Path) -> None:
    tmp_path.mkdir(exist_ok=True)
    (tmp_path / "notes.json").write_text("{}")
    assert SnapshotStore(tmp_path).list() == []


def test_pruning_keeps_the_newest(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path, keep=2)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    for offset in range(5):
        store.save({"n": offset}, now=base + timedelta(minutes=offset))
    assert [snap.load()["n"] for snap in store.list()] == [4, 3]


def test_get_by_name(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    saved = store.save(DOC)
    assert store.get(saved.name).load() == DOC


def test_get_rejects_unknown_names(tmp_path: Path) -> None:
    # The name is matched against the listing, never used to build a path, so a
    # traversal attempt simply does not match anything.
    store = SnapshotStore(tmp_path)
    store.save(DOC)
    for name in ("nope", "../../etc/passwd", "/etc/passwd"):
        with pytest.raises(SnapshotNotFoundError):
            store.get(name)


def test_unwritable_directory_is_reported(tmp_path: Path) -> None:
    blocker = tmp_path / "blocked"
    blocker.write_text("I am a file, not a directory")
    with pytest.raises(SnapshotError):
        SnapshotStore(blocker / "snaps").save(DOC)


def test_corrupt_snapshot_is_reported(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    snapshot = store.save(DOC)
    snapshot.path.write_text("{ not json")
    with pytest.raises(SnapshotError):
        snapshot.load()


def test_an_outcome_is_recorded_against_the_snapshot(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    snapshot = store.save(DOC, author="alice", reason="why")
    assert store.list()[0].outcome is None
    store.record_outcome(snapshot.name, "rejected")
    listed = store.list()[0]
    assert (listed.outcome, listed.author, listed.reason) == ("rejected", "alice", "why")
    meta = tmp_path / f"{snapshot.name}.meta.json"
    assert stat.S_IMODE(meta.stat().st_mode) == 0o600
    assert not list(tmp_path.glob("*.tmp"))


def test_recording_an_outcome_for_an_unknown_snapshot_fails(tmp_path: Path) -> None:
    with pytest.raises(SnapshotNotFoundError):
        SnapshotStore(tmp_path).record_outcome("20990101T000000000000Z", "applied")


def test_an_unwritable_outcome_is_a_snapshot_error(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    snapshot = store.save(DOC)
    tmp_path.chmod(0o500)
    try:
        with pytest.raises(SnapshotError, match="outcome"):
            store.record_outcome(snapshot.name, "applied")
    finally:
        tmp_path.chmod(0o700)


def test_a_lock_that_cannot_be_opened_is_a_snapshot_error(tmp_path: Path) -> None:
    # C6: this used to escape as a bare OSError and a 500.
    store = SnapshotStore(tmp_path)
    (tmp_path / ".lock").mkdir()
    with pytest.raises(SnapshotError, match="lock"), store.lock():
        pass  # pragma: no cover - never entered


def test_a_failure_to_prune_does_not_fail_the_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = SnapshotStore(tmp_path, keep=1)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    store.save(DOC, now=start)

    def refuse(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr(Path, "unlink", refuse)
    store.save(DOC, now=start + timedelta(seconds=1))
    assert "cannot prune" in caplog.text
    assert len(store.list()) == 2
