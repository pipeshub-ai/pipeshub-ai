"""``orgRedisKeys``: removes the per-organisation Redis keys that have no TTL once their organisation is gone.

An organisation is gone when the graph no longer has it, or has it deactivated (``isActive`` false) for longer than
``softDeleteGraceDays``. A live organisation's keys are never touched: resetting its viewer-scope version could let a
stale cache entry match again. Nothing runs when the organisation list cannot be read or comes back empty, and nothing
runs without a shared Redis server.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from app.services.janitor.task import BatchResult, JanitorContext

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from logging import Logger

    from app.services.redis.connection_provider import IRedisConnectionProvider

# The global counter of the viewer-scope cache, for events that name no organisation.
_GLOBAL_COUNTER = "*"


class OrgRedisKeyPurger(Protocol):
    """An edition's own per-organisation keys."""

    async def org_ids(self, provider: IRedisConnectionProvider) -> set[str]:
        """Every organisation that has such keys."""
        ...

    async def purge(self, logger: Logger, provider: IRedisConnectionProvider, org_id: str) -> None: ...


def _version_prefix(provider: IRedisConnectionProvider) -> str:
    from app.services.permissions.cache import ViewerScopeCache

    base = f"{ViewerScopeCache.KEY_PREFIX}:ver:"
    return f"{provider.key_namespace}:{base}" if provider.key_namespace else base


async def _main_redis(ctx: JanitorContext) -> IRedisConnectionProvider | None:
    from app.services.janitor.redis_access import main_redis

    return await main_redis(ctx)


def _edition_purgers() -> list[OrgRedisKeyPurger]:
    from app.edition_services import org_redis_key_purgers

    return list(org_redis_key_purgers())


class OrgRedisKeysTask:
    name = "orgRedisKeys"
    interval_seconds = 24 * 3600.0
    leased = True
    default_enabled = True
    default_dry_run = False
    setting_keys: tuple[str, ...] = ("softDeleteGraceDays",)

    def __init__(
        self,
        *,
        redis: Callable[[JanitorContext], Awaitable[IRedisConnectionProvider | None]] = _main_redis,
        purgers: Callable[[], list[OrgRedisKeyPurger]] = _edition_purgers,
    ) -> None:
        self._redis = redis
        self._purgers = purgers

    async def _kept_orgs(self, ctx: JanitorContext) -> set[str] | None:
        """Organisations whose keys stay, or None when that cannot be known."""
        if ctx.graph_provider is None:
            return None
        orgs = await ctx.graph_provider.get_all_orgs(active=False, raise_on_error=True)
        if not orgs:
            return None
        grace_ms = ctx.settings.age_ms("softDeleteGraceDays")
        kept: set[str] = set()
        for org in orgs:
            org_id = org.get("_key") or org.get("id")
            if not org_id:
                continue
            deactivated_at = org.get("updatedAtTimestamp")
            if org.get("isActive") is False and isinstance(deactivated_at, int) and ctx.now_ms - deactivated_at >= grace_ms:
                continue
            kept.add(str(org_id))
        return kept

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        provider = await self._redis(ctx)
        if provider is None:
            return BatchResult()
        kept = await self._kept_orgs(ctx)
        if kept is None:
            ctx.logger.warning("janitor orgRedisKeys skipped: no organisation could be read from the graph")
            return BatchResult()
        result = BatchResult()
        prefix = _version_prefix(provider)
        doomed: list[str] = []
        gone: set[str] = set()
        async for key in provider.scan_keys(f"{prefix}*", count=500):
            result.processed += 1
            org_id = key[len(prefix):]
            if org_id == _GLOBAL_COUNTER or org_id in kept:
                continue
            doomed.append(key)
            gone.add(org_id)
        client = provider.get_client()
        for key in doomed:
            # One key per call: on a cluster the keys sit in different slots.
            if not ctx.dry_run:
                await client.delete(key)
            result.deleted += 1
        for purger in self._purgers():
            edition_gone = {o for o in await purger.org_ids(provider) if o not in kept}
            result.processed += len(edition_gone)
            for org_id in sorted(edition_gone):
                if not ctx.dry_run:
                    await purger.purge(ctx.logger, provider, org_id)
            result.deleted += len(edition_gone)
        if gone:
            ctx.logger.info(
                "janitor orgRedisKeys: %s keys of %d organisations that are gone",
                "would remove the" if ctx.dry_run else "removed the", len(gone),
            )
        return result
