"""Deploy requests: what a hook may ask for, how it is handed over, what became of it.

This interface does not deploy. A hook with ``deploy = true`` may ask for one of
its applications to be deployed at a git ref; the request is written into a
spool directory, and a separate service running as root reads it from there,
checks it again, resolves the ref in the host's own repository, deploys, and
writes a status file back. The two sides meet only in the spool::

    <spool>/requests/  root:freeunit-ui 0730  this service creates files; cannot list or read
    <spool>/status/    root:freeunit-ui 0750  the queue writes <id>.json (0640); this reads it

A request is created as ``requests/<id>.json.tmp`` (``O_CREAT|O_EXCL``, 0640),
flushed to disk and renamed to ``requests/<id>.json``, so the queue never sees
half of one. Its content is exactly these keys, compact, at most 4096 bytes::

    {"version":1,"id":"<32 hex>","app":"shop","ref":"refs/tags/v1.2.3",
     "hook":"shop-deploy","requested_at":"2026-12-11T10:00:00Z","peer_uid":1003}

The last request per application - for the rate limit and the overview - and
the requests each hook had accepted - so a poll can answer "queued" before the
queue has written anything - live in the state file ``restarts.py`` manages, in
sections of their own.
"""

from __future__ import annotations

import json
import os
import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .restarts import StateFile, seconds_left

#: A full branch or tag ref; further limits are in :func:`check_ref`.
_REF = re.compile(r"refs/(heads|tags)/[A-Za-z0-9._/+-]+")
MAX_REF = 200

#: Request ids: 128 random bits, lower-case hex, as they appear in file names.
REQUEST_ID = re.compile(r"[0-9a-f]{32}")

FORMAT_VERSION = 1
MAX_REQUEST_BYTES = 4096
#: A status file larger than this is not read; the queue keeps only a log tail.
MAX_STATUS_BYTES = 1 << 20
#: Accepted requests remembered per hook, for "queued" answers.
ACCEPTED_PER_HOOK = 200

QUEUED = "queued"
#: States after which nothing more happens to a request.
FINAL_STATES = frozenset({"succeeded", "failed", "rejected"})
_TROUBLED_STATES = frozenset({"failed", "rejected"})

#: Sections of the state file.
_LAST = "deploys"
_ACCEPTED = "deploy_requests"


class InvalidRefError(ValueError):
    """A ref this interface will not hand to the queue."""


class SpoolUnavailableError(RuntimeError):
    """The spool directory is missing, or this process may not use it."""


class StatusUnreadableError(RuntimeError):
    """A status file exists but is not a JSON object of reasonable size."""


def check_ref(value: Any) -> str:
    """Return ``value`` if it is a full branch or tag ref the queue may be asked for.

    Beyond the pattern, the parts of git's own rules a caller could trip over
    here: no ``..``, no ``//``, no component starting with ``.`` or ending in
    ``.lock``, and no trailing ``/`` or ``.``. Whether the ref exists, and
    whether the application may be deployed from it, is the queue's question.

    Raises:
        InvalidRefError: It is not such a ref.
    """
    if not isinstance(value, str):
        msg = "'ref' must be a string, a full ref such as refs/tags/v1.2.3."
        raise InvalidRefError(msg)
    if len(value) > MAX_REF:
        msg = f"'ref' is longer than {MAX_REF} characters."
        raise InvalidRefError(msg)
    if not _REF.fullmatch(value):
        msg = (
            "'ref' must be refs/heads/<branch> or refs/tags/<tag>, in letters, digits and . _ / + -"
        )
        raise InvalidRefError(msg)
    parts = value.split("/")
    if (
        ".." in value
        or "//" in value
        or value.endswith(("/", "."))
        or any(part.startswith(".") or part.endswith(".lock") for part in parts)
    ):
        msg = (
            "'ref' must not contain '..' or '//', end in '/' or '.', or have a part "
            "starting with '.' or ending in '.lock'."
        )
        raise InvalidRefError(msg)
    return value


def new_request_id() -> str:
    """A fresh request id: 128 random bits as 32 lower-case hex digits."""
    return secrets.token_hex(16)


