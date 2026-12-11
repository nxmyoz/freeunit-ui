"""Deploy hooks: ``POST /hooks/<hook>/restart/<application>`` with a bearer token.

For deploy pipelines that need to restart their application and must not be
able to do anything else. Registered only when ``enable_hooks`` is set, both on
the main interface (for a remote CI through nginx) and as the whole of the
hooks-only application (``freeunit_ui.hooks_wsgi``) for a local deploy socket.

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

from flask import Blueprint, jsonify, request
from werkzeug.exceptions import HTTPException
from werkzeug.wrappers import Response

from freeunit_ui import audit
from freeunit_ui.extensions import get_hooks, get_prober, get_restart_client, get_restart_log
from freeunit_ui.hooks import Hook
from freeunit_ui.restarts import OUTCOME_UNKNOWN, RESTARTED, LastRestart, RestartLogError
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
    return _answer(502, {"error": str(error), "outcome": outcome})


@bp.route("/<hook>/restart/<application>", methods=["POST"], provide_automatic_options=False)
def restart(hook: str, application: str) -> Response:
    """Restart ``application`` for the hook ``hook``, then check its health."""
    definition = get_hooks().authenticate(hook, bearer_token())
    if definition is None:
        audit.record_hook(hook, application, "unauthorized", authenticated=False)
        return _answer(401, {"error": "Unauthorized."}, {"WWW-Authenticate": _CHALLENGE})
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


def _is_hook_request() -> bool:
    return request.path.startswith(HOOK_PATH_PREFIX)


@bp.app_errorhandler(405)
def _method_not_allowed(error: HTTPException) -> Response:
    """Answer a GET (or anything but POST) on a hook with JSON naming the method."""
    if not _is_hook_request():
        return error.get_response()
    return _answer(405, {"error": "Use POST."}, {"Allow": "POST"})


@bp.app_errorhandler(404)
def _not_found(error: HTTPException) -> Response:
    """Answer an unknown path under the hooks prefix with JSON, as scripts expect."""
    if not _is_hook_request():
        return error.get_response()
    return _answer(404, {"error": "Not found."})
