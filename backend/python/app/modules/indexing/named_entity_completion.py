"""Extract again the named entities of records whose extraction left text unread.

Indexing extracts within a call budget (``max_llm_windows``) or with an agent
that can stop before reading every block. Such an extraction is written as it
is, and ``SinkOrchestrator`` queues the record (``needs_reextract``): a job on the
record's persist-retry marker with ``reextract`` set. This loop works those jobs:
it reads the record's stored blocks from its blob and extracts in single calls
with ``REEXTRACT_MAX_WINDOWS`` windows. Nothing is parsed or embedded again.

The jobs run in the background on one replica (a Redis leader lease), and only
while at least half of the indexing LLM slots are free, so they never slow the
indexing of new content. Extraction takes seconds to minutes, so it runs without
the record's lease; the write then takes the lease, like a persist retry, and
lands only while its job is still the one it read. A normal write of the record
(it was indexed again meanwhile) drops the job in its own transaction, and that
write extracted afresh.

A written completion replaces the extraction the ``entities`` stage kept for the
revision. When it cannot (a record indexed before the stage, a newer run, an
error), a later re-projection writes the older extraction again, and that
write queues the record once more, so the record settles on the complete set.
Queuing here instead would never settle a record the stage has no state for.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import math
import os
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.core.org_context import for_org, system
from app.modules.indexing.named_entity_persist_retry import (
    _BUSY,
    StoredContentUnreadableError,
    _count_failure,
    _under_record_lease,
)
from app.modules.indexing.vector_membership_backfill import (
    VectorMembershipBackfillLeaderLock,
)
from app.modules.named_entities.domain.models import model_failed
from app.modules.named_entities.kept import keep_extraction
from app.modules.named_entities.stage import REEXTRACT_MAX_WINDOWS
from app.modules.named_entities.strategies.single_call import WINDOW_TIMEOUT_SECONDS
from app.services.graph_db.common.record_visibility import is_live_record
from app.services.messaging.utils import MessagingUtils
from app.services.model_identity.boundary import config_service_of
from app.services.model_identity.principal import service_principal
from app.services.model_identity.runtime import call_scope
from app.services.model_identity.workload import Workload
from app.utils.concurrency import (
    MAX_CONCURRENT_INDEXING_LLM_CALLS,
    indexing_llm_slots_remaining,
)
from app.utils.error_class import log_failure
from app.utils.worker_scaling import scaled

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractAsyncContextManager
    from logging import Logger

    from app.modules.transformers.sink_orchestrator import SinkOrchestrator
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

MAX_REEXTRACT_ATTEMPTS = 5
# A ceiling for a hung run, not a budget: every window may use all of its calls.
EXTRACT_TIMEOUT_SECONDS = REEXTRACT_MAX_WINDOWS * WINDOW_TIMEOUT_SECONDS
# Records per pass: each is up to REEXTRACT_MAX_WINDOWS model calls.
PAGE_SIZE = 4
STARTUP_GRACE_SECONDS = 300.0
DEFAULT_INTERVAL_SECONDS = 60.0
LEADER_KEY = "named_entity_completion:leader"
_LEASE_MARGIN_SECONDS = 15 * 60

logger = logging.getLogger(__name__)


def llm_mostly_free() -> bool:
    """At least half of the indexing LLM slots are free in this process."""
    return indexing_llm_slots_remaining() * 2 >= scaled(MAX_CONCURRENT_INDEXING_LLM_CALLS)


async def complete_named_entities(
    *,
    graph_provider: IGraphDBProvider,
    sink: SinkOrchestrator | None,
    logger: Logger,
    page_size: int = PAGE_SIZE,
    concurrency_manager=None,  # noqa: ANN001 - the indexing concurrency manager, when distributed
    still_leader: Callable[[], bool] | None = None,
    config_service=None,  # noqa: ANN001 - reads the org's identity policy for the model gateway
    record_scope: Callable[[str | None, str], AbstractAsyncContextManager[object]] | None = None,
) -> int:
    """Work the due re-extraction jobs. Returns how many records were written.
    ``still_leader``: checked before each record; the pass stops once it is false.
    ``record_scope``: the event processor's ``reextract_scope``, entered around each record's model calls."""
    if sink is None or not llm_mostly_free():
        return 0
    # The read spans every organisation; each row's work is bound to the organisation the row carries.
    with system("named_entity_completion"):
        rows = await graph_provider.get_due_named_entity_persist_retries(page_size, reextract=True)
    written = 0
    for row in rows:
        if still_leader is not None and not still_leader():
            logger.warning("named_entity_completion: lost the leader lease; stopping this pass")
            break
        record_id, org_id, due = row.get("recordId"), row.get("orgId"), row.get("dueAt")
        if not record_id or due is None:
            continue
        # A legacy marker without an org (Arango/Neo4j only; PostgreSQL stamps its partition's) runs unbound, as before.
        with for_org(str(org_id), job="named_entity_completion") if org_id else contextlib.nullcontext():
            attempts = int(row.get("attempts") or 0)
            if attempts > MAX_REEXTRACT_ATTEMPTS:
                logger.warning(
                    "named_entity_completion: giving up on record %s after %d failures; "
                    "it is extracted again when next indexed", record_id, attempts,
                )
                await graph_provider.clear_named_entity_persist_retry(record_id, due)
                continue
            try:
                scope = record_scope(org_id, str(record_id)) if record_scope is not None else contextlib.nullcontext()
                async with scope, call_scope(
                    service_principal("named-entity-completion", str(org_id or "")),
                    Workload.EXTRACTION,
                    config_service=config_service,
                    record_id=str(record_id),
                ):
                    outcome = await _complete_one(
                        graph_provider, sink, concurrency_manager, record_id, org_id, due, attempts,
                    )
            except Exception as exc:
                logger.warning("named_entity_completion: record %s failed: %s", record_id, type(exc).__name__)
                await _count_failure(graph_provider, logger, org_id, record_id, type(exc).__name__, attempts)
                continue
            if outcome is _BUSY or outcome in ("failed", "superseded"):
                # Being indexed now (that write is newer), queued again by the sink, or
                # already replaced by a newer write.
                continue
            if outcome in ("extract_failed", "not_indexed"):
                await _count_failure(graph_provider, logger, org_id, record_id, str(outcome), attempts)
                continue
            if outcome == "written":
                written += 1
                continue
            # Gone, nothing to read, or nothing better to write: the job is done.
            await graph_provider.clear_named_entity_persist_retry(record_id, due)
    if rows:
        logger.info("named_entity_completion: %d due, %d written", len(rows), written)
    return written


async def _complete_one(
    graph_provider: IGraphDBProvider,
    sink: SinkOrchestrator,
    concurrency_manager,  # noqa: ANN001
    record_id: str,
    org_id: str | None,
    due: int,
    attempts: int,
) -> Any:  # noqa: ANN401 - a persist outcome, "gone", "extract_failed" or _BUSY
    from app.events.processor import convert_record_dict_to_record
    from app.models.blocks import BlocksContainer
    from app.modules.transformers.blob_storage import StorageDocumentNotFoundError
    from app.modules.transformers.transformer import TransformContext

    # Raises when the read fails, so None is a record that is really gone.
    record = await graph_provider.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True)
    if not record or not is_live_record(record) or not record.get("virtualRecordId"):
        return "gone"
    if record.get("indexingStatus") != ProgressStatus.COMPLETED.value:
        # Replacing its copy (or failed doing so): its revision is the attempt's, not the served copy's. The job is counted as a failure, so
        # it backs off and is given up after its attempts (the record is extracted when it is next indexed) instead of staying first in line.
        return "not_indexed"
    try:
        blob = await sink.blob_storage.get_record_from_storage(record["virtualRecordId"], org_id or record.get("orgId"))
    except StorageDocumentNotFoundError:
        return "gone"
    if not blob:
        raise StoredContentUnreadableError(record_id)
    containers = blob.get("block_containers")
    if not containers:
        return "gone"
    record_obj = convert_record_dict_to_record(record)
    record_obj.block_containers = BlocksContainer.model_validate(containers)
    ctx = TransformContext(record=record_obj, settings={"skip_blob": True})
    extraction = await asyncio.wait_for(sink.extract_named_entities(ctx, reextract=True), EXTRACT_TIMEOUT_SECONDS)
    if extraction.status == "FAILED" or model_failed(extraction):
        return "extract_failed"
    if extraction.status == "SKIPPED":
        return "gone"

    async def persist_and_keep() -> str:
        outcome = await sink.persist_named_entities(ctx, extraction, retry_due=due, retry_attempts=attempts)
        if outcome == "written":
            # Otherwise a later reprojection (a persist retry, a re-embed) would bring back
            # the extraction that left text unread.
            try:
                await keep_extraction(graph_provider, record["virtualRecordId"], record.get("contentRev"), extraction)
            except Exception as exc:
                logger.warning(
                    "Completed named entities of record %s written but not kept: %s", record_id, type(exc).__name__
                )
        return outcome

    return await _under_record_lease(concurrency_manager, record_id, persist_and_keep)


def _record_lease_manager(app_container: Any) -> Any:  # noqa: ANN401
    """The record consumer's concurrency manager, which holds ``record:<id>``
    leases when indexing is distributed; None on a single instance."""
    consumers = getattr(app_container, "kafka_consumers", None) or []
    if not consumers or len(consumers[0]) < 2:
        return None
    return getattr(consumers[0][1], "concurrency_manager", None)


async def _keep_lease(lock: VectorMembershipBackfillLeaderLock, lost: asyncio.Event, every: float) -> None:
    """Refresh the leader lease while a pass runs: one record can take longer
    than the lease, and a second replica would start the same jobs."""
    while True:
        await asyncio.sleep(every)
        if not await lock.refresh():
            lost.set()
            return


async def _pass_as_leader(
    lock: VectorMembershipBackfillLeaderLock, app_container: Any, graph_provider: IGraphDBProvider, logger: Logger,  # noqa: ANN401
) -> None:
    event_processor = app_container.event_processor()
    if inspect.isawaitable(event_processor):
        event_processor = await event_processor
    lost = asyncio.Event()
    keeper = asyncio.create_task(_keep_lease(lock, lost, max(1.0, lock.ttl_seconds / 3)))
    try:
        await complete_named_entities(
            graph_provider=graph_provider,
            sink=getattr(event_processor, "sink_orchestrator", None),
            logger=logger,
            concurrency_manager=_record_lease_manager(app_container),
            still_leader=lambda: not lost.is_set(),
            config_service=config_service_of(app_container),
            record_scope=getattr(event_processor, "reextract_scope", None),
        )
    finally:
        keeper.cancel()
        await asyncio.gather(keeper, return_exceptions=True)


def record_consumer_loop(consumers: list[Any] | None) -> asyncio.AbstractEventLoop | None:
    """The record consumer's running worker loop, where indexing holds its LLM slots."""
    if not consumers or len(consumers[0]) < 2:
        return None
    loop = getattr(consumers[0][1], "worker_loop", None)
    return loop if loop is not None and loop.is_running() else None


