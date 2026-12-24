"""QA-23 (CG-23, TSC-G3): the toolset instance list race across replicas (R2 F21's remaining window).

Two replicas hold two process locks, so only the store can keep both writes: when both read the list before either
writes, a read-then-write drops the earlier one's instance. The instance write is the store's compare-and-set
(``update_config``), which applies the later write again to what the earlier one stored. A barrier per read rank holds
the replicas' reads until both are there, until the first write lands, so the race is forced and a lost compare-and-set
may read again freely.
"""

from __future__ import annotations

import asyncio
import contextlib

from tests.unit.api.routes.test_toolset_instances_race import (
    INSTANCES,
    KvConfig,
    _as_admin_of,
    _request,
)


class ReplicaKv(KvConfig):
    """Two replicas, each with its own process lock (none is shared), meet read by read: a replica's first list read
    waits for the other's first, its second for the other's second, and so on, so each replica's load and fresh read
    meet the other's and both read before either writes. Once a write has landed nothing is held any more: a
    compare-and-set that lost reads again on its own, as many times as it needs."""

    def __init__(self) -> None:
        super().__init__([])
        self.rounds: list[asyncio.Barrier] = []
        self.reads: dict[asyncio.Task, int] = {}
        self.written = False

    async def get_config(self, key: str, default: object = None, use_cache: bool = False, **kwargs: object) -> object:
        value = await super().get_config(key, default, use_cache, **kwargs)
        if key == INSTANCES and not self.written:
            task = asyncio.current_task()
            rank = self.reads.get(task, 0)
            self.reads[task] = rank + 1
            while len(self.rounds) <= rank:
                self.rounds.append(asyncio.Barrier(2))
            with contextlib.suppress(asyncio.BrokenBarrierError):  # released by the first write
                await self.rounds[rank].wait()
        return value

    async def set_config(self, key: str, value: object) -> bool:
        stored = await super().set_config(key, value)
        if key == INSTANCES and not self.written:
            self.written = True
            for held in self.rounds:
                await held.abort()
        return stored


async def test_qa23_6_two_replicas_creating_at_once_keep_both_instances() -> None:
    """Both replicas read the list before either writes. The write goes through the store's compare-and-set, so the
    later one is applied again to the list the earlier one stored and both instances are kept. A read-then-write
    loses the first replica's instance."""
    from app.api.routes.toolsets import create_toolset_instance

    config = ReplicaKv()
    with _as_admin_of("org-a"):
        await asyncio.wait_for(asyncio.gather(
            create_toolset_instance(_request("Calc one"), config_service=config),
            create_toolset_instance(_request("Calc two"), config_service=config),
        ), timeout=10)
    assert sorted(i["instanceName"] for i in config.instances()) == ["Calc one", "Calc two"]
    assert config.written and all(n >= 1 for n in config.reads.values()), "both replicas read before the first write"
