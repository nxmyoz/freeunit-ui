"""Command line entry point.

This runs Flask's development server, which is single threaded and unhardened.
For anything beyond local use, serve the application through a real WSGI server
behind an authenticating reverse proxy; see docs/deployment.md.

It refuses to serve writes on anything but loopback: a TCP port is reachable by
every local user (and, off loopback, by the network), and the identity and
proxy-secret headers it trusts would then be set by whoever connects.
"""

from __future__ import annotations

import ipaddress
import sys

from .app import create_app
from .settings import Settings

_LOOPBACK_NAMES = frozenset({"localhost"})


def is_loopback(host: str) -> bool:
    """Whether ``host`` binds to loopback only."""
    if host in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def main() -> None:
    """Run the interface on the configured address."""
    settings = Settings()
    if not is_loopback(settings.host):
        if settings.enable_writes:
            print(
                f"Refusing to serve writes on {settings.host} with the development server. "
                "Run freeunit_ui.wsgi:application under a WSGI server on a UNIX socket "
                "behind the authenticating proxy instead (docs/deployment.md).",
                file=sys.stderr,
            )
            raise SystemExit(2)
        print(
            f"warning: serving on {settings.host}, which is not loopback. This interface "
            "authenticates nobody itself.",
            file=sys.stderr,
        )
    print(
        "warning: this is Flask's development server, meant for a local look around. "
        "See docs/deployment.md for a real deployment.",
        file=sys.stderr,
    )
    app = create_app(settings)
    app.run(host=settings.host, port=settings.port)


if __name__ == "__main__":  # pragma: no cover
    main()
