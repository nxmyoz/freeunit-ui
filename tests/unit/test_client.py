"""Tests for the control API client and its error mapping."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from freeunit_ui.unit import (
    UnitAPIError,
    UnitClient,
    UnitConnectionError,
    UnitError,
    UnitRestartClient,
    UnitWriteClient,
)
from freeunit_ui.unit.errors import UnitOutcomeUnknownError
from freeunit_ui.unit.transport import build_client
from tests.conftest import DEFAULT_ROUTES, make_client, make_handler


def test_get_status_decodes_counters() -> None:
    with make_client(make_handler(DEFAULT_ROUTES)) as client:
        status = client.get_status()
    assert status.connections.active == 2
    assert status.requests.total == 41
    assert status.applications["blog"].processes.running == 2


def test_status_telemetry_is_optional() -> None:
    routes = {"/status": {"connections": {"active": 1}}}
    with make_client(make_handler(routes)) as client:
        status = client.get_status()
    assert status.telemetry is None
    assert status.connections.active == 1


def test_unknown_fields_from_newer_releases_are_ignored() -> None:
    routes = {"/status": {"connections": {"active": 1, "invented_later": 5}}}
    with make_client(make_handler(routes)) as client:
        assert client.get_status().connections.active == 1


def test_get_certificates_skips_non_object_entries() -> None:
    routes = {"/certificates": {"good": {"chain": []}, "bogus": "not-an-object"}}
    with make_client(make_handler(routes)) as client:
        bundles = client.get_certificates()
    assert set(bundles) == {"good"}


def test_get_certificates_tolerates_non_object_document() -> None:
    with make_client(make_handler({"/certificates": []})) as client:
        assert client.get_certificates() == {}


def test_connection_failure_is_wrapped() -> None:
    def explode(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with make_client(explode) as client, pytest.raises(UnitConnectionError):
        client.get_status()


def test_api_error_carries_pointer_and_suggestion() -> None:
    body = {
        "error": "Invalid configuration.",
        "detail": "Unknown parameter.",
        "location": {"path": "/listeners/*:8080"},
        "suggestion": "pass",
    }
    with (
        make_client(make_handler(error_body=body, status_code=400)) as client,
        pytest.raises(UnitAPIError) as excinfo,
    ):
        client.get_config()

    error = excinfo.value
    assert error.status_code == 400
    assert error.location == "/listeners/*:8080"
    assert error.suggestion == "pass"
    assert "did you mean 'pass'" in str(error)


def test_api_error_without_optional_members() -> None:
    with (
        make_client(make_handler(error_body={"error": "Nope."}, status_code=404)) as client,
        pytest.raises(UnitAPIError) as excinfo,
    ):
        client.get_config()
    assert excinfo.value.location is None
    assert str(excinfo.value) == "Nope."


def test_api_error_from_non_json_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    with make_client(handler) as client, pytest.raises(UnitAPIError) as excinfo:
        client.get_config()
    assert excinfo.value.status_code == 500


def test_api_error_from_unexpected_payload_shape() -> None:
    with (
        make_client(make_handler(error_body=["unexpected"], status_code=400)) as client,
        pytest.raises(UnitAPIError) as excinfo,
    ):
        client.get_config()
    assert "Unexpected error response" in excinfo.value.detail


def test_build_client_accepts_socket_path_and_url() -> None:
    with build_client("/run/freeunit.sock") as unix_client:
        assert unix_client.base_url.host == "localhost"
    with build_client("http://127.0.0.1:8080/") as tcp_client:
        assert tcp_client.base_url.port == 8080


def test_build_client_rejects_other_forms() -> None:
    with pytest.raises(ValueError, match="absolute socket path"):
        build_client("relative/path.sock")


def test_connect_builds_a_working_client_object() -> None:
    client = UnitClient.connect("/definitely/missing.sock")
    try:
        with pytest.raises(UnitConnectionError):
            client.get_status()
    finally:
        client.close()


def test_write_client_puts() -> None:
    seen: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.content))
        return httpx.Response(200, json={"success": "Reconfiguration done."})

    client = UnitWriteClient(
        httpx.Client(transport=httpx.MockTransport(handler), base_url="http://unit")
    )
    with client:
        client.put_json("/config/listeners", {"*:80": {}})

    assert seen[0][:2] == ("PUT", "/config/listeners")
    assert b'"*:80"' in seen[0][2]


def test_write_rejection_is_mapped_to_an_api_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"detail": "Invalid.", "location": {"path": "/x"}})

    client = UnitWriteClient(
        httpx.Client(transport=httpx.MockTransport(handler), base_url="http://unit")
    )
    with client, pytest.raises(UnitAPIError) as excinfo:
        client.put_json("/config", {})
    assert excinfo.value.location == "/x"


def test_write_rejection_with_a_non_json_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    client = UnitWriteClient(
        httpx.Client(transport=httpx.MockTransport(handler), base_url="http://unit")
    )
    with client, pytest.raises(UnitAPIError) as excinfo:
        client.put_json("/config/x", {})
    assert excinfo.value.status_code == 500


def test_write_connection_failure_is_wrapped() -> None:
    def explode(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = UnitWriteClient(
        httpx.Client(transport=httpx.MockTransport(explode), base_url="http://unit")
    )
    with client, pytest.raises(UnitConnectionError):
        client.put_json("/config", {})


@pytest.mark.parametrize("name", ["..", ".", ""])
def test_unaddressable_names_are_refused(name: str) -> None:
    # quote() leaves dots alone, so a bundle called ".." would be collapsed by
    # URL normalisation into a PUT at the API root, carrying its private key.
    client = UnitWriteClient(
        httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    )
    with client:
        with pytest.raises(UnitError):
            client.put_certificate(name, b"key material")
        with pytest.raises(UnitError):
            client.restart_application(name)


@pytest.mark.parametrize("name", ["a/b", "../../config", "with space", "*:8080"])
def test_names_stay_inside_their_path_segment(name: str) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path.decode())
        return httpx.Response(200, json={})

    client = UnitWriteClient(
        httpx.Client(transport=httpx.MockTransport(handler), base_url="http://u")
    )
    with client:
        client.put_certificate(name, b"x")
        client.restart_application(name)

    assert seen[0].startswith("/certificates/")
    assert seen[0].count("/") == 2
    assert seen[1].startswith("/control/applications/")
    assert seen[1].endswith("/restart")
    assert seen[1].count("/") == 4


def _write_client(handler: Any) -> UnitWriteClient:
    return UnitWriteClient(
        httpx.Client(transport=httpx.MockTransport(handler), base_url="http://u")
    )


def test_the_server_version_comes_from_the_server_header() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={}, headers={"Server": "Unit/1.37.3"})

    with _write_client(handler) as client:
        assert client.server_version is None
        client.get_json("/status")
        assert client.server_version == "1.37.3"


@pytest.mark.parametrize("server", ["", "Unit", "Unit/"])
def test_an_unusable_server_header_gives_no_version(server: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={}, headers={"Server": server})

    with _write_client(handler) as client:
        client.get_json("/status")
        assert client.server_version is None


def test_a_store_failure_is_marked_not_persisted() -> None:
    # S6: since 1.37.0 this 500 means "running, but not on disk".
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "Failed to store the configuration."})

    with _write_client(handler) as client, pytest.raises(UnitAPIError) as caught:
        client.put_json("/config", {})
    assert caught.value.not_persisted


def test_other_failures_are_not_marked_not_persisted() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "Failed to apply new configuration."})

    with _write_client(handler) as client, pytest.raises(UnitAPIError) as caught:
        client.put_json("/config", {})
    assert not caught.value.not_persisted
    assert caught.value.title == "Failed to apply new configuration."


@pytest.mark.parametrize("failure", [httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.ReadError])
def test_no_answer_after_sending_is_outcome_unknown(failure: type[httpx.RequestError]) -> None:
    # C7: the request left; unitd may have applied it.
    def handler(request: httpx.Request) -> httpx.Response:
        raise failure("gone", request=request)

    with _write_client(handler) as client, pytest.raises(UnitOutcomeUnknownError):
        client.put_json("/config", {})


def test_a_refused_connection_is_plainly_unreachable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with _write_client(handler) as client, pytest.raises(UnitConnectionError) as caught:
        client.put_json("/config", {})
    assert not isinstance(caught.value, UnitOutcomeUnknownError)


# --- the restart-only client --------------------------------------------------


def test_the_restart_client_cannot_write() -> None:
    # Deploy hooks are handed this class: restart, and nothing that stores.
    assert hasattr(UnitRestartClient, "restart_application")
    for method in ("put_json", "put_certificate", "_send"):
        assert not hasattr(UnitRestartClient, method)
    assert issubclass(UnitWriteClient, UnitRestartClient)


def test_application_exists() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path.decode())
        if request.url.path == "/config/applications/blog":
            return httpx.Response(200, json={"type": "python"})
        if request.url.path == "/config/applications/broken":
            return httpx.Response(500, json={"error": "Internal error."})
        return httpx.Response(404, json={"error": "Value doesn't exist."})

    client = UnitRestartClient(
        httpx.Client(transport=httpx.MockTransport(handler), base_url="http://u")
    )
    with client:
        assert client.application_exists("blog")
        assert not client.application_exists("shop")
        assert not client.application_exists("a/b")
        with pytest.raises(UnitAPIError):
            client.application_exists("broken")
        with pytest.raises(UnitError):
            client.application_exists("..")
    assert seen[2] == "/config/applications/a%2Fb"
