"""Hiding application secrets on read-only pages.

An application's ``environment`` is where credentials usually end up: database
passwords, API tokens, signing keys - this interface's own included, if it is
configured the documented way. Browsing and diffing show every other value, so
they hide these, by position rather than by guessing at names.

The JSON editor still shows them: it is only there with writes enabled, an
operator who can write can read them back through the control API anyway, and a
redacted value written back would destroy the real one. Snapshots keep them too,
since a snapshot that cannot be restored is not one.
"""

from __future__ import annotations

from typing import Any

#: Shown in place of a hidden value.
HIDDEN = "<hidden>"

#: Bound on how deep a document is searched; configurations are shallow.
_MAX_DEPTH = 16


def _is_secret(path: list[str]) -> bool:
    """Whether ``path`` addresses one value of an application's environment."""
    return len(path) == 4 and path[0] == "applications" and path[2] == "environment"


def redact(segments: list[str], value: Any) -> Any:
    """Return ``value`` - the document at ``segments`` - with environment values hidden."""
    return _walk(list(segments), value, 0)


def _walk(path: list[str], value: Any, depth: int) -> Any:
    if _is_secret(path):
        return HIDDEN
    if depth >= _MAX_DEPTH or len(path) >= 4 or not isinstance(value, dict):
        return value
    return {key: _walk([*path, key], child, depth + 1) for key, child in value.items()}
