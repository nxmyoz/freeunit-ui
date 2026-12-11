"""Exceptions raised when talking to the FreeUnit control API."""

from __future__ import annotations

from typing import Any


class UnitError(Exception):
    """Base class for every failure originating from the control API."""


class UnitConnectionError(UnitError):
    """The control socket could not be reached.

    This is usually a wrong socket path, missing permissions on the socket, or
    unitd not running. Since 1.36.0 unitd also rejects peers on a UNIX socket
    whose effective UID is neither root nor the user unitd runs as (or, since
    1.37.0, a member of ``--control-group``), which surfaces here as a refused
    connection rather than an HTTP error.
    """


class UnitOutcomeUnknownError(UnitConnectionError):
    """A mutating request was sent, but no answer arrived.

    unitd may or may not have applied it: a timeout after the request left is
    not a refusal. Reported apart from "unreachable" so the operator checks the
    running configuration instead of assuming nothing happened and retrying.
    """


class UnitAPIError(UnitError):
    """The control API rejected a request.

    Attributes:
        status_code: HTTP status returned by unitd.
        detail: The human readable error message from the API.
        location: RFC 6901 JSON Pointer to the offending configuration member,
            available since FreeUnit 1.36.1. An empty string means the document
            root; ``None`` means the server did not report a location.
        suggestion: Intended member name when the API recognises a close typo,
            available since FreeUnit 1.36.1.
    """

    #: unitd's answer when a configuration was applied but could not be written
    #: to disk (FreeUnit 1.37.0 and newer). It is running; a restart reverts it.
    STORE_FAILED = "Failed to store the configuration."

    def __init__(
        self,
        status_code: int,
        detail: str,
        *,
        location: str | None = None,
        suggestion: str | None = None,
        title: str | None = None,
    ) -> None:
        """Initialise the error from a decoded API error response."""
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.location = location
        self.suggestion = suggestion
        self.title = title

    @classmethod
    def from_payload(cls, status_code: int, payload: Any) -> UnitAPIError:
        """Build an error from a decoded JSON error body.

        Unit reports failures as ``{"error": "...", "detail": "..."}`` and, since
        1.36.1, may add ``{"location": {"path": "/a/b"}, "suggestion": "..."}``.
        Anything unrecognised degrades to a generic message rather than raising.
        """
        if not isinstance(payload, dict):
            return cls(status_code, f"Unexpected error response: {payload!r}")

        title = payload.get("error")
        detail = payload.get("detail") or title or "Unknown error"
        location = payload.get("location")
        path = location.get("path") if isinstance(location, dict) else None
        suggestion = payload.get("suggestion")
        return cls(
            status_code,
            str(detail),
            location=path if isinstance(path, str) else None,
            suggestion=suggestion if isinstance(suggestion, str) else None,
            title=title if isinstance(title, str) else None,
        )

    @property
    def not_persisted(self) -> bool:
        """Whether unitd applied the change but failed to store it.

        Since 1.37.0 a 500 with this message means the new configuration is
        running but not on disk, so it is not a rejection: treating it as one
        would tell the operator nothing changed when the opposite is true.
        """
        if self.status_code != 500:
            return False
        return self.STORE_FAILED in self.detail or self.STORE_FAILED in (self.title or "")

    def __str__(self) -> str:
        """Render the error with its location and suggestion when present."""
        parts = [self.detail]
        if self.location is not None:
            parts.append(f"at {self.location or '/'}")
        if self.suggestion:
            parts.append(f"(did you mean {self.suggestion!r}?)")
        return " ".join(parts)
