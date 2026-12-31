"""POST /api/v1/agent/{id}/chat/stream answers a hung pre-stream store read with 503 + Retry-After.

Before the fix a hung read never returned (the test's own outer cap fired). With it: 503 at the (shrunk) bound.
The model stream itself is never bounded.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.agents.chat_modes.private_mode import CLOUD_PROFILE
from app.api.routes.agent import chat_stream
from app.utils import store_deadline as sd
from app.utils.user_messages import DATABASE_UNREACHABLE
from tests.support.eventually import until
from tests.support.log_capture import assert_event_absent, failure_line

ORG = "o1"
LOG = logging.getLogger("chat-stream-deadline-test")
BOUND = 0.05
OUTER = 5.0  # the test's own cap, so a regression fails instead of hanging the shard
EVENT = "agent.chat_stream_deadline_exceeded"


async def _hang(*_a: object, **_k: object) -> object:
    await asyncio.Event().wait()  # a store that never answers


def _config() -> MagicMock:
    cs = MagicMock()
    cs.get_config = AsyncMock(return_value=None)
    return cs


def _patches(**over: dict) -> list[tuple[str, dict]]:
    async def loop(*_a: object, **_k: object):  # noqa: ANN202
        yield "data: turn\n\n"

    base = {
        "app.api.routes.agent._get_user_context": {"return_value": {"userId": "u1", "orgId": ORG}},
        "app.api.routes.agent._get_user_document": {"new_callable": AsyncMock,
                                                    "return_value": {"email": "u@x.com", "_key": "u1"}},
        "app.api.routes.agent._get_org_info": {"new_callable": AsyncMock,
                                               "return_value": {"orgId": ORG, "accountType": "individual"}},
        "app.api.routes.agent.get_llm_for_chat": {"new_callable": AsyncMock, "return_value": (MagicMock(), {}, {})},
        "app.api.routes.agent.load_entity_vector_store": {"new_callable": AsyncMock, "return_value": None},
        "app.api.routes.agent.resolve_web_search": {"new_callable": AsyncMock, "return_value": None},
        "app.api.routes.agent.run_agent_loop_stream": {"new": loop},
        "app.services.featureflag.platform_settings.is_actions_enabled": {"new_callable": AsyncMock,
                                                                          "return_value": False},
        "app.services.featureflag.platform_settings.is_api_toolsets_enabled": {"new_callable": AsyncMock,
                                                                               "return_value": False},
        "app.services.featureflag.platform_settings.is_user_context_enabled": {"new_callable": AsyncMock,
                                                                               "return_value": False},
        "app.agents.mcp.service.is_mcp_enabled": {"new_callable": AsyncMock, "return_value": False},
        "app.api.routes.agent.chat_profile": {"new_callable": AsyncMock, "return_value": CLOUD_PROFILE},
    }
    base.update(over)
    return list(base.items())


def _request() -> MagicMock:
    graph = AsyncMock()
    graph.list_user_knowledge_bases = AsyncMock(return_value=([], 0, None))
    graph.get_user_apps = AsyncMock(return_value=[])
    request = MagicMock()
    request.body = AsyncMock(return_value=json.dumps({"query": "hi"}).encode())
    request.headers = {}
    request.app.state.toolset_registry = MagicMock()
    request.app.container.logger.return_value = LOG
    request._services = {"graph_provider": graph, "retrieval_service": MagicMock(), "reranker_service": MagicMock(),
                         "config_service": _config(), "logger": LOG}
    return request


async def _call(agent_id: str, **over: dict) -> object:
    request = _request()
    with ExitStack() as stack:
        stack.enter_context(patch("app.api.routes.agent.get_services", new_callable=AsyncMock,
                                  return_value=request._services))
        stack.enter_context(patch("app.api.routes.agent._CHAT_STREAM_PRE_S", BOUND))
        for target, kw in _patches(**over):
            stack.enter_context(patch(target, **kw))
        response = await asyncio.wait_for(chat_stream(request, agent_id), OUTER)
        return "".join([c if isinstance(c, str) else c.decode() async for c in response.body_iterator])


async def test_assistant_hung_user_read_answers_503_with_retry_after(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    with pytest.raises(HTTPException) as err:
        await _call("agentIdPlaceholder", **{"app.api.routes.agent._get_user_document": {"new": _hang}})
    assert err.value.status_code == 503
    assert err.value.detail == DATABASE_UNREACHABLE
    assert err.value.headers == {"Retry-After": "5"}
    fields = failure_line(caplog.records, EVENT, "timeout", logging.WARNING)
    assert fields["deadline_s"] == BOUND


async def test_named_agent_hung_agent_read_answers_503() -> None:
    with pytest.raises(HTTPException) as err:
        await _call("a1", **{"app.api.routes.agent.get_agent_or_503": {"new": _hang}})
    assert err.value.status_code == 503
    assert err.value.headers == {"Retry-After": "5"}


async def test_stream_itself_is_not_bounded() -> None:
    seen: list[object] = []

    async def slow_loop(*_a: object, **_k: object):  # noqa: ANN202
        seen.append(sd._AT.get())  # no store deadline leaks into the stream
        await asyncio.sleep(BOUND * 4)  # a model turn longer than the pre-stream bound
        yield "data: answered\n\n"

    body = await _call("agentIdPlaceholder", **{"app.api.routes.agent.run_agent_loop_stream": {"new": slow_loop}})
    assert "answered" in body and "RUN_ERROR" not in body
    assert seen == [None]


async def test_store_own_timeout_is_not_the_deadline(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)

    async def store_timeout(*_a: object, **_k: object) -> object:
        raise TimeoutError("store statement limit")

    with pytest.raises(HTTPException) as err:
        await _call("agentIdPlaceholder", **{"app.api.routes.agent._get_user_document": {"new": store_timeout}})
    assert not err.value.headers  # the route's own mapping (classify_exception), not this bound's 503
    assert_event_absent(caplog.records, EVENT)


def _graph_hang_counter() -> tuple[list[int], object]:
    cancelled = [0]

    async def hang(*_a: object, **_k: object) -> object:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled[0] += 1
            raise
    return cancelled, hang


def _left_tasks() -> set:
    return {t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()}


async def test_named_agent_hung_later_step_permission_answers_503_and_leaves_no_task() -> None:
    cancelled, hang = _graph_hang_counter()
    before = _left_tasks()
    with pytest.raises(HTTPException) as err:
        await _call("a1", **{
            "app.api.routes.agent.get_agent_or_503": {"new_callable": AsyncMock, "return_value": {"_key": "a1", "orgId": ORG}},
            "app.api.routes.agent._assert_agent_belongs_to_caller_org": {"new_callable": AsyncMock, "return_value": None},
            "app.api.routes.agent.check_agent_permission_or_503": {"new": hang},
        })
    assert err.value.status_code == 503 and err.value.headers == {"Retry-After": "5"}
    assert cancelled == [1]
    assert await until(lambda: not _left_tasks() - before), _left_tasks() - before


async def test_named_agent_hung_agent_for_chat_answers_503() -> None:
    with pytest.raises(HTTPException) as err:
        await _call("a1", **{
            "app.api.routes.agent.get_agent_or_503": {"new_callable": AsyncMock, "return_value": {"_key": "a1", "orgId": ORG}},
            "app.api.routes.agent._assert_agent_belongs_to_caller_org": {"new_callable": AsyncMock, "return_value": None},
            "app.api.routes.agent.check_agent_permission_or_503": {"new_callable": AsyncMock, "return_value": {"role": "viewer"}},
            "app.api.routes.agent.agent_for_chat": {"new": _hang},
        })
    assert err.value.status_code == 503 and err.value.detail == DATABASE_UNREACHABLE


async def test_assistant_hung_read_inside_gather_cancels_siblings() -> None:
    cancelled, hang = _graph_hang_counter()
    before = _left_tasks()
    with pytest.raises(HTTPException) as err:
        await _call("agentIdPlaceholder", **{
            "app.api.routes.agent._get_user_document": {"new": hang},
            "app.api.routes.agent._get_org_info": {"new": hang},
        })
    assert err.value.status_code == 503
    assert cancelled == [2]
    assert await until(lambda: not _left_tasks() - before), _left_tasks() - before


async def test_quick_path_hung_user_read_answers_503() -> None:
    quick = MagicMock(agent_chat_as_quick=True, private=True)
    with pytest.raises(HTTPException) as err:
        await _call("agentIdPlaceholder", **{
            "app.api.routes.agent.chat_profile": {"new_callable": AsyncMock, "return_value": quick},
            "app.api.routes.agent.refuse_agents_off_by_mode": {"return_value": None},
            "app.api.routes.agent.get_user_or_503": {"new": _hang},
        })
    assert err.value.status_code == 503 and err.value.headers == {"Retry-After": "5"}


async def test_hung_vector_store_before_the_stream_answers_503() -> None:
    with pytest.raises(HTTPException) as err:
        await _call("agentIdPlaceholder", **{"app.api.routes.agent.load_entity_vector_store": {"new": _hang}})
    assert err.value.status_code == 503


async def test_store_deadline_is_set_for_pre_stream_reads_with_grace() -> None:
    seen: list[float] = []

    async def doc(*_a: object, **_k: object) -> object:
        seen.append(sd._AT.get() - time.monotonic())
        return {"email": "u@x.com", "_key": "u1"}

    await _call("agentIdPlaceholder", **{"app.api.routes.agent._get_user_document": {"new": doc}})
    assert len(seen) == 1 and BOUND < seen[0] <= BOUND + 1.0


async def test_a_timeout_escaping_the_body_is_not_the_bound(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)

    async def body(*_a: object, **_k: object) -> object:
        raise TimeoutError("not the bound")

    with patch("app.api.routes.agent._chat_stream", new=body), pytest.raises(TimeoutError):
        await _call("agentIdPlaceholder")
    assert_event_absent(caplog.records, EVENT)


async def test_hang_waits_at_least_the_bound() -> None:
    t0 = time.monotonic()
    with pytest.raises(HTTPException):
        await _call("a1", **{"app.api.routes.agent.get_agent_or_503": {"new": _hang}})
    assert time.monotonic() - t0 >= BOUND


async def test_the_guard_answers_before_the_store_limit() -> None:
    # The read is cancelled while the store's own limit is still ahead, so the 503 is the guard's, not a store error.
    left: list[float] = []

    async def hang(*_a: object, **_k: object) -> object:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            left.append(sd._AT.get() - time.monotonic())
            raise

    with pytest.raises(HTTPException):
        await _call("a1", **{"app.api.routes.agent.get_agent_or_503": {"new": hang}})
    assert len(left) == 1 and left[0] > 0


def test_bound_is_eight_seconds() -> None:
    from app.api.routes import agent as mod
    assert mod._CHAT_STREAM_PRE_S == 8.0
