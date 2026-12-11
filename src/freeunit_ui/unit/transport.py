"""Construction of HTTP clients for the FreeUnit control socket.

The control API is reachable either over a UNIX domain socket (the default and
the only one with peer-credential checking) or over TCP. Both are plain HTTP
from the client's point of view, so the only thing that varies is the transport.

They are not equivalent for security. unitd checks the peer's credentials only
on a UNIX socket; a TCP control endpoint accepts every local process, so on a
host configured that way this interface guards nothing the host does not already
expose. Writes refuse TCP unless explicitly allowed (see ``settings``).

Proxy environment variables are ignored (``trust_env=False``): a stray
``HTTP_PROXY`` must never route configuration documents and certificate private
keys through a proxy.
"""

from __future__ import annotations

import httpx

# Hostname used for UNIX socket requests. It never leaves the process: httpx
# needs a syntactically valid URL, but the transport ignores the authority.
_UDS_HOST = "http://localhost"


def build_client(control: str, *, timeout: float = 10.0) -> httpx.Client:
    """Return an HTTP client bound to a control API endpoint.

    Args:
        control: Either an absolute filesystem path to a UNIX socket, or an
            ``http://host:port`` URL for a TCP control socket.
        timeout: Per-request timeout in seconds.

    Returns:
        A client whose base URL is set so callers use API paths like
        ``/config`` directly.

    Raises:
        ValueError: If ``control`` is neither an absolute path nor an http URL.
    """
    if control.startswith("/"):
        transport = httpx.HTTPTransport(uds=control)
        return httpx.Client(
            transport=transport, base_url=_UDS_HOST, timeout=timeout, trust_env=False
        )

    if control.startswith(("http://", "https://")):
        return httpx.Client(base_url=control.rstrip("/"), timeout=timeout, trust_env=False)

    msg = f"Control endpoint must be an absolute socket path or an http(s) URL, got {control!r}"
    raise ValueError(msg)
