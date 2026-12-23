import asyncio
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Dict, List, NamedTuple, Sequence
from uuid import uuid4

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import CollectionNames
from app.core.org_context import for_org
from app.exceptions.indexing_exceptions import (
    EmbeddingDeletionError,
    IndexingError,
    MetadataProcessingError,
    VectorStoreError,
)
from app.modules.indexing.stored_content_cleanup import StoredContentCleanup
from app.modules.indexing.vrid_guard import (
    bounded,
    guard_virtual_record,
    guard_virtual_records,
)
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.messaging.config import messaging_env
from app.services.vector_db import membership_seq
from app.services.vector_db.collection_locator import VirtualRecordCollectionLocator
from app.services.vector_db.collection_registry import CollectionRegistry
from app.services.vector_db.collections import CollectionType
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    RECORD_GROUP_IDS_FIELD,
    VIRTUAL_RECORD_ID_FIELD,
)
from app.services.vector_db.filters import OrgRequired, org_for_filter
from app.services.vector_db.interface.vector_db import IVectorDBService
from app.services.vector_db.membership import (
    EMPTY_CONFIRM_DELAY_SECONDS,
    MEMBERSHIP_WRITE_BATCH_SIZE,
    _other_orgs_hold_points,
    own_record_keys,
    remaining_record_keys,
    vrid_write_locks,
    write_membership_batch_locked,
)
from app.services.vector_db.membership import (
    orgs_holding_points as _orgs_holding_points,
)
from app.services.vector_db.membership import (
    rewrite_or_delete_virtual_record as _rewrite_or_delete_virtual_record,
)
from app.services.vector_db.membership import (
    sync_vector_membership as _sync_vector_membership,
)
from app.services.vector_db.models import VectorChunkPayload
from app.services.vector_db.strategy import (
    DeleteAction,
    DeleteContext,
    DeleteScope,
    RecordContext,
)
from app.utils.error_class import error_text
from app.utils.time_conversion import get_epoch_timestamp_in_ms

# Module-level stub to allow tests to patch FastEmbedSparse even though
# it is only lazily imported inside VectorStore (not used here directly).
try:
    from fastembed import SparseTextEmbedding as FastEmbedSparse  # noqa: F401
except ImportError:
    FastEmbedSparse = None  # type: ignore[assignment,misc]

# Constants for bulk deletion
QDRANT_BULK_DELETE_BATCH_SIZE = 100
# Virtual records whose guards one bulk delete holds at a time.
GUARD_CHUNK_SIZE = 500
# Test aid for widening the race window on a dev stack: a pause under the delete's guard, between the confirming read and the delete.
BULK_DELETE_TEST_DELAY_SECONDS = float(os.getenv("BULK_DELETE_TEST_DELAY_SECONDS") or 0)

# Recovery scan bounds for a purge whose producer sent no VRID list.
PURGE_SCAN_PAGE_SIZE = 500
PURGE_SCAN_MAX_POINTS = 100_000

# A connector purge deletes its exclusive points a slice at a time: at most QDRANT_BULK_DELETE_BATCH_SIZE virtual records
# and, unless one record alone holds more, this many points. One filter-wide delete of a large connector holds the
# store's update lock for minutes, and every read of the collection waits behind it.
PURGE_SLICE_MAX_POINTS = 20_000
# Wall-clock bound on one purge's slicing, under RECORD_PROCESSING_TIMEOUT's 1,800 s default: past it the event fails
# and its retry resumes from what is left.
PURGE_SLICES_MAX_SECONDS = 1_500

# How many points one page of the connector-delete rewrite pass pulls back.
CONNECTOR_DELETE_SCROLL_PAGE_SIZE = 500

# Bound on the confirming re-read inside the membership lock. It stops as soon
# as every VRID in the batch has been seen, so this only bites when a batch's
# points are spread very thin; past it the unseen ids are left unproven and
# retried rather than written from a read that proved nothing.
MEMBERSHIP_REREAD_MAX_POINTS = 10_000



@dataclass
class _BulkDeleteOutcome:
    deleted: list[str] = field(default_factory=list)
    rewritten: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    busy: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    storage_pending: list[str] = field(default_factory=list)


def _single_confirm(virtual_record_id: str, handle: Any) -> Callable[[], Awaitable[list[str]]]:  # noqa: ANN401
    async def confirm() -> list[str]:
        if handle is None or await handle.confirm():
            return [virtual_record_id]
        return []
    return confirm


class ScanResult(NamedTuple):
    """VRIDs recovered by scanning, and whether the scan saw everything.

    ``complete`` is False when the point cap stopped the walk or a scroll
    failed, so callers can tell "this connector had these VRIDs" from "these
    are the ones we managed to read".
    """

    ids: List[str]
    complete: bool


def _mapping_row_org(row: dict | None) -> str | None:
    """The org a virtual-record mapping row names, or None for a row that names none (a legacy row) or no row."""
    return (row or {}).get("orgId") or None


