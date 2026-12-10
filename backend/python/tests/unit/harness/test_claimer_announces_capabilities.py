"""A full worker announces a changed advertisement (its engines joined) with a claim that can take no run.

Node reads a worker's features from its claims, and a renewal repeats its claim's, so a worker whose slots are all
busy would never show Node the engines it gained. The claimer then asks for a run above the highest class, which no
run ranks above, on each poll until it holds a run whose claim was sent since (that run's renewals name them); only
at a Node that names ``capability_announcements``, whose queue hands such a claim no run. Under any other Node a full
worker waits for a free slot, whose next claim names them. The tests wait for the claimer's polls, never for wall time.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from app.harness.worker.claimer import RunClaimer
from harness_core.journal.types import Claim
from harness_core.testing import ManualClock
from harness_core.testing.run_spec import minimal_run_spec

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness_core.journal.types import AttemptToken
    from harness_core.priority import PriorityClass

POLL_S = 0.01
# A safety net only: a passing test returns as soon as the polls it waits for have run.
WAIT_S = 10.0


class _Polls:
    """The claimer's idle waits, counted: a test waits for polls to pass, not for time to."""

    def __init__(self) -> None:
        self.count = 0
        self._ticked = asyncio.Event()

    async def sleep(self, seconds: float) -> None:
        self.count += 1
        self._ticked.set()
        await asyncio.sleep(seconds)

    async def after(self, polls: int) -> None:
        """Returns once ``polls`` more idle waits have begun: the claimer went round its loop that often."""
        target = self.count + polls
        async with asyncio.timeout(WAIT_S):
            while self.count < target:
                self._ticked.clear()
                _ = await self._ticked.wait()

    async def until(self, condition: Callable[[], bool]) -> None:
        async with asyncio.timeout(WAIT_S):
            while not condition():
                await self.after(1)


class _Journal:
    """What each claim advertised and the class it asked above; none hands out a run unless ``run`` is set, and then
    only once ``answer`` is set (a claim still at Node)."""

    def __init__(self) -> None:
        self.capabilities = "chat"
        self.claims: list[tuple[str, PriorityClass | None]] = []
        self.run: Claim | None = None
        self.sent = asyncio.Event()
        self.answer = asyncio.Event()

    async def claim(
        self, run_id: str | None = None, *, worker_id: str, org_id: str | None = None, above: PriorityClass | None = None
    ) -> Claim | None:
        self.claims.append((self.capabilities, above))
        run, self.run = self.run, None
        if run is None:
            return None
        self.sent.set()
        _ = await self.answer.wait()
        return run

    def forget(self, token: AttemptToken) -> None:
        return None

    async def release(self, token: AttemptToken, *, reason: str) -> None:
        return None


class _Driver:
    """A claimed run holds its slot until the drain."""

    def __init__(self) -> None:
        self._drained = asyncio.Event()

    async def run_claimed(self, claim: Claim, *, claim_sent_at: float) -> SimpleNamespace:
        _ = await self._drained.wait()
        return SimpleNamespace(status="yielded", reason="drain")

    def request_drain(self) -> None:
        self._drained.set()


def _claimer(journal: _Journal, clock: ManualClock, polls: _Polls) -> RunClaimer:
    return RunClaimer(
        journal=journal,  # type: ignore[arg-type]
        driver=_Driver(),  # type: ignore[arg-type]
        worker_id="w1",
        slots=1,
        clock=clock,
        idle_poll_s=POLL_S,
        max_idle_poll_s=POLL_S,
        sleep=polls.sleep,
    )


def _full(journal: _Journal, clock: ManualClock, polls: _Polls, *, node_announces: bool = True) -> RunClaimer:
    claimer = _claimer(journal, clock, polls)
    held: dict[str, tuple[Any, float, bool]] = {"chat": ("interactive", clock.monotonic(), False)}
    claimer._held.update(held)  # pyright: ignore[reportPrivateUsage]
    claimer._busy = 1  # pyright: ignore[reportPrivateUsage]
    claimer._node_announces = node_announces  # pyright: ignore[reportPrivateUsage]
    return claimer


