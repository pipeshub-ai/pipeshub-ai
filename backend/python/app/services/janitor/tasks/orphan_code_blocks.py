"""The janitor task that removes code blocks whose record no longer exists.

Blocks join their record by ``recordId``, not by an edge. Before CG24 the trash purge on Neo4j and ArangoDB removed the
record and left its blocks, and a failed block delete after a purge still can. The edge builder indexes such blocks and
binds name-only callers to them. ``IGraphDBProvider.delete_orphan_blocks`` holds the rule: no record with the id in any
state, last written over an hour ago, checked again in the deleting statement.

Dry-run by default (CG24 Q1, pending the user): ``dataRetention.tasks.orphanCodeBlocks.dryRun = false`` turns deletion on.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.org_context import for_org
from app.modules.code_graph import enabled as code_graph_switch
from app.services.janitor.task import BatchResult
from app.services.janitor.tasks.orgs import org_ids

if TYPE_CHECKING:
    from app.services.janitor.task import JanitorContext

PAGE_SIZE = 1000  # blocks per batch: the janitor's 1000 graph items
MIN_AGE_MS = 3600_000  # a block written in the last hour may belong to a record whose write is still landing
LOGGED_IDS = 20


class OrphanCodeBlocksTask:
    name = "orphanCodeBlocks"
    interval_seconds = 24 * 3600.0
    leased = True
    default_enabled = True
    default_dry_run = True
    setting_keys: tuple[str, ...] = ()

    def __init__(self, *, page_size: int = PAGE_SIZE) -> None:
        self.page_size = page_size

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        """One page of one org's blocks; the cursor is ``{org, after}``."""
        if not code_graph_switch.CODE_GRAPH_ENABLED:
            return BatchResult(cursor={}, more=False)
        graph = ctx.graph_provider
        if graph is None:
            raise RuntimeError("the graph provider is not ready")
        cursor = ctx.cursor
        orgs = await org_ids(graph)
        at = cursor.get("org")
        org_id = next((o for o in orgs if not isinstance(at, str) or o >= at), None)
        if org_id is None:
            return BatchResult(cursor={}, more=False)
        after = cursor.get("after") if org_id == at else None
        with for_org(org_id, job=f"janitor.{self.name}"):
            page = await graph.delete_orphan_blocks(
                org_id, after=after, limit=self.page_size, older_than_ms=ctx.now_ms - MIN_AGE_MS, dry_run=ctx.dry_run,
            )
        if page["deleted"]:
            ctx.logger.info(
                "Orphan code blocks%s: %s %d block(s) of %d record(s) in org %s, e.g. %s",
                " (dry-run)" if ctx.dry_run else "", "would delete" if ctx.dry_run else "deleted",
                page["deleted"], len(page["records"]), org_id, page["records"][:LOGGED_IDS],
            )
        result = BatchResult(processed=page["examined"], deleted=page["deleted"])
        if page["next"] is not None:
            result.cursor = {"org": org_id, "after": page["next"]}
        else:
            next_org = next((o for o in orgs if o > org_id), None)
            result.cursor = {"org": next_org} if next_org else {}
        result.more = bool(result.cursor)
        return result
