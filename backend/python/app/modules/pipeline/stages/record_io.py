"""What the record stages share: the records still on a job's revision, the stored record,
and section writes into the stored record under the record's lease.

Classification is the stored record's only stage writer: it re-reads the record under the
lease and replaces ``semantic_metadata``, keeping the ``named_entities`` section a record
indexed before the entities stage existed may carry (``app.modules.named_entities.kept``
reads it for such a record). The entities stage keeps its extraction in its stage state.
"""

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.models.blocks import BlocksContainer
from app.models.entities import Record
from app.modules.pipeline.connector_gate import ConnectorBeingDeleted
from app.modules.pipeline.leases import RecordBusy, RecordLeases, RevisionSuperseded
from app.modules.pipeline.models import StageJob
from app.modules.pipeline.policy import PipelinePolicy
from app.modules.pipeline.stage import Deadline
from app.modules.transformers.stored_write import RunSuperseded, mint_stored_write
from app.modules.transformers.transformer import TransformContext
from app.services.featureflag.platform_settings import artifact_settings
from app.services.graph_db.common.record_visibility import (
    holds_replaced_text,
    is_live_record,
)
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

if TYPE_CHECKING:
    from app.modules.transformers.blob_storage import BlobStorage
    from app.modules.transformers.stored_write import SidecarWrite

RecordFromDocument = Callable[[dict[str, Any]], Record]
# Whether a connector is being deleted (``ConnectorDeletingCheck``).
ConnectorDeleting = Callable[[str], Awaitable[bool]]
StoredMetadata = dict[str, Any]
# Given the stored record's current semantic_metadata (None when it has none), the new one.
SectionUpdate = Callable[[StoredMetadata | None], StoredMetadata | None]

NAMED_ENTITIES_SECTION = "named_entities"


def _is_current(document: dict[str, Any] | None, rev: str) -> bool:
    """Whether a stage may work for this record: it is on the job's revision and not in the trash. A record in the trash is headed
    for the purge; one that is restored is indexed again, which claims its stages again."""
    return (
        document is not None and document.get("contentRev") == rev and is_live_record(document)
        and not holds_replaced_text(document)
    )


class StoredRecordMissing(LookupError):
    """No stored record for the revision yet (or any more)."""


def with_classification(current: StoredMetadata | None, classification: StoredMetadata) -> StoredMetadata:
    """``classification`` with the stored named-entity section kept: a record indexed before
    the entities stage has its extraction there, and a rollback reads it there too."""
    merged = {key: value for key, value in classification.items() if key != NAMED_ENTITIES_SECTION}
    merged[NAMED_ENTITIES_SECTION] = (current or {}).get(NAMED_ENTITIES_SECTION)
    return merged


