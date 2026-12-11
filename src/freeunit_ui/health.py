"""Checks on the running server that no single request would reveal.

Two failures look harmless from the control API and are not:

* **unitd dropped its saved configuration.** When the configuration stored on
  disk is invalid at start-up - a language module that is no longer installed is
  enough - unitd logs it and runs its built-in empty default instead. The file
  stays on disk until the next successful change replaces it, so the first write
  through any client silently destroys the only copy of the real configuration.
* **An application names a language module that is not loaded.** That is the
  usual reason for the first failure, and a configuration in that state cannot be
  stored again either.

Both are reported, never acted on: unitd is the authority, the operator decides.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .unit.models import LanguageModule

#: What unitd runs when it has no usable saved configuration
#: (``nxt_controller_conf_default`` in FreeUnit 1.37).
EMPTY_DEFAULT: dict[str, Any] = {"listeners": {}, "routes": [], "applications": {}}

#: Types unitd runs without a loadable module.
_BUILT_IN = frozenset({"external", "go"})


@dataclass(frozen=True, slots=True)
class ConfigAlarm:
    """Why the running configuration may not be the one the operator thinks."""

    reason: str
    empty_default: bool


def _size(document: Any) -> int:
    return len(json.dumps(document, sort_keys=True, separators=(",", ":")))


def config_alarm(
    running: Any, newest_snapshot: Any = None, *, ratio: float = 0.25
) -> ConfigAlarm | None:
    """Say whether the running configuration looks like one unitd fell back to.

    Args:
        running: The configuration unitd is running now.
        newest_snapshot: The newest stored snapshot, if there is one.
        ratio: How much smaller than the newest snapshot counts as suspicious.

    Returns:
        An alarm, or ``None`` when nothing suggests a dropped configuration.
    """
    if running == EMPTY_DEFAULT:
        if newest_snapshot is not None and newest_snapshot == EMPTY_DEFAULT:
            return None
        return ConfigAlarm(
            reason=(
                "FreeUnit is running its built-in empty configuration. That is normal on a "
                "new installation - and it is also what unitd does when it rejects its "
                "saved configuration at start-up, for example because a language module "
                'is missing (its log then says "the previous configuration is invalid"). '
                "The saved file is still on disk until the next change replaces it."
            ),
            empty_default=True,
        )
    if newest_snapshot is None or not isinstance(newest_snapshot, dict):
        return None
    if _size(running) < ratio * _size(newest_snapshot):
        return ConfigAlarm(
            reason=(
                "The running configuration is much smaller than the newest snapshot. "
                "If nobody removed that much on purpose, unitd may have lost part of it."
            ),
            empty_default=False,
        )
    return None


def _split_type(app_type: str) -> tuple[str, str]:
    """Split an application type the way unitd does: name, then version prefix.

    The version starts after the first space, or at the first digit, so
    ``"python 3.14"`` and ``"python3.14"`` both name Python 3.14.
    """
    for index, char in enumerate(app_type):
        if char == " ":
            return app_type[:index], app_type[index + 1 :]
        if char.isdigit():
            return app_type[:index], app_type[index:]
    return app_type, ""


def _version_matches(version: str, prefix: str) -> bool:
    """Match like unitd's ``nxt_strvers_match``: a prefix ending on a version boundary."""
    if not prefix:
        return True
    if not version.startswith(prefix):
        return False
    if len(version) == len(prefix):
        return True
    return prefix[-1].isdigit() != version[len(prefix)].isdigit()


def module_loaded(app_type: str, modules: dict[str, tuple[LanguageModule, ...]]) -> bool:
    """Whether a loaded module would run an application of ``app_type``."""
    name, version = _split_type(app_type)
    if name in _BUILT_IN:
        return True
    return any(_version_matches(module.version, version) for module in modules.get(name, ()))


def missing_modules(
    config: Any, modules: dict[str, tuple[LanguageModule, ...]] | None
) -> list[tuple[str, str]]:
    """Return ``(application, type)`` for every application no loaded module runs.

    Empty when the server does not report its modules at all, since nothing can
    be concluded from their absence then.
    """
    if modules is None or not isinstance(config, dict):
        return []
    applications = config.get("applications")
    if not isinstance(applications, dict):
        return []
    return [
        (name, app["type"])
        for name, app in sorted(applications.items())
        if isinstance(app, dict)
        and isinstance(app.get("type"), str)
        and not module_loaded(app["type"], modules)
    ]
