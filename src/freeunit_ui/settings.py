"""Runtime configuration, read from the environment.

Every setting is prefixed ``FREEUNIT_UI_``. Defaults are deliberately the safe
ones: loopback only, writes disabled, and the socket path used by the Gentoo
package.

Enabling writes is refused unless every gate that makes them defensible is in
place: a proxy that authenticates (``require_auth`` with ``auth_header``), a
shared secret proving a request really came through that proxy
(``proxy_secret``), a stable signing key, and a UNIX control socket - over TCP,
unitd checks nobody's credentials, so every local process could already do
what this interface would be guarding.

Deploy hooks (``enable_hooks``) are a separate switch with gates of their own: a
hooks file naming who may restart what, and the same UNIX control socket rule.
They restart applications, or leave a deploy request in a spool directory for
another service, and nothing else, so they need neither the proxy nor the
signing key - the token in each request is the authentication.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

#: Minimum length of the signing key and the proxy secret.
_MIN_SECRET = 32

_GENERATE = "python -c 'import secrets; print(secrets.token_urlsafe(48))'"


class ConfigurationError(RuntimeError):
    """The interface was asked to start in an unsafe or impossible configuration."""


def is_tcp_control(control: str) -> bool:
    """Whether ``control`` names a TCP control endpoint rather than a UNIX socket."""
    return control.startswith(("http://", "https://"))


def _read_secret_file(path: Any, setting: str) -> str:
    """Return the first line of a secret file, refusing an unreadable or empty one."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        msg = f"Cannot read {setting} {path}: {exc}"
        raise ConfigurationError(msg) from exc
    value = text.strip().splitlines()[0].strip() if text.strip() else ""
    if not value:
        msg = f"{setting} {path} is empty."
        raise ConfigurationError(msg)
    return value


