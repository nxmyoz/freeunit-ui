"""Deploy hooks: ``POST /hooks/<hook>/restart/<application>`` with a bearer token.

For deploy pipelines that need to restart their application and must not be
able to do anything else. Registered only when ``enable_hooks`` is set, both on
the main interface (for a remote CI through nginx) and as the whole of the
hooks-only application (``freeunit_ui.hooks_wsgi``) for a local deploy socket.

A hook with ``deploy = true`` may also ask for a deploy, which this process
never carries out: ``POST /hooks/<hook>/deploy/<application>`` with
``{"ref": "refs/tags/v1.2.3"}`` writes a request into the spool for the root
deploy queue and answers ``202`` with its id; ``GET
/hooks/<hook>/deploy/<application>/<id>`` says what became of it. See
``deploys.py``. Authentication is the same; then ``403`` for a hook that may not
deploy, ``404`` for an application it does not name (unitd is not asked: the
queue knows what it can deploy), ``400`` for a body that is not a usable ref,
``429`` within ``min_interval`` of the application's last deploy request, and
``503`` when the spool cannot be written.

The token is the authentication. These routes carry no session, no cookie and
no CSRF token, and are exempt from the proxy-secret and identity gate - which
guards the interface for people, not this - while still needing a token that
matches the hook named in the URL. In order:

1. unknown hook or wrong token: 401, the same answer for both;
2. an application the hook does not name: 403;
3. an application unitd does not have: 404;
4. a restart of it, by anyone, within the hook's ``min_interval``: 429;
5. unitd refusing, unreachable or silent: 502;
6. restarted, then the hook's health check: 200, or 503 when it failed - so
   ``curl -f`` fails the deploy while the body says the restart happened.

Every call, refused or not, is an audit line; the token never is.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from flask import Blueprint, jsonify, request, url_for
from werkzeug.exceptions import HTTPException
from werkzeug.wrappers import Response

from freeunit_ui import audit
from freeunit_ui.deploys import (
    QUEUED,
    REQUEST_ID,
    DeployRecord,
    DeployRequest,
    InvalidRefError,
    SpoolUnavailableError,
    StatusUnreadableError,
    check_ref,
    new_request_id,
)
from freeunit_ui.extensions import (
    get_deploy_log,
    get_hooks,
    get_prober,
    get_restart_client,
    get_restart_log,
    get_spool,
)
from freeunit_ui.hooks import Hook
from freeunit_ui.restarts import (
    OUTCOME_UNKNOWN,
    RESTARTED,
    LastRestart,
    RestartLogError,
    StateFileError,
)
from freeunit_ui.unit import UnitRestartClient
from freeunit_ui.unit.errors import (
    UnitAPIError,
    UnitConnectionError,
    UnitError,
    UnitOutcomeUnknownError,
)

from .auth import HOOK_PATH_PREFIX, HOOKS_BLUEPRINT

bp = Blueprint(HOOKS_BLUEPRINT, __name__, url_prefix=HOOK_PATH_PREFIX.rstrip("/"))

#: Sent with every 401, so a client knows which scheme is expected.
_CHALLENGE = 'Bearer realm="freeunit-ui hooks"'

#: Audit actions of the deploy routes.
_DEPLOY = "deploy"
_DEPLOY_STATUS = "deploy-status"

#: Largest deploy request body: {"ref": ...} with a ref of at most 200 characters.
_MAX_DEPLOY_BODY = 1024


def bearer_token() -> str:
    """The token from ``Authorization: Bearer <token>``, or ``""``."""
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def _answer(status: int, body: dict[str, Any], headers: dict[str, str] | None = None) -> Response:
    response = jsonify(body)
    response.status_code = status
    response.headers.update(headers or {})
    return response


@dataclass(slots=True)
class _Attempt:
    """What came of claiming the restart slot and asking unitd."""

    #: Set when unitd was asked and may have restarted the application.
    entry: LastRestart | None = None
    failure: UnitError | None = None
    retry_after: int | None = None
    #: A restart state problem, for the audit line.
    note: str | None = None


def _claim_and_restart(client: UnitRestartClient, hook: Hook, application: str) -> _Attempt:
    """Check the rate limit and restart, under the restart state's lock.

    Holding the lock across both is what makes the limit hold for concurrent
    calls from different workers: the second waits, then sees the first's
    restart. A lock that cannot be taken stops the restart (fail closed); a
    state that cannot be written after it does not undo it, and is noted.
    """
    attempt = _Attempt()
    try:
        with get_restart_log().transaction() as entries:
            now = datetime.now(tz=UTC)
            last = entries.get(application)
            attempt.retry_after = last.blocks_for(hook.min_interval, now) if last else None
            if attempt.retry_after is not None:
                return attempt
            entry = LastRestart(at=now, via=f"hook:{hook.name}", outcome=RESTARTED)
            try:
                client.restart_application(application)
            except UnitOutcomeUnknownError as error:
                attempt.failure = error
                entry = replace(entry, outcome=OUTCOME_UNKNOWN)
            except UnitError as error:
                attempt.failure = error
                return attempt
            attempt.entry = entries[application] = entry
    except RestartLogError as error:
        attempt.note = str(error)
    return attempt


def _unitd_failed(hook: str, application: str, error: UnitError) -> Response:
    """Answer and audit a control API failure."""
    if isinstance(error, UnitAPIError) and error.status_code == 404:
        audit.record_hook(hook, application, "unknown application", authenticated=True)
        return _answer(404, {"error": f"FreeUnit has no application {application!r}."})
    if isinstance(error, UnitOutcomeUnknownError):
        outcome = OUTCOME_UNKNOWN
    elif isinstance(error, UnitConnectionError):
        outcome = "unreachable"
    else:
        outcome = "rejected"
    audit.record_hook(hook, application, outcome, authenticated=True, detail=str(error))
    # The caller gets a fixed sentence per outcome, never the exception text:
    # that can carry socket paths, OS errors or unitd's own messages. The
    # details are in the audit line.
    return _answer(502, {"error": _UNITD_FAILURE_TEXT[outcome], "outcome": outcome})


_UNITD_FAILURE_TEXT = {
    "unreachable": "FreeUnit's control API is unreachable; nothing was restarted.",
    OUTCOME_UNKNOWN: "The restart was sent but no answer arrived; whether it happened is unknown.",
    "rejected": "FreeUnit refused the restart; see the audit log.",
}


@bp.route("/<hook>/restart/<application>", methods=["POST"], provide_automatic_options=False)
def restart(hook: str, application: str) -> Response:
    """Restart ``application`` for the hook ``hook``, then check its health."""
    definition = get_hooks().authenticate(hook, bearer_token())
    if definition is None:
        audit.record_hook(hook, application, "unauthorized", authenticated=False)
        return _unauthorized()
    if not definition.may_restart(application):
        audit.record_hook(hook, application, "forbidden", authenticated=True)
        return _answer(403, {"error": f"Hook {hook!r} may not restart {application!r}."})

    try:
        with get_restart_client() as client:
            if not client.application_exists(application):
                audit.record_hook(hook, application, "unknown application", authenticated=True)
                return _answer(404, {"error": f"FreeUnit has no application {application!r}."})
            attempt = _claim_and_restart(client, definition, application)
    except UnitError as error:
        return _unitd_failed(hook, application, error)

    if attempt.retry_after is not None:
        audit.record_hook(hook, application, "rate limited", authenticated=True)
        return _answer(
            429,
            {
                "error": (
                    f"{application!r} was restarted less than {definition.min_interval} "
                    "seconds ago."
                ),
                "retry_after": attempt.retry_after,
            },
            {"Retry-After": str(attempt.retry_after)},
        )
    if attempt.failure is not None:
        return _unitd_failed(hook, application, attempt.failure)
    entry = attempt.entry
    if entry is None:
        # The lock could not be taken, so the rate limit could not be checked.
        audit.record_hook(
            hook, application, "state unavailable", authenticated=True, detail=attempt.note
        )
        return _answer(500, {"error": "The restart state is unavailable; nothing was restarted."})

    health = get_prober()(definition)
    note = attempt.note
    try:
        get_restart_log().settle(application, entry, health.status)
    except RestartLogError as error:
        note = str(error)
    audit.record_hook(
        hook, application, RESTARTED, authenticated=True, health=health.status, detail=note
    )
    body = {
        "application": application,
        "hook": definition.name,
        "restarted_at": entry.at.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "health": health.to_json(),
    }
    return _answer(503 if health.status == "failed" else 200, body)


# --- deploy requests ----------------------------------------------------------------


def _unauthorized() -> Response:
    return _answer(401, {"error": "Unauthorized."}, {"WWW-Authenticate": _CHALLENGE})


def _deploy_hook(
    hook: str, application: str, action: str, request_id: str | None = None
) -> Hook | Response:
    """The hook, if its token is right and it may deploy ``application``; else the refusal."""
    definition = get_hooks().authenticate(hook, bearer_token())
    if definition is None:
        audit.record_hook(
            hook,
            application,
            "unauthorized",
            authenticated=False,
            action=action,
            request_id=request_id,
        )
        return _unauthorized()
    if not definition.deploy:
        audit.record_hook(
            hook, application, "forbidden", authenticated=True, action=action, request_id=request_id
        )
        return _answer(403, {"error": f"Hook {hook!r} may not request deploys."})
    if not definition.may_deploy(application):
        audit.record_hook(
            hook,
            application,
            "unknown application",
            authenticated=True,
            action=action,
            request_id=request_id,
        )
        return _answer(404, {"error": f"Hook {hook!r} has no application {application!r}."})
    return definition


#: Fixed answers for malformed deploy requests (the exact reason is audited).
_BAD_BODY_TEXT = 'The body must be a JSON object with exactly one member, "ref".'
_BODY_TOO_LARGE_TEXT = "The body is too large."
_BAD_REF_TEXT = (
    "ref must be a full git ref such as refs/tags/v1.2.3 or refs/heads/main, without "
    "'..', '//', a trailing '/' or '.', a component starting with '.', or '.lock'."
)


class _BadBodyError(ValueError):
    """A deploy request body that is not ``{"ref": "<ref>"}``."""

    def __init__(self, message: str, status: int = 400) -> None:
        """Say what is wrong, and with which status to answer."""
        super().__init__(message)
        self.status = status


def _body_ref() -> Any:
    """The ``ref`` member of the JSON body, unchecked.

    Raises:
        _BadBodyError: The body is too large, not a JSON object, or carries
            anything but ``ref``.
    """
    if (request.content_length or 0) > _MAX_DEPLOY_BODY:
        msg = f"The body is limited to {_MAX_DEPLOY_BODY} bytes."
        raise _BadBodyError(msg, 413)
    body = request.get_json(force=True, silent=True)
    if not isinstance(body, dict):
        msg = 'The body must be a JSON object: {"ref": "refs/tags/v1.2.3"}.'
        raise _BadBodyError(msg)
    if set(body) != {"ref"}:
        msg = "The body must carry 'ref' and nothing else."
        raise _BadBodyError(msg)
    return body["ref"]


@dataclass(slots=True)
class _Enqueued:
    """What came of claiming the deploy slot and writing the request."""

    #: Set when the request is in the spool.
    record: DeployRecord | None = None
    retry_after: int | None = None
    #: Why the spool could not take it.
    failure: str | None = None
    #: A deploy state problem, for the audit line.
    note: str | None = None


def _claim_and_enqueue(hook: Hook, application: str, ref: str) -> _Enqueued:
    """Check the rate limit and write the request, under the state file's lock.

    As for restarts: the limit holds across workers and services because the
    check and the record happen under one lock. A lock that cannot be taken
    writes nothing (fail closed); a state that cannot be stored after the
    request is in the spool does not take it back, and is noted.
    """
    result = _Enqueued()
    try:
        with get_deploy_log().transaction() as state:
            now = datetime.now(tz=UTC)
            last = state.last.get(application)
            result.retry_after = last.blocks_for(hook.min_interval, now) if last else None
            if result.retry_after is not None:
                return result
            spooled = DeployRequest(
                id=new_request_id(),
                app=application,
                ref=ref,
                hook=hook.name,
                requested_at=now,
                peer_uid=audit.peer_uid(),
            )
            try:
                get_spool().submit(spooled)
            except SpoolUnavailableError as error:
                result.failure = str(error)
                return result
            result.record = DeployRecord(
                id=spooled.id, app=application, ref=ref, hook=hook.name, at=now
            )
            state.accept(result.record)
    except StateFileError as error:
        result.note = str(error)
    return result


@bp.route("/<hook>/deploy/<application>", methods=["POST"], provide_automatic_options=False)
def deploy(hook: str, application: str) -> Response:
    """Ask the deploy queue to deploy ``application`` at the ref in the body."""
    definition = _deploy_hook(hook, application, _DEPLOY)
    if not isinstance(definition, Hook):
        return definition
    raw: Any = None
    try:
        raw = _body_ref()
        ref = check_ref(raw)
    except (_BadBodyError, InvalidRefError) as error:
        audit.record_hook(
            hook,
            application,
            "invalid request",
            authenticated=True,
            action=_DEPLOY,
            ref=raw if isinstance(raw, str) else None,
            detail=str(error),
        )
        if isinstance(error, _BadBodyError):
            status = error.status
            text = _BODY_TOO_LARGE_TEXT if status == 413 else _BAD_BODY_TEXT
        else:
            status, text = 400, _BAD_REF_TEXT
        return _answer(status, {"error": text})

    result = _claim_and_enqueue(definition, application, ref)
    if result.retry_after is not None:
        audit.record_hook(
            hook, application, "rate limited", authenticated=True, action=_DEPLOY, ref=ref
        )
        return _answer(
            429,
            {
                "error": (
                    f"A deploy of {application!r} was requested less than "
                    f"{definition.min_interval} seconds ago."
                ),
                "retry_after": result.retry_after,
            },
            {"Retry-After": str(result.retry_after)},
        )
    if result.failure is not None:
        audit.record_hook(
            hook,
            application,
            "spool unavailable",
            authenticated=True,
            action=_DEPLOY,
            ref=ref,
            detail=result.failure,
        )
        return _answer(503, {"error": "The deploy spool is unavailable; nothing was requested."})
    record = result.record
    if record is None:
        # The lock could not be taken, so the rate limit could not be checked.
        audit.record_hook(
            hook,
            application,
            "state unavailable",
            authenticated=True,
            action=_DEPLOY,
            ref=ref,
            detail=result.note,
        )
        return _answer(500, {"error": "The deploy state is unavailable; nothing was requested."})
    audit.record_hook(
        hook,
        application,
        "requested",
        authenticated=True,
        action=_DEPLOY,
        ref=ref,
        request_id=record.id,
        detail=result.note,
    )
    location = url_for(
        ".deploy_status", hook=definition.name, application=application, request_id=record.id
    )
    return _answer(202, {"id": record.id, "status": location})


@bp.route(
    "/<hook>/deploy/<application>/<request_id>",
    methods=["GET"],
    provide_automatic_options=False,
)
def deploy_status(hook: str, application: str, request_id: str) -> Response:
    """Say what became of a deploy request: the queue's status file, or ``queued``."""
    definition = _deploy_hook(hook, application, _DEPLOY_STATUS, request_id)
    if not isinstance(definition, Hook):
        return definition

    def refuse(outcome: str, status: int, message: str, detail: str | None = None) -> Response:
        audit.record_hook(
            hook,
            application,
            outcome,
            authenticated=True,
            action=_DEPLOY_STATUS,
            request_id=request_id,
            detail=detail,
        )
        return _answer(status, {"error": message})

    unknown = f"No deploy request {request_id!r} of {application!r} for this hook."
    if not REQUEST_ID.fullmatch(request_id):
        return refuse("unknown request", 404, unknown)
    try:
        found = get_spool().status(request_id)
    except SpoolUnavailableError as error:
        return refuse("spool unavailable", 503, "The deploy spool is unavailable.", str(error))
    except StatusUnreadableError as error:
        return refuse("status unreadable", 502, "The deploy status could not be read.", str(error))

    if found is not None:
        # A status naming another application is not this application's request.
        if found.app != application:
            return refuse("unknown request", 404, unknown)
        audit.record_hook(
            hook,
            application,
            found.state or "status without state",
            authenticated=True,
            action=_DEPLOY_STATUS,
            request_id=request_id,
        )
        return Response(found.raw, status=200, mimetype="application/json")

    record = get_deploy_log().accepted(definition.name, request_id)
    if record is None or record.app != application:
        return refuse("unknown request", 404, unknown)
    audit.record_hook(
        hook,
        application,
        QUEUED,
        authenticated=True,
        action=_DEPLOY_STATUS,
        ref=record.ref,
        request_id=request_id,
    )
    return _answer(200, {"id": record.id, "app": record.app, "ref": record.ref, "state": QUEUED})


# --- errors under /hooks/ ---------------------------------------------------------------


def _is_hook_request() -> bool:
    return request.path.startswith(HOOK_PATH_PREFIX)


@bp.app_errorhandler(405)
def _method_not_allowed(error: HTTPException) -> Response:
    """Answer a wrong method on a hook with JSON naming the right one."""
    if not _is_hook_request():
        return error.get_response()
    allowed = sorted(getattr(error, "valid_methods", None) or ["POST"])
    named = " or ".join(method for method in allowed if method != "HEAD")
    return _answer(405, {"error": f"Use {named}."}, {"Allow": ", ".join(allowed)})


@bp.app_errorhandler(404)
def _not_found(error: HTTPException) -> Response:
    """Answer an unknown path under the hooks prefix with JSON, as scripts expect."""
    if not _is_hook_request():
        return error.get_response()
    return _answer(404, {"error": "Not found."})
