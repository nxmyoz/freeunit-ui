"""HTTP endpoints."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit

from flask import Blueprint, render_template

from freeunit_ui.deploys import ShownDeploy
from freeunit_ui.extensions import (
    get_client,
    get_deploy_log,
    get_hooks,
    get_restart_log,
    get_settings,
    get_snapshots,
    get_spool,
)
from freeunit_ui.health import ConfigAlarm, config_alarm, missing_modules
from freeunit_ui.redact import redact
from freeunit_ui.references import analyse
from freeunit_ui.schema import SPEC_VERSION, describe, first_word
from freeunit_ui.snapshots import Snapshot, SnapshotError, SnapshotNotFoundError
from freeunit_ui.unit.errors import (
    UnitAPIError,
    UnitConnectionError,
    UnitError,
    UnitOutcomeUnknownError,
)

from . import notices
from .auth import NotAuthenticatedError, NotAuthorizedError
from .csrf import issue_token
from .paths import (
    InvalidPathError,
    breadcrumbs,
    join_config_path,
    split_config_path,
    to_api_path,
)

bp = Blueprint("web", __name__)


@bp.app_template_filter("config_path")
def _config_path_filter(segments: list[str]) -> str:
    """URL subpath for a list of configuration segments, names with "/" included."""
    return join_config_path(list(segments))


@bp.app_template_filter("first_word")
def _first_word_filter(text: str) -> str:
    return first_word(str(text))


def newest_snapshot() -> tuple[Snapshot | None, Any]:
    """The newest snapshot and its document, or ``(None, None)``.

    Only meaningful with writes enabled; a snapshot that cannot be read counts
    as absent here, since this only feeds a warning.
    """
    if not get_settings().enable_writes:
        return None, None
    snapshots = get_snapshots().list()
    if not snapshots:
        return None, None
    try:
        return snapshots[0], snapshots[0].load()
    except SnapshotError:
        return snapshots[0], None


def last_deploys() -> dict[str, ShownDeploy]:
    """The last deploy request of each application, with the queue's word on it."""
    return get_deploy_log().shown(get_spool())


def running_alarm(running: Any) -> ConfigAlarm | None:
    """Whether the running configuration looks like one unitd fell back to."""
    _, document = newest_snapshot()
    return config_alarm(running, document, ratio=get_settings().shrink_alarm_ratio)


def _without_userinfo(control: str) -> str:
    """Strip embedded credentials from a control URL before it reaches a page.

    ``control`` can be ``http://user:pass@host:port`` for a TCP control
    socket, and this string is shown on the "unreachable" error page - which
    needs no authentication of its own - so any userinfo in it must not
    survive to be displayed.
    """
    parsed = urlsplit(control)
    if not parsed.hostname:
        return control
    netloc = parsed.hostname if parsed.port is None else f"{parsed.hostname}:{parsed.port}"
    return parsed._replace(netloc=netloc).geturl()


def _pretty(payload: Any, *, limit: int) -> tuple[str, bool]:
    """Render a JSON document for display, truncating an oversized one.

    A configuration can be arbitrarily large, and embedding megabytes of it in a
    page helps nobody. Returns the text and whether it was truncated.
    """
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    if len(text) <= limit:
        return text, False
    return text[:limit], True


