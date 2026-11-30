"""S2 item 1: what the tier promises while the partitions run, and the controls that prove the checks can fail.

The partitions only read the repo-sized tables: no cold-table read but through ``__missing__`` / ``prefetch`` (a whole-table
read, which asks the cold table directly, is counted as ``bypassed``) and no write (``unit_writes``). And the answer a
remembered absence gives is the right one: a build whose family table is answered "absent" writes other edges.
"""
from __future__ import annotations

import random

import pytest

from app.modules.code_graph import edge_builder as eb
from app.modules.code_graph.partitioned_build import build_partitioned_edges
from app.modules.code_graph.symbol_store import ScratchStore, SpillDict

from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider
from .partition_worlds import GENERATORS, edge_rows, project, whole_build

FAMILIES = sorted(GENERATORS)


async def _partitioned(files, tmp_path, unit_files: int = 2) -> tuple[dict, dict]:
    graph = FakeGraphProvider()
    await project(graph, files)
    store = ScratchStore(str(tmp_path), 2_000)
    try:
        result = await build_partitioned_edges(
            graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph, batch_files=unit_files, partition_files=unit_files,
            scratch=store, scratch_factory=lambda: ScratchStore(str(tmp_path), 2_000))
    finally:
        store.close()
    return dict(edge_rows(graph)), result.store


async def _whole(files) -> dict:
    graph = FakeGraphProvider()
    await project(graph, files)
    return await whole_build(graph)


@pytest.mark.asyncio
@pytest.mark.parametrize("family", FAMILIES)
async def test_the_partitions_read_the_cold_tables_only_through_the_tier_and_write_nothing(family, tmp_path) -> None:
    files = GENERATORS[family](random.Random(7710))
    edges, store = await _partitioned(files, tmp_path)
    assert edges == await _whole(files)
    assert store["unit_writes"] == 0, "a table was written while the partitions ran"
    assert store["rows_late_sets"] == 0
    assert store["cold_reads"] > 0 and store["faults"] > 0, "the cold table was never asked: the tier was not exercised"


# A table read whole while a unit runs costs the repo, once per unit: quadratic. Memos built once per build (namespaces, the
# C# usings, the C include graph) read whole tables too, but once, so what is held to account is that the count does not
# grow with the number of units. Known to grow: the Rust impl-name index, built from every row by each unit's builder
# (edge_builder.py `_ImplNames.of`); strict, so fixing it turns this into a failure that says to remove the mark.
KNOWN_PER_UNIT = {"rust": "_ImplNames.of walks every row once per unit"}


@pytest.mark.asyncio
@pytest.mark.parametrize("family", [pytest.param(f, marks=pytest.mark.xfail(strict=True, reason=KNOWN_PER_UNIT[f]))
                                    if f in KNOWN_PER_UNIT else f for f in FAMILIES])
async def test_no_table_is_read_whole_once_per_unit(family, tmp_path) -> None:
    files = GENERATORS[family](random.Random(7710))
    (tmp_path / "many").mkdir()
    (tmp_path / "one").mkdir()
    _, many = await _partitioned(files, tmp_path / "many", unit_files=1)
    _, one = await _partitioned(files, tmp_path / "one", unit_files=999)
    assert many["bypassed"] <= one["bypassed"], f"{many['bypassed']} whole-table reads in units of one file, {one['bypassed']} in a single unit"


@pytest.mark.asyncio
async def test_a_whole_table_read_during_the_partitions_is_counted(tmp_path, monkeypatch) -> None:
    """Control: a holder that reads a table whole (the cold table directly) while a unit runs trips the counter."""
    real = eb._Builder.link_overrides

    def reads_whole(self, *a, **k) -> object:
        len(self.index.family_by_block)
        return real(self, *a, **k)

    monkeypatch.setattr(eb._Builder, "link_overrides", reads_whole)
    _, store = await _partitioned(GENERATORS["py"](random.Random(7710)), tmp_path)
    assert store["bypassed"] > 0


@pytest.mark.asyncio
async def test_a_write_to_a_table_during_the_partitions_is_counted(tmp_path, monkeypatch) -> None:
    real = eb._Builder.link_overrides

    def writes(self, *a, **k) -> object:
        self.index.file_by_record["a-record"] = "a/path.py"
        return real(self, *a, **k)

    monkeypatch.setattr(eb._Builder, "link_overrides", writes)
    _, store = await _partitioned(GENERATORS["py"](random.Random(7710)), tmp_path)
    assert store["unit_writes"] > 0


@pytest.mark.asyncio
async def test_answering_a_whole_table_absent_changes_the_edges(tmp_path, monkeypatch) -> None:
    """Control for the remembered absence: if ``family_by_block`` answered "absent" for every key, some family's edges would differ
    from the whole build's. (A check that no table can change an answer would pass for any tier, correct or not.)"""
    real = SpillDict.__missing__

    def absent_family(self, key) -> object:
        if self.label == "family_by_block":
            dict.__setitem__(self, key, None)
            return None
        return real(self, key)

    monkeypatch.setattr(SpillDict, "__missing__", absent_family)
    changed = []
    for family in FAMILIES:
        files = GENERATORS[family](random.Random(7710))
        (tmp_path / family).mkdir()
        edges, _ = await _partitioned(files, tmp_path / family)
        if edges != await _whole(files):
            changed.append(family)
    assert changed, "no family's edges depend on the family table: the absence control cannot tell a wrong tier from a right one"
