"""`provider_failures` (`app/agents/agent_loop/hooks/provider_failures.py`): an org's admins hear once a day that chats
keep failing on its AI model provider, and the failure itself is unchanged."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent_loop_lib.core.exceptions import TOOLS_UNSUPPORTED_CODE, TransportError
from app.agents.agent_loop.hooks import provider_failures as module
from app.agents.agent_loop.hooks.provider_failures import (
    FAILURES_BEFORE_NOTICE,
    provider_failures,
)
from app.services.notification.types import NotificationRecipientRole, NotificationType


@pytest.fixture(autouse=True)
def _fresh_counts() -> None:
    module._failures.clear()
    module._told.clear()


async def _fail(middleware, exc: Exception) -> None:
    async def call() -> None:
        raise exc

    with pytest.raises(type(exc)):
        await middleware(call)


async def _settle() -> None:
    while module._tasks:
        await asyncio.gather(*list(module._tasks))


async def test_the_fifth_failure_of_a_day_tells_the_admins_once() -> None:
    tell = AsyncMock(return_value=True)
    middleware = provider_failures("org-1", "openAI", MagicMock())
    with patch.object(module, "tell_admins", tell):
        for _ in range(FAILURES_BEFORE_NOTICE + 3):
            await _fail(middleware, TransportError("down", status_code=503))
        await _settle()

    tell.assert_awaited_once()
    assert tell.await_args.args[:2] == ("org-1", "openAI")


async def test_requests_the_provider_refused_for_what_they_asked_are_not_counted() -> None:
    tell = AsyncMock(return_value=True)
    middleware = provider_failures("org-1", "openAI", MagicMock())
    with patch.object(module, "tell_admins", tell):
        for _ in range(FAILURES_BEFORE_NOTICE + 1):
            await _fail(middleware, TransportError("too long", status_code=400))
            await _fail(middleware, ValueError("not a transport failure"))
        await _settle()

    tell.assert_not_awaited()


async def test_each_org_and_provider_is_counted_apart_and_a_success_passes_through() -> None:
    tell = AsyncMock(return_value=True)
    with patch.object(module, "tell_admins", tell):
        for _ in range(FAILURES_BEFORE_NOTICE - 1):
            await _fail(provider_failures("org-1", "openAI", MagicMock()), TransportError("x", status_code=None))
            await _fail(provider_failures("org-2", "openAI", MagicMock()), TransportError("x", status_code=401))
            await _fail(provider_failures("org-1", "anthropic", MagicMock()), TransportError("x", status_code=500))
        await _settle()

        async def ok() -> str:
            return "answer"

        assert await provider_failures("org-1", "openAI", MagicMock())(ok) == "answer"

    tell.assert_not_awaited()


def test_a_new_day_starts_the_count_again() -> None:
    day = 86_400
    assert module.count_failure("org-1", "p", now=10 * day) == 1
    assert module.count_failure("org-1", "p", now=10 * day + 5) == 2
    assert module.count_failure("org-1", "p", now=11 * day) == 1
    assert len(module._failures) == 1


async def test_the_notice_goes_to_the_admins_with_an_email_and_a_daily_key() -> None:
    publish = AsyncMock(return_value=True)
    service = MagicMock(publish_notification=publish)
    with patch.object(module, "_messaging", AsyncMock(return_value=MagicMock())), \
         patch("app.services.notification.notification_service.NotificationService", return_value=service):
        assert await module.tell_admins("org-1", "openAI", MagicMock(), 20000) is True

    kwargs = publish.await_args.kwargs
    assert kwargs["org_id"] == "org-1"
    assert kwargs["type"] is NotificationType.LLM_PROVIDER_FAILING
    assert kwargs["recipient_roles"] == [NotificationRecipientRole.ADMIN]
    assert kwargs["dedupe_key"] == "llmProviderFailing:openAI:20000"
    assert kwargs["email_template"] == "llm.providerFailing"
    assert "openAI" in kwargs["message"]


async def test_a_broker_that_cannot_be_reached_tells_no_one_and_does_not_raise() -> None:
    with patch.object(module, "_messaging", AsyncMock(side_effect=RuntimeError("no broker"))):
        assert await module.tell_admins("org-1", "openAI", MagicMock(), 1) is False


async def test_a_notice_that_could_not_be_sent_is_tried_again_and_then_not() -> None:
    tell = AsyncMock(side_effect=[False, True, True])
    middleware = provider_failures("org-1", "openAI", MagicMock())
    with patch.object(module, "tell_admins", tell):
        for _ in range(FAILURES_BEFORE_NOTICE + 3):
            await _fail(middleware, TransportError("down", status_code=503))
            await _settle()

    assert tell.await_count == 2


async def test_a_model_that_cannot_bind_tools_is_not_a_provider_failure() -> None:
    tell = AsyncMock(return_value=True)
    middleware = provider_failures("org-1", "openAI", MagicMock())
    with patch.object(module, "tell_admins", tell):
        for _ in range(FAILURES_BEFORE_NOTICE + 1):
            await _fail(middleware, TransportError("no tools", code=TOOLS_UNSUPPORTED_CODE))
        await _settle()

    tell.assert_not_awaited()

@pytest.mark.parametrize("code", ["content_filter", "model_busy"])
async def test_a_refusal_or_busy_slot_is_not_a_provider_failure(code: str) -> None:
    tell = AsyncMock(return_value=True)
    middleware = provider_failures("org-1", "openAI", MagicMock())
    with patch.object(module, "tell_admins", tell):
        for _ in range(FAILURES_BEFORE_NOTICE + 1):
            await _fail(middleware, TransportError("refused", code=code))
        await _settle()

    tell.assert_not_awaited()
