"""In-process memo of repo resolution for the code-graph routes: a connector's code groups, and whether a person can read a
repo. Both are checked against the permission epochs (``app.services.permissions.epochs``) read from the shared store
before every use, and neither is used more than ``TTL_S`` seconds after the read it came from started.

What it never holds: anything from the caller's token (scopes, connected-app limit), the caller's connector list, or a
per-record verdict of an answer. Those stay live on every call; the cached verdict only decides whether a repo name
resolves, never what content is shown. No epoch store, an unreadable one, or a failed epoch move in this process within
the last ``TTL_S`` turns it off, and so does ``REDIS_MODE=inprocess`` (each process has its own counters, so a move made by
another process never reaches this one) or an epoch read that takes longer than ``EPOCH_READ_BUDGET_S``.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import OrderedDict
from typing import TYPE_CHECKING, Any

from app.services.cache import invalidation_hooks
from app.services.permissions import epochs as epoch_keys
from app.services.redis.connection_provider_factory import default_redis_mode
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


def _ttl() -> float:
    try:
        ttl = float(os.getenv("CODE_REPO_CACHE_TTL_S", "30"))
    except ValueError:
        ttl = 30.0
    # Never past 30 s: epochs.RETIRED_TTL_S assumes no epoch-keyed answer is relied on longer (Node's VERDICT_TTL_MS).
    return min(max(ttl, 0.0), 30.0)


logger = logging.getLogger(__name__)

TTL_S = _ttl()
# One epoch read per resolution; past this the call goes uncached rather than wait for the client's own timeout (Node: EPOCH_READ_TIMEOUT_MS).
EPOCH_READ_BUDGET_S = 0.25
# Repos held across every connector's group list, and verdicts held: a few MB at most per worker.
MAX_REPOS = 50_000
MAX_VERDICTS = 20_000


class _Lru:
    """Entries keyed without the epochs (one per key, replaced when the epochs move), so memory stays bounded."""

    def __init__(self, cap: int, size: Callable[[Any], int] = lambda _v: 1) -> None:
        self.rows: OrderedDict[tuple, tuple[float, tuple, Any]] = OrderedDict()
        self.cap, self.size, self.held = cap, size, 0

    def get(self, key: tuple, stamp: tuple, now: float) -> tuple[bool, Any]:
        hit = self.rows.get(key)
        if hit is None or hit[1] != stamp or now - hit[0] >= TTL_S:
            return False, None
        self.rows.move_to_end(key)
        return True, hit[2]

    def put(self, key: tuple, stamp: tuple, started: float, value: Any) -> None:  # noqa: ANN401
        size = self.size(value)
        if size > self.cap:
            return
        if (old := self.rows.pop(key, None)) is not None:
            self.held -= self.size(old[2])
        self.rows[key] = (started, stamp, value)
        self.held += size
        while self.held > self.cap:
            _, (_, _, dropped) = self.rows.popitem(last=False)
            self.held -= self.size(dropped)


class RepoResolutionCache:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.reset()

    def reset(self) -> None:
        # An empty list still holds a row: weighed as one, so connectors with no code groups cannot grow it without bound.
        self._groups = _Lru(MAX_REPOS, lambda v: max(len(v), 1))
        self._verdicts = _Lru(MAX_VERDICTS)
        self._failures_seen = (invalidation_hooks.epoch_bump_failures(), float("-inf"))
        self._slow_read_logged = False

    def _usable(self, now: float) -> bool:
        if TTL_S <= 0:
            return False
        count = invalidation_hooks.epoch_bump_failures()
        seen, at = self._failures_seen
        if count != seen:
            # A move this process could not make may be one an entry depends on: no entry for a whole TTL.
            self._failures_seen = (count, now)
            return False
        return now - at >= TTL_S

    async def epochs(self, org_id: str, user_id: str, connector_ids: list[str]) -> dict[str, int] | None:
        """The epochs one resolution depends on, read before any load; None means nothing may be served from or stored in the cache."""
        counters = invalidation_hooks.get_permission_epochs()
        # In-process counters are this process's own: the writers in other processes bump theirs (as Node and membership_seq treat it).
        if counters is None or default_redis_mode() == "inprocess" or not self._usable(self.clock()):
            return None
        try:
            keys = [epoch_keys.connector_epoch_key(org_id, c) for c in connector_ids]
            keys.append(epoch_keys.principal_epoch_key(org_id, user_id))
        except ValueError:
            return None
        try:
            values = await asyncio.wait_for(epoch_keys.read_values(counters, keys), EPOCH_READ_BUDGET_S)
        except TimeoutError as exc:
            if not self._slow_read_logged:
                self._slow_read_logged = True
                log_failure(logger, "code_graph.repo_cache.epoch_read_slow", exc, include_error_text=False,
                            level=logging.WARNING, budget_s=EPOCH_READ_BUDGET_S)
            return None  # unknown: this call neither reads nor stores an entry
        return None if values is None else dict(zip(keys, values, strict=True))

    async def groups(self, org_id: str, connector_ids: list[str], epochs: dict[str, int] | None,
                     load: Callable[[list[str]], Awaitable[dict[str, list[Any]]]]) -> dict[str, list[Any]]:
        """Each connector's code groups; user-independent, so shared by everyone who sees the connector. ``load`` reads the
        connectors it is given in one batch: every one uncached, or only the misses."""
        if epochs is None:
            return await load(connector_ids)
        # The limit runs from before the load (and the epochs were read before it): the bound holds however long it takes.
        started = self.clock()
        out: dict[str, list[Any]] = {}
        misses: list[str] = []
        for cid in connector_ids:
            ok, value = self._groups.get((org_id, cid), (epochs[epoch_keys.connector_epoch_key(org_id, cid)],), started)
            if ok:
                out[cid] = value
            else:
                misses.append(cid)
        if misses:
            loaded = await load(misses)  # a load that raises stores nothing: an outage is not an absence
            for cid in misses:
                out[cid] = loaded.get(cid, [])
                self._groups.put((org_id, cid), (epochs[epoch_keys.connector_epoch_key(org_id, cid)],), started, out[cid])
        return out

    async def readable(self, org_id: str, user_id: str, connector_id: str, group_id: str,
                       epochs: dict[str, int] | None, load: Callable[[], Awaitable[bool]]) -> bool:
        """Whether ``user_id`` can read the repo, as ``load`` decides it."""
        if epochs is None:
            return await load()
        stamp = (epochs[epoch_keys.connector_epoch_key(org_id, connector_id)],
                 epochs[epoch_keys.principal_epoch_key(org_id, user_id)])
        key = (org_id, user_id, connector_id, group_id)
        started = self.clock()
        ok, value = self._verdicts.get(key, stamp, started)
        if ok:
            return value
        value = await load()
        self._verdicts.put(key, stamp, started, value)
        return value


CACHE = RepoResolutionCache()
