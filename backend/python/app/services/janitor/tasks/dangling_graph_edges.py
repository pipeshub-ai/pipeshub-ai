"""The janitor task that removes graph edges whose start or end node is gone.

A write that lands while its node is deleted can leave such an edge on a store that keeps an edge without its nodes
(ArangoDB; PostgreSQL has no foreign key between them). Nothing reads it as a link, but it keeps a taxonomy node from
being an orphan and is counted as data of the org. ``IGraphDBProvider.delete_dangling_edges`` checks and deletes in one
statement; an edge written in the last ``MIN_AGE_MS`` is left alone, so a writer that adds the edge just before its
node is never raced.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.org_context import for_org
from app.services.janitor.task import BatchResult

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.janitor.task import JanitorContext

PAGE_SIZE = 1000
MIN_AGE_MS = 3600 * 1000
LOGGED_IDS = 20


class DanglingGraphEdgesTask:
    name = "danglingGraphEdges"
    interval_seconds = 24 * 3600.0
    leased = True
    default_enabled = True
    default_dry_run = True
    setting_keys: tuple[str, ...] = ()

    def __init__(self, *, page_size: int = PAGE_SIZE) -> None:
        self.page_size = page_size

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        """One page of one org's edges; the cursor is ``{orgId, after}``. A store-wide page (one store for every org)
        is read once, under the first org, and ends the run."""
        graph = ctx.graph_provider
        if graph is None:
            raise RuntimeError("the graph provider is not ready")
        cursor = ctx.cursor
        orgs = await self._org_ids(graph)
        org_id = next((o for o in orgs if not isinstance(cursor.get("orgId"), str) or o >= cursor["orgId"]), None)
        if org_id is None:
            return BatchResult(cursor={}, more=False)
        after = cursor.get("after") if org_id == cursor.get("orgId") and isinstance(cursor.get("after"), list) else None
        with for_org(org_id, job=f"janitor.{self.name}"):
            page = await graph.delete_dangling_edges(
                after=after, limit=self.page_size, older_than_ms=ctx.now_ms - MIN_AGE_MS, dry_run=ctx.dry_run,
            )
        deleted = page["deleted"]
        if deleted:
            ctx.logger.info(
                "Dangling graph edges%s: %s %d edge(s) of %s, e.g. %s",
                " (dry-run)" if ctx.dry_run else "", "would delete" if ctx.dry_run else "deleted", len(deleted),
                "the store" if page["store_wide"] else f"org {org_id}", deleted[:LOGGED_IDS],
            )
        result = BatchResult(processed=page["examined"], deleted=len(deleted))
        if page["next"]:
            result.cursor = {"orgId": org_id, "after": page["next"]}
        else:
            next_org = None if page["store_wide"] else next((o for o in orgs if o > org_id), None)
            result.cursor = {"orgId": next_org} if next_org else {}
        result.more = bool(result.cursor)
        return result

    async def _org_ids(self, graph: IGraphDBProvider) -> list[str]:
        orgs = await graph.get_all_orgs(active=False, raise_on_error=True)
        return sorted({str(o.get("_key") or o.get("id")) for o in orgs if o.get("_key") or o.get("id")})
