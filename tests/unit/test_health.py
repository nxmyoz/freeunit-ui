"""Tests for detecting a dropped configuration and missing modules (M5)."""

from __future__ import annotations

import pytest

from freeunit_ui.health import EMPTY_DEFAULT, config_alarm, missing_modules, module_loaded
from freeunit_ui.unit.models import LanguageModule

REAL = {
    "listeners": {"*:80": {"pass": "applications/blog"}},
    "applications": {"blog": {"type": "python 3.14", "path": "/srv/blog", "module": "wsgi"}},
}

MODULES = {
    "python": (LanguageModule(version="3.14.2", lib="/usr/lib64/freeunit/python3.14.unit.so"),),
    "php": (
        LanguageModule(version="8.5.1", lib="/usr/lib64/freeunit/php8.5.unit.so"),
        LanguageModule(version="8.4.9", lib="/usr/lib64/freeunit/php8.4.unit.so"),
    ),
}


def test_the_empty_default_is_an_alarm_even_without_snapshots() -> None:
    # The real-world case: no snapshot existed yet, and the real configuration
    # was only in conf.json, which the first write would have replaced.
    alarm = config_alarm(EMPTY_DEFAULT)
    assert alarm is not None
    assert alarm.empty_default


def test_the_empty_default_is_fine_when_the_last_snapshot_was_empty_too() -> None:
    assert config_alarm(EMPTY_DEFAULT, EMPTY_DEFAULT) is None


def test_a_configuration_much_smaller_than_the_newest_snapshot_is_an_alarm() -> None:
    big = {**REAL, "settings": {"http": {"static": {"mime_types": {"x": ["." + "a" * 400]}}}}}
    alarm = config_alarm({"listeners": {}}, big)
    assert alarm is not None
    assert not alarm.empty_default


def test_a_normal_configuration_is_no_alarm() -> None:
    assert config_alarm(REAL, REAL) is None
    assert config_alarm(REAL) is None


@pytest.mark.parametrize(
    ("app_type", "loaded"),
    [
        ("python", True),
        ("python 3", True),
        ("python 3.14", True),
        ("python3.14", True),
        ("python 3.1", False),  # 3.1 is not a prefix of 3.14 at a part boundary
        ("python 3.13", False),
        ("php 8.4", True),
        ("ruby 4.0", False),  # module built without this Ruby: unitd drops the config
        ("external", True),
        ("go", True),
        ("cobol", False),
    ],
)
def test_module_matching_follows_unitd(app_type: str, loaded: bool) -> None:
    assert module_loaded(app_type, MODULES) is loaded


def test_missing_modules_names_each_application() -> None:
    config = {
        "applications": {
            "tracker": {"type": "ruby 4.0"},
            "blog": {"type": "python 3.14"},
            "broken": "not an object",
        }
    }
    assert missing_modules(config, MODULES) == [("tracker", "ruby 4.0")]


def test_nothing_is_concluded_when_the_server_reports_no_modules() -> None:
    assert missing_modules({"applications": {"a": {"type": "ruby"}}}, None) == []
    assert missing_modules("nonsense", MODULES) == []
    assert missing_modules({"applications": []}, MODULES) == []