class IndexingPipeline:
    def __init__(
        self,
        logger,
        config_service: ConfigurationService,
        graph_provider,
        collection_registry: CollectionRegistry,
        vector_db_service: IVectorDBService,
        stored_content: StoredContentCleanup | None = None,
    ) -> None:
        """Initialize the indexing pipeline with necessary configurations.

        Args:
            logger: Logger instance
            config_service: Configuration service
            graph_provider: Arango service
            collection_registry: Resolves/manages collections per the active strategy
            vector_db_service: Vector DB service
            stored_content: Removes a released virtual record's blob files and
                storage documents. Without it only the mapping row is dropped.
        """
        self.logger = logger
        self.config_service = config_service
        self.graph_provider = graph_provider
        self.stored_content = stored_content
        # this pipeline's sync, purge and scope jobs are bump points: a refused bump leaves its mark in this graph, and Redis is found
        # from this configuration
        membership_seq.register(graph_provider, config_service)

        try:
            self.vector_db_service = vector_db_service
            self.collection_registry = collection_registry
            # VRID-scoped work knows a virtual record id, not an org or a
            # connector. The locator turns the graph records membership already
            # fetches into the collections those points actually occupy, so
            # nothing here has to assume there is only one.
            self.collection_locator = VirtualRecordCollectionLocator(
                strategy=collection_registry.strategy,
                manifest_store=collection_registry.manifest_store,
                logger=logger,
                # Deletes run here, and they are the one caller for which an
                # un-adopted pre-manifest collection is destructive: the points
                # survive while their mapping rows are dropped.
                list_managed=collection_registry.list_managed_collections,
            )

        except (IndexingError, VectorStoreError):
            raise
        except Exception as e:
            raise IndexingError(
                "Failed to initialize indexing pipeline: " + str(e),
                details={"error": str(e)},
            )

    async def sync_vector_membership(self, virtual_record_id: str) -> None:
        """Recompute connectorIds/recordGroupIds from graph onto every chunk of a VRID.

        Never deletes. Group membership changes (moves, relinks, duplicate attach)
        must not be able to drop embeddings for a record that still exists.
        """
        await _sync_vector_membership(
            self.vector_db_service,
            self.collection_locator,
            self.graph_provider,
            virtual_record_id,
            self.logger,
        )

    async def delete_points_for_virtual_record(
        self, virtual_record_id: str, ctx: RecordContext
    ) -> None:
        """Drop every point for a VRID in ``ctx``'s collection, whatever the graph says.

        Distinct from :meth:`bulk_delete_embeddings`, whose contract is "delete
        only if no graph record still references this VRID" — on a re-embed the
        record is still present, so that method deliberately keeps the points.
        Re-embedding mints fresh point ids, so without this the old points
        survive alongside the new ones and every pass multiplies the collection.

        Scoped to the collection *this record* writes to, deliberately: the same
        VRID can be indexed from another connector into another collection, and
        re-embedding one record must not wipe the other's points.
        """
        if not virtual_record_id:
            return
        if not ctx.org_id:
            # Without the org the filter would match another org's points for the same VRID.
            raise EmbeddingDeletionError(
                "Refusing to delete vector points without an organisation", record_id=virtual_record_id
            )
        from app.modules.transformers.vectorstore import (
            fenced_delete,
            hold_virtual_record,
        )

        collection_name = self.collection_registry.resolve_write_collection(ctx)
        filter_dict = await self.vector_db_service.filter_collection(
            must={"orgId": ctx.org_id, "virtualRecordId": virtual_record_id}
        )
        # Under the virtual record's lease, like every other write of its points: a sibling record that holds it is writing them.
        async with hold_virtual_record(f"reindex-delete:{virtual_record_id}", ctx.org_id, virtual_record_id):
            async with fenced_delete("the delete before a vector-only reindex"):
                await self.vector_db_service.delete_points(
                    collection_name=collection_name,
                    filter=filter_dict,
                )
        self.logger.debug(
            "Deleted existing vector points for virtual_record_id %s in %s before re-embed",
            virtual_record_id,
            collection_name,
        )

    async def rewrite_or_delete_vector_membership(self, virtual_record_id: str) -> str:
        """Drop a VRID's points when no graph record references it, else rewrite.

        Only for paths where a record genuinely went away; use
        ``sync_vector_membership`` for membership-only updates.

        Under the virtual record's guard, so a duplicate cannot attach between the
        holder read and the delete. A guard still held past the wait raises
        ``VirtualRecordBusy``.
        """
        if not virtual_record_id:
            return "skipped"
        async with guard_virtual_record(f"rewrite:{virtual_record_id}", org_for_filter(), virtual_record_id):
            return await _rewrite_or_delete_virtual_record(
                self.vector_db_service,
                self.collection_locator,
                self.graph_provider,
                virtual_record_id,
                self.logger,
                release_mapping=self._forget_virtual_record_mappings,
            )

    async def _mapping_owner(self, virtual_record_id: str, row: dict | None) -> str | None:
        """The org a virtual record's stored content is filed under: its mapping row's, else its stage states'."""
        return _mapping_row_org(row) or await self.graph_provider.stage_state_org_for_virtual_record(virtual_record_id)

    async def release_abandoned_virtual_record(self, org_id: str | None, virtual_record_id: str) -> str:
        """Release a copy that no record of the caller names any more: points, then stored content, then the mapping row.

        The one place an abandoned copy is released. It runs under the copy's guard (re-entrant, so a caller that holds
        the guard may call it) and returns ``"deleted"``, ``"content_pending"`` (the points are gone but the stored
        content could not be purged, so the row stays for the sweep), ``"kept"`` (a record still holds the copy, or
        another org still holds points on it), ``"org_mismatch"`` or ``"skipped"``.

        When no record in any org names the copy, no other org has points on it and no mapping row exists, a minimal row
        is written first. The row is the sweep's only handle on the stored content, which would otherwise be stranded if
        a later step fails. The row is never deleted here: only the stored-content cleanup removes mapping rows.
        """
        if not virtual_record_id:
            return "skipped"
        org = org_id or None
        if not org:
            row = await self.graph_provider.get_document(
                virtual_record_id, CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value, raise_on_error=True
            )
            org = await self._mapping_owner(virtual_record_id, row)
        if not org:
            self.logger.warning(
                "Virtual record %s names no organisation, so its copy was not released", virtual_record_id
            )
            return "skipped"
        with for_org(org, job="release-abandoned-vrid"):
            async with guard_virtual_record(f"release:{virtual_record_id}", org, virtual_record_id):
                return await self._release_abandoned_guarded(org, virtual_record_id)

    async def _release_abandoned_guarded(self, org_id: str, virtual_record_id: str) -> str:
        mapping = CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value
        row = await self.graph_provider.get_document(virtual_record_id, mapping, raise_on_error=True)
        row_org = _mapping_row_org(row)
        if row_org and row_org != org_id:
            self.logger.warning(
                "Kept the mapping and stored content of virtual record %s: it belongs to organisation %s, not %s",
                virtual_record_id, row_org, org_id,
            )
            return "org_mismatch"
        # The stored-content cleanup's own holder check: a record in any org, a trashed one included.
        holders = await self.graph_provider.get_records_by_virtual_record_id(
            virtual_record_id=virtual_record_id, raise_on_error=True, visibility=RecordVisibility.ALL
        )
        held = bool(remaining_record_keys(holders))
        # Only the last org with points may name the row: a row filed under this org while another still has points
        # turns that org's own release into an org mismatch, and the sweep then retries only this org, so the other
        # org's points would never be released. The row stays as it was for that org's release, or the unscoped sweep.
        name_the_row = not row_org and not held and not await self._another_org_holds_points(org_id, virtual_record_id)
        owned_elsewhere = name_the_row and not await self._name_the_mapping_row(virtual_record_id, org_id, row)
        not_released: list[str] = []

        async def release(ids: list[str]) -> list[str]:
            # Reached only once the membership check found no other org with points. Two orgs releasing at once can both
            # have seen the other's points before either deleted them, and then neither named the row: the handle the
            # sweep needs for the stored content is made sure of here, before the purge.
            if owned_elsewhere or (
                not row_org and not held and not name_the_row
                and not await self._name_the_mapping_row(virtual_record_id, org_id, row)
            ):
                # Another org named the row first: the copy's content is filed under it and its release purges it. Ours
                # leaves the row and the content alone, and the points it deleted are all it owned.
                self.logger.info("Left the stored content of virtual record %s to the org that owns its row", virtual_record_id)
                not_released.extend(ids)
                return ids
            # The org this release runs under: a row that names none, and stage states that name none, would otherwise
            # read as "no owner" in the cleanup, which skips the purge and drops the row.
            left = await self._forget_virtual_record_mappings(ids, org_id=org_id)
            not_released.extend(left or [])
            return left

        outcome = await _rewrite_or_delete_virtual_record(
            self.vector_db_service, self.collection_locator, self.graph_provider,
            virtual_record_id, self.logger, release,
        )
        if outcome == "deleted" and held:
            return "kept"  # a record of another org, or one in the trash, still uses it: the cleanup left it all in place
        if outcome == "deleted":
            if not_released:
                # The failed purge was already warned about, with its cause, by the cleanup: this line only says
                # where the release stopped, so it is not a second warning for one failure.
                self.logger.info(
                    "Released the points of virtual record %s but its stored content is still in storage; "
                    "the orphan sweeper will retry",
                    virtual_record_id,
                )
                return "content_pending"
            return "deleted"
        return "skipped" if outcome == "skipped" else "kept"

    async def _name_the_mapping_row(self, virtual_record_id: str, org_id: str, row: dict | None) -> bool:
        """Make sure the copy's mapping row exists and names ``org_id``: the sweep's only handle on its stored content.

        Never changes an org that is already named, whenever it was named: the naming is conditional on the stored row
        still naming none (two orgs releasing a shared legacy copy can both hold a row read before either named it).
        Returns whether the row names ``org_id`` afterwards; False means another org owns the copy's content."""
        mapping = CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value
        if row is None:
            await self.graph_provider.create_node_if_absent(
                virtual_record_id, mapping, {"id": virtual_record_id, "orgId": org_id, "updatedAt": get_epoch_timestamp_in_ms()}
            )
        elif not _mapping_row_org(row):
            await self.graph_provider.update_node_fields_if_match(
                virtual_record_id, mapping, {"orgId": org_id}, {"orgId": None}
            )
        else:
            return _mapping_row_org(row) == org_id
        stored = await self.graph_provider.get_document(virtual_record_id, mapping, raise_on_error=True)
        return _mapping_row_org(stored) == org_id

    async def _another_org_holds_points(self, org_id: str, virtual_record_id: str) -> bool:
        collections = await self.collection_locator.all_collections(fresh=True, strict=True)
        return await _other_orgs_hold_points(self.vector_db_service, collections, virtual_record_id, org_id)

    async def orgs_holding_points(self, virtual_record_id: str) -> set[str]:
        """The orgs that hold points of this virtual record, read from the points themselves (see ``membership.orgs_holding_points``).

        For a maintenance pass that finds a virtual record whose mapping row or records name no org: the points are what is left
        that names an owner.
        """
        collections = await self.collection_locator.all_collections(fresh=True, strict=True)
        return await _orgs_holding_points(self.vector_db_service, collections, virtual_record_id)

    async def release_orphan_mapping(self, virtual_record_id: str) -> bool:
        """Drop the mapping row (and the stored content behind it) of a virtual record nothing references and no
        org holds points of. True when it is gone."""
        return not await self._forget_virtual_record_mappings([virtual_record_id])

    async def purge_connector(
        self,
        ctx: DeleteContext,
        record_group_ids: Sequence[str] | None = None,
    ) -> Dict[str, Any]:
        """Remove a connector's vector data using only what the points carry.

        Two passes over the membership arrays, in this order:

        1. Delete every point whose ``connectorIds`` holds nothing but this
           connector. The array contains it, so "at most one value" means
           "exactly this one" — those points have no other owner left. This is
           the overwhelming majority of a connector's points.
        2. Whatever still matches is shared with another connector *by
           construction*, so no length test is needed: the new arrays are the
           old ones minus this connector and minus its record groups, both of
           which the point itself already tells us.

        No graph lookup in either pass. That is the whole point: the previous
        design shipped every VRID on the event because a point could not be
        told apart from a live connector's copy without asking the graph.

        Safe to re-run: pass 1 finds nothing the second time and pass 2 is a
        no-op once the ids are gone, so the caller may retry the whole event.

        ``record_group_ids`` are the connector's own groups, which the graph
        delete removed. Without them a surviving shared point keeps pointing at
        groups that no longer exist. Omitted, the group array is left untouched
        rather than blanked.
        """
        scope = await self.collection_registry.resolve_delete_scope(ctx)
        # strict: a failed enumeration and a genuinely empty one both arrive as
        # [], and they want opposite outcomes — retry versus ack.
        collections = await self._org_collections(
            await self.collection_locator.all_collections(fresh=True, strict=True),
            ctx.org_id,
        )

        dropped: List[str] = []
        if scope.action == DeleteAction.DROP_COLLECTION:
            dropped = await self._drop_scope_collections(ctx, scope)
            # Shared points in the collections that survive still carry this
            # connector, so the passes below still have work to do.
            collections = [c for c in collections if c not in dropped]

        if not collections:
            self.logger.info(
                "Nothing left to purge for connector %s%s",
                ctx.connector_id,
                f" after dropping {dropped}" if dropped else ": no managed collections",
            )
            return {
                "action": "drop_collection" if dropped else "noop",
                "collections": dropped,
                "success": True,
            }

        dead_group_ids = {g for g in (record_group_ids or []) if g}
        org_id = org_for_filter(ctx.org_id or None)

        exclusive_filter = await self.vector_db_service.filter_collection(
            must={"orgId": org_id, CONNECTOR_IDS_FIELD: ctx.connector_id},
            max_values={CONNECTOR_IDS_FIELD: 1},
        )
        # One budget for the whole purge, however many collections it spans.
        deadline = asyncio.get_running_loop().time() + PURGE_SLICES_MAX_SECONDS
        for name in collections:
            # Each slice releases its mapping rows strictly after its points are
            # deleted — these rows are the only handle the orphan sweeper has on
            # a point set, so they must outlive it — and strictly *before* the
            # strip pass below, which can raise: a row whose points are gone
            # cannot be found again by a re-run.
            await self._delete_exclusive_in_slices(collections, name, ctx.connector_id, org_id, deadline)
            # The slices have found every exclusive point they can read, so this
            # is a near no-op; it is the backstop for one no page showed.
            # refresh: the strip pass below re-reads the matched set to decide
            # when it is done, so it must not see points this deleted.
            await self.vector_db_service.delete_points(
                collection_name=name, filter=exclusive_filter, refresh=True
            )

        rewritten, orphans, complete = await self._strip_connector_from_shared_points(
            collections, ctx.connector_id, dead_group_ids
        )

        if not complete:
            # The caller acks on success, so reporting True here would retire the
            # only event that can finish the job while points still carry the
            # deleted connector.
            raise EmbeddingDeletionError(
                "Connector vector cleanup could not strip the connector from "
                "every shared point",
                record_id=ctx.connector_id,
                details={
                    "connector_id": ctx.connector_id,
                    "virtual_record_ids_rewritten": rewritten,
                },
            )

        self.logger.info(
            "Purged connector %s across %s: exclusive points deleted, %d shared "
            "virtual record(s) rewritten, %d orphan(s) resolved",
            ctx.connector_id,
            collections,
            rewritten,
            orphans,
        )
        return {
            "action": "drop_collection" if dropped else "membership_delete",
            "collections": dropped or list(collections),
            "exclusive_points_deleted": True,
            "virtual_record_ids_rewritten": rewritten,
            "virtual_record_ids_deleted": orphans,
            "success": True,
        }

    async def _org_collections(self, names: Sequence[str], org_id: str | None) -> list[str]:
        """Of ``names``, the records collections that can hold ``org_id``'s points (the strategy's
        ``collections_by_org``), so a connector's purge does not read every other org's collection. A name the managed
        list does not describe is kept, as is every name when the org is unknown."""
        names = list(names)
        if not org_id or not names:
            return names
        managed = await self.collection_registry.list_managed_collections(fresh=True, strict=True)
        described = {m.name for m in managed}
        allowed = set(
            self.collection_registry.strategy.collections_by_org([org_id], CollectionType.RECORDS, managed).get(org_id, ())
        )
        return [n for n in names if n in allowed or n not in described]

    async def _drop_scope_collections(
        self, ctx: DeleteContext, scope: DeleteScope
    ) -> List[str]:
        """Drop the collections a proven ``DROP_COLLECTION`` scope names.

        Enumerates the VRIDs first: afterwards there is nothing left to read
        them from, and their mapping rows would look like orphans to the
        sweeper for as long as they survive.
        """
        # Exclusively-owned only, the same predicate the delete pass uses. A
        # plain connectorIds scan would also return VRIDs shared with a live
        # connector, whose points survive in the collections that are *not*
        # dropped — forgetting their rows would strand them.
        scan = await self._scan_exclusively_owned_vrids(
            scope.collection_names, ctx.connector_id
        )
        if not scan.complete:
            # The drop still goes ahead: refusing it would leave the whole
            # collection behind, and the cap is reached exactly on the large
            # collections a drop exists to handle.
            self.logger.warning(
                "Scan of %s hit its bound before enumerating every virtual record "
                "id for connector %s; dropping anyway and leaving %d mapping "
                "row(s) beyond that point for the orphan sweeper",
                scope.collection_names,
                ctx.connector_id,
                len(scan.ids),
            )
        for name in scope.collection_names:
            await self.collection_registry.delete_collection(name)
        await self._forget_virtual_record_mappings(scan.ids, org_id=ctx.org_id)
        self.logger.info(
            "Dropped collection(s) %s for connector %s",
            scope.collection_names,
            ctx.connector_id,
        )
        return list(scope.collection_names)

    async def _delete_exclusive_in_slices(
        self,
        collections: Sequence[str],
        collection_name: str,
        connector_id: str,
        org_id: str,
        deadline: float,
    ) -> None:
        """Delete the points of ``collection_name`` that name this connector and no other, a slice at a time, releasing
        each slice's mapping rows as it goes.

        Pages of the connector's points nominate the exclusive VRIDs they show, read on until a slice's worth is found
        (100 records, or pages holding ``PURGE_SLICE_MAX_POINTS`` points since the first record) or the points end: a store
        that returns a record's points together (Redis) shows only a few records a page. After a
        slice the walk goes back to the first page that nominated one, so what the slice left out is read again. Walks
        repeat from the start until one finds nothing new, which also catches points a positional cursor skipped after a
        delete. Classifies on the payload rather than scrolling with an array-length bound, which Redis cannot express in
        a query.

        Safe to re-run: deleted points are gone and the rest are found again. A retry after a failure between a slice's
        delete and its release leaves that slice's rows to the orphan sweeper.
        """
        scan_filter = await self.vector_db_service.filter_collection(
            must={"orgId": org_id, CONNECTOR_IDS_FIELD: connector_id}
        )
        loop = asyncio.get_running_loop()
        sliced: set[str] = set()
        while True:
            offset = None
            found_new = False
            batch: list[str] = []
            batch_start = None
            read_since_start = 0
            while True:
                if loop.time() > deadline:
                    # Not an ack with points left: the retry resumes from what is left.
                    raise EmbeddingDeletionError(
                        f"Connector vector cleanup of {collection_name} ran past {PURGE_SLICES_MAX_SECONDS} s",
                        record_id=connector_id,
                        details={"connector_id": connector_id, "virtual_records_deleted": len(sliced)},
                    )
                page = await self.vector_db_service.scroll(
                    collection_name=collection_name,
                    scroll_filter=scan_filter,
                    limit=PURGE_SCAN_PAGE_SIZE,
                    offset=offset,
                    with_payload=[VIRTUAL_RECORD_ID_FIELD, CONNECTOR_IDS_FIELD],
                )
                points = list(getattr(page, "points", None) or [])
                for point in points:
                    if len(batch) == QDRANT_BULK_DELETE_BATCH_SIZE:
                        break
                    parsed = VectorChunkPayload.from_dict(point.payload or {})
                    vrid = parsed.metadata.virtualRecordId
                    if vrid and vrid not in sliced and vrid not in batch and len(parsed.connectorIds) <= 1:
                        if not batch:
                            batch_start = offset
                        batch.append(vrid)
                if batch:
                    read_since_start += len(points)
                next_offset = getattr(page, "next_offset", None)
                ended = not points or next_offset is None or next_offset == offset
                # A slice also goes once its pages hold the point cap: a record spread over many pages, or a long run of
                # shared points, is not read to the end before the records already gathered are deleted.
                full = len(batch) == QDRANT_BULK_DELETE_BATCH_SIZE or read_since_start >= PURGE_SLICE_MAX_POINTS
                if batch and (ended or full):
                    batch = await self._cap_slice(collection_name, org_id, batch)
                    await self.vector_db_service.delete_points(
                        collection_name=collection_name,
                        filter=await self.vector_db_service.filter_collection(
                            must={"orgId": org_id, CONNECTOR_IDS_FIELD: connector_id, "virtualRecordId": batch},
                            max_values={CONNECTOR_IDS_FIELD: 1},
                        ),
                        refresh=True,
                    )
                    sliced.update(batch)
                    found_new = True
                    # Proven and released under their guard: a live connector that deduplicated onto one of these keeps
                    # its points, and so its row.
                    await self._reclaim_unpointed(collections, batch, org_id)
                    batch, offset, read_since_start = [], batch_start, 0
                    continue
                if ended:
                    break
                offset = next_offset
            if not found_new:
                return

    async def _cap_slice(self, collection_name: str, org_id: str, batch: list[str]) -> list[str]:
        """The longest head of ``batch`` holding at most ``PURGE_SLICE_MAX_POINTS`` points, halving to find it; one
        virtual record is returned as it is, since a slice cannot split it. Counts every point of the ids, shared ones
        too, so it errs small."""
        while len(batch) > 1:
            counted = await self.vector_db_service.count_points(
                collection_name,
                await self.vector_db_service.filter_collection(must={"orgId": org_id, "virtualRecordId": batch}),
            )
            if counted <= PURGE_SLICE_MAX_POINTS:
                break
            batch = batch[: len(batch) // 2]
        return batch

    async def _scan_exclusively_owned_vrids(
        self, collections: Sequence[str], connector_id: str
    ) -> ScanResult:
        """VRIDs whose points name this connector and no other.

        Classifies on the payload rather than pushing an array-length bound
        into the query: Redis cannot express one in ``FT.SEARCH`` at all, and
        the projection makes a page cheap enough that filtering here costs
        nothing worth saving.
        """
        found: List[str] = []
        seen: set = set()
        complete = True
        org_id = org_for_filter()

        for name in collections:
            try:
                filter_dict = await self.vector_db_service.filter_collection(
                    must={"orgId": org_id, CONNECTOR_IDS_FIELD: connector_id}
                )
                offset = None
                scanned = 0
                while scanned < PURGE_SCAN_MAX_POINTS:
                    page = await self.vector_db_service.scroll(
                        collection_name=name,
                        scroll_filter=filter_dict,
                        limit=PURGE_SCAN_PAGE_SIZE,
                        offset=offset,
                        with_payload=[VIRTUAL_RECORD_ID_FIELD, CONNECTOR_IDS_FIELD],
                    )
                    points = list(getattr(page, "points", None) or [])
                    if not points:
                        break
                    for point in points:
                        parsed = VectorChunkPayload.from_dict(point.payload or {})
                        vrid = parsed.metadata.virtualRecordId
                        if not vrid or vrid in seen:
                            continue
                        if len(parsed.connectorIds) <= 1:
                            seen.add(vrid)
                            found.append(vrid)
                    scanned += len(points)
                    next_offset = getattr(page, "next_offset", None)
                    if next_offset is None or next_offset == offset:
                        break
                    offset = next_offset
                else:
                    complete = False
            except Exception as e:
                complete = False
                self.logger.error(
                    "Could not scan %s for exclusively owned virtual record ids: %s",
                    name,
                    error_text(e),
                )
        return ScanResult(found, complete)

    async def _vrids_without_surviving_points(
        self, collections: Sequence[str], virtual_record_ids: Sequence[str]
    ) -> List[str]:
        """Of ``virtual_record_ids``, those with no points left anywhere.

        Only these may have their mapping row forgotten. Anything still holding
        points is live under another connector and needs the row to stay
        resolvable.
        """
        if not virtual_record_ids:
            return []

        survivors: set = set()
        org_id = org_for_filter()
        for start in range(0, len(virtual_record_ids), QDRANT_BULK_DELETE_BATCH_SIZE):
            batch = list(virtual_record_ids)[
                start:start + QDRANT_BULK_DELETE_BATCH_SIZE
            ]
            for name in collections:
                try:
                    await self._mark_surviving_vrids(
                        name, org_id, batch, survivors
                    )
                except Exception as e:
                    # Unreadable means unproven, and an unproven row must be
                    # kept: the sweeper can always reclaim it later, but nothing
                    # can put it back.
                    self.logger.error(
                        "Could not confirm surviving points in %s; keeping the "
                        "mapping rows for this batch: %s",
                        name,
                        error_text(e),
                    )
                    survivors.update(batch)
                    continue

        return [v for v in virtual_record_ids if v not in survivors]

    async def virtual_records_without_points(self, virtual_record_ids: Sequence[str]) -> list[str]:
        """Of ``virtual_record_ids``, those with no point of the bound org in any managed collection. A collection that cannot be
        read counts as holding points; a listing of the collections that fails raises."""
        collections = await self.collection_locator.all_collections(fresh=True, strict=True)
        if not collections:
            return []
        return await self._vrids_without_surviving_points(collections, list(virtual_record_ids))

    async def _reclaim_unpointed(
        self, collections: Sequence[str], virtual_record_ids: Sequence[str], org_id: str
    ) -> list[str]:
        """Forget the mapping rows of those of ``virtual_record_ids`` with no points left, proven and released under their
        guard. Returns the ids kept."""
        kept: list[str] = []
        owner = f"reclaim:{uuid4().hex[:8]}"
        ids = list(virtual_record_ids)
        for start in range(0, len(ids), GUARD_CHUNK_SIZE):
            async with guard_virtual_records(owner, org_id, ids[start:start + GUARD_CHUNK_SIZE]) as guard:
                kept.extend(guard.busy)
                reclaimable = await self._vrids_without_surviving_points(collections, guard.held)
                # The release nested below takes no lease of its own, so this guard's leases are confirmed here: one that
                # lapsed during the proof may now be a duplicate's attach, and its stored content must stay.
                confirmed = set(await guard.confirm()) if reclaimable else set()
                kept.extend(v for v in reclaimable if v not in confirmed)
                reclaimable = [v for v in reclaimable if v in confirmed]
                kept.extend(await self._forget_virtual_record_mappings(reclaimable, org_id=org_id) or [])
        return kept

    async def _mark_surviving_vrids(
        self,
        collection_name: str,
        org_id: str,
        batch: Sequence[str],
        survivors: set,
    ) -> None:
        """Add every VRID from *batch* that still holds a point here.

        The filter matches *points*, and a record can hold thousands of chunks,
        so a page can be filled by a handful of VRIDs while the rest go unseen —
        and unseen must never read as "no points left", which would drop the
        mapping row of a record that is still searchable.

        So after every page that finds a VRID, the filter narrows to the VRIDs
        still unseen and the walk restarts from the top. Each page then either
        finds a new VRID or proves the rest absent, so the walk takes at most
        ``len(batch) + 1`` pages however many points the found ones hold.

        Only two endings prove absence: a page that comes back empty, and a
        page that reports no next offset. Both mean the matched set is
        exhausted, so a VRID not seen in it genuinely has no points here. Any
        other early exit — the bound on pages that find nothing new, or a
        cursor that stops advancing — leaves the rest *unproven*, and unproven
        is kept: the sweeper can always reclaim a row later, but nothing can put
        one back.
        """
        remaining = {v for v in batch if v not in survivors}
        scroll_filter = None
        offset = None
        scanned = 0
        exhausted = False

        while remaining and scanned < PURGE_SCAN_MAX_POINTS:
            if scroll_filter is None:
                scroll_filter = await self.vector_db_service.filter_collection(
                    must={"orgId": org_id, "virtualRecordId": sorted(remaining)}
                )
                offset = None
            page = await self.vector_db_service.scroll(
                collection_name=collection_name,
                scroll_filter=scroll_filter,
                limit=PURGE_SCAN_PAGE_SIZE,
                offset=offset,
                with_payload=[VIRTUAL_RECORD_ID_FIELD],
            )
            points = list(getattr(page, "points", None) or [])
            if not points:
                exhausted = True
                break
            found = False
            for point in points:
                parsed = VectorChunkPayload.from_dict(point.payload or {})
                vrid = parsed.metadata.virtualRecordId
                if vrid and vrid in remaining:
                    remaining.discard(vrid)
                    survivors.add(vrid)
                    found = True
            next_offset = getattr(page, "next_offset", None)
            if next_offset is None:
                exhausted = True
                break
            if found:
                # Narrow to the unseen and start over: the found ones' other
                # points are what used to run this walk into its bound.
                scroll_filter = None
                continue
            scanned += len(points)
            if next_offset == offset:
                # The cursor is not advancing. That is a stalled walk, not a
                # finished one, so nothing below may be treated as absent.
                break
            offset = next_offset
        else:
            # Fell out of the condition: either every VRID is accounted for, or
            # the bound stopped us with some still outstanding.
            exhausted = not remaining

        if remaining and not exhausted:
            self.logger.warning(
                "Could not walk %s to the end for %d virtual record id(s); "
                "keeping their mapping rows",
                collection_name,
                len(remaining),
            )
            survivors.update(remaining)

    async def _strip_connector_from_shared_points(
        self,
        collections: Sequence[str],
        connector_id: str,
        dead_group_ids: set,
    ) -> tuple:
        """Remove a connector (and its dead groups) from points still carrying it.

        Returns ``(rewritten, orphans, complete)``; ``complete`` is False when a
        collection stopped with addressable points still carrying the connector.
        """
        rewritten = 0
        orphans = 0
        complete = True
        orphans_handled: set = set()

        for name in collections:
            c_rewritten, c_orphans, c_complete = await self._strip_in_collection(
                name, connector_id, dead_group_ids, orphans_handled
            )
            rewritten += c_rewritten
            orphans += c_orphans
            complete = complete and c_complete
        return rewritten, orphans, complete

    async def _strip_in_collection(
        self,
        collection_name: str,
        connector_id: str,
        dead_group_ids: set,
        orphans_handled: set,
    ) -> tuple:
        """One collection's share of :meth:`_strip_connector_from_shared_points`.

        Always re-reads the first page rather than advancing a cursor: each
        rewrite stops its points matching, so the next first page is the next
        batch. Paginating would be wrong on providers whose scroll offset is a
        position rather than a key, because mutating the matched set shifts
        every later page. Termination is guaranteed by stopping as soon as a
        page yields no virtual record we have not already handled — which is
        also what stops a point that fails to rewrite from looping forever.

        The page read here only nominates VRIDs; the arrays it carries are a
        snapshot taken outside the lock. Each batch re-reads them under the
        VRIDs' own locks before recomputing, because a concurrent writer — most
        often an ordinary ``sync_vector_membership`` from indexing — can land
        between the two. Serialised per ``(event loop, VRID)``: two writers on
        different loops still race, and the per-connector backfill is the repair
        path for that.
        """
        rewritten = 0
        orphans = 0
        handled: set = set()
        org_id = org_for_filter()

        while True:
            shared_filter = await self.vector_db_service.filter_collection(
                must={"orgId": org_id, CONNECTOR_IDS_FIELD: connector_id}
            )
            page = await self.vector_db_service.scroll(
                collection_name=collection_name,
                scroll_filter=shared_filter,
                limit=CONNECTOR_DELETE_SCROLL_PAGE_SIZE,
                # Only these fields are read below. Without the projection every
                # page also drags each chunk's full text across the wire.
                with_payload=[
                    VIRTUAL_RECORD_ID_FIELD,
                    CONNECTOR_IDS_FIELD,
                    RECORD_GROUP_IDS_FIELD,
                ],
            )
            points = list(getattr(page, "points", None) or [])
            if not points:
                return rewritten, orphans, True

            progressed = False
            untagged = 0
            candidates: List[str] = []

            for point in points:
                parsed = VectorChunkPayload.from_dict(point.payload or {})
                virtual_record_id = parsed.metadata.virtualRecordId
                if not virtual_record_id:
                    # Membership is written per VRID, so a point without one
                    # cannot be rewritten by any amount of retrying.
                    untagged += 1
                    continue
                if virtual_record_id in handled:
                    continue
                handled.add(virtual_record_id)
                progressed = True
                candidates.append(virtual_record_id)

            # This page only nominates. The arrays it carries were read outside
            # the lock, so each batch below re-reads them while holding it and
            # recomputes from that instead. Every VRID here loses the same ids,
            # so within a batch those whose arrays reduce to the same pair are
            # still written together.
            orphaned_ids: List[str] = []
            for start in range(0, len(candidates), MEMBERSHIP_WRITE_BATCH_SIZE):
                rewritten += await self._rewrite_membership_batch(
                    collection_name,
                    connector_id,
                    dead_group_ids,
                    candidates[start:start + MEMBERSHIP_WRITE_BATCH_SIZE],
                    orphaned_ids,
                )

            # Outside every lock, deliberately: this re-acquires the VRID's own
            # lock, and asyncio.Lock is not reentrant — calling it above would
            # wedge the batch until MEMBERSHIP_LOCK_TIMEOUT_SECONDS expires.
            for virtual_record_id in orphaned_ids:
                if virtual_record_id in orphans_handled:
                    continue
                orphans_handled.add(virtual_record_id)
                # Confirmed under the lock, not inferred from the filter: this
                # VRID's points name no owner but this connector. Deciding to
                # delete on the payload alone is exactly when to stop trusting
                # it and ask the graph instead.
                outcome = await self.rewrite_or_delete_vector_membership(
                    virtual_record_id
                )
                self.logger.warning(
                    "Virtual record %s still carried connector %s with no other "
                    "owner after the exclusive pass; graph-confirmed outcome: %s",
                    virtual_record_id,
                    connector_id,
                    outcome,
                )
                orphans += 1

            if untagged:
                self.logger.error(
                    "%d point(s) in %s carrying connector %s have no "
                    "virtualRecordId and cannot be rewritten",
                    untagged,
                    collection_name,
                    connector_id,
                )

            if not progressed:
                if untagged == len(points):
                    # Every point here is unaddressable. Reporting this
                    # incomplete would fail the event forever, since no retry
                    # can give these points a VRID — surface it and let the
                    # delete stand for everything that could be handled.
                    self.logger.error(
                        "Connector %s membership rewrite stopped in %s: %d "
                        "remaining point(s) have no virtualRecordId, so no retry "
                        "can clear them; they keep a stale connector id",
                        connector_id,
                        collection_name,
                        untagged,
                    )
                    return rewritten, orphans, True
                self.logger.error(
                    "Stopping connector %s membership rewrite in %s: a page of "
                    "points still carries the connector but yielded no new "
                    "virtual record id (rewrites may be failing silently)",
                    connector_id,
                    collection_name,
                )
                return rewritten, orphans, False

    async def _read_membership_in_collection(
        self,
        collection_name: str,
        virtual_record_ids: Sequence[str],
    ) -> tuple:
        """Current membership arrays for these VRIDs, as this collection holds them.

        Returns ``({vrid: (connectorIds, recordGroupIds)}, unproven)``. A VRID
        missing from the mapping and *not* in ``unproven`` genuinely has no
        points here; one in ``unproven`` is simply unknown, and must not be
        written or deleted on the strength of that.

        Only meaningful under the VRIDs' locks. Read outside them it is the same
        stale snapshot the enumerating scroll already took, which is the bug
        this exists to close.

        Unions every point of a VRID seen rather than trusting the first. Points
        of one VRID can legitimately disagree — OpenSearch's ``conflicts=proceed``
        skips a version conflict silently, leaving some chunks on the old array —
        and picking one arbitrarily can drop a live connector. A union can only
        keep an id too long, which that connector's own purge or the backfill
        repairs; dropping one is silent and permanent.
        """
        wanted = {v for v in virtual_record_ids if v}
        if not wanted:
            return {}, set()

        connectors: Dict[str, Dict[str, None]] = {}
        groups: Dict[str, Dict[str, None]] = {}
        unseen = set(wanted)
        offset = None
        scanned = 0
        exhausted = False
        org_id = org_for_filter()

        try:
            filt = await self.vector_db_service.filter_collection(
                must={"orgId": org_id, "virtualRecordId": sorted(wanted)}
            )
            while unseen and scanned < MEMBERSHIP_REREAD_MAX_POINTS:
                page = await self.vector_db_service.scroll(
                    collection_name=collection_name,
                    scroll_filter=filt,
                    limit=PURGE_SCAN_PAGE_SIZE,
                    offset=offset,
                    with_payload=[
                        VIRTUAL_RECORD_ID_FIELD,
                        CONNECTOR_IDS_FIELD,
                        RECORD_GROUP_IDS_FIELD,
                    ],
                )
                points = list(getattr(page, "points", None) or [])
                if not points:
                    exhausted = True
                    break
                for point in points:
                    parsed = VectorChunkPayload.from_dict(point.payload or {})
                    vrid = parsed.metadata.virtualRecordId
                    if not vrid or vrid not in wanted:
                        continue
                    unseen.discard(vrid)
                    # setdefault before update: a VRID whose points carry no
                    # connectorIds at all must still register as *present*, or it
                    # reads as "points vanished" when it is really an empty array
                    # for the graph to arbitrate.
                    connectors.setdefault(vrid, {}).update(
                        dict.fromkeys(parsed.connectorIds)
                    )
                    groups.setdefault(vrid, {}).update(
                        dict.fromkeys(parsed.recordGroupIds)
                    )
                scanned += len(points)
                next_offset = getattr(page, "next_offset", None)
                if next_offset is None:
                    exhausted = True
                    break
                if next_offset == offset:
                    # Not advancing is a stalled walk, not a finished one.
                    break
                offset = next_offset
        except Exception as e:
            # Redis refuses offsets past its result ceiling by raising, and a
            # disconnect looks the same. Either way nothing here is proven.
            self.logger.error(
                "Could not re-read membership for %d virtual record id(s) in "
                "%s: %s",
                len(wanted),
                collection_name,
                error_text(e),
            )
            return {}, set(wanted)

        current = {
            vrid: (list(connectors[vrid]), list(groups.get(vrid, {})))
            for vrid in connectors
        }
        return current, (set() if exhausted else set(unseen))

    async def _rewrite_membership_batch(
        self,
        collection_name: str,
        connector_id: str,
        dead_group_ids: set,
        batch: Sequence[str],
        orphaned_ids: List[str],
    ) -> int:
        """Lock a batch of VRIDs, re-read their arrays, recompute, write.

        Returns how many were rewritten. VRIDs that reduce to no owner are
        appended to *orphaned_ids* rather than resolved here: resolving one
        re-takes the very lock this still holds, and the lock is not reentrant.

        The re-read is the whole point. The enumerating scroll ran outside the
        lock, so by now another writer sharing one of these VRIDs may have
        rewritten it — and recomputing from that page's snapshot is exactly what
        puts a deleted connector's id back, or drops a live one.
        """
        rewritten = 0
        async with vrid_write_locks(batch) as locked_ids:
            current, unproven = await self._read_membership_in_collection(
                collection_name, locked_ids
            )

            by_remaining: Dict[tuple, List[str]] = {}
            for virtual_record_id in locked_ids:
                if virtual_record_id in unproven:
                    continue
                found = current.get(virtual_record_id)
                if found is None:
                    # Proven absent: the points went away under us — another
                    # connector's exclusive delete, or a re-index. Nothing to
                    # rewrite, and nothing that makes this an orphan.
                    continue
                connector_ids, record_group_ids = found

                remaining_connectors = tuple(
                    cid for cid in connector_ids if cid != connector_id
                )
                if not remaining_connectors:
                    orphaned_ids.append(virtual_record_id)
                    continue
                remaining_groups = (
                    tuple(
                        gid
                        for gid in record_group_ids
                        if gid not in dead_group_ids
                    )
                    if dead_group_ids
                    else None
                )
                by_remaining.setdefault(
                    (remaining_connectors, remaining_groups), []
                ).append(virtual_record_id)

            for (
                remaining_connectors,
                remaining_groups,
            ), virtual_record_ids in by_remaining.items():
                await write_membership_batch_locked(
                    self.vector_db_service,
                    collection_name,
                    virtual_record_ids,
                    list(remaining_connectors),
                    None if remaining_groups is None else list(remaining_groups),
                    self.logger,
                )
                rewritten += len(virtual_record_ids)

        if unproven:
            self.logger.warning(
                "Could not confirm current membership for %d virtual record "
                "id(s) in %s; leaving them rather than writing from a read that "
                "proved nothing",
                len(unproven),
                collection_name,
            )
        return rewritten

    async def purge_connector_by_virtual_record_ids(
        self, ctx: DeleteContext, virtual_record_ids: List[str] | None = None
    ) -> Dict[str, Any]:
        """Remove a connector's vector data from an explicit list of VRIDs.

        The fallback path, for connectors whose points predate the membership
        arrays — a graph lookup per VRID is the only way to reach a point that
        carries no ``connectorIds`` to find itself by. :meth:`purge_connector`
        is the normal path and needs no list.

        ``DROP_COLLECTION`` reaches here only when the registry has *proven*
        ``ctx.is_last_writer_to_collection`` — it downgrades an unproven drop
        to a filtered delete rather than trusting the strategy — so nothing
        can still be sharing a point through deduplication. Not reachable
        under ``SingleCollectionStrategy``.

        ``FILTERED_DELETE`` is different: this connector's collection can
        still hold points deduplicated with a still-live connector (same
        ``virtualRecordId`` shared via the dedup matrix). A raw filter-delete
        on ``connectorIds`` would remove those shared points too, so this
        always routes through :meth:`bulk_delete_embeddings`, which rewrites
        membership instead of deleting when a VRID is still referenced
        elsewhere. When the producer sent no VRID list — an older publisher, or
        a genuinely enumeration-free purge — the ids are recovered by scanning
        the target collections rather than falling back to the unsafe raw
        filter, which is the one path that could take a live connector's shared
        points with it.
        """
        scope = await self.collection_registry.resolve_delete_scope(ctx)
        if scope.action == DeleteAction.DROP_COLLECTION:
            # The mapping rows outlive the points they describe, so a drop that
            # skipped them would leave every VRID looking like an orphan to the
            # sweeper for as long as the rows survive. Recover them *before* the
            # collections go: afterwards there is nothing left to enumerate, and
            # a legacy `bulkDeleteRecords` without `virtualRecordIds` arrives
            # here as an empty list. A drop scope carries no filter, so scan
            # under the membership predicate — the same one the registry
            # supplies when it downgrades a drop.
            if not virtual_record_ids:
                scan = await self._scan_virtual_record_ids(
                    DeleteScope(
                        action=scope.action,
                        collection_names=scope.collection_names,
                        filter_field=CONNECTOR_IDS_FIELD,
                        filter_values=(
                            [ctx.connector_id] if ctx.connector_id else None
                        ),
                    )
                )
                virtual_record_ids = scan.ids
                if not scan.complete:
                    # The drop still goes ahead: refusing it would leave the
                    # whole collection behind, and the cap is reached exactly
                    # on the large collections a drop exists to handle. The
                    # rows this misses are not stranded — the orphan sweeper
                    # walks virtualRecordToDocIdMapping itself, so it reaches
                    # them without needing the dropped collection. Say so,
                    # because the reclaim is then deferred rather than done.
                    self.logger.warning(
                        "Scan of %s hit its bound before enumerating every "
                        "virtual record id for connector %s; dropping anyway and "
                        "leaving %d mapping row(s) beyond that point for the "
                        "orphan sweeper to reclaim",
                        scope.collection_names,
                        ctx.connector_id,
                        len(virtual_record_ids),
                    )
            for name in scope.collection_names:
                await self.collection_registry.delete_collection(name)
            await self._forget_virtual_record_mappings(virtual_record_ids or [], org_id=ctx.org_id)
            self.logger.info(
                "Purged connector %s by dropping collection(s): %s",
                ctx.connector_id,
                scope.collection_names,
            )
            return {"action": "drop_collection", "collections": scope.collection_names}

        if not virtual_record_ids:
            virtual_record_ids = (await self._scan_virtual_record_ids(scope)).ids
            if virtual_record_ids:
                self.logger.info(
                    "Recovered %d virtual record id(s) for connector %s by scanning "
                    "%s; the producer sent none",
                    len(virtual_record_ids),
                    ctx.connector_id,
                    scope.collection_names,
                )

        if not virtual_record_ids:
            self.logger.info(
                "Nothing to purge for connector %s: no virtual record ids supplied "
                "and none found in %s",
                ctx.connector_id,
                scope.collection_names,
            )
            return {"action": "noop", "collections": scope.collection_names}

        result = await self.bulk_delete_embeddings(virtual_record_ids, org_id=ctx.org_id or None)
        # The scope names the connector's *own* collection(s); the delete itself
        # is keyed on virtualRecordId across every managed one, because a VRID
        # whose last record just went away must not be left behind in a
        # collection some earlier deduplication put it in. Reporting both makes
        # that difference visible rather than surprising.
        self.logger.info(
            "Purged connector %s (scope collection(s): %s) via membership-aware "
            "bulk delete: %s",
            ctx.connector_id,
            scope.collection_names,
            result,
        )
        return {
            "action": "filtered_delete",
            "scope_collections": list(scope.collection_names),
            **result,
        }

    async def _scan_virtual_record_ids(self, scope) -> ScanResult:
        """Recover the VRIDs a delete scope covers by scrolling its collections.

        Bounded by ``PURGE_SCAN_MAX_POINTS``: a purge that would need more than
        that returns what it found and the orphan sweeper finishes the rest,
        which is slower but never deletes a live connector's shared points.
        """
        if not scope.filter_field or not scope.filter_values:
            # Scanning with no predicate would enumerate every point in the
            # collection, i.e. every connector's data. Refuse rather than guess.
            self.logger.error("Delete scope resolved no filter; refusing to scan")
            return ScanResult([], False)

        found: List[str] = []
        seen: set = set()
        complete = True
        org_id = org_for_filter()
        for name in scope.collection_names:
            try:
                filter_dict = await self.vector_db_service.filter_collection(
                    must={"orgId": org_id, scope.filter_field: scope.filter_values}
                )
                offset = None
                scanned = 0
                while scanned < PURGE_SCAN_MAX_POINTS:
                    page = await self.vector_db_service.scroll(
                        collection_name=name,
                        scroll_filter=filter_dict,
                        limit=PURGE_SCAN_PAGE_SIZE,
                        offset=offset,
                    )
                    points = list(getattr(page, "points", None) or [])
                    if not points:
                        break
                    for point in points:
                        metadata = (point.payload or {}).get("metadata") or {}
                        vrid = metadata.get("virtualRecordId")
                        if vrid and vrid not in seen:
                            seen.add(vrid)
                            found.append(vrid)
                    scanned += len(points)
                    next_offset = getattr(page, "next_offset", None)
                    # A cursor that does not advance would re-read the same page
                    # forever; the point cap alone cannot stop that, because an
                    # empty or repeated page never increments `scanned`.
                    if next_offset is None or next_offset == offset:
                        break
                    offset = next_offset
                else:
                    # Loop ended on the cap rather than exhausting the cursor.
                    complete = False
            except Exception as e:
                complete = False
                self.logger.error(
                    "Could not scan %s for connector virtual record ids: %s", name, error_text(e)
                )
        return ScanResult(found, complete)

    async def _forget_virtual_record_mappings(
        self, virtual_record_ids: List[str], *, org_id: str | None = None
    ) -> List[str]:
        """Let go of virtual records whose points are gone: stored content and stage states first, mapping row last.

        Returns the ids not fully released. Their mapping rows stay, so the
        orphan sweeper finds them and tries again.

        Each one is released under its guard (taken here unless the caller holds
        it): one that another task holds, or whose organisation is not known to
        guard it under, is not released.
        """
        if not virtual_record_ids:
            return []
        by_org, unknown = await self._guard_orgs(virtual_record_ids, org_id)
        if unknown:
            self.logger.warning(
                "Kept %d virtual record(s) whose organisation is not known, so they cannot be guarded: %s",
                len(unknown),
                unknown[:20],
            )
        failed: list[str] = list(unknown)
        owner = f"forget:{uuid4().hex[:8]}"
        for guard_org, ids in by_org.items():
            async with guard_virtual_records(owner, guard_org, ids) as guard:
                failed.extend(guard.busy)
                held = await guard.confirm() if guard.held else []
                failed.extend(v for v in ids if v not in guard.busy and v not in held)
                if held:
                    failed.extend(await self._forget_guarded(held, org_id=org_id))
        return failed

    async def _guard_orgs(
        self, virtual_record_ids: Sequence[str], org_id: str | None
    ) -> tuple[dict[str, list[str]], list[str]]:
        """The organisation each virtual record is guarded under: the given one, else the bound one, else the one its mapping
        row or stage states name. Returns those by organisation, and the ids with none."""
        ids = list(dict.fromkeys(v for v in virtual_record_ids if v))
        org = org_id
        if not org:
            try:
                org = org_for_filter()
            except OrgRequired:
                org = None
        if org:
            return {org: ids}, []
        by_org: dict[str, list[str]] = {}
        unknown: list[str] = []
        for vrid in ids:
            row = await self.graph_provider.get_document(
                vrid, CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value, raise_on_error=True
            )
            owner = await self._mapping_owner(vrid, row)
            if owner:
                by_org.setdefault(owner, []).append(vrid)
            else:
                unknown.append(vrid)
        return by_org, unknown

    async def _forget_guarded(
        self, virtual_record_ids: list[str], *, org_id: str | None = None
    ) -> list[str]:
        if org_id:
            # One mapping row serves every org that holds the VRID (legacy shared VRIDs): while another org still has points on it,
            # the row and the stored content stay. They are that org's only handle on them.
            collections = await self.collection_locator.all_collections(fresh=True, strict=True)
            virtual_record_ids = [
                v for v in virtual_record_ids
                if not await _other_orgs_hold_points(self.vector_db_service, collections, v, org_id)
            ]
            if not virtual_record_ids:
                return []
        if self.stored_content is None:
            self.logger.error(
                "No stored-content cleanup is configured; %d virtual record(s) keep their mapping rows for the orphan sweeper",
                len(virtual_record_ids),
            )
            return list(virtual_record_ids)
        try:
            failed = await bounded(self.stored_content.release_virtual_records(
                virtual_record_ids, org_id=org_id or None
            ))
        except TimeoutError:
            failed = list(virtual_record_ids)
        if failed:
            self.logger.warning(
                "Stored content of %d virtual record(s) is still in storage; "
                "the orphan sweeper will retry: %s",
                len(failed),
                failed[:20],
            )
        return failed

    async def purge_stored_documents(self, org_id: str, document_ids: List[str]) -> List[str]:
        """Remove deleted records' own storage documents (their original uploads).

        Returns the ids still in storage, so the caller can retry.
        """
        if not document_ids:
            return []
        if self.stored_content is None:
            self.logger.error(
                "No storage cleanup is configured; %d uploaded file(s) stay in storage",
                len(document_ids),
            )
            return list(document_ids)
        return await self.stored_content.purge_documents(org_id, document_ids)

    async def bulk_delete_embeddings(
        self,
        virtual_record_ids: List[str],
        org_id: str | None = None,
        *,
        keep_mapping: bool = False,
    ) -> Dict[str, Any]:
        """
        Bulk delete embeddings for multiple records in a single operation.
        Uses filter-based deletion for efficiency.

        This is used when deleting a connector instance and all its records.

        Args:
            virtual_record_ids: List of virtual record IDs to delete embeddings for
            keep_mapping: Delete the points only. The virtualRecordToDocIdMapping
                row, and the stored content it leads to, stay for the purge. A
                soft delete passes this: its records, files and storage documents
                are kept until then.

        Returns:
            Dict with deletion statistics:
                - virtual_record_ids_processed: Number of virtual record IDs eligible for deletion
                - success: Boolean indicating success

        Raises:
            EmbeddingDeletionError: If there's an error during the deletion process
            VirtualRecordBusy: The one virtual record of a single-record delete
                stayed guarded by another task past the wait (nothing was deleted).
        """
        from app.modules.transformers.vectorstore import VirtualRecordBusy

        try:
            if not virtual_record_ids:
                self.logger.info("No virtual record IDs provided for bulk deletion")
                return {"virtual_record_ids_processed": 0, "success": True}

            # Normalize IDs: remove empty values and deduplicate while preserving order
            normalized_virtual_record_ids = list(
                dict.fromkeys(
                    virtual_record_id.strip()
                    for virtual_record_id in virtual_record_ids
                    if isinstance(virtual_record_id, str) and virtual_record_id.strip()
                )
            )

            if not normalized_virtual_record_ids:
                self.logger.info("No valid virtual record IDs provided for bulk deletion")
                return {"virtual_record_ids_processed": 0, "success": True}

            self.logger.info(
                f"Starting bulk deletion candidate evaluation for {len(normalized_virtual_record_ids)} virtual record IDs"
            )

            # Never "every org": a missing org fails here, before the per-batch handler that logs and continues.
            org_id = org_for_filter(org_id, match_bound=True)

            # Each virtual record is decided and deleted under its guard: a duplicate
            # attaching to it is then either seen as a holder or comes after the delete
            # (and finds no points). Taken a chunk at a time, without waiting for a busy
            # one; those are retried alone once nothing else is held, all within one
            # record lease wait, so many busy ones cannot stall the handler.
            outcome = _BulkDeleteOutcome()
            owner = f"delete:{uuid4().hex[:8]}"
            busy: list[str] = []
            for start in range(0, len(normalized_virtual_record_ids), GUARD_CHUNK_SIZE):
                chunk = normalized_virtual_record_ids[start:start + GUARD_CHUNK_SIZE]
                async with guard_virtual_records(owner, org_id, chunk) as guard:
                    busy.extend(guard.busy)
                    if guard.held:
                        await self._delete_guarded_chunk(
                            guard.held, org_id, guard.confirm, outcome, keep_mapping=keep_mapping
                        )
            loop = asyncio.get_running_loop()
            retry_deadline = loop.time() + messaging_env.record_lease_wait_seconds
            for virtual_record_id in busy:
                try:
                    wait_s = max(0.0, retry_deadline - loop.time())
                    async with guard_virtual_record(owner, org_id, virtual_record_id, wait_s=wait_s) as handle:
                        await self._delete_guarded_chunk(
                            [virtual_record_id], org_id, _single_confirm(virtual_record_id, handle), outcome,
                            keep_mapping=keep_mapping,
                        )
                except VirtualRecordBusy:
                    if len(normalized_virtual_record_ids) == 1:
                        raise
                    # Its mapping row stays, so the orphan sweep deletes it later.
                    outcome.busy.append(virtual_record_id)

            if outcome.busy:
                self.logger.info(
                    "Left %d virtual record(s) another task holds for the orphan sweep: %s",
                    len(outcome.busy),
                    outcome.busy[:20],
                )
            if outcome.skipped:
                self.logger.info(
                    f"Skipped {len(outcome.skipped)} virtual record IDs during bulk deletion safety checks"
                )
            if outcome.refused:
                return {
                    "virtual_record_ids_deleted": len(outcome.deleted),
                    "virtual_record_ids_rewritten": len(outcome.rewritten),
                    "virtual_record_ids_processed": len(outcome.deleted) + len(outcome.rewritten),
                    "success": False,
                }

            self.logger.info(
                f"Bulk deletion complete: embeddings deleted for {len(outcome.deleted)} virtual record IDs"
            )

            return {
                "virtual_record_ids_deleted": len(outcome.deleted),
                "virtual_record_ids_rewritten": len(outcome.rewritten),
                "virtual_record_ids_processed": len(outcome.deleted) + len(outcome.rewritten),
                "stored_content_pending": len(outcome.storage_pending),
                "success": True
            }

        except VirtualRecordBusy:
            raise
        except Exception as e:
            self.logger.error(f"Failed to bulk delete embeddings: {error_text(e)}")
            raise EmbeddingDeletionError(
                f"Bulk embedding deletion failed: {str(e)}",
                record_id="bulk_delete",
                details={"error": str(e), "count": len(virtual_record_ids) if virtual_record_ids else 0}
            )

    async def _delete_guarded_chunk(
        self,
        virtual_record_ids: list[str],
        org_id: str,
        confirm: Callable[[], Awaitable[list[str]]],
        outcome: "_BulkDeleteOutcome",
        *,
        keep_mapping: bool,
    ) -> None:
        """Delete the points (and, unless ``keep_mapping``, release the mapping) of the virtual records no record of the org
        holds, all under their guards. ``confirm`` gives the ones whose guard is still this task's, right before each delete."""
        safe_virtual_record_ids: list[str] = []
        for virtual_record_id in virtual_record_ids:
            try:
                # Raising: the handler below skips the id "to avoid
                # accidental data loss" and could not fire, because the
                # provider swallowed the failure and answered [] -- which
                # this loop reads as unreferenced and queues for deletion.
                remaining_keys = await own_record_keys(self.graph_provider, virtual_record_id, org_id)
                if remaining_keys:
                    # rewrite_or_delete, not sync: a VRID that survives in
                    # another connector has still *left* the collections
                    # whose records just went away. sync_vector_membership
                    # only re-stamps where records remain, so under a
                    # multi-collection strategy the deleted connector's own
                    # collection would keep points nothing references.
                    # The explicit org is the authority here: an event with none bound still rewrites for it.
                    with for_org(org_id, job="bulk-delete-embeddings"):
                        await self.rewrite_or_delete_vector_membership(virtual_record_id)
                    outcome.rewritten.append(virtual_record_id)
                    self.logger.debug(
                        f"Rewrote vector membership for virtual_record_id {virtual_record_id} "
                        f"(still referenced by records: {remaining_keys})"
                    )
                    continue

                safe_virtual_record_ids.append(virtual_record_id)
            except Exception as e:
                outcome.skipped.append(virtual_record_id)
                self.logger.error(
                    f"Failed to validate virtual_record_id {virtual_record_id} before bulk deletion: {error_text(e)}. "
                    f"Skipping this ID to avoid accidental data loss."
                )

        if not safe_virtual_record_ids:
            self.logger.debug(
                "No virtual record IDs are eligible for bulk deletion after safety checks"
            )
            return

        # Confirming pass: "no records remain" can be a stale read on a lagging
        # follower, and deleting points is irreversible. Re-checking the whole
        # candidate set once amortises the cost over the batch instead of
        # paying a delay per VRID.
        # One pause for the whole batch, not per VRID: a large batch already
        # takes time between its two reads, but a single-VRID delete would
        # otherwise re-read milliseconds later and confirm nothing.
        await asyncio.sleep(EMPTY_CONFIRM_DELAY_SECONDS)

        confirmed_virtual_record_ids: list[str] = []
        for virtual_record_id in safe_virtual_record_ids:
            try:
                if await own_record_keys(self.graph_provider, virtual_record_id, org_id):
                    self.logger.warning(
                        f"Virtual record {virtual_record_id} gained records on "
                        f"re-check — rewriting membership instead of deleting"
                    )
                    with for_org(org_id, job="bulk-delete-embeddings"):
                        await self.rewrite_or_delete_vector_membership(virtual_record_id)
                    outcome.rewritten.append(virtual_record_id)
                    continue
                confirmed_virtual_record_ids.append(virtual_record_id)
            except Exception as e:
                outcome.skipped.append(virtual_record_id)
                self.logger.error(
                    f"Failed to confirm virtual_record_id {virtual_record_id} "
                    f"before deletion: {error_text(e)}. Skipping to avoid data loss."
                )

        safe_virtual_record_ids = confirmed_virtual_record_ids
        if not safe_virtual_record_ids:
            self.logger.debug(
                "No virtual record IDs survived the deletion confirmation pass"
            )
            return

        self.logger.debug(
            f"Proceeding with bulk deletion for {len(safe_virtual_record_ids)} safe virtual record IDs"
        )

        # Every VRID reaching this point is provably referenced by no graph
        # record, so there is nothing left to resolve a collection from —
        # and nothing that could still want the points. Deleting across
        # every managed collection is therefore the correct scope; a VRID
        # still shared with a live record took the rewrite branch above.
        # strict: an enumeration that *failed* and a deployment that
        # genuinely holds nothing both arrive here as an empty list, and the
        # two want opposite outcomes — retry versus ack. strict raises on the
        # first, so only the second reaches the check below.
        collection_names = await self.collection_locator.all_collections(
            fresh=True, strict=True
        )

        if not collection_names:
            # Nothing to delete from, so nothing was deleted. Falling
            # through would drop the mapping rows below — and those are the
            # only handle the orphan sweeper has on these points. Stop
            # instead, and let a later run (or the sweeper) do it properly.
            self.logger.error(
                "Refusing to purge %d virtual record id(s): no managed "
                "collections resolved, so the points would be orphaned with "
                "their mapping rows removed",
                len(safe_virtual_record_ids),
            )
            outcome.refused.extend(safe_virtual_record_ids)
            return

        if BULK_DELETE_TEST_DELAY_SECONDS > 0:
            await asyncio.sleep(BULK_DELETE_TEST_DELAY_SECONDS)

        # Only VRIDs whose points were actually removed may have their
        # mapping forgotten; a failed batch keeps its rows so the orphan
        # sweeper can still find what it left behind.
        deleted_virtual_record_ids: list[str] = []

        # Process in batches to avoid filter size limits
        for i in range(0, len(safe_virtual_record_ids), QDRANT_BULK_DELETE_BATCH_SIZE):
            batch_num = i // QDRANT_BULK_DELETE_BATCH_SIZE + 1
            try:
                # A guard that lapsed since the reads above may have let a duplicate attach: that one is not deleted.
                still_held = set(await confirm())
                batch = [
                    v for v in safe_virtual_record_ids[i:i + QDRANT_BULK_DELETE_BATCH_SIZE] if v in still_held
                ]
                if not batch:
                    continue
                filter_dict = await self.vector_db_service.filter_collection(
                    must={"orgId": org_id, "virtualRecordId": batch}
                )

                for collection_name in collection_names:
                    await bounded(self.vector_db_service.delete_points(
                        collection_name=collection_name,
                        filter=filter_dict,
                    ))
                deleted_virtual_record_ids.extend(batch)
                self.logger.debug(f"Deleted embeddings for batch {batch_num}")

            except Exception as e:
                self.logger.error(f"Failed to delete embeddings for batch {batch_num}: {error_text(e)}")
                # Continue with next batch even if one fails
                continue

        # Mapping last: it is how an orphaned point set (and its stored
        # content) is found again, so it must outlive the deletes it describes.
        # A soft delete keeps both until the purge.
        if not keep_mapping and deleted_virtual_record_ids:
            outcome.storage_pending.extend(await self._forget_virtual_record_mappings(
                deleted_virtual_record_ids, org_id=org_id
            ))
        outcome.deleted.extend(deleted_virtual_record_ids)

    def _process_metadata(self, meta: Dict[str, Any]) -> Dict[str, Any]:
        """
        Process and enhance document metadata.

        Args:
            metadata: Original metadata dictionary

        Returns:
            Dict[str, Any]: Enhanced metadata

        Raises:
            MetadataProcessingError: If there's an error processing the metadata
        """
        try:
            block_type = meta.get("blockType", "text")
            virtual_record_id = meta.get("virtualRecordId", "")
            record_name = meta.get("recordName", "")
            if isinstance(block_type, list):
                block_type = block_type[0]

            enhanced_metadata = {
                "orgId": meta.get("orgId", ""),
                "virtualRecordId": virtual_record_id,
                "recordName": record_name,
                "recordType": meta.get("recordType", ""),
                "recordVersion": meta.get("version", ""),
                "origin": meta.get("origin", ""),
                "connector": meta.get("connectorName", ""),
                "blockNum": meta.get("blockNum", [0]),
                "blockText": meta.get("blockText", ""),
                "blockType": str(block_type),
                "departments": meta.get("departments", ""),
                "topics": meta.get("topics", ""),
                "categories": meta.get("categories", ""),
                "subcategoryLevel1": meta.get("subcategoryLevel1", ""),
                "subcategoryLevel2": meta.get("subcategoryLevel2", ""),
                "subcategoryLevel3": meta.get("subcategoryLevel3", ""),
                "languages": meta.get("languages", ""),
                "extension": meta.get("extension", ""),
                "mimeType": meta.get("mimeType", ""),
            }

            if meta.get("bounding_box"):
                enhanced_metadata["bounding_box"] = meta.get("bounding_box")
            if meta.get("sheetName"):
                enhanced_metadata["sheetName"] = meta.get("sheetName")
            if meta.get("sheetNum"):
                enhanced_metadata["sheetNum"] = meta.get("sheetNum")
            if meta.get("pageNum"):
                enhanced_metadata["pageNum"] = meta.get("pageNum")

            return enhanced_metadata

        except MetadataProcessingError:
            raise
        except Exception as e:
            raise MetadataProcessingError(
                f"Unexpected error processing metadata: {str(e)}",
                details={"error_type": type(e).__name__},
            )
