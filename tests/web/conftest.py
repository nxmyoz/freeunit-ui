"""Fixtures shared by the write-side tests."""

from __future__ import annotations

import json
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httpx
import pytest
from flask import Flask
from flask.testing import FlaskClient

from freeunit_ui.app import create_app
from freeunit_ui.settings import Settings
from freeunit_ui.unit import UnitWriteClient
from tests.conftest import DEFAULT_ROUTES

SECRET = "k" * 40
PROXY_SECRET = "p" * 40
IDENTITY_HEADER = "X-Forwarded-User"
PROXY_HEADER = "X-FreeUnit-UI-Proxy-Secret"
IDENTITY = "tester@example.org"

#: What the reverse proxy adds to every request in the supported deployment.
PROXY_HEADERS = {IDENTITY_HEADER: IDENTITY, PROXY_HEADER: PROXY_SECRET}


def write_settings(snapshot_dir: Path, **overrides: Any) -> Settings:
    """Settings with writes on and every gate writes require."""
    values: dict[str, Any] = {
        "enable_writes": True,
        "secret_key": SECRET,
        "snapshot_dir": snapshot_dir,
        "session_cookie_secure": False,
        "auth_header": IDENTITY_HEADER,
        "require_auth": True,
        "proxy_secret": PROXY_SECRET,
    }
    values.update(overrides)
    return Settings(**values)


def as_proxy(client: FlaskClient) -> FlaskClient:
    """Make every request from ``client`` look as if it came through the proxy."""
    for header, value in PROXY_HEADERS.items():
        client.environ_base["HTTP_" + header.upper().replace("-", "_")] = value
    return client


class Recorder:
    """Mock control API that records mutating requests."""

    def __init__(self, routes: dict[str, Any]) -> None:
        """Start with a copy of the canned routes."""
        self.routes = dict(routes)
        self.writes: list[tuple[str, str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/control/"):
            self.writes.append((request.method, path, None))
            return httpx.Response(200, json={"success": "Ok."})
        if path.startswith("/certificates/") and request.method == "PUT":
            self.writes.append((request.method, path, None))
            return httpx.Response(200, json={"success": "Ok."})
        if request.method in {"PUT", "DELETE"}:
            body = json.loads(request.content) if request.content else None
            self.writes.append((request.method, path, body))
            if body is not None:
                self.routes[path] = body
            return httpx.Response(200, json={"success": "Reconfiguration done."})
        if path in self.routes:
            return httpx.Response(200, json=self.routes[path])
        return httpx.Response(404, json={"error": "Value doesn't exist."})


@pytest.fixture
def recorder() -> Recorder:
    return Recorder(DEFAULT_ROUTES)


@pytest.fixture
def write_app(recorder: Recorder, tmp_path: Path) -> Flask:
    def factory() -> UnitWriteClient:
        return UnitWriteClient(
            httpx.Client(transport=httpx.MockTransport(recorder), base_url="http://unit")
        )

    return create_app(
        write_settings(tmp_path / "snaps"),
        client_factory=factory,
        write_client_factory=factory,
    )


@pytest.fixture
def writer(write_app: Flask) -> Iterator[FlaskClient]:
    with write_app.test_client() as client:
        yield as_proxy(client)


def token_from(client: FlaskClient, url: str, *, headers: dict[str, str] | None = None) -> str:
    """Load a form and extract its CSRF token."""
    body = client.get(url, headers=headers).get_data(as_text=True)
    marker = 'name="csrf_token" value="'
    start = body.index(marker) + len(marker)
    return body[start : body.index('"', start)]


class _FormReader(HTMLParser):
    """Collect what a browser would submit from the first POST form on a page."""

    def __init__(self) -> None:
        super().__init__()
        self.fields: dict[str, str] = {}
        self._in_form = False
        self._done = False
        self._select: str | None = None
        self._select_first: str | None = None
        self._select_chosen = False
        self._textarea: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key: value or "" for key, value in attrs}
        if tag == "form" and not self._done and attributes.get("method") == "post":
            self._in_form = True
        if not self._in_form:
            return
        name = attributes.get("name", "")
        if tag == "input" and name:
            kind = attributes.get("type", "text")
            if kind in {"checkbox", "radio"} and "checked" not in attributes:
                return
            if kind not in {"submit", "button", "file"}:
                self.fields[name] = attributes.get("value", "")
        elif tag == "select":
            self._select, self._select_first, self._select_chosen = name, None, False
        elif tag == "option" and self._select is not None:
            value = attributes.get("value", "")
            if self._select_first is None:
                self._select_first = value
            if "selected" in attributes:
                self.fields[self._select] = value
                self._select_chosen = True
        elif tag == "textarea" and name:
            self._textarea, self._text = name, []

    def handle_endtag(self, tag: str) -> None:
        if tag == "select" and self._select is not None:
            if not self._select_chosen and self._select_first is not None:
                self.fields[self._select] = self._select_first
            self._select = None
        elif tag == "textarea" and self._textarea is not None:
            self.fields[self._textarea] = "".join(self._text).removeprefix("\n")
            self._textarea = None
        elif tag == "form" and self._in_form:
            self._in_form, self._done = False, True

    def handle_data(self, data: str) -> None:
        if self._textarea is not None:
            self._text.append(data)


def browser_submission(page: str) -> dict[str, str]:
    """What a browser submits from the page's first POST form, untouched."""
    reader = _FormReader()
    reader.feed(page)
    return reader.fields
