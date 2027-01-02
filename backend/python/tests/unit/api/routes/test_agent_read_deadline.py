"""GET /api/v1/agent/{id} answers 503 + Retry-After when its store reads hang, instead of never.

Callers: the agent page and the gateway's update/delete pre-read (no Node limit) and the Slack Bot save's agent check
(Node, 10 s). Each test bounds its own wait, so a route with no bound fails here rather than hanging the shard.
"""
import asyncio
import gc
import logging
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.api.routes import agent as a
from app.core.db.uow import ABORT_TIMEOUT_S
from app.utils.store_deadline import store_timeout
from app.utils.user_messages import DATABASE_UNREACHABLE
from tests.support.ai_mode_config import resolver_ready
from tests.support.log_capture import failure_line
from tests.support.loop_clock import virtual_loop_time

ROOT = Path(a.__file__).resolve().parents[5]
REAL_BOUND = a._AGENT_READ_S
BOUND = 0.3
LOG = "agent-read-deadline"
EVENT = "agent.read_deadline_exceeded"


class Hang:
    """A store read that never answers (``after`` None), answers after ``after`` s, or raises ``raises``."""

    def __init__(self, after: float | None = None, answer: object = None, raises: BaseException | None = None) -> None:
        self.after, self.answer, self.raises = after, answer, raises
        self.cancelled = 0
        self.limit = None

    async def __call__(self, *_: object, **__: object) -> object:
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


@pytest.fixture(autouse=True)
def _small_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(a, "_AGENT_READ_S", BOUND)


def _services() -> tuple[dict, MagicMock]:
    services = {"graph_provider": AsyncMock(), "config_service": resolver_ready(AsyncMock()), "logger": MagicMock()}
    request = MagicMock()
    request.app.container.logger.return_value = logging.getLogger(LOG)
    return services, request


async def _timed(request: MagicMock, patches: list) -> tuple[object, float]:
    loop = asyncio.get_running_loop()
    for p in patches:
        p.start()
    try:
        with pytest.MonkeyPatch.context() as mp:
            virtual_loop_time(mp)  # loop time moves only by the code's own waits, so a busy host cannot move it
            started = loop.time()
            try:
                res = await asyncio.wait_for(a.get_agent(request, "a1"), BOUND * 6)
            except HTTPException as exc:
                res = exc
            return res, loop.time() - started
    finally:
        for p in patches:
            p.stop()


async def _call(perm: Hang) -> tuple[object, float]:
    """The route with the permission read replaced by ``perm``."""
    services, request = _services()
    services["graph_provider"].check_agent_permission = perm
    services["graph_provider"].get_agent = AsyncMock(return_value={"name": "A1", "models": []})
    return await _timed(request, [
        patch.object(a, "get_services", new_callable=AsyncMock, return_value=services),
        patch.object(a, "_get_user_context", return_value={"userId": "u1", "orgId": "o1"}),
        patch.object(a, "_get_user_document", new_callable=AsyncMock, return_value={"email": "a@b.c", "_key": "k1"}),
        patch.object(a, "_enrich_agent_models", new_callable=AsyncMock),
    ])


async def _call_hang_at(step: str, hang: Hang) -> tuple[object, float]:
    """The route with one later step (after the permission and agent reads answer) replaced by ``hang``."""
    services, request = _services()
    g = services["graph_provider"]
    g.check_agent_permission = AsyncMock(return_value={"can_read": True})
    g.get_agent = AsyncMock(return_value={"name": "A1", "models": [], "createdBy": "c1", "knowledge": []})
    g.get_document = hang if step == "creator" else AsyncMock(return_value={"userId": "creator"})
    steps = {
        "_get_user_document": AsyncMock(return_value={"email": "a@b.c", "_key": "k1"}),
        "_enrich_agent_models": AsyncMock(),
        "_versioning": AsyncMock(return_value=None),
        "hide_names_the_viewer_cannot_open": AsyncMock(),
        "hide_sources_outside_connection": AsyncMock(),
        "hide_closed_own_collections": AsyncMock(),
        "hide_gone_nodes": AsyncMock(),
        "_skills_as_the_caller_may_see_them": AsyncMock(return_value=[]),
    }
    if step != "creator":
        steps[step] = hang
    return await _timed(request, [
        patch.object(a, "get_services", new_callable=AsyncMock, return_value=services),
        patch.object(a, "_get_user_context", return_value={"userId": "u1", "orgId": "o1"}),
        *(patch.object(a, k, v) for k, v in steps.items()),
    ])


