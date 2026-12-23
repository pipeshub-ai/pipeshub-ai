# ruff: noqa: ANN401
# Payloads, wrapped callables and untyped container objects of other modules pass through here unchanged.
"""A record's paid run in Redis, so any endpoint replica can serve any call of it and finish it.

``paid_cache/run.py``'s ``RunScope`` keeps a run's keys in memory, which is right for one process. The endpoint
runs on several replicas, so a run's keys go into a Redis set (``SADD`` per miss) and the blob manifest is written
at today's cadence (``FLUSH_KEYS`` keys or ``FLUSH_SECONDS``) from that set by whichever replica crosses the
threshold, under the existing path lock. A crash loses nothing: the set survives it. ``close_run`` writes the final
manifest from the set.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from app.services.paid_cache.run import FLUSH_KEYS, FLUSH_SECONDS, RunScope

if TYPE_CHECKING:
    from collections.abc import Callable

#: A run that is never closed expires like an open manifest does (``run.OPEN_PROTECTS_MS``).
RUN_TTL_S = 6 * 3600


@dataclass
class RunState:
    org_id: str
    record_id: str
    content_rev: str
    jti: str
    writer: str = "parse"
    refresh: bool = False
    refresh_token: str | None = None
    reuse_prior_attempt: bool = False
    stage_deadline_s: float | None = None
    started_ms: int = 0
    orphan: dict[str, Any] = field(default_factory=dict)

    def dumps(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def loads(cls, raw: str | bytes) -> RunState:
        return cls(**json.loads(raw))


class RunStore:
    """The Redis side. ``client`` is called per use (the client of the calling event loop)."""

    def __init__(self, client: Callable[[], Any], key: Callable[[str], str], clock: Callable[[], float] = time.time) -> None:
        self._client = client
        self._key = key
        self._clock = clock

    def _k(self, run_id: str, part: str) -> str:
        return self._key(f"pcrun:{run_id}:{part}")

    async def create(self, run_id: str, state: RunState) -> None:
        redis = self._client()
        state.started_ms = int(self._clock() * 1000)
        await redis.set(self._k(run_id, "state"), state.dumps(), ex=RUN_TTL_S)

    async def load(self, run_id: str) -> RunState | None:
        raw = await self._client().get(self._k(run_id, "state"))
        return RunState.loads(raw) if raw else None

    async def note_key(self, run_id: str, path: str) -> bool:
        """Records a miss's key. True when the open manifest is due: the first key (it opens the manifest before the
        run's first object), ``FLUSH_KEYS`` keys since the last write, or ``FLUSH_SECONDS`` since it."""
        redis = self._client()
        added = int(await redis.sadd(self._k(run_id, "keys"), path))
        await redis.expire(self._k(run_id, "keys"), RUN_TTL_S)
        if not added:
            return False
        unflushed = int(await redis.incr(self._k(run_id, "unflushed")))
        await redis.expire(self._k(run_id, "unflushed"), RUN_TTL_S)
        first = unflushed == 1 and not await redis.exists(self._k(run_id, "opened"))
        if first or unflushed >= FLUSH_KEYS:
            return True
        # One writer per window: whichever replica takes the time gate writes.
        return bool(await redis.set(self._k(run_id, "tick"), "1", nx=True, ex=int(FLUSH_SECONDS)))

    async def mark_flushed(self, run_id: str, noted: int) -> None:
        redis = self._client()
        await redis.set(self._k(run_id, "opened"), "1", ex=RUN_TTL_S)
        await redis.decrby(self._k(run_id, "unflushed"), noted)
        await redis.set(self._k(run_id, "tick"), "1", ex=int(FLUSH_SECONDS))

    async def unflushed(self, run_id: str) -> int:
        return max(0, int(await self._client().get(self._k(run_id, "unflushed")) or 0))

    async def keys(self, run_id: str) -> list[str]:
        members = await self._client().smembers(self._k(run_id, "keys"))
        return sorted(m.decode() if isinstance(m, bytes) else str(m) for m in members)

    async def memo_get(self, run_id: str, digest: str) -> str | None:
        """The answer core already served for this exact request in this run (the reply memo), or None."""
        raw = await self._client().get(self._k(run_id, f"memo:{digest}"))
        return None if raw is None else (raw.decode() if isinstance(raw, bytes) else str(raw))

    async def memo_set(self, run_id: str, digest: str, answer: str) -> None:
        redis = self._client()
        await redis.set(self._k(run_id, f"memo:{digest}"), answer, ex=RUN_TTL_S)
        await redis.sadd(self._k(run_id, "memos"), digest)
        await redis.expire(self._k(run_id, "memos"), RUN_TTL_S)

    async def close(self, run_id: str) -> None:
        redis = self._client()
        # The reply memo belongs to the run: a closed run keeps none of it (it would otherwise sit until its expiry).
        digests = await redis.smembers(self._k(run_id, "memos"))
        memo_keys = [self._k(run_id, f"memo:{d.decode() if isinstance(d, bytes) else d}") for d in digests]
        if memo_keys:
            await redis.delete(*memo_keys)       # one command, not a round trip per memo
        await redis.delete(self._k(run_id, "memos"))
        await redis.delete(*(self._k(run_id, p) for p in ("state", "keys", "unflushed", "opened", "tick")))


class RedisRunScope(RunScope):
    """The ambient run of one endpoint request: a ``RunScope`` whose keys live in the run's Redis set."""

    def __init__(self, state: RunState, run_id: str, store: RunStore, **kwargs: Any) -> None:
        super().__init__(
            state.org_id, state.record_id, state.content_rev, state.writer, refresh=state.refresh,
            stage_deadline_s=state.stage_deadline_s, reuse_prior_attempt=state.reuse_prior_attempt,
            refresh_token=state.refresh_token, **kwargs,
        )
        self.run_id = run_id
        self.started_ms = state.started_ms or self.started_ms
        self._run_store = store

    async def note(self, store: Any, path: str, *, opens: bool) -> None:
        due = await self._run_store.note_key(self.run_id, path)
        if path not in self._seen:
            self._seen.add(path)
            self._keys.append(path)
        if self.past_deadline() or not due:
            return
        await self._flush_from_set(store)

    async def _flush_from_set(self, store: Any) -> None:
        noted = await self._run_store.unflushed(self.run_id)
        await self._merge()
        self._opened = True
        self._unflushed = max(noted, 1)
        await self._write_open(store)
        await self._run_store.mark_flushed(self.run_id, noted)

    async def _merge(self) -> None:
        for path in await self._run_store.keys(self.run_id):
            if path not in self._seen:
                self._seen.add(path)
                self._keys.append(path)

    async def flush(self, store: Any) -> None:
        if await self._run_store.unflushed(self.run_id):
            await self._flush_from_set(store)

    async def finish(self, store: Any) -> None:
        await self._merge()
        await super().finish(store)
