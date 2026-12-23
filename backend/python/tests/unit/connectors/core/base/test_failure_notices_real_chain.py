"""``notify_warning`` through the platform's real ``notify_and_wait`` chain (real ``_prepare_notification``, real repeat
suppression, real ``NotificationService``); only the broker is fake."""
from __future__ import annotations

import asyncio
import logging

import pytest

from app.connectors.core.base.connector import failure_notices
from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.core.base.connector.failure_notices import notify_warning
from app.services.notification.notification_service import NotificationService


@pytest.fixture(autouse=True)
def _fresh() -> None:
    failure_notices._WARNED.clear()
    yield
    failure_notices._WARNED.clear()


class _Broker:
    """The broker: answers per call from a script: True, False, an exception, or "hang"."""

    def __init__(self, script: list[object]) -> None:
        self.script, self.calls = list(script), 0

    async def publish_notification(self, _doc: dict) -> bool:
        self.calls += 1
        step = self.script.pop(0) if self.script else True
        await asyncio.sleep(0)
        if step == "hang":
            await asyncio.sleep(3600)
        if isinstance(step, BaseException):
            raise step
        return step  # type: ignore[return-value]


class _Conn:
    """Only the platform's own methods; no stubbed decision."""

    notify = BaseConnector.notify
    notify_and_wait = BaseConnector.notify_and_wait
    _prepare_notification = BaseConnector._prepare_notification
    _notification_recipients = BaseConnector._notification_recipients
    _notification_key = BaseConnector._notification_key
    _notification_keys = BaseConnector._notification_keys
    _unsuppressed_recipients = BaseConnector._unsuppressed_recipients
    _suppress_notification = BaseConnector._suppress_notification
    _notification_title = BaseConnector._notification_title

    def __init__(self, broker: _Broker, cid: str = "c1", synced_by: str | None = None) -> None:
        self.connector_id, self.connector_name, self.scope = cid, "GITLAB", "team"
        self.display_name = "GitLab"
        self.created_by, self.last_synced_by = "u1", synced_by
        self.logger = logging.getLogger("t")
        self._background_tasks: set = set()
        self._notification_cache: dict = {}
        self._notification_service = NotificationService(broker, logging.getLogger("svc"))  # type: ignore[arg-type]
        self.data_entities_processor = type("P", (), {"org_id": "o1"})()


@pytest.mark.parametrize("first", [False, RuntimeError("broker down")], ids=["broker-false", "broker-raises"])
async def test_a_failed_send_asks_again_next_run(first: object) -> None:
    broker = _Broker([first, True])
    c, now = _Conn(broker), [0.0]
    assert await notify_warning(c, "git off", "m", clock=lambda: now[0]) is False  # type: ignore[arg-type]
    now[0] = 600.0
    assert await notify_warning(c, "git off", "m", clock=lambda: now[0]) is True  # type: ignore[arg-type]
    assert broker.calls == 2
    now[0] = 1200.0
    assert await notify_warning(c, "git off", "m", clock=lambda: now[0]) is False  # type: ignore[arg-type]
    assert broker.calls == 2, "a sent warning was repeated within the day"


async def test_a_send_that_times_out_does_not_silence_the_warning() -> None:
    """The caller bounds the send (wait_for); the cancelled send was never delivered, so the next run must say it."""
    broker = _Broker(["hang", True])
    c, now = _Conn(broker), [0.0]
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(notify_warning(c, "git off", "m", clock=lambda: now[0]), 0.05)  # type: ignore[arg-type]
    assert not failure_notices._WARNED, "a cancelled send was recorded as sent"
    now[0] = 600.0
    sent = await notify_warning(c, "git off", "m", clock=lambda: now[0])  # type: ignore[arg-type]
    assert sent is True and broker.calls == 2, (
        f"the next run did not send (sent={sent}, calls={broker.calls}): the platform's backoff reservation of the "
        "cancelled send was not restored"
    )


async def test_two_warnings_at_once_send_once() -> None:
    broker = _Broker([True, True])
    c = _Conn(broker)
    out = await asyncio.gather(notify_warning(c, "git off", "m"), notify_warning(c, "git off", "m"))  # type: ignore[arg-type]
    assert sorted(out) == [False, True] and broker.calls == 1


async def test_two_different_warnings_at_once_both_sent() -> None:
    broker = _Broker([True, True])
    c = _Conn(broker)
    out = await asyncio.gather(notify_warning(c, "git off", "m"), notify_warning(c, "names", "m"))  # type: ignore[arg-type]
    assert out == [True, True] and broker.calls == 2


async def test_two_at_once_first_fails_the_next_run_sends() -> None:
    broker = _Broker([False, True])
    c, now = _Conn(broker), [0.0]
    out = await asyncio.gather(
        notify_warning(c, "git off", "m", clock=lambda: now[0]), notify_warning(c, "git off", "m", clock=lambda: now[0])  # type: ignore[arg-type]
    )
    assert out == [False, False] and broker.calls == 1
    now[0] = 600.0
    assert await notify_warning(c, "git off", "m", clock=lambda: now[0]) is True  # type: ignore[arg-type]


async def test_no_service_is_skipped_and_asked_again() -> None:
    broker = _Broker([True])
    c, now = _Conn(broker), [0.0]
    c._notification_service = None
    assert await notify_warning(c, "git off", "m", clock=lambda: now[0]) is False  # type: ignore[arg-type]
    assert not failure_notices._WARNED
    c._notification_service = NotificationService(broker, logging.getLogger("svc"))  # type: ignore[arg-type]
    assert await notify_warning(c, "git off", "m", clock=lambda: now[0]) is True  # type: ignore[arg-type]


async def test_cancelled_error_is_not_swallowed() -> None:
    """A sync that is stopped while it warns must still stop (CancelledError propagates)."""
    broker = _Broker(["hang"])
    c = _Conn(broker)
    task = asyncio.ensure_future(notify_warning(c, "git off", "m"))  # type: ignore[arg-type]
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
