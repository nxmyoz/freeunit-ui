"""Deploy hook definitions: who may restart, or ask to deploy, which application.

A hook is a name, the applications it may restart, and the SHA-256 of a bearer
token. They are read once, at start, from a TOML file that root owns::

    [hooks.shop-deploy]
    applications = ["shop"]          # required, non-empty
    token_sha256 = "<64 hex digits>" # required: sha256 of the token
    min_interval = 30                # seconds between restarts (and deploy requests) of one app
    deploy = true                    # may also request deploys of these applications
    health_url = "http://127.0.0.1:8004/healthz"  # optional
    health_host = "shop.example.org"              # optional Host header for the probe
    health_timeout = 20              # seconds the probe keeps trying

An application on a UNIX socket is checked through that socket instead::

    health_url = "http://localhost/healthz"       # host must be localhost: no port, no https
    health_socket = "/run/freeunit/apps/shop.sock"  # absolute; need not exist yet

Only the digest is stored, so the file reveals nothing a caller could present.
Anything the parser does not understand - an unknown key, a wrong type, a
malformed digest - stops the interface from starting: a typo in a file that
grants access must not quietly grant something else.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import stat
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .settings import ConfigurationError

#: Hook names appear in URLs and log lines, so they are kept to a plain alphabet.
HOOK_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")

_HEX_DIGEST = re.compile(r"[0-9a-fA-F]{64}")

#: The digest of an empty token: a request without any Authorization header
#: presents exactly this, so a hook configured with it would be open to all.
_EMPTY_DIGEST = hashlib.sha256(b"").hexdigest()

DEFAULT_MIN_INTERVAL = 30
DEFAULT_HEALTH_TIMEOUT = 20.0
#: Upper bounds keep a request inside a WSGI worker's timeout (see deployment.md).
MAX_HEALTH_TIMEOUT = 60.0
MAX_MIN_INTERVAL = 86_400
#: Longest application name a deploy hook may name, so that a deploy request
#: always fits the spool's size limit (see deploys.py).
MAX_DEPLOY_APPLICATION = 255

_KNOWN_KEYS = frozenset(
    {
        "applications",
        "token_sha256",
        "min_interval",
        "health_url",
        "health_host",
        "health_socket",
        "health_timeout",
        "deploy",
    }
)


class HooksFileError(ConfigurationError):
    """The hooks file is missing, unsafe, or does not say what it must."""


@dataclass(frozen=True, slots=True)
class Hook:
    """One hook: the applications it may restart, and how."""

    name: str
    applications: frozenset[str]
    token_sha256: str
    min_interval: int = DEFAULT_MIN_INTERVAL
    health_url: str | None = None
    health_host: str | None = None
    health_timeout: float = DEFAULT_HEALTH_TIMEOUT
    #: UNIX socket the probe connects to instead of ``health_url``'s host.
    health_socket: str | None = None
    #: Whether this hook may also request deploys of its applications.
    deploy: bool = False

    def may_restart(self, application: str) -> bool:
        """Whether this hook names ``application``."""
        return application in self.applications

    def may_deploy(self, application: str) -> bool:
        """Whether this hook may request a deploy of ``application``."""
        return self.deploy and application in self.applications


def token_digest(token: str) -> str:
    """SHA-256 of a token, as the hooks file records it."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class HookSet:
    """The hooks an installation defines, and the one check that matters."""

    def __init__(self, hooks: Mapping[str, Hook]) -> None:
        """Hold ``hooks``, keyed by name."""
        self._hooks = dict(hooks)
        # Compared against when the named hook does not exist, so that an
        # unknown hook costs the same as a wrong token and answers the same.
        self._decoy = hashlib.sha256(secrets.token_bytes(32)).hexdigest()

    def __len__(self) -> int:
        """Number of hooks defined."""
        return len(self._hooks)

    def __contains__(self, name: object) -> bool:
        """Whether a hook of that name exists."""
        return name in self._hooks

    @property
    def deploys(self) -> bool:
        """Whether any hook may request deploys."""
        return any(hook.deploy for hook in self._hooks.values())

    def authenticate(self, name: str, token: str) -> Hook | None:
        """Return the hook if ``token`` is its token, else ``None``.

        The digest is computed and compared in constant time whether or not the
        hook exists, so neither the answer nor its timing says which of the
        two was wrong.
        """
        hook = self._hooks.get(name)
        expected = hook.token_sha256 if hook is not None else self._decoy
        matches = hmac.compare_digest(token_digest(token), expected)
        return hook if matches and hook is not None else None


