"""Endpoints that change the FreeUnit configuration.

This blueprint is only registered when ``enable_writes`` is set. Leave it unset
and Flask never learns these URLs exist, so a request against one falls through
to the normal 404 instead of hitting a handler that has to decide whether to
allow it.

Every change follows the same sequence, and the order matters:

1. verify the CSRF token,
2. check the document, and check the server: if unitd is running a configuration
   it fell back to, writing would replace the saved one on disk, so the operator
   is asked first,
3. re-read the subtree and compare it with the baseline the form was built from,
   because the control API offers no ``ETag`` and two operators would otherwise
   silently overwrite each other,
4. snapshot the whole configuration, because the API has no undo,
5. apply, and surface the API's own validation error in the form if it refuses,
6. record the outcome against the snapshot and in the audit log.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from flask import Blueprint, redirect, render_template, request, url_for
from werkzeug.wrappers import Response

from freeunit_ui import audit
from freeunit_ui.diff import Change, compare
from freeunit_ui.extensions import (
    get_client,
    get_restart_log,
    get_snapshots,
    get_write_client,
)
from freeunit_ui.pointers import to_segments
from freeunit_ui.redact import redact
from freeunit_ui.references import analyse
from freeunit_ui.restarts import OUTCOME_UNKNOWN, RESTARTED, LastRestart, RestartLogError
from freeunit_ui.schema import SPEC_VERSION, describe
from freeunit_ui.schema import scaffolds as scaffold_catalogue
from freeunit_ui.schema.validation import Finding
from freeunit_ui.schema.validation import check as check_document
from freeunit_ui.snapshots import SnapshotError
from freeunit_ui.unit.errors import UnitAPIError, UnitConnectionError, UnitOutcomeUnknownError

from . import notices
from .auth import current_identity
from .csrf import FIELD_NAME, CsrfError, issue_token, validate
from .forms import CoercionError
from .forms import build as build_form
from .forms import merge as merge_form
from .paths import breadcrumbs, join_config_path, split_config_path, to_api_path
from .views import running_alarm

bp = Blueprint("writes", __name__)

# Configuration members are named by the operator, so an action word must never
# appear as a segment inside a configuration path: an application called "edit"
# would otherwise be unreachable. Editing lives under its own /edit prefix, with
# the same URL serving the form and receiving the change, and snapshots sit at
# the top level rather than under /edit for the same reason.

#: Rerenders the form a change came from, with an error, as ``(body, status)``.
Rerender = Callable[[str, int], tuple[str, int]]

#: FreeUnit's own limit on a certificate bundle name, in bytes.
_MAX_BUNDLE_NAME = 255


class ConflictError(Exception):
    """The configuration changed between loading the form and submitting it."""


class DuplicateKeyError(ValueError):
    """A submitted JSON object names the same member twice."""


def baseline_digest(payload: Any) -> str:
    """Return a stable digest of a configuration subtree.

    Keys are sorted so that a document which is semantically unchanged does not
    read as a conflict merely because unitd serialised it differently.
    """
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """``object_pairs_hook`` refusing a member named twice.

    ``json.loads`` keeps the last of two equal keys without a word, so a
    pasted document could lose a member the operator can see in the editor.
    """
    found: dict[str, Any] = {}
    for key, value in pairs:
        if key in found:
            msg = f"{key!r} appears more than once in the same object"
            raise DuplicateKeyError(msg)
        found[key] = value
    return found


def parse_document(text: str) -> Any:
    """Parse submitted JSON, refusing duplicate member names.

    Raises:
        DuplicateKeyError: An object names a member twice.
        ValueError: The text is not JSON.
    """
    return json.loads(text, object_pairs_hook=_no_duplicates)


def _config_url(segments: list[str]) -> str:
    if not segments:
        return url_for("web.config")
    return url_for("web.config", subpath=join_config_path(segments))


def _read_or_absent(api_path: str) -> tuple[Any, bool]:
    """Return the value at ``api_path``, or ``(None, True)`` when it does not exist.

    A path that does not exist yet is how a new listener or application is
    created, so it is a normal case rather than an error.
    """
    try:
        with get_client() as client:
            return client.get_json(api_path), False
    except UnitAPIError as error:
        if error.status_code == 404:
            return None, True
        raise


def _alarm_findings() -> list[Finding]:
    """A finding when unitd seems to be running a configuration it fell back to."""
    with get_client() as reader:
        alarm = running_alarm(reader.get_config())
    if alarm is None:
        return []
    return [
        Finding(
            pointer="",
            kind="running_config",
            message=(
                f"{alarm.reason} Applying any change makes unitd store what it is running "
                "now over that file. Restore a snapshot, or put the saved file back, first."
            ),
        )
    ]


def _awaiting(findings: list[Finding]) -> bool:
    """Whether any finding should stop an apply until confirmed."""
    return any(f.needs_confirmation for f in findings)


def _should_stop(findings: list[Finding]) -> bool:
    """Whether to show the findings instead of applying."""
    confirmed = request.form.get("confirm") == "yes"
    return request.form.get("action") == "check" or (_awaiting(findings) and not confirmed)


def _finish(
    snapshot: str | None,
    outcome: str,
    action: str,
    target: str,
    document: Any,
    *,
    detail: str | None = None,
) -> None:
    """Record how a change ended, against its snapshot and in the audit log.

    The change has already happened (or been refused) by now, so a snapshot
    store that cannot record it must not turn into an error page claiming
    otherwise; the audit line still says what happened.
    """
    if snapshot is not None:
        try:
            get_snapshots().record_outcome(snapshot, outcome)
        except SnapshotError as exc:
            detail = f"{detail + '; ' if detail else ''}outcome not recorded: {exc}"
    audit.record(action, target, outcome, snapshot=snapshot, document=document, detail=detail)


def _render_form(
    segments: list[str],
    *,
    document: str,
    baseline: str,
    absent: bool = False,
    error: str | None = None,
    findings: list[Finding] | None = None,
    reason: str = "",
    alarm: list[Finding] | None = None,
) -> str:
    """Render the editing form in any of its states."""
    shown = findings or []
    return render_template(
        "edit.html",
        segments=segments,
        crumbs=breadcrumbs(segments),
        subpath=join_config_path(segments),
        document=document,
        baseline=baseline,
        csrf_token=issue_token(),
        absent=absent,
        error=error,
        findings=shown,
        awaiting_confirmation=_awaiting(shown),
        reason=reason,
        alarm=alarm or [],
        scaffolds=scaffold_catalogue.for_path(segments),
        info=describe(segments),
        spec_version=SPEC_VERSION,
    )


@bp.get("/edit/")
@bp.get("/edit/<path:subpath>")
def edit(subpath: str = "") -> str:
    """Show the editing form for a configuration subtree."""
    segments = split_config_path(subpath)
    payload, absent = _read_or_absent(to_api_path(segments))

    # A scaffold is a starting point for something that does not exist yet; a
    # crafted ?template= on a path that already holds a real object must not
    # be able to quietly swap the editor's contents out from under it.
    chosen = scaffold_catalogue.get(request.args.get("template", "")) if absent else None
    document = chosen.as_json() if chosen else json.dumps(payload, indent=2, ensure_ascii=False)

    return _render_form(
        segments,
        document="" if absent and not chosen else document,
        baseline=baseline_digest(payload),
        absent=absent,
        alarm=_alarm_findings(),
    )


@bp.post("/edit/")
@bp.post("/edit/<path:subpath>")
def apply(subpath: str = "") -> Response | str | tuple[str, int]:
    """Validate, snapshot and apply an edited subtree."""
    validate(request.form.get(FIELD_NAME))
    segments = split_config_path(subpath)
    api_path = to_api_path(segments)

    submitted = request.form.get("document", "")
    baseline = request.form.get("baseline", "")
    reason = request.form.get("reason", "")

    def rerender(error: str, status: int) -> tuple[str, int]:
        page = _render_form(
            segments, document=submitted, baseline=baseline, error=error, reason=reason
        )
        return page, status

    try:
        document = parse_document(submitted)
    except DuplicateKeyError as exc:
        return rerender(f"That JSON is ambiguous: {exc}. Keep one of them.", 400)
    except ValueError as exc:
        return rerender(f"That is not valid JSON: {exc}", 400)

    # Advisory only. The bundled specification is pinned to one release while
    # the server is not, so findings warn and ask rather than refuse: the
    # operator can always proceed, and unitd remains the authority.
    findings = check_document(segments, document) + _alarm_findings()
    if _should_stop(findings):
        return _render_form(
            segments, document=submitted, baseline=baseline, findings=findings, reason=reason
        )

    return _commit(segments, api_path, document, baseline, reason, rerender)


def _commit(
    segments: list[str],
    api_path: str,
    document: Any,
    baseline: str,
    reason: str,
    rerender: Rerender,
) -> Response | tuple[str, int]:
    """Snapshot, apply, verify and redirect. Shared by both editing modes.

    Held under the snapshot store's lock for its whole read-check-write
    sequence: without it, two operators could both read the same baseline,
    both pass the check below, and both write, the second overwriting the
    first with no trace beyond a snapshot that already contains it.
    """
    snapshots = get_snapshots()
    outcome: str | None = None
    with snapshots.lock():
        current, _ = _read_or_absent(api_path)
        if baseline_digest(current) != baseline:
            audit.record("put", api_path, "conflict", document=document)
            msg = (
                "The configuration changed while you were editing it. Reload the form "
                "to see the current value before applying your change."
            )
            raise ConflictError(msg)

        with get_client() as reader:
            snapshot = snapshots.save(
                reader.get_config(), author=current_identity(), reason=reason.strip() or None
            )

        try:
            with get_write_client() as writer:
                writer.put_json(api_path, document)
        except UnitOutcomeUnknownError:
            _finish(snapshot.name, "outcome unknown", "put", api_path, document)
            raise
        except UnitAPIError as error:
            if not error.not_persisted:
                _finish(snapshot.name, "rejected", "put", api_path, document, detail=str(error))
                status = error.status_code if 400 <= error.status_code < 500 else 502
                return rerender(f"FreeUnit refused this change: {error}", status)
            outcome = "not stored"

    if outcome is None:
        stored, _ = _read_or_absent(api_path)
        outcome = "applied" if baseline_digest(stored) == baseline_digest(document) else "differs"
    _finish(snapshot.name, outcome, "put", api_path, document)
    notices.push("applied", path=join_config_path(segments), undo=snapshot.name, outcome=outcome)
    return redirect(_config_url(segments))


@bp.get("/form/")
@bp.get("/form/<path:subpath>")
def form(subpath: str = "") -> str:
    """Show the structured editor for the members the specification describes."""
    segments = split_config_path(subpath)
    payload, absent = _read_or_absent(to_api_path(segments))
    return _render_structured(
        segments,
        payload,
        baseline=baseline_digest(payload),
        absent=absent,
        alarm=_alarm_findings(),
    )


def _render_structured(
    segments: list[str],
    payload: Any,
    *,
    baseline: str,
    absent: bool = False,
    error: str | None = None,
    findings: list[Finding] | None = None,
    reason: str = "",
    overrides: dict[str, str] | None = None,
    alarm: list[Finding] | None = None,
) -> str:
    """Render the structured editor in any of its states.

    ``baseline`` is the digest to carry forward, not necessarily one computed
    from ``payload``: once a submission has gone through check or hit a
    coercion error, redisplaying must keep the baseline the operator's edit
    started from, the same way ``_render_form`` does for the JSON editor.
    Recomputing it here from whatever is on screen would silently adopt a new
    baseline at every step, which defeats the conflict check entirely - it
    would compare a later state against itself rather than against the value
    the operator actually started editing.
    """
    model = build_form(segments, payload)
    shown = findings or []
    return render_template(
        "form.html",
        segments=segments,
        crumbs=breadcrumbs(segments),
        subpath=join_config_path(segments),
        model=model,
        overrides=overrides or {},
        baseline=baseline,
        csrf_token=issue_token(),
        absent=absent,
        error=error,
        findings=shown,
        awaiting_confirmation=_awaiting(shown),
        reason=reason,
        alarm=alarm or [],
        spec_version=SPEC_VERSION,
    )


@bp.post("/form/")
@bp.post("/form/<path:subpath>")
def form_apply(subpath: str = "") -> Response | str | tuple[str, int]:
    """Merge submitted fields into the stored document and apply."""
    validate(request.form.get(FIELD_NAME))
    segments = split_config_path(subpath)
    api_path = to_api_path(segments)
    baseline = request.form.get("baseline", "")
    reason = request.form.get("reason", "")
    submitted = {key: value for key, value in request.form.items() if key.startswith("member__")}

    payload, absent = _read_or_absent(api_path)
    model = build_form(segments, payload)
    # The template hides the form itself when there is nothing usable to
    # merge into, but that is a display choice, not enforcement - a
    # hand-crafted POST would otherwise still reach merge_form, which
    # defaults a non-dict document to {}, replacing an existing array or
    # scalar with an empty object.
    if payload is not None and not isinstance(payload, dict):
        return (
            render_template(
                "error.html",
                title="Not a structured document",
                detail="This path holds a value the guided editor cannot merge into.",
                hint="Use the JSON editor instead, which replaces the whole value "
                "rather than merging into it.",
            ),
            400,
        )
    if not model.usable:
        return (
            render_template(
                "error.html",
                title="Nothing here to edit",
                detail="The specification does not describe any manageable member at this path.",
                hint="Use the JSON editor instead.",
            ),
            400,
        )

    def rerender(error: str, status: int) -> tuple[str, int]:
        page = _render_structured(
            segments,
            payload,
            baseline=baseline,
            absent=absent,
            error=error,
            reason=reason,
            overrides=submitted,
        )
        return page, status

    try:
        document = merge_form(model, payload, submitted)
    except CoercionError as exc:
        return rerender(str(exc), 400)

    findings = check_document(segments, document) + _alarm_findings()
    if _should_stop(findings):
        return _render_structured(
            segments,
            document,
            baseline=baseline,
            absent=absent,
            findings=findings,
            reason=reason,
            overrides=submitted,
        )

    return _commit(segments, api_path, document, baseline, reason, rerender)


@bp.get("/snapshots")
def snapshots() -> str:
    """List stored configuration snapshots."""
    return render_template(
        "snapshots.html", snapshots=get_snapshots().list(), csrf_token=issue_token()
    )


def _note_restart(name: str, entry: LastRestart) -> str | None:
    """Record a restart where hooks and the overview see it.

    The restart has happened by now; a state that cannot be written must not
    turn into an error page claiming otherwise. Returns the problem, if any,
    for the audit line.
    """
    try:
        get_restart_log().record(name, entry)
    except RestartLogError as exc:
        return f"restart not recorded: {exc}"
    return None


@bp.post("/applications/<name>/restart")
def restart(name: str) -> Response:
    """Restart an application's processes.

    Not a configuration change, so no snapshot is taken and no baseline
    applies: nothing is stored and the running configuration is untouched.
    Unit exposes restart as a GET, which would make it triggerable from any
    page an operator visits, so it is reached here through a form with a token.

    Recorded as the application's last restart, which the overview shows and
    deploy hooks count towards their rate limit. No health check runs: that
    is defined per hook, and the operator is looking at the result anyway.
    """
    validate(request.form.get(FIELD_NAME))
    identity = current_identity()
    entry = LastRestart(
        at=datetime.now(tz=UTC),
        via=f"ui:{identity}" if identity else "ui",
        outcome=RESTARTED,
        health="skipped",
    )
    try:
        with get_write_client() as writer:
            writer.restart_application(name)
    except UnitOutcomeUnknownError:
        detail = _note_restart(name, replace(entry, outcome=OUTCOME_UNKNOWN))
        audit.record("restart", name, OUTCOME_UNKNOWN, detail=detail)
        raise
    except UnitAPIError as error:
        audit.record("restart", name, "rejected", detail=str(error))
        raise
    except UnitConnectionError as error:
        audit.record("restart", name, "unreachable", detail=str(error))
        raise
    audit.record("restart", name, RESTARTED, detail=_note_restart(name, entry))
    notices.push("restarted", name=name)
    return redirect(url_for("web.dashboard"))


def _bundle_name_problem(name: str) -> str:
    """Why FreeUnit would refuse ``name`` for a certificate bundle, or ``""``."""
    if not name:
        return "A bundle name is required."
    if "/" in name:
        return "A bundle name cannot contain a slash."
    if name.startswith("."):
        return "A bundle name cannot start with a dot."
    if len(name.encode("utf-8")) > _MAX_BUNDLE_NAME:
        return f"A bundle name cannot be longer than {_MAX_BUNDLE_NAME} bytes."
    return ""


@bp.get("/certificates/upload")
def certificate_form() -> str:
    """Show the form for storing a certificate bundle."""
    return render_template(
        "certificate.html", csrf_token=issue_token(), name=request.args.get("name", "")
    )


@bp.post("/certificates/upload")
def certificate_upload() -> Response | tuple[str, int]:
    """Store a certificate bundle under a chosen name.

    The bundle contains a private key, so it is never snapshotted and never
    echoed back into the form: a failed upload, or one that needs confirming,
    asks for the file again rather than redisplaying key material in a page
    that could be cached or shouldered.

    Replacing an existing bundle needs an explicit confirmation naming it.
    FreeUnit never returns a stored private key, so a replaced one cannot be
    put back from here; the confirmation shows what is about to be lost and
    which listeners use it.
    """
    validate(request.form.get(FIELD_NAME))
    name = request.form.get("name", "").strip()
    upload = request.files.get("bundle")
    pasted = request.form.get("pasted", "")
    bundle = upload.read() if upload and upload.filename else pasted.encode("utf-8")

    problem = _bundle_name_problem(name)
    if not problem and b"BEGIN" not in bundle:
        problem = "That does not look like PEM: no BEGIN marker was found."
    if problem:
        return render_template(
            "certificate.html", csrf_token=issue_token(), name=name, error=problem
        ), 400

    with get_client() as reader:
        existing = reader.get_certificates()
        if name in existing and request.form.get("replace") != name:
            users = [
                r.source
                for r in analyse(reader.get_config(), set(existing)).references
                if r.kind == "certificate" and r.target == name
            ]
            return render_template(
                "certificate.html",
                csrf_token=issue_token(),
                name=name,
                existing=existing[name],
                users=users,
            ), 409

    try:
        with get_write_client() as writer:
            writer.put_certificate(name, bundle)
    except UnitOutcomeUnknownError:
        audit.record("certificate", name, "outcome unknown", document=bundle)
        raise
    except UnitAPIError as error:
        audit.record("certificate", name, "rejected", document=bundle, detail=str(error))
        status = error.status_code if 400 <= error.status_code < 500 else 502
        return render_template(
            "certificate.html",
            csrf_token=issue_token(),
            name=name,
            error=f"FreeUnit refused this bundle: {error}",
        ), status
    audit.record("certificate", name, "replaced" if name in existing else "stored", document=bundle)
    notices.push("stored", name=name)
    return redirect(url_for("web.certificates"))


def _redacted(change: Change) -> Change:
    """Hide application environment values inside one reported change."""
    segments = to_segments(change.pointer)
    return Change(
        pointer=change.pointer,
        kind=change.kind,
        before=redact(segments, change.before),
        after=redact(segments, change.after),
    )


@bp.get("/snapshots/<name>/diff")
def diff(name: str) -> str:
    """Show what changed between a snapshot and the running configuration.

    ``against`` compares two snapshots instead, which is how a change made
    between two known points is isolated.
    """
    store = get_snapshots()
    snapshot = store.get(name)

    other = request.args.get("against", "")
    if other:
        comparison = store.get(other)
        later, later_label = comparison.load(), comparison.name
    else:
        with get_client() as reader:
            later = reader.get_config()
        later_label = "running configuration"

    return render_template(
        "diff.html",
        snapshot=snapshot,
        later_label=later_label,
        changes=[_redacted(change) for change in compare(snapshot.load(), later)],
        others=[s for s in store.list() if s.name != name],
    )


@bp.post("/snapshots/<name>/restore")
def restore(name: str) -> Response:
    """Restore a stored snapshot over the whole configuration.

    Deliberately has no baseline to conflict-check against - restoring is
    usually the response to a concurrent change going wrong, not a
    concurrent edit that ought to be refused. Still taken under the
    snapshot store's lock, so two restores in flight at once serialize
    rather than racing each other's read-snapshot-write sequence.
    """
    validate(request.form.get(FIELD_NAME))
    store = get_snapshots()
    document = store.get(name).load()
    target = f"snapshot {name}"

    with store.lock():
        # Snapshot the state we are about to replace, so restoring is itself undoable.
        with get_client() as reader:
            before = store.save(
                reader.get_config(),
                author=current_identity(),
                reason=f"before restoring snapshot {name}",
            )

        try:
            with get_write_client() as writer:
                writer.put_json("/config", document)
        except UnitOutcomeUnknownError:
            _finish(before.name, "outcome unknown", "restore", target, document)
            raise
        except UnitAPIError as error:
            if not error.not_persisted:
                _finish(before.name, "rejected", "restore", target, document, detail=str(error))
                raise
            outcome = "not stored"
        else:
            outcome = "applied"

    _finish(before.name, outcome, "restore", target, document)
    notices.push("applied", path="", undo=before.name, outcome=outcome)
    return redirect(url_for("web.config"))


@bp.app_errorhandler(CsrfError)
def _csrf_failed(error: CsrfError) -> tuple[str, int]:
    """Render a 400 for a missing or mismatched CSRF token."""
    return (
        render_template(
            "error.html",
            title="Request rejected",
            detail=str(error),
            hint="This protects against another site submitting changes on your behalf.",
        ),
        400,
    )


@bp.app_errorhandler(ConflictError)
def _conflict(error: ConflictError) -> tuple[str, int]:
    """Render a 409 when the configuration moved under the editor."""
    return render_template("error.html", title="Configuration changed", detail=str(error)), 409