class RecordStageIO:
    """One job's reads and stored-record writes. Reads are cached for the job, since
    ``fingerprint`` and ``run`` share them."""

    def __init__(
        self,
        job: StageJob,
        deadline: Deadline,
        *,
        policy: PipelinePolicy,
        graph: IGraphDBProvider,
        blob_storage: "BlobStorage",
        record_from_document: RecordFromDocument,
        record_leases: RecordLeases,
        connector_deleting: ConnectorDeleting | None = None,
    ) -> None:
        super().__init__()
        self._job = job
        self._deadline = deadline
        self._policy = policy
        self._graph = graph
        self._blob_storage = blob_storage
        self._record_from_document = record_from_document
        self._record_leases = record_leases
        self._connector_deleting = connector_deleting
        self._stored: dict[str, Any] | None = None
        self._stored_loaded = False
        self._documents: dict[str, dict[str, Any]] = {}

    @property
    def policy(self) -> PipelinePolicy:
        return self._policy

    @property
    def deadline(self) -> Deadline:
        return self._deadline

    async def connector_deleting(self, job: StageJob) -> bool:
        """Whether the job's connector is being deleted: its records are the delete's to remove,
        and a write to one makes the delete's batch lose a write conflict."""
        return self._connector_deleting is not None and await self._connector_deleting(job.connector_id)

    async def _not_being_deleted(self, job: StageJob) -> None:
        # Raised rather than answered as "no record is current": that would end the run STALE,
        # which is terminal, and a delete that is put back must leave the job runnable.
        if await self.connector_deleting(job):
            raise ConnectorBeingDeleted(job.connector_id)

    async def current_record_ids(self, job: StageJob) -> list[str]:
        await self._not_being_deleted(job)
        current: list[str] = []
        for record_id in job.record_ids:
            # Raising: a failed read answering None would read as "the record is gone".
            document = await self._graph.get_document(
                record_id, CollectionNames.RECORDS.value, raise_on_error=True
            )
            if _is_current(document, job.rev):
                self._documents[record_id] = document
                current.append(record_id)
        return current

    async def _current(self, job: StageJob) -> list[dict[str, Any]]:
        return [{**self._documents[i], "id": i} for i in await self.current_record_ids(job)]

    async def _document(self, record_id: str) -> dict[str, Any] | None:
        document = self._documents.get(record_id)
        if document is None:
            document = await self._graph.get_document(record_id, CollectionNames.RECORDS.value)
            if document is not None:
                self._documents[record_id] = document
        return document

    async def _stored_record(self, job: StageJob) -> dict[str, Any] | None:
        if not self._stored_loaded:
            self._stored = await self._blob_storage.get_record_from_storage(job.virtual_record_id, job.org_id)
            self._stored_loaded = True
        return self._stored

    async def load_blocks(self, job: StageJob) -> BlocksContainer | None:
        stored = await self._stored_record(job)
        containers = stored.get("block_containers") if stored else None
        return BlocksContainer.model_validate(containers) if isinstance(containers, dict) else None

    async def _context(self, record_id: str, blocks: BlocksContainer | None) -> TransformContext | None:
        """The record as main's enrichment code reads it: its graph document plus the stored blocks."""
        document = await self._document(record_id)
        if document is None:
            return None
        record = self._record_from_document(document)
        # The summary point is keyed by the virtual record id, and the blocks and stored
        # record are this job's content, so the outputs go under the job's id, not the
        # document's (a newer revision may have moved it on).
        record.virtual_record_id = self._job.virtual_record_id
        record.block_containers = blocks
        return TransformContext(record=record)

    async def _on_revision(self, job: StageJob, record_id: str) -> bool:
        # Checked under the lease before every write, so a delete that starts mid-run stops the rest.
        await self._not_being_deleted(job)
        return _is_current(await self._graph.get_document(record_id, CollectionNames.RECORDS.value), job.rev)

    def _holding(
        self, job: StageJob, record_id: str, also: Callable[[], Awaitable[bool]] | None = None
    ) -> AbstractAsyncContextManager[None]:
        # The stored record is shared by the revision and rewritten by a re-index: write it only
        # under the lease that re-index holds, with the record still on this revision.
        async def still_current() -> bool:
            return await self._on_revision(job, record_id) and (also is None or await also())

        return self._record_leases.hold(
            record_id,
            owner=f"stage:{job.job_id}",
            wait_s=self._deadline.remaining(),
            still_current=still_current,
        )

    async def _write_section(
        self,
        job: StageJob,
        owner: str,
        update: SectionUpdate,
        *,
        still_current: Callable[[], Awaitable[bool]] | None = None,
        before: Callable[[], Awaitable[object]] | None = None,
        written: Callable[[], Awaitable[object]] | None = None,
        then: Callable[[], Awaitable[object]] | None = None,
        sidecar: "SidecarWrite | None" = None,
    ) -> None:
        """Rewrite the stored record's metadata under the lease with ``update`` of what it holds, then
        run ``written`` (only when that write happened) and ``then`` (the stage's other writes
        for ``owner``) while the lease is still held. ``before`` runs under the lease ahead of the
        write, for an output that must exist before the stored record says it does.

        The write is ``BlobStorage.rewrite_semantic_metadata``: one read of the mapped document, and
        either a copy of it with only ``semantic_metadata`` changed (a shadow or read flag is on; the
        classification is then filed through ``sidecar``) or an in-place write (both off). The layout
        comes from one read of the settings.

        Raises ``RevisionSuperseded`` / ``RecordBusy`` from the lease or from the write (the mapping
        moved under it: the stage's retry runs the job again), and ``StoredRecordMissing`` when no
        stored record exists."""
        from app.modules.transformers.blob_storage import StoredRecordNotFound

        async with self._holding(job, owner, also=still_current):
            async def transform(stored: dict[str, Any]) -> StoredMetadata | None:
                if before is not None:
                    _ = await before()
                current = stored.get("semantic_metadata")
                return update(current if isinstance(current, dict) else None)

            stored_write = mint_stored_write(await artifact_settings(self._blob_storage.config_service))
            try:
                stored = await self._blob_storage.rewrite_semantic_metadata(
                    job.org_id, owner, job.virtual_record_id, transform, stored_write=stored_write, sidecar=sidecar,
                )
            except StoredRecordNotFound as exc:
                raise StoredRecordMissing(str(exc)) from exc
            except RunSuperseded as exc:
                raise RecordBusy(str(exc)) from exc
            if stored is not None:
                self._stored, self._stored_loaded = stored, True
                if written is not None:
                    _ = await written()
            if then is not None:
                _ = await then()

    async def _for_bound_record(self, job: StageJob, record_id: str, write: Callable[[], Awaitable[object]]) -> bool:
        """Run ``write`` for another record bound to the job under that record's lease, with the
        record still on the job's revision; False (nothing written) when it has moved on, since
        its own re-index now owns what it should show."""
        try:
            async with self._holding(job, record_id):
                _ = await write()
        except RevisionSuperseded:
            return False
        return True
