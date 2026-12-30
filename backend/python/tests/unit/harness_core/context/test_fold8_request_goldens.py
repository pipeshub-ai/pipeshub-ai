"""MEM-V2 V1.5 rn5: a run pinned below fold 9 sends what main sent and journals what main journaled.

``fold8_request_goldens.json`` was recorded on main before resolved notes (7c3c9152da) by running this file there
(``python -c "import runpy; runpy.run_path('<this file>', run_name='__record__')"`` from main's ``backend/python``).
Each scenario has the host's text notes (one of them mid-run) and a forced compaction. It is run with the context
compiler at fold 8 and at fold 1, and on the shaped path at fold 8. The golden holds every request's context
digest, the event types and a digest of every event's data. Re-record only from a tree that is main's.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from harness_core.testing.run_spec import minimal_run_spec
from tests.unit.harness_core.context.kernel_support import (
    Host,
    answered,
    compiler,
    looked_up,
)
from tests.unit.harness_core.durable.support import World, scripted

if TYPE_CHECKING:
    from harness_core.context.types import HostBands
    from harness_core.kernel.durable.ports import ModelCall
    from harness_core.kernel.fold import RunState

GOLDEN = Path(__file__).with_name("fold8_request_goldens.json")
SCENARIOS = ("compiler_fold8", "compiler_fold1", "shaped_fold8")


@dataclass
class _NotingHost(Host):
    async def bands(self, call: ModelCall, turn: int, state: RunState) -> HostBands:
        bands = await super().bands(call, turn, state)
        return replace(bands, notes=("Standing: answer in French.", *(("Mid-run note.",) if turn >= 3 else ())))


async def _recorded(scenario: str) -> dict[str, Any]:
    world = World()
    world.admit(text="look it up", spec=minimal_run_spec(max_turns=30, fold_version=1 if scenario.endswith("1") else 8))
    _, port = scripted(*(looked_up(u, f"q{i}") for i, u in enumerate([300] * 5 + [9_000] + [300])), answered())
    kernel = world.kernel(port) if scenario.startswith("shaped") else world.kernel(port, context=compiler(_NotingHost()))
    assert (await world.run(kernel)).status == "completed"
    events = world.events()
    return {
        "digests": [e.data.get("contextDigest") for e in events if e.type == "model.request"],
        "types": [e.type for e in events],
        "dataSha": hashlib.sha256("\n".join(json.dumps(e.data, sort_keys=True) for e in events).encode()).hexdigest(),
    }


@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_rn5_a_run_pinned_below_9_matches_main_s_recorded_requests_and_journal(scenario: str) -> None:
    assert await _recorded(scenario) == json.loads(GOLDEN.read_text(encoding="utf-8"))[scenario]


async def _record_all() -> dict[str, dict[str, Any]]:
    return {scenario: await _recorded(scenario) for scenario in SCENARIOS}


if __name__ == "__record__":
    print(json.dumps(asyncio.run(_record_all()), indent=1, sort_keys=True))
