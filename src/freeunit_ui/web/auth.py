"""Identity taken from the authenticating reverse proxy.

This interface does not authenticate anyone. It sits behind a proxy that does,
and reads the identity that proxy asserts so it can be shown and recorded.

That makes the header a trusted input, which is only true when nothing but the
proxy can reach the application. A filesystem permission on the socket
directory is a weak way to guarantee that: FreeUnit creates UNIX listener
sockets 0666, so every process in the directory's group - on many hosts that
includes PHP-FPM pools running as the nginx user - could connect and assert any
identity it likes. So:

* with ``proxy_secret`` set, a request must carry it in ``proxy_secret_header``
  (compared in constant time) before its identity header is read at all;
* the identity header is not read unless it is explicitly configured, and
  enabling ``require_auth`` without naming a header is refused at startup;
* ``allowed_users`` narrows "anyone the proxy authenticated" to named operators.
"""

from __future__ import annotations

from hmac import compare_digest
from typing import TYPE_CHECKING

from flask import request

from freeunit_ui.extensions import SETTINGS_KEY, get_settings

if TYPE_CHECKING:
    from flask import Flask

#: Endpoints the proxy must reach before it can authenticate anyone.
_EXEMPT = frozenset({"web.healthz"})


class NotAuthenticatedError(Exception):
    """A request arrived without the identity the proxy was supposed to assert."""


class NotAuthorizedError(Exception):
    """An authenticated identity is not on the allow-list."""


def came_through_proxy() -> bool:
    """Whether the request carries the proxy secret, or no secret is configured."""
    settings = get_settings()
    if not settings.proxy_secret:
        return True
    presented = request.headers.get(settings.proxy_secret_header, "")
    # compare_digest refuses non-ASCII str; compare bytes so a stray character
    # is a mismatch rather than a 500.
    return compare_digest(presented.encode(), settings.proxy_secret.encode())


def current_identity() -> str | None:
    """Return the operator's identity, or ``None`` when not configured, absent or unproven."""
    settings = get_settings()
    if not settings.auth_header or not came_through_proxy():
        return None
    value = request.headers.get(settings.auth_header, "").strip()
    return value or None


def register_auth(app: Flask) -> None:
    """Refuse requests that did not come through the proxy, or name nobody allowed."""
    settings = app.config[SETTINGS_KEY]
    if not (settings.require_auth or settings.proxy_secret or settings.allowed_identities):
        return

    @app.before_request
    def _require_identity() -> None:
        # The liveness probe must answer for the proxy itself, which cannot
        # authenticate to a gate that exists to protect configuration.
        if request.endpoint in _EXEMPT:
            return
        if not came_through_proxy():
            msg = (
                f"This request did not carry the proxy secret in "
                f"{settings.proxy_secret_header}. Only the reverse proxy may talk to "
                "this interface."
            )
            raise NotAuthenticatedError(msg)
        identity = current_identity()
        if identity is None and settings.require_auth:
            msg = (
                f"No identity in {settings.auth_header}. This interface expects the "
                "reverse proxy in front of it to authenticate the request and assert "
                "who made it."
            )
            raise NotAuthenticatedError(msg)
        allowed = settings.allowed_identities
        if allowed and identity not in allowed:
            msg = f"{identity or 'This identity'} is not allowed to use this interface."
            raise NotAuthorizedError(msg)
