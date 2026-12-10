"""``projectPurge``: projects deleted longer ago than the grace window are removed for good.

Projects live in Node's document store, which has no cross-org read on every backend, so this task walks the orgs and
asks Node, with a token for one org, to purge a page of that org's projects. Node soft-deletes each project's chats
again first; the chat purge removes them after its own grace window. Deletes from before the task first ran are left
unless ``includePreexisting`` is set; projects deleted before their delete time was recorded are then dated by Node and
wait one more grace window. Ships in dry run.
"""

from __future__ import annotations

from typing import Any

from app.config.constants.service import TokenScopes
from app.services.janitor.node_call import NodeTransport, post_to_node
from app.services.janitor.settings import env_seconds
from app.services.janitor.task import BatchResult, JanitorContext
from app.services.janitor.tasks.orgs import org_ids

NAME = "projectPurge"
GRACE_ENV = "PROJECT_PURGE_GRACE_SECONDS"
PATH = "/api/v1/projects/internal/purge"
PAGE = 50


class ProjectPurgeTask:
    name = NAME
    interval_seconds = 3600.0
    leased = True
    default_enabled = True
    default_dry_run = True
    setting_keys: tuple[str, ...] = ("softDeleteGraceDays",)

    def __init__(self, transport: NodeTransport | None = None) -> None:
        self._transport = transport

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        graph = ctx.graph_provider
        if graph is None:
            return BatchResult()
        since = ctx.cursor.get("since")
        if not isinstance(since, int):
            since = ctx.now_ms
        orgs = await org_ids(graph)
        org = _resume(ctx.cursor.get("org"), orgs)
        if org is None:
            return BatchResult(cursor={"since": since})

        grace = env_seconds(GRACE_ENV, ctx.settings.env)
        cutoff = ctx.now_ms - (int(grace * 1000) if grace is not None else ctx.settings.age_ms("softDeleteGraceDays"))
        body = {
            "deletedBefore": cutoff,
            "deletedSince": None if ctx.settings.include_preexisting(NAME) else since,
            "limit": PAGE,
            "dryRun": ctx.dry_run,
        }
        result = BatchResult()
        item = f"org:{org}"
        more_here = False
        if ctx.attempts.blocked(item):
            result.skipped += 1
        else:
            try:
                answer: Any = await post_to_node(
                    ctx.raw_config_service, org, TokenScopes.PROJECT_PURGE, PATH, body, self._transport,
                )
            except Exception as exc:
                ctx.attempts.fail(item)
                result.failed += 1
                ctx.logger.warning("janitor %s: org %s failed: %s", NAME, org, type(exc).__name__)
            else:
                ctx.attempts.ok(item)
                answer = answer if isinstance(answer, dict) else {}
                found, purged = int(answer.get("found") or 0), int(answer.get("purged") or 0)
                result.processed += found
                result.deleted += found if ctx.dry_run else purged
                more_here = bool(answer.get("more"))
                if found and ctx.dry_run:
                    ctx.logger.info("janitor %s dry-run: would purge %d project(s) of org %s", NAME, found, org)

        later = [o for o in orgs if o > org]
        nxt = org if more_here else (later[0] if later else None)
        result.cursor = {"since": since, **({"org": nxt} if nxt else {})}
        result.more = nxt is not None
        return result


def _resume(org: object, orgs: list[str]) -> str | None:
    if not orgs:
        return None
    if not isinstance(org, str):
        return orgs[0]
    if org in orgs:
        return org
    later = [o for o in orgs if o > org]
    return later[0] if later else None


__all__ = ["GRACE_ENV", "NAME", "PATH", "ProjectPurgeTask"]
