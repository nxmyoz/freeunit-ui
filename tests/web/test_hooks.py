"""Tests for deploy hooks: the endpoint, both applications serving it, and its traces."""

from __future__ import annotations

import importlib
import json
import logging
import os
import socket
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from flask import Flask
from flask.testing import FlaskClient

from freeunit_ui.app import create_app, create_hooks_app
from freeunit_ui.audit import LOGGER_NAME
from freeunit_ui.hooks import HooksFileError, token_digest
from freeunit_ui.probe import make_prober
from freeunit_ui.restarts import OUTCOME_UNKNOWN, LastRestart, RestartLog, RestartLogError
from freeunit_ui.settings import ConfigurationError, Settings
from freeunit_ui.unit import UnitRestartClient, UnitWriteClient
from tests.conftest import DEFAULT_ROUTES, make_client, make_handler
from tests.markup import table_rows
from tests.web.conftest import IDENTITY, Recorder, as_proxy, token_from, write_settings

TOKEN = "deploy-token-for-the-tests-0123456789abcdef"
CHECKED_TOKEN = "health-checked-hook-token-0123456789abcdef"
RESTART = "/hooks/blog-deploy/restart/blog"
CHECKED = "/hooks/checked/restart/blog"

HOOKS = f"""
[hooks.blog-deploy]
applications = ["blog", "shop"]
token_sha256 = "{token_digest(TOKEN)}"

[hooks.checked]
applications = ["blog"]
token_sha256 = "{token_digest(CHECKED_TOKEN)}"
min_interval = 0
health_url = "http://127.0.0.1:8004/healthz"
health_host = "blog.example.org"
health_timeout = 0.3
"""


def bearer(token: str = TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def hooks_file(tmp_path: Path, text: str = HOOKS) -> Path:
    path = tmp_path / "hooks.toml"
    path.write_text(text)
    path.chmod(0o640)
    return path


def hook_values(tmp_path: Path) -> dict[str, Any]:
    return {
        "enable_hooks": True,
        "hooks_file": hooks_file(tmp_path),
        "state_dir": tmp_path / "state",
        "snapshot_dir": tmp_path / "snaps",
    }


class Health:
    """The application's health endpoint, as the probe sees it."""

    def __init__(self) -> None:
        """Healthy until a test says otherwise."""
        self.status: int | None = 200  # None: nothing listening
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status is None:
            raise httpx.ConnectTimeout("timed out", request=request)
        return httpx.Response(self.status)


def restart_factory(handler: Callable[[httpx.Request], httpx.Response]) -> Any:
    def factory() -> UnitRestartClient:
        return UnitRestartClient(
            httpx.Client(transport=httpx.MockTransport(handler), base_url="http://unit")
        )

    return factory


@pytest.fixture
def health() -> Health:
    return Health()


@pytest.fixture
def hooks_app(tmp_path: Path, recorder: Recorder, health: Health) -> Flask:
    return create_hooks_app(
        Settings(**hook_values(tmp_path)),
        restart_client_factory=restart_factory(recorder),
        prober=make_prober(httpx.MockTransport(health)),
    )


@pytest.fixture
def hooks(hooks_app: Flask) -> Iterator[FlaskClient]:
    with hooks_app.test_client() as client:
        yield client


def main_app(
    tmp_path: Path,
    recorder: Recorder,
    *,
    writes: bool = True,
    restart_handler: Callable[[httpx.Request], httpx.Response] | None = None,
) -> Flask:
    """The interface itself, with every gate writes need, and hooks enabled."""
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
        restart_client_factory=restart_factory(restart_handler or recorder),
        prober=make_prober(httpx.MockTransport(Health())),
    )


