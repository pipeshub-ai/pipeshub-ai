import asyncio
import contextlib
import logging
from collections.abc import Coroutine, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional, TypeVar

from app import platform_events
from app.config.constants.arangodb import (
    RECORD_TYPE_COLLECTION_MAPPING,
    CollectionNames,
    Connectors,
    EventTypes,
    ProgressStatus,
)
from app.connectors.sources.localKB.push.contract import parse_revision_id
from app.core.org_context import org_of, spawn_in_request
from app.exceptions.indexing_exceptions import (
    IndexingError,
    RecordDeletedError,
    SupersededRun,
)
from app.models.blocks import (
    BlockGroupChildren,
    BlocksContainer,
    BlockType,
    GroupSubType,
)
from app.models.entities import Record, RecordGroupType, TicketRecord
from app.models.record_metadata import RecordMetadata
from app.modules.artifacts.models import WrittenRevision
from app.modules.artifacts.store import ArtifactStoreError, NodeArtifactStore
from app.modules.artifacts.writer import ArtifactWriter
from app.modules.citation_verifier.indexed_events import publish_record_indexed_later
from app.modules.indexing import keep_old_copy, run_copy
from app.modules.indexing.connector_off_events import (
    indexed_checksum_fields,
    indexed_revision_fields,
    stamp_run_checksum,
)
from app.modules.indexing.copy_checksum import (
    changed_since,
    holding_for_write,
    still_as_compared,
)
from app.modules.indexing.derived_data import text_of
from app.modules.indexing.embed_resume import cleared_fields, current_attempt
from app.modules.indexing.entity_facets import has_item_type, item_types_of
from app.modules.indexing.parse_now_marker import (
    ParseNowStatus,
    current_run,
    marker_fields,
)
from app.modules.indexing.replaced_content import (
    same_content_conditions,
    settle_refused_run,
)
from app.modules.indexing.replay_set import note_record_completed
from app.modules.pipeline import parser_identity
from app.modules.pipeline.ai_mode import IMAGE_DESCRIPTION, indexing_allows
from app.modules.pipeline.first_use import classified_on_first_use
from app.modules.pipeline.record_indexed import run_record_indexed_hook
from app.modules.reconciliation.service import INDEX_RUN, index_run_stamp
from app.modules.record_metadata.builtin import ticket_metadata
from app.modules.record_metadata.projection import (
    DOWNLOADED_REV,
    NOT_PROVIDED,
    PROJECTION_TIMEOUT_SECONDS,
    PROVIDED_PROPERTIES,
    PUSHED_REVISION_ID,
    default_union_cache,
    project_properties,
    projection_enabled,
)
from app.modules.record_metadata.schemas import MetadataSchemaRegistry
from app.modules.retrieval.person_identity import is_address, non_members
from app.modules.transformers.blob_storage import (
    STORED_RECORD_FIELDS,
    STORED_REV,
    BlobStorage,
)
from app.modules.transformers.entity_vectorstore import EntityVectorStore
from app.modules.transformers.graphdb import GraphDBTransformer
from app.modules.transformers.image_description import (
    ImageDescriber,
    harvest_descriptions,
)
from app.modules.transformers.stored_write import (
    COW,
    RUN_SUPERSEDED,
    STORED_WRITE,
    StoredWrite,
    is_none_run,
    mint_stored_write,
)
from app.modules.transformers.swap_commit import SwapCommitter
from app.modules.transformers.transformer import (
    ENRICHMENT_DEFERRED,
    ENRICHMENT_FOLLOWS,
    EXTRACTION_DEFERRED_FIELD,
    IMAGE_DESCRIPTION_BUDGET_S,
    PARSE_NOW,
    POINTS_ONLY,
    STORE_ONLY,
    SYMBOLS_ONLY,
    UNCHANGED_SINCE,
    ReconciliationContext,
    TransformContext,
    Transformer,
)
from app.modules.transformers.vectorstore import WRITTEN_UNDER, VectorStore, _embeddable
from app.services.base_client import ServiceUnavailableError
from app.services.cache.invalidation_hooks import notify_record_indexed
from app.services.featureflag.platform_settings import (
    artifact_settings,
    is_artifact_write_enabled,
    is_classify_on_first_use_enabled,
)
from app.services.graph_db.common.record_visibility import (
    INDEXED_REVISION,
    indexed_copy_fields,
    is_live_record,
)
from app.services.graph_db.conditions import (
    EQ,
    IS_NULL,
    NOT_TRUE,
    NULL_OR_EQ,
    Cond,
    holds,
)
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.messaging.precision_flip import PrecisionFlip
from app.services.messaging.rebuild_handback import RecordSavedMeanwhile
from app.services.parsing.wait_reason import clearing_fields
from app.utils.error_class import error_text
from app.utils.image_utils import INDEX_RECORD_IMAGE_BYTES, fit_image_for_index
from app.utils.indexing_timing import note, stage
from app.utils.llm import LLMUnavailableError
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.config.configuration_service import ConfigurationService
    from app.models.blocks import Block
    from app.models.entities import EntityRecord, Record
    from app.modules.entity_resolution import EntityResolver
    from app.modules.named_entities.domain.models import NamedEntityExtraction


def _fit_images(images: "list[Block]") -> int:
    """Shrink every inline image to what indexing keeps, in block order. Once
    the record's images reach ``INDEX_RECORD_IMAGE_BYTES`` the rest lose their
    pixels and keep their text. Returns how many lost them.

    Here as well as where images are fetched: an image inlined by a connector
    or a document parser never passed through the fetch.
    """
    kept = dropped = 0
    for block in images:
        data = block.data
        uri = data.get("uri") if isinstance(data, dict) else None
        if not isinstance(uri, str) or not uri.startswith("data:"):
            continue
        if kept >= INDEX_RECORD_IMAGE_BYTES:
            block.data = {key: value for key, value in data.items() if key != "uri"}
            dropped += 1
            continue
        data["uri"] = fit_image_for_index(uri)
        kept += len(data["uri"])
    return dropped



_T = TypeVar("_T")

_logger = logging.getLogger(__name__)

# How long a cancelled run waits for a store write already in flight. A healthy write is done in well under this; a
# shutdown's cancel comes after indexing's drain, with about 10 s of the process monitor's stop wait left, and a
# write that outlasts that is killed with the process anyway. The storage session has no total timeout (a large
# upload may take long), so a write that keeps trickling would otherwise hold the cancel for ever.
_LANDED_DEADLINE_S = 10.0

# Set by a caller that undoes its run on a cancel (a chat upload): the writes that outlast the deadline are handed to
# it instead of being cancelled, since a cancelled client cannot tell whether a store it already reached commits.
_late_writes: ContextVar["list[asyncio.Task[Any]] | None"] = ContextVar("sink_late_writes", default=None)


@contextlib.contextmanager
def collecting_late_writes() -> Iterator[list[asyncio.Task[Any]]]:
    """The store writes of this context's sink runs that a cancel's wait gave up on, still running.

    The caller undoes its run again once they settle: whatever such a write lands, it lands after the first undo.
    """
    writes: list[asyncio.Task[Any]] = []
    token = _late_writes.set(writes)
    try:
        yield writes
    finally:
        _late_writes.reset(token)


def _leave_behind(task: "asyncio.Task[Any]", name: str) -> None:
    """Past the deadline: hand the write to the caller that undoes the run, or, with none, cancel it.

    Logged here, not by the cancel's handler: the cancel is the run's outcome and the consumer's index.end writes it;
    that a write was still in the store's hands is known only here, and it is what explains a late undo or an orphan.
    """
    late = _late_writes.get()
    if late is None:
        task.cancel()
    else:
        late.append(task)
    _logger.warning(
        "sink.store_write",
        extra={
            "outcome": "outlasted_cancel",
            "write": name,
            "deadline_s": _LANDED_DEADLINE_S,
            "handed_to_undo": late is not None,
        },
    )


async def clear_vectors_and_metadata(
    sink: "SinkOrchestrator", ctx: TransformContext, logger: logging.Logger, *, strict: bool = False,
) -> None:
    """On a 1:1 update or reindex of a record that now has nothing to embed (an empty document, a symbols-only file): remove
    the old vectors and save empty reconciliation metadata, so a later diff does not skip re-embedding against stale hashes.
    Raises what must retry the event (the content's path unknown, the copy busy); logs anything else, unless ``strict``: a
    symbols-only file is marked "not embedded" next, which must not stand beside its old vectors, so it is cleaned whatever the
    event: a connector save of a changed file is ``newRecord`` and keeps its copy in place (purging a fresh copy finds nothing)."""
    from app.modules.reconciliation.service import ReconciliationMetadata
    from app.modules.transformers.blob_storage import StorageLookupUnavailableError
    from app.modules.transformers.vectorstore import VirtualRecordBusy

    record = ctx.record
    if not strict and not (
        ctx.event_type in (EventTypes.UPDATE_RECORD.value, EventTypes.REINDEX_RECORD.value)
        and ctx.prev_virtual_record_id
        and ctx.prev_virtual_record_id == record.virtual_record_id
    ):
        return
    retried: tuple[type[Exception], ...] = (Exception,) if strict else (StorageLookupUnavailableError, VirtualRecordBusy)
    # Another file may have taken this copy since the run chose to write in place: its points and its block list stay then.
    async with holding_for_write(sink.graph_provider, record.org_id, record.virtual_record_id, record.id):
        try:
            await sink.vector_store.purge_record_vectors(record.org_id, record.virtual_record_id, record)
            logger.debug(f"Deleted old embeddings for a document with nothing to embed (1:1): {record.virtual_record_id}")
            # document_path is derived from content's actual current location (not guessed) so metadata stays selectable by
            # future move-tree operations -- see blob_storage.py's apply()'s actual_storage_path tracking and
            # get_actual_content_path(). With the content's path unknown, only an existing metadata document is updated:
            # none is created at a guessed path, away from the content it describes.
            empty_metadata = ReconciliationMetadata().to_dict()
            try:
                actual_content_path = await sink.blob_storage.get_actual_content_path(record.org_id, record.virtual_record_id)
                path_known = True
            except StorageLookupUnavailableError:
                actual_content_path, path_known = None, False
            await sink.blob_storage.save_reconciliation_metadata(
                record.org_id, record.id, record.virtual_record_id, empty_metadata,
                document_path=actual_content_path,
                connector_id=getattr(record, "connector_id", None),
                record_group_id=getattr(record, "record_group_id", None),
                create_if_missing=path_known,
            )
        except retried:
            raise  # the event is retried; stale metadata must not stay, and the old points must not stay searchable
        except Exception as e:
            logger.warning(f"Failed to clean up old vectors for a document with nothing to embed: {error_text(e)}")


