"""A full worker announces a changed advertisement (its engines joined) with a claim that can take no run.

Node reads a worker's features from its claims, and a renewal repeats its claim's, so a worker whose slots are all
busy would never show Node the engines it gained. The claimer then asks for a run above the highest class, which no
run ranks above, on each poll until it holds a run claimed since (that run's renewals name them); only at a Node that
takes ``above``.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from app.harness.worker.claimer import RunClaimer
from harness_core.testing import ManualClock

if TYPE_CHECKING:
    from harness_core.priority import PriorityClass

POLL_S = 0.01


class _Journal:
    """What each claim advertised and the class it asked above; none hands out a run."""

    def __init__(self) -> None:
        self.capabilities = "chat"
        self.claims: list[tuple[str, PriorityClass | None]] = []
        self.sent = asyncio.Event()

    async def claim(
        self, run_id: str | None = None, *, worker_id: str, org_id: str | None = None, above: PriorityClass | None = None
    ) -> None:
        self.claims.append((self.capabilities, above))
        self.sent.set()


class _Driver:
    def request_drain(self) -> None:
        return None


def _full(journal: _Journal, clock: ManualClock, *, node_preempts: bool = True) -> RunClaimer:
    claimer = RunClaimer(
        journal=journal,  # type: ignore[arg-type]
        driver=_Driver(),  # type: ignore[arg-type]
        worker_id="w1",
        slots=1,
        clock=clock,
        idle_poll_s=POLL_S,
        max_idle_poll_s=POLL_S,
    )
    held: dict[str, tuple[Any, float, bool]] = {"chat": ("interactive", clock.monotonic(), False)}
    claimer._held.update(held)  # pyright: ignore[reportPrivateUsage]
    claimer._busy = 1  # pyright: ignore[reportPrivateUsage]
    claimer._node_preempts = node_preempts  # pyright: ignore[reportPrivateUsage]
    return claimer


async def _engines_join(journal: _Journal, claimer: RunClaimer, clock: ManualClock) -> None:
    clock.advance(1)
    journal.capabilities = "chat+engines"
    claimer.capabilities_changed()
    await asyncio.sleep(POLL_S * 10)


async def test_a_full_worker_announces_the_engines_above_the_highest_class_until_it_claims_since() -> None:
    clock = ManualClock()
    journal = _Journal()
    claimer = _full(journal, clock)
    claimer.start()
    try:
        await asyncio.sleep(POLL_S * 10)
        assert journal.claims == [], "a full worker with nothing new to say claims nothing"

        await _engines_join(journal, claimer, clock)
        assert len(journal.claims) >= 2, "announced on each poll, inside Node's sighting window"
        assert set(journal.claims) == {("chat+engines", "interactive")}

        clock.advance(1)
        claimer._held["engine"] = ("interactive", clock.monotonic(), True)  # pyright: ignore[reportPrivateUsage]
        _ = claimer._held.pop("chat")  # pyright: ignore[reportPrivateUsage]
        await asyncio.sleep(POLL_S * 3)
        journal.claims.clear()
        await asyncio.sleep(POLL_S * 10)
        assert journal.claims == [], "a run claimed since renews with the engines named"
    finally:
        await claimer.stop()


async def test_a_full_worker_at_a_node_that_takes_no_above_claims_nothing() -> None:
    clock = ManualClock()
    journal = _Journal()
    claimer = _full(journal, clock, node_preempts=False)
    claimer.start()
    try:
        await _engines_join(journal, claimer, clock)
        assert journal.claims == [], "a plain claim could hand a full worker a run it has no slot for"
    finally:
        await claimer.stop()


async def test_a_worker_with_a_free_slot_names_the_engines_in_its_next_poll() -> None:
    clock = ManualClock()
    journal = _Journal()
    claimer = _full(journal, clock)
    claimer._busy = 0  # pyright: ignore[reportPrivateUsage]
    claimer._held.clear()  # pyright: ignore[reportPrivateUsage]
    claimer.start()
    try:
        await _engines_join(journal, claimer, clock)
        assert ("chat+engines", None) in journal.claims
        assert all(above is None for _, above in journal.claims), "a free slot polls as it always does"
    finally:
        await claimer.stop()
