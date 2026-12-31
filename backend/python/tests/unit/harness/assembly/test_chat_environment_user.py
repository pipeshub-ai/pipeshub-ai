"""A harness chat run reads the asking user in the run's organization: a person in two organizations has a user record
in each, and the prompt must name this organization's one."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from app.harness.assembly.chat import build_chat_environment


class _Stop(Exception):
    """Raised where the chat state would be prepared, carrying what the environment would hand it."""

    def __init__(self, user_info: dict[str, Any]) -> None:
        super().__init__("stop")
        self.user_info = user_info


class _Graph:
    """Two user records with one userId: the request's organization decides which one is read."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str | None]] = []

    async def get_user_by_user_id(self, user_id: str, *, raise_on_error: bool = False, org_id: str | None = None) -> dict:
        self.asked.append((user_id, org_id))
        if org_id == "org-here":
            return {"_key": "here", "email": "here@example.com", "fullName": "Here"}
        return {"_key": "there", "email": "there@example.com", "fullName": "There"}

    async def get_document(self, *_args: object, **_kwargs: object) -> None:
        return None


async def _value(value: object) -> object:
    return value


@pytest.mark.asyncio
async def test_the_run_reads_the_users_record_in_the_runs_organization() -> None:
    graph = _Graph()
    services = SimpleNamespace(
        logger=lambda: logging.getLogger("t"),
        config_service=lambda: None,
        graph_provider=lambda: _value(graph),
        retrieval_service=lambda: _value(None),
        entity_vector_store=lambda _org: _value(None),
    )
    run = SimpleNamespace(
        actor_id="person", org_id="org-here", chat=SimpleNamespace(policy=lambda: SimpleNamespace(name="quick")),
        attachments=[], previous_conversations=[], history_pinned=False, knowledge=None, query="q", chat_mode="quick", timezone=None,
        prompt_time=None, admitted_on=None, locale=None, session_id="s", run_id="r", include_retrieval_context=False,
        keyword_search_budget=None, model=SimpleNamespace(model_name="m", model_key="k"), answer_choice=None, turn_filters={}, turn_time_range=None,
        card_answers=(), open_card_reply=False,
    )
    model = SimpleNamespace(chat_model=lambda: None, is_multimodal=False, provider="p", context_length=None)

    async def stop(_query: dict, user_info: dict, *_args: object, **_kwargs: object) -> None:
        raise _Stop(user_info)

    async def no_attachments(*_args: object, **_kwargs: object) -> tuple[list, list]:
        return [], []

    with patch("app.agents.chat_modes.setup.prepare_chat_state", stop), \
            patch("app.utils.attachment_utils.keep_accessible_attachments", no_attachments), \
            patch("app.harness.assembly.scope.requested_filters", lambda _knowledge: {}), \
            pytest.raises(_Stop) as stopped:
        await build_chat_environment(run, services, model)

    assert ("person", "org-here") in graph.asked
    assert stopped.value.user_info["userEmail"] == "here@example.com"
    assert stopped.value.user_info["userKey"] == "here"
