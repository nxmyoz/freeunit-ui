"""An audit trail of every attempted change.

Snapshots say what the configuration was before a change, and are pruned. This
says who tried what, when, and how it ended - one JSON object per line on the
``freeunit_ui.audit`` logger, which goes to standard error unless the host
application configures it otherwise. Under FreeUnit that is the unit log; under
a WSGI server, its error log; either way somewhere this interface cannot
rewrite.

Documents are recorded by SHA-256, never by content: a configuration can hold
secrets, and a certificate upload holds a private key.

Deploy hook calls are recorded on the same logger, refused ones included, with
the hook, the application, the outcome and the health check - never the token,
nor its digest. Their ``who`` is the hook, never an identity header: the token
is what authenticated them, and a header on that path is the caller's claim.
Deploy requests (``action`` ``deploy``) and polls of their status
(``deploy-status``) add the ref and the request id.
"""

from __future__ import annotations

import hashlib
import json
import logging
import socket
import struct
import sys
from typing import Any

from flask import request

from .web.auth import current_identity

LOGGER_NAME = "freeunit_ui.audit"

logger = logging.getLogger(LOGGER_NAME)


def configure() -> None:
    """Send audit records to standard error unless something else already handles them."""
    if logger.handlers:
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s freeunit-ui audit %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)


def digest(document: Any) -> str:
    """SHA-256 of a document, canonicalised so equal documents hash alike."""
    if isinstance(document, bytes):
        return hashlib.sha256(document).hexdigest()
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def record(
    action: str,
    target: str,
    outcome: str,
    *,
    snapshot: str | None = None,
    document: Any = None,
    detail: str | None = None,
) -> None:
    """Log one write attempt.

    Args:
        action: What was attempted, e.g. ``put``, ``restore``, ``certificate``.
        target: The control API path or name it was aimed at.
        outcome: How it ended, e.g. ``applied``, ``rejected``, ``conflict``.
        snapshot: The snapshot taken before it, if any.
        document: The document sent, recorded only as a digest.
        detail: unitd's own message, for a rejection.
    """
    entry: dict[str, Any] = {
        "who": current_identity(),
        "remote": request.remote_addr,
        "action": action,
        "target": target,
        "outcome": outcome,
    }
    if snapshot is not None:
        entry["snapshot"] = snapshot
    if document is not None:
        entry["sha256"] = digest(document)
    if detail:
        entry["detail"] = detail
    _emit(entry)


#: Longest caller-chosen string (a hook or application name from the URL, a ref
#: or request id) kept in a line, so a refused request cannot fill the log.
_MAX_NAME = 128


def _bounded(value: str) -> str:
    return value if len(value) <= _MAX_NAME else value[:_MAX_NAME] + "..."


def peer_uid() -> int | None:
    """The local user on the other end of a UNIX socket connection, when known.

    gunicorn hands the connection to the application as ``gunicorn.socket``;
    on a UNIX socket the kernel says who connected, which no header can fake.
    Through nginx this is nginx's user; on the hooks socket it is the deploy
    account. ``None`` elsewhere (TCP, other servers, the test client).
    """
    conn = request.environ.get("gunicorn.socket")
    option = getattr(socket, "SO_PEERCRED", None)
    if not isinstance(conn, socket.socket) or option is None or conn.family != socket.AF_UNIX:
        return None
    try:
        raw = conn.getsockopt(socket.SOL_SOCKET, option, struct.calcsize("3i"))
    except OSError:
        return None
    _pid, uid, _gid = struct.unpack("3i", raw)
    return int(uid)


def record_hook(
    hook: str,
    application: str,
    outcome: str,
    *,
    authenticated: bool,
    action: str = "restart",
    health: str | None = None,
    detail: str | None = None,
    ref: str | None = None,
    request_id: str | None = None,
) -> None:
    """Log one deploy hook call, whatever became of it.

    Args:
        hook: The hook named in the URL; for a refused call, as the caller gave it.
        application: The application named in the URL.
        outcome: ``restarted``, ``requested``, ``queued``, ``unauthorized``,
            ``forbidden``, ``rate limited``...
        authenticated: Whether the token matched; only then is the hook ``who``.
        action: ``restart``, ``deploy`` or ``deploy-status``.
        health: ``ok``, ``failed`` or ``skipped``, once a restart happened.
        detail: unitd's own message, or the reason a request was refused.
        ref: The git ref a deploy request asked for, as the caller sent it.
        request_id: The deploy request created or asked about.
    """
    entry: dict[str, Any] = {
        "who": f"hook:{hook}" if authenticated else None,
        "remote": request.remote_addr,
        "action": action,
        "via": "hook",
        "hook": _bounded(hook),
        "target": _bounded(application),
        "outcome": _bounded(outcome),
    }
    uid = peer_uid()
    if uid is not None:
        entry["peer_uid"] = uid
    if health is not None:
        entry["health"] = health
    if ref is not None:
        entry["ref"] = _bounded(ref)
    if request_id is not None:
        entry["id"] = _bounded(request_id)
    if detail:
        entry["detail"] = detail
    _emit(entry)


def _emit(entry: dict[str, Any]) -> None:
    logger.info(json.dumps(entry, ensure_ascii=False, sort_keys=True))
