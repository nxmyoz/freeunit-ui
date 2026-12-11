"""Tests for the health check run after a hook restarted an application."""

from __future__ import annotations

import httpx
import pytest

from freeunit_ui.hooks import Hook
from freeunit_ui.probe import SKIPPED, HealthResult, make_prober, probe

URL = "http://127.0.0.1:8004/healthz"


class FakeTime:
    """A clock that only moves when the probe sleeps, or a request takes time."""

    def __init__(self, request_cost: float = 0.0) -> None:
        """Start at an arbitrary point; each request advances by ``request_cost``."""
        self.now = 100.0
        self.slept: list[float] = []
        self.request_cost = request_cost

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _answers(*statuses: int, time: FakeTime | None = None) -> httpx.MockTransport:
    """Answer each request with the next status, repeating the last."""
    queue = list(statuses)

    def handler(request: httpx.Request) -> httpx.Response:
        if time is not None:
            time.now += time.request_cost
        status = queue.pop(0) if len(queue) > 1 else queue[0]
        return httpx.Response(status, text="body nobody reads")

    return httpx.MockTransport(handler)


def test_a_healthy_application_is_ok_at_once() -> None:
    time = FakeTime()
    result = probe(URL, timeout=20, transport=_answers(200), clock=time.clock, sleep=time.sleep)
    assert result == HealthResult("ok", 200, 0.0)
    assert time.slept == []


def test_it_keeps_asking_until_the_application_is_up() -> None:
    time = FakeTime()
    transport = _answers(502, 503, 204)
    result = probe(URL, timeout=20, transport=transport, clock=time.clock, sleep=time.sleep)
    assert result.status == "ok"
    assert result.http_status == 204
    assert time.slept == [0.5, 0.5]
    assert result.elapsed == pytest.approx(1.0)


def test_an_application_that_never_answers_2xx_fails_with_its_last_status() -> None:
    time = FakeTime()
    result = probe(URL, timeout=2, transport=_answers(500), clock=time.clock, sleep=time.sleep)
    assert result.status == "failed"
    assert result.http_status == 500
    assert result.elapsed == pytest.approx(2.0)


def test_a_redirect_is_not_followed_and_not_healthy() -> None:
    time = FakeTime()
    result = probe(URL, timeout=1, transport=_answers(302), clock=time.clock, sleep=time.sleep)
    assert (result.status, result.http_status) == ("failed", 302)


def test_nothing_listening_fails_without_a_status() -> None:
    time = FakeTime()

    def refuse(request: httpx.Request) -> httpx.Response:
        time.now += 0.1
        raise httpx.ConnectError("refused", request=request)

    result = probe(
        URL, timeout=1, transport=httpx.MockTransport(refuse), clock=time.clock, sleep=time.sleep
    )
    assert result.status == "failed"
    assert result.http_status is None


def test_a_slow_answer_counts_against_the_deadline() -> None:
    time = FakeTime(request_cost=0.75)
    result = probe(
        URL, timeout=2, transport=_answers(503, time=time), clock=time.clock, sleep=time.sleep
    )
    assert result.status == "failed"
    assert result.elapsed == pytest.approx(2.0)


def test_the_host_header_and_no_proxy() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    probe(URL, host="shop.example.org", timeout=1, transport=httpx.MockTransport(handler))
    assert seen[0].headers["Host"] == "shop.example.org"
    assert str(seen[0].url) == URL


def test_the_probe_ignores_proxy_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    assert probe(URL, timeout=1, transport=httpx.MockTransport(handler)).status == "ok"
    assert seen[0].url.host == "127.0.0.1"


def test_an_injected_transport_wins_over_a_socket() -> None:
    # Tests inject a transport; a hook's socket must not bypass it.
    result = probe(URL, uds="/nonexistent/shop.sock", timeout=1, transport=_answers(200))
    assert result == HealthResult("ok", 200, result.elapsed)


def _hook(**changes: object) -> Hook:
    values: dict[str, object] = {
        "name": "shop-deploy",
        "applications": frozenset({"shop"}),
        "token_sha256": "0" * 64,
    }
    values.update(changes)
    return Hook(**values)  # type: ignore[arg-type]


def test_a_hook_without_a_health_url_skips_the_check() -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise AssertionError("nothing should be requested")

    assert make_prober(httpx.MockTransport(fail))(_hook()) is SKIPPED


def test_a_hook_with_a_health_url_is_checked() -> None:
    prober = make_prober(_answers(200))
    result = prober(_hook(health_url=URL, health_host="shop.example.org", health_timeout=1.0))
    assert result.status == "ok"


def test_the_json_form() -> None:
    assert HealthResult("failed", 503, 1.23456).to_json() == {
        "status": "failed",
        "http_status": 503,
        "elapsed": 1.235,
    }
