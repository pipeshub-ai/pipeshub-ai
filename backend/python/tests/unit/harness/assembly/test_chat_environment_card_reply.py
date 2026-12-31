"""A built-in chat run hands the loop the card reply's checked option ids and the admission's open-card decision, as an
agent run does: without them the loop reads the reply from its text alone."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from app.harness.assembly.card_reply import card_reply_query_fields
from app.harness.assembly.chat import build_chat_environment
from tests.unit.harness.assembly.test_chat_environment_user import _Graph, _value

ANSWERS = ({"questionUuid": "q-1", "optionIds": ["rec-expense"]},)


class _Stop(Exception):
    def __init__(self, query: dict[str, Any]) -> None:
        super().__init__("stop")
        self.query = query


def _run(card_answers: tuple, open_card_reply: bool) -> SimpleNamespace:
    return SimpleNamespace(
        actor_id="person", org_id="org-here", chat=SimpleNamespace(policy=lambda: SimpleNamespace(name="quick")),
        attachments=[], previous_conversations=[], history_pinned=False, knowledge=None, query="q", chat_mode="quick",
        timezone=None, prompt_time=None, admitted_on=None, locale=None, session_id="s", run_id="r",
        include_retrieval_context=False, keyword_search_budget=None, answer_choice=None, model=SimpleNamespace(model_name="m", model_key="k"),
        turn_filters={}, turn_time_range=None, card_answers=card_answers, open_card_reply=open_card_reply,
    )


async def _chat_query(run: SimpleNamespace) -> dict[str, Any]:
    services = SimpleNamespace(
        logger=lambda: logging.getLogger("t"),
        config_service=lambda: None,
        graph_provider=lambda: _value(_Graph()),
        retrieval_service=lambda: _value(None),
        entity_vector_store=lambda _org: _value(None),
    )
    model = SimpleNamespace(chat_model=lambda: None, is_multimodal=False, provider="p", context_length=None)

    async def stop(query: dict, *_args: object, **_kwargs: object) -> None:
        raise _Stop(query)

    async def no_attachments(*_args: object, **_kwargs: object) -> tuple[list, list]:
        return [], []

    with patch("app.agents.chat_modes.setup.prepare_chat_state", stop), \
            patch("app.utils.attachment_utils.keep_accessible_attachments", no_attachments), \
            patch("app.harness.assembly.scope.requested_filters", lambda _knowledge: {}), \
            pytest.raises(_Stop) as stopped:
        await build_chat_environment(run, services, model)
    return stopped.value.query


@pytest.mark.asyncio
async def test_the_chat_request_carries_the_checked_ids_and_the_open_card_decision() -> None:
    query = await _chat_query(_run(ANSWERS, True))
    assert query["answers"] == list(ANSWERS)
    assert query["openCardReply"] is True


@pytest.mark.asyncio
async def test_a_run_with_no_checked_ids_sends_none() -> None:
    query = await _chat_query(_run((), False))
    assert query["answers"] is None
    assert query["openCardReply"] is False


def test_both_environments_build_the_fields_the_same_way() -> None:
    assert card_reply_query_fields(_run(ANSWERS, True)) == {"answers": list(ANSWERS), "openCardReply": True}
