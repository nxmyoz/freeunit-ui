"""Command line entry point.

This runs Flask's development server, which is single threaded and unhardened.
For anything beyond local use, serve the application through a real WSGI server
behind an authenticating reverse proxy; see docs/deployment.md.

It refuses to serve writes on anything but loopback: a TCP port is reachable by
every local user (and, off loopback, by the network), and the identity and
proxy-secret headers it trusts would then be set by whoever connects.

``freeunit-ui hook-token [--hook NAME]`` creates a deploy hook token instead:
it prints the token once, and the ``token_sha256`` line for the hooks file. The
token itself is written nowhere.
"""

from __future__ import annotations

import argparse
import ipaddress
import secrets
import sys

from .app import create_app
from .hooks import HOOK_NAME, token_digest
from .settings import Settings

#: Bytes of randomness in a hook token: 256 bits, 43 URL-safe characters.
_TOKEN_BYTES = 32

_LOOPBACK_NAMES = frozenset({"localhost"})


def is_loopback(host: str) -> bool:
    """Whether ``host`` binds to loopback only."""
    if host in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _hook_name(value: str) -> str:
    if not HOOK_NAME.fullmatch(value):
        msg = "1-64 letters, digits, '.', '_' or '-', starting with a letter or digit"
        raise argparse.ArgumentTypeError(msg)
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="freeunit-ui",
        description=(
            "Without a command, run the development server on FREEUNIT_UI_HOST and "
            "FREEUNIT_UI_PORT. For a real deployment see docs/deployment.md."
        ),
    )
    commands = parser.add_subparsers(dest="command", metavar="command")
    token = commands.add_parser(
        "hook-token",
        help="create a deploy hook token and print its token_sha256 line",
        description=(
            "Print a fresh deploy hook token, once, and the token_sha256 line to put in "
            "the hooks file. The token is stored nowhere: hand it to the deploy job now."
        ),
    )
    token.add_argument("--hook", type=_hook_name, help="the hook it is for, e.g. shop-deploy")
    return parser


def hook_token(hook: str | None) -> None:
    """Print a new token and the line that admits it."""
    token = secrets.token_urlsafe(_TOKEN_BYTES)
    table = f"[hooks.{hook}]" if hook else "[hooks.NAME]"
    print(
        "# The token. Give it to the deploy job (a file only that account reads, or a\n"
        "# CI secret); it is not shown again and not stored anywhere:\n"
        f"{token}\n"
        "\n"
        f"# For the hooks file, under {table}:\n"
        f'token_sha256 = "{token_digest(token)}"'
    )


def main(argv: list[str] | None = None) -> None:
    """Run the interface on the configured address, or create a hook token."""
    args = _parser().parse_args(argv)
    if args.command == "hook-token":
        hook_token(args.hook)
        return
    serve()


def serve() -> None:
    """Run the development server on the configured address."""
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
