"""Tests for deploy requests through hooks: the routes, the spool, the state, the traces."""

from __future__ import annotations

import json
import logging
import os
import socket
import stat
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from flask import Flask
from flask.testing import FlaskClient
from werkzeug.test import TestResponse

from freeunit_ui.app import create_app, create_hooks_app
from freeunit_ui.audit import LOGGER_NAME
from freeunit_ui.deploys import REQUEST_ID, DeployLog
from freeunit_ui.hooks import token_digest
from freeunit_ui.restarts import RestartLog, StateFileError
from freeunit_ui.settings import Settings
from freeunit_ui.unit import UnitRestartClient, UnitWriteClient
from tests.conftest import make_client, make_handler
from tests.markup import table_rows
from tests.web.conftest import Recorder, as_proxy, write_settings

CI_TOKEN = "deploying-ci-token-for-the-tests-0123456789ab"
FAST_TOKEN = "deploying-without-interval-0123456789abcdefgh"
RESTART_TOKEN = "restart-only-token-for-the-tests-0123456789a"

DEPLOY = "/hooks/blog-ci/deploy/blog"
FAST = "/hooks/fast-ci/deploy/blog"
TAG = "refs/tags/v1.2.3"

HOOKS = f"""
[hooks.blog-ci]
applications = ["blog", "shop"]
token_sha256 = "{token_digest(CI_TOKEN)}"
deploy = true

[hooks.fast-ci]
applications = ["blog"]
token_sha256 = "{token_digest(FAST_TOKEN)}"
deploy = true
min_interval = 0

[hooks.blog-deploy]
applications = ["blog"]
token_sha256 = "{token_digest(RESTART_TOKEN)}"
"""