def _zulu(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class DeployRequest:
    """One request, as it goes into the spool."""

    id: str
    app: str
    ref: str
    hook: str
    requested_at: datetime
    #: The local account on the other end of the hooks socket, when known.
    peer_uid: int | None = None

    def encode(self) -> bytes:
        """The request file's content: exactly these keys, compact, ASCII.

        Raises:
            ValueError: It would exceed the spool's size limit. The hooks file
                bounds application names so that this cannot happen.
        """
        document = {
            "version": FORMAT_VERSION,
            "id": self.id,
            "app": self.app,
            "ref": self.ref,
            "hook": self.hook,
            "requested_at": _zulu(self.requested_at),
            "peer_uid": self.peer_uid,
        }
        data = json.dumps(document, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        if len(data) > MAX_REQUEST_BYTES:
            msg = f"A deploy request may be at most {MAX_REQUEST_BYTES} bytes; this is {len(data)}."
            raise ValueError(msg)
        return data


@dataclass(frozen=True, slots=True)
class Status:
    """A status file the queue wrote: its bytes as they are, and what they say."""

    raw: bytes
    document: dict[str, Any]

    @property
    def app(self) -> Any:
        """The application the queue says the request was for."""
        return self.document.get("app")

    @property
    def state(self) -> str | None:
        """``running``, ``succeeded``, ``failed`` or ``rejected``; ``None`` if it says none."""
        state = self.document.get("state")
        return state if isinstance(state, str) else None


class Spool:
    """The spool directory shared with the deploy queue."""

    def __init__(self, directory: Path) -> None:
        """Configure the spool without touching the filesystem yet."""
        self._dir = directory

    @property
    def requests(self) -> Path:
        """Where new requests go."""
        return self._dir / "requests"

    @property
    def statuses(self) -> Path:
        """Where the queue reports on them."""
        return self._dir / "status"

    def submit(self, request: DeployRequest) -> Path:
        """Write ``request`` where the queue picks it up, all or nothing.

        Raises:
            SpoolUnavailableError: The directory is missing or not writable, or
                the write failed; no request file is left behind.
        """
        data = request.encode()
        staging = self.requests / f"{request.id}.json.tmp"
        final = self.requests / f"{request.id}.json"
        try:
            fd = os.open(
                staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o640
            )
        except OSError as exc:
            msg = f"Cannot create a deploy request in {self.requests}: {exc.strerror or exc}"
            raise SpoolUnavailableError(msg) from exc
        try:
            with os.fdopen(fd, "wb") as handle:
                # Exactly 0640, whatever the umask: root reads it, nobody else needs to.
                os.fchmod(handle.fileno(), 0o640)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.rename(staging, final)
        except OSError as exc:
            # Only the staging file is ours to remove: O_EXCL made sure we created it.
            with suppress(OSError):
                staging.unlink()
            msg = f"Cannot write a deploy request in {self.requests}: {exc.strerror or exc}"
            raise SpoolUnavailableError(msg) from exc
        return final

    def status(self, request_id: str) -> Status | None:
        """The queue's status file for ``request_id``, or ``None`` while there is none.

        ``request_id`` must already have been checked against :data:`REQUEST_ID`.

        Raises:
            SpoolUnavailableError: The file exists but may not be read.
            StatusUnreadableError: It is too large, or not a JSON object.
        """
        path = self.statuses / f"{request_id}.json"
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return None
        except OSError as exc:
            msg = f"Cannot read the status of deploy request {request_id}: {exc.strerror or exc}"
            raise SpoolUnavailableError(msg) from exc
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(MAX_STATUS_BYTES + 1)
        if len(raw) > MAX_STATUS_BYTES:
            msg = f"The status of deploy request {request_id} is over {MAX_STATUS_BYTES} bytes."
            raise StatusUnreadableError(msg)
        try:
            document = json.loads(raw)
        except ValueError:
            document = None
        if not isinstance(document, dict):
            msg = f"The status of deploy request {request_id} is not a JSON object."
            raise StatusUnreadableError(msg)
        return Status(raw=raw, document=document)

    def state_of(self, request_id: str, application: str) -> str | None:
        """What became of a request, in one word, for a page; ``None`` if unknown.

        ``queued`` while the queue has written nothing about it.
        """
        try:
            status = self.status(request_id)
        except (SpoolUnavailableError, StatusUnreadableError):
            return None
        if status is None:
            return QUEUED
        return status.state if status.app == application else None


@dataclass(frozen=True, slots=True)
class DeployRecord:
    """A request this service wrote into the spool."""

    id: str
    app: str
    ref: str
    hook: str
    at: datetime

    def blocks_for(self, min_interval: int, now: datetime) -> int | None:
        """Seconds until another request for this application is allowed, or ``None``."""
        return seconds_left(self.at, min_interval, now)

    def to_json(self) -> dict[str, Any]:
        """The stored form."""
        return {
            "id": self.id,
            "app": self.app,
            "ref": self.ref,
            "hook": self.hook,
            "at": self.at.isoformat(),
        }

    @classmethod
    def from_json(cls, data: Any) -> DeployRecord | None:
        """Decode a stored record, or ``None`` when it is not one."""
        if not isinstance(data, dict):
            return None
        values = [data.get(key) for key in ("id", "app", "ref", "hook", "at")]
        strings = [value for value in values if isinstance(value, str)]
        if len(strings) != len(values):
            return None
        request_id, app, ref, hook, at = strings
        if not REQUEST_ID.fullmatch(request_id):
            return None
        try:
            when = datetime.fromisoformat(at)
        except ValueError:
            return None
        if when.tzinfo is None:
            return None
        return cls(id=request_id, app=app, ref=ref, hook=hook, at=when.astimezone(UTC))


@dataclass(slots=True)
class DeployState:
    """The deploy sections of the state file."""

    #: The newest request for each application.
    last: dict[str, DeployRecord] = field(default_factory=dict)
    #: Requests each hook had accepted, oldest first, at most ACCEPTED_PER_HOOK.
    accepted: dict[str, list[DeployRecord]] = field(default_factory=dict)

    def accept(self, record: DeployRecord) -> None:
        """Remember ``record`` as its application's newest request, and its hook's."""
        self.last[record.app] = record
        kept = [*self.accepted.get(record.hook, []), record]
        self.accepted[record.hook] = kept[-ACCEPTED_PER_HOOK:]

    def copy(self) -> DeployState:
        """A copy that later changes to this one do not reach."""
        return DeployState(
            dict(self.last), {hook: list(records) for hook, records in self.accepted.items()}
        )


@dataclass(frozen=True, slots=True)
class ShownDeploy:
    """The last deploy request of an application, as a page shows it."""

    record: DeployRecord
    #: From the queue's status file; ``queued`` before it wrote one, ``None`` if unknown.
    state: str | None

    @property
    def result(self) -> str:
        """The state, in words."""
        return self.state or "status unknown"

    @property
    def troubled(self) -> bool:
        """Whether it needs a look: the queue failed or refused it."""
        return self.state in _TROUBLED_STATES


class DeployLog(StateFile):
    """The deploy sections of the state file ``restarts.json``."""

    def read(self) -> DeployState:
        """Both sections, without locking; a damaged file reads as empty."""
        return self._decode(self.load())

    def accepted(self, hook: str, request_id: str) -> DeployRecord | None:
        """The request ``request_id`` if ``hook`` was the one that made it."""
        for record in self.read().accepted.get(hook, []):
            if record.id == request_id:
                return record
        return None

    @staticmethod
    def _decode(document: dict[str, Any]) -> DeployState:
        state = DeployState()
        last = document.get(_LAST)
        if isinstance(last, dict):
            for app, data in last.items():
                record = DeployRecord.from_json(data)
                if record is not None and record.app == app:
                    state.last[app] = record
        accepted = document.get(_ACCEPTED)
        if isinstance(accepted, dict):
            for hook, entries in accepted.items():
                if not isinstance(entries, list):
                    continue
                records = [DeployRecord.from_json(data) for data in entries]
                kept = [r for r in records if r is not None and r.hook == hook]
                state.accepted[hook] = kept[-ACCEPTED_PER_HOOK:]
        return state

    @contextmanager
    def transaction(self) -> Iterator[DeployState]:
        """Hold the state file's lock, yield the deploy sections, store them if changed.

        The same lock the restart state takes, since it is the same file.

        Raises:
            StateFileError: The directory, lock or file could not be used.
        """
        with self.locked() as document:
            state = self._decode(document)
            before = state.copy()
            yield state
            if state != before:
                document[_LAST] = {app: state.last[app].to_json() for app in sorted(state.last)}
                document[_ACCEPTED] = {
                    hook: [record.to_json() for record in state.accepted[hook]]
                    for hook in sorted(state.accepted)
                }

    def shown(self, spool: Spool) -> dict[str, ShownDeploy]:
        """The last request of each application, with the queue's word on it."""
        return {
            app: ShownDeploy(record, spool.state_of(record.id, app))
            for app, record in self.read().last.items()
        }
