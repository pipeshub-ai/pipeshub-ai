"""The janitor task that deletes vector points whose virtual record nothing names any more.

An indexing run that outlives its record's delete can write points after ``deleteRecord`` looked, and then die before its
own clean-up. Its retry finds the record gone and drops the event. The orphan sweeps start from mapping rows and points
repair from live records, so nothing reaches those points. This task walks the points themselves, per org, a page at a
time, and takes a virtual record only when no record (live, in the trash, or swapping onto it) holds it and no mapping
row names it; a mapping row is the mapping sweep's, which also removes the stored content behind it.

Age guard: points carry no write time, so a virtual record is first noted as a suspect and only deleted when a later
page, at least ``ORPHAN_POINTS_MIN_AGE_SECONDS`` (default a day) after it was first noted, still finds it orphaned. A
run that is still writing has a record holding its virtual record, so it is never a suspect at all. The suspect map is
capped, and the cap keeps the oldest entries: those are the ones about to be due, so a walk with more orphans than the
cap still deletes the cap's worth each time.

Empty graph guard: an org whose graph holds no record at all (a graph restored from an old backup, pointed at the wrong
database, or not yet moved) would make every point a suspect, so nothing is deleted for it; the run logs it.

Each virtual record is read again right before its points are deleted. What remains is the gap between that read and
the delete: a record that takes the same virtual record inside it (a duplicate upload, a restore) loses its points to
this run, and points repair writes them again.
"""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import for_org
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.janitor.settings import env_seconds
from app.services.janitor.task import BatchResult
from app.services.vector_db.collections import CollectionType
from app.services.vector_db.const.const import VIRTUAL_RECORD_ID_FIELD

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.janitor.task import JanitorContext
    from app.services.vector_db.interface.vector_db import IVectorDBService

PAGE_SIZE = 1000
DEFAULT_MIN_AGE_SECONDS = 24 * 3600
MAX_SUSPECTS = 5000
# A suspect not seen again for this long had its points removed some other way.
SUSPECT_FORGET_MS = 7 * 24 * 3600 * 1000


async def _resolved(value: Any) -> Any:  # noqa: ANN401
    """A container Resource hands back an awaitable until it is first initialised."""
    return await value if inspect.isawaitable(value) else value


async def _org_ids(graph: IGraphDBProvider) -> list[str]:
    """Every org, inactive ones included, in a stable order. A failed read raises: an empty answer would look finished."""
    orgs = await graph.get_all_orgs(active=False, raise_on_error=True)
    return sorted({str(o.get("_key") or o.get("id")) for o in orgs if o.get("_key") or o.get("id")})


def _vrid_of(point: Any) -> str | None:  # noqa: ANN401
    vrid = ((getattr(point, "payload", None) or {}).get("metadata") or {}).get("virtualRecordId")
    return vrid if isinstance(vrid, str) and vrid else None


