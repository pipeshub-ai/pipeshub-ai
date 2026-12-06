"""``agentPurge``: agents and agent templates soft-deleted longer ago than the grace window are removed for good.

Per agent, stores in order: its sign-ins are revoked again, Node soft-deletes its chats again (both idempotent;
they ran at delete time) and removes the schedules the delete disabled, then the graph. A failure of either earlier step leaves the agent for the next run, so an
agent is never removed while a chat of it could still be open. Deletes from before the task first ran are left
unless ``includePreexisting`` is set. Ships in dry run.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.agents.agent_credentials import revoke_agent_credentials
from app.agents.agent_purge import (
    AGENTS,
    TEMPLATES,
    OrgResolver,
    delete_agent_chats,
    plan_agent_purge,
    purge_agent,
    purge_template,
)
from app.core.org_context import for_org
from app.services.janitor.settings import env_seconds
from app.services.janitor.task import BatchResult, JanitorContext
from app.services.janitor.tasks.orgs import advance, org_ids, position

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.janitor.node_call import NodeTransport

NAME = "agentPurge"
GRACE_ENV = "AGENT_PURGE_GRACE_SECONDS"
PAGE = 25
_PHASES = (AGENTS, TEMPLATES)


class AgentPurgeTask:
    name = NAME
    interval_seconds = 900.0
    leased = True
    default_enabled = True
    default_dry_run = True
    setting_keys: tuple[str, ...] = ("softDeleteGraceDays",)

    def __init__(self, chats: NodeTransport | None = None) -> None:
        self._chats = chats

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        graph = ctx.graph_provider
        if graph is None:
            return BatchResult()
        since = ctx.cursor.get("since")
        if not isinstance(since, int):
            since = ctx.now_ms
        orgs = await org_ids(graph)
        where = position(ctx.cursor, orgs, _PHASES)
        if where is None:
            return BatchResult(cursor={"since": since})
        org, phase, after = where
        grace = env_seconds(GRACE_ENV, ctx.settings.env)
        cutoff = ctx.now_ms - (int(grace * 1000) if grace is not None else ctx.settings.age_ms("softDeleteGraceDays"))
        floor = None if ctx.settings.include_preexisting(NAME) else since

        result = BatchResult()
        with for_org(org, job=f"janitor.{NAME}"):
            page = await graph.get_documents_paginated(
                phase, limit=PAGE, filters={"isDeleted": True}, sort_field="_key", after_key=after, raise_on_error=True,
            )
            resolver = OrgResolver(graph, orgs)
            for doc in page:
                key = _key(doc)
                if not key or not _due(doc, cutoff, floor) or await resolver.org_of(doc, phase) != org:
                    continue
                result.processed += 1
                item = f"{phase}/{key}"
                if ctx.attempts.blocked(item):
                    result.skipped += 1
                    continue
                try:
                    done = await self._agent(ctx, graph, org, key) if phase == AGENTS else await self._template(ctx, graph, key)
                except Exception as exc:
                    ctx.attempts.fail(item)
                    result.failed += 1
                    ctx.logger.warning("janitor %s: %s %s failed: %s", NAME, phase, key, type(exc).__name__)
                    continue
                if done:
                    ctx.attempts.ok(item)
                    result.deleted += 1
                else:
                    ctx.attempts.fail(item)
                    result.failed += 1

        last = _key(page[-1]) if page else None
        nxt = advance(orgs, _PHASES, org, phase, last, page_full=len(page) == PAGE)
        result.cursor = {"since": since, **(nxt or {})}
        result.more = nxt is not None
        return result

    async def _agent(self, ctx: JanitorContext, graph: IGraphDBProvider, org: str, key: str) -> bool:
        if ctx.dry_run:
            plan = await plan_agent_purge(graph, key)
            ctx.logger.info("janitor %s dry-run: would purge agent %s with %s", NAME, key, plan.counts())
            return True
        revoked = await revoke_agent_credentials(ctx.raw_config_service, org, key, ctx.logger)
        if any(count is None for count in revoked.values()):
            ctx.logger.warning("janitor %s: agent %s kept, its sign-ins could not all be revoked", NAME, key)
            return False
        if not await delete_agent_chats(ctx.raw_config_service, org, key, self._chats):
            ctx.logger.warning("janitor %s: agent %s kept, its chats could not be deleted", NAME, key)
            return False
        removed = await purge_agent(graph, org, key)
        ctx.logger.info("janitor %s: purged agent %s: %s", NAME, key, removed)
        return True

    async def _template(self, ctx: JanitorContext, graph: IGraphDBProvider, key: str) -> bool:
        if ctx.dry_run:
            ctx.logger.info("janitor %s dry-run: would purge template %s", NAME, key)
            return True
        await purge_template(graph, key)
        return True


def _key(doc: dict[str, Any]) -> str:
    return str(doc.get("id") or doc.get("_key") or "")


def _due(doc: dict[str, Any], cutoff: int, floor: int | None) -> bool:
    deleted_at = doc.get("deletedAtTimestamp")
    if isinstance(deleted_at, bool) or not isinstance(deleted_at, int | float):
        return False
    return deleted_at <= cutoff and (floor is None or deleted_at >= floor)


__all__ = ["GRACE_ENV", "NAME", "AgentPurgeTask"]
