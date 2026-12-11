"""Configuration paths in this interface's URLs.

A configuration member name is chosen by whoever writes the configuration and
may itself contain ``/`` - every ``unix:/run/...`` listener does. Splitting a
URL path on ``/`` would cut such a name in two, so each segment is escaped the
way RFC 6901 escapes a JSON Pointer token: ``~`` as ``~0``, ``/`` as ``~1``.
The URL path of a member is therefore its JSON Pointer without the leading
slash, which is also how the rest of the interface reports locations.

Segments arrive from the URL, so they are untrusted input: empty and relative
ones are refused before a control API path is built, and each is percent-encoded
as a single segment there (FreeUnit decodes ``%2F`` inside a segment).
"""

from __future__ import annotations

from urllib.parse import quote

from freeunit_ui.pointers import escape, unescape

#: Segments that would change which resource is addressed.
_REJECTED = frozenset({"", ".", ".."})


class InvalidPathError(ValueError):
    """A requested configuration path is not addressable."""


def split_config_path(subpath: str) -> list[str]:
    """Split a URL subpath into validated configuration segments.

    Args:
        subpath: The raw ``<path:subpath>`` captured from the URL, each segment
            escaped as in a JSON Pointer.

    Returns:
        The individual, unescaped segments; empty for the configuration root.

    Raises:
        InvalidPathError: If any segment is empty or relative.
    """
    trimmed = subpath.strip("/")
    if not trimmed:
        return []

    raw = trimmed.split("/")
    segments = [unescape(segment) for segment in raw]
    if any(segment in _REJECTED for segment in [*raw, *segments]):
        msg = f"Path contains an empty or relative segment: {subpath!r}"
        raise InvalidPathError(msg)
    return segments


def join_config_path(segments: list[str]) -> str:
    """Build the URL subpath for ``segments``: the inverse of ``split_config_path``."""
    return "/".join(escape(segment) for segment in segments)


def to_api_path(segments: list[str]) -> str:
    """Build the control API path addressing ``segments`` under ``/config``."""
    if not segments:
        return "/config"
    encoded = "/".join(quote(segment, safe="") for segment in segments)
    return f"/config/{encoded}"


def breadcrumbs(segments: list[str]) -> list[tuple[str, str]]:
    """Return ``(label, url_subpath)`` pairs for navigating back up the tree."""
    return [
        (segment, join_config_path(segments[: index + 1])) for index, segment in enumerate(segments)
    ]
