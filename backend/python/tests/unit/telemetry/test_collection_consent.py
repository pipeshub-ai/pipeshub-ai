"""Where recording waits for consent (``COLLECTION_NEEDS_CONSENT`` in ``app.edition``),
telemetry collects only when the deployment flag is on AND an admin switched Data
Collection on: nothing may be recorded that the admin cannot see or stop. Where it
does not, the switch only starts and stops the push."""

import asyncio
from collections.abc import Iterator
from typing import NoReturn
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.plugins.telemetry import flag
from app.plugins.telemetry_push import pusher as pusher_module
from app.plugins.telemetry.backend import PrometheusBackend
from app.plugins.telemetry.event_buffer import event_buffer, record_event
from app.plugins.telemetry.middleware import MetricsMiddleware
from app.plugins.telemetry_push.pusher import MetricsPusher


@pytest.fixture(autouse=True)
def _recording_waits_for_consent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Most tests here describe the gated build; ``app.edition`` says whether this build is one."""
    monkeypatch.setattr(flag, "COLLECTION_NEEDS_CONSENT", True)
    monkeypatch.setattr(pusher_module, "COLLECTION_NEEDS_CONSENT", True)


@pytest.fixture(autouse=True)
def _consent_back_on() -> Iterator[None]:
    yield
    flag.set_collection_consent(True)
    event_buffer.drain()


@pytest.mark.parametrize(
    ("flag_value", "consent", "expected"),
    [("true", True, True), ("true", False, False), ("false", True, False), ("false", False, False)],
)
def test_collecting_needs_both_the_flag_and_the_consent(monkeypatch, flag_value, consent, expected) -> None:
    monkeypatch.setenv(flag.TELEMETRY_COLLECTION_FLAG, flag_value)
    flag.set_collection_consent(consent)
    assert flag.telemetry_collecting() is expected


def test_no_metric_is_recorded_while_consent_is_off_and_again_once_on() -> None:
    backend = PrometheusBackend()
    counter = backend.counter("consent_test_total", "h", ["k"])
    gauge = backend.gauge("consent_test_gauge", "h", ["k"])
    histogram = backend.histogram("consent_test_seconds", "h", ["k"], [1.0])

    flag.set_collection_consent(False)
    counter.inc("a")
    gauge.set("a", value=5)
    histogram.observe("a", value=0.5)
    assert 'k="a"' not in backend.serialize()

    flag.set_collection_consent(True)
    counter.inc("a")
    assert 'consent_test_total{k="a"} 1.0' in backend.serialize()


def test_events_are_dropped_while_consent_is_off() -> None:
    flag.set_collection_consent(False)
    record_event("search_performed")
    assert event_buffer.size() == 0


def test_an_event_that_raced_the_opt_out_is_not_kept() -> None:
    # It passed record_event's check while collecting, then reached the buffer after the opt-out.
    flag.set_collection_consent(True)
    event_buffer.switch_off()

    event_buffer.enqueue({"event": "late"})

    assert event_buffer.drain() == []


def _http_scope() -> dict:
    return {"type": "http", "method": "GET", "path": "/api/v1/x", "headers": [], "query_string": b"", "state": {}}


async def _serve_one(monkeypatch: pytest.MonkeyPatch, consent: bool) -> MagicMock:
    """One request through the raw-ASGI middleware with the deployment flag on; returns (inner app called, HTTP_REQUESTS mock)."""
    monkeypatch.setenv(flag.TELEMETRY_COLLECTION_FLAG, "true")
    flag.set_collection_consent(consent)
    called = []

    async def inner(scope, receive, send) -> None:
        called.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    middleware = MetricsMiddleware(app=inner, service_name="query")
    sent = []

    async def send(message) -> None:
        sent.append(message["type"])

    with patch("app.plugins.telemetry.middleware.HTTP_REQUESTS") as requests, patch("app.plugins.telemetry.middleware.HTTP_REQUEST_DURATION"):
        await middleware(_http_scope(), AsyncMock(), send)
    assert called == ["/api/v1/x"] and sent == ["http.response.start", "http.response.body"]
    return requests


async def test_requests_pass_through_unrecorded_while_consent_is_off(monkeypatch) -> None:
    requests = await _serve_one(monkeypatch, consent=False)
    requests.inc.assert_not_called()


async def test_requests_are_recorded_once_consent_is_on(monkeypatch) -> None:
    """Control for the test above: with the flag and the switch on, the same request is counted."""
    requests = await _serve_one(monkeypatch, consent=True)
    requests.inc.assert_called_once()


async def _one_tick(pusher: MetricsPusher) -> None:
    async def stop(_seconds: float) -> NoReturn:
        raise asyncio.CancelledError

    with patch("app.plugins.telemetry_push.pusher.asyncio.sleep", stop), pytest.raises(asyncio.CancelledError):
        await pusher._run()


def _pusher(consent: str) -> MetricsPusher:
    config = MagicMock()
    config.get_config = AsyncMock(return_value={
        "serverUrl": "http://collector/collect-metrics", "installId": "i", "apiKey": "k",
        "appVersion": "1", "pushIntervalMs": "300000", "enableMetricCollection": consent,
    })
    pusher = MetricsPusher(config, "query", MagicMock())
    pusher._push = AsyncMock()
    pusher._ship_events = AsyncMock()
    return pusher


async def test_switching_off_stops_collection_and_discards_what_was_held() -> None:
    flag.set_collection_consent(True)
    record_event("gathered_while_on")
    pusher = _pusher("false")

    await _one_tick(pusher)

    assert flag.telemetry_collecting() is False
    assert event_buffer.size() == 0
    pusher._push.assert_not_called()


async def test_switching_on_starts_collection_and_pushing(monkeypatch: pytest.MonkeyPatch) -> None:
    # Names the push wherever the edition has no default; where it has one, the stored URL wins.
    monkeypatch.setenv("METRICS_SERVER_URL", "http://collector/collect-metrics")
    flag.set_collection_consent(False)
    pusher = _pusher("true")

    await _one_tick(pusher)

    assert flag.telemetry_collecting() is True
    pusher._push.assert_awaited_once()


async def test_consent_is_read_every_few_seconds_not_once_per_push_interval() -> None:
    pusher = _pusher("true")
    slept: list[float] = []

    async def record_sleep(seconds: float) -> NoReturn:
        slept.append(seconds)
        raise asyncio.CancelledError

    with patch("app.plugins.telemetry_push.pusher.asyncio.sleep", record_sleep), pytest.raises(asyncio.CancelledError):
        await pusher._run()

    assert slept == [5.0]


async def test_switching_off_sends_nothing() -> None:
    """An opt-out discards what was gathered; it must not push it first."""
    flag.set_collection_consent(True)
    record_event("gathered_while_on")
    pusher = _pusher("false")

    with patch("app.plugins.telemetry_push.pusher.aiohttp.ClientSession") as session:
        await _one_tick(pusher)

    session.assert_not_called()
    pusher._push.assert_not_called()
    pusher._ship_events.assert_not_called()


async def test_the_first_push_after_an_opt_in_carries_the_consent_gauge(monkeypatch: pytest.MonkeyPatch) -> None:
    # Names the push wherever the edition has no default; where it has one, the stored URL wins.
    monkeypatch.setenv("METRICS_SERVER_URL", "http://collector/collect-metrics")
    monkeypatch.setenv(flag.TELEMETRY_COLLECTION_FLAG, "true")
    backend = PrometheusBackend()
    gauge = backend.gauge("pipeshub_metric_collection_enabled", "h", ["service"])
    flag.set_collection_consent(False)
    pusher = _pusher("true")
    seen: list[str] = []
    pusher._push = AsyncMock(side_effect=lambda _cfg: seen.append(backend.serialize()))

    with patch(
        "app.plugins.telemetry_push.pusher.set_metric_collection_enabled",
        lambda service, enabled: gauge.set(service, value=1 if enabled else 0),
    ):
        await _one_tick(pusher)

    assert seen
    assert 'pipeshub_metric_collection_enabled{service="query"} 1.0' in seen[0]


async def test_switching_off_discards_a_usage_batch_held_for_a_resend() -> None:
    pusher = _pusher("false")
    pusher._usage.discard = MagicMock()

    await _one_tick(pusher)

    pusher._usage.discard.assert_called_once()


async def test_a_push_waits_for_its_interval_while_the_switch_is_read_each_poll() -> None:
    pusher = _pusher("true")
    polls = [None, asyncio.CancelledError]

    with patch("app.plugins.telemetry_push.pusher.asyncio.sleep", AsyncMock(side_effect=polls)), pytest.raises(asyncio.CancelledError):
        await pusher._run()

    pusher._push.assert_awaited_once()  # two polls, one push: the interval is 300 s


def test_without_the_gate_recording_follows_the_flag_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(flag, "COLLECTION_NEEDS_CONSENT", False)
    monkeypatch.setenv(flag.TELEMETRY_COLLECTION_FLAG, "true")
    flag.set_collection_consent(False)

    assert flag.telemetry_collecting() is True


async def test_without_the_gate_switching_off_stops_the_push_and_keeps_what_was_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(flag, "COLLECTION_NEEDS_CONSENT", False)
    monkeypatch.setattr(pusher_module, "COLLECTION_NEEDS_CONSENT", False)
    record_event("gathered_while_on")
    pusher = _pusher("false")

    await _one_tick(pusher)

    assert event_buffer.size() == 1
    pusher._push.assert_not_called()
    pusher._ship_events.assert_not_called()
