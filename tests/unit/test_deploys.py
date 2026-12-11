"""Tests for deploy requests: ref checks, the spool, and their state."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from freeunit_ui.deploys import (
    ACCEPTED_PER_HOOK,
    MAX_REF,
    MAX_REQUEST_BYTES,
    MAX_STATUS_BYTES,
    QUEUED,
    REQUEST_ID,
    DeployLog,
    DeployRecord,
    DeployRequest,
    DeployState,
    InvalidRefError,
    ShownDeploy,
    Spool,
    SpoolUnavailableError,
    StatusUnreadableError,
    check_ref,
    new_request_id,
)
from freeunit_ui.restarts import RESTARTED, LastRestart, RestartLog

NOW = datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)
ID = "0123456789abcdef0123456789abcdef"
OTHER_ID = "fedcba9876543210fedcba9876543210"

needs_permissions = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")


def _request(**changes: Any) -> DeployRequest:
    values: dict[str, Any] = {
        "id": ID,
        "app": "shop",
        "ref": "refs/tags/v1.2.3",
        "hook": "shop-ci",
        "requested_at": NOW,
        "peer_uid": 1003,
    }
    values.update(changes)
    return DeployRequest(**values)


def _record(**changes: Any) -> DeployRecord:
    values: dict[str, Any] = {
        "id": ID,
        "app": "shop",
        "ref": "refs/tags/v1.2.3",
        "hook": "shop-ci",
        "at": NOW,
    }
    values.update(changes)
    return DeployRecord(**values)


@pytest.fixture
def spool_dir(tmp_path: Path) -> Path:
    root = tmp_path / "spool"
    root.mkdir()
    (root / "requests").mkdir(mode=0o730)
    (root / "status").mkdir(mode=0o750)
    return root


@pytest.fixture
def spool(spool_dir: Path) -> Spool:
    return Spool(spool_dir)


@pytest.fixture(params=[0o000, 0o077], ids=["umask-000", "umask-077"])
def any_umask(request: pytest.FixtureRequest) -> Iterator[None]:
    previous = os.umask(request.param)
    try:
        yield
    finally:
        os.umask(previous)


# --- refs ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ref",
    [
        "refs/heads/main",
        "refs/tags/v1.2.3",
        "refs/heads/feature/new-checkout_2",
        "refs/tags/release+build.7",
        "refs/heads/-dash-is-git-legal",
        "refs/tags/" + "v" * (MAX_REF - len("refs/tags/")),
    ],
)
def test_full_branch_and_tag_refs_are_accepted(ref: str) -> None:
    assert check_ref(ref) == ref


@pytest.mark.parametrize(
    "ref",
    [
        None,
        1,
        ["refs/heads/main"],
        {"name": "refs/heads/main"},
        "",
        "main",
        "v1.2.3",
        "HEAD",
        "refs/heads/",
        "refs/tags/",
        "refs/remotes/origin/main",
        "refs/pull/1/head",
        "refs/heads/main\n",
        "\nrefs/heads/main",
        " refs/heads/main",
        "refs/heads/two words",
        "refs/heads/a..b",
        "refs/heads/..",
        "refs/heads//main",
        "refs/heads/main/",
        "refs/heads/main.lock",
        "refs/heads/main.lock/x",
        "refs/heads/main.",
        "refs/heads/.hidden",
        "refs/heads/a/./b",
        "refs/heads/a@{1}",
        "refs/heads/a~1",
        "refs/heads/a^",
        "refs/heads/a:b",
        "refs/heads/a\\b",
        "refs/heads/*",
        "refs/heads/a?",
        "refs/heads/café",
        "refs/heads/a\x00b",
        "refs/tags/" + "v" * (MAX_REF - len("refs/tags/") + 1),
    ],
)
def test_anything_else_is_refused(ref: Any) -> None:
    with pytest.raises(InvalidRefError):
        check_ref(ref)


def test_request_ids_are_fresh_and_32_hex() -> None:
    ids = {new_request_id() for _ in range(50)}
    assert len(ids) == 50
    assert all(REQUEST_ID.fullmatch(value) for value in ids)


# --- the request file -----------------------------------------------------------------


def test_a_request_encodes_to_exactly_the_agreed_keys() -> None:
    assert _request().encode() == (
        b'{"version":1,"id":"0123456789abcdef0123456789abcdef","app":"shop",'
        b'"ref":"refs/tags/v1.2.3","hook":"shop-ci","requested_at":"2026-12-11T10:00:00Z",'
        b'"peer_uid":1003}'
    )


def test_an_unknown_peer_is_null_and_times_are_utc_seconds() -> None:
    local = datetime(2026, 12, 11, 12, 0, 0, 999_999, tzinfo=timezone(timedelta(hours=1)))
    document = json.loads(_request(peer_uid=None, requested_at=local).encode())
    assert document["peer_uid"] is None
    assert document["requested_at"] == "2026-12-11T11:00:00Z"


def test_a_request_is_ascii_whatever_the_application_is_called() -> None:
    data = _request(app="café").encode()
    assert data.isascii()
    assert json.loads(data)["app"] == "café"


def test_a_request_over_the_size_limit_cannot_be_encoded() -> None:
    with pytest.raises(ValueError, match=f"at most {MAX_REQUEST_BYTES} bytes"):
        _request(app="a" * MAX_REQUEST_BYTES).encode()


def test_the_longest_deployable_name_fits() -> None:
    # The hooks file allows 255 characters; even escaped, that stays under the limit.
    assert len(_request(app="\U0001f680" * 255).encode()) <= MAX_REQUEST_BYTES


# --- writing into the spool -----------------------------------------------------------


def test_a_submitted_request_is_one_0640_file_with_its_content(
    spool: Spool, spool_dir: Path, any_umask: None
) -> None:
    path = spool.submit(_request())
    assert path == spool_dir / "requests" / f"{ID}.json"
    assert path.read_bytes() == _request().encode()
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert sorted(p.name for p in path.parent.iterdir()) == [f"{ID}.json"]


def test_a_request_appears_only_when_complete(
    spool: Spool, spool_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, str, bytes, bool]] = []
    rename = os.rename

    def watching(source: Any, target: Any) -> None:
        seen.append(
            (Path(source).name, Path(target).name, Path(source).read_bytes(), Path(target).exists())
        )
        rename(source, target)

    monkeypatch.setattr(os, "rename", watching)
    spool.submit(_request())
    # Written in full under the staging name, then renamed into place in one step.
    assert seen == [(f"{ID}.json.tmp", f"{ID}.json", _request().encode(), False)]


def test_the_staging_file_is_flushed_before_the_rename(
    spool: Spool, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    fsync, rename = os.fsync, os.rename

    def syncing(fd: int) -> None:
        order.append("fsync")
        fsync(fd)

    def renaming(source: Any, target: Any) -> None:
        order.append("rename")
        rename(source, target)

    monkeypatch.setattr(os, "fsync", syncing)
    monkeypatch.setattr(os, "rename", renaming)
    spool.submit(_request())
    assert order == ["fsync", "rename"]


def test_an_existing_staging_file_is_neither_reused_nor_removed(
    spool: Spool, spool_dir: Path
) -> None:
    planted = spool_dir / "requests" / f"{ID}.json.tmp"
    planted.write_bytes(b"not ours")
    with pytest.raises(SpoolUnavailableError, match="Cannot create"):
        spool.submit(_request())
    assert planted.read_bytes() == b"not ours"
    assert not (spool_dir / "requests" / f"{ID}.json").exists()


def test_a_symlink_in_the_staging_name_is_not_followed(
    spool: Spool, spool_dir: Path, tmp_path: Path
) -> None:
    target = tmp_path / "elsewhere"
    (spool_dir / "requests" / f"{ID}.json.tmp").symlink_to(target)
    with pytest.raises(SpoolUnavailableError):
        spool.submit(_request())
    assert not target.exists()


def test_a_failed_write_leaves_nothing_behind(
    spool: Spool, spool_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(fd: int) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fsync", failing)
    with pytest.raises(SpoolUnavailableError, match="No space left"):
        spool.submit(_request())
    assert list((spool_dir / "requests").iterdir()) == []


def test_a_missing_spool_is_unavailable(tmp_path: Path) -> None:
    with pytest.raises(SpoolUnavailableError, match="Cannot create"):
        Spool(tmp_path / "absent").submit(_request())


@needs_permissions
def test_a_spool_this_account_may_not_write_is_unavailable(spool: Spool, spool_dir: Path) -> None:
    requests = spool_dir / "requests"
    requests.chmod(0o500)
    try:
        with pytest.raises(SpoolUnavailableError):
            spool.submit(_request())
    finally:
        requests.chmod(0o730)


# --- reading a status -----------------------------------------------------------------


def _status(spool_dir: Path, content: bytes | str, request_id: str = ID) -> Path:
    path = spool_dir / "status" / f"{request_id}.json"
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    return path


def test_no_status_file_is_none(spool: Spool) -> None:
    assert spool.status(ID) is None
    assert spool.state_of(ID, "shop") == QUEUED


def test_a_missing_status_directory_reads_as_no_status(tmp_path: Path) -> None:
    assert Spool(tmp_path / "absent").status(ID) is None


def test_a_status_file_is_returned_byte_for_byte(spool: Spool, spool_dir: Path) -> None:
    content = '{ "app": "shop",  "state": "running", "log_tail": ["café"] }\n'
    _status(spool_dir, content)
    status = spool.status(ID)
    assert status is not None
    assert status.raw == content.encode()
    assert status.app == "shop"
    assert status.state == "running"
    assert spool.state_of(ID, "shop") == "running"


def test_a_status_for_another_application_says_nothing(spool: Spool, spool_dir: Path) -> None:
    _status(spool_dir, '{"app": "blog", "state": "succeeded"}')
    assert spool.state_of(ID, "shop") is None


def test_a_status_without_a_state_says_nothing(spool: Spool, spool_dir: Path) -> None:
    _status(spool_dir, '{"app": "shop", "state": 3}')
    status = spool.status(ID)
    assert status is not None
    assert status.state is None
    assert spool.state_of(ID, "shop") is None


@pytest.mark.parametrize("content", ["{not json", "[]", '"succeeded"', b"\xff\xfe"])
def test_a_status_that_is_no_json_object_is_unreadable(
    spool: Spool, spool_dir: Path, content: str | bytes
) -> None:
    _status(spool_dir, content)
    with pytest.raises(StatusUnreadableError, match="not a JSON object"):
        spool.status(ID)
    assert spool.state_of(ID, "shop") is None


def test_an_oversized_status_is_unreadable(spool: Spool, spool_dir: Path) -> None:
    _status(spool_dir, '{"app": "shop", "pad": "' + "x" * MAX_STATUS_BYTES + '"}')
    with pytest.raises(StatusUnreadableError, match="over"):
        spool.status(ID)


@needs_permissions
def test_a_status_this_account_may_not_read_is_unavailable(spool: Spool, spool_dir: Path) -> None:
    _status(spool_dir, '{"app": "shop"}').chmod(0o000)
    with pytest.raises(SpoolUnavailableError, match="Cannot read"):
        spool.status(ID)
    assert spool.state_of(ID, "shop") is None


# --- the deploy state -----------------------------------------------------------------


def test_an_accepted_request_is_remembered_per_application_and_per_hook(
    tmp_path: Path,
) -> None:
    log = DeployLog(tmp_path)
    with log.transaction() as state:
        state.accept(_record())
    again = DeployLog(tmp_path)
    assert again.read().last == {"shop": _record()}
    assert again.accepted("shop-ci", ID) == _record()
    assert again.accepted("other-hook", ID) is None
    assert again.accepted("shop-ci", OTHER_ID) is None
    assert stat.S_IMODE(log.path.stat().st_mode) == 0o600


def test_only_the_newest_requests_of_a_hook_are_kept(tmp_path: Path) -> None:
    log = DeployLog(tmp_path)
    ids = [f"{n:032x}" for n in range(ACCEPTED_PER_HOOK + 5)]
    with log.transaction() as state:
        for request_id in ids:
            state.accept(_record(id=request_id))
    kept = log.read().accepted["shop-ci"]
    assert [record.id for record in kept] == ids[-ACCEPTED_PER_HOOK:]
    assert log.accepted("shop-ci", ids[0]) is None
    assert log.read().last["shop"].id == ids[-1]


def test_deploys_and_restarts_share_the_file_without_dropping_each_other(
    tmp_path: Path,
) -> None:
    restarts = RestartLog(tmp_path)
    deploys = DeployLog(tmp_path)
    restart = LastRestart(at=NOW, via="hook:shop-deploy", outcome=RESTARTED)
    restarts.record("shop", restart)
    with deploys.transaction() as state:
        state.accept(_record())
    restarts.record("blog", restart)
    assert restarts.read() == {"shop": restart, "blog": restart}
    assert deploys.read().last == {"shop": _record()}
    stored = json.loads(deploys.path.read_text())
    assert set(stored) == {"version", "applications", "deploys", "deploy_requests"}


def test_an_unchanged_deploy_transaction_writes_nothing(tmp_path: Path) -> None:
    log = DeployLog(tmp_path)
    with log.transaction():
        pass
    assert not log.path.exists()


def test_a_deploy_transaction_that_raises_stores_nothing(tmp_path: Path) -> None:
    log = DeployLog(tmp_path)

    def change_then_fail() -> None:
        with log.transaction() as state:
            state.accept(_record())
            raise RuntimeError

    with pytest.raises(RuntimeError):
        change_then_fail()
    assert log.read() == DeployState()


@pytest.mark.parametrize(
    "document",
    [
        {"deploys": [], "deploy_requests": []},
        {"deploys": {"shop": "yesterday"}, "deploy_requests": {"shop-ci": "all of them"}},
        {"deploys": {"blog": _record().to_json()}},  # filed under the wrong application
        {"deploy_requests": {"blog-ci": [_record().to_json()]}},  # under the wrong hook
        {"deploys": {"shop": {**_record().to_json(), "id": "not-hex"}}},
        {"deploys": {"shop": {**_record().to_json(), "at": "noon"}}},
        {"deploys": {"shop": {**_record().to_json(), "at": "2026-12-11T10:00:00"}}},
        {"deploys": {"shop": {**_record().to_json(), "ref": 7}}},
        {"deploys": {"shop": {k: v for k, v in _record().to_json().items() if k != "hook"}}},
    ],
)
def test_damaged_deploy_entries_are_skipped(tmp_path: Path, document: dict[str, Any]) -> None:
    log = DeployLog(tmp_path)
    log.path.write_text(json.dumps(document))
    state = log.read()
    assert state.last == {}
    assert all(records == [] for records in state.accepted.values())


def test_stored_times_come_back_in_utc(tmp_path: Path) -> None:
    log = DeployLog(tmp_path)
    stored = {**_record().to_json(), "at": "2026-12-11T11:00:00+01:00"}
    log.path.write_text(json.dumps({"deploys": {"shop": stored}}))
    assert log.read().last["shop"].at == NOW
    assert log.read().last["shop"].at.utcoffset() == timedelta(0)


@pytest.mark.parametrize(
    ("age", "expected"),
    [(0.0, 30), (10.0, 20), (30.0, None), (-60.0, None)],
)
def test_a_deploy_request_blocks_the_next_for_min_interval(
    age: float, expected: int | None
) -> None:
    assert _record().blocks_for(30, NOW + timedelta(seconds=age)) == expected


def test_the_overview_reads_the_queue_for_each_last_request(
    tmp_path: Path, spool: Spool, spool_dir: Path
) -> None:
    log = DeployLog(tmp_path)
    with log.transaction() as state:
        state.accept(_record())
        state.accept(_record(id=OTHER_ID, app="blog"))
    _status(spool_dir, '{"app": "blog", "state": "failed"}', OTHER_ID)
    shown = log.shown(spool)
    assert shown["shop"] == ShownDeploy(_record(), QUEUED)
    assert (shown["shop"].result, shown["shop"].troubled) == (QUEUED, False)
    assert (shown["blog"].result, shown["blog"].troubled) == ("failed", True)


@pytest.mark.parametrize(
    ("state", "result", "troubled"),
    [
        ("succeeded", "succeeded", False),
        ("running", "running", False),
        ("rejected", "rejected", True),
        (None, "status unknown", False),
    ],
)
def test_how_a_deploy_request_is_described(state: str | None, result: str, troubled: bool) -> None:
    shown = ShownDeploy(_record(), state)
    assert (shown.result, shown.troubled) == (result, troubled)
