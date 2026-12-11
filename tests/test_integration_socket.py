"""End-to-end test over a real UNIX domain socket.

Everything else drives the client through ``httpx.MockTransport``, which never
touches a socket. This exercises the transport actually used against unitd, and
the one a hook's health check uses against an application on a UNIX socket.
"""

from __future__ import annotations

import json
import socketserver
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest
from flask.testing import FlaskClient

from freeunit_ui.app import create_app, create_hooks_app
from freeunit_ui.hooks import Hook, token_digest
from freeunit_ui.probe import HealthResult, make_prober, probe
from freeunit_ui.settings import Settings
from freeunit_ui.unit import UnitClient
from tests.conftest import DEFAULT_ROUTES

#: What unitd answers to a restart it carried out.
_CONTROL = {"/control/applications/blog/restart": {"success": "Ok"}}


class _Handler(BaseHTTPRequestHandler):
    """Serve the canned control API payloads."""

    protocol_version = "HTTP/1.1"

    # Name is fixed by BaseHTTPRequestHandler.
    def do_GET(self) -> None:
        payload = {**DEFAULT_ROUTES, **_CONTROL}.get(self.path)
        status = 200 if payload is not None else 404
        body = json.dumps(payload if payload is not None else {"error": "nope"}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """Silence the default stderr logging."""


class _UnixHTTPServer(socketserver.ThreadingUnixStreamServer):
    allow_reuse_address = True


@pytest.fixture
def unit_socket(tmp_path: Path) -> Iterator[str]:
    """Run a fake unitd on a UNIX socket and yield its path."""
    path = str(tmp_path / "control.sock")
    server = _UnixHTTPServer(path, _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield path
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_client_talks_over_a_unix_socket(unit_socket: str) -> None:
    with UnitClient.connect(unit_socket) as client:
        status = client.get_status()
    assert status.connections.active == 2


def test_application_renders_against_a_unix_socket(unit_socket: str) -> None:
    app = create_app(Settings(control=unit_socket))
    client: FlaskClient
    with app.test_client() as client:
        response = client.get("/")
    assert response.status_code == 200
    assert "blog" in response.get_data(as_text=True)


def test_a_hook_restarts_over_a_unix_socket(unit_socket: str, tmp_path: Path) -> None:
    # The restart-only client the hooks build by default, against a real socket.
    token = "a-token-for-the-socket-test-0123456789abcd"
    hooks = tmp_path / "hooks.toml"
    hooks.write_text(
        f'[hooks.blog-deploy]\napplications = ["blog"]\ntoken_sha256 = "{token_digest(token)}"\n'
    )
    hooks.chmod(0o600)
    settings = Settings(
        control=unit_socket, enable_hooks=True, hooks_file=hooks, state_dir=tmp_path / "state"
    )
    with create_hooks_app(settings).test_client() as client:
        response = client.post(
            "/hooks/blog-deploy/restart/blog", headers={"Authorization": f"Bearer {token}"}
        )
    assert response.status_code == 200
    assert response.get_json()["health"]["status"] == "skipped"


# --- the health check, against an application on a UNIX socket ----------------------


class _ApplicationHandler(BaseHTTPRequestHandler):
    """Answer the way the test set the application up to, then hang up."""

    server: _ApplicationServer

    def do_GET(self) -> None:
        app = self.server
        app.seen.append((self.path, self.headers.get("Host")))
        if app.stalls:
            app.release.wait(5)  # never answers while the probe waits
            return
        body = b"x" * 65536  # a body the probe must not read
        self.send_response(app.status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """Silence the default stderr logging."""


class _ApplicationServer(socketserver.ThreadingUnixStreamServer):
    """An application served on a UNIX socket, as a FreeUnit listener would."""

    daemon_threads = True

    def __init__(self, path: str) -> None:
        super().__init__(path, _ApplicationHandler)
        self.path = path
        self.status = 200
        self.stalls = False
        self.release = threading.Event()
        self.seen: list[tuple[str, str | None]] = []


@pytest.fixture
def application(tmp_path: Path) -> Iterator[_ApplicationServer]:
    """Run an application on a UNIX socket and yield it."""
    server = _ApplicationServer(str(tmp_path / "shop.sock"))
    poll = {"poll_interval": 0.05}  # a quicker shutdown than the default 0.5 s
    thread = threading.Thread(target=server.serve_forever, kwargs=poll, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_the_probe_asks_over_the_socket(application: _ApplicationServer) -> None:
    result = probe("http://localhost/healthz?deep=1", uds=application.path, timeout=2)
    assert (result.status, result.http_status) == ("ok", 200)
    assert application.seen == [("/healthz?deep=1", "localhost")]


def test_the_probe_sends_the_host_header_over_the_socket(
    application: _ApplicationServer,
) -> None:
    result = probe(
        "http://localhost/healthz", host="shop.example.org", uds=application.path, timeout=2
    )
    assert result.status == "ok"
    assert application.seen == [("/healthz", "shop.example.org")]


def test_a_5xx_over_the_socket_fails_with_its_status(application: _ApplicationServer) -> None:
    application.status = 503
    result = probe("http://localhost/healthz", uds=application.path, timeout=0.3)
    assert (result.status, result.http_status) == ("failed", 503)
    assert result.elapsed >= 0.3


def test_an_application_that_never_answers_times_out(application: _ApplicationServer) -> None:
    application.stalls = True
    result = probe("http://localhost/healthz", uds=application.path, timeout=0.3)
    assert (result.status, result.http_status) == ("failed", None)
    assert 0.3 <= result.elapsed < 2
    assert len(application.seen) == 1


def test_a_socket_that_is_not_there_fails(tmp_path: Path) -> None:
    # The application is not running: the check fails, nothing raises.
    result = probe("http://localhost/healthz", uds=str(tmp_path / "absent.sock"), timeout=0.2)
    assert (result.status, result.http_status) == ("failed", None)


def test_the_default_prober_uses_the_hooks_socket(application: _ApplicationServer) -> None:
    hook = Hook(
        name="shop-deploy",
        applications=frozenset({"shop"}),
        token_sha256="0" * 64,
        health_url="http://localhost/healthz",
        health_socket=application.path,
        health_timeout=2.0,
    )
    result = make_prober()(hook)
    assert isinstance(result, HealthResult)
    assert result.status == "ok"
    assert application.seen == [("/healthz", "localhost")]


@pytest.mark.parametrize(
    ("status", "answer", "health"),
    [(200, 200, "ok"), (500, 503, "failed")],
)
def test_a_hook_checks_health_over_the_application_socket(
    unit_socket: str,
    application: _ApplicationServer,
    tmp_path: Path,
    status: int,
    answer: int,
    health: str,
) -> None:
    # unitd and the application both on real sockets, with the default clients.
    application.status = status
    token = "a-token-for-the-health-socket-0123456789ab"
    hooks = tmp_path / "hooks.toml"
    hooks.write_text(
        "[hooks.blog-deploy]\n"
        'applications = ["blog"]\n'
        f'token_sha256 = "{token_digest(token)}"\n'
        'health_url = "http://localhost/healthz"\n'
        'health_host = "blog.example.org"\n'
        f'health_socket = "{application.path}"\n'
        "health_timeout = 0.3\n"
    )
    hooks.chmod(0o600)
    settings = Settings(
        control=unit_socket, enable_hooks=True, hooks_file=hooks, state_dir=tmp_path / "state"
    )
    with create_hooks_app(settings).test_client() as client:
        response = client.post(
            "/hooks/blog-deploy/restart/blog", headers={"Authorization": f"Bearer {token}"}
        )
    assert response.status_code == answer
    body = response.get_json()
    assert body["application"] == "blog"
    assert (body["health"]["status"], body["health"]["http_status"]) == (health, status)
    assert application.seen[0] == ("/healthz", "blog.example.org")
