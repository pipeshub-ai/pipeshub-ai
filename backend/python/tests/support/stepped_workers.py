"""`SteppedWorkers`: a `ScopeSteps` that holds the scope jobs at their step points until a test lets them on.

Passed to a job's constructor (``steps=``), never configured: the product builds its jobs with `scope_steps.NO_STEPS`. A job that reaches a
step waits until the test calls `allow` for that step (or `free`); the test waits for a job to arrive with `arrived`. So a test can hold a
rewrite after the structural commit and before the release (``rewrite.start``), hold it released with roots pending (``rewrite.released``),
or hold a whole-connector back-fill between two pages (``backfill.page``), read the product's answers there, and let the job finish.
"""

from __future__ import annotations

import asyncio
from collections import Counter


class SteppedWorkers:
    def __init__(self, *, held: frozenset[str] | None = None) -> None:
        """``held``: the steps to hold (None: every step)."""
        self._held = held
        self._allowed: Counter[str] = Counter()
        self._free = False
        self._changed = asyncio.Condition()
        self.reached_steps: list[tuple[str, str]] = []

    def _holds(self, step: str) -> bool:
        return not self._free and (self._held is None or step in self._held)

    async def reached(self, step: str, connector_id: str) -> None:
        async with self._changed:
            self.reached_steps.append((step, connector_id))
            self._changed.notify_all()
            if not self._holds(step):
                return
            await self._changed.wait_for(lambda: not self._holds(step) or self._allowed[step] > 0)
            if self._holds(step):
                self._allowed[step] -= 1

    async def arrived(self, step: str, times: int = 1, *, timeout: float = 10.0) -> None:
        """Returns once a job has reached ``step`` ``times`` times in all."""
        async def seen() -> None:
            async with self._changed:
                await self._changed.wait_for(lambda: sum(1 for s, _ in self.reached_steps if s == step) >= times)

        await asyncio.wait_for(seen(), timeout)

    async def allow(self, step: str, times: int = 1) -> None:
        async with self._changed:
            self._allowed[step] += times
            self._changed.notify_all()

    async def free(self) -> None:
        """Hold nothing from now on."""
        async with self._changed:
            self._free = True
            self._changed.notify_all()
