"""A durable chat run carries what the agent path carries: the pick a re-answer applies (``answerChoice``) and the
records chosen earlier in the conversation, which make the retrieval review strict."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from app.harness.assembly.chat import build_chat_environment
from app.harness.assembly.context import KnowledgeScope
from app.modules.retrieval.chosen_records import CHOSEN_RECORD_IDS_STATE_KEY

PICK = {"blockId": "b1", "options": [{"id": "o1", "recordId": "r1"}]}


class _Stop(Exception):
    """Raised where the context is built, carrying what it would be built from."""

    def __init__(self, query_info: dict[str, Any], state: dict[str, Any]) -> None:
        super().__init__("stop")
        self.query_info = query_info
        self.state = state


class _Graph:
    async def get_user_by_user_id(self, user_id: str, **_kwargs: object) -> dict[str, Any]:
        return {"_key": "k", "email": "person@example.com", "fullName": "Person"}

    async def get_document(self, *_args: object, **_kwargs: object) -> None:
        return None


async def _value(value: object) -> object:
    return value


async def _built(**run_fields: Any) -> _Stop:  # noqa: ANN401
    services = SimpleNamespace(
        logger=lambda: logging.getLogger("t"),
        config_service=lambda: None,
        graph_provider=lambda: _value(_Graph()),
        retrieval_service=lambda: _value(None),
        entity_vector_store=lambda _org: _value(None),
    )
    run = SimpleNamespace(
        actor_id="person", org_id="org-1", chat=SimpleNamespace(policy=lambda: SimpleNamespace(name="quick")),
        attachments=[], previous_conversations=[], history_pinned=False, knowledge=KnowledgeScope(), query="q", chat_mode="quick", timezone=None,
        prompt_time=None, admitted_on=None, locale=None, session_id="s", run_id="r", include_retrieval_context=False,
        keyword_search_budget=None, model=SimpleNamespace(model_name="m", model_key="k"),
        answer_choice=None, chosen_record_ids=(), chosen_records_unavailable=False, turn_filters={}, turn_time_range=None,
        invocation=lambda *, assistant: "assistant" if assistant else "saved_agent",
    )
    for name, value in run_fields.items():
        setattr(run, name, value)
    model = SimpleNamespace(chat_model=lambda: None, is_multimodal=False, provider="p", context_length=None)
    seen: dict[str, Any] = {}

    async def prepare(query_info: dict[str, Any], *_args: object, **_kwargs: object) -> Any:  # noqa: ANN401
        seen["query_info"] = query_info
        return SimpleNamespace(chat_state={CHOSEN_RECORD_IDS_STATE_KEY: (), "review_strict": False})

    def from_chat_state(state: dict[str, Any], **_kwargs: object) -> None:
        raise _Stop(seen["query_info"], dict(state))

    async def no_attachments(*_args: object, **_kwargs: object) -> tuple[list, list]:
        return [], []

    with patch("app.agents.chat_modes.setup.prepare_chat_state", prepare), \
            patch("app.agents.agent_loop.context.AgentContext.from_chat_state", from_chat_state), \
            patch("app.utils.attachment_utils.keep_accessible_attachments", no_attachments), \
            pytest.raises(_Stop) as stopped:
        await build_chat_environment(run, services, model)
    return stopped.value


@pytest.mark.asyncio
async def test_a_re_answer_carries_its_pick_into_the_chat_state() -> None:
    assert (await _built(answer_choice=PICK)).query_info["answerChoice"] == PICK


@pytest.mark.asyncio
async def test_an_ordinary_turn_carries_no_pick() -> None:
    assert (await _built()).query_info["answerChoice"] is None


@pytest.mark.asyncio
async def test_carried_chosen_records_make_the_review_strict_before_the_context_is_built() -> None:
    state = (await _built(chosen_record_ids=("r1",))).state
    assert state[CHOSEN_RECORD_IDS_STATE_KEY] == ("r1",)
    assert state["review_strict"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [{}, {"chosen_record_ids": ("r1",), "chosen_records_unavailable": True}])
async def test_no_choice_or_an_unavailable_one_leaves_the_run_not_strict(fields: dict[str, Any]) -> None:
    state = (await _built(**fields)).state
    assert state[CHOSEN_RECORD_IDS_STATE_KEY] == ()
    assert state["review_strict"] is False
