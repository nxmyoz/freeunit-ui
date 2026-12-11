"""Tests for the 0.5 write-path fixes (M4, M5, S4-S8, C2, C7, C10)."""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
from flask import Flask
from flask.testing import FlaskClient

from freeunit_ui.app import create_app
from freeunit_ui.audit import LOGGER_NAME
from freeunit_ui.health import EMPTY_DEFAULT
from freeunit_ui.unit import UnitAPIError, UnitWriteClient
from freeunit_ui.web.writes import baseline_digest
from tests.conftest import CERTIFICATES_PAYLOAD, CONFIG_PAYLOAD, DEFAULT_ROUTES
from tests.markup import facts
from tests.web.conftest import (
    IDENTITY,
    Recorder,
    as_proxy,
    browser_submission,
    token_from,
    write_settings,
)

VERSIONED = {"type": "python 3.14", "module": "blog.wsgi", "threads": 2}


def _app_for(handler: Any, tmp_path: Path) -> Flask:
    def factory() -> UnitWriteClient:
        return UnitWriteClient(
            httpx.Client(transport=httpx.MockTransport(handler), base_url="http://unit")
        )

    return create_app(
        write_settings(tmp_path / "snaps"), client_factory=factory, write_client_factory=factory
    )


def _routes(**changes: Any) -> dict[str, Any]:
    routes = copy.deepcopy(DEFAULT_ROUTES)
    routes.update(changes)
    return routes


def _post_json(client: FlaskClient, subpath: str, document: str, **extra: str) -> Any:
    url = f"/edit/{subpath}"
    token = token_from(client, url)
    factory = client.application.extensions["freeunit_ui.client_factory"]
    with factory() as reader:
        try:
            current = reader.get_json(f"/config/{subpath}" if subpath else "/config")
        except UnitAPIError:
            current = None
    data = {
        "csrf_token": token,
        "baseline": baseline_digest(current),
        "document": document,
        "action": "apply",
        **extra,
    }
    return client.post(url, data=data)


# --- M4: the guided form keeps a versioned type ------------------------------


def test_an_untouched_guided_submit_keeps_the_versioned_type(tmp_path: Path) -> None:
    recorder = Recorder(_routes(**{"/config/applications/blog": VERSIONED}))
    with _app_for(recorder, tmp_path).test_client() as raw:
        client = as_proxy(raw)
        page = client.get("/form/applications/blog").get_data(as_text=True)
        submitted = browser_submission(page)
        assert submitted["member__type"] == "python 3.14"
        submitted["member__threads"] = "4"
        response = client.post(
            "/form/applications/blog", data={**submitted, "action": "apply", "confirm": "yes"}
        )
    assert response.status_code == 302, response.get_data(as_text=True)
    put = [body for method, _, body in recorder.writes if method == "PUT"][-1]
    assert put["type"] == "python 3.14"
    assert put["threads"] == 4


def test_a_bare_type_submitted_for_a_versioned_one_keeps_the_version(tmp_path: Path) -> None:
    # What 0.4's form sent: the bare enum value.
    recorder = Recorder(_routes(**{"/config/applications/blog": VERSIONED}))
    with _app_for(recorder, tmp_path).test_client() as raw:
        client = as_proxy(raw)
        page = client.get("/form/applications/blog").get_data(as_text=True)
        submitted = {**browser_submission(page), "member__type": "python"}
        client.post(
            "/form/applications/blog", data={**submitted, "action": "apply", "confirm": "yes"}
        )
    put = [body for method, _, body in recorder.writes if method == "PUT"][-1]
    assert put["type"] == "python 3.14"


def test_a_type_the_specification_does_not_list_survives_a_guided_submit(tmp_path: Path) -> None:
    unlisted = {**VERSIONED, "type": "go"}
    recorder = Recorder(_routes(**{"/config/applications/blog": unlisted}))
    with _app_for(recorder, tmp_path).test_client() as raw:
        client = as_proxy(raw)
        page = client.get("/form/applications/blog").get_data(as_text=True)
        assert "not in the bundled specification" in page
        submitted = browser_submission(page)
        client.post(
            "/form/applications/blog", data={**submitted, "action": "apply", "confirm": "yes"}
        )
    put = [body for method, _, body in recorder.writes if method == "PUT"][-1]
    assert put["type"] == "go"


