"""Legs of the boot resume on a real store: pods through a TCP proxy each, the real phase functions, real time.

``run_leg`` boots the pods (``tests/support/resume_world.py``), runs a fault against the proxies and returns the world, whose
report counts what the design promises: 0 duplicated, and every connector started unless the leg fails closed by intent.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING, Any

from tests.support.resume_proxy import DelayProxy
from tests.support.resume_world import World

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

LOG = logging.getLogger("resume_claim_it")


async def wait_for_starts(world: World, count: int, timeout: float = 120.0) -> None:
    end = time.monotonic() + timeout
    while sum(len(v) for v in world.runs.values()) < count:
        assert time.monotonic() < end, "the starts the fault waits for never came"
        await asyncio.sleep(0.05)


async def wait_for_publish(world: World, timeout: float = 120.0) -> None:
    end = time.monotonic() + timeout
    while not any(world.published.values()):
        assert time.monotonic() < end, "no start event was ever published"
        await asyncio.sleep(0.02)


async def run_leg(
    ids: list[str],
    *,
    upstream: tuple[str, int],
    make_store: Callable[[int, int], Awaitable[Any]],  # (pod index, proxy port) -> an opened store
    pods: int = 2,
    delay: float = 0.0,
    fault: Callable[[World, list[DelayProxy]], Awaitable[None]] | None = None,
    limit: float = 300.0,
    stagger: float = 0.0,
    **world_kw: Any,  # noqa: ANN401
) -> World:
    proxies = [DelayProxy(upstream[0], upstream[1], delay=delay) for _ in range(pods)]
    async with contextlib.AsyncExitStack() as stack:
        ports = [await stack.enter_async_context(px) for px in proxies]
        defaults = {"consumer_lag": 0.05, "row_lag": 0.1, "run_seconds": 0.5, "graph_read": 0.0, "publish_seconds": 0.0, "init_seconds": 0.0}
        world = World(ids, pods=pods, stagger=stagger, virtual=False, **{**defaults, **world_kw})

        async def open_store(i: int) -> Any:  # noqa: ANN401
            return await make_store(i, ports[i])

        world.open_store = open_store
        with world.patched():
            world.start()
            task = asyncio.create_task(fault(world, proxies)) if fault is not None else None
            world.fault_task = task
            try:
                await world.settle(limit, step=0.5)
                if task is not None:
                    await asyncio.wait_for(task, 30)  # (the world is not done before the fault is)
            finally:
                if task is not None and not task.done():
                    task.cancel()
                await world.close()
    return world


def lose_redeem_replies(make_store: Callable[[int, int], Awaitable[Any]], count: int) -> Callable[[int, int], Awaitable[Any]]:
    """Wrap ``make_store`` so the first ``count`` redeems (over all pods) run on the store and their reply is lost: the caller sees the
    store unavailable, as after a connection reset between the server's commit and the answer."""
    from app.connectors.core.sync.resume_claim import StoreUnavailable

    left = [count]

    async def make(i: int, port: int) -> Any:  # noqa: ANN401
        store = await make_store(i, port)
        real = store.redeem

        async def redeem(connector_id: str, token: str) -> bool:
            result = await real(connector_id, token)
            if left[0] > 0:
                left[0] -= 1
                raise StoreUnavailable
            return result

        store.redeem = redeem
        return store

    return make
