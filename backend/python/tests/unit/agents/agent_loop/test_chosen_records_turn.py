"""A chat request whose earlier choice could not be loaded runs unfiltered and its answer says so.

``run_chat_stream`` asks ``edition_services.chosen_records`` once, while the request is set up and before anything
runs. The default (no answer) leaves the request and its answer byte-identical; a failure leaves it not strict (so
nothing is filtered), and the finalized answer ends with the notice, in the answer text and in its text part.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import edition_services
from app.agents.agent_loop import stream_bridge
from app.agents.agent_loop.hooks.citations import CitationCollector
from app.agents.agent_loop.protocol.transcript_collector import TranscriptCollector
from app.agents.agent_loop.respond import AnswerFinalizer
from app.agents.chat_modes.policy import INTERNAL_SEARCH_POLICY
from app.modules.retrieval import chosen_records
from app.modules.retrieval.chosen_records import (
    CHOSEN_RECORD_IDS_STATE_KEY,
    CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY,
    DEFAULT_CHOSEN_RECORDS_NOTICE,
    ChosenRecords,
    apply_chosen_records,
    register_chosen_records_notice,
)
from tests.support.bound_org import bind_test_org
from tests.unit.agents.adapter.conftest import make_context

NOTICE = "An earlier choice could not be loaded for this answer."


@pytest.fixture(autouse=True)
def _bound_org():  # noqa: ANN202 - a pytest fixture
    yield from bind_test_org("org-1")


@pytest.fixture(autouse=True)
def _default_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    # monkeypatch puts back whatever notice the process had, even after a test replaces it.
    monkeypatch.setattr(chosen_records, "_notice", DEFAULT_CHOSEN_RECORDS_NOTICE)


class _Sink:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def write(self, event: dict[str, Any]) -> bool:
        self.events.append(event)
        return True


def _install(monkeypatch: pytest.MonkeyPatch, answer: Any) -> None:  # noqa: ANN401
    async def _chosen(context: Any) -> Any:  # noqa: ANN401
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(edition_services, "chosen_records", _chosen)


async def _finalized(state_marks: dict[str, Any], *, with_parts: bool = False) -> dict[str, Any]:
    context = make_context()
    context.tool_state.update(state_marks)
    if with_parts:
        collector = TranscriptCollector()
        collector.parts.append({"type": "text", "content": "The answer.", "runId": "run-1"})  # type: ignore[arg-type]
        context.transcript_collector = collector
    return await AnswerFinalizer(context, CitationCollector(context)).run(
        agent_success=True, agent_error=None, event_sink=_Sink(), agent_output="The answer.", streamed_answer="The answer.",
    )


async def test_the_default_answer_is_byte_identical_to_one_with_no_seam() -> None:
    plain = await _finalized({})
    default = await _finalized({CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY: False, CHOSEN_RECORD_IDS_STATE_KEY: ()})
    assert default == plain
    assert plain["answer"] == "The answer."
    assert NOTICE not in str(plain)


async def test_a_failure_adds_the_notice_after_the_answer_and_nothing_else() -> None:
    plain = await _finalized({})
    marked = await _finalized({CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY: True})
    assert marked["answer"] == f"The answer.\n\n{NOTICE}"
    assert {k: v for k, v in marked.items() if k != "answer"} == {k: v for k, v in plain.items() if k != "answer"}


async def test_the_notice_is_in_the_text_part_that_holds_the_answer() -> None:
    marked = await _finalized({CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY: True}, with_parts=True)
    final = [p for p in marked["parts"] if p.get("isFinal") and p.get("type") == "text"]
    assert [p["content"] for p in final] == [f"The answer.\n\n{NOTICE}"]
    assert marked["answer"] == f"The answer.\n\n{NOTICE}"


async def test_a_notice_replaced_for_the_process_is_the_one_shown() -> None:
    register_chosen_records_notice("Another sentence.")
    assert (await _finalized({CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY: True}))["answer"] == "The answer.\n\nAnother sentence."


async def test_a_failing_seam_reaches_the_answer_through_the_state(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, RuntimeError("store down"))
    state: dict[str, Any] = {"review_strict": False}
    await apply_chosen_records(state, org_id="org-1", user_id="u", conversation_id="c")
    assert (await _finalized(state))["answer"] == f"The answer.\n\n{NOTICE}"


# ---- the request's setup in run_chat_stream ----


async def _setup_state(monkeypatch: pytest.MonkeyPatch, answer: Any, state: dict[str, Any] | None = None) -> dict[str, Any]:  # noqa: ANN401
    """Run ``run_chat_stream`` up to the point it opens its context; the state it hands on."""
    _install(monkeypatch, answer)
    chat_state: dict[str, Any] = state if state is not None else {
        "review_strict": False, CHOSEN_RECORD_IDS_STATE_KEY: (), CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY: False,
        "conversation_id": "c-1", "org_id": "org-1", "user_id": "user-1",
    }
    setup = SimpleNamespace(chat_state=chat_state, query_info={"query": "q"})
    opened: list[dict[str, Any]] = []

    async def _prepare(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return setup

    def _open(state: dict[str, Any], **kwargs: Any) -> Any:  # noqa: ANN401
        opened.append(dict(state))
        return MagicMock(), MagicMock(), MagicMock()

    async def _run(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        yield "frame"

    with (
        patch.object(stream_bridge, "prepare_chat_state", new=_prepare),
        patch.object(stream_bridge, "_open_context", new=_open),
        patch.object(stream_bridge, "_stream_run", new=_run),
    ):
        frames = [
            frame async for frame in stream_bridge.run_chat_stream(
                query_info={"query": "q", "chatMode": "internal_search"},
                user_info={"userId": "user-1", "orgId": "org-1"},
                llm=MagicMock(), policy=INTERNAL_SEARCH_POLICY, log=MagicMock(), retrieval_service=MagicMock(),
                graph_provider=MagicMock(), reranker_service=MagicMock(), config_service=MagicMock(),
            )
        ]
    assert frames == ["frame"]
    [state_at_open] = opened
    return state_at_open


async def test_the_default_leaves_the_request_state_as_it_was(monkeypatch: pytest.MonkeyPatch) -> None:
    state = await _setup_state(monkeypatch, None)
    assert state == {
        "review_strict": False, CHOSEN_RECORD_IDS_STATE_KEY: (), CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY: False,
        "conversation_id": "c-1", "org_id": "org-1", "user_id": "user-1",
    }


@pytest.mark.parametrize(
    "answer",
    [RuntimeError("store down"), ChosenRecords(unavailable=True), ChosenRecords(record_ids=("has space",)), "rec-a"],
    ids=["seam-raises", "reported", "refused-ids", "wrong-type"],
)
async def test_a_failure_makes_the_request_not_strict_and_marks_it_for_the_notice(
    monkeypatch: pytest.MonkeyPatch, answer: Any,  # noqa: ANN401
) -> None:
    state = await _setup_state(monkeypatch, answer)
    assert state[CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY] is True
    assert state["review_strict"] is False
    assert not state[CHOSEN_RECORD_IDS_STATE_KEY]


async def test_a_usable_set_makes_the_request_strict_and_is_not_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    state = await _setup_state(monkeypatch, ChosenRecords(record_ids=("rec-b", "rec-a")))
    assert state["review_strict"] is True
    assert state[CHOSEN_RECORD_IDS_STATE_KEY] == ("rec-a", "rec-b")
    assert state[CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY] is False


async def test_the_seam_is_asked_with_the_verified_caller_and_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    async def _chosen(context: Any) -> None:  # noqa: ANN401
        seen.append(context)

    monkeypatch.setattr(edition_services, "chosen_records", _chosen)
    await _setup_state(monkeypatch, None)
    monkeypatch.setattr(edition_services, "chosen_records", _chosen)

    async def _prepare(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return SimpleNamespace(chat_state={"conversation_id": "c-9"}, query_info={})

    async def _run(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        yield "frame"

    with (
        patch.object(stream_bridge, "prepare_chat_state", new=_prepare),
        patch.object(stream_bridge, "_open_context", new=lambda *a, **k: (MagicMock(), MagicMock(), MagicMock())),
        patch.object(stream_bridge, "_stream_run", new=_run),
    ):
        _ = [
            f async for f in stream_bridge.run_chat_stream(
                query_info={"query": "q", "chatMode": "internal_search", "conversationId": "c-from-client"},
                user_info={"userId": "user-1", "orgId": "org-from-client"},
                llm=MagicMock(), policy=INTERNAL_SEARCH_POLICY, log=MagicMock(), retrieval_service=MagicMock(),
                graph_provider=MagicMock(), reranker_service=MagicMock(), config_service=MagicMock(),
            )
        ]
    [context] = seen
    # The org is the one the request is bound to, never the payload's; the conversation is the request state's own.
    assert (context.org_id, context.user_id, context.conversation_id) == ("org-1", "user-1", "c-9")


async def test_cancellation_while_the_request_is_set_up_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(asyncio.CancelledError):
        await _setup_state(monkeypatch, asyncio.CancelledError())


# ---- the request's setup in run_agent_loop_stream (Agent mode and saved agents) ----


async def _agent_setup_state(monkeypatch: pytest.MonkeyPatch, answer: Any) -> dict[str, Any]:  # noqa: ANN401
    """Run ``run_agent_loop_stream`` up to the point it opens its context; the state it hands on."""
    _install(monkeypatch, answer)
    chat_state: dict[str, Any] = {
        "review_strict": False, CHOSEN_RECORD_IDS_STATE_KEY: (), CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY: False,
        "conversation_id": "c-1", "org_id": "org-1", "user_id": "user-1",
    }
    opened: list[dict[str, Any]] = []

    def _open(state: dict[str, Any], **kwargs: Any) -> Any:  # noqa: ANN401
        opened.append({k: v for k, v in state.items() if k in chat_state})
        return MagicMock(), MagicMock(), MagicMock()

    async def _run(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        yield "frame"

    with (
        patch("app.utils.connector_instances.fetch_user_connector_instances", AsyncMock(return_value=[])),
        patch("app.modules.agents.qna.chat_state.build_initial_state", lambda *a, **k: chat_state),
        patch.object(stream_bridge, "demo_exclusions_for_run", AsyncMock(return_value=None)),
        patch.object(stream_bridge, "exclude_from_query", lambda q, _e: q),
        patch.object(stream_bridge, "exclude_from_state", lambda *_a, **_k: None),
        patch.object(stream_bridge, "note_org_real_data", AsyncMock()),
        patch.object(stream_bridge, "_open_context", new=_open),
        patch.object(stream_bridge, "_stream_run", new=_run),
    ):
        frames = [
            frame async for frame in stream_bridge.run_agent_loop_stream(
                query_info={"query": "q", "chatMode": "quick"}, user_info={"userId": "user-1", "orgId": "org-1"},
                llm=MagicMock(), log=MagicMock(), retrieval_service=MagicMock(), graph_provider=MagicMock(),
                reranker_service=MagicMock(), config_service=MagicMock(),
            )
        ]
    assert frames == ["frame"]
    [state_at_open] = opened
    return state_at_open


async def test_an_agent_run_carries_the_chosen_records_too(monkeypatch: pytest.MonkeyPatch) -> None:
    state = await _agent_setup_state(monkeypatch, ChosenRecords(record_ids=("rec-a",)))
    assert state["review_strict"] is True
    assert state[CHOSEN_RECORD_IDS_STATE_KEY] == ("rec-a",)


async def test_an_agent_run_with_no_choice_is_left_as_it_was(monkeypatch: pytest.MonkeyPatch) -> None:
    state = await _agent_setup_state(monkeypatch, None)
    assert state["review_strict"] is False
    assert state[CHOSEN_RECORD_IDS_STATE_KEY] == ()
    assert state[CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY] is False
