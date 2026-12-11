"""Tests for the command line entry point and the write-only accessors."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from freeunit_ui import __main__ as entrypoint
from freeunit_ui import hooks
from freeunit_ui.app import create_app
from freeunit_ui.extensions import (
    get_hooks,
    get_prober,
    get_restart_client,
    get_snapshots,
    get_write_client,
)
from freeunit_ui.settings import Settings


def test_main_serves_on_the_configured_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FREEUNIT_UI_HOST", "127.0.0.1")
    monkeypatch.setenv("FREEUNIT_UI_PORT", "8123")
    seen: dict[str, Any] = {}

    def fake_run(self: Any, **kwargs: Any) -> None:
        seen.update(kwargs)

    monkeypatch.setattr("flask.Flask.run", fake_run)
    entrypoint.main([])
    assert seen == {"host": "127.0.0.1", "port": 8123}


def test_write_accessors_refuse_when_writes_are_disabled() -> None:
    # Reaching these without writes enabled would be a bug, not a misconfiguration,
    # so they raise rather than degrade.
    app = create_app(Settings())
    with app.test_request_context("/"):
        with pytest.raises(RuntimeError, match="Writes are disabled"):
            get_write_client()
        with pytest.raises(RuntimeError, match="Writes are disabled"):
            get_snapshots()


def test_hook_accessors_refuse_when_hooks_are_disabled(tmp_path: Path) -> None:
    app = create_app(Settings(state_dir=tmp_path))
    with app.test_request_context("/"):
        for accessor in (get_hooks, get_restart_client, get_prober):
            with pytest.raises(RuntimeError, match="Hooks are disabled"):
                accessor()


# --- freeunit-ui hook-token ---------------------------------------------------------


def _token_output(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[str, str, str]:
    entrypoint.main(["hook-token", *argv])
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if line and not line.startswith("#")]
    token, setting = lines
    return out, token, setting


def test_hook_token_prints_a_token_and_its_digest(capsys: pytest.CaptureFixture[str]) -> None:
    out, token, setting = _token_output(capsys, "--hook", "shop-deploy")
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
    assert setting == f'token_sha256 = "{hooks.token_digest(token)}"'
    assert "[hooks.shop-deploy]" in out


def test_hook_token_output_is_accepted_by_the_hooks_file(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _, token, setting = _token_output(capsys, "--hook", "shop-deploy")
    path = tmp_path / "hooks.toml"
    path.write_text(f'[hooks.shop-deploy]\napplications = ["shop"]\n{setting}\n')
    path.chmod(0o640)
    assert hooks.load(path).authenticate("shop-deploy", token) is not None


def test_hook_token_is_fresh_every_time(capsys: pytest.CaptureFixture[str]) -> None:
    _, first, _ = _token_output(capsys)
    _, second, _ = _token_output(capsys)
    assert first != second


def test_hook_token_writes_nothing(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _token_output(capsys)
    assert list(tmp_path.iterdir()) == []


def test_hook_token_without_a_hook_names_a_placeholder(
    capsys: pytest.CaptureFixture[str],
) -> None:
    out, _, _ = _token_output(capsys)
    assert "[hooks.NAME]" in out


def test_hook_token_refuses_a_hook_name_no_url_can_carry(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exited:
        entrypoint.main(["hook-token", "--hook", "shop deploy"])
    assert exited.value.code == 2
    assert "argument --hook" in capsys.readouterr().err


def test_an_unknown_command_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        entrypoint.main(["restart-everything"])
    assert exited.value.code == 2