def bearer(token: str = CI_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def make_spool(root: Path) -> Path:
    root.mkdir(exist_ok=True)
    (root / "requests").mkdir(mode=0o730, exist_ok=True)
    (root / "status").mkdir(mode=0o750, exist_ok=True)
    return root


def hook_values(tmp_path: Path, **overrides: Any) -> dict[str, Any]:
    path = tmp_path / "hooks.toml"
    path.write_text(HOOKS)
    path.chmod(0o640)
    values: dict[str, Any] = {
        "enable_hooks": True,
        "hooks_file": path,
        "state_dir": tmp_path / "state",
        "snapshot_dir": tmp_path / "snaps",
        "deploy_spool": tmp_path / "spool",
    }
    values.update(overrides)
    return values


def restart_factory(handler: Callable[[httpx.Request], httpx.Response]) -> Any:
    def factory() -> UnitRestartClient:
        return UnitRestartClient(
            httpx.Client(transport=httpx.MockTransport(handler), base_url="http://unit")
        )

    return factory


@pytest.fixture
def spool(tmp_path: Path) -> Path:
    return make_spool(tmp_path / "spool")


@pytest.fixture
def hooks_app(tmp_path: Path, recorder: Recorder, spool: Path) -> Flask:
    return create_hooks_app(
        Settings(**hook_values(tmp_path)), restart_client_factory=restart_factory(recorder)
    )


@pytest.fixture
def hooks(hooks_app: Flask) -> Iterator[FlaskClient]:
    with hooks_app.test_client() as client:
        yield client


def main_app(tmp_path: Path, recorder: Recorder, *, writes: bool = True) -> Flask:
    values = hook_values(tmp_path)
    settings = (
        write_settings(values.pop("snapshot_dir"), **values) if writes else Settings(**values)
    )

    def writer() -> UnitWriteClient:
        return UnitWriteClient(
            httpx.Client(transport=httpx.MockTransport(recorder), base_url="http://unit")
        )

    return create_app(
        settings,
        client_factory=writer,
        write_client_factory=writer,
        restart_client_factory=restart_factory(recorder),
    )


def request_deploy(
    client: FlaskClient, path: str = DEPLOY, ref: Any = TAG, token: str = CI_TOKEN
) -> TestResponse:
    return client.post(path, json={"ref": ref}, headers=bearer(token))


def request_files(spool: Path) -> list[Path]:
    return sorted((spool / "requests").iterdir())


def write_status(spool: Path, request_id: str, **document: Any) -> bytes:
    content = json.dumps(document, indent=2).encode() + b"\n"
    (spool / "status" / f"{request_id}.json").write_bytes(content)
    return content


def audit_entries(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    return [json.loads(r.getMessage()) for r in caplog.records if r.name == LOGGER_NAME]


# --- requesting ----------------------------------------------------------------------


def test_a_deploy_request_is_accepted_and_spooled(hooks: FlaskClient, spool: Path) -> None:
    response = request_deploy(hooks)
    assert response.status_code == 202
    body = response.get_json()
    assert set(body) == {"id", "status"}
    assert REQUEST_ID.fullmatch(body["id"])
    assert body["status"] == f"{DEPLOY}/{body['id']}"

    (path,) = request_files(spool)
    assert path.name == f"{body['id']}.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    raw = path.read_bytes()
    assert b" " not in raw  # compact
    assert len(raw) <= 4096
    document = json.loads(raw)
    assert list(document) == [
        "version",
        "id",
        "app",
        "ref",
        "hook",
        "requested_at",
        "peer_uid",
    ]
    assert document["version"] == 1
    assert document["id"] == body["id"]
    assert (document["app"], document["ref"], document["hook"]) == ("blog", TAG, "blog-ci")
    assert document["requested_at"].endswith("Z")
    assert document["peer_uid"] is None


def test_a_branch_can_be_requested(hooks: FlaskClient, spool: Path) -> None:
    response = request_deploy(hooks, ref="refs/heads/main")
    assert response.status_code == 202
    (path,) = request_files(spool)
    assert json.loads(path.read_bytes())["ref"] == "refs/heads/main"


def test_the_body_need_not_be_labelled_json(hooks: FlaskClient, spool: Path) -> None:
    response = hooks.post(DEPLOY, data=json.dumps({"ref": TAG}), headers=bearer())
    assert response.status_code == 202


def test_the_caller_behind_the_socket_goes_into_the_request(
    hooks: FlaskClient, spool: Path
) -> None:
    ours, theirs = socket.socketpair(socket.AF_UNIX)
    with ours, theirs:
        response = hooks.post(
            DEPLOY,
            json={"ref": TAG},
            headers=bearer(),
            environ_overrides={"gunicorn.socket": ours},
        )
    assert response.status_code == 202
    (path,) = request_files(spool)
    assert json.loads(path.read_bytes())["peer_uid"] == os.getuid()


def test_nothing_is_restarted_and_unitd_is_not_asked(tmp_path: Path, spool: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(500)

    app = create_hooks_app(
        Settings(**hook_values(tmp_path)), restart_client_factory=restart_factory(handler)
    )
    assert request_deploy(app.test_client()).status_code == 202
    assert calls == []
    assert RestartLog(tmp_path / "state").read() == {}


# --- refusals --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {CI_TOKEN}"}],
)
def test_a_missing_or_wrong_token_is_401(
    hooks: FlaskClient, spool: Path, headers: dict[str, str]
) -> None:
    response = hooks.post(DEPLOY, json={"ref": TAG}, headers=headers)
    assert response.status_code == 401
    assert response.get_json() == {"error": "Unauthorized."}
    assert response.headers["WWW-Authenticate"].startswith("Bearer")
    assert request_files(spool) == []


def test_an_unknown_hook_answers_like_a_wrong_token(hooks: FlaskClient, spool: Path) -> None:
    unknown = request_deploy(hooks, "/hooks/no-such-hook/deploy/blog")
    wrong = request_deploy(hooks, token="wrong")
    assert unknown.status_code == wrong.status_code == 401
    assert unknown.get_data() == wrong.get_data()


def test_a_restart_only_hook_may_not_deploy(hooks: FlaskClient, spool: Path) -> None:
    response = request_deploy(hooks, "/hooks/blog-deploy/deploy/blog", token=RESTART_TOKEN)
    assert response.status_code == 403
    assert request_files(spool) == []


def test_another_hooks_token_does_not_open_this_hook(hooks: FlaskClient, spool: Path) -> None:
    assert request_deploy(hooks, token=FAST_TOKEN).status_code == 401


def test_an_application_the_hook_does_not_name_is_404(hooks: FlaskClient, spool: Path) -> None:
    response = request_deploy(hooks, "/hooks/blog-ci/deploy/docs")
    assert response.status_code == 404
    assert request_files(spool) == []


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"refs/tags/v1.2.3",
        b"{not json",
        b'["refs/tags/v1.2.3"]',
        b"{}",
        b'{"ref": "refs/tags/v1.2.3", "app": "shop"}',
        b'{"ref": null}',
        b'{"ref": 1}',
        b'{"ref": "v1.2.3"}',
        b'{"ref": "refs/heads/main\\n"}',
        b'{"ref": "refs/heads/../../etc"}',
        b'{"ref": "refs/heads/a//b"}',
        b'{"ref": "refs/heads/main/"}',
        b'{"ref": "refs/heads/main.lock"}',
        b'{"ref": "refs/heads/$(id)"}',
        b'{"ref": "refs/remotes/origin/main"}',
        b'{"ref": "refs/tags/' + b"v" * 200 + b'"}',
    ],
)
def test_a_body_that_is_not_a_usable_ref_is_400(
    hooks: FlaskClient, spool: Path, body: bytes
) -> None:
    response = hooks.post(
        DEPLOY, data=body, headers={**bearer(), "Content-Type": "application/json"}
    )
    assert response.status_code == 400
    error = response.get_json()["error"]
    assert error in {
        'The body must be a JSON object with exactly one member, "ref".',
        "ref must be a full git ref such as refs/tags/v1.2.3 or refs/heads/main, without "
        "'..', '//', a trailing '/' or '.', a component starting with '.', or '.lock'.",
    }
    assert request_files(spool) == []


