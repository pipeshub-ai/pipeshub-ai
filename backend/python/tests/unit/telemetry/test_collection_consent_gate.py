"""Recording follows the telemetry flag and, where the build asks for it, the admin's Data Collection switch.

``COLLECTION_NEEDS_CONSENT`` (``app.edition``) decides whether recording waits for the switch. Each behaviour is
covered with it off (what this build ships) and on.
"""

import asyncio
import threading
from collections.abc import Iterator
from contextlib import ExitStack, suppress
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.edition import COLLECTION_NEEDS_CONSENT, METRICS_CONSENT_DEFAULT
from app.plugins.telemetry import flag
from app.plugins.telemetry.backend import PrometheusBackend
from app.plugins.telemetry.event_buffer import EventBuffer, event_buffer, record_event
from app.plugins.telemetry.flag import set_collection_consent, telemetry_collecting
from app.plugins.telemetry.middleware import MetricsMiddleware
from app.plugins.telemetry_push.pusher import MetricsPusher


@pytest.fixture(autouse=True)
def _consent_restored(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(flag.TELEMETRY_COLLECTION_FLAG, raising=False)
    monkeypatch.setattr(flag, "USAGE_DATA_DEFAULT_ENABLED", True)
    set_collection_consent(METRICS_CONSENT_DEFAULT)
    yield
    set_collection_consent(METRICS_CONSENT_DEFAULT)
    event_buffer.drain()


@pytest.fixture
def needs_consent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(flag, "COLLECTION_NEEDS_CONSENT", True)


@pytest.fixture
def pusher_needs_consent(monkeypatch: pytest.MonkeyPatch, needs_consent) -> None:
    monkeypatch.setattr("app.plugins.telemetry_push.pusher.COLLECTION_NEEDS_CONSENT", True)


def test_this_build_records_without_waiting_for_the_switch() -> None:
    assert COLLECTION_NEEDS_CONSENT is False
    assert METRICS_CONSENT_DEFAULT is True


class TestCollecting:
    def test_the_switch_does_not_matter_where_recording_does_not_wait_for_it(self) -> None:
        set_collection_consent(False)
        assert telemetry_collecting() is True

    def test_a_disabled_flag_stops_recording_either_way(self, monkeypatch) -> None:
        monkeypatch.setenv(flag.TELEMETRY_COLLECTION_FLAG, "false")
        assert telemetry_collecting() is False

    def test_recording_follows_the_switch_where_it_waits_for_it(self, needs_consent) -> None:
        set_collection_consent(True)
        assert telemetry_collecting() is True
        set_collection_consent(False)
        assert telemetry_collecting() is False

    def test_the_switch_cannot_enable_a_disabled_flag(self, needs_consent, monkeypatch) -> None:
        monkeypatch.setenv(flag.TELEMETRY_COLLECTION_FLAG, "false")
        set_collection_consent(True)
        assert telemetry_collecting() is False


def _instruments(backend: PrometheusBackend) -> tuple[Any, ...]:
    return (
        backend.counter("c_lab", "h", ["k"]),
        backend.counter("c_bare", "h", []),
        backend.gauge("g_lab", "h", ["k"]),
        backend.gauge("g_bare", "h", []),
        backend.histogram("h_lab", "h", ["k"], buckets=(1.0,)),
        backend.histogram("h_bare", "h", [], buckets=(1.0,)),
    )


def _write_all(c_lab, c_bare, g_lab, g_bare, h_lab, h_bare) -> None:
    c_lab.inc("a")
    c_bare.inc()
    g_lab.set("a", value=5)
    g_bare.set(value=5)
    h_lab.observe("a", value=0.5)
    h_bare.observe(value=0.5)


class TestBackendWrites:
    def test_everything_is_recorded_where_recording_does_not_wait(self) -> None:
        set_collection_consent(False)
        backend = PrometheusBackend()
        _write_all(*_instruments(backend))
        text = backend.serialize()
        assert 'c_lab_total{k="a"} 1.0' in text
        assert "c_bare_total 1.0" in text
        assert "g_bare 5.0" in text
        assert "h_bare_count 1.0" in text

    def test_nothing_is_recorded_while_the_switch_is_off(self, needs_consent) -> None:
        set_collection_consent(False)
        backend = PrometheusBackend()
        _write_all(*_instruments(backend))
        samples = [ln for ln in backend.serialize().splitlines() if ln and not ln.startswith("#") and "_created" not in ln]
        assert all(ln.endswith(" 0.0") for ln in samples if "_lab" not in ln), samples
        assert not [ln for ln in samples if "_lab" in ln]

    def test_recording_resumes_when_the_switch_is_on(self, needs_consent) -> None:
        set_collection_consent(True)
        backend = PrometheusBackend()
        _write_all(*_instruments(backend))
        assert "c_bare_total 1.0" in backend.serialize()

    def test_a_write_that_passed_the_check_does_not_outlive_switching_off(self, needs_consent, monkeypatch) -> None:
        """The pusher switches off and then resets. A write already past its check when the switch changes lands
        before the reset, so the reset leaves nothing behind for a later push."""
        set_collection_consent(True)
        backend = PrometheusBackend()
        counter = backend.counter("c_race", "h", [])
        checked, release = threading.Event(), threading.Event()
        collecting = flag.telemetry_collecting

        def paused_after_the_check() -> bool:
            allowed = collecting()
            if threading.current_thread().name == "writer":
                checked.set()
                release.wait(5)
            return allowed

        import app.plugins.telemetry.event_buffer as event_buffer_module

        withdrawing = threading.Event()
        withdraw = event_buffer_module.set_collection_consent

        def signalled_withdraw(given: bool) -> None:
            withdrawing.set()  # the switch-off has started: it now waits for the paused write's lock
            withdraw(given)

        monkeypatch.setattr(flag, "telemetry_collecting", paused_after_the_check)
        monkeypatch.setattr(event_buffer_module, "set_collection_consent", signalled_withdraw)
        writer = threading.Thread(target=counter.inc, name="writer")
        off = threading.Thread(target=lambda: (EventBuffer().switch_off(), backend.reset()), name="off")
        try:
            writer.start()
            assert checked.wait(5)
            assert flag._Consent.lock.locked()  # the paused write holds the lock across its check and its write
            off.start()
            assert withdrawing.wait(5)
            assert off.is_alive() and flag._Consent.lock.locked()  # the switch-off waits for the write, it cannot pass it
        finally:
            release.set()
            writer.join(5)
            off.join(5)
        assert not writer.is_alive() and not off.is_alive()
        assert "c_race_total 0.0" in backend.serialize()
        assert telemetry_collecting() is False


class TestMetricsWithoutLabels:
    def test_reset_zeroes_a_metric_declared_without_labels(self) -> None:
        backend = PrometheusBackend()
        c_lab, c_bare, g_lab, g_bare, h_lab, h_bare = _instruments(backend)
        _write_all(c_lab, c_bare, g_lab, g_bare, h_lab, h_bare)
        backend.reset()
        text = backend.serialize()
        assert "c_bare_total 0.0" in text
        assert "g_bare 0.0" in text
        assert "h_bare_count 0.0" in text
        assert "h_bare_sum 0.0" in text
        assert 'h_bare_bucket{le="1.0"} 0.0' in text
        assert 'c_lab_total{k="a"}' not in text

    def test_an_unlabelled_metric_can_be_written(self) -> None:
        backend = PrometheusBackend()
        backend.counter("c_only", "h", []).inc(value=2)
        assert "c_only_total 2.0" in backend.serialize()


class TestEventBuffer:
    def test_events_are_kept_where_recording_does_not_wait(self) -> None:
        set_collection_consent(False)
        buffer = EventBuffer()
        buffer.enqueue({"event": "a"})
        assert buffer.size() == 1

    def test_events_are_dropped_while_the_switch_is_off(self, needs_consent) -> None:
        set_collection_consent(False)
        buffer = EventBuffer()
        buffer.enqueue({"event": "a"})
        assert buffer.size() == 0
        record_event("search_performed")
        assert event_buffer.size() == 0

    def test_switching_off_drops_what_was_buffered_and_withdraws_consent(self) -> None:
        buffer = EventBuffer()
        buffer.enqueue({"event": "a"})
        buffer.switch_off()
        assert buffer.drain() == []
        assert flag._Consent.given is False

    def test_record_event_stops_with_the_flag(self, monkeypatch) -> None:
        monkeypatch.setenv(flag.TELEMETRY_COLLECTION_FLAG, "false")
        record_event("x")
        assert event_buffer.size() == 0


class TestMiddleware:
    async def _call(self) -> MagicMock:
        inner = AsyncMock()
        app = MetricsMiddleware(inner, "svc")
        scope = {"type": "http", "method": "GET", "path": "/x", "headers": [], "query_string": b"", "state": {}}

        async def receive() -> dict[str, str]:
            return {"type": "http.request"}

        async def send(_message: object) -> None:
            return None

        async def respond(_scope: object, _receive: object, snd) -> None:
            await snd({"type": "http.response.start", "status": 200})

        with patch("app.plugins.telemetry.middleware.HTTP_REQUESTS") as counter, patch("app.plugins.telemetry.middleware.HTTP_REQUEST_DURATION"):
            inner.side_effect = respond
            await app(scope, receive, send)
        return counter

    async def test_a_request_is_counted_where_recording_does_not_wait(self) -> None:
        set_collection_consent(False)
        counter = await self._call()
        counter.inc.assert_called_once()
        assert counter.inc.call_args.args[3] == "200"  # the response the app started, not the 500 of one that never started

    async def test_a_request_is_not_counted_while_the_switch_is_off(self, needs_consent) -> None:
        set_collection_consent(False)
        counter = await self._call()
        counter.inc.assert_not_called()


def _pusher(enabled: bool, interval_ms: str = "300000") -> MetricsPusher:
    service = MagicMock()
    service.get_config = AsyncMock(
        return_value={
            "serverUrl": "http://c/collect-metrics",
            "installId": "i",
            "apiKey": "k",
            "appVersion": "1",
            "pushIntervalMs": interval_ms,
            "enableMetricCollection": "true" if enabled else "false",
        }
    )
    p = MetricsPusher(service, "svc", MagicMock())
    p._push = AsyncMock()
    p._ship_events = AsyncMock()
    return p


async def _ticks(pusher: MetricsPusher, n: int, clock: list[float] | None = None) -> AsyncMock:
    """Run the loop for ``n`` ticks; answers the patched sleep."""
    sleep = AsyncMock(side_effect=[None] * (n - 1) + [asyncio.CancelledError])
    with ExitStack() as stack:
        stack.enter_context(patch("asyncio.sleep", sleep))
        if clock is not None:
            stack.enter_context(patch("app.plugins.telemetry_push.pusher.time.monotonic", side_effect=clock))
        with suppress(asyncio.CancelledError):
            await pusher._run()
    return sleep


class TestPusherReadsTheSwitch:
    async def test_where_recording_does_not_wait_the_config_is_read_once_a_push(self) -> None:
        pusher = _pusher(True, interval_ms="2000")
        with patch("app.plugins.telemetry_push.pusher.set_metric_collection_enabled"):
            sleep = await _ticks(pusher, 4, clock=[1000.0, 1002.0, 1004.0, 1006.0])
        assert pusher._config_service.get_config.await_count == 4
        assert pusher._push.await_count == 4
        # An interval under the poll interval is kept, not rounded up to it.
        assert [c.args[0] for c in sleep.await_args_list] == [2.0] * 4

    async def test_the_switch_is_read_every_poll_but_a_push_waits_for_its_interval(self, pusher_needs_consent) -> None:
        pusher = _pusher(True)
        with patch("app.plugins.telemetry_push.pusher.set_metric_collection_enabled"):
            sleep = await _ticks(pusher, 3, clock=[1000.0, 1001.0, 1002.0])
        assert pusher._config_service.get_config.await_count == 3
        pusher._push.assert_awaited_once()
        assert [c.args[0] for c in sleep.await_args_list] == [5.0] * 3

    async def test_a_push_is_made_again_once_the_interval_has_passed(self, pusher_needs_consent) -> None:
        pusher = _pusher(True)
        with patch("app.plugins.telemetry_push.pusher.set_metric_collection_enabled"):
            await _ticks(pusher, 2, clock=[1000.0, 1000.0 + 301.0])
        assert pusher._push.await_count == 2

    async def test_switching_on_gives_consent_before_the_gauge_is_written(self) -> None:
        set_collection_consent(False)
        pusher = _pusher(True)
        seen: list[bool] = []
        with patch("app.plugins.telemetry_push.pusher.set_metric_collection_enabled", side_effect=lambda *_: seen.append(flag._Consent.given)):
            await _ticks(pusher, 1, clock=[1000.0])
        assert seen == [True]

    async def test_off_sends_nothing_and_keeps_the_buffer_where_recording_does_not_wait(self) -> None:
        pusher = _pusher(False)
        event_buffer.enqueue({"event": "kept"})
        with patch("app.plugins.telemetry_push.pusher.set_metric_collection_enabled") as gauge, patch("app.plugins.telemetry_push.pusher.METRICS_BACKEND") as backend:
            await _ticks(pusher, 1)
        gauge.assert_called_once_with("svc", False)
        backend.reset.assert_not_called()
        pusher._push.assert_not_called()
        assert event_buffer.size() == 1

    async def test_off_drops_what_was_gathered_where_recording_waits_for_the_switch(self, monkeypatch) -> None:
        monkeypatch.setattr("app.plugins.telemetry_push.pusher.COLLECTION_NEEDS_CONSENT", True)
        monkeypatch.setattr(flag, "COLLECTION_NEEDS_CONSENT", True)
        pusher = _pusher(False)
        event_buffer.enqueue({"event": "gathered"})
        with patch("app.plugins.telemetry_push.pusher.set_metric_collection_enabled") as gauge, patch("app.plugins.telemetry_push.pusher.METRICS_BACKEND") as backend:
            await _ticks(pusher, 1)
        backend.reset.assert_called_once()
        gauge.assert_not_called()
        pusher._push.assert_not_called()
        assert event_buffer.size() == 0
        assert telemetry_collecting() is False
