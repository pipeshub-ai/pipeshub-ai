"""A unit stops taking files as soon as its facts allowance is spent, also in the middle of a chunk of files read together.

The facts of ``_LOAD_CHUNK`` files are read at a time while a unit is filled. The loop that took the files into the unit went on through the
rest of the chunk after the allowance was spent, so a unit could hold up to a whole chunk past what the reservation allows.
"""
from __future__ import annotations

import random

import pytest

from app.modules.code_graph import partitioned_build as pb
from app.modules.code_graph.build_budget import BuildBudget

from .conftest import FakeGraphProvider
from .partition_worlds import GENERATORS, GROUP_ID, ORG_ID, project

ALLOWANCE = 3000           # bytes of facts: a few of this world's files


class _Plenty:
    def available(self) -> int:
        return 1 << 40


async def _nosleep(_: float) -> None:
    return None


@pytest.mark.asyncio
async def test_a_unit_holds_at_most_one_file_past_the_allowance(monkeypatch) -> None:
    graph = FakeGraphProvider()
    await project(graph, GENERATORS["py"](random.Random(7700)))
    monkeypatch.setattr(pb, "_ALLOWANCE_FLOOR_DIVISOR", 1)           # the allowance is the floor: a constant
    budget = BuildBudget(source=_Plenty(), sleep=_nosleep, floor_bytes=ALLOWANCE, unit_fraction=1e-12)
    budget.admit(1 << 40)
    units: list[tuple[int, int]] = []
    real = budget.sizer.observe

    def spy(files: int, nbytes: int) -> None:
        units.append((files, nbytes))
        real(files, nbytes)

    monkeypatch.setattr(budget.sizer, "observe", spy)
    await pb.build_partitioned_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph,
                                     batch_files=64, partition_files=64, budget=budget)
    assert units
    for files, nbytes in units:
        if files > 1:                       # the files but the last one fit the allowance: the last is the one it ran out on
            assert nbytes - nbytes // files <= ALLOWANCE, (files, nbytes, units)
