"""Tests for what the read pages say about the server itself (M1, M5, S1, S7, S9)."""

from __future__ import annotations

import copy
from typing import Any

import httpx
from flask import Flask

from freeunit_ui.app import create_app
from freeunit_ui.health import EMPTY_DEFAULT
from freeunit_ui.settings import Settings
from freeunit_ui.unit import UnitClient
from tests.conftest import DEFAULT_ROUTES, STATUS_PAYLOAD, make_handler

MODULES = {"python": {"version": "3.14.2", "lib": "/usr/lib64/freeunit/python3.14.unit.so"}}


def _serving(
    routes: dict[str, Any], *, server: str = "Unit/1.37.3", settings: Settings | None = None
) -> Flask:
    handler = make_handler(routes)

    def with_server(request: httpx.Request) -> httpx.Response:
        response = handler(request)
        response.headers["Server"] = server
        return response

    return create_app(
        settings or Settings(),
        client_factory=lambda: UnitClient(
            httpx.Client(transport=httpx.MockTransport(with_server), base_url="http://unit")
        ),
    )


def _routes(**changes: Any) -> dict[str, Any]:
    routes = copy.deepcopy(DEFAULT_ROUTES)
    routes.update(changes)
    return routes


def _page(app: Flask, path: str = "/") -> str:
    with app.test_client() as client:
        response = client.get(path)
        assert response.status_code == 200, response.get_data(as_text=True)
        return response.get_data(as_text=True)


def test_the_overview_shows_the_server_and_specification_versions() -> None:
    body = _page(_serving(_routes()))
    assert "FreeUnit 1.37.3" in body
    assert "differs" not in body


def test_a_version_mismatch_is_flagged() -> None:
    assert "differs" in _page(_serving(_routes(), server="Unit/1.38.0"))


def test_a_missing_server_header_is_tolerated() -> None:
    assert "version not reported" in _page(_serving(_routes(), server=""))


def test_the_empty_default_configuration_raises_the_alarm() -> None:
    # M5: what unitd runs after rejecting its saved configuration.
    body = _page(_serving(_routes(**{"/config": EMPTY_DEFAULT})))
    assert "may have dropped its configuration" in body
    assert "/var/lib/freeunit/conf.json" in body


def test_a_normal_configuration_raises_no_alarm() -> None:
    assert "dropped its configuration" not in _page(_serving(_routes()))


def test_an_application_without_its_module_is_named() -> None:
    status = {**STATUS_PAYLOAD, "modules": MODULES}
    config = {
        "listeners": {},
        "applications": {"redmine": {"type": "ruby 4.0"}, "blog": {"type": "python 3.14"}},
    }
    body = _page(_serving(_routes(**{"/status": status, "/config": config})))
    assert "Applications without a language module" in body
    assert "redmine" in body
    assert "ruby 4.0" in body
    assert "python3.14.unit.so" in body  # the modules table


def test_a_tcp_control_endpoint_is_called_out() -> None:
    # M1: on TCP unitd checks nobody's credentials.
    app = _serving(_routes(), settings=Settings(control="http://127.0.0.1:8100"))
    assert "The control API is on TCP" in _page(app)
    assert "control API is on TCP" not in _page(_serving(_routes()))


def test_environment_values_are_hidden_when_browsing() -> None:
    # S7: application secrets, this interface's own signing key included.
    app_doc = {"type": "python 3", "environment": {"DB_PASSWORD": "hunter2", "LANG": "C"}}
    routes = _routes(
        **{
            "/config/applications/blog": app_doc,
            "/config/applications/blog/environment": app_doc["environment"],
            "/config/applications/blog/environment/DB_PASSWORD": "hunter2",
        }
    )
    app = _serving(routes)
    for path in (
        "/config/applications/blog",
        "/config/applications/blog/environment",
        "/config/applications/blog/environment/DB_PASSWORD",
    ):
        body = _page(app, path)
        assert "hunter2" not in body
        assert "&lt;hidden&gt;" in body
    assert "hidden" not in _page(app, "/config/listeners")


def test_a_unix_listener_can_be_browsed() -> None:
    # S1: its name contains "/", and splitting the URL on it gave a 404.
    name = "unix:/run/freeunit-ui/ui.sock"
    listeners = {name: {"pass": "applications/blog"}}
    sent: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.raw_path)
        if request.url.raw_path == b"/config/listeners/unix%3A%2Frun%2Ffreeunit-ui%2Fui.sock":
            return httpx.Response(200, json=listeners[name])
        if request.url.path == "/config/listeners":
            return httpx.Response(200, json=listeners)
        return httpx.Response(404, json={"error": "Value doesn't exist."})

    app = create_app(
        Settings(),
        client_factory=lambda: UnitClient(
            httpx.Client(transport=httpx.MockTransport(handler), base_url="http://unit")
        ),
    )
    listing = _page(app, "/config/listeners")
    link = "/config/listeners/unix:~1run~1freeunit-ui~1ui.sock"
    assert f'href="{link}"' in listing
    body = _page(app, link)
    assert "applications/blog" in body
    assert f'<span aria-current="page">{name}</span>' in body
    # One segment to unitd, its slashes percent-encoded.
    assert sent[-1] == b"/config/listeners/unix%3A%2Frun%2Ffreeunit-ui%2Fui.sock"


def test_references_link_to_escaped_paths() -> None:
    config = {
        "listeners": {"unix:/run/x.sock": {"pass": "applications/blog"}},
        "applications": {"blog": {"type": "python 3"}, "a/b": {"type": "python 3"}},
    }
    body = _page(_serving(_routes(**{"/config": config})), "/references")
    assert "/config/listeners/unix:~1run~1x.sock" in body
    assert "/config/applications/a~1b" in body
