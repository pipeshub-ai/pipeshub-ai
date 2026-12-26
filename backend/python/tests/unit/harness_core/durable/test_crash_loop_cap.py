"""The crash-loop cap: one rule for the loop kernel, the engine kernel and a failed assembly.

``Claim.attempt`` counts claims since the run last settled. A kernel checks before it runs an attempt, the driver after
an assembly fails, so they compare different counts; ``attempts_exhausted`` names the count each passes.
"""

from __future__ import annotations

import pytest

from harness_core.kernel.durable.driver import MAX_ATTEMPTS, attempts_exhausted

from .support import RUN, World, reply, scripted


@pytest.mark.parametrize(
    ("ended", "exhausted"),
    [(MAX_ATTEMPTS - 1, False), (MAX_ATTEMPTS, True), (MAX_ATTEMPTS + 1, True)],
)
def test_the_cap_is_reached_when_max_attempts_have_ended(ended: int, exhausted: bool) -> None:
    assert attempts_exhausted(ended, MAX_ATTEMPTS) is exhausted
    assert attempts_exhausted(ended) is exhausted


def test_the_cap_follows_the_configured_maximum() -> None:
    assert not attempts_exhausted(0, 1)
    assert attempts_exhausted(1, 1)


@pytest.mark.parametrize(
    ("attempt", "status"),
    [(MAX_ATTEMPTS - 1, "completed"), (MAX_ATTEMPTS, "completed"), (MAX_ATTEMPTS + 1, "quarantined")],
)
async def test_the_loop_runs_max_attempts_and_quarantines_the_claim_after_them(attempt: int, status: str) -> None:
    world = World()
    world.admit()
    for _ in range(attempt - 1):
        dead = await world.journal.claim(RUN, worker_id="dead")
        assert dead is not None
        world.expire()
    claim = await world.claim()
    assert claim.attempt == attempt
    _, port = scripted(reply("done"))
    disposition = await world.kernel(port).run_claimed(claim)
    assert disposition.status == status
    if status == "quarantined":
        assert world.events("run.quarantined")[0].data == {"attempts": attempt, "lastErrorType": "crash_loop"}
        assert port.calls == []
