"""Tests for the 0.5 hardening: proxy secret, allow-list, entry point, transport."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from flask import Flask

from freeunit_ui import __main__ as entrypoint
from freeunit_ui.app import create_app
from freeunit_ui.settings import Settings
from freeunit_ui.unit.transport import build_client
from tests.conftest import DEFAULT_ROUTES, make_client, make_handler
from tests.web.conftest import (
    IDENTITY_HEADER,
    PROXY_HEADER,
    PROXY_HEADERS,
    PROXY_SECRET,
    write_settings,
)


def _app(**kwargs: Any) -> Flask:
    return create_app(
        Settings(**kwargs),
        client_factory=lambda: make_client(make_handler(DEFAULT_ROUTES)),
    )


def _gated() -> Flask:
    return _app(auth_header=IDENTITY_HEADER, require_auth=True, proxy_secret=PROXY_SECRET)


# --- proxy secret (M3) -----------------------------------------------------


def test_a_request_without_the_proxy_secret_is_refused() -> None:
    # A local process connecting to the socket directly can set any identity;
    # it cannot know the secret nginx adds.
    with _gated().test_client() as client:
        response = client.get("/", headers={IDENTITY_HEADER: "alice"})
    assert response.status_code == 401
    assert "proxy secret" in response.get_data(as_text=True)


def test_a_wrong_proxy_secret_is_refused() -> None:
    with _gated().test_client() as client:
        headers = {IDENTITY_HEADER: "alice", PROXY_HEADER: "x" * 40}
        assert client.get("/", headers=headers).status_code == 401


def test_a_non_ascii_proxy_secret_is_a_mismatch_not_a_crash() -> None:
    with _gated().test_client() as client:
        headers = {IDENTITY_HEADER: "alice", PROXY_HEADER: "pä" * 20}
        assert client.get("/", headers=headers).status_code == 401


def test_the_right_proxy_secret_lets_the_identity_through() -> None:
    with _gated().test_client() as client:
        response = client.get("/", headers=PROXY_HEADERS)
    assert response.status_code == 200
    assert PROXY_HEADERS[IDENTITY_HEADER] in response.get_data(as_text=True)


def test_static_assets_are_behind_the_gate_too() -> None:
    with _gated().test_client() as client:
        assert client.get("/static/app.css").status_code == 401
        with client.get("/static/app.css", headers=PROXY_HEADERS) as response:
            assert response.status_code == 200


def test_healthz_needs_no_secret() -> None:
    with _gated().test_client() as client:
        assert client.get("/healthz").status_code == 200


def test_the_identity_is_not_read_without_the_secret_even_when_not_required() -> None:
    app = _app(auth_header=IDENTITY_HEADER, proxy_secret=PROXY_SECRET)
    with app.test_client() as client:
        # Refused outright: the secret gate applies whenever a secret is set.
        assert client.get("/", headers={IDENTITY_HEADER: "mallory"}).status_code == 401


# --- allow-list ------------------------------------------------------------


def test_an_identity_outside_the_allow_list_is_forbidden() -> None:
    app = _app(auth_header=IDENTITY_HEADER, require_auth=True, allowed_users="alice,bob")
    with app.test_client() as client:
        assert client.get("/", headers={IDENTITY_HEADER: "mallory"}).status_code == 403
        assert client.get("/", headers={IDENTITY_HEADER: "bob"}).status_code == 200


def test_an_allow_list_refuses_a_request_without_identity() -> None:
    app = _app(auth_header=IDENTITY_HEADER, allowed_users="alice")
    with app.test_client() as client:
        assert client.get("/").status_code == 403


# --- entry point (M2) -------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "loopback"),
    [
        ("127.0.0.1", True),
        ("127.0.0.2", True),
        ("::1", True),
        ("[::1]", True),
        ("localhost", True),
        ("0.0.0.0", False),  # noqa: S104 - the point of the test
        ("192.0.2.1", False),
        ("example.org", False),
    ],
)
def test_loopback_detection(host: str, loopback: bool) -> None:
    assert entrypoint.is_loopback(host) is loopback


def _run_main(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> dict[str, Any]:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    seen: dict[str, Any] = {}

    def fake_run(self: Any, **kwargs: Any) -> None:
        seen.update(kwargs)

    monkeypatch.setattr("flask.Flask.run", fake_run)
    entrypoint.main([])
    return seen


def _write_env(tmp_path: Path) -> dict[str, str]:
    return {
        "FREEUNIT_UI_ENABLE_WRITES": "true",
        "FREEUNIT_UI_SECRET_KEY": "k" * 40,
        "FREEUNIT_UI_REQUIRE_AUTH": "true",
        "FREEUNIT_UI_AUTH_HEADER": IDENTITY_HEADER,
        "FREEUNIT_UI_PROXY_SECRET": PROXY_SECRET,
        "FREEUNIT_UI_SNAPSHOT_DIR": str(tmp_path / "s"),
    }


def test_main_refuses_writes_off_loopback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = {**_write_env(tmp_path), "FREEUNIT_UI_HOST": "0.0.0.0"}  # noqa: S104
    with pytest.raises(SystemExit) as exited:
        _run_main(monkeypatch, env)
    assert exited.value.code == 2
    assert "Refusing to serve writes" in capsys.readouterr().err


def test_main_serves_writes_on_loopback_with_a_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = _run_main(monkeypatch, {**_write_env(tmp_path), "FREEUNIT_UI_HOST": "127.0.0.1"})
    assert seen["host"] == "127.0.0.1"
    assert "development server" in capsys.readouterr().err


def test_main_warns_when_reading_off_loopback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = _run_main(monkeypatch, {"FREEUNIT_UI_HOST": "192.0.2.1"})
    assert seen["host"] == "192.0.2.1"
    assert "not loopback" in capsys.readouterr().err


# --- transport, headers, cookie ---------------------------------------------


def test_control_traffic_ignores_proxy_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    # S12: HTTP_PROXY would otherwise carry configuration and private keys.
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.invalid:3128")
    for control in ("/run/freeunit.sock", "http://127.0.0.1:8100"):
        with build_client(control) as client:
            assert client.trust_env is False
            assert not client._mounts  # no proxy transport mounted


def test_cross_origin_isolation_headers(tmp_path: Path) -> None:
    with _app().test_client() as client:
        headers = client.get("/").headers
    assert headers["Cross-Origin-Opener-Policy"] == "same-origin"
    assert headers["Cross-Origin-Resource-Policy"] == "same-origin"


def test_the_session_cookie_is_host_prefixed_when_secure(tmp_path: Path) -> None:
    app = create_app(
        write_settings(tmp_path / "s", session_cookie_secure=True),
        client_factory=lambda: make_client(make_handler(DEFAULT_ROUTES)),
    )
    assert app.config["SESSION_COOKIE_NAME"] == "__Host-freeunit-ui"
    insecure = create_app(write_settings(tmp_path / "s2"))
    assert insecure.config["SESSION_COOKIE_NAME"] == "freeunit-ui"


def test_the_unreachable_hint_fits_the_kind_of_control_endpoint() -> None:
    def explode(request: Any) -> Any:
        import httpx

        raise httpx.ConnectError("refused", request=request)

    for control, expected in (
        ("http://127.0.0.1:8100", "checks nobody's credentials"),
        ("/run/freeunit.sock", "--control-group"),
    ):
        app = create_app(Settings(control=control), client_factory=lambda: make_client(explode))
        with app.test_client() as client:
            body = client.get("/").get_data(as_text=True)
        assert expected in body.replace("&#39;", "'")