@pytest.mark.asyncio
async def test_hung_read_answers_503_with_retry_after(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=LOG)
    perm = Hang()
    exc, took = await _call(perm)
    assert isinstance(exc, HTTPException) and exc.status_code == 503
    assert exc.detail == DATABASE_UNREACHABLE and exc.headers == {"Retry-After": "5"}
    assert took == pytest.approx(BOUND) and perm.cancelled == 1
    fields = failure_line(caplog.records, EVENT, "timeout", logging.WARNING)
    assert fields.get("deadline_s") == BOUND


@pytest.mark.asyncio
async def test_slow_read_inside_bound_answers_200() -> None:
    res, _ = await _call(Hang(after=BOUND / 3, answer={"can_read": True}))
    assert res.status_code == 200


@pytest.mark.asyncio
async def test_no_access_is_still_404() -> None:
    exc, _ = await _call(Hang(after=0, answer=None))
    assert isinstance(exc, HTTPException) and exc.status_code == 404


@pytest.mark.asyncio
async def test_a_steps_own_timeout_is_the_steps_answer_not_the_bound(caplog: pytest.LogCaptureFixture) -> None:
    # the body answers every Exception, TimeoutError included, itself (the permission read's own 503); the guard never
    # sees it, so the guard's re-raise of a timeout it did not cause is kept only to match the other copies
    caplog.set_level(logging.DEBUG, logger=LOG)
    res, took = await _call(Hang(raises=TimeoutError()))
    assert isinstance(res, HTTPException) and res.status_code == 503
    assert took < BOUND
    assert not [r for r in caplog.records if EVENT in r.getMessage()]


@pytest.mark.asyncio
async def test_store_limit_ends_after_the_guard() -> None:
    perm = Hang(after=0, answer={"can_read": True})
    await _call(perm)
    assert perm.limit is not None and BOUND < perm.limit <= BOUND + 1.0


def test_bound_answers_before_the_slack_agent_check_on_neo4j_and_arangodb() -> None:
    # PostgreSQL adds ABORT_TIMEOUT_S for the rollback, so there Node's 10 s answers first, with the same sentence
    ts = (ROOT / "backend/nodejs/apps/src/modules/configuration_manager/controller/cm_controller.ts").read_text()
    node_ms = int(re.search(r"SLACK_BOT_AGENT_TIMEOUT_MS = ([\d_]+);", ts).group(1).replace("_", ""))
    assert REAL_BOUND < node_ms / 1000


def test_postgres_total_fits_the_browser_and_is_stated_by_the_bound() -> None:
    fe = (ROOT / "frontend/lib/api/axios-instance.ts").read_text()
    m = re.search(r"API_TIMEOUT\s*=\s*([\d_]+)", fe)
    assert m, "API_TIMEOUT not found"
    assert REAL_BOUND + ABORT_TIMEOUT_S < int(m.group(1).replace("_", "")) / 1000
    assert "ABORT_TIMEOUT_S" in Path(a.__file__).read_text().split("_AGENT_READ_S = ")[0][-800:]


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["_get_user_document", "_versioning", "hide_names_the_viewer_cannot_open",
                                  "hide_gone_nodes", "_enrich_agent_models", "creator"])
async def test_a_hang_in_any_later_step_is_bounded(step: str) -> None:
    hang = Hang()
    res, took = await _call_hang_at(step, hang)
    assert isinstance(res, HTTPException) and res.status_code == 503, res
    assert res.headers == {"Retry-After": "5"}
    assert took == pytest.approx(BOUND) and hang.cancelled == 1


@pytest.mark.asyncio
async def test_nothing_left_running_after_the_503() -> None:
    before = {t for t in asyncio.all_tasks() if not t.done()}
    hang = Hang()
    res, _ = await _call(hang)
    await asyncio.sleep(0)
    gc.collect()
    left = {t for t in asyncio.all_tasks() if not t.done()} - before
    assert isinstance(res, HTTPException) and res.status_code == 503
    assert hang.cancelled == 1 and not left, left


@pytest.mark.asyncio
async def test_store_error_is_never_404() -> None:
    # a store's own error (a server-side limit, say) is the route's 500 or 503, never "no such agent"
    exc, _ = await _call(Hang(raises=RuntimeError("statement timed out")))
    assert isinstance(exc, HTTPException) and exc.status_code in (500, 503)