class OrphanVectorPoints:
    name = "orphanVectorPoints"
    interval_seconds = 24 * 3600.0
    leased = True
    default_enabled = True
    default_dry_run = True
    setting_keys: tuple[str, ...] = ()

    def __init__(self, *, page_size: int = PAGE_SIZE) -> None:
        self.page_size = page_size
        override = env_seconds("ORPHAN_POINTS_MIN_AGE_SECONDS")
        self.min_age_ms = int((DEFAULT_MIN_AGE_SECONDS if override is None else override) * 1000)

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        """One page of one records collection for one org; the cursor is ``{org, collection, offset, suspects}``.

        Each org is walked only in the collections that can hold its points (``collections_by_org``): every records
        collection where orgs share them, only its own where each org has collections of its own."""
        graph = ctx.graph_provider
        if graph is None:
            raise RuntimeError("the graph provider is not ready")
        registry = await _resolved(ctx.app_container.collection_registry())
        vector_db = await _resolved(ctx.app_container.vector_db_service())
        managed = await registry.list_managed_collections(fresh=True, strict=True)
        by_org = registry.strategy.collections_by_org(await _org_ids(graph), CollectionType.RECORDS, managed)
        plan = {org: sorted(set(names)) for org, names in by_org.items() if names}
        cursor = ctx.cursor
        suspects = {
            k: v for k, v in (cursor.get("suspects") or {}).items()
            if isinstance(v, (int, float)) and ctx.now_ms - v < SUSPECT_FORGET_MS
        }
        org, collection = self._position(cursor, plan)
        if org is None or collection is None:
            return BatchResult(cursor={"suspects": suspects}, more=False)
        same = org == cursor.get("org") and collection == cursor.get("collection")
        offset = cursor.get("offset") if same and isinstance(cursor.get("offset"), str) else None
        with for_org(org, job=f"janitor.{self.name}"):
            result, next_offset = await self._sweep_page(ctx, graph, vector_db, plan[org], org, collection, offset, suspects)
        if next_offset is not None:
            position: dict[str, Any] = {"org": org, "collection": collection, "offset": next_offset}
        else:
            later = [c for c in plan[org] if c > collection]
            later_orgs = [o for o in sorted(plan) if o > org]
            if later:
                position = {"org": org, "collection": later[0]}
            elif later_orgs:
                position = {"org": later_orgs[0], "collection": plan[later_orgs[0]][0]}
            else:
                position = {}
        if len(suspects) > MAX_SUSPECTS:
            # The oldest stay: a newer one evicting them would keep every suspect from ever coming due.
            suspects = dict(sorted(suspects.items(), key=lambda kv: kv[1])[:MAX_SUSPECTS])
        result.cursor = {**position, "suspects": suspects}
        result.more = bool(position)
        return result

    @staticmethod
    def _position(cursor: dict[str, Any], plan: dict[str, list[str]]) -> tuple[str | None, str | None]:
        """Where the walk is: the cursor's org and collection, or the next one after them that still exists."""
        orgs = sorted(plan)
        if not orgs:
            return None, None
        org, collection = cursor.get("org"), cursor.get("collection")
        if not isinstance(org, str):
            return orgs[0], plan[orgs[0]][0]
        if org not in plan:
            later = [o for o in orgs if o > org]
            return (later[0], plan[later[0]][0]) if later else (None, None)
        collections = plan[org]
        if not isinstance(collection, str):
            return org, collections[0]
        if collection in collections:
            return org, collection
        later_c = [c for c in collections if c > collection]
        if later_c:
            return org, later_c[0]
        later = [o for o in orgs if o > org]
        return (later[0], plan[later[0]][0]) if later else (None, None)

    async def _orphans(self, graph: IGraphDBProvider, vrids: list[str]) -> set[str]:
        """Of ``vrids``, those no record holds (live, trashed or pending) and no mapping row names. Raises on a failed read."""
        held = await graph.get_virtual_record_ids_in_use(vrids)
        rest = [v for v in vrids if v not in held]
        if rest:
            held |= await graph.get_virtual_record_ids_in_use(rest, visibility=RecordVisibility.DELETED)
        orphans: set[str] = set()
        for vrid in (v for v in vrids if v not in held):
            row = await graph.get_document(vrid, CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value, raise_on_error=True)
            if not row:
                orphans.add(vrid)
        return orphans

    @staticmethod
    async def _org_has_records(graph: IGraphDBProvider, org: str) -> bool:
        """Whether the org has any record (live or trashed). A failed read raises."""
        rows = await graph.get_documents_paginated(
            CollectionNames.RECORDS.value, limit=1, filters={"orgId": org}, return_fields=["_key"], raise_on_error=True,
        )
        return bool(rows)

    async def _sweep_page(
        self,
        ctx: JanitorContext,
        graph: IGraphDBProvider,
        vector_db: IVectorDBService,
        collections: list[str],
        org: str,
        collection: str,
        offset: str | None,
        suspects: dict[str, float],
    ) -> tuple[BatchResult, str | None]:
        page = await vector_db.scroll(
            collection_name=collection,
            scroll_filter=await vector_db.filter_collection(must={"orgId": org}),
            limit=self.page_size,
            offset=offset,
            with_payload=[VIRTUAL_RECORD_ID_FIELD],
        )
        points = list(page.points or [])
        result = BatchResult(processed=len(points))
        vrids = list(dict.fromkeys(v for v in map(_vrid_of, points) if v))
        if not vrids:
            return result, page.next_offset
        orphans = await self._orphans(graph, vrids)
        due: list[str] = []
        for vrid in vrids:
            key = f"{org}/{vrid}"
            if vrid not in orphans:
                suspects.pop(key, None)
            elif key not in suspects:
                suspects[key] = ctx.now_ms
            elif ctx.now_ms - suspects[key] >= self.min_age_ms:
                due.append(vrid)
        if not due:
            return result, page.next_offset
        if not await self._org_has_records(graph, org):
            ctx.logger.warning(
                "Orphan vector points: org %s has points in %s but no record in the graph; %d virtual record(s) kept",
                org, collection, len(due),
            )
            result.skipped = len(due)
            return result, page.next_offset
        removed_points = 0
        deleted: list[str] = []
        for vrid in due:
            # Read again right before the delete (in a dry run too, so its count is what a live run would delete):
            # a record or row written since the page was read keeps its points.
            if not await self._orphans(graph, [vrid]):
                continue
            deleted.append(vrid)
            if not ctx.dry_run:
                filt = await vector_db.filter_collection(must={"orgId": org, "virtualRecordId": vrid})
                for name in collections:
                    await vector_db.delete_points(collection_name=name, filter=filt)
                suspects.pop(f"{org}/{vrid}", None)
            removed_points += sum(1 for p in points if _vrid_of(p) == vrid)
        result.deleted = len(deleted)
        ctx.logger.info(
            "Orphan vector points%s: %d virtual record(s) no record holds, in %s of org %s",
            " (dry-run)" if ctx.dry_run else "", len(deleted), collection, org,
        )
        next_offset = page.next_offset
        if not ctx.dry_run and removed_points:
            # Points of the same virtual record past this page went too; a positional cursor that skips some others
            # because of it reaches them on the next walk.
            next_offset = vector_db.scroll_offset_after_delete(next_offset, removed_points)
        return result, next_offset