class Settings(BaseSettings):
    """Application settings."""

    model_config = SettingsConfigDict(env_prefix="FREEUNIT_UI_", frozen=True)

    control: str = Field(
        default="/run/freeunit.sock",
        description=(
            "Control socket path, or an http:// URL for a TCP control socket. Only a "
            "UNIX socket lets unitd check who is connecting; over TCP every local "
            "process can reconfigure FreeUnit, so writes refuse it unless "
            "allow_tcp_control is set."
        ),
    )
    allow_tcp_control: bool = Field(
        default=False,
        description=(
            "Permit writes and hooks over a TCP control endpoint. Off by default: unitd checks "
            "peer credentials only on a UNIX socket, so on TCP this interface would "
            "be guarding a door every local process can already walk through."
        ),
    )
    host: str = Field(
        default="127.0.0.1",
        description=(
            "Address the development server binds to. Loopback by default: this "
            "interface has no authentication of its own and must not be exposed "
            "directly to a network."
        ),
    )
    port: int = Field(default=8099, ge=1, le=65535)
    timeout: float = Field(default=10.0, gt=0)
    cert_expiry_warning_days: int = Field(
        default=30,
        ge=0,
        description="Highlight certificates expiring within this many days.",
    )

    max_render_chars: int = Field(
        default=512_000,
        ge=1_000,
        description="Truncate a rendered configuration document beyond this many characters.",
    )

    auth_header: str = Field(
        default="",
        description=(
            "Request header carrying the identity of the authenticated operator, "
            "set by the reverse proxy, for example X-Forwarded-User. Only read "
            "after the proxy secret, when one is configured, has been verified."
        ),
    )
    require_auth: bool = Field(
        default=False,
        description=(
            "Refuse every request that arrives without an identity in auth_header. "
            "Defence in depth: the proxy is still what authenticates, but a "
            "misconfigured proxy then fails closed instead of open."
        ),
    )
    allowed_users: str = Field(
        default="",
        description=(
            "Comma-separated identities allowed in. Empty allows anyone the proxy "
            "authenticated. Set it when the proxy's notion of 'authenticated' is "
            "wider than the operators of this server, such as a shared client CA."
        ),
    )
    proxy_secret: str = Field(
        default="",
        description=(
            "Shared secret the reverse proxy sends in proxy_secret_header. When set, "
            "a request without it is refused before its identity header is even "
            "read, so a local process that can reach the application socket cannot "
            "assert an identity. Required when writes are enabled."
        ),
    )
    proxy_secret_file: Path | None = Field(
        default=None,
        description="Read proxy_secret from this file instead (first line).",
    )
    proxy_secret_header: str = Field(
        default="X-FreeUnit-UI-Proxy-Secret",
        description="Header carrying proxy_secret.",
    )

    max_upload_bytes: int = Field(
        default=1_048_576,
        ge=1024,
        description=(
            "Largest request body accepted. Certificate bundles are a few "
            "kilobytes; the limit exists so an upload cannot be used to exhaust "
            "memory, since the body is read in full before it is inspected."
        ),
    )

    enable_writes: bool = Field(
        default=False,
        description=(
            "Allow changing the FreeUnit configuration. Off by default: a configuration "
            "document can point an application at any executable and any user, so "
            "writing one is not a lesser privilege than running commands directly. "
            "When off, no write endpoint is registered at all."
        ),
    )
    secret_key: str = Field(
        default="",
        description=(
            "Signing key for the session cookie that carries the CSRF token. "
            "Required when writes are enabled. Must be stable across workers and "
            "restarts, so it is never generated automatically."
        ),
    )
    secret_key_file: Path | None = Field(
        default=None,
        description=(
            "Read secret_key from this file instead (first line), so the key is not "
            "part of a configuration document the interface itself displays."
        ),
    )
    snapshot_dir: Path = Field(
        default=Path("/var/lib/freeunit-ui/snapshots"),
        description=(
            "Where the configuration is saved before every change. Snapshots "
            "contain the complete configuration and are written with mode 0600."
        ),
    )
    session_cookie_secure: bool = Field(
        default=True,
        description=(
            "Mark the session cookie Secure. Correct behind a TLS-terminating "
            "proxy, which is the supported deployment; turn it off only to test "
            "writes over plain HTTP on loopback."
        ),
    )
    snapshot_keep: int = Field(
        default=50, ge=1, description="Number of snapshots to retain before pruning."
    )
    state_dir: Path | None = Field(
        default=None,
        description=(
            "Where small runtime state is kept: the last restart of each application, "
            "shared by every worker and by the hooks service. Defaults to the parent of "
            "snapshot_dir, /var/lib/freeunit-ui. Every process of one installation must "
            "agree on it, or the rate limit and the 'Last restart' column disagree."
        ),
    )
    enable_hooks: bool = Field(
        default=False,
        description=(
            "Serve deploy hooks: POST /hooks/<hook>/restart/<application> with a bearer "
            "token, for scripts that may restart named applications and nothing else. "
            "Independent of enable_writes; requires hooks_file."
        ),
    )
    hooks_file: Path | None = Field(
        default=None,
        description=(
            "TOML file defining the hooks: which applications each may restart, the "
            "SHA-256 of its token, its rate limit and optional health check. Read once "
            "at start; an invalid file stops the interface from starting."
        ),
    )
    deploy_spool: Path = Field(
        default=Path("/var/spool/unit-deploy"),
        description=(
            "Spool directory deploy requests are written to, for a separate root service "
            "to carry out: requests/ (root:freeunit-ui 0730) takes new requests, status/ "
            "(root:freeunit-ui 0750) holds what became of them. This interface writes a "
            "request and reads a status; it never deploys anything itself."
        ),
    )
    shrink_alarm_ratio: float = Field(
        default=0.25,
        gt=0,
        lt=1,
        description=(
            "Treat a running configuration smaller than this fraction of the newest "
            "snapshot as possibly dropped by unitd, and ask before writing over it."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _load_secret_files(cls, data: Any) -> Any:
        """Fill secrets from their ``*_file`` settings.

        A value set directly wins over its file, so a test or a one-off run can
        still override it.
        """
        if not isinstance(data, dict):
            return data
        loaded = dict(data)
        for name in ("secret_key", "proxy_secret"):
            path = loaded.get(f"{name}_file")
            if path and not loaded.get(name):
                loaded[name] = _read_secret_file(path, f"FREEUNIT_UI_{name.upper()}_FILE")
        return loaded

    @property
    def allowed_identities(self) -> frozenset[str]:
        """The allow-list as a set; empty means anyone the proxy authenticated."""
        return frozenset(name.strip() for name in self.allowed_users.split(",") if name.strip())

    @property
    def control_is_tcp(self) -> bool:
        """Whether the control endpoint is TCP, where unitd checks no credentials."""
        return is_tcp_control(self.control)

    @property
    def restart_state_dir(self) -> Path:
        """Directory holding the restart state; ``state_dir`` or the snapshot directory's parent."""
        return self.state_dir or self.snapshot_dir.parent

    @model_validator(mode="after")
    def _require_auth_needs_a_header(self) -> Settings:
        """Refuse a gate that cannot be enforced."""
        if (self.require_auth or self.allowed_identities) and not self.auth_header:
            msg = (
                "FREEUNIT_UI_REQUIRE_AUTH and FREEUNIT_UI_ALLOWED_USERS need "
                "FREEUNIT_UI_AUTH_HEADER to name the header the proxy sets, for "
                "example X-Forwarded-User."
            )
            raise ConfigurationError(msg)
        if self.proxy_secret and len(self.proxy_secret) < _MIN_SECRET:
            msg = (
                f"FREEUNIT_UI_PROXY_SECRET must be at least {_MIN_SECRET} characters. "
                f"Generate one with: {_GENERATE}"
            )
            raise ConfigurationError(msg)
        return self

    @model_validator(mode="after")
    def _writes_require_every_gate(self) -> Settings:
        """Refuse to enable writes unless they can be attributed and defended.

        Generating a signing key automatically would appear to work and then
        silently break CSRF protection across workers and restarts, which is
        worse than failing to start. The other gates are refused for the same
        reason: each missing one turns "writes for authenticated operators"
        into "writes for whoever reaches the socket".
        """
        if not self.enable_writes:
            return self
        if len(self.secret_key) < _MIN_SECRET:
            msg = (
                "FREEUNIT_UI_ENABLE_WRITES requires FREEUNIT_UI_SECRET_KEY (or "
                f"FREEUNIT_UI_SECRET_KEY_FILE) of at least {_MIN_SECRET} characters. "
                f"Generate one with: {_GENERATE}"
            )
            raise ConfigurationError(msg)
        if not (self.require_auth and self.auth_header):
            msg = (
                "FREEUNIT_UI_ENABLE_WRITES requires FREEUNIT_UI_REQUIRE_AUTH=true and "
                "FREEUNIT_UI_AUTH_HEADER: without an authenticating proxy, anyone who "
                "reaches this interface could reconfigure FreeUnit, which is root."
            )
            raise ConfigurationError(msg)
        if not self.proxy_secret:
            msg = (
                "FREEUNIT_UI_ENABLE_WRITES requires FREEUNIT_UI_PROXY_SECRET (or "
                "FREEUNIT_UI_PROXY_SECRET_FILE), sent by the proxy in "
                f"{self.proxy_secret_header}: otherwise any local process that can "
                "connect to the application socket can claim to be an operator."
            )
            raise ConfigurationError(msg)
        if self.control_is_tcp and not self.allow_tcp_control:
            msg = (
                f"FREEUNIT_UI_ENABLE_WRITES refuses the TCP control endpoint "
                f"{self.control}: unitd checks peer credentials only on a UNIX socket, "
                "so every local process can already reconfigure FreeUnit there. Move "
                "unitd's control to a UNIX socket (NXT_CONTROL=unix:/run/freeunit.sock), "
                "or set FREEUNIT_UI_ALLOW_TCP_CONTROL=true to accept that."
            )
            raise ConfigurationError(msg)
        return self

    @model_validator(mode="after")
    def _hooks_require_a_file_and_a_unix_socket(self) -> Settings:
        """Refuse hooks that define nobody, or that would sit on an unguarded control API.

        The file is parsed when the application is built; here it only has to be
        named. The TCP rule is the one writes follow, for the same reason: on a
        TCP control endpoint every local process can already restart anything,
        so a token in front of it would protect nothing.
        """
        if not self.enable_hooks:
            return self
        if self.hooks_file is None:
            msg = (
                "FREEUNIT_UI_ENABLE_HOOKS requires FREEUNIT_UI_HOOKS_FILE, the TOML file "
                "naming each hook, the applications it may restart and its token's SHA-256. "
                "Create a token with: freeunit-ui hook-token --hook NAME"
            )
            raise ConfigurationError(msg)
        if self.control_is_tcp and not self.allow_tcp_control:
            msg = (
                f"FREEUNIT_UI_ENABLE_HOOKS refuses the TCP control endpoint {self.control}: "
                "unitd checks peer credentials only on a UNIX socket, so every local process "
                "can already restart any application there. Move unitd's control to a UNIX "
                "socket, or set FREEUNIT_UI_ALLOW_TCP_CONTROL=true to accept that."
            )
            raise ConfigurationError(msg)
        return self
