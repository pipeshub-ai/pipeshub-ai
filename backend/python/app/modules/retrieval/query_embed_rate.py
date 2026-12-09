"""Search-side hooks of the embedding rate limiter.

A search never waits on the limiter. Its embedding is debited by the wrapper every remote client carries; this module only
(1) keeps the key's limits current from the config the service already reads, and (2) lets a provider 429 on a query
pause the key for the fleet.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, TypeVar

from app.core.org_context import spawn_detached
from app.services.llm_gateway.embedding_gateway import EmbeddingGateway, retry_after_of
from app.services.spend_guard.retry_policy import RetryKind

if TYPE_CHECKING:
    from collections.abc import Awaitable

logger = logging.getLogger(__name__)
T = TypeVar("T")


def apply_query_limits(config_service: Any, entry: Any) -> bool:  # noqa: ANN401 - ConfigurationService, config entry
    """Write the selected embedding entry's limits to the registry and register the reader that refreshes them.

    No I/O, never raises. Returns whether the entry has a limit (a flip of this decides the local classification)."""
    try:
        from app.services.llm_gateway.embed_rate import (
            apply_embedding_limits,
            bucket_key_for,
            entry_reader,
        )
        from app.utils.aimodels import rate_limit_of

        configuration = (entry or {}).get("configuration") or {}
        limited = rate_limit_of(configuration) is not None
        provider = (entry or {}).get("provider")
        if provider:
            # The reader bypasses the configuration cache and raises on a failed read: only a successful read may clear a limit.
            apply_embedding_limits(entry, entry_reader(config_service, bucket_key_for(provider, configuration)))
        return limited
    except Exception as e:
        logger.warning("embed_rate.query_apply_failed", extra={"error_class": type(e).__name__})
        return False


def note_query_throttle(embeddings: object, exc: BaseException) -> None:
    """A provider 429 on a query pauses the key (epoch-less: it escalates only when no pause is running). Not awaited,
    never raises, and a no-op for a client without a limit."""
    try:
        if EmbeddingGateway.retry_kind(exc) is not RetryKind.THROTTLE:
            return
        from app.services.llm_gateway.embed_rate import embed_limiter_of
        from app.services.llm_gateway.rate_bucket import debits_open

        adapter = embed_limiter_of(embeddings)
        if adapter is None or adapter.limits is None or not debits_open():
            return
        hint = retry_after_of(exc)
        spawn_detached(adapter.bucket.throttled(None, hint), name="embed-rate-query-throttle")
    except Exception as e:
        logger.warning("embed_rate.query_throttle_failed", extra={"error_class": type(e).__name__})


async def reporting_throttles(embeddings: object, attempt: Awaitable[T]) -> T:
    """Await one embedding attempt; a provider 429 on it is reported to the limiter, then raised unchanged."""
    try:
        return await attempt
    except Exception as exc:
        note_query_throttle(embeddings, exc)
        raise