@bp.get("/")
def dashboard() -> str:
    """Show runtime status, what needs attention, and certificates expiring."""
    settings = get_settings()
    with get_client() as client:
        status = client.get_status()
        certificates = client.get_certificates()
        running = client.get_config()
        server_version = client.server_version

    expiring = []
    for name, bundle in sorted(certificates.items()):
        leaf = bundle.leaf
        if leaf is None:
            continue
        days = leaf.validity.days_remaining()
        if days is not None and days <= settings.cert_expiry_warning_days:
            expiring.append((name, leaf, days))

    newest, newest_document = newest_snapshot()
    restarted = notices.pop("restarted")
    restarts = get_restart_log().read()
    deploys = last_deploys()
    return render_template(
        "dashboard.html",
        restarts=restarts,
        # Shown wherever something here can restart, and wherever something
        # else (the hooks service, say) has: the state is shared.
        show_restarts=settings.enable_writes or settings.enable_hooks or bool(restarts),
        deploys=deploys,
        show_deploys=bool(deploys) or (settings.enable_hooks and get_hooks().deploys),
        status=status,
        certificate_count=len(certificates),
        expiring=expiring,
        warning_days=settings.cert_expiry_warning_days,
        restarted=restarted["name"] if restarted else None,
        alarm=config_alarm(running, newest_document, ratio=settings.shrink_alarm_ratio),
        newest=newest,
        missing=missing_modules(running, status.modules),
        server_version=server_version,
        spec_version=SPEC_VERSION,
        control_is_tcp=settings.control_is_tcp,
        csrf_token=issue_token() if settings.enable_writes else None,
    )


@bp.get("/config")
@bp.get("/config/<path:subpath>")
def config(subpath: str = "") -> str:
    """Browse the configuration tree."""
    segments = split_config_path(subpath)
    with get_client() as client:
        payload = client.get_json(to_api_path(segments))

    children: list[str] = sorted(payload) if isinstance(payload, dict) else []

    # A change leaves a notice naming the snapshot taken just before it, so the
    # way back is one click rather than a trip to the snapshots page. It comes
    # from the session, never the URL: a crafted link must not be able to offer
    # "Undo" for an arbitrary old snapshot.
    undo = None
    settings = get_settings()
    notice = notices.pop("applied", path=join_config_path(segments))
    if notice and notice.get("undo"):
        try:
            undo = get_snapshots().get(notice["undo"])
        except SnapshotError:
            undo = None
    shown = redact(segments, payload)
    document, truncated = _pretty(shown, limit=settings.max_render_chars)
    is_application = len(segments) == 2 and segments[0] == "applications"
    return render_template(
        "config.html",
        last_restart=get_restart_log().read().get(segments[1]) if is_application else None,
        last_deploy=last_deploys().get(segments[1]) if is_application else None,
        segments=segments,
        crumbs=breadcrumbs(segments),
        children=children,
        document=document,
        truncated=truncated,
        hidden=shown != payload,
        info=describe(segments, payload),
        spec_version=SPEC_VERSION,
        undo=undo,
        outcome=notice.get("outcome") if notice else None,
        csrf_token=issue_token() if settings.enable_writes else None,
    )


@bp.get("/references")
def references() -> str:
    """Show what the configuration points at, and whether it is there."""
    with get_client() as client:
        config = client.get_config()
        certificates = set(client.get_certificates())

    return render_template("references.html", report=analyse(config, certificates))


@bp.get("/healthz")
def healthz() -> tuple[str, int, dict[str, str]]:
    """Liveness probe for a reverse proxy.

    Deliberately does not touch the control socket: a unitd outage should be
    visible on the pages, not remove this interface from the proxy's pool.
    """
    return "ok\n", 200, {"Content-Type": "text/plain; charset=utf-8"}


@bp.get("/certificates")
def certificates() -> str:
    """List stored certificate bundles with their expiry."""
    settings = get_settings()
    with get_client() as client:
        bundles = client.get_certificates()

    rows = [
        (name, bundle, bundle.leaf.validity.days_remaining() if bundle.leaf else None)
        for name, bundle in sorted(bundles.items())
    ]
    stored = notices.pop("stored")
    return render_template(
        "certificates.html",
        rows=rows,
        warning_days=settings.cert_expiry_warning_days,
        stored=stored["name"] if stored else None,
    )


@bp.app_errorhandler(413)
def _too_large(error: object) -> tuple[str, int]:
    """Render a 413 when a request body exceeds the configured limit."""
    limit = get_settings().max_upload_bytes
    return (
        render_template(
            "error.html",
            title="That is too large",
            detail=f"Request bodies are limited to {limit} bytes.",
            hint="A certificate bundle is normally a few kilobytes.",
        ),
        413,
    )