def _fail(path: Path, where: str, problem: str) -> HooksFileError:
    return HooksFileError(f"{path}: {where}: {problem}")


def _read(path: Path) -> dict[str, Any]:
    """Read and decode the file, refusing one that others could have rewritten."""
    try:
        info = path.stat()
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"Cannot read FREEUNIT_UI_HOOKS_FILE {path}: {exc}"
        raise HooksFileError(msg) from exc
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        msg = (
            f"FREEUNIT_UI_HOOKS_FILE {path} is writable by group or others "
            f"(mode {stat.S_IMODE(info.st_mode):04o}). It decides who may restart "
            "what, so only root may change it: chown root and chmod 0640."
        )
        raise HooksFileError(msg)
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        msg = f"FREEUNIT_UI_HOOKS_FILE {path} is not valid TOML: {exc}"
        raise HooksFileError(msg) from exc


def _applications(path: Path, where: str, value: Any) -> frozenset[str]:
    if value is None:
        raise _fail(path, where, "'applications' is required: the applications it may restart")
    if not isinstance(value, list) or not value:
        raise _fail(path, where, "'applications' must be a non-empty list of names")
    names: set[str] = set()
    for item in value:
        if not isinstance(item, str) or item.strip() != item or item in {"", ".", ".."}:
            raise _fail(path, where, f"{item!r} in 'applications' is not an application name")
        if "/" in item:
            raise _fail(path, where, f"{item!r} contains '/', which a hook URL cannot address")
        names.add(item)
    return frozenset(names)


def _digest(path: Path, where: str, value: Any) -> str:
    if value is None:
        raise _fail(
            path, where, "'token_sha256' is required; create one with freeunit-ui hook-token"
        )
    if not isinstance(value, str) or not _HEX_DIGEST.fullmatch(value):
        raise _fail(path, where, "'token_sha256' must be 64 hexadecimal digits (a SHA-256)")
    digest = value.lower()
    if digest == _EMPTY_DIGEST:
        raise _fail(
            path, where, "'token_sha256' is the digest of an empty token, which anyone can send"
        )
    return digest


def _integer(path: Path, where: str, key: str, value: Any, default: int, high: int) -> int:
    if value is None:
        return default
    # bool is an int subclass; "min_interval = true" is a mistake, not a 1.
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= high:
        raise _fail(path, where, f"'{key}' must be a whole number of seconds from 0 to {high}")
    return value


