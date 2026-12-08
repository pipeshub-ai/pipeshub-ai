"""An event loop on virtual time and an in-memory bucket store, for the rate bucket's admitter tests.

The loop advances its clock to the next timer instead of sleeping, so a 300 s scenario takes milliseconds and every ``sleep``,
``wait_for`` and ``loop.time()`` in the code under test agrees on one clock. The store runs ``rate_bucket_ops.step`` (the
reference of the Lua text) on that clock, so a "process" is a ``RateBucket`` over its own ``FakeEngine`` of the one store.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from app.services.llm_gateway import rate_bucket as rb
from app.services.llm_gateway import rate_bucket_ops as ops

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

START_US = 1_700_000_000_000_000


class VirtualClockLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        super().__init__()
        self._vt = 0.0
        real = self._selector.select

        def select(timeout: float | None = None) -> Any:  # noqa: ANN401
            if timeout is None or timeout > 0:
                self._vt += timeout or 0.0
            return real(0)

        self._selector.select = select  # type: ignore[method-assign]

    def time(self) -> float:
        return self._vt


def run_virtual(main: Callable[[], Awaitable[Any]]) -> Any:  # noqa: ANN401
    """Run ``main()`` to completion on a fresh virtual-time loop, which is also the home loop of the rate bucket."""
    loop = VirtualClockLoop()
    rb.set_home_loop(loop)
    try:
        return loop.run_until_complete(main())
    finally:
        rb.set_home_loop(None)
        loop.close()


class FakeStore:
    """One shared bucket state on the loop's clock."""

    def __init__(self) -> None:
        self.state = ops.BucketState()
        self.down = False
        self.responses: list[Any] = []  # scripted replies (rb.Reply or Exception) served before the real rules
        self.log: list[tuple[float, str, str]] = []
        self.in_flight: dict[str, int] = {}
        self.max_in_flight: dict[str, int] = {}
        self.calls_by_op: dict[str, int] = {}

    def now_us(self) -> float:
        return START_US + asyncio.get_running_loop().time() * 1e6


class FakeEngine:
    def __init__(self, store: FakeStore, *, batch_writes: bool = False, latency_s: float = 0.002) -> None:
        self.store = store
        self.batch_writes = batch_writes
        self.latency_s = latency_s

    async def call(self, key: rb.BucketKey, args: dict[str, str]) -> rb.Reply:
        st, member, op = self.store, args["member"], args["op"]
        counted = op == "ADMIT"
        if counted:
            st.in_flight[member] = st.in_flight.get(member, 0) + 1
            st.max_in_flight[member] = max(st.max_in_flight.get(member, 0), st.in_flight[member])
        try:
            await asyncio.sleep(self.latency_s)
            st.calls_by_op[op] = st.calls_by_op.get(op, 0) + 1
            st.log.append((asyncio.get_running_loop().time(), member, op))
            if st.down:
                raise ConnectionError("store down")
            if st.responses:
                item = st.responses.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item  # type: ignore[no-any-return]
            st.state, raw = ops.step(st.state, args, None, st.now_us())
            return rb.parse_reply(raw)
        finally:
            if counted:
                st.in_flight[member] -= 1


def make_bucket(
    store: FakeStore, member: str, limits: rb.RateLimits | None = rb.RateLimits(tpm=200_000), *, batch_writes: bool = False,
    registry: rb.LimitsRegistry | None = None, key: rb.BucketKey = rb.BucketKey("fake"), sleeps: list[float] | None = None,
) -> rb.RateBucket:  # fmt: skip
    registry = registry or rb.LimitsRegistry()
    registry.set(key, limits)

    async def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)
        await asyncio.sleep(seconds)

    return rb.RateBucket(
        key, FakeEngine(store, batch_writes=batch_writes), registry, member=member, sleep=sleep,
        clock=asyncio.get_running_loop().time,
    )  # fmt: skip