def _engines_join(journal: _Journal, claimer: RunClaimer, clock: ManualClock) -> None:
    clock.advance(1)
    journal.capabilities = "chat+engines"
    claimer.capabilities_changed()


def _announcements(journal: _Journal) -> list[tuple[str, PriorityClass | None]]:
    return [c for c in journal.claims if c[1] is not None]


async def test_a_full_worker_announces_the_engines_above_the_highest_class_until_it_claims_since() -> None:
    clock, journal, polls = ManualClock(), _Journal(), _Polls()
    claimer = _full(journal, clock, polls)
    claimer.start()
    try:
        await polls.after(3)
        assert journal.claims == [], "a full worker with nothing new to say claims nothing"

        _engines_join(journal, claimer, clock)
        await polls.until(lambda: len(journal.claims) >= 2)
        assert set(journal.claims) == {("chat+engines", "interactive")}, "announced on each poll, inside the window"

        clock.advance(1)
        claimer._held["engine"] = ("interactive", clock.monotonic(), True)  # pyright: ignore[reportPrivateUsage]
        _ = claimer._held.pop("chat")  # pyright: ignore[reportPrivateUsage]
        await polls.after(1)
        journal.claims.clear()
        await polls.after(3)
        assert journal.claims == [], "a run claimed since renews with the engines named"
    finally:
        await claimer.stop()


async def test_a_claim_sent_before_the_engines_joined_does_not_end_the_announcement() -> None:
    """The run's claim left with the old advertisement and was answered after the change: its renewals still name
    the old features, so the worker, now full, goes on announcing."""
    clock, journal, polls = ManualClock(), _Journal(), _Polls()
    journal.run = Claim(
        run_id="run-chat",
        org_id="org-1",
        session_id="ses-1",
        stream_id="ses-1",
        attempt_id="att-1",
        attempt=1,
        fence=1,
        lease_ms=60_000,
        last_seq=0,
        spec=minimal_run_spec(),
        input_text="hello",
        priority_class="interactive",
    )
    claimer = _claimer(journal, clock, polls)
    claimer.start()
    try:
        async with asyncio.timeout(WAIT_S):
            _ = await journal.sent.wait()
        _engines_join(journal, claimer, clock)
        clock.advance(1)
        journal.answer.set()

        await polls.until(lambda: bool(_announcements(journal)))
        assert journal.claims[0] == ("chat", None), "the run's claim named the old features"
        assert _announcements(journal)[-1] == ("chat+engines", "interactive")
    finally:
        await claimer.stop()


async def test_a_full_worker_at_a_node_without_capability_announcements_waits_for_a_free_slot() -> None:
    clock, journal, polls = ManualClock(), _Journal(), _Polls()
    claimer = _full(journal, clock, polls, node_announces=False)
    claimer.start()
    try:
        _engines_join(journal, claimer, clock)
        await polls.after(3)
        assert journal.claims == [], "that Node could hand a full worker a run it has no slot for"

        _ = claimer._held.pop("chat")  # pyright: ignore[reportPrivateUsage]
        claimer._busy = 0  # pyright: ignore[reportPrivateUsage]
        claimer.wake()
        await polls.until(lambda: ("chat+engines", None) in journal.claims)
    finally:
        await claimer.stop()


async def test_a_worker_with_a_free_slot_names_the_engines_in_its_next_poll() -> None:
    clock, journal, polls = ManualClock(), _Journal(), _Polls()
    claimer = _claimer(journal, clock, polls)
    claimer.start()
    try:
        _engines_join(journal, claimer, clock)
        await polls.until(lambda: ("chat+engines", None) in journal.claims)
        assert _announcements(journal) == [], "a free slot polls as it always does"
    finally:
        await claimer.stop()
