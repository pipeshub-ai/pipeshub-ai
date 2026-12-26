"""The governor with static record limits reproduces, limit for limit, what it did before adaptive record concurrency existed."""
from __future__ import annotations

import json

import pytest

from app.services.resource_governor.committed_memory import NoCommittedMemory
from app.services.resource_governor.controller import ResourceGovernor

from .static_golden_trace import FIXTURE, SCENARIOS, inputs_digest, replay

GOLDEN = json.loads(FIXTURE.read_text())


def _static_governor(**kwargs) -> ResourceGovernor:
    """A governor built the way the indexing service builds one when the mode resolves to static."""
    governor = ResourceGovernor(record_sources=None, **kwargs)
    governor._committed = NoCommittedMemory()  # the ledger (committed_memory) did not exist at the base commit; test_committed_memory* pin it
    assert governor.record_mode == "static"
    return governor


def test_the_fixture_was_recorded_from_the_inputs_this_script_describes() -> None:
    assert GOLDEN["inputs_digest"] == inputs_digest()
    assert GOLDEN["base_commit"].startswith("83b571f859")


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", SCENARIOS, ids=[s[0] for s in SCENARIOS])
async def test_static_matches_base(scenario, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOVERNOR_MEMORY_RESERVATION", "off")  # the reservation did not exist at the base commit
    got = await replay(*scenario, make_governor=_static_governor)
    assert got == GOLDEN["scenarios"][scenario[0]]
