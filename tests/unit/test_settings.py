"""Tests for the startup gates around writes (M1, M2, M3 of the 0.4 audit)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from freeunit_ui.settings import ConfigurationError, Settings

KEY = "k" * 40
PROXY = "p" * 40


def _writes(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "enable_writes": True,
        "secret_key": KEY,
        "auth_header": "X-Forwarded-User",
        "require_auth": True,
        "proxy_secret": PROXY,
    }
    values.update(overrides)
    return Settings(**values)


def test_writes_with_every_gate_are_accepted() -> None:
    assert _writes().enable_writes


def test_writes_without_require_auth_are_refused() -> None:
    # M2: writes could be switched on with no authentication at all.
    with pytest.raises(ConfigurationError, match="REQUIRE_AUTH"):
        _writes(require_auth=False)


def test_writes_without_an_identity_header_are_refused() -> None:
    with pytest.raises(ConfigurationError, match="AUTH_HEADER"):
        _writes(auth_header="", require_auth=False)


def test_writes_without_a_proxy_secret_are_refused() -> None:
    # M3: anything that can reach the socket could otherwise assert an identity.
    with pytest.raises(ConfigurationError, match="PROXY_SECRET"):
        _writes(proxy_secret="")


def test_a_short_proxy_secret_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="at least 32"):
        Settings(proxy_secret="short")


def test_writes_over_tcp_control_are_refused() -> None:
    # M1: unitd checks no credentials on TCP.
    with pytest.raises(ConfigurationError, match="TCP control"):
        _writes(control="http://127.0.0.1:8100")


def test_writes_over_tcp_control_can_be_accepted_explicitly() -> None:
    settings = _writes(control="http://127.0.0.1:8100", allow_tcp_control=True)
    assert settings.control_is_tcp


def test_reading_over_tcp_needs_no_opt_in() -> None:
    assert Settings(control="http://127.0.0.1:8100").control_is_tcp


def test_an_allow_list_needs_an_identity_header() -> None:
    with pytest.raises(ConfigurationError, match="AUTH_HEADER"):
        Settings(allowed_users="alice")


def test_the_allow_list_is_split_and_trimmed() -> None:
    settings = Settings(auth_header="X-User", allowed_users=" alice , bob,, ")
    assert settings.allowed_identities == frozenset({"alice", "bob"})


def test_secrets_can_come_from_files(tmp_path: Path) -> None:
    key_file = tmp_path / "key"
    key_file.write_text(KEY + "\n")
    proxy_file = tmp_path / "proxy"
    proxy_file.write_text(PROXY + "\n# ignored\n")
    settings = _writes(
        secret_key="", proxy_secret="", secret_key_file=key_file, proxy_secret_file=proxy_file
    )
    assert settings.secret_key == KEY
    assert settings.proxy_secret == PROXY


def test_secret_files_are_read_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_file = tmp_path / "key"
    key_file.write_text(KEY)
    monkeypatch.setenv("FREEUNIT_UI_SECRET_KEY_FILE", str(key_file))
    assert Settings().secret_key == KEY


def test_a_value_set_directly_wins_over_its_file(tmp_path: Path) -> None:
    key_file = tmp_path / "key"
    key_file.write_text("f" * 40)
    assert Settings(secret_key=KEY, secret_key_file=key_file).secret_key == KEY


def test_a_missing_secret_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="Cannot read"):
        Settings(secret_key_file=tmp_path / "absent")


def test_an_empty_secret_file_is_refused(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.write_text("\n")
    with pytest.raises(ConfigurationError, match="is empty"):
        Settings(proxy_secret_file=empty)


# --- deploy hooks -------------------------------------------------------------


def test_hooks_without_a_file_are_refused() -> None:
    with pytest.raises(ConfigurationError, match="HOOKS_FILE"):
        Settings(enable_hooks=True)


def test_hooks_over_tcp_control_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="TCP control"):
        Settings(enable_hooks=True, hooks_file=tmp_path / "h", control="http://127.0.0.1:8100")


def test_hooks_over_tcp_control_can_be_accepted_explicitly(tmp_path: Path) -> None:
    settings = Settings(
        enable_hooks=True,
        hooks_file=tmp_path / "h",
        control="http://127.0.0.1:8100",
        allow_tcp_control=True,
    )
    assert settings.enable_hooks


def test_hooks_need_none_of_the_write_gates(tmp_path: Path) -> None:
    # The token is the authentication: no proxy, secret or signing key involved.
    settings = Settings(enable_hooks=True, hooks_file=tmp_path / "h")
    assert settings.enable_hooks
    assert not settings.enable_writes


def test_a_hooks_file_alone_enables_nothing(tmp_path: Path) -> None:
    assert not Settings(hooks_file=tmp_path / "h").enable_hooks


def test_the_state_dir_follows_the_snapshot_dir(tmp_path: Path) -> None:
    assert Settings().restart_state_dir == Path("/var/lib/freeunit-ui")
    assert Settings(snapshot_dir=tmp_path / "snaps").restart_state_dir == tmp_path
    assert Settings(state_dir=tmp_path / "state").restart_state_dir == tmp_path / "state"
