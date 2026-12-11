"""Health check after a hook restarted an application.

unitd answers a restart once it has replaced the processes, which says nothing
about whether the new ones serve. A hook may name a URL to ask: it is requested
until it answers 2xx or the hook's ``health_timeout`` runs out, so an
application that takes a few seconds to come up is not reported as broken.

An application FreeUnit serves on a UNIX socket is asked through that socket
(the hook's ``health_socket``): the URL then only supplies the path and query.

Proxy environment variables are ignored, as for control traffic, and redirects
are not followed: a probe that ends up somewhere else has not checked this
application.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

import httpx

from .hooks import Hook

HealthStatus = Literal["ok", "failed", "skipped"]

#: Pause between attempts, and the longest a single attempt may take.
_INTERVAL = 0.5
_ATTEMPT_TIMEOUT = 5.0


@dataclass(frozen=True, slots=True)
class HealthResult:
    """How the health check after a restart went."""

    status: HealthStatus
    #: Status code of the last answer, if any came.
    http_status: int | None = None
    #: Seconds spent checking.
    elapsed: float = 0.0

    def to_json(self) -> dict[str, object]:
        """The form hooks answer with."""
        return {
            "status": self.status,
            "http_status": self.http_status,
            "elapsed": round(self.elapsed, 3),
        }


SKIPPED = HealthResult("skipped")

#: Runs the health check of a hook; injectable so tests need no listener.
Prober = Callable[[Hook], HealthResult]


def probe(
    url: str,
    *,
    host: str | None = None,
    uds: str | None = None,
    timeout: float,
    transport: httpx.BaseTransport | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> HealthResult:
    """Request ``url`` until it answers 2xx or ``timeout`` seconds have passed.

    Args:
        url: What to request.
        host: ``Host`` header to send instead of the URL's, for a virtual host
            reached through a loopback address or a socket.
        uds: Path of a UNIX socket to connect to; the URL's host then only
            names the default ``Host`` header.
        timeout: Total seconds to keep trying.
        transport: For tests; when given, ``uds`` is not used.
        clock: Monotonic clock, for tests.
        sleep: Pause between attempts, for tests.
    """
    headers = {"Host": host} if host else {}
    if transport is None and uds is not None:
        # trust_env=False here too: nothing from the environment (SSL_CERT_FILE
        # and the like) shapes a connection the hooks file alone describes.
        transport = httpx.HTTPTransport(uds=uds, trust_env=False)
    started = clock()
    deadline = started + timeout
    last_status: int | None = None
    with httpx.Client(
        transport=transport, trust_env=False, follow_redirects=False, headers=headers
    ) as client:
        while (remaining := deadline - clock()) > 0:
            code = _attempt(client, url, min(remaining, _ATTEMPT_TIMEOUT))
            if code is not None:
                last_status = code
                if 200 <= code < 300:
                    return HealthResult("ok", code, clock() - started)
            pause = min(_INTERVAL, deadline - clock())
            if pause > 0:
                sleep(pause)
    return HealthResult("failed", last_status, clock() - started)


def _attempt(client: httpx.Client, url: str, timeout: float) -> int | None:
    """One request: its status code, or ``None`` when nothing answered."""
    try:
        # Streamed and never read: the status is the answer, and a body of any
        # size must not be pulled into this process.
        with client.stream("GET", url, timeout=timeout) as response:
            return response.status_code
    except httpx.HTTPError:
        return None  # not up yet, or not answering: the caller tries again


def make_prober(transport: httpx.BaseTransport | None = None) -> Prober:
    """A prober running each hook's own check, or skipping it when there is none."""

    def run(hook: Hook) -> HealthResult:
        if hook.health_url is None:
            return SKIPPED
        return probe(
            hook.health_url,
            host=hook.health_host,
            uds=hook.health_socket,
            timeout=hook.health_timeout,
            transport=transport,
        )

    return run
