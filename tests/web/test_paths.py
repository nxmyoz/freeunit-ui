"""Tests for configuration path validation."""

from __future__ import annotations

import pytest

from freeunit_ui.web.paths import (
    InvalidPathError,
    breadcrumbs,
    join_config_path,
    split_config_path,
    to_api_path,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("", []), ("/", []), ("listeners", ["listeners"]), ("a/b/c", ["a", "b", "c"])],
)
def test_split_accepts_addressable_paths(raw: str, expected: list[str]) -> None:
    assert split_config_path(raw) == expected


@pytest.mark.parametrize("raw", ["a//b", "../etc", "a/../b", "a/./b"])
def test_split_rejects_relative_or_empty_segments(raw: str) -> None:
    with pytest.raises(InvalidPathError):
        split_config_path(raw)


def test_api_path_percent_encodes_segments() -> None:
    # Listener names such as "*:8080" contain characters that must not be read
    # as path separators or query delimiters.
    assert to_api_path(["listeners", "*:8080"]) == "/config/listeners/%2A%3A8080"


def test_api_path_root() -> None:
    assert to_api_path([]) == "/config"


def test_breadcrumbs_accumulate() -> None:
    assert breadcrumbs(["a", "b"]) == [("a", "a"), ("b", "a/b")]


def test_a_name_containing_a_slash_round_trips() -> None:
    # S1: every unix: listener has one.
    segments = ["listeners", "unix:/run/freeunit-ui/ui.sock"]
    subpath = join_config_path(segments)
    assert subpath == "listeners/unix:~1run~1freeunit-ui~1ui.sock"
    assert split_config_path(subpath) == segments
    assert to_api_path(segments) == "/config/listeners/unix%3A%2Frun%2Ffreeunit-ui%2Fui.sock"


def test_a_tilde_round_trips() -> None:
    segments = ["applications", "~1 literally"]
    assert split_config_path(join_config_path(segments)) == segments


@pytest.mark.parametrize("raw", ["a/~0~0/b", "a/.", "~1"])
def test_escaped_segments_are_still_validated(raw: str) -> None:
    # "~1" is "/" - a name, fine - but "." stays relative after unescaping.
    if raw == "~1":
        assert split_config_path(raw) == ["/"]
    elif raw == "a/~0~0/b":
        assert split_config_path(raw) == ["a", "~~", "b"]
    else:
        with pytest.raises(InvalidPathError):
            split_config_path(raw)


def test_breadcrumbs_escape_names() -> None:
    assert breadcrumbs(["listeners", "unix:/x"]) == [
        ("listeners", "listeners"),
        ("unix:/x", "listeners/unix:~1x"),
    ]
