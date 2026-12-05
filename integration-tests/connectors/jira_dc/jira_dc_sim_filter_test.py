# pyright: ignore-file

"""
Jira Data Center on the simulator – sync filters and indexing filters
=====================================================================

One connector; each test sets its filters (the connector is turned off to take them, and turning it on again syncs),
then checks that every probed person lists exactly what Jira lets them browse within those filters, and that nothing
outside them is live (jdc_sim_world.py: MISSING and STALE). Narrowing a filter must remove what it now leaves out,
widening it must bring that back. The connector offers no JQL filter: its sync filters are project keys and the
created and modified dates.

  TC-JDCSIM-FIL-001  Project keys: one project, then two, then every project but the first (in, in, not_in)
  TC-JDCSIM-FIL-002  The project in full, then created after a cut, then modified before a cut: strict xfail,
                     parent-outside-date-filter
  TC-JDCSIM-IDX-001  Manual indexing: everything synced, nothing queued; an issue indexed on demand leaves that state
  TC-JDCSIM-IDX-002  Issue indexing off: issues synced, not indexed, attachments queued; then attachment indexing off
"""

from __future__ import annotations

import asyncio
import time

import pytest
from connectors.jira_dc.jdc_sim_world import (
    MANUAL_INDEXING,
    JiraDcSimWorld,
    KnownBug,
    World,
    _patient,
    date_filter,
    list_filter,
    raise_known,
)

# Indexing statuses a record has when the connector asked for it not to be indexed.
NOT_INDEXED = {"AUTO_INDEX_OFF"}


def _projects(world: World) -> list[str]:
    """Projects with issues, smallest first (so the first two are cheap to sync)."""
    sizes: dict[str, int] = {}
    for t in world.issues.values():
        sizes[t["project"]] = sizes.get(t["project"], 0) + 1
    return sorted(sizes, key=lambda k: (sizes[k], k))


def _gap_cut(times: list[int]) -> int | None:
    """The middle of the widest gap between two neighbouring times, at least an hour wide, with issues on both sides
    in reasonable numbers: no issue sits within a minute of it (the connector's JQL dates are to the minute)."""
    ts = sorted(t for t in times if t)
    best, cut = 0, None
    lo, hi = len(ts) // 5, len(ts) - len(ts) // 5
    for a, b in zip(ts[lo:hi], ts[lo + 1:hi + 1]):
        if b - a > best:
            best, cut = b - a, (a + b) // 2
    return cut if best >= 3600 * 1000 else None


async def _apply(w: JiraDcSimWorld, **kwargs) -> None:
    if w.connector_id:
        outcome = await w.set_filters(**kwargs)
    else:
        outcome = await w.start(**kwargs)
    assert str(outcome).lower() == "succeeded", f"the sync that applied the filters ended {outcome!r}"


def _off(*names: str, manual: bool = False) -> dict:
    values = {n: {"operator": "is", "type": "boolean", "value": False} for n in names}
    values["enable_manual_sync"] = {"operator": "is", "type": "boolean", "value": manual}
    return {"values": values}