def audit_entries(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    return [json.loads(r.getMessage()) for r in caplog.records if r.name == LOGGER_NAME]


# --- restarting -------------------------------------------------------------------


def test_a_valid_token_restarts_the_application(hooks: FlaskClient, recorder: Recorder) -> None:
    response = hooks.post(RESTART, headers=bearer())
    assert response.status_code == 200
    body = response.get_json()
    assert body["application"] == "blog"
    assert body["hook"] == "blog-deploy"
    assert body["restarted_at"].endswith("Z")
    assert body["health"] == {"status": "skipped", "http_status": None, "elapsed": 0.0}
    assert recorder.writes == [("GET", "/control/applications/blog/restart", None)]


def test_the_scheme_is_case_insensitive(hooks: FlaskClient, recorder: Recorder) -> None:
    response = hooks.post(RESTART, headers={"Authorization": f"bearer  {TOKEN} "})
    assert response.status_code == 200


def test_no_session_and_no_cookie(hooks: FlaskClient, tmp_path: Path, recorder: Recorder) -> None:
    response = main_app(tmp_path, recorder).test_client().post(RESTART, headers=bearer())
    assert response.status_code == 200
    assert "Set-Cookie" not in response.headers
    assert response.headers["Cache-Control"] == "no-store"
    assert hooks.post(RESTART, headers=bearer()).headers.get("Set-Cookie") is None


# --- refusals -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer wrong-token"},
        {"Authorization": f"Basic {TOKEN}"},
        {"Authorization": f"Bearer {CHECKED_TOKEN}"},  # another hook's token
        {"Authorization": "Bearer pä" * 10},
    ],
)
def test_a_missing_or_wrong_token_is_401(
    hooks: FlaskClient, recorder: Recorder, headers: dict[str, str]
) -> None:
    response = hooks.post(RESTART, headers=headers)
    assert response.status_code == 401
    assert response.get_json() == {"error": "Unauthorized."}
    assert response.headers["WWW-Authenticate"].startswith("Bearer")
    assert recorder.writes == []


def test_an_unknown_hook_answers_exactly_like_a_wrong_token(
    hooks: FlaskClient, recorder: Recorder
) -> None:
    unknown = hooks.post("/hooks/no-such-hook/restart/blog", headers=bearer())
    wrong = hooks.post(RESTART, headers=bearer("wrong"))
    assert unknown.status_code == wrong.status_code == 401
    assert unknown.get_data() == wrong.get_data()
    assert unknown.headers["WWW-Authenticate"] == wrong.headers["WWW-Authenticate"]
    assert recorder.writes == []


def test_an_application_outside_the_hook_is_403(hooks: FlaskClient, recorder: Recorder) -> None:
    response = hooks.post("/hooks/blog-deploy/restart/docs", headers=bearer())
    assert response.status_code == 403
    assert recorder.writes == []


def test_an_application_unitd_does_not_have_is_404(hooks: FlaskClient, recorder: Recorder) -> None:
    response = hooks.post("/hooks/blog-deploy/restart/shop", headers=bearer())
    assert response.status_code == 404
    assert recorder.writes == []


