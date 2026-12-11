"""Wiring shared between the application factory and the web layer.

Keeping the registry key and its accessor here rather than in ``app`` means the
web layer does not import the application factory, which would be a cycle.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from flask import current_app

if TYPE_CHECKING:
    from collections.abc import Callable

    from .deploys import DeployLog, Spool
    from .hooks import HookSet
    from .probe import Prober
    from .restarts import RestartLog
    from .settings import Settings
    from .snapshots import SnapshotStore
    from .unit import UnitClient, UnitRestartClient, UnitWriteClient

#: Key under which the control API client factory is stored on ``app.extensions``.
CLIENT_FACTORY_KEY = "freeunit_ui.client_factory"

#: Key under which the write-capable client factory is stored, when writes are enabled.
WRITE_CLIENT_FACTORY_KEY = "freeunit_ui.write_client_factory"

#: Key under which the snapshot store is stored, when writes are enabled.
SNAPSHOT_STORE_KEY = "freeunit_ui.snapshots"

#: Key under which the restart-only client factory is stored, when hooks are enabled.
RESTART_CLIENT_FACTORY_KEY = "freeunit_ui.restart_client_factory"

#: Key under which the hook definitions are stored, when hooks are enabled.
HOOKS_KEY = "freeunit_ui.hooks"

#: Key under which the health prober is stored, when hooks are enabled.
PROBER_KEY = "freeunit_ui.prober"

#: Key under which the restart state is stored; always present.
RESTART_LOG_KEY = "freeunit_ui.restarts"

#: Key under which the deploy request state is stored; always present.
DEPLOY_LOG_KEY = "freeunit_ui.deploys"

#: Key under which the deploy spool is stored; always present.
SPOOL_KEY = "freeunit_ui.spool"

#: Key under which the resolved settings are stored in ``app.config``.
SETTINGS_KEY = "SETTINGS"


def get_client() -> UnitClient:
    """Build a control API client using the factory registered on the app."""
    factory: Callable[[], UnitClient] = current_app.extensions[CLIENT_FACTORY_KEY]
    return factory()


def get_settings() -> Settings:
    """Return the settings the current application was built with."""
    settings: Settings = current_app.config[SETTINGS_KEY]
    return settings


def get_write_client() -> UnitWriteClient:
    """Build a write-capable control API client.

    Raises:
        RuntimeError: Writes are disabled. Reaching this means a write view was
            registered without ``enable_writes``, which would be a bug rather
            than a configuration mistake.
    """
    factory: Callable[[], UnitWriteClient] | None = current_app.extensions.get(
        WRITE_CLIENT_FACTORY_KEY
    )
    if factory is None:
        msg = "Writes are disabled; no write client is configured."
        raise RuntimeError(msg)
    return factory()


def get_snapshots() -> SnapshotStore:
    """Return the snapshot store.

    Raises:
        RuntimeError: Writes are disabled, so no store was configured.
    """
    store: SnapshotStore | None = current_app.extensions.get(SNAPSHOT_STORE_KEY)
    if store is None:
        msg = "Writes are disabled; no snapshot store is configured."
        raise RuntimeError(msg)
    return store


def get_restart_log() -> RestartLog:
    """Return the shared record of the last restart of each application."""
    log: RestartLog = current_app.extensions[RESTART_LOG_KEY]
    return log


def get_deploy_log() -> DeployLog:
    """Return the shared record of deploy requests: the last per application, and per hook."""
    log: DeployLog = current_app.extensions[DEPLOY_LOG_KEY]
    return log


def get_spool() -> Spool:
    """Return the spool directory deploy requests are handed over in."""
    spool: Spool = current_app.extensions[SPOOL_KEY]
    return spool


def _hooks_part(key: str) -> Any:
    value = current_app.extensions.get(key)
    if value is None:
        msg = "Hooks are disabled; nothing for them is configured."
        raise RuntimeError(msg)
    return value


def get_hooks() -> HookSet:
    """Return the hook definitions.

    Raises:
        RuntimeError: Hooks are disabled, so none were loaded.
    """
    hooks: HookSet = _hooks_part(HOOKS_KEY)
    return hooks


def get_restart_client() -> UnitRestartClient:
    """Build a client that can read and restart applications, and nothing else.

    Raises:
        RuntimeError: Hooks are disabled.
    """
    factory: Callable[[], UnitRestartClient] = _hooks_part(RESTART_CLIENT_FACTORY_KEY)
    return factory()


def get_prober() -> Prober:
    """Return the health prober hooks run after a restart.

    Raises:
        RuntimeError: Hooks are disabled.
    """
    prober: Prober = _hooks_part(PROBER_KEY)
    return prober
