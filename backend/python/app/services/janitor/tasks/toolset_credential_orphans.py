"""``toolsetCredentialOrphans``: toolset sign-ins whose owner is gone.

A sign-in is ``/services/toolsets/{instanceId}/{ownerId}``: the owner is a user (its 24-hex ``userId``) or a
service-account agent (its key, a UUID). Agent and user deletes remove their sign-ins at once; this catches what was
written back by a refresh in flight and what was left by deletes from before they did. Only a definite answer
deletes: the owner is absent from every org, or deleted, and the sign-in was last written longer ago than
``orphanGraphNodeMinAgeDays``. A user an admin only switched off is not gone. Owners are checked ``MAX_OWNERS`` per
batch, in order, from a saved cursor. Any other key shape (the legacy ``{userId}/{toolsetType}``) is left alone.
Ships in dry run.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from app.agents import toolset_store
from app.config.constants.arangodb import CollectionNames
from app.core.org_context import for_org
from app.services.janitor.settings import env_seconds
from app.services.janitor.task import BatchResult, JanitorContext
from app.services.janitor.tasks.orgs import org_ids

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

NAME = "toolsetCredentialOrphans"
AGE_ENV = "ORPHAN_MIN_AGE_SECONDS"
MAX_OWNERS = 500
_USER_ID = re.compile(r"^[0-9a-f]{24}$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class ToolsetCredentialOrphansTask:
    name = NAME
    interval_seconds = 3600.0
    leased = True
    default_enabled = True
    default_dry_run = True
    setting_keys: tuple[str, ...] = ("orphanGraphNodeMinAgeDays",)

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        graph = ctx.graph_provider
        if graph is None:
            return BatchResult()
        config = ctx.raw_config_service
        by_owner: dict[str, list[str]] = {}
        for key in await config.list_keys_in_directory("/services/toolsets/"):
            parsed = toolset_store.sign_in_owner(key)
            if parsed and _UUID.match(parsed[0]) and (_USER_ID.match(parsed[1]) or _UUID.match(parsed[1])):
                by_owner.setdefault(parsed[1], []).append(key)
        after = ctx.cursor.get("after")
        ordered = [o for o in sorted(by_owner) if not isinstance(after, str) or o > after]
        owners = ordered[:MAX_OWNERS]
        full = len(ordered) > MAX_OWNERS
        # A failed lookup below keeps the cursor where it was, so the same owners are asked again.
        result = BatchResult(processed=len(owners), cursor={"after": after} if isinstance(after, str) else {})
        if not owners:
            return BatchResult(cursor={})

        seconds = env_seconds(AGE_ENV, ctx.settings.env)
        cutoff = ctx.now_ms - (int(seconds * 1000) if seconds is not None else ctx.settings.age_ms("orphanGraphNodeMinAgeDays"))
        try:
            orgs = await org_ids(graph)
            if not orgs:
                result.skipped = len(owners)
                return result
            gone = await absent_owners(graph, owners, orgs)
        except Exception as exc:
            ctx.logger.warning("janitor %s: owner lookup failed, nothing deleted: %s", NAME, type(exc).__name__)
            result.failed = len(owners)
            return result

        for owner in gone:
            if not await _all_older(config, by_owner[owner], cutoff):
                result.skipped += 1
                continue
            if ctx.dry_run:
                ctx.logger.info("janitor %s dry-run: would delete %d sign-in(s) of %s", NAME, len(by_owner[owner]), owner)
                result.deleted += len(by_owner[owner])
                continue
            try:
                result.deleted += await toolset_store.delete_owner_credentials(config, owner, raise_on_error=True)
            except Exception as exc:
                result.failed += 1
                ctx.logger.warning("janitor %s: sign-ins of %s not deleted: %s", NAME, owner, type(exc).__name__)
        result.cursor = {"after": owners[-1]} if full else {}
        result.more = full
        return result


async def absent_owners(graph: IGraphDBProvider, owners: list[str], orgs: list[str]) -> list[str]:
    """The owners no org has as a live user or a live agent. A failed read raises, so nothing is taken as absent."""
    pending = set(owners)
    for org in orgs:
        if not pending:
            break
        with for_org(org, job=f"janitor.{NAME}"):
            for owner in sorted(pending):
                if await _live(graph, owner):
                    pending.discard(owner)
    return sorted(pending)


async def _live(graph: IGraphDBProvider, owner: str) -> bool:
    if _USER_ID.match(owner):
        users = await graph.get_nodes_by_filters(CollectionNames.USERS.value, {"userId": owner}, raise_on_error=True)
        return any(u.get("isDeleted") is not True for u in users or [])
    agent = await graph.get_document(owner, CollectionNames.AGENT_INSTANCES.value, raise_on_error=True)
    return bool(agent) and agent.get("isDeleted") is not True


async def _all_older(config: Any, keys: list[str], cutoff: int) -> bool:  # noqa: ANN401 - ConfigurationService
    for key in keys:
        value = await config.get_config(key, default=None, use_cache=False)
        stamp = value.get("updatedAt") if isinstance(value, dict) else None
        if isinstance(stamp, int | float) and not isinstance(stamp, bool) and stamp > cutoff:
            return False
    return True


__all__ = ["NAME", "ToolsetCredentialOrphansTask", "absent_owners"]
