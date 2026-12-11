"""An audit trail of every attempted change.

Snapshots say what the configuration was before a change, and are pruned. This
says who tried what, when, and how it ended - one JSON object per line on the
``freeunit_ui.audit`` logger, which goes to standard error unless the host
application configures it otherwise. Under FreeUnit that is the unit log; under
a WSGI server, its error log; either way somewhere this interface cannot
rewrite.

Documents are recorded by SHA-256, never by content: a configuration can hold
secrets, and a certificate upload holds a private key.
"""

from __future__ import annotations

import hashlib
import json
import logging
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
    logger.info(json.dumps(entry, ensure_ascii=False, sort_keys=True))