def _seconds(path: Path, where: str, key: str, value: Any, default: float, high: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 < value <= high:
        raise _fail(path, where, f"'{key}' must be a number of seconds above 0, at most {high:g}")
    return float(value)


def _flag(path: Path, where: str, key: str, value: Any) -> bool:
    if value is None:
        return False
    if not isinstance(value, bool):
        raise _fail(path, where, f"'{key}' must be true or false")
    return value


def _deployable(path: Path, where: str, applications: frozenset[str]) -> None:
    """Refuse an application name too long for a deploy request to carry."""
    for name in sorted(applications):
        if len(name) > MAX_DEPLOY_APPLICATION:
            raise _fail(
                path,
                where,
                f"with 'deploy', application names are at most {MAX_DEPLOY_APPLICATION} "
                f"characters; {name[:20]!r}... is {len(name)}",
            )


def _health_url(path: Path, where: str, value: Any) -> str | None:
    if value is None:
        return None
    parts = urlsplit(value) if isinstance(value, str) else None
    if parts is None or parts.scheme not in {"http", "https"} or not parts.hostname:
        raise _fail(path, where, "'health_url' must be an http:// or https:// URL with a host")
    if parts.username or parts.password:
        raise _fail(path, where, "'health_url' must not carry credentials")
    try:
        # The probe parses it again, after the restart: what it would refuse there
        # (a port that is no number, say) must stop the start here, not end the
        # hook's answer in a 500.
        _ = parts.port
        httpx.URL(value)
    except (ValueError, httpx.InvalidURL) as exc:
        raise _fail(path, where, f"'health_url' is not a usable URL: {exc}") from None
    return str(value)


def _health_host(path: Path, where: str, value: Any, url: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or any(c.isspace() for c in value):
        raise _fail(path, where, "'health_host' must be a host name without spaces")
    if url is None:
        raise _fail(path, where, "'health_host' needs 'health_url'")
    return value


def _health_socket(path: Path, where: str, value: Any, url: str | None) -> str | None:
    """The socket the health check connects through, if the hook names one.

    It is not looked for here: the application may not be running yet, and a
    socket that is missing when the check runs fails that check, not the start.
    """
    if value is None:
        return None
    if not isinstance(value, str) or not value.startswith("/") or "\0" in value:
        raise _fail(path, where, "'health_socket' must be the absolute path of a UNIX socket")
    if url is None:
        raise _fail(path, where, "'health_socket' needs 'health_url'")
    parts = urlsplit(url)
    # The socket decides where the request goes, so a host or port in the URL
    # would only mislead whoever reads the file; and TLS would be verified
    # against "localhost", which no real certificate names.
    if parts.scheme != "http" or parts.hostname != "localhost" or parts.port is not None:
        raise _fail(
            path,
            where,
            "with 'health_socket', 'health_url' must be http://localhost/<path>; "
            "set the Host header with 'health_host'",
        )
    return value


def _hook(path: Path, name: str, table: Any) -> Hook:
    where = f"[hooks.{name}]"
    if not HOOK_NAME.fullmatch(name):
        raise _fail(
            path, where, "hook names are 1-64 letters, digits, '.', '_' or '-', starting alnum"
        )
    if not isinstance(table, dict):
        raise _fail(path, where, "must be a table")
    unknown = sorted(set(table) - _KNOWN_KEYS)
    if unknown:
        raise _fail(path, where, f"unknown key(s) {', '.join(unknown)}")
    url = _health_url(path, where, table.get("health_url"))
    applications = _applications(path, where, table.get("applications"))
    deploy = _flag(path, where, "deploy", table.get("deploy"))
    if deploy:
        _deployable(path, where, applications)
    return Hook(
        name=name,
        applications=applications,
        token_sha256=_digest(path, where, table.get("token_sha256")),
        min_interval=_integer(
            path,
            where,
            "min_interval",
            table.get("min_interval"),
            DEFAULT_MIN_INTERVAL,
            MAX_MIN_INTERVAL,
        ),
        health_url=url,
        health_host=_health_host(path, where, table.get("health_host"), url),
        health_timeout=_seconds(
            path,
            where,
            "health_timeout",
            table.get("health_timeout"),
            DEFAULT_HEALTH_TIMEOUT,
            MAX_HEALTH_TIMEOUT,
        ),
        health_socket=_health_socket(path, where, table.get("health_socket"), url),
        deploy=deploy,
    )


def parse(document: Mapping[str, Any], path: Path) -> HookSet:
    """Build the hooks from a decoded file, refusing anything ambiguous.

    Raises:
        HooksFileError: Something is missing, unknown or malformed.
    """
    unknown = sorted(set(document) - {"hooks"})
    if unknown:
        raise _fail(path, "top level", f"unknown key(s) {', '.join(unknown)}; expected [hooks.*]")
    tables = document.get("hooks")
    if not isinstance(tables, dict) or not tables:
        raise _fail(path, "top level", "defines no hooks; add a [hooks.NAME] table")

    hooks = {name: _hook(path, name, table) for name, table in tables.items()}
    owners: dict[str, str] = {}
    for hook in hooks.values():
        other = owners.setdefault(hook.token_sha256, hook.name)
        if other != hook.name:
            raise _fail(
                path,
                f"[hooks.{hook.name}]",
                f"has the same token as [hooks.{other}]; give every hook its own token",
            )
    return HookSet(hooks)


def load(path: Path | None) -> HookSet:
    """Read the hooks file at ``path``.

    Raises:
        HooksFileError: No file is named, or it is unreadable, writable by
            others, or invalid.
    """
    if path is None:
        msg = "Hooks are enabled but FREEUNIT_UI_HOOKS_FILE names no file."
        raise HooksFileError(msg)
    return parse(_read(path), path)
