"""The janitor task that deletes per-user connector records nobody can read any more.

A per-user disconnect deletes the records only the leaving user held (``user_access_router._remove``). When that
read or delete did not happen (a crash, a failed read), the records stay without any grant; this finds them.
A record is only taken once it has not been written for ``UNGRANTED_RECORD_MIN_AGE_SECONDS`` (default a day),
so a sync that is still writing a record's grants does not lose it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.connectors.core.base.user_access import is_per_user
from app.connectors.services.ungranted_records import (
    build_processor,
    delete_ungranted_records,
)
from app.connectors.sources.notion.per_user import (
    CONNECTOR_TYPE as NOTION_CONNECTOR_TYPE,
)
from app.core.org_context import for_org
from app.services.janitor.settings import env_seconds
from app.services.janitor.task import BatchResult

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.janitor.task import JanitorContext

PER_USER_TYPES = (NOTION_CONNECTOR_TYPE,)
PAGE_SIZE = 500
DEFAULT_MIN_AGE_SECONDS = 24 * 3600


def _first_at_or_after(items: list[str], start: object) -> str | None:
    if not isinstance(start, str):
        return items[0] if items else None
    return next((i for i in items if i >= start), None)


def _first_after(items: list[str], current: str) -> str | None:
    return next((i for i in items if i > current), None)


class UngrantedPerUserRecords:
    name = "ungrantedPerUserRecords"
    interval_seconds = 6 * 3600.0
    leased = True
    default_enabled = True
    default_dry_run = True
    setting_keys: tuple[str, ...] = ()

    def __init__(self, *, processor: Any = None, page_size: int = PAGE_SIZE) -> None:  # noqa: ANN401
        self._processor = processor
        self.page_size = page_size
        override = env_seconds("UNGRANTED_RECORD_MIN_AGE_SECONDS")
        self.min_age_ms = int((DEFAULT_MIN_AGE_SECONDS if override is None else override) * 1000)

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        """One page of one per-user connector's records; the cursor is ``{orgId, connectorId, after}``."""
        graph = ctx.graph_provider
        if graph is None:
            raise RuntimeError("the graph provider is not ready")
        cursor = ctx.cursor
        orgs = sorted({
            str(o.get("_key") or o.get("id"))
            for o in await graph.get_all_orgs(active=False, raise_on_error=True) if o.get("_key") or o.get("id")
        })
        org_id = _first_at_or_after(orgs, cursor.get("orgId"))
        if org_id is None:
            return BatchResult(cursor={}, more=False)
        same_org = org_id == cursor.get("orgId")
        with for_org(org_id, job=f"janitor.{self.name}"):
            connectors = await self._per_user_connectors(ctx, graph, org_id)
            connector_id = _first_at_or_after(connectors, cursor.get("connectorId") if same_org else None)
            if connector_id is None:
                next_org = _first_after(orgs, org_id)
                return BatchResult(cursor={"orgId": next_org} if next_org else {}, more=next_org is not None)
            after = cursor.get("after") if same_org and connector_id == cursor.get("connectorId") else None
            result, page_next = await self._sweep_page(ctx, graph, org_id, connector_id, after if isinstance(after, str) else None)
        if page_next:
            result.cursor = {"orgId": org_id, "connectorId": connector_id, "after": page_next}
        else:
            next_connector = _first_after(connectors, connector_id)
            next_org = _first_after(orgs, org_id)
            if next_connector:
                result.cursor = {"orgId": org_id, "connectorId": next_connector}
            else:
                result.cursor = {"orgId": next_org} if next_org else {}
        result.more = bool(result.cursor)
        return result

    async def _per_user_connectors(self, ctx: JanitorContext, graph: IGraphDBProvider, org_id: str) -> list[str]:
        found: list[str] = []
        for connector_type in PER_USER_TYPES:
            for app in await graph.get_org_apps(org_id, active_only=False, app_type=connector_type, raise_on_error=True):
                app_id = str(app.get("_key") or app.get("id") or "")
                if not app_id:
                    continue
                config = await ctx.app_container.config_service().get_config(f"/services/connectors/{app_id}/config", raise_on_error=True)
                if is_per_user(config if isinstance(config, dict) else None):
                    found.append(app_id)
        return sorted(found)

    async def _sweep_page(
        self, ctx: JanitorContext, graph: IGraphDBProvider, org_id: str, connector_id: str, after: str | None,
    ) -> tuple[BatchResult, str | None]:
        records = await graph.get_records_by_status(
            org_id, connector_id, None, limit=self.page_size, after_key=after,
        )
        page_next = records[-1].id if len(records) >= self.page_size else None
        cutoff = ctx.now_ms - self.min_age_ms
        # A placeholder (a parent seen only as a child's link) never gets grants of its own.
        old = [r.id for r in records if (r.updated_at or 0) < cutoff and not getattr(r, "is_placeholder", False)]
        result = BatchResult(processed=len(records))
        if not old:
            return result, page_next
        processor = None
        if not ctx.dry_run:
            processor = self._processor or await build_processor(
                ctx.logger, await ctx.app_container.data_store(), ctx.app_container.config_service(), org_id,
            )
        gone = await delete_ungranted_records(graph, processor, connector_id, old, dry_run=ctx.dry_run)
        result.deleted = len(gone)
        if gone:
            ctx.logger.info(
                "Ungranted per-user records%s: %d in connector %s of org %s",
                " (dry-run)" if ctx.dry_run else "", len(gone), connector_id, org_id,
            )
        return result, page_next

