"""`POST /chat/steer` (`steer_chat_stream`, `app/api/routes/chatbot.py`): a question sent to a run that
is answering. Called directly, as `test_chatbot_cancel.py` does."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.agents.agent_loop.cancellation.registry import RunOwner
from app.agents.agent_loop.steering import STEER_REGISTRY, SteerInbox
from app.core.org_context import OrgContext, bind

if TYPE_CHECKING:
    from collections.abc import Iterator


def _request(body: dict, user: dict | None = None) -> MagicMock:
    request = MagicMock()
    request.json = AsyncMock(return_value=body)
    request.state.user = user if user is not None else {"userId": "user-1", "orgId": "org-1"}
    return request


def _body(run_id: str, **extra: object) -> dict:
    return {"runId": run_id, "conversationId": "conv-1", "clientMessageId": "m1", "text": "also 2025", **extra}


@pytest.fixture(autouse=True)
def _caller_in_org1() -> Iterator[None]:
    with bind(OrgContext(org_id="org-1", user_id="user-1", kind="user", source="jwt", request_id="-")):
        yield


@pytest.fixture
def run_id() -> Iterator[tuple[str, SteerInbox]]:
    run = str(uuid.uuid4())
    inbox = STEER_REGISTRY.register(run, RunOwner(user_id="user-1", org_id="org-1", conversation_id="conv-1"))
    yield run, inbox
    STEER_REGISTRY.unregister(run)


async def test_the_owner_gets_the_question_into_the_run(run_id) -> None:
    from app.api.routes.chatbot import steer_chat_stream

    run, inbox = run_id
    assert await steer_chat_stream(_request(_body(run))) == {"status": "accepted"}
    assert [(i.id, i.text) for i in await inbox.drain()] == [("m1", "also 2025")]


async def test_a_run_that_is_over_or_elsewhere_is_not_active_not_an_error() -> None:
    from app.api.routes.chatbot import steer_chat_stream

    assert await steer_chat_stream(_request(_body(str(uuid.uuid4())))) == {"status": "not_active"}


async def test_another_user_gets_403_and_nothing_is_queued(run_id) -> None:
    from app.api.routes.chatbot import steer_chat_stream

    run, inbox = run_id
    with pytest.raises(HTTPException) as err:
        await steer_chat_stream(_request(_body(run), user={"userId": "user-2", "orgId": "org-1"}))
    assert err.value.status_code == 403
    assert await inbox.drain() == []


async def test_an_empty_text_or_a_bad_run_id_is_a_400(run_id) -> None:
    from app.api.routes.chatbot import steer_chat_stream

    run, _ = run_id
    for body in (_body(run, text=""), _body("not-a-uuid")):
        with pytest.raises(HTTPException) as err:
            await steer_chat_stream(_request(body))
        assert err.value.status_code == 400
