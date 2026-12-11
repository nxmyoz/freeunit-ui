"""Tests for reading the deploy hooks file."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from freeunit_ui import hooks
from freeunit_ui.hooks import HooksFileError, token_digest
from freeunit_ui.settings import ConfigurationError

TOKEN = "a-token-only-the-tests-know-0123456789abcdef"
DIGEST = token_digest(TOKEN)


def _file(tmp_path: Path, text: str, mode: int = 0o640) -> Path:
    path = tmp_path / "hooks.toml"
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def _hook(extra: str = "", *, name: str = "shop-deploy", digest: str = DIGEST) -> str:
    return f'[hooks.{name}]\napplications = ["shop"]\ntoken_sha256 = "{digest}"\n{extra}'


def test_a_minimal_hook_gets_the_defaults(tmp_path: Path) -> None:
    loaded = hooks.load(_file(tmp_path, _hook()))
    hook = loaded.authenticate("shop-deploy", TOKEN)
    assert hook is not None
    assert hook.applications == frozenset({"shop"})
    assert hook.min_interval == 30
    assert hook.health_url is None
    assert hook.health_socket is None
    assert hook.health_timeout == 20.0
    assert hook.deploy is False
    assert not hook.may_deploy("shop")
    assert hook.may_restart("shop")
    assert not loaded.deploys
    assert len(loaded) == 1
    assert "shop-deploy" in loaded


def test_deploy_lets_a_hook_request_deploys_of_its_applications(tmp_path: Path) -> None:
    loaded = hooks.load(_file(tmp_path, _hook("deploy = true\n")))
    hook = loaded.authenticate("shop-deploy", TOKEN)
    assert hook is not None
    assert hook.deploy is True
    assert hook.may_deploy("shop")
    assert not hook.may_deploy("blog")
    assert hook.may_restart("shop")  # it still restarts, too
    assert loaded.deploys


def test_deploy_false_is_the_default_said_out_loud(tmp_path: Path) -> None:
    hook = hooks.load(_file(tmp_path, _hook("deploy = false\n"))).authenticate("shop-deploy", TOKEN)
    assert hook is not None
    assert not hook.may_deploy("shop")


def test_a_long_application_name_is_fine_without_deploy(tmp_path: Path) -> None:
    long_name = "a" * 300
    text = _hook().replace('["shop"]', f'["{long_name}"]')
    hook = hooks.load(_file(tmp_path, text)).authenticate("shop-deploy", TOKEN)
    assert hook is not None
    assert hook.may_restart(long_name)


def test_every_key_is_read(tmp_path: Path) -> None:
    text = _hook(
        "min_interval = 0\n"
        'health_url = "http://127.0.0.1:8004/healthz"\n'
        'health_host = "shop.example.org"\n'
        "health_timeout = 2.5\n"
    )
    hook = hooks.load(_file(tmp_path, text)).authenticate("shop-deploy", TOKEN)
    assert hook is not None
    assert (hook.min_interval, hook.health_timeout) == (0, 2.5)
    assert hook.health_url == "http://127.0.0.1:8004/healthz"
    assert hook.health_host == "shop.example.org"


def test_a_health_socket_is_read(tmp_path: Path) -> None:
    text = _hook(
        'health_url = "http://localhost/healthz?deep=1"\n'
        'health_host = "shop.example.org"\n'
        'health_socket = "/run/freeunit/apps/shop.sock"\n'
    )
    hook = hooks.load(_file(tmp_path, text)).authenticate("shop-deploy", TOKEN)
    assert hook is not None
    assert hook.health_url == "http://localhost/healthz?deep=1"
    assert hook.health_host == "shop.example.org"
    assert hook.health_socket == "/run/freeunit/apps/shop.sock"


def test_a_health_socket_need_not_exist_yet(tmp_path: Path) -> None:
    # The application may not be running when the interface starts.
    absent = tmp_path / "apps" / "shop.sock"
    text = _hook(f'health_url = "http://localhost/healthz"\nhealth_socket = "{absent}"\n')
    hook = hooks.load(_file(tmp_path, text)).authenticate("shop-deploy", TOKEN)
    assert hook is not None
    assert hook.health_socket == str(absent)
    assert not absent.exists()


def test_an_upper_case_digest_is_accepted(tmp_path: Path) -> None:
    loaded = hooks.load(_file(tmp_path, _hook(digest=DIGEST.upper())))
    assert loaded.authenticate("shop-deploy", TOKEN) is not None


def test_a_wrong_token_and_an_unknown_hook_are_both_none(tmp_path: Path) -> None:
    loaded = hooks.load(_file(tmp_path, _hook()))
    assert loaded.authenticate("shop-deploy", "wrong") is None
    assert loaded.authenticate("shop-deploy", "") is None
    assert loaded.authenticate("blog-deploy", TOKEN) is None


def test_a_hooks_file_error_is_a_configuration_error() -> None:
    # The entry points refuse to start on a ConfigurationError.
    assert issubclass(HooksFileError, ConfigurationError)


def test_no_file_named_is_refused() -> None:
    with pytest.raises(HooksFileError, match="names no file"):
        hooks.load(None)


def test_a_missing_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(HooksFileError, match="Cannot read"):
        hooks.load(tmp_path / "absent.toml")


def test_a_file_others_may_write_is_refused(tmp_path: Path) -> None:
    with pytest.raises(HooksFileError, match="writable by group or others"):
        hooks.load(_file(tmp_path, _hook(), mode=0o664))


def test_invalid_toml_is_refused(tmp_path: Path) -> None:
    with pytest.raises(HooksFileError, match="not valid TOML"):
        hooks.load(_file(tmp_path, "[hooks.shop-deploy\napplications = "))


def test_a_file_that_is_not_utf8_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_bytes(b"\xff\xfe[hooks]")
    path.chmod(0o600)
    with pytest.raises(HooksFileError, match="Cannot read"):
        hooks.load(path)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "defines no hooks"),
        ("[hooks]\n", "defines no hooks"),
        ("hooks = 1\n", "defines no hooks"),
        ('[hook.shop-deploy]\napplications = ["shop"]\n', r"unknown key\(s\) hook"),
        ("[hooks]\nshop-deploy = 1\n", "must be a table"),
        (_hook("restart_everything = true\n"), r"unknown key\(s\) restart_everything"),
        (f'[hooks.shop-deploy]\ntoken_sha256 = "{DIGEST}"\n', "'applications' is required"),
        (_hook().replace('["shop"]', "[]"), "non-empty list"),
        (_hook().replace('["shop"]', '"shop"'), "non-empty list"),
        (_hook().replace('["shop"]', "[1]"), "not an application name"),
        (_hook().replace('["shop"]', '[""]'), "not an application name"),
        (_hook().replace('["shop"]', '[".."]'), "not an application name"),
        (_hook().replace('["shop"]', '[" shop"]'), "not an application name"),
        (_hook().replace('["shop"]', '["shop/front"]'), "contains '/'"),
        ('[hooks.shop-deploy]\napplications = ["shop"]\n', "'token_sha256' is required"),
        (_hook(digest="abc"), "64 hexadecimal digits"),
        (_hook(digest="g" * 64), "64 hexadecimal digits"),
        (_hook(digest=DIGEST + "0"), "64 hexadecimal digits"),
        (_hook().replace(f'"{DIGEST}"', "12"), "64 hexadecimal digits"),
        (_hook(digest=hashlib.sha256(b"").hexdigest()), "empty token"),
        (_hook("min_interval = -1\n"), "'min_interval' must be a whole number"),
        (_hook("min_interval = 1.5\n"), "'min_interval' must be a whole number"),
        (_hook("min_interval = true\n"), "'min_interval' must be a whole number"),
        (_hook("min_interval = 86401\n"), "'min_interval' must be a whole number"),
        (_hook("health_timeout = 0\n"), "'health_timeout' must be a number"),
        (_hook("health_timeout = 61\n"), "'health_timeout' must be a number"),
        (_hook('health_timeout = "20"\n'), "'health_timeout' must be a number"),
        (_hook('deploy = "yes"\n'), "'deploy' must be true or false"),
        (_hook("deploy = 1\n"), "'deploy' must be true or false"),
        (
            _hook("deploy = true\n").replace('["shop"]', f'["{"a" * 256}"]'),
            "at most 255 characters",
        ),
        (_hook('health_url = "ftp://127.0.0.1/"\n'), "http:// or https://"),
        (_hook('health_url = "http:///healthz"\n'), "http:// or https://"),
        (_hook("health_url = 8004\n"), "http:// or https://"),
        (_hook('health_url = "http://user:pw@127.0.0.1/"\n'), "credentials"),
        (_hook('health_url = "http://127.0.0.1:abc/"\n'), "not a usable URL"),
        (_hook('health_url = "http://127.0.0.1:65536/"\n'), "not a usable URL"),
        (_hook('health_socket = "/run/freeunit/apps/shop.sock"\n'), "needs 'health_url'"),
        *(
            (
                _hook(f'health_url = "http://localhost/healthz"\nhealth_socket = {value}\n'),
                "absolute path of a UNIX socket",
            )
            for value in ('"shop.sock"', '"run/shop.sock"', '"./shop.sock"', '""', "1", "[]")
        ),
        (
            _hook('health_url = "http://localhost/"\nhealth_socket = "/run/a\\u0000.sock"\n'),
            "absolute path of a UNIX socket",
        ),
        *(
            (
                _hook(f'health_url = "{url}"\nhealth_socket = "/run/freeunit/apps/shop.sock"\n'),
                "must be http://localhost/<path>",
            )
            for url in (
                "http://127.0.0.1:8004/healthz",
                "http://shop.example.org/healthz",
                "http://localhost:8004/healthz",
                "https://localhost/healthz",
            )
        ),
        (_hook('health_host = "shop.example.org"\n'), "needs 'health_url'"),
        (
            _hook('health_url = "http://127.0.0.1/"\nhealth_host = "a b"\n'),
            "without spaces",
        ),
        (_hook(name='"bad name"'), "hook names are"),
        (_hook(name='"-leading-dash"'), "hook names are"),
    ],
)
def test_malformed_hooks_are_refused(tmp_path: Path, text: str, message: str) -> None:
    with pytest.raises(HooksFileError, match=message):
        hooks.load(_file(tmp_path, text))


def test_errors_name_the_file_and_the_hook(tmp_path: Path) -> None:
    path = _file(tmp_path, _hook(digest="abc"))
    with pytest.raises(HooksFileError) as raised:
        hooks.load(path)
    assert str(raised.value).startswith(f"{path}: [hooks.shop-deploy]:")


def test_two_hooks_sharing_a_token_are_refused(tmp_path: Path) -> None:
    text = _hook() + "\n" + _hook(name="blog-deploy").replace('["shop"]', '["blog"]')
    with pytest.raises(HooksFileError, match="same token as"):
        hooks.load(_file(tmp_path, text))


def test_several_hooks_each_answer_to_their_own_token(tmp_path: Path) -> None:
    other = "another-token-for-the-blog-0123456789abcdefg"
    text = _hook() + "\n" + _hook(name="blog-deploy", digest=token_digest(other))
    loaded = hooks.load(_file(tmp_path, text))
    assert loaded.authenticate("blog-deploy", other) is not None
    assert loaded.authenticate("blog-deploy", TOKEN) is None
    assert loaded.authenticate("shop-deploy", other) is None
