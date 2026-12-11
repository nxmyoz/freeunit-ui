"""One-shot notices carried from a change to the page it redirects to.

These used to travel in the query string (``?undo=<snapshot>``), which let any
link show "Applied. Undo" for an arbitrary old snapshot - one click then
replaced the whole configuration with it. A notice now lives in the signed
session, is set only by the view that made the change, and is consumed by the
first page that shows it.

Notices exist only with writes enabled: without a secret key there is no
session to carry them, and nothing that could have produced one.
"""

from __future__ import annotations

from typing import Any

from flask import session

_KEY = "notice"


def push(kind: str, **data: Any) -> None:
    """Leave a notice for the next page."""
    session[_KEY] = {"kind": kind, **data}


def pop(kind: str, **match: Any) -> dict[str, Any] | None:
    """Take the pending notice if it is of ``kind`` and matches ``match``.

    A notice for another page is left in place, so an intervening request for
    a stylesheet or a different page does not swallow it.
    """
    notice = session.get(_KEY)
    if not isinstance(notice, dict) or notice.get("kind") != kind:
        return None
    if any(notice.get(key) != value for key, value in match.items()):
        return None
    session.pop(_KEY, None)
    return notice