@bp.app_errorhandler(SnapshotNotFoundError)
def _snapshot_missing(error: SnapshotNotFoundError) -> tuple[str, int]:
    """Render a 404 for a snapshot that does not exist."""
    return render_template("error.html", title="No such snapshot", detail=str(error)), 404


@bp.app_errorhandler(SnapshotError)
def _snapshot_failed(error: SnapshotError) -> tuple[str, int]:
    """Render a 500 when the snapshot store itself could not be read or written.

    Distinct from the 404 above: a disk-full or permission failure here means
    a change may have gone unrecorded, which is a server problem, not a
    request for something that was never there.
    """
    return render_template("error.html", title="Snapshot storage failed", detail=str(error)), 500


@bp.app_errorhandler(NotAuthenticatedError)
def _not_authenticated(error: NotAuthenticatedError) -> tuple[str, int]:
    """Render a 401 when the proxy asserted no identity."""
    return render_template("error.html", title="Not authenticated", detail=str(error)), 401


@bp.app_errorhandler(NotAuthorizedError)
def _not_authorized(error: NotAuthorizedError) -> tuple[str, int]:
    """Render a 403 for an identity that is not on the allow-list."""
    return render_template("error.html", title="Not allowed", detail=str(error)), 403


@bp.app_errorhandler(InvalidPathError)
def _invalid_path(error: InvalidPathError) -> tuple[str, int]:
    """Render a 400 for an unaddressable configuration path."""
    return render_template("error.html", title="Invalid path", detail=str(error)), 400


@bp.app_errorhandler(UnitOutcomeUnknownError)
def _outcome_unknown(error: UnitOutcomeUnknownError) -> tuple[str, int]:
    """Render a 504 when a change was sent and no answer came back."""
    return (
        render_template(
            "error.html",
            title="No answer from FreeUnit",
            detail=str(error),
            hint=(
                "Do not simply retry. Look at the running configuration first, and "
                "compare it with the newest snapshot, which was taken before this change."
            ),
        ),
        504,
    )


@bp.app_errorhandler(UnitConnectionError)
def _unreachable(error: UnitConnectionError) -> tuple[str, int]:
    """Render a 502 when the control socket cannot be reached."""
    settings = get_settings()
    where = _without_userinfo(settings.control)
    if settings.control_is_tcp:
        hint = (
            f"Checked {where}. Confirm unitd is running and listening there. Note that a "
            "TCP control endpoint checks nobody's credentials; a UNIX socket is safer."
        )
    else:
        hint = (
            f"Checked {where}. Confirm unitd is running and that this process may use "
            "the socket: since 1.36.0 unitd accepts only root and its own user there, "
            "and since 1.37.0 also the user and group named by --control-user and "
            "--control-group."
        )
    return (
        render_template(
            "error.html", title="FreeUnit is unreachable", detail=str(error), hint=hint
        ),
        502,
    )


@bp.app_errorhandler(UnitAPIError)
def _api_error(error: UnitAPIError) -> tuple[str, int]:
    """Render an error page for a rejected control API request.

    unitd already answered - reaching it is UnitConnectionError, handled
    separately - so this is not a gateway failure. Its own status is relayed
    as-is for the ordinary 4xx rejections (a bad document, an unknown path),
    and only collapsed to 502 for a 5xx from unitd itself, which is a real
    upstream problem this process did not cause.
    """
    status = error.status_code if 400 <= error.status_code < 500 else 502
    return (
        render_template(
            "error.html",
            title="The control API rejected the request",
            detail=error.detail,
            location=error.location,
            suggestion=error.suggestion,
        ),
        status,
    )


@bp.app_errorhandler(UnitError)
def _unit_error(error: UnitError) -> tuple[str, int]:
    """Render a generic control API failure."""
    return render_template("error.html", title="Control API error", detail=str(error)), 502
