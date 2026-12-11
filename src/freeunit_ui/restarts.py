"""The last restart of each application, shared by every process.

Deploy hooks are rate limited per application, and the limit has to hold
whichever gunicorn worker - or whichever of the interface and the hooks service
- answers the next request. So the state lives in one small JSON file next to
the snapshots, read and rewritten under an ``flock``, and replaced atomically so
a reader never sees half of it::

    {"version": 1, "applications": {"shop": {"at": "2026-12-11T10:00:00.123456+00:00",
     "via": "hook:shop-deploy", "outcome": "restarted", "health": "ok"}}}

Only restarts that happened, or may have, are recorded: ``outcome`` is
``restarted`` or ``outcome unknown``. A refused attempt changes nothing on the
server, and goes to the audit log only.

The file is shared with deploy requests (``deploys.py``), which keep sections
of their own in it. :class:`StateFile` is the file, its lock and its atomic
replacement; each section belongs to one class and is written back only when
that class changed it, so neither drops what the other stored.
"""

from __future__ import annotations

import copy
import fcntl
import json
import logging
import math
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

FILENAME = "restarts.json"
_LOCK = ".restarts.lock"
_STAGING = ".restarts.json.tmp"
_VERSION = 1

#: Outcomes after which an application may have restarted, and so count
#: towards the rate limit.
RESTARTED = "restarted"
OUTCOME_UNKNOWN = "outcome unknown"

_HEALTH_WORDS = {"ok": "healthy", "failed": "health check failed", "skipped": "no health check"}

_log = logging.getLogger(__name__)


def seconds_left(at: datetime, min_interval: int, now: datetime) -> int | None:
    """Seconds until ``min_interval`` has passed since ``at``, or ``None`` if it has.

    A timestamp in the future means the clock went backwards; that is no
    reason to refuse a deploy, so it does not count.
    """
    age = (now - at).total_seconds()
    if age < 0 or age >= min_interval:
        return None
    return max(1, math.ceil(min_interval - age))


class StateFileError(RuntimeError):
    """The state file could not be locked, read or written."""


#: The name the restart code has always caught; the same class.
RestartLogError = StateFileError


@dataclass(frozen=True, slots=True)
class LastRestart:
    """The most recent restart of one application."""

    at: datetime
    #: ``hook:<name>`` or ``ui:<identity>``.
    via: str
    outcome: str
    #: ``ok``, ``failed`` or ``skipped``; ``None`` while a health check runs.
    health: str | None = None

    def blocks_for(self, min_interval: int, now: datetime) -> int | None:
        """Seconds until another restart is allowed, or ``None`` if it is now."""
        if self.outcome not in (RESTARTED, OUTCOME_UNKNOWN):
            return None
        return seconds_left(self.at, min_interval, now)

    @property
    def result(self) -> str:
        """How it ended, in words, for the interface."""
        if self.outcome != RESTARTED:
            return self.outcome
        return _HEALTH_WORDS.get(self.health or "", "health check pending")

    @property
    def troubled(self) -> bool:
        """Whether it needs a look: a failed health check, or an unknown outcome."""
        return self.outcome != RESTARTED or self.health == "failed"

    def to_json(self) -> dict[str, Any]:
        """The stored form."""
        data = asdict(self)
        data["at"] = self.at.isoformat()
        return data

    @classmethod
    def from_json(cls, data: Any) -> LastRestart | None:
        """Decode a stored entry, or ``None`` when it is not one."""
        if not isinstance(data, dict):
            return None
        at, via, outcome, health = (data.get(k) for k in ("at", "via", "outcome", "health"))
        if not (isinstance(at, str) and isinstance(via, str) and isinstance(outcome, str)):
            return None
        try:
            when = datetime.fromisoformat(at)
        except ValueError:
            return None
        if when.tzinfo is None:
            return None
        return cls(
            at=when.astimezone(UTC),
            via=via,
            outcome=outcome,
            health=health if isinstance(health, str) else None,
        )


class StateFile:
    """``restarts.json`` in a state directory: one JSON document, one lock."""

    def __init__(self, directory: Path) -> None:
        """Configure the file without touching the filesystem yet."""
        self._dir = directory

    @property
    def path(self) -> Path:
        """The state file."""
        return self._dir / FILENAME

    def load(self) -> dict[str, Any]:
        """The whole document, without locking.

        The file is only ever replaced whole, so an unlocked read sees either
        the old or the new version. A missing, unreadable or damaged file reads
        as empty: its readers feed columns on a page, which must not fail over it.
        """
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            _log.warning("cannot read %s: %s", self.path, exc)
            return {}
        try:
            document = json.loads(text)
        except ValueError:
            _log.warning("ignoring damaged state in %s", self.path)
            return {}
        return document if isinstance(document, dict) else {}

    @contextmanager
    def locked(self) -> Iterator[dict[str, Any]]:
        """Hold the lock, yield the whole document, and store it if it changed.

        Every process of the installation takes the same ``flock``, so a check
        made inside ("was this restarted in the last 30 seconds?") still holds
        when the change it guards is recorded. Nothing is stored when the body
        raises.

        Raises:
            StateFileError: The directory, lock or file could not be used.
        """
        try:
            self._dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(self._dir / _LOCK, os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as exc:
            msg = f"Cannot lock the state in {self._dir}: {exc}"
            raise StateFileError(msg) from exc
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            document = self.load()
            before = copy.deepcopy(document)
            yield document
            if document != before:
                self._write(document)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _write(self, document: dict[str, Any]) -> None:
        """Replace the file atomically. Called with the lock held."""
        document["version"] = _VERSION
        staging = self._dir / _STAGING
        try:
            staging.unlink(missing_ok=True)
            fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(document, handle, indent=1, sort_keys=True)
            os.replace(staging, self.path)
        except OSError as exc:
            msg = f"Cannot write the state {self.path}: {exc}"
            raise StateFileError(msg) from exc


class RestartLog(StateFile):
    """The ``applications`` section of the state file: the last restart of each."""

    def read(self) -> dict[str, LastRestart]:
        """Every recorded restart, keyed by application, without locking."""
        return self._decode(self.load())

    @staticmethod
    def _decode(document: dict[str, Any]) -> dict[str, LastRestart]:
        entries = document.get("applications")
        if not isinstance(entries, dict):
            return {}
        found: dict[str, LastRestart] = {}
        for name, data in entries.items():
            entry = LastRestart.from_json(data)
            if isinstance(name, str) and entry is not None:
                found[name] = entry
        return found

    @contextmanager
    def transaction(self) -> Iterator[dict[str, LastRestart]]:
        """Hold the lock, yield the entries, and store them if they changed.

        Raises:
            StateFileError: The directory, lock or file could not be used.
        """
        with self.locked() as document:
            entries = self._decode(document)
            before = dict(entries)
            yield entries
            if entries != before:
                document["applications"] = {
                    name: entries[name].to_json() for name in sorted(entries)
                }

    def record(self, application: str, entry: LastRestart) -> None:
        """Store ``entry`` as the last restart of ``application``.

        Raises:
            StateFileError: The state could not be written.
        """
        with self.transaction() as entries:
            entries[application] = entry

    def settle(self, application: str, entry: LastRestart, health: str) -> None:
        """Fill in the health result of ``entry``, unless a newer restart replaced it.

        Raises:
            StateFileError: The state could not be written.
        """
        with self.transaction() as entries:
            current = entries.get(application)
            if current is not None and (current.at, current.via) == (entry.at, entry.via):
                entries[application] = replace(current, health=health)