async def _landed(write: Coroutine[Any, Any, _T], *, bounded: bool = False) -> _T:
    """Await a store write; when the caller is cancelled, wait for the write to finish before the cancel goes on.

    A write the store already received commits whether or not anyone waits for it. A caller that undoes the run on a
    cancel (a chat upload's rollback and purge) must come after it, or the write lands afterwards and nothing removes
    it. A second cancel while waiting does not end the wait; ``_LANDED_DEADLINE_S`` does. The write then goes on to
    the caller's ``collecting_late_writes``, which undoes the run again once it settles; with no such caller it is
    cancelled. Model calls are not passed here: cancelling them is how a run nobody will read stops costing.

    *bounded* is for a write made while a cancel is already being handled: no further cancel may come to start the
    deadline, so it starts now, and a write that outlasts it raises ``TimeoutError`` once handed on.
    """
    name = getattr(write, "__qualname__", "write")
    task = spawn_in_request(write, name="sink-store-write")
    # A write the cancelled caller stops awaiting still fails on its own: that is not an unretrieved error.
    task.add_done_callback(lambda t: t.cancelled() or t.exception())
    loop = asyncio.get_running_loop()
    if bounded:
        cancelled = await _wait_until(task, name, loop.time() + _LANDED_DEADLINE_S)
        if cancelled:
            raise asyncio.CancelledError
        if not task.done() or task.cancelled():
            raise TimeoutError(f"{name} outlasted {_LANDED_DEADLINE_S}s")
        return task.result()
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await _wait_until(task, name, loop.time() + _LANDED_DEADLINE_S)
        raise


async def _wait_until(task: "asyncio.Task[Any]", name: str, deadline: float) -> bool:
    """Wait for *task* through any cancel until *deadline*, then leave it behind. True when a cancel came meanwhile."""
    loop = asyncio.get_running_loop()
    cancelled = False
    while not task.done():
        remaining = deadline - loop.time()
        if remaining <= 0:
            _leave_behind(task, name)
            break
        try:
            await asyncio.wait({task}, timeout=remaining)
        except asyncio.CancelledError:
            cancelled = True
    return cancelled


def sink_only_end_fields(record_id: str, virtual_record_id: str | None) -> dict[str, object]:
    """What a sink-only run writes when it ends: NOT_STARTED is the outcome, so the run is over and ``firstQueuedAt`` goes (a
    later re-save or forced reindex starts a new run)."""
    return {
        "id": record_id,
        "virtualRecordId": virtual_record_id,
        "indexingStatus": ProgressStatus.NOT_STARTED.value,
        "processingStartedAt": None,
        "isDirty": False,
        "firstQueuedAt": None,
    }

@dataclass(frozen=True)
class _IdentityReads:
    """Graph reads started before the vectors are written, for the identity points written after them."""

    group: "asyncio.Future[Any] | None"
    people: "asyncio.Future[Any]"