def test_changing_the_language_still_works(tmp_path: Path) -> None:
    recorder = Recorder(_routes(**{"/config/applications/blog": VERSIONED}))
    with _app_for(recorder, tmp_path).test_client() as raw:
        client = as_proxy(raw)
        page = client.get("/form/applications/blog").get_data(as_text=True)
        submitted = {**browser_submission(page), "member__type": "php"}
        client.post(
            "/form/applications/blog", data={**submitted, "action": "apply", "confirm": "yes"}
        )
    put = [body for method, _, body in recorder.writes if method == "PUT"][-1]
    assert put["type"] == "php"


# --- M5: a dropped configuration --------------------------------------------


def _empty_server(tmp_path: Path) -> tuple[Flask, Recorder]:
    recorder = Recorder(
        {
            "/status": {"connections": {}},
            "/config": copy.deepcopy(EMPTY_DEFAULT),
            "/config/listeners": {},
            "/certificates": {},
        }
    )
    return _app_for(recorder, tmp_path), recorder


def test_writing_over_the_empty_default_asks_first(tmp_path: Path) -> None:
    app, recorder = _empty_server(tmp_path)
    with app.test_client() as raw:
        client = as_proxy(raw)
        assert "Check the server before changing anything" in client.get(
            "/edit/listeners"
        ).get_data(as_text=True)
        response = _post_json(client, "listeners", '{"*:80": {"pass": "applications/x"}}')
        body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Apply anyway" in body
    assert "built-in empty configuration" in body
    assert recorder.writes == []


def test_confirming_writes_over_the_empty_default(tmp_path: Path) -> None:
    app, recorder = _empty_server(tmp_path)
    with app.test_client() as raw:
        client = as_proxy(raw)
        response = _post_json(client, "listeners", '{"*:80": {"pass": "routes"}}', confirm="yes")
    assert response.status_code == 302
    assert [method for method, _, _ in recorder.writes] == ["PUT"]


def test_the_overview_offers_the_newest_snapshot_back(tmp_path: Path) -> None:
    app, _ = _empty_server(tmp_path)
    saved = app.extensions["freeunit_ui.snapshots"].save(CONFIG_PAYLOAD)
    with app.test_client() as raw:
        body = as_proxy(raw).get("/").get_data(as_text=True)
    assert "may have dropped its configuration" in body
    assert f"/snapshots/{saved.name}/restore" in body
    assert "Restore the newest snapshot" in body


# --- S5: a rejected change keeps the edit ------------------------------------


