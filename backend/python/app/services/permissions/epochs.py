"""Permission epochs: counters that move when who may open something changes.

One per connector (``state:epoch:ge:{org}:{connectorId}``), one per person (``state:epoch:pe:{org}:{userId}``, the
person's PipesHub user id) and one for the collections of an organisation (``state:epoch:ge:{org}:kb``). A permission
writer moves them after its write committed (``app.services.cache.invalidation_hooks``); the Node API reads the same
keys (``modules/enterprise_search/services/conversation/privacy/epochs.ts``) and keys the verdicts it saves on them,
so a verdict computed before a change is not used after it.

They live where both sides share state: the deployment's Redis, under its key namespace, or ``platform.kv_entries``
when there is no Redis (``REDIS_MODE=postgres``). A counter that does not exist starts at the time in microseconds,
so one lost to an eviction, a failover or a restore restarts above every value it had and cannot make an old
verdict current again.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from app.config.configuration_service import ConfigurationService

EPOCH_KEY_PREFIX = "state:epoch:"
# How long the counter of a deleted connector outlives it. Far past the longest a verdict is relied on (VERDICT_TTL_MS in the Node API, 30 s), so when the counter
# expires and reads as 0 again, every verdict saved under any value it had, or under 0 before it existed, has long expired.
RETIRED_TTL_S = 3600


def _part(what: str, value: object) -> str:
    # A ':' would let two different ids name one key.
    if not isinstance(value, str) or value == "" or ":" in value:
        raise ValueError(f"a {what} id cannot name a permission epoch")
    return value


def connector_epoch_key(org_id: str, connector_id: str) -> str:
    """Moves when the grants, groups or records of one connector change."""
    return f"{EPOCH_KEY_PREFIX}ge:{_part('organisation', org_id)}:{_part('connector', connector_id)}"


def principal_epoch_key(org_id: str, user_id: str) -> str:
    """Moves when who one person is changes: their account, their teams, their app access."""
    return f"{EPOCH_KEY_PREFIX}pe:{_part('organisation', org_id)}:{_part('user', user_id)}"


def kb_epoch_key(org_id: str) -> str:
    """Moves when a collection of the organisation is granted, its grants change, or its records change."""
    return f"{EPOCH_KEY_PREFIX}ge:{_part('organisation', org_id)}:kb"


class EpochCounters(Protocol):
    async def bump(self, keys: Sequence[str]) -> None:
        """Move each counter by one, creating it above every earlier value; raises when the store cannot be written."""
        ...

    async def retire(self, keys: Sequence[str], ttl_s: int) -> None:
        """Move each counter by one, as :meth:`bump`, and let it expire ``ttl_s`` seconds later: what it keyed is gone."""
        ...

    async def values(self, keys: Sequence[str]) -> list[int] | None:
        """Each counter's value, 0 for one never moved; None when any cannot be read (treat all as changed)."""
        ...


def _parse(raw: object) -> int | None:
    if raw is None:
        return 0
    text = raw.decode() if isinstance(raw, bytes) else str(raw)
    return int(text) if text.isdigit() and len(text) <= 18 else None


class _RedisLike(Protocol):
    async def set(self, name: str, value: str, ex: int | None = None, *, nx: bool = False) -> object: ...
    async def incr(self, name: str) -> int: ...
    def pipeline(self, *, transaction: bool = True) -> Any: ...  # noqa: ANN401


def _base() -> int:
    return time.time_ns() // 1000


async def read_values(counters: EpochCounters, keys: Sequence[str]) -> list[int] | None:
    """``counters.values`` that never raises: None (unknown, so nothing may be served from a cache) on any failure."""
    try:
        out = await counters.values(keys)
    except Exception:
        return None
    if out is None or len(out) != len(keys):
        return None
    return out


class RedisEpochCounters:
    """The counters on Redis. `client` returns the client to use now: a provider's client is bound to the running loop."""

    def __init__(self, client: Callable[[], _RedisLike], namespace: str = "") -> None:
        self._client = client
        self._namespace = namespace

    def _key(self, key: str) -> str:
        return f"{self._namespace}:{key}" if self._namespace else key

    async def bump(self, keys: Sequence[str]) -> None:
        client = self._client()
        base = str(_base())
        for key in keys:
            full = self._key(key)
            await client.set(full, base, nx=True)
            await client.incr(full)

    async def values(self, keys: Sequence[str]) -> list[int] | None:
        if not keys:
            return []
        # Pipelined GETs, not MGET: on Redis Cluster the keys span slots and MGET fails CROSSSLOT (as retry_manager reads).
        # Not atomic, and need not be: each value is read before the load it stamps, so a later move still misses.
        async with self._client().pipeline(transaction=False) as pipe:
            for k in keys:
                pipe.get(self._key(k))
            raw = await pipe.execute()
        parsed = [_parse(r) for r in raw]
        return None if any(v is None for v in parsed) else parsed  # type: ignore[return-value]

    async def retire(self, keys: Sequence[str], ttl_s: int) -> None:
        # One MULTI/EXEC per key: the move and its expiry land together or not at all, so a counter is never left moved and without its TTL.
        client = self._client()
        base = str(_base())
        for key in keys:
            full = self._key(key)
            async with client.pipeline(transaction=True) as pipe:
                pipe.set(full, base, nx=True)
                pipe.incr(full)
                pipe.expire(full, ttl_s)
                await pipe.execute()


class _PgCounterState(Protocol):
    async def incr_from(self, key: str, base: int) -> int: ...
    async def values_of(self, keys: Sequence[str]) -> dict[str, str]: ...


class PgEpochCounters:
    """The counters in ``platform.kv_entries``, one upsert each."""

    def __init__(self, state: _PgCounterState | None = None) -> None:
        if state is None:
            from app.services.pg_state import PgState

            state = PgState()
        self._state = state

    async def bump(self, keys: Sequence[str]) -> None:
        base = _base()
        for key in keys:
            await self._state.incr_from(key, base)

    async def values(self, keys: Sequence[str]) -> list[int] | None:
        if not keys:
            return []
        # The whole key, as incr_from wrote it: PgState.get_int would add its counter prefix and always read 0.
        raw = await self._state.values_of(keys)
        parsed = [_parse(raw.get(k)) for k in keys]
        return None if any(v is None for v in parsed) else parsed  # type: ignore[return-value]

    async def retire(self, keys: Sequence[str], ttl_s: int) -> None:
        # shortcut: the row stays (platform.kv_entries has no expiry for a counter made by incr_from); add one if PostgreSQL-only installs need the rows gone
        await self.bump(keys)


async def create_epoch_counters(config_service: ConfigurationService) -> EpochCounters:
    """The counters of this deployment: PostgreSQL without a Redis server (``REDIS_MODE=postgres``), else its Redis."""
    from app.services.redis.config import RedisConnectionConfig
    from app.services.redis.connection_provider_factory import (
        get_redis_provider,
        uses_pg_state,
    )

    if uses_pg_state():
        return PgEpochCounters()
    conf = await config_service.get_redis_config()
    provider = get_redis_provider(RedisConnectionConfig.from_host_port(
        host=conf.host, port=conf.port, password=conf.password, db=conf.db, tls=conf.tls))
    return RedisEpochCounters(provider.get_client, namespace=provider.key_namespace)  # type: ignore[arg-type]


__all__ = [
    "EPOCH_KEY_PREFIX",
    "RETIRED_TTL_S",
    "EpochCounters",
    "PgEpochCounters",
    "RedisEpochCounters",
    "connector_epoch_key",
    "create_epoch_counters",
    "kb_epoch_key",
    "principal_epoch_key",
    "read_values",
]
