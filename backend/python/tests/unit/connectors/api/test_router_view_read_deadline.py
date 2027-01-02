"""GET /api/v1/connectors/{id} bounds its graph reads, so a hung store answers 503 + Retry-After before Node's sync-toggle
pre-read gives up with its 504."""
import asyncio
import logging
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.connectors.api import router as r
from app.core.db.uow import ABORT_TIMEOUT_S
from app.utils.store_deadline import store_timeout
from app.utils.user_messages import DATABASE_UNREACHABLE
from tests.support.log_capture import failure_line
from tests.support.loop_clock import virtual_loop_time

ROOT = Path(r.__file__).resolve().parents[5]
BOUND = 0.3


class Hang:
    def __init__(self, after: float | None = None, answer: object = None, raises: BaseException | None = None) -> None:
        self.after, self.answer, self.raises = after, answer, raises
        self.cancelled = 0
        self.limit = None

    async def __call__(self, **_: object) -> object:
        self.limit = store_timeout(None)
        try:
            if self.raises is not None:
                raise self.raises
            if self.after is None:
                await asyncio.Event().wait()
            await asyncio.sleep(self.after)
            return self.answer
        except asyncio.CancelledError:
            self.cancelled += 1
            raise


def _request(read: Hang) -> MagicMock:
    req = MagicMock()
    req.state.user = {"userId": "u1", "orgId": "o1", "role": "admin"}
    req.headers = {}
    req.app.container.logger.return_value = logging.getLogger("connector-view-read-test")
    req.app.state.connector_registry.get_connector_instance_for_view = read
    return req


@pytest.fixture(autouse=True)
def _small(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(r, "_VIEW_READ_S", BOUND)
    monkeypatch.setattr(r, "check_beta_connector_access", AsyncMock())
    cs = MagicMock()
    cs.get_config = AsyncMock(return_value=None)
    monkeypatch.setattr(r, "resolve_config_service", lambda *_: cs)


async def _call(read: Hang) -> tuple[object, float]:
    loop = asyncio.get_running_loop()
    with pytest.MonkeyPatch.context() as mp:
        virtual_loop_time(mp)  # loop time moves only by the code's own waits, so a busy host cannot move `took`
        started = loop.time()
        try:
            out = await asyncio.wait_for(r.get_connector_instance("c1", _request(read)), BOUND * 10)
        except HTTPException as e:
            return e, loop.time() - started
        return out, loop.time() - started


async def test_hung_read_answers_503_retry_after_at_the_bound(caplog: pytest.LogCaptureFixture) -> None:
    read = Hang()
    with caplog.at_level(logging.DEBUG, logger="connector-view-read-test"):
        out, took = await _call(read)
    assert isinstance(out, HTTPException) and out.status_code == 503
    assert out.detail == DATABASE_UNREACHABLE and out.headers == {"Retry-After": "5"}
    assert took == pytest.approx(BOUND)
    assert read.cancelled == 1
    fields = failure_line(caplog.records, "connector.graph_deadline_exceeded", "timeout", logging.WARNING,
                          handler="get_connector_instance")
    assert fields["deadline_s"] == BOUND


async def test_slow_read_inside_the_bound_answers_the_connector() -> None:
    out, _ = await _call(Hang(after=BOUND / 3, answer={"_key": "c1", "type": "Slack"}))
    assert out == {"success": True, "connector": {"_key": "c1", "type": "Slack"}}


async def test_missing_connector_is_still_404() -> None:
    out, _ = await _call(Hang(after=0, answer=None))
    assert isinstance(out, HTTPException) and out.status_code == 404


async def test_a_steps_own_timeout_is_not_the_store_503() -> None:
    out, _ = await _call(Hang(raises=TimeoutError("its own")))
    assert isinstance(out, HTTPException) and out.status_code == 500


async def test_store_side_limit_ends_after_the_guard() -> None:
    read = Hang(after=0, answer={"_key": "c1", "type": "Slack"})
    await _call(read)
    assert read.limit is not None and BOUND < read.limit <= BOUND + 1.0


def test_bound_and_pg_rollback_fit_under_nodes_pre_read_and_the_browser() -> None:
    ts = (ROOT / "backend/nodejs/apps/src/modules/tokens_manager/controllers/connector.controllers.ts").read_text()
    read_ms = int(re.search(r"CONNECTOR_TOGGLE_READ_TIMEOUT_MS = ([\d_]+);", ts)[1].replace("_", ""))
    toggle_ms = int(re.search(r"CONNECTOR_TOGGLE_TIMEOUT_MS = ([\d_]+);", ts)[1].replace("_", ""))
    browser_ms = int(re.search(r"const API_TIMEOUT = ([\d_]+);", (ROOT / "frontend/lib/api/axios-instance.ts").read_text())[1].replace("_", ""))
    view_s = float(re.search(r"^_VIEW_READ_S = ([\d.]+)$", Path(r.__file__).read_text(), re.M)[1])
    assert (view_s + ABORT_TIMEOUT_S) * 1000 < read_ms
    assert read_ms + toggle_ms < browser_ms