def _env_float(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, default))
    except ValueError:
        return default
    return max(1.0, value) if math.isfinite(value) else default


async def run_named_entity_completion_loop(
    app_container: Any,  # noqa: ANN401
    graph_provider: IGraphDBProvider,
) -> None:
    logger = app_container.logger()
    interval = _env_float("NAMED_ENTITY_COMPLETION_INTERVAL_SECONDS", DEFAULT_INTERVAL_SECONDS)
    await asyncio.sleep(STARTUP_GRACE_SECONDS)
    logger.info("named_entity_completion: starting, interval=%.0fs", interval)
    lock: VectorMembershipBackfillLeaderLock | None = None
    owner = f"named-entity-completion:{uuid4().hex}"
    try:
        while True:
            try:
                if lock is None:
                    redis_config = await MessagingUtils._get_redis_config(app_container)
                    lock = VectorMembershipBackfillLeaderLock(
                        logger, redis_config, owner, ttl_seconds=int(interval) + _LEASE_MARGIN_SECONDS, key=LEADER_KEY,
                    )
                if await lock.try_acquire():
                    await _pass_as_leader(lock, app_container, graph_provider, logger)
                else:
                    logger.debug("named_entity_completion: another replica holds the lease")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log_failure(logger, "named_entity_completion.pass_failed", e, include_error_text=False)
            await asyncio.sleep(interval)
    finally:
        if lock is not None:
            await lock.release()
            await lock.close()