def test_a_restart_unitd_answers_404_is_404(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/control/"):
            return httpx.Response(404, json={"error": "Value doesn't exist."})
        return httpx.Response(200, json=DEFAULT_ROUTES.get(request.url.path, {}))

    app = create_hooks_app(
        Settings(**hook_values(tmp_path)), restart_client_factory=restart_factory(handler)
    )
    assert app.test_client().post(RESTART, headers=bearer()).status_code == 404


def test_a_second_restart_within_the_interval_is_429(
    hooks: FlaskClient, recorder: Recorder
) -> None:
    assert hooks.post(RESTART, headers=bearer()).status_code == 200
    response = hooks.post(RESTART, headers=bearer())
    assert response.status_code == 429
    retry_after = int(response.headers["Retry-After"])
    assert 1 <= retry_after <= 30
    assert response.get_json()["retry_after"] == retry_after
    assert len(recorder.writes) == 1


def test_an_interval_of_zero_never_limits(hooks: FlaskClient, recorder: Recorder) -> None:
    for _ in range(2):
        assert hooks.post(CHECKED, headers=bearer(CHECKED_TOKEN)).status_code == 200
    assert len(recorder.writes) == 2


def test_the_limit_is_per_application(tmp_path: Path, recorder: Recorder) -> None:
    recorder.routes["/config/applications/shop"] = {"type": "php"}
    app = create_hooks_app(
        Settings(**hook_values(tmp_path)), restart_client_factory=restart_factory(recorder)
    )
    with app.test_client() as client:
        assert client.post(RESTART, headers=bearer()).status_code == 200
        assert client.post("/hooks/blog-deploy/restart/shop", headers=bearer()).status_code == 200


@pytest.mark.parametrize(
    ("failure", "outcome"),
    [
        (httpx.ConnectError, "unreachable"),
        (httpx.ReadTimeout, OUTCOME_UNKNOWN),
        (None, "rejected"),
    ],
)
def test_a_unitd_failure_is_502(
    tmp_path: Path, failure: type[httpx.TransportError] | None, outcome: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if not request.url.path.startswith("/control/"):
            return httpx.Response(200, json=DEFAULT_ROUTES.get(request.url.path, {}))
        if failure is None:
            return httpx.Response(500, json={"error": "Failed to restart."})
        raise failure("failed", request=request)

    app = create_hooks_app(
        Settings(**hook_values(tmp_path)), restart_client_factory=restart_factory(handler)
    )
    response = app.test_client().post(RESTART, headers=bearer())
    assert response.status_code == 502
    assert response.get_json()["outcome"] == outcome


def test_unitd_unreachable_before_the_restart_is_502(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    app = create_hooks_app(
        Settings(**hook_values(tmp_path)), restart_client_factory=restart_factory(handler)
    )
    response = app.test_client().post(RESTART, headers=bearer())
    assert response.status_code == 502
    assert response.get_json() == {
        "error": "FreeUnit's control API is unreachable; nothing was restarted.",
        "outcome": "unreachable",
    }


def test_a_failure_answer_never_carries_the_exception_text(tmp_path: Path) -> None:
    # CodeQL py/stack-trace-exposure: the caller gets a fixed sentence; the
    # exception text (socket paths, OS errors, unitd's messages) goes to the audit.
    secret_detail = "/run/very/internal/control.sock: Permission denied"

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(secret_detail, request=request)

    app = create_hooks_app(
        Settings(**hook_values(tmp_path)), restart_client_factory=restart_factory(handler)
    )
    response = app.test_client().post(RESTART, headers=bearer())
    assert response.status_code == 502
    assert secret_detail not in response.get_data(as_text=True)


def test_an_unknown_outcome_counts_as_a_restart(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/control/"):
            raise httpx.ReadTimeout("no answer", request=request)
        return httpx.Response(200, json=DEFAULT_ROUTES.get(request.url.path, {}))

    app = create_hooks_app(
        Settings(**hook_values(tmp_path)), restart_client_factory=restart_factory(handler)
    )
    with app.test_client() as client:
        assert client.post(RESTART, headers=bearer()).status_code == 502
        # It may have restarted, so a retry inside the interval is held back.
        assert client.post(RESTART, headers=bearer()).status_code == 429
    assert RestartLog(tmp_path / "state").read()["blog"].outcome == OUTCOME_UNKNOWN


def test_a_refused_restart_is_not_recorded(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/control/"):
            return httpx.Response(500, json={"error": "Failed to restart."})
        return httpx.Response(200, json=DEFAULT_ROUTES.get(request.url.path, {}))

    app = create_hooks_app(
        Settings(**hook_values(tmp_path)), restart_client_factory=restart_factory(handler)
    )
    app.test_client().post(RESTART, headers=bearer())
    assert RestartLog(tmp_path / "state").read() == {}


def test_an_unusable_state_refuses_rather_than_restarting_unlimited(
    tmp_path: Path, recorder: Recorder
) -> None:
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("")
    values = {**hook_values(tmp_path), "state_dir": blocker / "state"}
    app = create_hooks_app(Settings(**values), restart_client_factory=restart_factory(recorder))
    response = app.test_client().post(RESTART, headers=bearer())
    assert response.status_code == 500
    assert recorder.writes == []


def test_a_state_that_cannot_be_saved_after_the_restart_does_not_hide_it(
    hooks: FlaskClient,
    recorder: Recorder,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(self: RestartLog, document: object) -> None:
        raise RestartLogError("disk full")

    monkeypatch.setattr(RestartLog, "_write", broken)
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    response = hooks.post(RESTART, headers=bearer())
    assert response.status_code == 200
    assert len(recorder.writes) == 1
    assert audit_entries(caplog)[-1]["detail"] == "disk full"


def test_a_health_result_that_cannot_be_saved_is_noted(
    hooks: FlaskClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(self: RestartLog, application: str, entry: object, health: str) -> None:
        raise RestartLogError("read-only file system")

    monkeypatch.setattr(RestartLog, "settle", broken)
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    assert hooks.post(RESTART, headers=bearer()).status_code == 200
    assert audit_entries(caplog)[-1]["detail"] == "read-only file system"


# --- health -------------------------------------------------------------------------


def test_a_healthy_application_is_200(hooks: FlaskClient, health: Health) -> None:
    response = hooks.post(CHECKED, headers=bearer(CHECKED_TOKEN))
    assert response.status_code == 200
    assert response.get_json()["health"]["status"] == "ok"
    assert response.get_json()["health"]["http_status"] == 200
    assert health.requests[0].headers["Host"] == "blog.example.org"


def test_a_failed_health_check_is_503_and_says_it_restarted(
    hooks: FlaskClient, health: Health, recorder: Recorder, tmp_path: Path
) -> None:
    health.status = 500
    response = hooks.post(CHECKED, headers=bearer(CHECKED_TOKEN))
    assert response.status_code == 503
    body = response.get_json()
    assert body["application"] == "blog"
    assert body["health"]["status"] == "failed"
    assert body["health"]["http_status"] == 500
    assert len(recorder.writes) == 1
    assert RestartLog(tmp_path / "state").read()["blog"].health == "failed"


def test_a_health_check_that_times_out_is_503(hooks: FlaskClient, health: Health) -> None:
    health.status = None
    response = hooks.post(CHECKED, headers=bearer(CHECKED_TOKEN))
    assert response.status_code == 503
    assert response.get_json()["health"]["status"] == "failed"
    assert response.get_json()["health"]["http_status"] is None
    assert response.get_json()["health"]["elapsed"] >= 0.3


# --- methods --------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["GET", "HEAD", "PUT", "DELETE", "OPTIONS"])
def test_anything_but_post_is_405(hooks: FlaskClient, recorder: Recorder, method: str) -> None:
    response = hooks.open(RESTART, method=method, headers=bearer())
    assert response.status_code == 405
    assert response.headers["Allow"] == "POST"
    assert recorder.writes == []


@pytest.mark.parametrize("method", ["GET", "OPTIONS"])
def test_anything_but_post_is_405_on_the_main_app_too(
    tmp_path: Path, recorder: Recorder, method: str
) -> None:
    with main_app(tmp_path, recorder).test_client() as client:
        response = client.open(RESTART, method=method, headers=bearer())
    assert response.status_code == 405
    assert response.get_json() == {"error": "Use POST."}
    assert recorder.writes == []


# --- the hooks-only application -----------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/"),
        ("GET", "/config"),
        ("GET", "/config/applications/blog"),
        ("GET", "/references"),
        ("GET", "/certificates"),
        ("GET", "/edit/"),
        ("GET", "/snapshots"),
        ("GET", "/static/app.css"),
        ("POST", "/applications/blog/restart"),
        ("POST", "/edit/applications/blog"),
        ("POST", "/hooks/blog-deploy/reload/blog"),
        ("POST", "/hooks"),
    ],
)
def test_the_hooks_app_exposes_nothing_else(
    hooks: FlaskClient, recorder: Recorder, method: str, path: str
) -> None:
    response = hooks.open(path, method=method, headers=bearer())
    assert response.status_code == 404
    assert response.is_json
    assert recorder.writes == []


def test_the_hooks_app_has_only_these_routes(hooks_app: Flask) -> None:
    rules = {rule.rule for rule in hooks_app.url_map.iter_rules()}
    assert rules == {
        "/hooks/<hook>/restart/<application>",
        "/hooks/<hook>/deploy/<application>",
        "/hooks/<hook>/deploy/<application>/<request_id>",
        "/healthz",
    }


def test_the_hooks_app_has_a_liveness_probe(hooks: FlaskClient) -> None:
    response = hooks.get("/healthz")
    assert response.status_code == 200
    assert response.get_data(as_text=True) == "ok\n"


def test_the_hooks_app_needs_hooks_enabled(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="FREEUNIT_UI_ENABLE_HOOKS"):
        create_hooks_app(Settings(snapshot_dir=tmp_path))


def test_an_invalid_hooks_file_stops_both_apps(tmp_path: Path) -> None:
    values = {**hook_values(tmp_path), "hooks_file": hooks_file(tmp_path, "[hooks]\n")}
    with pytest.raises(HooksFileError, match="defines no hooks"):
        create_hooks_app(Settings(**values))
    with pytest.raises(HooksFileError, match="defines no hooks"):
        create_app(Settings(**values))


def test_the_wsgi_module_builds_the_hooks_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FREEUNIT_UI_ENABLE_HOOKS", "true")
    monkeypatch.setenv("FREEUNIT_UI_HOOKS_FILE", str(hooks_file(tmp_path)))
    monkeypatch.setenv("FREEUNIT_UI_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delitem(sys.modules, "freeunit_ui.hooks_wsgi", raising=False)
    module = importlib.import_module("freeunit_ui.hooks_wsgi")
    assert module.application.url_map.bind("localhost").test("/healthz", "GET")


# --- the main interface: the gate steps aside for /hooks/ and nothing else ------------


def test_hooks_on_the_main_app_need_no_proxy_secret_and_no_csrf(
    tmp_path: Path, recorder: Recorder
) -> None:
    with main_app(tmp_path, recorder).test_client() as client:
        response = client.post(RESTART, headers=bearer())
    assert response.status_code == 200
    assert recorder.writes == [("GET", "/control/applications/blog/restart", None)]


def test_hooks_on_the_main_app_still_need_the_token(tmp_path: Path, recorder: Recorder) -> None:
    with main_app(tmp_path, recorder).test_client() as client:
        response = client.post(RESTART)
    assert response.status_code == 401
    assert response.get_json() == {"error": "Unauthorized."}
    assert recorder.writes == []


def test_an_identity_header_buys_nothing_on_a_hook(
    tmp_path: Path, recorder: Recorder, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    with main_app(tmp_path, recorder).test_client() as raw:
        response = as_proxy(raw).post(RESTART)
    assert response.status_code == 401
    assert audit_entries(caplog)[-1]["who"] is None


@pytest.mark.parametrize(
    "path",
    ["/", "/hooks", "/hooksx/blog-deploy/restart/blog", "/static/app.css", "/snapshots"],
)
def test_everything_outside_hooks_is_still_gated(
    tmp_path: Path, recorder: Recorder, path: str
) -> None:
    with main_app(tmp_path, recorder).test_client() as client:
        response = client.get(path, headers=bearer())
    assert response.status_code == 401
    assert "proxy secret" in response.get_data(as_text=True)


def test_the_ui_restart_route_still_needs_the_gate_and_csrf(
    tmp_path: Path, recorder: Recorder
) -> None:
    with main_app(tmp_path, recorder).test_client() as client:
        assert client.post("/applications/blog/restart", headers=bearer()).status_code == 401
        as_proxy(client)
        assert client.post("/applications/blog/restart", headers=bearer()).status_code == 400
    assert recorder.writes == []


def test_only_hook_routes_live_under_the_prefix(tmp_path: Path, recorder: Recorder) -> None:
    # The gate's exemption leans on this: under /hooks/ there is nothing else.
    app = main_app(tmp_path, recorder)
    under = [r for r in app.url_map.iter_rules() if r.rule.startswith("/hooks")]
    assert sorted(r.endpoint for r in under) == [
        "hooks.deploy",
        "hooks.deploy_status",
        "hooks.restart",
    ]


def test_an_unknown_path_under_hooks_is_a_json_404(tmp_path: Path, recorder: Recorder) -> None:
    with main_app(tmp_path, recorder).test_client() as client:
        response = client.post("/hooks/blog-deploy/reload/blog")
    assert response.status_code == 404
    assert response.get_json() == {"error": "Not found."}


def test_other_404s_on_the_main_app_stay_pages(tmp_path: Path, recorder: Recorder) -> None:
    with main_app(tmp_path, recorder).test_client() as client:
        response = as_proxy(client).get("/nowhere")
    assert response.status_code == 404
    assert not response.is_json


def test_other_405s_on_the_main_app_stay_pages(tmp_path: Path, recorder: Recorder) -> None:
    with main_app(tmp_path, recorder).test_client() as client:
        response = as_proxy(client).put("/references")
    assert response.status_code == 405
    assert not response.is_json


def test_read_only_interface_can_serve_hooks(tmp_path: Path, recorder: Recorder) -> None:
    app = main_app(tmp_path, recorder, writes=False)
    with app.test_client() as client:
        assert client.post(RESTART, headers=bearer()).status_code == 200
        assert client.get("/edit/").status_code == 404  # writes stay off


def test_without_hooks_there_is_no_hook_route_and_no_exemption(tmp_path: Path) -> None:
    app = create_app(write_settings(tmp_path / "snaps"))
    with app.test_client() as client:
        assert client.post(RESTART, headers=bearer()).status_code == 401
        assert as_proxy(client).post(RESTART, headers=bearer()).status_code == 404


# --- shared state and the interface --------------------------------------------------


def test_the_limit_holds_across_application_instances(tmp_path: Path, recorder: Recorder) -> None:
    settings = Settings(**hook_values(tmp_path))
    first = create_hooks_app(settings, restart_client_factory=restart_factory(recorder))
    second = create_hooks_app(settings, restart_client_factory=restart_factory(recorder))
    assert first.test_client().post(RESTART, headers=bearer()).status_code == 200
    assert second.test_client().post(RESTART, headers=bearer()).status_code == 429


def test_the_overview_shows_the_last_restart(
    hooks: FlaskClient, tmp_path: Path, recorder: Recorder
) -> None:
    hooks.post(RESTART, headers=bearer())
    with main_app(tmp_path, recorder).test_client() as client:
        page = as_proxy(client).get("/").get_data(as_text=True)
    (row,) = (r for r in table_rows(page) if r.get("Application") == "blog")
    assert row["Last restart"].endswith("hook:blog-deploy · no health check")


def test_the_overview_flags_a_failed_health_check(
    hooks: FlaskClient, health: Health, tmp_path: Path, recorder: Recorder
) -> None:
    health.status = 503
    hooks.post(CHECKED, headers=bearer(CHECKED_TOKEN))
    with main_app(tmp_path, recorder).test_client() as client:
        page = as_proxy(client).get("/").get_data(as_text=True)
    (row,) = (r for r in table_rows(page) if r.get("Application") == "blog")
    assert row["Last restart"].endswith("hook:checked · health check failed")
    assert 'class="last-restart bad"' in page


def test_the_application_page_shows_the_last_restart(
    hooks: FlaskClient, tmp_path: Path, recorder: Recorder
) -> None:
    hooks.post(RESTART, headers=bearer())
    with main_app(tmp_path, recorder).test_client() as client:
        page = as_proxy(client).get("/config/applications/blog").get_data(as_text=True)
        other = as_proxy(client).get("/config/applications").get_data(as_text=True)
    assert "Last restart" in page
    assert "<code>hook:blog-deploy</code>: no health check." in page
    assert "Last restart" not in other


def test_a_read_only_overview_shows_restarts_made_elsewhere(
    hooks: FlaskClient, tmp_path: Path, routes: dict[str, Any]
) -> None:
    def read_only(state: bool) -> str:
        settings = Settings(state_dir=tmp_path / ("state" if state else "empty"))
        app = create_app(settings, client_factory=lambda: make_client(make_handler(routes)))
        return app.test_client().get("/").get_data(as_text=True)

    assert "Last restart" not in read_only(state=False)
    hooks.post(RESTART, headers=bearer())
    assert "Last restart" in read_only(state=True)


def test_a_ui_restart_is_recorded_and_counts_for_hooks(tmp_path: Path, recorder: Recorder) -> None:
    app = main_app(tmp_path, recorder)
    with app.test_client() as client:
        as_proxy(client)
        token = token_from(client, "/")
        assert (
            client.post("/applications/blog/restart", data={"csrf_token": token}).status_code == 302
        )
        entry = RestartLog(tmp_path / "state").read()["blog"]
        assert (entry.via, entry.outcome, entry.health) == (
            f"ui:{IDENTITY}",
            "restarted",
            "skipped",
        )
        assert client.post(RESTART, headers=bearer()).status_code == 429


def test_a_ui_restart_with_an_unknown_outcome_is_recorded(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/control/"):
            raise httpx.ReadTimeout("no answer", request=request)
        return httpx.Response(200, json=DEFAULT_ROUTES.get(request.url.path, {}))

    def writer() -> UnitWriteClient:
        return UnitWriteClient(
            httpx.Client(transport=httpx.MockTransport(handler), base_url="http://unit")
        )

    app = create_app(
        write_settings(tmp_path / "snaps"), client_factory=writer, write_client_factory=writer
    )
    with app.test_client() as client:
        as_proxy(client)
        token = token_from(client, "/")
        assert (
            client.post("/applications/blog/restart", data={"csrf_token": token}).status_code == 504
        )
    assert RestartLog(tmp_path).read()["blog"].outcome == OUTCOME_UNKNOWN


def test_a_ui_restart_unitd_cannot_be_reached_for_is_audited(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.startswith("/control/"):
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json=DEFAULT_ROUTES.get(request.url.path, {}))

    def writer() -> UnitWriteClient:
        return UnitWriteClient(
            httpx.Client(transport=httpx.MockTransport(handler), base_url="http://unit")
        )

    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    app = create_app(
        write_settings(tmp_path / "snaps"), client_factory=writer, write_client_factory=writer
    )
    with app.test_client() as client:
        as_proxy(client)
        token = token_from(client, "/")
        assert (
            client.post("/applications/blog/restart", data={"csrf_token": token}).status_code == 502
        )
    assert audit_entries(caplog)[-1]["outcome"] == "unreachable"
    assert RestartLog(tmp_path).read() == {}


def test_a_ui_restart_whose_state_cannot_be_saved_still_succeeds(
    tmp_path: Path, recorder: Recorder, caplog: pytest.LogCaptureFixture
) -> None:
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("")

    def writer() -> UnitWriteClient:
        return UnitWriteClient(
            httpx.Client(transport=httpx.MockTransport(recorder), base_url="http://unit")
        )

    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    settings = write_settings(tmp_path / "snaps", state_dir=blocker / "state")
    app = create_app(settings, client_factory=writer, write_client_factory=writer)
    with app.test_client() as client:
        as_proxy(client)
        token = token_from(client, "/")
        assert (
            client.post("/applications/blog/restart", data={"csrf_token": token}).status_code == 302
        )
    assert audit_entries(caplog)[-1]["detail"].startswith("restart not recorded")


# --- audit ----------------------------------------------------------------------------


def test_every_call_is_audited_and_never_the_token(
    hooks: FlaskClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    hooks.post(RESTART, headers=bearer())  # restarted
    hooks.post(RESTART, headers=bearer())  # rate limited
    hooks.post(RESTART, headers=bearer("wrong"))  # unauthorized
    hooks.post("/hooks/no-such-hook/restart/blog", headers=bearer())  # unauthorized
    hooks.post("/hooks/blog-deploy/restart/docs", headers=bearer())  # forbidden
    hooks.post("/hooks/blog-deploy/restart/shop", headers=bearer())  # unknown application

    entries = audit_entries(caplog)
    assert [e["outcome"] for e in entries] == [
        "restarted",
        "rate limited",
        "unauthorized",
        "unauthorized",
        "forbidden",
        "unknown application",
    ]
    first = entries[0]
    assert first["who"] == "hook:blog-deploy"
    assert first["hook"] == "blog-deploy"
    assert first["target"] == "blog"
    assert first["health"] == "skipped"
    assert first["action"] == "restart"
    assert "remote" in first
    assert entries[2]["who"] is None
    assert entries[3]["hook"] == "no-such-hook"
    for secret in (TOKEN, token_digest(TOKEN), "wrong"):
        assert secret not in caplog.text


def test_caller_chosen_names_are_bounded_in_the_log(
    hooks: FlaskClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    hooks.post(f"/hooks/{'h' * 1000}/restart/{'a' * 1000}", headers=bearer())
    entry = audit_entries(caplog)[-1]
    assert len(entry["hook"]) < 200
    assert len(entry["target"]) < 200


def test_the_local_account_behind_the_socket_is_audited(
    hooks: FlaskClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    ours, theirs = socket.socketpair(socket.AF_UNIX)
    with ours, theirs:
        hooks.post(RESTART, headers=bearer(), environ_overrides={"gunicorn.socket": ours})
        tcp = socket.socket(socket.AF_INET)
        with tcp:
            hooks.post(RESTART, headers=bearer(), environ_overrides={"gunicorn.socket": tcp})
    first, second = audit_entries(caplog)
    assert first["peer_uid"] == os.getuid()
    assert "peer_uid" not in second


def test_a_socket_that_cannot_say_is_not_fatal(
    hooks: FlaskClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    closed = socket.socket(socket.AF_UNIX)
    closed.close()
    hooks.post(RESTART, headers=bearer(), environ_overrides={"gunicorn.socket": closed})
    assert "peer_uid" not in audit_entries(caplog)[-1]


def test_restart_entries_record_their_origin(tmp_path: Path, hooks: FlaskClient) -> None:
    hooks.post(RESTART, headers=bearer())
    entry = RestartLog(tmp_path / "state").read()["blog"]
    assert isinstance(entry, LastRestart)
    assert entry.via == "hook:blog-deploy"
    assert entry.health == "skipped"
