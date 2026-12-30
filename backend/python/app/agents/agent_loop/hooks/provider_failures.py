"""`provider_failures`: tells an org's admins when chats keep failing on its AI model provider.

A `PRE_MODEL_CALL` wrap middleware registered outside `retry_with_status`, so it sees a model call only once every
retry has failed. The FAILURES_BEFORE_NOTICE-th such failure of an org's provider in a day sends the org's admins an
inbox notice and an email; the notice's dedupe key keeps it to one per admin per provider per day across processes.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from app.agent_loop_lib.core.exceptions import TOOLS_UNSUPPORTED_CODE, TransportError
from app.core.org_context import spawn_in_request
from app.services.notification.types import (
    NotificationOrigin,
    NotificationRecipientRole,
    NotificationSeverity,
    NotificationType,
)
from app.utils import error_class
from harness_core.models.transports.reply_end import ANSWER_CUT_OFF

if TYPE_CHECKING:
    from app.agent_loop_lib.core.responses import ModelResponse
    from app.agent_loop_lib.hooks.middleware.wrapper import WrapMiddleware, WrapNext

logger = logging.getLogger(__name__)

FAILURES_BEFORE_NOTICE = 5
EMAIL_TEMPLATE = "llm.providerFailing"
AI_MODELS_LINK = "/workspace/ai-models/"
_DAY_S = 86_400
# A request the provider refused for what it asked (too long, malformed) says nothing about the provider.
_REQUEST_FAULTS = frozenset({400, 404, 413, 422})

# shortcut: counted per process, so a busy install with many pods reaches the count later; a shared counter (the KV
# store) if admins should hear sooner.
_failures: dict[tuple[str, str, int], int] = {}
_tasks: set[asyncio.Task[bool]] = set()
# Notices sent or being sent; a failed send leaves, so the next failure tries again.
_told: set[tuple[str, str, int]] = set()
_producer: Any = None
_producer_lock = asyncio.Lock()


def _is_provider_fault(exc: TransportError) -> bool:
    # Binding tools fails in this process, before the provider is asked anything; a content-filter refusal is the provider working,
    # a busy local model slot was never refused by it, and a reply that was cut off had been reached and answered.
    return exc.status_code not in _REQUEST_FAULTS and exc.code not in (
        TOOLS_UNSUPPORTED_CODE, "content_filter", "model_busy", ANSWER_CUT_OFF,
    )


def count_failure(org_id: str, provider: str, now: float | None = None) -> int:
    """This failure's number among the org's failures on the provider today (UTC)."""
    day = int((time.time() if now is None else now) // _DAY_S)
    for key in [k for k in _failures if k[2] != day]:
        del _failures[key]
    _told.difference_update([k for k in _told if k[2] != day])
    key = (org_id, provider, day)
    _failures[key] = _failures.get(key, 0) + 1
    return _failures[key]


async def _messaging(config_service: Any) -> Any:  # noqa: ANN401
    """One broker producer for this process, made on the first notice."""
    global _producer  # noqa: PLW0603
    async with _producer_lock:
        if _producer is None:
            from app.services.messaging.config import get_message_broker_type
            from app.services.messaging.messaging_factory import MessagingFactory
            from app.services.messaging.utils import MessagingUtils

            config = await MessagingUtils.create_producer_config_from_service(config_service, "provider_failures")
            producer = MessagingFactory.create_producer(broker_type=get_message_broker_type(), logger=logger, config=config)
            await producer.initialize()
            _producer = producer
    return _producer


async def tell_admins(org_id: str, provider: str, config_service: Any, day: int) -> bool:  # noqa: ANN401
    """Sends the org's admins the notice. Never raises."""
    from app.connectors.services.kafka_service import KafkaService
    from app.services.notification.notification_service import NotificationService

    try:
        producer = await _messaging(config_service)
        service = NotificationService(KafkaService(config_service, logger, producer), logger)
        return await service.publish_notification(
            org_id=org_id,
            origin=NotificationOrigin.AI,
            type=NotificationType.LLM_PROVIDER_FAILING,
            severity=NotificationSeverity.ERROR,
            title="Chats are failing on an AI model provider",
            message=(
                f"Chats failed {FAILURES_BEFORE_NOTICE} times today because the {provider} model provider could not be "
                "reached or refused the request. Check the provider's key and status in AI models."
            ),
            redirect_link=AI_MODELS_LINK,
            recipient_roles=[NotificationRecipientRole.ADMIN],
            dedupe_key=f"llmProviderFailing:{provider}:{day}",
            email_template=EMAIL_TEMPLATE,
        )
    except Exception as e:
        error_class.log_failure(logger, "provider_failures.notice_failed", e, include_error_text=False)
        return False


def _send(key: tuple[str, str, int], config_service: Any) -> None:  # noqa: ANN401
    org_id, provider, day = key
    _told.add(key)
    task = spawn_in_request(tell_admins(org_id, provider, config_service, day))
    _tasks.add(task)

    def _done(done: asyncio.Task[bool]) -> None:
        _tasks.discard(done)
        if done.cancelled() or done.exception() is not None or not done.result():
            _told.discard(key)

    task.add_done_callback(_done)


def provider_failures(org_id: str, provider: str, config_service: Any) -> WrapMiddleware[ModelResponse]:  # noqa: ANN401
    """The wrap middleware for one run: counts a model call that failed on the provider and, at the count, sends the
    notice in the background. The failure itself goes on unchanged."""

    async def _wrapper(next_fn: WrapNext[ModelResponse]) -> ModelResponse:
        try:
            return await next_fn()
        except TransportError as exc:
            if org_id and config_service is not None and _is_provider_fault(exc):
                now = time.time()
                name, day = provider or "unknown", int(now // _DAY_S)
                key = (org_id, name, day)
                if count_failure(org_id, name, now) >= FAILURES_BEFORE_NOTICE and key not in _told:
                    _send(key, config_service)
            raise

    return _wrapper


__all__ = ["FAILURES_BEFORE_NOTICE", "count_failure", "provider_failures", "tell_admins"]
