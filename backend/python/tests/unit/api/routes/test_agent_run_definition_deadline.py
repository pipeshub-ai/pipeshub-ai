"""GET /api/v1/agent/{id}/run-definition answers 503 + Retry-After when its store reads hang, instead of never.

Caller: Node's agent access check (harness-agent-access.ts, ACCESS_CHECK_TIMEOUT_MS 10 s) before a chat run.
Each test bounds its own wait, so a route with no bound fails here rather than hanging the shard.
"""
import asyncio
import logging
import re
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.api.routes import agent as a
from app.utils.store_deadline import store_timeout
from app.utils.user_messages import DATABASE_UNREACHABLE
from tests.support.ai_mode_config import resolver_ready
from tests.support.log_capture import failure_line

ROOT = Path(a.__file__).resolve().parents[5]
BOUND = 0.3
REAL_BOUND = a._RUN_DEFINITION_S
LOG = "agent-run-definition-deadline"
EVENT = "agent.run_definition_deadline_exceeded"


class Hang:
    """A read that never answers (``after`` None), answers after ``after`` s, or raises ``raises``."""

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
def _small(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(a, "_RUN_DEFINITION_S", BOUND)


async def _call(agent_id: str = "a1", *, perm: object = None, user_doc: object = None) -> tuple[object, float]:
    graph = AsyncMock()
    graph.get_agent = AsyncMock(return_value={"name": "A1", "models": []})
    graph.check_agent_permission = perm or AsyncMock(return_value={"can_read": True})
    services = {"graph_provider": graph, "config_service": resolver_ready(AsyncMock()), "logger": MagicMock()}
    request = MagicMock()
    request.app.container.logger.return_value = logging.getLogger(LOG)
    request.state.user = None
    with patch.object(a, "get_services", new_callable=AsyncMock, return_value=services), \
         patch.object(a, "_get_user_context", return_value={"userId": "u1", "orgId": "o1"}), \
         patch.object(a, "current_org_id", return_value="o1"), \
         patch.object(a, "refuse_unidentified_caller"), \
         patch.object(a, "_require_live_person"), \
         patch.object(a, "_assert_agent_belongs_to_caller_org", new_callable=AsyncMock), \
         patch.object(a, "_get_user_document", user_doc or AsyncMock(return_value={"email": "a@b.c", "_key": "k1"})), \
         patch("app.services.featureflag.platform_settings.is_actions_enabled", new_callable=AsyncMock, return_value=False), \
         patch("app.agents.mcp.service.is_mcp_enabled", new_callable=AsyncMock, return_value=False):
        started = time.monotonic()
        try:
            # the test's own cap: without the route's bound it would wait forever
            res = await asyncio.wait_for(
                a.get_agent_run_definition(request, agent_id, None, first_use=True, actions_off=False, mcp_names=""),
                BOUND * 6,
            )
        except HTTPException as exc:
            res = exc
        return res, time.monotonic() - started


def _is_bound_503(exc: object, took: float, hang: Hang) -> None:
    assert isinstance(exc, HTTPException) and exc.status_code == 503, exc
    assert exc.detail == DATABASE_UNREACHABLE and exc.headers == {"Retry-After": "5"}
    assert took >= BOUND and hang.cancelled == 1  # no upper wall-clock limit: shared CI machines (tests/AGENTS.md)


@pytest.mark.asyncio
async def test_named_agent_hung_permission_read_answers_503(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=LOG)
    hang = Hang()
    exc, took = await _call(perm=hang)
    _is_bound_503(exc, took, hang)
    fields = failure_line([r for r in caplog.records if r.name == LOG], EVENT, "timeout", logging.WARNING)
    assert fields["deadline_s"] == BOUND


@pytest.mark.asyncio
async def test_default_chat_hung_user_read_answers_503() -> None:
    hang = Hang()
    exc, took = await _call(a.ASSISTANT_AGENT_KEY, user_doc=hang)
    _is_bound_503(exc, took, hang)


@pytest.mark.asyncio
async def test_no_access_is_still_404() -> None:
    exc, _ = await _call(perm=Hang(after=0, answer=None))
    assert isinstance(exc, HTTPException) and exc.status_code == 404


@pytest.mark.asyncio
async def test_store_limit_ends_after_the_guard() -> None:
    perm = Hang(after=0, answer=None)
    await _call(perm=perm)
    assert perm.limit is not None and BOUND < perm.limit <= BOUND + 1.0


@pytest.mark.asyncio
async def test_a_steps_own_timeout_is_not_the_bound(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=LOG)
    res, _ = await _call(perm=Hang(raises=TimeoutError()))
    assert isinstance(res, HTTPException) and res.status_code == 503  # await_or_503 maps a store timeout itself
    assert not [r for r in caplog.records if EVENT in r.getMessage()]


def test_bound_answers_before_node_access_check() -> None:
    ts = (ROOT / "backend/nodejs/apps/src/modules/enterprise_search/adapters/harness-agent-access.ts").read_text()
    node_ms = int(re.search(r"ACCESS_CHECK_TIMEOUT_MS = ([\d_]+);", ts).group(1).replace("_", ""))
    # Neo4j/ArangoDB; PostgreSQL adds ABORT_TIMEOUT_S, so Node's own 503 answers first there (PLAN.md Q2)
    assert REAL_BOUND < node_ms / 1000


@pytest.mark.asyncio
async def test_hang_in_a_later_step_is_bounded_and_leaves_no_task() -> None:
    hang = Hang()
    store = MagicMock()
    store.current = hang
    before = {t for t in asyncio.all_tasks() if not t.done()}
    with patch.object(a, "AgentVersionStore", return_value=store):
        exc, took = await _call()
    _is_bound_503(exc, took, hang)
    await asyncio.sleep(0)
    assert not ({t for t in asyncio.all_tasks() if not t.done()} - before)


@pytest.mark.asyncio
async def test_gathered_config_reads_hung_are_bounded() -> None:
    hang = Hang()
    store = MagicMock()
    store.current = AsyncMock(return_value=MagicMock(version=1, published_by=None))
    with patch.object(a, "AgentVersionStore", return_value=store), \
         patch.object(a, "without_replaced_skills", new_callable=AsyncMock, return_value={"name": "A1", "models": []}), \
         patch.object(a, "pinned_agent", return_value={}), \
         patch.object(a, "_owner_user_id", hang):
        exc, took = await _call()
    _is_bound_503(exc, took, hang)


@pytest.mark.asyncio
async def test_a_timeout_escaping_the_body_is_not_the_bound(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=LOG)
    request = MagicMock()
    request.app.container.logger.return_value = logging.getLogger(LOG)
    with patch.object(a, "_get_agent_run_definition", AsyncMock(side_effect=TimeoutError())), pytest.raises(TimeoutError):
        await a.get_agent_run_definition(request, "a1", None, first_use=True, actions_off=False, mcp_names="")
    assert not [r for r in caplog.records if EVENT in r.getMessage()]
