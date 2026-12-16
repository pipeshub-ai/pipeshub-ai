"""orgRedisKeys: per-organisation Redis keys with no TTL are removed once their organisation is gone, never a live one's."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import fakeredis
import pytest

from app.services.janitor.org_redis_keys import OrgRedisKeysTask
from app.services.janitor.settings import RetentionSettings
from app.services.janitor.state import AttemptLedger, TaskState
from app.services.janitor.task import JanitorContext
from app.services.permissions.cache import ViewerScopeCache

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

DAY_MS = 24 * 3600 * 1000
NOW = 100 * DAY_MS
VER = f"{ViewerScopeCache.KEY_PREFIX}:ver:"


class _Provider:
    def __init__(self, client: fakeredis.FakeAsyncRedis, namespace: str = "") -> None:
        self.client = client
        self.key_namespace = namespace

    def get_client(self) -> fakeredis.FakeAsyncRedis:
        return self.client

    async def scan_keys(self, pattern: str, count: int = 100) -> AsyncIterator[str]:
        async for key in self.client.scan_iter(match=pattern, count=count):
            yield key


class _Purger:
    def __init__(self, orgs: set[str]) -> None:
        self.orgs = orgs
        self.purged: list[str] = []

    async def org_ids(self, provider: Any) -> set[str]:  # noqa: ANN401
        return set(self.orgs)

    async def purge(self, logger: Any, provider: Any, org_id: str) -> None:  # noqa: ANN401
        self.purged.append(org_id)


@pytest.fixture
async def redis() -> AsyncIterator[fakeredis.FakeAsyncRedis]:
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield r
    await r.aclose()


def _ctx(orgs: list[dict] | Exception, *, dry_run: bool = False) -> JanitorContext:
    graph = MagicMock()
    graph.get_all_orgs = AsyncMock(side_effect=orgs) if isinstance(orgs, Exception) else AsyncMock(return_value=orgs)
    return JanitorContext(
        app_container=None, graph_provider=graph, config_service=MagicMock(), raw_config_service=MagicMock(),
        settings=RetentionSettings.from_config(None, env={}), task=MagicMock(dry_run=dry_run), cursor={},
        attempts=AttemptLedger(TaskState(), now_ms=NOW), now_ms=NOW, logger=MagicMock(),
    )


def _task(provider: _Provider | None, purger: _Purger | None = None) -> OrgRedisKeysTask:
    async def redis(_ctx: JanitorContext) -> _Provider | None:
        return provider

    return OrgRedisKeysTask(redis=redis, purgers=lambda: [purger] if purger else [])  # type: ignore[arg-type]


ORGS = [
    {"_key": "live", "isActive": True},
    {"_key": "recently-deleted", "isActive": False, "updatedAtTimestamp": NOW - DAY_MS},
    {"_key": "long-deleted", "isActive": False, "updatedAtTimestamp": NOW - 60 * DAY_MS},
    {"id": "deactivated-no-time", "isActive": False},
]


async def _seed(redis: fakeredis.FakeAsyncRedis) -> None:
    for org in ("live", "recently-deleted", "long-deleted", "deactivated-no-time", "missing", "*"):
        await redis.set(f"{VER}{org}", "3")


async def test_only_keys_of_gone_orgs_are_removed(redis) -> None:
    await _seed(redis)
    result = await _task(_Provider(redis)).run_batch(_ctx(ORGS))
    left = {k[len(VER):] for k in await redis.keys(f"{VER}*")}
    assert left == {"live", "recently-deleted", "deactivated-no-time", "*"}
    assert result.deleted == 2
    assert (await _task(_Provider(redis)).run_batch(_ctx(ORGS))).deleted == 0


async def test_namespace_prefixes_the_keys(redis) -> None:
    await redis.set(f"ns:{VER}missing", "1")
    await redis.set(f"{VER}missing", "1")
    await _task(_Provider(redis, "ns")).run_batch(_ctx(ORGS))
    assert await redis.exists(f"ns:{VER}missing") == 0
    assert await redis.exists(f"{VER}missing") == 1


async def test_dry_run_deletes_nothing(redis) -> None:
    await _seed(redis)
    result = await _task(_Provider(redis)).run_batch(_ctx(ORGS, dry_run=True))
    assert result.deleted == 2 and len(await redis.keys(f"{VER}*")) == 6


async def test_unreadable_or_empty_org_list_deletes_nothing(redis) -> None:
    await _seed(redis)
    for orgs in (RuntimeError("graph down"), []):
        if isinstance(orgs, Exception):
            with pytest.raises(RuntimeError):
                await _task(_Provider(redis)).run_batch(_ctx(orgs))
        else:
            assert (await _task(_Provider(redis)).run_batch(_ctx(orgs))).deleted == 0
    assert len(await redis.keys(f"{VER}*")) == 6


async def test_org_list_is_read_with_errors_raised(redis) -> None:
    ctx = _ctx(ORGS)
    await _task(_Provider(redis)).run_batch(ctx)
    ctx.graph_provider.get_all_orgs.assert_awaited_once_with(active=False, raise_on_error=True)  # type: ignore[union-attr]


async def test_edition_purgers_run_for_gone_orgs_only(redis) -> None:
    purger = _Purger({"live", "missing", "long-deleted"})
    result = await _task(_Provider(redis), purger).run_batch(_ctx(ORGS))
    assert purger.purged == ["long-deleted", "missing"]
    assert result.deleted == 2


async def test_edition_purgers_do_not_run_in_dry_run(redis) -> None:
    purger = _Purger({"missing"})
    await _task(_Provider(redis), purger).run_batch(_ctx(ORGS, dry_run=True))
    assert purger.purged == []


async def test_without_redis_nothing_runs() -> None:
    ctx = _ctx(ORGS)
    assert (await _task(None).run_batch(ctx)).processed == 0
    ctx.graph_provider.get_all_orgs.assert_not_called()  # type: ignore[union-attr]