def _rejecting(status: int, body: dict[str, Any]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(status, json=body)
        if request.url.path in DEFAULT_ROUTES:
            return httpx.Response(200, json=DEFAULT_ROUTES[request.url.path])
        return httpx.Response(404, json={"error": "Value doesn't exist."})

    return handler


def test_a_rejected_change_comes_back_in_the_form(tmp_path: Path) -> None:
    error = {"error": "Invalid configuration.", "detail": 'Unknown parameter "modul".'}
    app = _app_for(_rejecting(400, error), tmp_path)
    document = '{"type": "python 3", "path": "/srv/blog", "modul": "x"}'
    with app.test_client() as raw:
        response = _post_json(as_proxy(raw), "applications/blog", document, confirm="yes")
    body = response.get_data(as_text=True)
    assert response.status_code == 400
    assert "FreeUnit refused this change" in body
    assert "modul" in body
    assert "&#34;modul&#34;: &#34;x&#34;" in body or '"modul": "x"' in body  # the edit is kept
    snapshot = app.extensions["freeunit_ui.snapshots"].list()[0]
    assert snapshot.outcome == "rejected"


# --- S6: applied but not stored ----------------------------------------------


def test_a_store_failure_is_reported_as_applied_but_not_stored(tmp_path: Path) -> None:
    app = _app_for(_rejecting(500, {"error": "Failed to store the configuration."}), tmp_path)
    with app.test_client() as raw:
        client = as_proxy(raw)
        document = json.dumps(CONFIG_PAYLOAD["applications"]["blog"])
        response = _post_json(client, "applications/blog", document, confirm="yes")
        assert response.status_code == 302
        body = client.get(response.headers["Location"]).get_data(as_text=True)
    assert "Applied, but not saved to disk" in body
    assert app.extensions["freeunit_ui.snapshots"].list()[0].outcome == "not stored"


def test_a_failed_apply_is_still_a_rejection(tmp_path: Path) -> None:
    app = _app_for(_rejecting(500, {"error": "Failed to apply new configuration."}), tmp_path)
    with app.test_client() as raw:
        response = _post_json(
            as_proxy(raw), "applications/blog", '{"type": "python 3"}', confirm="yes"
        )
    assert response.status_code == 502
    assert "FreeUnit refused this change" in response.get_data(as_text=True)


def test_a_restore_that_is_not_stored_says_so(tmp_path: Path) -> None:
    app = _app_for(_rejecting(500, {"error": "Failed to store the configuration."}), tmp_path)
    saved = app.extensions["freeunit_ui.snapshots"].save(CONFIG_PAYLOAD)
    with app.test_client() as raw:
        client = as_proxy(raw)
        token = token_from(client, "/snapshots")
        response = client.post(f"/snapshots/{saved.name}/restore", data={"csrf_token": token})
        body = client.get(response.headers["Location"]).get_data(as_text=True)
    assert "Applied, but not saved to disk" in body


# --- C7: sent, no answer ------------------------------------------------------


def test_a_timeout_after_sending_is_not_called_unreachable(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(200, json=DEFAULT_ROUTES.get(request.url.path, {}))

    app = _app_for(handler, tmp_path)
    with app.test_client() as raw:
        response = _post_json(
            as_proxy(raw), "applications/blog", '{"type": "python 3"}', confirm="yes"
        )
    assert response.status_code == 504
    assert "may or may not have been applied" in response.get_data(as_text=True)
    assert app.extensions["freeunit_ui.snapshots"].list()[0].outcome == "outcome unknown"


# --- C2: duplicate keys -------------------------------------------------------


def test_a_duplicate_member_name_is_refused(writer: FlaskClient, recorder: Recorder) -> None:
    response = _post_json(writer, "applications/blog", '{"type": "python 3", "type": "php"}')
    assert response.status_code == 400
    assert "appears more than once" in response.get_data(as_text=True)
    assert recorder.writes == []


# --- S10: 1.37.3 rewrite semantics --------------------------------------------


def test_a_relative_rewrite_asks_before_applying(writer: FlaskClient, recorder: Recorder) -> None:
    routes = '[{"action": {"rewrite": "index.html", "share": "/srv$uri"}}]'
    response = _post_json(writer, "routes", routes)
    body = response.get_data(as_text=True)
    assert "Apply anyway" in body
    assert "does not start with" in body
    assert recorder.writes == []


def test_notes_alone_do_not_stop_an_apply(writer: FlaskClient, recorder: Recorder) -> None:
    routes = '[{"action": {"rewrite": "/blog$uri", "share": "/srv$uri"}}]'
    response = _post_json(writer, "routes", routes)
    assert response.status_code == 302
    assert recorder.writes


# --- S8: audit log -----------------------------------------------------------


def test_every_write_attempt_is_audited(
    writer: FlaskClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    _post_json(writer, "applications/blog", '{"type": "python 3", "path": "/srv"}', confirm="yes")
    entries = [json.loads(r.getMessage()) for r in caplog.records if r.name == LOGGER_NAME]
    assert len(entries) == 1
    entry = entries[0]
    assert entry["who"] == IDENTITY
    assert entry["action"] == "put"
    assert entry["target"] == "/config/applications/blog"
    assert entry["outcome"] in {"applied", "differs"}
    assert len(entry["sha256"]) == 64
    assert entry["snapshot"]
    assert "/srv" not in caplog.text  # digests, never documents


def test_a_conflict_is_audited(writer: FlaskClient, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    token = token_from(writer, "/edit/applications/blog")
    writer.post(
        "/edit/applications/blog",
        data={"csrf_token": token, "baseline": "stale", "document": "{}", "confirm": "yes"},
    )
    assert '"outcome": "conflict"' in caplog.text


# --- S7: diff hides environment values ---------------------------------------


def test_the_diff_hides_environment_values(writer: FlaskClient, write_app: Flask) -> None:
    store = write_app.extensions["freeunit_ui.snapshots"]
    before = store.save({"applications": {"blog": {"environment": {"TOKEN": "old-secret"}}}})
    after = store.save(
        {
            "applications": {
                "blog": {"environment": {"TOKEN": "new-secret"}},
                "shop": {"type": "php", "environment": {"KEY": "shop-secret"}},
            }
        }
    )
    body = writer.get(f"/snapshots/{before.name}/diff?against={after.name}").get_data(as_text=True)
    assert "/applications/blog/environment/TOKEN" in body
    for secret in ("old-secret", "new-secret", "shop-secret"):
        assert secret not in body
    assert "&lt;hidden&gt;" in body


def test_the_json_editor_still_shows_environment_values(tmp_path: Path) -> None:
    # Redacting there would write "<hidden>" back over the real value.
    app_doc = {"type": "python 3", "environment": {"TOKEN": "s3cret"}}
    recorder = Recorder(_routes(**{"/config/applications/blog": app_doc}))
    with _app_for(recorder, tmp_path).test_client() as raw:
        body = as_proxy(raw).get("/edit/applications/blog").get_data(as_text=True)
    assert "s3cret" in body


# --- S4, C10: certificates -----------------------------------------------------

KEY_MATERIAL = "c2VjcmV0LWtleS1tYXRlcmlhbA"
PEM = f"-----BEGIN CERTIFICATE-----\n{KEY_MATERIAL}\n-----END CERTIFICATE-----\n".encode()


def _upload(client: FlaskClient, name: str, **extra: str) -> Any:
    token = token_from(client, "/certificates/upload")
    return client.post(
        "/certificates/upload",
        data={"csrf_token": token, "name": name, "pasted": PEM.decode(), **extra},
    )


def test_replacing_a_bundle_needs_confirmation(writer: FlaskClient, recorder: Recorder) -> None:
    assert "example" in CERTIFICATES_PAYLOAD
    response = _upload(writer, "example")
    body = response.get_data(as_text=True)
    assert response.status_code == 409
    assert "A bundle named <code>example</code> exists" in body
    assert facts(body)["Common name"] == "example.com"  # what is about to be replaced
    assert 'name="replace" value="example"' in body
    assert KEY_MATERIAL not in body  # key material is never echoed
    assert recorder.writes == []

    response = _upload(writer, "example", replace="example")
    assert response.status_code == 302
    assert recorder.writes == [("PUT", "/certificates/example", None)]


def test_a_confirmation_for_another_name_does_not_count(
    writer: FlaskClient, recorder: Recorder
) -> None:
    assert _upload(writer, "example", replace="other").status_code == 409
    assert recorder.writes == []


def test_the_confirmation_names_listeners_using_the_bundle(tmp_path: Path) -> None:
    config = {
        "listeners": {"*:443": {"pass": "applications/blog", "tls": {"certificate": "example"}}},
        "applications": {"blog": {"type": "python 3"}},
    }
    recorder = Recorder(_routes(**{"/config": config}))
    with _app_for(recorder, tmp_path).test_client() as raw:
        body = _upload(as_proxy(raw), "example").get_data(as_text=True)
    assert "/listeners/*:443/tls/certificate" in body


@pytest.mark.parametrize(
    ("name", "message"),
    [(".hidden", "cannot start with a dot"), ("x" * 256, "longer than 255 bytes")],
)
def test_bundle_names_freeunit_refuses_are_refused_here(
    writer: FlaskClient, recorder: Recorder, name: str, message: str
) -> None:
    response = _upload(writer, name)
    assert response.status_code == 400
    assert message in response.get_data(as_text=True)
    assert recorder.writes == []


def test_a_refused_bundle_comes_back_in_the_form(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(400, json={"error": "Invalid certificate."})
        return httpx.Response(200, json=DEFAULT_ROUTES.get(request.url.path, {}))

    with _app_for(handler, tmp_path).test_client() as raw:
        response = _upload(as_proxy(raw), "fresh")
    assert response.status_code == 400
    assert "FreeUnit refused this bundle" in response.get_data(as_text=True)


def test_a_stored_banner_comes_from_the_session(writer: FlaskClient) -> None:
    assert "Stored" not in writer.get("/certificates?stored=forged").get_data(as_text=True)
    response = _upload(writer, "fresh")
    assert "Stored <code>fresh</code>" in writer.get(response.headers["Location"]).get_data(
        as_text=True
    )


# --- outcome column -------------------------------------------------------------


def test_the_snapshots_page_shows_how_a_change_ended(writer: FlaskClient) -> None:
    _post_json(writer, "applications/blog", '{"type": "python 3", "path": "/srv"}', confirm="yes")
    body = writer.get("/snapshots").get_data(as_text=True)
    assert ">Then<" in body
    assert "applied" in body or "differs" in body