def test_a_large_body_is_413(hooks: FlaskClient, spool: Path) -> None:
    response = request_deploy(hooks, ref="refs/tags/" + "v" * 2000)
    assert response.status_code == 413
    assert request_files(spool) == []


def test_a_large_body_is_413_on_the_main_app_too(
    tmp_path: Path, recorder: Recorder, spool: Path
) -> None:
    with main_app(tmp_path, recorder).test_client() as client:
        response = request_deploy(client, ref="refs/tags/" + "v" * 2000)
    assert response.status_code == 413
    assert response.is_json


def test_a_second_request_within_the_interval_is_429(hooks: FlaskClient, spool: Path) -> None:
    assert request_deploy(hooks).status_code == 202
    response = request_deploy(hooks, ref="refs/tags/v1.2.4")
    assert response.status_code == 429
    retry_after = int(response.headers["Retry-After"])
    assert 1 <= retry_after <= 30
    assert response.get_json()["retry_after"] == retry_after
    assert len(request_files(spool)) == 1


def test_the_interval_is_per_application_and_counts_every_hooks_requests(
    hooks: FlaskClient, spool: Path
) -> None:
    assert request_deploy(hooks).status_code == 202
    assert request_deploy(hooks, "/hooks/blog-ci/deploy/shop").status_code == 202
    # fast-ci's own interval is 0, so blog-ci's request does not hold it back ...
    assert request_deploy(hooks, FAST, token=FAST_TOKEN).status_code == 202
    # ... but its request holds back blog-ci, whose interval is 30 seconds.
    assert request_deploy(hooks).status_code == 429
    assert len(request_files(spool)) == 3


def test_deploy_requests_and_restarts_are_limited_separately(
    hooks: FlaskClient, recorder: Recorder, spool: Path
) -> None:
    assert hooks.post("/hooks/blog-ci/restart/blog", headers=bearer()).status_code == 200
    assert request_deploy(hooks).status_code == 202
    assert hooks.post("/hooks/blog-ci/restart/blog", headers=bearer()).status_code == 429
    assert len(recorder.writes) == 1


def test_a_missing_spool_is_503_and_costs_nothing(tmp_path: Path, recorder: Recorder) -> None:
    app = create_hooks_app(
        Settings(**hook_values(tmp_path)), restart_client_factory=restart_factory(recorder)
    )
    with app.test_client() as client:
        response = request_deploy(client)
        assert response.status_code == 503
        assert response.get_json() == {
            "error": "The deploy spool is unavailable; nothing was requested."
        }
        assert DeployLog(tmp_path / "state").read().last == {}
        # Not counted towards the limit: once the spool is there, the retry goes through.
        make_spool(tmp_path / "spool")
        assert request_deploy(client).status_code == 202


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
def test_a_spool_this_account_cannot_write_is_503(hooks: FlaskClient, spool: Path) -> None:
    (spool / "requests").chmod(0o500)
    try:
        assert request_deploy(hooks).status_code == 503
    finally:
        (spool / "requests").chmod(0o730)


def test_an_unusable_state_refuses_rather_than_requesting_unlimited(
    tmp_path: Path, recorder: Recorder, spool: Path
) -> None:
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("")
    values = hook_values(tmp_path, state_dir=blocker / "state")
    app = create_hooks_app(Settings(**values), restart_client_factory=restart_factory(recorder))
    response = request_deploy(app.test_client())
    assert response.status_code == 500
    assert request_files(spool) == []