class SinkOrchestrator(Transformer):
    def __init__(
        self,
        graphdb: GraphDBTransformer,
        blob_storage: BlobStorage,
        vector_store: VectorStore,
        graph_provider: IGraphDBProvider,
        logger,
        config_service: "ConfigurationService",
        entity_vector_store: Optional[EntityVectorStore] = None,
        entity_resolver: Optional["EntityResolver"] = None,
    ) -> None:
        super().__init__()
        self.graphdb = graphdb
        self.logger = logging.getLogger(__name__)
        self.blob_storage = blob_storage
        self.vector_store = vector_store
        self.swap = SwapCommitter(self)
        self.graph_provider = graph_provider
        self.entity_vector_store = entity_vector_store
        # Canonicalises taxonomy names between classification and the graph
        # write; optional so the sink stays constructible without it.
        self.entity_resolver = entity_resolver
        self.config_service = config_service
        self.logger = logger
        # Runs before the blob write below, which is the only reason it lives
        # here: a description generated later would never reach the stored
        # record, and the stored record is what `fetch_record` serves.
        self.image_describer = ImageDescriber(logger, config_service)
        self.artifact_writer = ArtifactWriter(NodeArtifactStore(blob_storage, logger), logger)
        self.release_abandoned_virtual_record: Callable[[str, str], Awaitable[Any]] | None = None

    def bind_release_owner(self, release: "Callable[[str, str], Awaitable[Any]]") -> None:
        """Wire the one owner that releases an abandoned virtual record (points, stored content, mapping row), here and in the vector store."""
        self.release_abandoned_virtual_record = release
        self.vector_store.release_abandoned_virtual_record = release

    # This is not a good long-term solution and should be improved in the future.
    LIMIT_SQL_ROW_BLOCKS_TO = 10
    def _build_limited_sql_block_container(
        self, block_containers: BlocksContainer, limit: int
    ) -> BlocksContainer:
        """Build a BlocksContainer with at most `limit` row blocks for blob storage.
        """
        original_blocks = block_containers.blocks
        row_blocks = [b for b in original_blocks if b.type == BlockType.TABLE_ROW]

        if len(row_blocks) <= limit:
            return block_containers
        limited_blocks =  row_blocks[:limit]

        kept_indices = {b.index for b in limited_blocks}

        limited_block_groups = []
        for bg in block_containers.block_groups:
            bg_copy = bg.model_copy(deep=True)
            if bg_copy.children and bg_copy.children.block_ranges:
                kept_child_indices = []
                for r in bg_copy.children.block_ranges:
                    for idx in range(r.start, r.end + 1):
                        if idx in kept_indices:
                            kept_child_indices.append(idx)
                bg_copy.children = BlockGroupChildren.from_indices(
                    block_indices=kept_child_indices,
                    block_group_indices=(
                        [idx for r in bg_copy.children.block_group_ranges for idx in range(r.start, r.end + 1)]
                        if bg_copy.children.block_group_ranges
                        else None
                    ),
                )
            limited_block_groups.append(bg_copy)

        self.logger.info(
            "SQL blob-storage limit applied: %d / %d row blocks kept",
            len(limited_blocks),
            len(row_blocks),
        )
        return BlocksContainer(blocks=limited_blocks, block_groups=limited_block_groups)

    def _stored_block_containers(self, record: Record) -> BlocksContainer:
        """The blocks a stored copy of ``record`` keeps: SQL tables keep at most
        ``LIMIT_SQL_ROW_BLOCKS_TO`` rows."""
        containers = record.block_containers
        is_sql = any(
            bg.sub_type in (GroupSubType.SQL_TABLE, GroupSubType.SQL_VIEW)
            for bg in containers.block_groups
        ) if containers and containers.block_groups else False
        if is_sql and self.LIMIT_SQL_ROW_BLOCKS_TO is not None:
            return self._build_limited_sql_block_container(containers, self.LIMIT_SQL_ROW_BLOCKS_TO)
        return containers

    async def write_blob(self, ctx: TransformContext) -> None:
        """Write the record blob with the SQL row limit applied for the duration of the write.

        Every blob write must go through here; a direct ``blob_storage.apply`` (e.g. the
        rewrite after enrichment) would store every row the limit exists to drop.
        """
        record = ctx.record
        full_block_containers, saved_md5 = record.block_containers, record.md5_hash
        record.block_containers = self._stored_block_containers(record)
        stamp_run_checksum(record)
        try:
            async with holding_for_write(self.graph_provider, record.org_id, record.virtual_record_id, record.id):
                await self.blob_storage.apply(ctx)
        finally:
            # The checksum is for the stored copy only: the vector store compares the record's with the saved one to tell whether
            # another run replaced this one, and then leaves missing points to that run.
            record.block_containers, record.md5_hash = full_block_containers, saved_md5

    @staticmethod
    def _activity_labels(record: Record) -> tuple[str, str, str]:
        """
        Returns ``(connector, org, kb)``. ``kb`` is the Knowledge Base id for
        KB-sourced records and ``"none"`` for everything else.

        KB record docs don't carry ``recordGroupId`` — for KB uploads the
        group is "external" to the connector framework, so the KB UUID is
        stored as ``externalGroupId``.
        """
        connector = record.connector_name.value if record.connector_name else "unknown"
        org = record.org_id or "unknown"
        is_kb = (
            record.connector_name == Connectors.KNOWLEDGE_BASE
            or record.record_group_type == RecordGroupType.KB
        )
        kb_id = record.record_group_id or record.external_record_group_id
        kb = kb_id if is_kb and kb_id else "none"
        return connector, org, kb

    async def apply(self, ctx: TransformContext) -> None:
        """``Transformer`` entry point: index the record. Classification is a pipeline stage."""
        await self.index(ctx)

    # ------------------------------------------------------------------
    # Phase 1: INDEX — vector store + blob.  Document becomes searchable.
    # ------------------------------------------------------------------

    async def index(self, ctx: TransformContext) -> None:
        """Phase 1: write to BlobStorage and VectorStore.

        After this method returns, the document is queryable via the vector
        store and ``indexingStatus`` is set to ``COMPLETED``.  The graph
        enrichment (``extractionStatus``) is left unchanged here.

        A parse-now run marks the record once its content is stored. With ``STORE_ONLY`` the run
        ends there: no vectors, no status on the record, no reconciliation metadata (a later index
        embeds every block) and no entity points.
        """
        record = ctx.record
        if record.block_containers is not None:
            note(blocks=len(record.block_containers.blocks))
        store_only = bool(ctx.settings.get(STORE_ONLY))
        skip_blob = bool(ctx.settings.get("skip_blob"))
        skip_vector_store = bool(ctx.settings.get("skip_vector_store")) or bool(
            ctx.settings.get("sink_only")
        )

        record_id = record.id
        with stage("graph.read"):
            record_doc = await self.graph_provider.get_document(
                record_id, CollectionNames.RECORDS.value, raise_on_error=True
            )
        if record_doc is None or not is_live_record(record_doc):
            raise RecordDeletedError(record_id)

        if not skip_blob:
            ctx.settings[STORED_REV] = self._content_rev(ctx, record_doc)
            # One read of the settings picks the layout and mints the run; nothing below reads it again.
            with stage("kv.artifact_settings"):
                ctx.settings[STORED_WRITE] = mint_stored_write(await artifact_settings(self.config_service))
            attempt = current_attempt()
            # The loaded blocks were described before the interrupted run stored them.
            if attempt is None or not attempt.resume:
                with stage("images.describe"):
                    await self._describe_images(ctx)
            with stage("blob.write"):
                await _landed(self.write_blob(ctx))

        written: WrittenRevision | None = None
        if not skip_blob and (store_only or not skip_vector_store):
            with stage("artifacts.write"):
                written = await _landed(self._write_artifacts(ctx, record_doc))
            if written is not None:
                # Right after the set, before vectors and COMPLETED: the pointer must not wait on them.
                with stage("graph.pointer"):
                    await _landed(self._flip_revision_pointer(ctx.record, written, ctx.settings[STORED_WRITE].run))

        if not skip_blob and ctx.settings.get(PARSE_NOW):
            await _landed(self._mark_parse_now_stored(ctx, record_doc, required=store_only))
        if store_only:
            self.logger.info("Stored the content of record %s; not embedded", record_id)
            return

        if ctx.settings.get(SYMBOLS_ONLY):
            await self._index_symbols_only(ctx, record_doc, skip_blob=skip_blob)
            return

        if skip_vector_store:
            with stage("graph.project"):
                await _landed(self._project_properties(ctx, record_doc))
            end_fields = sink_only_end_fields(record_id, record.virtual_record_id)
            swap_run = keep_old_copy.current_swap(record_id, record.virtual_record_id)
            if swap_run is not None:
                # No vectors are written, but the stored content is the new copy's: the record moves to it through the commit.
                success = await _landed(
                    self.swap.commit(ctx, swap_run, {k: v for k, v in end_fields.items() if k != "id"})
                )
                if success:
                    # Not in a task of its own: its end_swap must reach this run's context.
                    await self.swap.finish(ctx, swap_run)
            else:
                success = await _landed(
                    self.graph_provider.batch_update_nodes([end_fields], CollectionNames.RECORDS.value)
                )
            if not success:
                self.logger.warning(
                    "Failed to update record %s status - record may not exist in database",
                    record_id,
                )
                return
            self.logger.debug(
                "Sink-only mode completed for record %s (vector indexing skipped)",
                record_id,
            )
            return

        indexing_status = record_doc.get("indexingStatus")
        if skip_blob or indexing_status != ProgressStatus.COMPLETED.value:
            connector, org, kb = self._activity_labels(record)
            if skip_blob:
                await self._rewrite_recorded_points(ctx)
            # The reads the identity points need do not depend on the vectors: they overlap the embedding.
            reads = self._start_identity_reads(record)
            try:
                result = await self.vector_store.apply(ctx)
            except BaseException:
                self._cancel_identity_reads(reads)
                raise
            if result is False:
                self._cancel_identity_reads(reads)
                platform_events.emit("document.indexed", status="failed", connector=connector, org_id=org, kb_id=kb, mime_type=record.mime_type or "none")
                raise IndexingError(
                    message=f"Vector store did not index record {record_id}",
                    record_id=record_id,
                )

            self.logger.debug(f"Vector store indexing succeeded for record {record_id}")
            # Per-record indexing success counter (powers the Ingestion dashboard).
            platform_events.emit("document.indexed", status="ok", connector=connector, org_id=org, kb_id=kb, mime_type=record.mime_type or "none")
            # The record's own entity points are written before it is marked indexed: a write that is handed
            # back because the index holds another weight precision (``PrecisionFlip``) must leave the record
            # unfinished, so that the event is run again, and not "already indexed" and acknowledged without them.
            with stage("entities.identity"):
                try:
                    await self._sync_record_identity_entities(ctx, reads)
                finally:
                    # A read the sync did not reach (a PrecisionFlip, or an error before it) is cancelled or observed, never left running.
                    self._cancel_identity_reads(reads)
            # A cleanup that moved the epoch after the last batch was confirmed drops these points: not marked indexed then.
            written_under = ctx.settings.get(WRITTEN_UNDER) if isinstance(ctx.settings, dict) else None
            if written_under:
                with stage("graph.status"):
                    await self.vector_store.require_epochs_current(written_under)
            indexed_at = get_epoch_timestamp_in_ms()
            # Before COMPLETED and stamped with this run: a save that fails or is cut by a cancel leaves the record
            # unfinished, so its redelivery indexes it again, and COMPLETED never stands beside another run's metadata.
            with stage("blob.metadata"):
                await _landed(self._save_reconciliation_metadata(ctx, indexed_at))
            if ctx.settings.get(POINTS_ONLY):
                await self._require_live(ctx)
                return
            with stage("graph.status"):
                landed: list[bool] = []
                try:
                    completed = await _landed(self._update_indexing_status(ctx, landed, indexed_at))
                except asyncio.CancelledError:
                    if landed and landed[0]:
                        await self._finish_completed_on_cancel(ctx, record_id)
                    raise
                if not completed and ctx.settings.get(UNCHANGED_SINCE):
                    now = await self._require_live(ctx)
                    raise RecordSavedMeanwhile(record_id, changed=changed_since(ctx.settings[UNCHANGED_SINCE], now))
                if not completed:
                    # Deleted while its vectors were written (the metadata save above did not bring back a
                    # mapping the delete removed: it requires one), and the event ends as an expected outcome,
                    # without enrichment.
                    await _landed(self._remove_identity_entities(ctx))
                    raise RecordDeletedError(record_id)
            # Node re-checks the memory citations of this record (MEM-V2-CIT-3b): after the COMPLETED write, off the
            # record's path, best effort (the citation sweep covers a lost event).
            publish_record_indexed_later(record.org_id, record_id, self.config_service)
            swap_run = keep_old_copy.current_swap(record_id, record.virtual_record_id)
            if swap_run is not None:
                with stage("swap.finish"):
                    # Not in a task of its own: its end_swap must reach this run's context.
                    await self.swap.finish(ctx, swap_run)
            # Every write of the run is done, so the delivery may be remembered, with the lastIndexTimestamp
            # its COMPLETED write stored: a run that failed after that write leaves no entry, and its
            # redelivery runs again. A call of its own; a failure only weakens the replay guard.
            if ctx.indexed_at_ms is not None:
                with stage("graph.replay_note"):
                    await _landed(note_record_completed(record_id, ctx.indexed_at_ms, self.logger))
                # After the swap and the writes above, so a cancel during the hook skips none of them.
                if not ctx.record_indexed_told:
                    await self._tell_record_indexed(ctx)
        # Also reached when the record was already COMPLETED and nothing was re-indexed.
        with stage("graph.project"):
            await _landed(self._project_properties(ctx, record_doc))

    async def _require_live(self, ctx: TransformContext) -> dict[str, Any]:
        """After the points of a rebuild, for a record that it does not finish: a deleted one ends as it does in any run."""
        record_doc = await self.graph_provider.get_document(ctx.record.id, CollectionNames.RECORDS.value, raise_on_error=True)
        if record_doc is None or not is_live_record(record_doc):
            await _landed(self._remove_identity_entities(ctx))
            raise RecordDeletedError(ctx.record.id)
        return record_doc

    async def _index_symbols_only(self, ctx: TransformContext, record_doc: dict[str, Any], *, skip_blob: bool) -> None:
        """A generated file indexed for code navigation: content and artifacts are stored (above), old vectors purged, and the
        record ends COMPLETED through the normal end write with extraction SKIPPED. No vectors, identity points or
        reconciliation metadata (block hashes with no vectors would make a later full index skip its embeds)."""
        from app.utils.user_errors import GENERATED_SYMBOLS_ONLY

        record_id = ctx.record.id
        if skip_blob or record_doc.get("indexingStatus") != ProgressStatus.COMPLETED.value:
            await clear_vectors_and_metadata(self, ctx, self.logger, strict=True)
            extra = {"reason": GENERATED_SYMBOLS_ONLY, "extractionStatus": ProgressStatus.SKIPPED.value}
            with stage("graph.status"):
                if not await _landed(self._update_indexing_status(ctx, extra=extra)):
                    raise RecordDeletedError(record_id)
            swap_run = keep_old_copy.current_swap(record_id, ctx.record.virtual_record_id)
            if swap_run is not None:
                with stage("swap.finish"):
                    await self.swap.finish(ctx, swap_run)
            if ctx.indexed_at_ms is not None:
                with stage("graph.replay_note"):
                    await _landed(note_record_completed(record_id, ctx.indexed_at_ms, self.logger))
                if not ctx.record_indexed_told:
                    await self._tell_record_indexed(ctx)
            self.logger.debug("Record %s indexed symbols-only (generated code): not embedded", record_id)
        with stage("graph.project"):
            await _landed(self._project_properties(ctx, record_doc))

    async def _remove_identity_entities(self, ctx: TransformContext) -> None:
        """The record's own entity point, taken out again when the record turned out to be deleted while it was indexed."""
        if not self.entity_vector_store or not ctx.record.org_id:
            return
        from app.models.entities import EntityType

        try:
            await self.entity_vector_store.delete_entity(ctx.record.org_id, EntityType.RECORD.value, ctx.record.id)
        except Exception as exc:
            self.logger.warning("Entity point of deleted record %s not removed (the sweep removes it): %s", ctx.record.id, type(exc).__name__)

    @staticmethod
    def _content_rev(ctx: TransformContext, record_doc: dict[str, Any]) -> str | None:
        """The revision the run's content is of: the one it downloaded when it has one, else what the record names.

        The record can move to a newer revision between the run's download and this read. Labelling the older
        blocks (or the values that came with them) with the newer revision would pass them off as current, so
        a run bound to its downloaded revision stores under it.
        """
        bound = ctx.settings.get(DOWNLOADED_REV)
        return bound if isinstance(bound, str) and bound else (record_doc.get("contentRev") or None)

    def _values_for(self, ctx: TransformContext, record_doc: dict[str, Any]) -> object:
        """The handed values, only while the record still names the push they came from.

        A push names its revision in ``externalRevisionId`` and leaves ``contentRev`` as the run wrote it, so a
        later push is seen only there (the same check as the processor's ``_pushed_properties``). This read is
        early in the run; the projection's write checks the same id again (``_values_revision_id``).
        """
        bound = ctx.settings.get(DOWNLOADED_REV)
        if isinstance(bound, str) and bound:
            named_id = record_doc.get("externalRevisionId")
            named = parse_revision_id(named_id)
            accepted = ctx.settings.get(PUSHED_REVISION_ID)
            if named is None or named[2] != bound or (accepted is not None and named_id != accepted):
                return NOT_PROVIDED  # projection counts the refusal (``values_unavailable``)
        return ctx.settings.get(PROVIDED_PROPERTIES, NOT_PROVIDED)

    @staticmethod
    def _values_revision_id(ctx: TransformContext, provided: object) -> str | None:
        """The ``externalRevisionId`` the projection's write must still find, when it writes handed values of a bound run."""
        if provided is NOT_PROVIDED or not ctx.settings.get(DOWNLOADED_REV):
            return None
        accepted = ctx.settings.get(PUSHED_REVISION_ID)
        return accepted if isinstance(accepted, str) and accepted else None

    async def _project_properties(self, ctx: TransformContext, record_doc: dict[str, Any]) -> None:
        """Write the record's filterable property values onto the record (``RECORD_PROPERTY_PROJECTION``).

        Never fails or delays indexing: a refusal, an error or a timeout is logged by type, counted, and
        left to the sweep that converges records; the record is searchable either way.
        """
        if not projection_enabled():
            return
        if ctx.settings.get(RUN_SUPERSEDED):
            # This run's stored write lost: the run is not the newest, so it has no values to stamp as such.
            platform_events.emit("record.properties.projected", outcome="superseded_run")
            return
        provided = self._values_for(ctx, record_doc)
        try:
            async with asyncio.timeout(PROJECTION_TIMEOUT_SECONDS):
                await project_properties(
                    graph=self.graph_provider,
                    registry=MetadataSchemaRegistry(self.config_service),
                    cache=default_union_cache(),
                    record=ctx.record,
                    record_doc=record_doc,
                    provided=provided,
                    revision_id=self._values_revision_id(ctx, provided),
                    logger=self.logger,
                )
        except Exception as exc:
            self.logger.warning(
                "Properties of record %s not projected; indexing goes on: %s", ctx.record.id, type(exc).__name__,
            )
            platform_events.emit("record.properties.projected", outcome="error")

    async def _mark_parse_now_stored(
        self, ctx: TransformContext, record_doc: dict[str, Any], *, required: bool
    ) -> None:
        """Mark the record's stored content readable, for the revision it was written under.

        Not when a newer write replaced this one (the run that wrote that one marks it). ``required``
        is a store-only run, whose whole result is this marker: a write that did not take fails the
        attempt so it is retried. In a run that goes on to index, the record becomes readable
        anyway, so a failure is only logged.
        """
        rev = record_doc.get("contentRev")
        if not rev or ctx.settings.get(RUN_SUPERSEDED):
            return
        try:
            stored = await run_copy.write_while_held(
                self.graph_provider, ctx.record.id, marker_fields(ParseNowStatus.STORED, str(rev)),
            )
        except Exception:
            if required:
                raise
            self.logger.warning("Parse-now marker of record %s not written", ctx.record.id, exc_info=True)
            return
        if not stored:
            if required:
                raise IndexingError(
                    message=f"Could not mark the stored content of record {ctx.record.id}",
                    record_id=ctx.record.id,
                )
            self.logger.warning("Parse-now marker of record %s not written: no such record", ctx.record.id)
            return
        if run := current_run():
            run.stored = True

    def _start_identity_reads(self, record: Record) -> "_IdentityReads | None":
        """Start the graph reads of ``_sync_record_identity_entities`` (the record's group, the people it names) as tasks, to be
        awaited once the vectors are written. Reads only: cancelling them has no effect on any store."""
        if not self.entity_vector_store:
            return None
        group = (
            spawn_in_request(self.graph_provider.get_record_group_by_id(record.record_group_id))
            if record.record_group_id else None
        )
        people = spawn_in_request(self.graph_provider.get_record_people(record.id, record.org_id))
        return _IdentityReads(group=group, people=people)

    @staticmethod
    def _cancel_identity_reads(reads: "_IdentityReads | None") -> None:
        if reads is None:
            return
        for task in (reads.group, reads.people):
            if task is not None and not task.done():
                task.cancel()
            elif task is not None and not task.cancelled():
                task.exception()  # read, so an unused failed read does not log "never retrieved"

    async def _stored_item_type(self, record: Record) -> tuple[str | None, bool]:
        """The item type a record's point carries, and whether it is known. Indexing hands a base Record, which does
        not hold the type its Ticket node stores, so a ticket's is read, as the title and duplicate paths do."""
        if isinstance(record, TicketRecord):
            return record.type, True
        if not has_item_type(record.record_type):
            return None, True
        try:
            return (await item_types_of(self.graph_provider, [record.id])).get(record.id), True
        except Exception as exc:
            self.logger.warning("Item type of record %s not read; its entity point is kept as stored: %s",
                                record.id, error_text(exc))
            return None, False

    async def _sync_record_identity_entities(self, ctx: TransformContext, reads: "_IdentityReads | None" = None) -> None:
        """Write the record's own entity points, its title and its record group
        (a Jira project, a Drive folder), in one batch.

        Runs once the record's vectors are written and before it is marked indexed (a handed-back write
        must leave it retryable), for every connector, since
        ``record_group_id`` is generic. Membership is replaced, not merged:
        a record has exactly one connector and one group (a union kept a
        moved record matching its old group's users), and a group point lists
        itself so users with group-level access reach it. Best-effort: the
        record is already searchable through the records collection, and a
        point that was not written is left to the connector's rebuild
        (``_queue_identity_repair``).
        """
        if not self.entity_vector_store:
            return
        from app.models.entities import EntityRecord

        record = ctx.record
        entities: list[EntityRecord] = []
        lost = False
        if isinstance(record.record_name, str) and record.record_name.strip():
            item_type, known = await self._stored_item_type(record)
            lost = not known
            # A point rewritten without the item type it has would drop out of its kind's search, while the
            # app still counts its facets complete: without the type, the stored point is left as it is.
            if known:
                entities.append(EntityRecord.for_record(
                    record.id, record.record_name, record.org_id, record.connector_id, record.record_group_id,
                    record_type=record.record_type, item_type=item_type,
                ))
        if record.record_group_id:
            try:
                with stage("entities.group_read"):
                    group_doc = await (
                        reads.group if reads is not None and reads.group is not None
                        else self.graph_provider.get_record_group_by_id(record.record_group_id)
                    )
            except Exception as exc:
                group_doc = None
                lost = True
                self.logger.warning(
                    "Record group lookup failed for record %s (non-fatal): %s", record.id, error_text(exc),
                )
            group_name = (group_doc or {}).get("groupName") or (group_doc or {}).get("name")
            if isinstance(group_name, str) and group_name.strip():
                entities.append(EntityRecord.for_record_group(
                    record.record_group_id, group_name, record.org_id, record.connector_id,
                    group_type=(group_doc or {}).get("groupType"),
                ))
        if entities:
            try:
                with stage("entities.upsert"):
                    outcome = await self.entity_vector_store.upsert_entities_batch(entities, merge_membership=False)
                if outcome.failed:
                    lost = True
                    self.logger.warning(
                        "Entity points for record %s not written (%d of %d)", record.id, outcome.failed, len(entities),
                    )
            except PrecisionFlip:
                raise
            except Exception as exc:
                lost = True
                self.logger.warning("Record entity sync failed for record %s (non-fatal): %s", record.id, error_text(exc))
        if lost:
            await self._queue_identity_repair(record.id, record.org_id, record.connector_id)
        await self._sync_record_linked_entities(
            record.id, record.org_id, record.connector_id, record.record_group_id, record.record_type,
            people=reads.people if reads is not None else None,
        )

    async def _queue_identity_repair(self, record_id: str, org_id: str, connector_id: str | None) -> None:
        """The record's own point or its group's was not written, and nothing on the record path writes it again: have
        the next sweep queue the connector's rebuild, which skips the points that are current. Never fails the record."""
        if not connector_id or not org_id:
            return
        from app.modules.indexing.entity_index_rebuild import mark_connector_for_repair

        try:
            if await mark_connector_for_repair(self.graph_provider, org_id, connector_id):
                self.logger.info("Entity points of connector %s are written again after the next sweep", connector_id)
        except Exception as exc:
            self.logger.warning(
                "Repair of the entity points of record %s not queued: %s", record_id, type(exc).__name__,
            )

    async def _non_members_without_a_name(self, nodes: list[dict] | None, org_id: str) -> set[str]:
        """The ids of the people of ``nodes`` who are not members and have no name but an e-mail address: they get no
        point: the index does not name a non-member by an address."""
        nameless = [n["id"] for n in nodes or [] if n.get("id")
                    and (not (name := (n.get("name") or "").strip()) or is_address(name))]
        return await non_members(self.graph_provider, org_id, nameless) if nameless else set()

    async def _sync_record_linked_entities(
        self, record_id: str, org_id: str, connector_id: str | None, record_group_id: str | None,
        record_type: str | None,
        people: "asyncio.Future[Any] | None" = None,
    ) -> int:
        """A point for each member the record names and for the CRM account it
        belongs to (KG-13), merged so each keeps every connector and group it
        was linked from. Best-effort, as the identity points: the B-1 rebuild
        projects them too. Returns how many points were not written (a failed
        lookup counts as one)."""
        from app.connectors.core.base.data_processor.record_organizations import (
            ACCOUNT_RECORD_TYPES,
        )
        from app.models.entities import EntityRecord, EntityType
        from app.modules.entity_resolution.organizations import searchable_organizations

        lookups = [(EntityType.PERSON, self.graph_provider.get_record_people)]
        # Only CRM records link to an account; spare every other record the
        # round-trip.
        if record_type in ACCOUNT_RECORD_TYPES:
            lookups.append((EntityType.ORGANIZATION, self.graph_provider.get_record_organizations))
        failed = 0
        for entity_type, lookup in lookups:
            try:
                with stage("entities.linked_read"):
                    nodes = await (people if people is not None and entity_type is EntityType.PERSON else lookup(record_id, org_id))
            except Exception as exc:
                self.logger.warning("%s lookup failed for record %s (non-fatal): %s", entity_type.value, record_id, error_text(exc))
                failed += 1
                continue
            if entity_type is EntityType.ORGANIZATION and nodes:
                # The record may only name an organisation (KG-13 3b), which is
                # searchable only once enough records do.
                try:
                    searchable = await searchable_organizations(
                        self.graph_provider, org_id, [n["id"] for n in nodes if n.get("id")],
                    )
                except Exception as exc:
                    self.logger.warning("organization reach lookup failed for record %s (non-fatal): %s", record_id, error_text(exc))
                    failed += 1
                    continue
                nodes = [n for n in nodes if n.get("id") in searchable]
            entities = []
            unnamed = await self._non_members_without_a_name(nodes, org_id) if entity_type is EntityType.PERSON else set()
            for node in nodes or []:
                # Named as the rebuild names them (a person's full name, else a
                # member's email), so both write the same point; no name, no point.
                name = (node.get("name") or "").strip() or (node.get("email") or "").strip()
                if node.get("id") and name and node["id"] not in unnamed:
                    entities.append(EntityRecord.for_linked(
                        entity_type, node["id"], name, org_id, connector_id, record_group_id,
                    ))
            if not entities:
                continue
            try:
                outcome = await self.entity_vector_store.upsert_entities_batch(entities, merge_membership=True)
            except PrecisionFlip:
                raise
            except Exception as exc:
                self.logger.warning("%s entity sync failed for record %s (non-fatal): %s", entity_type.value, record_id, error_text(exc))
                failed += len(entities)
                continue
            if outcome.failed:
                self.logger.warning(
                    "%s points for record %s not written (%d of %d)",
                    entity_type.value, record_id, outcome.failed, len(entities),
                )
            failed += outcome.failed
        return failed

    async def sync_entities_for_duplicate(self, record_doc: dict) -> bool:
        """Re-project a deduplicated record's taxonomy into the entities
        vector collection, and create its own record / record_group points.

        Called from the MD5-dedup short-circuit
        (``EventProcessor._check_duplicate_by_md5`` and the QUEUED-promotion
        path in the record Kafka handler) after ``copy_document_relationships``
        has copied this record's taxonomy edges from the primary/duplicate it
        was matched against. That copy only touches the graph — the shared
        category/topic/etc. points in the entities collection still carry
        only the *other* record's connectorId/recordGroupId, and this record
        has no ``record``/``record_group`` point at all, since the dedup
        path skips ``index()``/``enrich()`` (and therefore
        ``_sync_record_identity_entities``) entirely.

        ``upsert_entities_batch`` merges membership rather than replacing it,
        so this appends this record's connectorId/recordGroupId to whatever
        is already stored.

        Only nodes of the record's org are projected with their aliases. A
        node without an org (legacy, or a global department) is projected
        with none, since its aliases may be any org's; another org's node is
        skipped.

        Takes the raw graph record document (not a parsed ``Record``/
        ``TransformContext``) since the dedup path never parses one.

        Returns whether every point was written; reconciliation keeps its
        pending flag otherwise. Nothing to do counts as success.
        """
        if not self.entity_vector_store:
            return True
        record_key = record_doc.get("_key") or record_doc.get("id")
        org_id = org_of(record_doc)
        if not record_key or not org_id:
            return True
        connector_id = record_doc.get("connectorId")
        record_group_id = record_doc.get("recordGroupId")
        connector_ids = [connector_id] if connector_id else []
        record_group_ids = [record_group_id] if record_group_id else []
        identities_written = False

        try:
            from app.models.entities import EntityRecord, EntityType, EntityTypeCategory

            taxonomy_rows = await self.graph_provider.get_taxonomy_entities_for_record(
                record_key
            )
            valid_types = {e.value for e in EntityType}
            entities: list[EntityRecord] = []
            for row in taxonomy_rows:
                entity_id = row.get("entityId")
                entity_type = row.get("entityType")
                if not entity_id or entity_type not in valid_types:
                    continue
                node_org = row.get("orgId")
                if node_org and node_org != org_id:
                    self.logger.warning(
                        "Duplicate record %s links to %s %s of another org; not projected",
                        record_key, entity_type, entity_id,
                    )
                    continue
                entities.append(
                    EntityRecord(
                        entity_id=str(entity_id),
                        entity_type=EntityType(entity_type),
                        name=str(row.get("name") or entity_id),
                        org_id=org_id,
                        level=row.get("level"),
                        aliases=(
                            [str(a) for a in (row.get("aliases") or []) if a] if node_org else []
                        ),
                        connector_ids=connector_ids,
                        record_group_ids=record_group_ids,
                        # Matches GraphDBTransformer.save_metadata_to_db —
                        # taxonomy entities are schema-free, not part of a
                        # fixed ontology.
                        type_category=EntityTypeCategory.GENERIC_SCHEMA_FREE,
                    )
                )

            from app.modules.named_entities.domain.kinds import gets_vector_point

            for row in await self.graph_provider.get_named_entities_for_record(str(record_key)) or []:
                kind = row.get("kind")
                entity_id = row.get("_key") or row.get("id")
                if not entity_id or not kind or not gets_vector_point(kind, row.get("mergedInto")):
                    continue
                if row.get("orgId") and row.get("orgId") != org_id:
                    continue
                entities.append(EntityRecord.for_named_entity(
                    str(entity_id), str(row.get("name") or entity_id), org_id, str(kind), connector_id, record_group_id,
                ))

            # A record and its group are written like on the index path:
            # their membership is replaced, never unioned.
            identities: list[EntityRecord] = []
            record_name = record_doc.get("recordName")
            if record_name and record_name.strip():
                item_types = await item_types_of(self.graph_provider, [str(record_key)]) if has_item_type(
                    record_doc.get("recordType"),
                ) else {}
                identities.append(EntityRecord.for_record(
                    str(record_key), record_name, org_id, connector_id, record_group_id,
                    record_type=record_doc.get("recordType"), item_type=item_types.get(str(record_key)),
                ))

            if record_group_id:
                group_doc = await self.graph_provider.get_record_group_by_id(
                    record_group_id
                )
                group_name = (
                    (group_doc.get("groupName") or group_doc.get("name"))
                    if group_doc
                    else None
                )
                if group_name and group_name.strip():
                    identities.append(EntityRecord.for_record_group(
                        record_group_id, group_name, org_id, connector_id, group_type=group_doc.get("groupType"),
                    ))

            failed = 0
            if entities:
                failed += (await self.entity_vector_store.upsert_entities_batch(entities)).failed
            if identities:
                unwritten = (await self.entity_vector_store.upsert_entities_batch(
                    identities, merge_membership=False,
                )).failed
                failed += unwritten
                if unwritten:
                    await self._queue_identity_repair(str(record_key), org_id, connector_id)
            identities_written = True  # or their repair is queued
            failed += await self._sync_record_linked_entities(
                str(record_key), org_id, connector_id, record_group_id, record_doc.get("recordType"),
            )
            if failed:
                self.logger.warning(
                    "Entity vector sync for deduplicated record %s left %d entities unwritten",
                    record_key, failed,
                )
            return not failed
        except PrecisionFlip:
            # Not a sync that failed: the index holds the other precision. The caller hands the event back.
            raise
        except Exception as exc:
            self.logger.warning(
                "Entity vector sync failed for deduplicated record %s (non-fatal): %s",
                record_key,
                error_text(exc),
            )
            if not identities_written:
                await self._queue_identity_repair(str(record_key), org_id, connector_id)
            return False

    # A record with a handful of images is cheaper to describe outright than
    # to fetch its previous version for; past this many, the fetch pays for
    # itself several times over.
    _INHERIT_DESCRIPTIONS_THRESHOLD = 5

    async def _describe_images(self, ctx: TransformContext) -> None:
        """Annotate image blocks with prose before the record is stored.

        Text is the only representation of an image that always reaches the
        model -- see `ImageDescriber`. Failure-isolated: an undescribed record
        still indexes.
        """
        record = ctx.record
        containers = record.block_containers
        if not containers or not containers.blocks:
            return
        images = [b for b in containers.blocks if b.type == BlockType.IMAGE]
        if not images:
            return
        # The image limits hold whether or not the images are described: a mode with no image descriptions stores
        # them too.
        dropped = await asyncio.to_thread(_fit_images, images)
        if dropped:
            self.logger.info(
                "Record %s: image budget of %d MB reached; %d image(s) kept as text only",
                record.id, INDEX_RECORD_IMAGE_BYTES // (1024 * 1024), dropped,
            )
        if not await self._descriptions_allowed(record):
            return

        inherited: dict[str, str] = {}
        if len(images) >= self._INHERIT_DESCRIPTIONS_THRESHOLD and record.virtual_record_id:
            inherited = await self._previous_descriptions(record)

        await self.image_describer.annotate(
            containers,
            inherited=inherited,
            budget_s=ctx.settings.get(IMAGE_DESCRIPTION_BUDGET_S),
        )

    async def _descriptions_allowed(self, record: Record) -> bool:
        """Whether the org's AI mode lets indexing describe images. A mode that cannot be read raises, as at every
        other gate: an outage is retried, never stored as a record indexed without its descriptions, and no vision
        call is made on a guess."""
        return await indexing_allows(IMAGE_DESCRIPTION, record.org_id)

    async def _previous_descriptions(self, record: Record) -> dict[str, str]:
        """The stored previous version's image descriptions, by image content.

        A method of its own so the decoded previous version, every image in
        it, is freed before the vision calls rather than held through them.
        """
        try:
            previous = await self.blob_storage.get_record_from_storage(
                virtual_record_id=record.virtual_record_id, org_id=record.org_id,
            )
            return harvest_descriptions(previous)
        except Exception:
            # A missing or unreadable previous version just means paying
            # for the descriptions again, not failing the record.
            self.logger.debug(
                "No previous version to inherit image descriptions from", exc_info=True,
            )
            return {}

    async def _write_artifacts(
        self, ctx: TransformContext, record_doc: dict[str, Any]
    ) -> WrittenRevision | None:
        """Store this content revision's artifact set, when the flag is on.

        Never fails indexing: the stored record written just before is still
        what every reader reads. A run with no ``contentRev`` (a re-embed)
        writes nothing, since there is no revision to file it under.
        """
        record = ctx.record
        stored_write: StoredWrite = ctx.settings[STORED_WRITE]
        # An in-place write has a ``none`` run, which is never served: its set would be wasted
        # storage. A write that lost its compare-and-set stored nothing this run's set could match.
        if (
            stored_write.layout != COW
            or is_none_run(stored_write.run)
            or ctx.settings.get(RUN_SUPERSEDED)
        ):
            return None
        if not await is_artifact_write_enabled(self.config_service):
            return None
        rev = self._content_rev(ctx, record_doc)
        if not rev or not record.virtual_record_id:
            return None
        reconciliation = (
            ctx.reconciliation_context.new_metadata if ctx.reconciliation_context else None
        )
        properties = await self._provided_properties(ctx, record, record_doc)
        try:
            written = await self.artifact_writer.write_revision(
                record,
                record.org_id,
                record.virtual_record_id,
                str(rev),
                self._stored_block_containers(record),
                semantic_metadata=record.semantic_metadata,
                reconciliation_metadata=reconciliation or None,
                stored_record_fields=ctx.settings.get(STORED_RECORD_FIELDS),
                properties=properties,
                stored_run=stored_write.run,
                still_current=lambda: self._stored_run_is(record.virtual_record_id, stored_write.run),
            )
        except Exception as exc:
            # Only the type and our own messages: an aiohttp error can carry a signed URL.
            reason = str(exc) if isinstance(exc, (ArtifactStoreError, ValueError)) else ""
            self.logger.warning(
                "Artifact set for record %s (rev %s) not written; indexing goes on: %s %s",
                record.id, rev, type(exc).__name__, reason,
            )
            platform_events.emit("record.artifact.written", outcome="failed")
            return None
        platform_events.emit("record.artifact.written", outcome="written" if written is not None else "unavailable")
        return written

    async def _stored_run_is(self, vrid: str, run: str) -> bool:
        """Whether the mapping still names *run* as the stored write: a later write of the same record has not taken over."""
        node = await self.graph_provider.get_document(vrid, CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value)
        return node is not None and node.get("storedRun") == run

    async def _provided_properties(
        self, ctx: TransformContext, record: Record, record_doc: dict[str, Any]
    ) -> RecordMetadata | None:
        """The values the record's source provided, for ``properties.json``.

        Values the run was handed (a push's, in ``ctx.settings``) win. Otherwise
        indexing builds a plain ``Record`` from the record document; a ticket's
        fields are in its tickets document, read here only for a record whose
        type is stored there. Never fails the write: without them the set is
        stored without ``properties.json``.
        """
        handed = ctx.settings.get(PROVIDED_PROPERTIES, NOT_PROVIDED)
        if isinstance(handed, RecordMetadata):
            return handed
        if isinstance(record, TicketRecord):
            return ticket_metadata(record)
        tickets = CollectionNames.TICKETS.value
        if RECORD_TYPE_COLLECTION_MAPPING.get(record_doc.get("recordType")) != tickets:
            return None
        try:
            ticket_doc = await self.graph_provider.get_document(record.id, tickets)
            if ticket_doc is None:
                return None
            return ticket_metadata(TicketRecord.from_arango_record(ticket_doc, record_doc))
        except Exception as exc:
            self.logger.warning(
                "Properties of ticket %s not read; its artifact set goes without them: %s",
                record.id, type(exc).__name__,
            )
            return None

    async def _flip_revision_pointer(self, record: Record, written: WrittenRevision, run: str) -> None:
        """Point the virtual record's mapping at the revision just written.

        A compare-and-set on ``{storedRun: run, currentRev: <read>}``: the pointer moves only
        while the stored record is still the write this set was built from, and a writer that
        read an older pointer than the one stored now lost a race. Sets ``currentRun`` with it,
        so a reader serves the set only for the run the stored record came from. It never
        writes ``updatedAt``. Best-effort, like the artifact write itself.
        """
        vrid = record.virtual_record_id
        rev = written.manifest.rev
        collection = CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value
        try:
            mapping = await self.graph_provider.get_document(vrid, collection)
            if mapping is None:
                return
            current = mapping.get("currentRev")
            if (
                current == rev
                and mapping.get("manifestDocId") == written.manifest_ref.document_id
                and mapping.get("currentRun") == run
            ):
                return
            flipped = await self.graph_provider.update_node_fields_if_match(
                vrid,
                collection,
                {
                    "currentRev": rev,
                    "previousRev": current if current != rev else mapping.get("previousRev"),
                    "manifestDocId": written.manifest_ref.document_id,
                    "currentRun": run,
                },
                {"storedRun": run, "currentRev": current},
            )
            if not flipped:
                self.logger.info(
                    "Revision pointer of %s moved while %s was written; left as it is", vrid, rev,
                )
        except Exception as exc:
            self.logger.warning(
                "Revision pointer of %s not moved to %s: %s", vrid, rev, type(exc).__name__,
            )

    async def _update_indexing_status(
        self, ctx: TransformContext, landed: list[bool] | None = None, at: int | None = None, *,
        extra: dict[str, Any] | None = None,
    ) -> bool:
        """Mark indexingStatus=COMPLETED. False when the record no longer exists.

        The outcome also goes to *landed* the moment the write commits, for a caller cancelled before this returns.
        *at* is the ``lastIndexTimestamp`` to store: the one the run's reconciliation metadata was stamped with.

        With ``ENRICHMENT_FOLLOWS`` set, the same write marks extractionStatus
        QUEUED: no reader may see the record indexed with an extractionStatus
        that looks final, which a duplicate would copy as its own. The classify
        stage owns the status from here, and nothing on the record path is
        still running, so ``processingStartedAt`` is cleared.

        ``isVLMOcrProcessed`` is written here because only the record path
        knows how the record was parsed; the stage that enriches it later
        reads the stored record, not the parse.
        """
        record = ctx.record
        timestamp = at if at is not None else get_epoch_timestamp_in_ms()
        status: dict[str, Any] = {
            "id": record.id,
            "virtualRecordId": record.virtual_record_id,
            "indexingStatus": ProgressStatus.COMPLETED.value,
            **indexed_copy_fields(ProgressStatus.COMPLETED),
            # An indexed record was parsed. The parsing service already wrote
            # this; the in-process pipeline has no other place that does.
            "parsingStatus": ProgressStatus.COMPLETED.value,
            "lastIndexTimestamp": timestamp,
            "processingStartedAt": None,
            "isDirty": False,
        }
        # With the copy: a commit that moves the record to a replacement copy receives these fields in the same write.
        status.update(parser_identity.indexed_parser_fields(
            getattr(ctx, "parser_identity", None), getattr(ctx, "parser_identity_source", None), at=timestamp, vrid=record.virtual_record_id,
        ))
        if not ctx.settings.get("skip_blob"):
            # Only a run that read the source stamps its revision: a vector-only rebuild re-embeds the stored blob, which may be older
            # than the record's revision now, and stamping it would make the queued content update look already indexed. The same goes
            # for the checksum: the stored copy can name another form of it than the source gave, and a sync compares with that one.
            status.update(indexed_revision_fields(record.id))
            status.update(indexed_checksum_fields(record.id))
        if current_attempt() is not None:
            status.update(cleared_fields())
        # Whatever the run (parse-now, no embed attempt), the write that ends it takes the parsing-capacity wait text away.
        status.update(clearing_fields())
        if ctx.settings.get(ENRICHMENT_FOLLOWS):
            if classified_on_first_use(record.connector_name) or await is_classify_on_first_use_enabled(self.config_service):
                # Decided here, once, so the status and the dispatch agree.
                ctx.settings = {**ctx.settings, ENRICHMENT_FOLLOWS: False, ENRICHMENT_DEFERRED: True}
                status["extractionStatus"] = ProgressStatus.NOT_STARTED.value
                status[EXTRACTION_DEFERRED_FIELD] = True
            else:
                status["extractionStatus"] = ProgressStatus.QUEUED.value
        if extra:
            status.update(extra)  # a symbols-only end: its reason and a final extraction status, in the same write
        flag = getattr(record, "is_vlm_ocr_processed", None)
        if isinstance(flag, bool):
            # The parse being indexed says how it was read; an old True never outlives a re-index that read it otherwise.
            status["isVLMOcrProcessed"] = flag
        # Update, never upsert: a record deleted mid-indexing would come back as
        # a bare node that keeps its vectors from the orphan sweep.
        swap = keep_old_copy.current_swap(record.id, record.virtual_record_id)
        fields = {k: v for k, v in status.items() if k != "id"}
        # A custom source's content can change under a run: the write also requires the revision the run read.
        same = same_content_conditions(record.id, record.connector_name, getattr(record, "external_revision_id", None))
        if ctx.settings.get("skip_blob"):
            # The stored blocks say nothing about a text pushed since: they finish the item only while they are of its own.
            same = [*same, *(Cond(INDEXED_REVISION, NULL_OR_EQ, c.value) for c in same if c.field == "externalRevisionId")]
        text_unchanged = False
        if swap is not None:
            # A replacement copy: the record moves to it in this write, only while it still names the old one.
            try:
                updated = await self.swap.commit(ctx, swap, fields, same)
            except SupersededRun:
                if same:
                    await settle_refused_run(self.graph_provider, record.id)
                raise
        else:
            # Not on a trashed record: its vectors stay for a restore, and the purge removes them.
            run = run_copy.held(record.id)
            on_copy = [] if run is None else [Cond("virtualRecordId", EQ, run.vrid) if run.vrid else Cond("virtualRecordId", IS_NULL)]
            updated = await self.graph_provider.update_node_fields_if(
                record.id, CollectionNames.RECORDS.value, fields,
                [Cond("isDeleted", NOT_TRUE), *on_copy, *same, *still_as_compared(ctx.settings.get(UNCHANGED_SINCE, {}))],
            )
            # A text that was replaced ends the run below. Only a copy that was dropped with its text unchanged hands the event back.
            text_unchanged = not updated and bool(same) and await self._still_reads(record.id, same)
            if not updated and run is not None and (not same or text_unchanged):
                updated = await run_copy.raise_if_left(
                    self.graph_provider, run, record.virtual_record_id, ProgressStatus.COMPLETED.value)
        # A rebuild whose record was saved meanwhile with its text unchanged is handed back by the caller.
        saved_meanwhile = text_unchanged and bool(ctx.settings.get(UNCHANGED_SINCE))
        if not updated and same and not saved_meanwhile and await settle_refused_run(
            self.graph_provider, record.id, record.virtual_record_id, self.swap.release_copy,
        ):
            raise SupersededRun(record.id)
        if updated:
            run_copy.moved(record.id, record.virtual_record_id)
        if landed is not None:
            landed.append(bool(updated))
        if not updated:
            self.logger.warning(
                "Record %s no longer exists, is in the trash or was saved meanwhile; indexingStatus=COMPLETED not recorded",
                record.id,
            )
            return False
        record.record_status = ProgressStatus.COMPLETED
        record.indexing_status = ProgressStatus.COMPLETED.value
        record.parsing_status = ProgressStatus.COMPLETED.value
        self.logger.debug(
            "indexingStatus=COMPLETED recorded for %s", record.id
        )
        ctx.indexed_at_ms = timestamp
        # The record is only searchable now, so the accessible-record map that
        # gates search is stale. Connector records arrive in bursts, so their
        # deletes are coalesced (see `on_record_indexed`).
        await notify_record_indexed(
            connector_name=record.connector_name,
            connector_id=record.connector_id,
            external_record_group_id=record.external_record_group_id,
            org_id=record.org_id,
        )
        if swap is None:  # a swap is finished first: the hook runs after `swap.finish` then
            await self._tell_record_indexed(ctx)
        return True

    async def _still_reads(self, record_id: str, same: list[Cond]) -> bool:
        """Whether the record is live and its text is still the one the run read."""
        doc = await self.graph_provider.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True)
        return doc is not None and is_live_record(doc) and all(holds(cond, doc) for cond in same)

    async def _tell_record_indexed(self, ctx: TransformContext) -> None:
        record = ctx.record
        await run_record_indexed_hook(self.graph_provider, record.org_id, record.id, record.virtual_record_id)
        ctx.record_indexed_told = True

    # ------------------------------------------------------------------
    # Phase 2: ENRICH — run by the classify pipeline stage once the record is
    # searchable (``app/modules/pipeline/stages/classify.py``).
    # ------------------------------------------------------------------

    async def resolve_entities(self, ctx: TransformContext) -> None:
        """Resolve the record's extracted taxonomy names to canonical nodes.

        Must run after classification and before the blob write and
        ``enrich()``, so every store sees the same cleaned names. A no-op
        without a resolver or without semantic metadata; the resolver itself
        decides between off, shadow and apply.
        """
        if self.entity_resolver is None:
            return
        if getattr(ctx.record, "semantic_metadata", None) is None:
            return
        await self.entity_resolver.resolve(ctx)

    def entity_resolution_mode(self) -> str:
        """The resolver's mode, ``off`` without one. Part of the classify stage's fingerprint."""
        if self.entity_resolver is None:
            return "off"
        mode = getattr(self.entity_resolver, "mode", None)
        return str(getattr(mode, "value", mode) or "off")

    async def prepare_enrichment(self, ctx: TransformContext) -> None:
        """Resolve the classification's taxonomy names to canonical nodes, in place.

        Taxonomy names must be resolved before the stored record, summary and
        graph writes all consume them. Writes nothing.
        """
        metadata = ctx.record.semantic_metadata
        if metadata is None:
            return
        # A None list is unknown (a fallback summary) and must keep the
        # record's edges; the resolver hands every list back as one.
        unknown = [name for name in ("topics", "languages") if getattr(metadata, name) is None]
        with stage("entities.resolve"):
            await self.resolve_entities(ctx)
        for name in unknown:
            setattr(metadata, name, None)

    async def write_summary_point(self, ctx: TransformContext) -> None:
        """The summary point of ``ctx.record``'s classification; nothing when it has no summary."""
        record = ctx.record
        metadata = record.semantic_metadata
        if metadata is None or not _embeddable((metadata.summary or "").strip()):
            return
        # Not wrapped in a stage: it times its own steps.
        await self.vector_store.index_record_summary(
            record.id,
            record.virtual_record_id,
            record.org_id,
            metadata,
            record,
        )

    async def write_enrichment(self, ctx: TransformContext, *, index_summary: bool = True) -> None:
        """The summary point, graph taxonomy, organisation links and the entity points they touch, of a
        prepared classification (``prepare_enrichment``), for ``ctx.record``.

        ``extractionStatus`` is not written: the classify stage's headline owns it,
        and writes it only while the record is still on the revision classified.
        ``index_summary`` is False for the other records of the same content, which
        share the summary point. Named entities are the entities stage's.
        """
        record = ctx.record
        metadata = record.semantic_metadata
        if metadata is None:
            return
        if index_summary:
            await self.write_summary_point(ctx)
        resolution = self.graphdb.resolution_of(ctx)
        with stage("graph.enrich"):
            touched_entities = await self.graphdb.write_taxonomy(
                record.id, metadata, resolution=resolution,
                **({} if (text := text_of(record.connector_name, record.external_revision_id)) is None else {"text": text}),
            )
            if resolution is not None:
                touched_entities = [
                    *(touched_entities or []), *await self.graphdb.link_organizations(record, resolution),
                ]
        await self._upsert_touched_entities(ctx, touched_entities)

    async def enrich(self, ctx: TransformContext) -> None:
        """Write classification metadata to the graph database, with extractionStatus.

        Calls ``graphdb.apply()`` which already sets
        ``extractionStatus=COMPLETED`` once it finishes.  Callers should
        ensure ``ctx.record.semantic_metadata`` is populated before calling
        this method. Indexing enriches through the classify stage
        (``prepare_enrichment`` / ``write_enrichment``), which leaves the status
        to the stage.

        After graph enrichment, the entities touched during this run are
        synced to the entity vector store (non-blocking: failures are logged
        but do not affect the record's extractionStatus).
        """
        with stage("graph.enrich"):
            touched_entities = await self.graphdb.apply(ctx)
        self.logger.debug(
            "Graph enrichment completed for record %s", ctx.record.id
        )
        await self._upsert_touched_entities(ctx, touched_entities)

    async def _upsert_touched_entities(
        self, ctx: TransformContext, touched_entities: "list[EntityRecord] | None"
    ) -> None:
        if self.entity_vector_store and touched_entities:
            try:
                with stage("entities.upsert", detail=f"{len(touched_entities)} entities"):
                    await self.entity_vector_store.upsert_entities_batch(touched_entities)
            except PrecisionFlip:
                raise
            except Exception as exc:
                # Entity sync is best-effort; do not fail the record pipeline
                self.logger.warning(
                    "Entity vector sync failed for record %s (non-fatal): %s",
                    ctx.record.id,
                    error_text(exc),
                )

    async def extract_named_entities(self, ctx: TransformContext, *, client=None, reextract: bool = False):
        """Bounded extraction. A failure returns FAILED and does not raise.
        ``reextract``: completing an earlier extraction that left text unread."""
        import time

        from app.modules.named_entities.domain.models import NamedEntityExtraction
        from app.modules.named_entities.stage import extract_named_entities
        from app.services.featureflag.platform_settings import (
            is_named_entity_extraction_enabled,
        )

        started = time.perf_counter()
        strategy = "none"
        try:
            enabled = await is_named_entity_extraction_enabled(self.config_service)
            extraction = await extract_named_entities(
                ctx, config_service=self.config_service, client=client, enabled=enabled, reextract=reextract,
            )
            strategy = extraction.strategy
            return extraction
        except (LLMUnavailableError, ServiceUnavailableError) as exc:
            # The model provider behind the Extraction service could not serve the request, or the service itself was
            # unreachable or lost the reply (the client has charged what it may have spent): the stage pauses on it
            # (every window unavailable), as classify does and as an in-process extraction does. The error rides on the
            # result, so the pause keeps the provider's retry-after and counts a send only when one may have been made.
            from app.modules.named_entities.domain.models import ExtractionStats

            cause = exc
            if isinstance(exc, ServiceUnavailableError):
                # An open circuit or a refused connection sent nothing; any other failure may have reached the service.
                cause = LLMUnavailableError(str(exc), sent=bool(getattr(exc, "delivered", True)))
            return NamedEntityExtraction(
                status="FAILED", termination_reason="llm_error", strategy="deterministic",
                stats=ExtractionStats(windows_failed=1, windows_unavailable=1), pause_cause=cause,
            )
        except Exception as exc:
            # Tracebacks from the model or extraction client can echo document text.
            self.logger.warning(
                "Named-entity extraction failed for record %s: %s", ctx.record.id, type(exc).__name__
            )
            return NamedEntityExtraction(status="FAILED", termination_reason="llm_error", strategy="deterministic")
        finally:
            platform_events.emit("named_entity.extraction.completed", strategy=strategy, duration_seconds=time.perf_counter() - started)

    async def reproject_named_entities(
        self,
        ctx: TransformContext,
        *,
        content_rev: str | None,
        retry_due: int | None = None,
        retry_attempts: int = 0,
    ) -> str | None:
        """Write the record's named entities again from the extraction kept for its revision:
        no model call. Returns the persist outcome, or None when none is kept. ``retry_due``
        makes it a persist retry's write."""
        from app.modules.named_entities.kept import read_kept_extraction

        metadata = ctx.record.semantic_metadata
        extraction = await read_kept_extraction(
            self.graph_provider,
            ctx.record.virtual_record_id,
            content_rev,
            getattr(metadata, "named_entities", None) if metadata else None,
        )
        if extraction is None:
            return None
        return await self.persist_named_entities(
            ctx, extraction, retry_due=retry_due, retry_attempts=retry_attempts,
        )

    async def persist_named_entities(
        self, ctx: TransformContext, extraction, *, retry_due: int | None = None, retry_attempts: int = 0,
        snapshot_out: dict | None = None,
    ) -> str:
        """Never raises, and never fails the document's own indexing. A failed
        write is recorded as a durable retry: the recovery pass writes the record's
        stored extraction again when it is due (see named_entity_persist_retry)."""
        from app.modules.named_entities.stage import persist_named_entities
        from app.services.featureflag.platform_settings import (
            is_named_entity_extraction_enabled,
        )

        error = "persist_failed"
        try:
            enabled = await is_named_entity_extraction_enabled(self.config_service)
            outcome = await persist_named_entities(
                ctx,
                extraction,
                graph_provider=self.graph_provider,
                graph_data_store=self.graphdb.graph_data_store,
                entity_vector_store=self.entity_vector_store,
                enabled=enabled,
                retry_due=retry_due,
                snapshot_out=snapshot_out,
            )
        except Exception as exc:
            self.logger.warning(
                "Named-entity persist failed for record %s: %s", ctx.record.id, type(exc).__name__
            )
            outcome, error = "failed", type(exc).__name__
        if outcome == "failed":
            await self._schedule_named_entity_retry(ctx.record, error, retry_attempts)
        elif outcome == "written":
            await self._schedule_named_entity_reextract(ctx.record, extraction)
        # A newer write replaced this one, and dates the record from its own content.
        if outcome != "superseded":
            await self._apply_content_dates(ctx, extraction)
        return outcome

    async def _apply_content_dates(self, ctx: TransformContext, extraction: "NamedEntityExtraction") -> None:
        """A knowledge-base upload takes the dates its content states. The record
        keeps the dates it has when this fails; never raises."""
        from app.modules.indexing.content_dates import apply_content_dates

        try:
            outcome = await apply_content_dates(self.graph_provider, ctx.record, extraction)
        except Exception as exc:
            self.logger.warning(
                "Content dates for record %s not applied: %s", ctx.record.id, type(exc).__name__
            )
            return
        if outcome in ("date", "redate", "revert"):
            self.logger.debug("Content dates for record %s: %s", ctx.record.id, outcome)

    async def _schedule_named_entity_reextract(self, record: "Record", extraction: "NamedEntityExtraction") -> None:
        """After the write: the write itself drops any pending job for the record."""
        from app.modules.named_entities.stage import needs_reextract

        if not needs_reextract(extraction):
            return
        try:
            await self.graph_provider.schedule_named_entity_reextract(record.org_id, record.id)
            self.logger.info("Named entities of record %s left text unread; queued to extract again", record.id)
        except Exception as exc:
            # The record keeps the entities just written until it is next indexed.
            self.logger.warning(
                "Named-entity re-extraction for record %s could not be queued: %s", record.id, type(exc).__name__
            )

    async def _schedule_named_entity_retry(self, record, error: str, attempts_so_far: int = 0) -> None:
        try:
            attempts = await self.graph_provider.schedule_named_entity_persist_retry(
                record.org_id, record.id, error, attempts_so_far,
            )
            self.logger.info("Named-entity persist for record %s queued for retry (failure %d)", record.id, attempts)
        except Exception as exc:
            # The record keeps its last good entities until it is next indexed.
            self.logger.warning(
                "Named-entity persist retry for record %s could not be recorded: %s", record.id, type(exc).__name__
            )

    async def _rewrite_recorded_points(self, ctx: TransformContext) -> None:
        """A vector-only reindex (no blob write, no diff) writes every point of the record again, so the set of blocks that have a point
        is whatever it wrote: the stored reconciliation metadata goes through the same path as any other index (the vector store
        records ``pointedBlocks`` in it and ``_save_reconciliation_metadata`` saves it), with every block to be embedded. A record with
        no stored metadata has nothing to update; one that cannot be read fails the record."""
        record = ctx.record
        if ctx.reconciliation_context is not None or not record.org_id or not record.virtual_record_id:
            return
        try:
            stored = await self.blob_storage.get_reconciliation_metadata(
                record.virtual_record_id, record.org_id, raise_on_error=True
            )
        except Exception as e:
            # Not an absent document: leaving the recorded set as it was could keep naming a block this run gives no point (an image
            # on a model that does not embed it), and every later run would carry it. The record fails and is retried; its
            # index.end writes the failure once.
            raise IndexingError(
                message=f"The stored reconciliation metadata of record {record.id} could not be read", record_id=record.id
            ) from e
        if isinstance(stored, dict) and stored:
            ctx.reconciliation_context = ReconciliationContext(new_metadata=dict(stored))

    async def _finish_completed_on_cancel(self, ctx: TransformContext, record_id: str) -> None:
        """Remember the delivery of a record whose COMPLETED write landed under a cancel (its metadata was saved before).

        Within one store-write deadline; a failure is logged, never raised: the run ends as the cancel it is, and only
        the replay guard is weaker.
        """
        if ctx.indexed_at_ms is None:
            return
        try:
            await _landed(note_record_completed(record_id, ctx.indexed_at_ms, self.logger), bounded=True)
        except Exception as exc:
            self.logger.warning(
                "Delivery of record %s not remembered after a cancel: %s", record_id, type(exc).__name__,
            )
        record = ctx.record
        # An open swap was not finished on this cancel: the record's twins still hold the old copy, so no hook.
        swap_open = keep_old_copy.current_swap(record_id, record.virtual_record_id) is not None
        if ctx.indexed_at_ms is not None and not ctx.record_indexed_told and not swap_open:
            # A deadline of its own, longer than the hook's budget: the runner's timeout is what ends it.
            with contextlib.suppress(Exception):
                await _landed(
                    run_record_indexed_hook(self.graph_provider, record.org_id, record_id, record.virtual_record_id),
                    bounded=True,
                )

    async def _save_reconciliation_metadata(self, ctx: TransformContext, indexed_at: int) -> None:
        if ctx.reconciliation_context and ctx.reconciliation_context.new_metadata:
            record = ctx.record
            stored_write = ctx.settings.get(STORED_WRITE)
            metadata = {
                **ctx.reconciliation_context.new_metadata,
                INDEX_RUN: index_run_stamp(
                    virtual_record_id=record.virtual_record_id,
                    indexed_at_ms=indexed_at,
                    stored_run=getattr(stored_write, "run", None),
                ),
            }
            await self.blob_storage.save_reconciliation_metadata(
                record.org_id,
                record.id,
                record.virtual_record_id,
                metadata,
                document_path=ctx.settings.get("storage_path"),
                # A vector-only reindex has no storage path: it updates the document in place and never creates one at a guessed path.
                **({"create_if_missing": False} if ctx.settings.get("skip_blob") else {}),
                connector_id=getattr(record, "connector_id", None),
                record_group_id=getattr(record, "record_group_id", None),
                # Saved before COMPLETED: a record deleted meanwhile has no mapping, and this save must not bring one back.
                require_mapping=True,
            )
