"""``notify_warning``: tell the admin about a condition without making the run incomplete."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.connectors.core.base.connector import failure_notices
from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.core.base.connector.failure_notices import (
    SyncRunState,
    notify_warning,
)
from app.services.notification.types import (
    NotificationOutcome,
    NotificationSeverity,
    NotificationType,
)


@pytest.fixture(autouse=True)
def _fresh_warned() -> None:
    failure_notices._WARNED.clear()
    yield
    failure_notices._WARNED.clear()


def _connector(cid: str = "c1", notify: AsyncMock | None = None) -> SimpleNamespace:
    """A connector whose ``notify_and_wait`` answers SENT unless given another answer (an AsyncMock)."""
    wait = notify or AsyncMock(return_value=NotificationOutcome.SENT)
    return SimpleNamespace(
        connector_id=cid, notify_and_wait=wait, notify=wait, logger=logging.getLogger("t"), _notification_title=lambda event: f"GitLab {event}"
    )


async def test_notify_warning_keeps_run_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    """A warning is sent as CONNECTOR_WARNING and touches nothing that makes a run incomplete: a run state that is told
    anything (a problem, a rejection) turns the sync into a failure and stops the platform's unlink."""

    def told(*_a: object, **_k: object) -> None:
        raise AssertionError("notify_warning marked the run: it would end incomplete and nothing it missed would be unlinked")

    for name in ("note", "reject", "start", "raise_if_rejected"):
        monkeypatch.setattr(SyncRunState, name, told)
    connector = _connector()
    assert await notify_warning(connector, "history unavailable", "Dates come from the host.")
    sent = connector.notify_and_wait.await_args.kwargs
    assert sent["type"] == NotificationType.CONNECTOR_WARNING and sent["severity"] == NotificationSeverity.WARNING
    assert sent["title"] == "GitLab history unavailable" and sent["message"] == "Dates come from the host."


async def test_a_warning_is_sent_once_per_condition_per_day() -> None:
    connector, now = _connector(), [1000.0]
    clock = lambda: now[0]  # noqa: E731
    assert await notify_warning(connector, "history unavailable", "m", clock=clock)
    assert not await notify_warning(connector, "history unavailable", "m", clock=clock)
    assert await notify_warning(connector, "other", "m", clock=clock)
    assert await notify_warning(connector, "history unavailable", "other message", clock=clock)
    other = _connector("c2")
    assert await notify_warning(other, "history unavailable", "m", clock=clock)
    now[0] += failure_notices.WARNING_REPEAT_S + 1
    assert await notify_warning(connector, "history unavailable", "m", clock=clock)
    assert connector.notify_and_wait.await_count == 4 and other.notify_and_wait.await_count == 1


async def test_a_failed_send_does_not_silence_the_condition_for_a_day() -> None:
    """The notice service was down: the next run tries again instead of waiting a day, and nothing is raised."""
    now = [0.0]
    connector = _connector(notify=AsyncMock(side_effect=[RuntimeError("down"), NotificationOutcome.SENT]))
    assert await notify_warning(connector, "git off", "m", clock=lambda: now[0]) is False
    now[0] += 600
    assert await notify_warning(connector, "git off", "m", clock=lambda: now[0]) is True
    assert connector.notify_and_wait.await_count == 2
    assert await notify_warning(connector, "git off", "m", clock=lambda: now[0]) is False


@pytest.mark.parametrize("outcome", [NotificationOutcome.FAILED, NotificationOutcome.SKIPPED, NotificationOutcome.SUPPRESSED])
async def test_only_a_sent_notice_counts_as_told(outcome: NotificationOutcome) -> None:
    now = [0.0]
    connector = _connector(notify=AsyncMock(side_effect=[outcome, NotificationOutcome.SENT]))
    assert await notify_warning(connector, "git off", "m", clock=lambda: now[0]) is False
    now[0] += 600
    assert await notify_warning(connector, "git off", "m", clock=lambda: now[0]) is True


class _Svc:
    def __init__(self, ok: list[bool]) -> None:
        self.ok, self.calls = ok, 0

    async def publish_notification(self, **_kw: object) -> bool:
        self.calls += 1
        await asyncio.sleep(0)
        if not self.ok[self.calls - 1]:
            raise RuntimeError("broker down")
        return True


class _RealNotify:
    """The platform's real ``notify`` (fire and forget: it never raises, returns nothing) and ``notify_and_wait``."""

    notify = BaseConnector.notify
    notify_and_wait = BaseConnector.notify_and_wait

    def __init__(self, svc: _Svc) -> None:
        self.connector_id, self.connector_name = "c1", "gitlab"
        self.logger = logging.getLogger("t")
        self._background_tasks: set[asyncio.Task] = set()
        self._notification_cache: dict = {}
        self._svc = svc

    def _notification_title(self, event: str) -> str:
        return f"GitLab {event}"

    def _notification_keys(self, *_a: object) -> tuple[list, list]:
        return [], []

    def _notification_recipients(self, users: object, roles: object) -> tuple[object, object]:
        return users, roles

    def _prepare_notification(self, *_a: object, **_k: object) -> tuple[_Svc, dict]:
        return self._svc, {}


async def test_a_failed_publish_through_the_real_notify_does_not_silence_the_day() -> None:
    """The broker refused the first publish: the next run says it again. The real ``notify`` never raises, so only the
    outcome of ``notify_and_wait`` can tell."""
    svc = _Svc([False, True])
    connector, now = _RealNotify(svc), [0.0]
    assert await notify_warning(connector, "git off", "m", clock=lambda: now[0]) is False  # type: ignore[arg-type]
    now[0] = 3600.0
    assert await notify_warning(connector, "git off", "m", clock=lambda: now[0]) is True  # type: ignore[arg-type]
    assert svc.calls == 2
    now[0] = 7200.0
    assert await notify_warning(connector, "git off", "m", clock=lambda: now[0]) is False  # type: ignore[arg-type]
    assert svc.calls == 2
