"""The janitor task that removes graph nodes nothing links any more.

Taxonomy nodes no record links, person nodes and external organisations with no edge, and inactive users a connector
wrote whose only link is their org, once they are older than ``dataRetention.orphanGraphNodeMinAgeDays``
(``IGraphDBProvider.delete_orphan_nodes`` holds the rule). Their entity points go with the entity index sweep, which
removes points whose node is gone.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.org_context import for_org
from app.services.graph_db.common.orphan_nodes import ORPHAN_SWEEP_COLLECTIONS
from app.services.janitor.settings import env_seconds
from app.services.janitor.task import BatchResult

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.janitor.task import JanitorContext

AGE_KEY = "orphanGraphNodeMinAgeDays"
PAGE_SIZE = 1000
LOGGED_IDS = 20


class OrphanGraphNodesTask:
    name = "orphanGraphNodes"
    interval_seconds = 24 * 3600.0
    leased = True
    default_enabled = True
    default_dry_run = True
    setting_keys: tuple[str, ...] = (AGE_KEY,)

    def __init__(self, *, page_size: int = PAGE_SIZE) -> None:
        self.page_size = page_size
        # For tests only: shortens the age floor to seconds.
        override = env_seconds("ORPHAN_GRAPH_NODE_MIN_AGE_SECONDS")
        self._min_age_ms = None if override is None else int(override * 1000)

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        """One page of one collection of one org; the cursor is ``{orgId, coll, after}``."""
        graph = ctx.graph_provider
        if graph is None:
            raise RuntimeError("the graph provider is not ready")
        cursor = ctx.cursor
        orgs = await self._org_ids(graph)
        org_id = next((o for o in orgs if not isinstance(cursor.get("orgId"), str) or o >= cursor["orgId"]), None)
        if org_id is None:
            return BatchResult(cursor={}, more=False)
        same_org = org_id == cursor.get("orgId")
        coll = cursor.get("coll") if same_org and cursor.get("coll") in ORPHAN_SWEEP_COLLECTIONS else ORPHAN_SWEEP_COLLECTIONS[0]
        after = cursor.get("after") if same_org and coll == cursor.get("coll") else None
        min_age = self._min_age_ms if self._min_age_ms is not None else ctx.settings.age_ms(AGE_KEY)
        legacy = (ctx.settings.tasks.get(self.name) or {}).get("legacyStubUsers") is True
        with for_org(org_id, job=f"janitor.{self.name}"):
            page = await graph.delete_orphan_nodes(
                org_id, coll, older_than_ms=ctx.now_ms - min_age, after_key=after if isinstance(after, str) else None,
                limit=self.page_size, dry_run=ctx.dry_run, include_legacy_stub_users=legacy,
            )
        deleted = page["deleted"]
        if deleted or page["legacy_candidates"]:
            ctx.logger.info(
                "Orphan graph nodes%s: %s %d %s node(s) of org %s, e.g. %s; legacy_stub_candidates=%d",
                " (dry-run)" if ctx.dry_run else "", "would delete" if ctx.dry_run else "deleted",
                len(deleted), coll, org_id, deleted[:LOGGED_IDS], page["legacy_candidates"],
            )
        result = BatchResult(processed=page["examined"], deleted=len(deleted), skipped=page["legacy_candidates"])
        if page["next_key"]:
            result.cursor = {"orgId": org_id, "coll": coll, "after": page["next_key"]}
        else:
            colls = list(ORPHAN_SWEEP_COLLECTIONS)
            if coll != colls[-1]:
                result.cursor = {"orgId": org_id, "coll": colls[colls.index(coll) + 1]}
            else:
                next_org = next((o for o in orgs if o > org_id), None)
                result.cursor = {"orgId": next_org} if next_org else {}
        result.more = bool(result.cursor)
        return result

    async def _org_ids(self, graph: IGraphDBProvider) -> list[str]:
        # External organisations are swept as nodes of the org they belong to.
        orgs = await graph.get_all_orgs(active=False, raise_on_error=True)
        return sorted({str(o.get("_key") or o.get("id")) for o in orgs if o.get("_key") or o.get("id")})
