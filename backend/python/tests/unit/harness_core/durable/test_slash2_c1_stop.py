"""SLASH2 C1 ``/stop``, the workers' half: Node journals the same cancel the Stop button does (Node's
``slash2-c1-run-commands-conformance.test.ts``); the loop kernel and the engine kernel (opencode, Codex and
Claude Code runs) each end the run ``cancelled`` with exactly one ``run.cancelled``. Each engine adapter's own
interrupt is the engine contract's cf8, which every adapter lane runs."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from harness_core.journal.types import Complete, Yield
from harness_core.testing.engines.durable import EngineWorld

from .support import RUN, World, reply, scripted
from .test_ux3_prompt_cancel import (  # pyright: ignore[reportPrivateUsage]
    SAFETY_S,
    _HangingModel,
    _Wake,
)

if TYPE_CHECKING:
    from harness_core.journal.memory import InMemoryJournal
    from harness_core.journal.types import CommitReceipt, CommitRequest


async def test_slash2_c1_stop_mid_turn_on_the_loop() -> None:
    world = World()
    world.admit()
    model, wake = _HangingModel(), _Wake()
    running = asyncio.create_task(world.run(world.kernel(model, cancel_wakeup=wake)))  # type: ignore[arg-type]
    await asyncio.wait_for(model.started.wait(), SAFETY_S)
    world.journal.request_cancel(RUN)
    wake.fired.set()
    assert (await asyncio.wait_for(running, SAFETY_S)).status == "cancelled"
    assert len(world.events("run.cancelled")) == 1


async def test_slash2_c1_stop_mid_turn_on_an_engine() -> None:
    world = EngineWorld()
    world.admit("run-slash2", "hold\nsay never")
    attempt = asyncio.ensure_future(world.attempt("run-slash2"))
    await asyncio.wait_for(world.gateway.holding.wait(), SAFETY_S)
    world.journal.request_cancel("run-slash2")
    world.wakeup.wake("run-slash2")
    disposition = await asyncio.wait_for(attempt, SAFETY_S)
    world.gateway.release()
    assert disposition.status == "cancelled"
    assert world.types("run-slash2").count("run.cancelled") == 1


def _stop_just_before(journal: InMemoryJournal, run_id: str, transition: type) -> None:
    """The person's Stop reaches Node after the kernel last read the journal and before its commit of ``transition``."""
    commit = journal.commit

    async def stopped_first(request: CommitRequest) -> CommitReceipt:
        if isinstance(request.transition, transition):
            journal.request_cancel(run_id)
        return await commit(request)

    journal.commit = stopped_first  # type: ignore[method-assign]


@pytest.mark.parametrize("transition", [Yield, Complete])
async def test_a_stop_that_overtakes_the_loops_commit_ends_the_run_stopped_not_failed(transition: type) -> None:
    world = World()
    world.admit()
    _, port = scripted(reply("", ("lookup", {"q": "a"})), reply("done"))
    kernel = world.kernel(port)
    if transition is Yield:
        world.on_read = lambda _: kernel.request_drain()
    _stop_just_before(world.journal, RUN, transition)
    assert (await world.run(kernel)).status == "cancelled"
    assert world.journal.status(RUN) == "cancelled"
    assert len(world.events("run.cancelled")) == 1 and not world.events("run.failed")


async def test_a_stop_that_overtakes_an_engines_commit_ends_the_run_stopped_not_failed() -> None:
    world = EngineWorld()
    world.admit("run-slash2", "say done")
    _stop_just_before(world.journal, "run-slash2", Complete)
    disposition = await asyncio.wait_for(world.attempt("run-slash2"), SAFETY_S)
    assert disposition.status == "cancelled"
    assert world.types("run-slash2").count("run.cancelled") == 1 and "run.failed" not in world.types("run-slash2")