@pytest.mark.integration
@pytest.mark.jira_dc_sim
@pytest.mark.asyncio(loop_scope="session")
class TestJiraDcSimFilters:

    async def test_tc_jdcsim_fil_001_project_keys(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        first, second = _projects(World.read(w.sim))[:2]
        await _apply(w, filters={"project_keys": list_filter("in", [first])}, scope=lambda t: t["project"] == first)
        await w.assert_matches_source(f"TC-JDCSIM-FIL-001 project {first}")
        await _apply(w, filters={"project_keys": list_filter("in", [first, second])},
                     scope=lambda t: t["project"] in (first, second))
        await w.assert_matches_source(f"TC-JDCSIM-FIL-001 projects {first}, {second}")
        await _apply(w, filters={"project_keys": list_filter("not_in", [first])}, scope=lambda t: t["project"] != first)
        await w.assert_matches_source(f"TC-JDCSIM-FIL-001 every project but {first}")
        raise_known(w)

    @pytest.mark.xfail(strict=True, raises=KnownBug, reason="parent-outside-date-filter")
    async def test_tc_jdcsim_fil_002_dates(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        world = World.read(w.sim)
        project = _projects(world)[-1]
        issues = [world.issues[i] for i in world.project_issues(project)]
        created_cut = _gap_cut([t["created_ms"] for t in issues])
        modified_cut = _gap_cut([t["updated_ms"] for t in issues])
        if created_cut is None or modified_cut is None:
            pytest.skip(f"no hour-wide gap in the dates of {project}")
        keys = {"project_keys": list_filter("in", [project])}
        # The project in full first: a date filter applied to a connector that holds the parents leaves them out.
        await _apply(w, filters=keys, scope=lambda t: t["project"] == project)
        await w.assert_matches_source(f"TC-JDCSIM-FIL-002 {project}")
        await _apply(w, filters={**keys, "created": date_filter(after=created_cut)},
                     scope=lambda t: t["project"] == project and t["created_ms"] > created_cut)
        await w.assert_matches_source(f"TC-JDCSIM-FIL-002 {project} created after {created_cut}")
        await _apply(w, filters={**keys, "modified": date_filter(before=modified_cut)},
                     scope=lambda t: t["project"] == project and t["updated_ms"] < modified_cut)
        await w.assert_matches_source(f"TC-JDCSIM-FIL-002 {project} modified before {modified_cut}")
        raise_known(w)

    async def test_tc_jdcsim_idx_001_manual_indexing(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        project = _projects(World.read(w.sim))[0]
        await _apply(w, filters={"project_keys": list_filter("in", [project])}, indexing=MANUAL_INDEXING,
                     scope=lambda t: t["project"] == project)
        await w.assert_matches_source(f"TC-JDCSIM-IDX-001 {project}, manual indexing")
        records = await w.records()
        queued = sorted({(r["type"], r["indexing"]) for r in records if r["indexing"] not in NOT_INDEXED})
        assert not queued, f"manual indexing, yet records were queued for indexing: {queued}"
        ticket = next(r for r in records if r["type"] == "TICKET")
        _patient(lambda: w.client.reindex_record(ticket["id"]))
        deadline = time.monotonic() + 120
        while (await w.record_of(ticket["ext"]))["indexing"] in NOT_INDEXED:
            assert time.monotonic() < deadline, f"{ticket['name']} was never queued after indexing it on demand"
            await asyncio.sleep(5)
        others = [r for r in await w.records() if r["id"] != ticket["id"] and r["indexing"] not in NOT_INDEXED]
        assert not others, f"indexing one record on demand queued others: {others[:5]}"
        raise_known(w)

    async def test_tc_jdcsim_idx_002_kinds_not_indexed(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        world = World.read(w.sim)
        project = next(p for p in _projects(world) if any(world.issues[i]["files"] for i in world.project_issues(p)))
        keys = {"project_keys": list_filter("in", [project])}
        for off, label in ((("issues",), "issues"), (("issue_attachments",), "attachments")):
            w.remove()  # a new connector: records the last one wrote keep the indexing state they were written with
            await _apply(w, filters=keys, indexing=_off(*off), scope=lambda t: t["project"] == project)
            await w.assert_matches_source(f"TC-JDCSIM-IDX-002 {project}, {label} not indexed")
            records = await w.records()
            skipped = "TICKET" if label == "issues" else "FILE"
            mine = [r for r in records if r["type"] == skipped]
            others = [r for r in records if r["type"] != skipped]
            assert mine and others, f"{project} synced no {skipped} or nothing else: {len(mine)}, {len(others)}"
            wrong = [(r["name"], r["indexing"]) for r in mine if r["indexing"] not in NOT_INDEXED]
            assert not wrong, f"{label} indexing off, yet they were queued for indexing: {wrong[:10]}"
            idle = [(r["name"], r["indexing"]) for r in others if r["indexing"] in NOT_INDEXED]
            assert not idle, f"records whose indexing is on were left unindexed with {label} off: {idle[:10]}"
        raise_known(w)