def test_a_state_that_cannot_be_saved_after_spooling_does_not_hide_the_request(
    hooks: FlaskClient,
    spool: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(self: DeployLog, document: object) -> None:
        raise StateFileError("disk full")

    monkeypatch.setattr(DeployLog, "_write", broken)
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    response = request_deploy(hooks)
    assert response.status_code == 202
    assert len(request_files(spool)) == 1
    entry = audit_entries(caplog)[-1]
    assert (entry["outcome"], entry["detail"]) == ("requested", "disk full")


# --- status ----------------------------------------------------------------------------


def test_a_request_is_queued_until_the_queue_reports(hooks: FlaskClient, spool: Path) -> None:
    status_path = request_deploy(hooks).get_json()["status"]
    request_id = status_path.rsplit("/", 1)[1]

    queued = hooks.get(status_path, headers=bearer())
    assert queued.status_code == 200
    assert queued.get_json() == {"id": request_id, "app": "blog", "ref": TAG, "state": "queued"}

    content = write_status(
        spool,
        request_id,
        version=1,
        id=request_id,
        app="blog",
        ref=TAG,
        commit="0" * 40,
        state="succeeded",
        started_at="2026-12-11T10:00:01Z",
        finished_at="2026-12-11T10:00:30Z",
        exit_code=0,
        message="Deployed.",
        log_tail=["building", "done"],
    )
    reported = hooks.get(status_path, headers=bearer())
    assert reported.status_code == 200
    assert reported.mimetype == "application/json"
    assert reported.get_data() == content


def test_a_status_naming_another_application_is_404(hooks: FlaskClient, spool: Path) -> None:
    status_path = request_deploy(hooks).get_json()["status"]
    request_id = status_path.rsplit("/", 1)[1]
    write_status(spool, request_id, id=request_id, app="shop", state="running")
    assert hooks.get(status_path, headers=bearer()).status_code == 404


def test_a_request_polled_under_another_application_is_404(hooks: FlaskClient, spool: Path) -> None:
    request_id = request_deploy(hooks).get_json()["id"]
    elsewhere = f"/hooks/blog-ci/deploy/shop/{request_id}"
    assert hooks.get(elsewhere, headers=bearer()).status_code == 404
    write_status(spool, request_id, id=request_id, app="blog", state="running")
    assert hooks.get(elsewhere, headers=bearer()).status_code == 404


def test_an_unknown_id_is_404(hooks: FlaskClient, spool: Path) -> None:
    response = hooks.get(f"{DEPLOY}/{'a' * 32}", headers=bearer())
    assert response.status_code == 404
    assert response.is_json


@pytest.mark.parametrize(
    "request_id",
    ["a" * 31, "a" * 33, "A" * 32, "g" * 32, "..", "%2e%2e", f"{'a' * 32}.json"],
)
def test_a_malformed_id_is_404(hooks: FlaskClient, spool: Path, request_id: str) -> None:
    (spool / "status" / f"{request_id}.json").write_text('{"app": "blog", "state": "running"}')
    response = hooks.get(f"{DEPLOY}/{request_id}", headers=bearer())
    assert response.status_code == 404


def test_another_hooks_queued_request_is_404(hooks: FlaskClient, spool: Path) -> None:
    request_id = request_deploy(hooks, FAST, token=FAST_TOKEN).get_json()["id"]
    assert hooks.get(f"{DEPLOY}/{request_id}", headers=bearer()).status_code == 404


def test_a_status_poll_needs_the_token(hooks: FlaskClient, spool: Path) -> None:
    status_path = request_deploy(hooks).get_json()["status"]
    assert hooks.get(status_path).status_code == 401
    assert hooks.get(status_path, headers=bearer("wrong")).status_code == 401


def test_a_restart_only_hook_may_not_poll(hooks: FlaskClient, spool: Path) -> None:
    path = f"/hooks/blog-deploy/deploy/blog/{'a' * 32}"
    assert hooks.get(path, headers=bearer(RESTART_TOKEN)).status_code == 403


def test_a_poll_for_an_application_the_hook_does_not_name_is_404(
    hooks: FlaskClient, spool: Path
) -> None:
    path = f"/hooks/blog-ci/deploy/docs/{'a' * 32}"
    assert hooks.get(path, headers=bearer()).status_code == 404


@pytest.mark.parametrize("content", [b"{half", b"[]"])
def test_an_unreadable_status_is_502(hooks: FlaskClient, spool: Path, content: bytes) -> None:
    request_id = request_deploy(hooks).get_json()["id"]
    (spool / "status" / f"{request_id}.json").write_bytes(content)
    response = hooks.get(f"{DEPLOY}/{request_id}", headers=bearer())
    assert response.status_code == 502
    assert response.get_json() == {"error": "The deploy status could not be read."}


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
def test_a_status_this_account_cannot_read_is_503(hooks: FlaskClient, spool: Path) -> None:
    request_id = request_deploy(hooks).get_json()["id"]
    path = spool / "status" / f"{request_id}.json"
    path.write_text('{"app": "blog", "state": "running"}')
    path.chmod(0o000)
    assert hooks.get(f"{DEPLOY}/{request_id}", headers=bearer()).status_code == 503


# --- methods and applications ----------------------------------------------------------


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE", "OPTIONS"])
def test_a_deploy_request_is_post_only(hooks: FlaskClient, spool: Path, method: str) -> None:
    response = hooks.open(DEPLOY, method=method, headers=bearer())
    assert response.status_code == 405
    assert response.is_json
    assert response.headers["Allow"] == "POST"


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_a_status_is_get_only(hooks: FlaskClient, spool: Path, method: str) -> None:
    response = hooks.open(f"{DEPLOY}/{'a' * 32}", method=method, headers=bearer())
    assert response.status_code == 405
    assert response.is_json
    assert set(response.headers["Allow"].split(", ")) == {"GET", "HEAD"}


def test_the_main_app_serves_deploy_requests_without_the_proxy_secret(
    tmp_path: Path, recorder: Recorder, spool: Path
) -> None:
    with main_app(tmp_path, recorder).test_client() as client:
        response = request_deploy(client)
        assert response.status_code == 202
        assert "Set-Cookie" not in response.headers
        assert response.headers["Cache-Control"] == "no-store"
        status = client.get(response.get_json()["status"], headers=bearer())
        assert status.get_json()["state"] == "queued"
        assert request_deploy(client, token="wrong").status_code == 401


def test_a_status_poll_on_the_main_app_with_a_wrong_method_is_json(
    tmp_path: Path, recorder: Recorder, spool: Path
) -> None:
    with main_app(tmp_path, recorder).test_client() as client:
        response = client.post(f"{DEPLOY}/{'a' * 32}", headers=bearer())
        deploy = client.get(DEPLOY, headers=bearer())
    assert response.status_code == deploy.status_code == 405
    assert response.get_json() == {"error": "Use GET."}
    assert set(response.headers["Allow"].split(", ")) == {"GET", "HEAD"}
    assert deploy.get_json() == {"error": "Use POST."}
    assert deploy.headers["Allow"] == "POST"


# --- audit -----------------------------------------------------------------------------


def test_every_request_and_poll_is_audited_and_never_the_token(
    hooks: FlaskClient, spool: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    request_id = request_deploy(hooks).get_json()["id"]  # requested
    request_deploy(hooks)  # rate limited
    request_deploy(hooks, token="wrong")  # unauthorized
    request_deploy(hooks, "/hooks/blog-deploy/deploy/blog", token=RESTART_TOKEN)  # forbidden
    request_deploy(hooks, "/hooks/blog-ci/deploy/docs")  # unknown application
    request_deploy(hooks, ref="main")  # invalid request
    hooks.get(f"{DEPLOY}/{request_id}", headers=bearer())  # queued
    write_status(spool, request_id, id=request_id, app="blog", state="failed")
    hooks.get(f"{DEPLOY}/{request_id}", headers=bearer())  # failed
    hooks.get(f"{DEPLOY}/{'b' * 32}", headers=bearer())  # unknown request

    entries = audit_entries(caplog)
    assert [(e["action"], e["outcome"]) for e in entries] == [
        ("deploy", "requested"),
        ("deploy", "rate limited"),
        ("deploy", "unauthorized"),
        ("deploy", "forbidden"),
        ("deploy", "unknown application"),
        ("deploy", "invalid request"),
        ("deploy-status", "queued"),
        ("deploy-status", "failed"),
        ("deploy-status", "unknown request"),
    ]
    first = entries[0]
    assert first["who"] == "hook:blog-ci"
    assert (first["hook"], first["target"], first["ref"], first["id"]) == (
        "blog-ci",
        "blog",
        TAG,
        request_id,
    )
    assert entries[2]["who"] is None
    assert entries[5]["ref"] == "main"
    assert entries[6]["id"] == request_id
    for secret in (CI_TOKEN, token_digest(CI_TOKEN), RESTART_TOKEN, "wrong"):
        assert secret not in caplog.text


def test_failures_are_audited_with_their_reason(
    tmp_path: Path, recorder: Recorder, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    app = create_hooks_app(
        Settings(**hook_values(tmp_path)), restart_client_factory=restart_factory(recorder)
    )
    request_deploy(app.test_client())
    entry = audit_entries(caplog)[-1]
    assert entry["outcome"] == "spool unavailable"
    assert "Cannot create" in entry["detail"]


def test_a_caller_chosen_ref_is_bounded_in_the_log(
    tmp_path: Path, recorder: Recorder, spool: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    with main_app(tmp_path, recorder).test_client() as client:
        request_deploy(client, ref="x" * 900)
    entry = audit_entries(caplog)[-1]
    assert entry["outcome"] == "invalid request"
    assert len(entry["ref"]) < 200


# --- the interface ---------------------------------------------------------------------


def _overview_row(app: Flask) -> dict[str, str]:
    with app.test_client() as client:
        page = as_proxy(client).get("/").get_data(as_text=True)
    (row,) = (r for r in table_rows(page) if r.get("Application") == "blog")
    return row


def test_the_overview_shows_the_last_deploy_request(
    hooks: FlaskClient, tmp_path: Path, recorder: Recorder, spool: Path
) -> None:
    app = main_app(tmp_path, recorder)
    assert _overview_row(app)["Last deploy request"] == "—"
    request_id = request_deploy(hooks).get_json()["id"]
    assert _overview_row(app)["Last deploy request"].endswith(f"hook:blog-ci · {TAG} · queued")
    write_status(spool, request_id, id=request_id, app="blog", state="succeeded")
    assert _overview_row(app)["Last deploy request"].endswith(f"hook:blog-ci · {TAG} · succeeded")


def test_the_overview_flags_a_failed_deploy(
    hooks: FlaskClient, tmp_path: Path, recorder: Recorder, spool: Path
) -> None:
    request_id = request_deploy(hooks).get_json()["id"]
    write_status(spool, request_id, id=request_id, app="blog", state="failed")
    with main_app(tmp_path, recorder).test_client() as client:
        page = as_proxy(client).get("/").get_data(as_text=True)
    (row,) = (r for r in table_rows(page) if r.get("Application") == "blog")
    assert row["Last deploy request"].endswith("· failed")
    assert 'class="last-restart bad"' in page


def test_the_application_page_shows_the_last_deploy_request(
    hooks: FlaskClient, tmp_path: Path, recorder: Recorder, spool: Path
) -> None:
    request_deploy(hooks)
    with main_app(tmp_path, recorder).test_client() as client:
        page = as_proxy(client).get("/config/applications/blog").get_data(as_text=True)
        other = as_proxy(client).get("/config/applications").get_data(as_text=True)
    assert "Last deploy request" in page
    assert f"<code>hook:blog-ci</code> for <code>{TAG}</code>: queued." in page
    assert "Last deploy request" not in other


def test_a_read_only_overview_shows_deploy_requests_made_elsewhere(
    hooks: FlaskClient, tmp_path: Path, routes: dict[str, Any], spool: Path
) -> None:
    def overview(state: str) -> str:
        settings = Settings(state_dir=tmp_path / state, deploy_spool=spool)
        app = create_app(settings, client_factory=lambda: make_client(make_handler(routes)))
        return app.test_client().get("/").get_data(as_text=True)

    assert "Last deploy request" not in overview("empty")
    request_deploy(hooks)
    assert "Last deploy request" in overview("state")


def test_an_interface_without_deploy_hooks_shows_no_deploy_column(
    tmp_path: Path, recorder: Recorder
) -> None:
    path = tmp_path / "restart-only.toml"
    path.write_text(HOOKS.split("[hooks.blog-deploy]")[0].replace("deploy = true", ""))
    path.chmod(0o640)
    settings = write_settings(
        tmp_path / "snaps",
        enable_hooks=True,
        hooks_file=path,
        state_dir=tmp_path / "state",
    )

    def writer() -> UnitWriteClient:
        return UnitWriteClient(
            httpx.Client(transport=httpx.MockTransport(recorder), base_url="http://unit")
        )

    app = create_app(settings, client_factory=writer, write_client_factory=writer)
    with app.test_client() as client:
        page = as_proxy(client).get("/").get_data(as_text=True)
    assert "Last restart" in page
    assert "Last deploy request" not in page
