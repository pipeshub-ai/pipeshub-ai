"""The handler of ``Topic.MEMORY_INDEX_EVENTS``: one wake-up, one partition caught up.

A wake-up is a ``StreamMessage`` whose payload is ``{"partitionKey"}`` (the org is the envelope's context) and nothing else; what changed is read from the authority, so a
redelivered or reordered wake-up does the same work again and a lost one is made up by the next wake-up or pass.
While ``ENVELOPE_SIGN`` is off nothing is signed, and the org is the one the consumer bound from ``payload.orgId``, as for
every other topic; while it is on, only a verified envelope names the org (a stripped message is refused here even in
shadow mode). A wake-up carries no content, so a forged one can only ask for a pass the authority decides.
Threat model: with signing off the broker is inside the trust boundary, as on every topic (a broker writer can already
forge record, sync and delete events for any org), so which harness-on org's due catch-up runs is not guarded here;
``ENVELOPE_SIGN=true`` is that control. What is guarded: a hint for a partition Node never marked creates no state and
spends nothing (``MemoryIndexHost.catch_up``, ``MemoryProjector.catch_up``), and the consumer keeps no inbox row for it.
A malformed wake-up can never succeed and is dropped (``NonRetryableError``); a projection failure is logged once and
raised, so the consumer retries it (messaging AGENTS.md).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.envelope import sign_enabled
from app.core.org_context import for_org, peek
from app.exceptions.non_retryable import NonRetryableError
from app.modules.memory_index.items import PartitionKey
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    import logging

    from app.modules.memory_index.projector import MemoryProjector
    from app.services.messaging.config import StreamMessage


VERIFIED_SOURCE = "envelope"  # OrgContext.source of a context the consumer verified from a signed envelope
UNSIGNED_SOURCE = "legacy-payload"  # OrgContext.source of a context the consumer bound from an unsigned payload.orgId


class MalformedWakeUp(NonRetryableError):
    """A wake-up without a valid org or partition key."""


class MemoryWakeUpHandler:
    """A ``MessageHandler``: called with the consumer's ``StreamMessage``, whose payload is ``{"partitionKey"}``. The org is the
    context the consumer opened the message with, never the message's ``orgId`` field; with signing on, a verified one only."""

    def __init__(self, projector: MemoryProjector, logger: logging.Logger) -> None:
        self._projector = projector
        self._logger = logger

    async def __call__(self, message: StreamMessage) -> bool:
        # The indexing consumers attach the context to the message; the generic consumers (Kafka, Redis Streams, PostgreSQL)
        # bind it around the handler instead (message_log.bind_opened, bind_optional), leaving org_ctx unset.
        ctx = message.org_ctx or peek()
        org_id = getattr(ctx, "org_id", None)
        sources = (VERIFIED_SOURCE,) if sign_enabled() else (VERIFIED_SOURCE, UNSIGNED_SOURCE)
        if getattr(ctx, "source", None) not in sources or not isinstance(org_id, str) or not org_id:
            raise MalformedWakeUp("a memory wake-up carries the org its envelope was opened with")
        payload = message.payload if isinstance(message.payload, dict) else {}
        try:
            partition = PartitionKey.parse(payload.get("partitionKey"))
        except ValueError as e:
            raise MalformedWakeUp("a memory wake-up names a valid partition") from e
        with for_org(org_id, job="memory_projection"):
            try:
                result = await self._projector.catch_up(org_id, partition)
            except Exception as e:
                log_failure(self._logger, "memory_index.catch_up_failed", e, include_error_text=False, org_id=org_id)
                raise
        # An incomplete pass (a write that did not land, an item still changing) asks for the wake-up again.
        return result.complete
