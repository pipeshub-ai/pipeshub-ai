"""A unit stops taking files as soon as its facts allowance is spent, also in the middle of a chunk of files read together.

The facts of ``_LOAD_CHUNK`` files are read at a time while a unit is filled. The loop that took the files into the unit went on through the
rest of the chunk after the allowance was spent, so a unit could hold up to a whole chunk past what the reservation allows.
"""
from __future__ import annotations

import random
from typing import TYPE_CHECKING

import pytest

from app.modules.code_graph import partitioned_build as pb
from app.modules.code_graph.build_budget import BuildBudget

from .conftest import FakeGraphProvider
from .partition_worlds import GENERATORS, GROUP_ID, ORG_ID, prepass_build, project

if TYPE_CHECKING:
    from collections.abc import Iterator

ALLOWANCE = 3000           # bytes of facts: a few of this world's files


@pytest.fixture(autouse=True)
def _release_reservations() -> Iterator[None]:
    """A budget's reservation lives in a process-wide ledger: the ones these tests make are given back."""
    from app.modules.code_graph import build_budget
    before = dict(build_budget._LEDGER)
    yield
    for owner in set(build_budget._LEDGER) - set(before):
        build_budget._LEDGER.pop(owner, None)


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


@pytest.mark.asyncio
async def test_the_facts_of_files_handed_to_the_next_unit_are_not_held_by_this_one(monkeypatch, tmp_path) -> None:
    """The facts of a chunk of files are read together; the files the allowance had no room for are the next unit's, so what was pinned for
    them is released at once and not kept until this unit ends."""
    from app.modules.code_graph.symbol_store import SpillDict

    graph = FakeGraphProvider()
    await project(graph, GENERATORS["py"](random.Random(7700)))
    monkeypatch.setattr(pb, "_ALLOWANCE_FLOOR_DIVISOR", 1)
    budget = BuildBudget(source=_Plenty(), sleep=_nosleep, floor_bytes=6000, unit_fraction=1e-12)    # room for a few of the 14 files
    budget.admit(1 << 40)
    unit_blocks: list[set[str]] = [set()]
    real_work = pb._work

    def work(index, records) -> list:
        unit_blocks[0] = {b for r in records for b in (index.blocks_by_record[r] or ())}
        return real_work(index, records)

    giants: set[str] = set()                       # a file whose facts alone exceed the allowance is read for its own steps
    real_import_work = pb.import_work

    def import_work(index, record_id) -> list:
        giants.update(index.blocks_by_record[record_id] or ())
        return real_import_work(index, record_id)

    held_beyond: list[int] = []
    real_unpin = SpillDict.unpin_all

    def unpin_all(self) -> None:
        if self._pinned:
            held_beyond.append(len(set(self._pinned) - unit_blocks[0] - giants))
        real_unpin(self)

    monkeypatch.setattr(pb, "_work", work)
    monkeypatch.setattr(pb, "import_work", import_work)
    monkeypatch.setattr(SpillDict, "unpin_all", unpin_all)
    await prepass_build(graph, 64, 64, spill_dir=str(tmp_path), cache_bytes=2_000, budget=budget)
    assert held_beyond and max(held_beyond) == 0, held_beyond
