# pyright: ignore-file

"""
Linear on the simulator – sync filters and indexing settings
============================================================

Every sync filter the Linear connector offers (Teams In and Not in, Created and Modified dates) and a change of
each: only what the filters keep has readable records, and the people who may read it still open exactly that
(linear_sim_world.py). A filter change is made as the UI makes it: the connector is turned off, its filters
saved, and turned on again (a full sync).

  TC-LINSIM-FLT-001  Teams In [ENG, SEC]; changed to Not in [ENG, SEC]: the newly excluded teams' records are
                     readable by nobody, the newly included ones arrive
  TC-LINSIM-FLT-002  Created after a date keeps only newer issues and projects (and what hangs on them)
  TC-LINSIM-FLT-003  Modified before a date keeps only issues and projects last changed before it
  TC-LINSIM-IDX-001  Manual indexing: records are synced but not indexed until one is indexed on demand
  TC-LINSIM-IDX-002  Indexing switched off for issues and projects, then for issue attachments, documents and files:
                     each record is synced, and indexed or not as its switch says (a project's documents, links and
                     files follow the project's switch)
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime

import pytest
import requests
from connectors.linear.linear_sim_workspaces import email, workspace
from connectors.linear.linear_sim_world import (
    FILE_PARENT_MARK,
    NOT_INDEXED,
    LinearWorld,
    date_filter,
    succeeded,
    team_filter,
)

INDEX_WAIT_SEC = 180
PROJECT_DATES = "query ItProjectDates { projects(first: 250, includeArchived: true) { nodes { id createdAt updatedAt } } }"


def ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


def project_dates(w: LinearWorld) -> dict[str, tuple[int, int]]:
    """Project id -> (createdAt, updatedAt) as Linear's API states them (the oracle has no creation date)."""
    nodes = w.sim.graphql(PROJECT_DATES)["projects"]["nodes"]
    return {n["id"]: (ms(n["createdAt"]), ms(n["updatedAt"])) for n in nodes}


def between(a: int, b: int) -> int:
    return (a + b) // 2


@pytest.mark.integration
@pytest.mark.linear_sim
@pytest.mark.asyncio(loop_scope="session")
class TestLinearSimFilters:

    async def test_tc_linsim_flt_001_team_filter(self, linear_world: LinearWorld) -> None:
        w = linear_world
        await w.start(workspace(), enable=False)
        chosen = [w.team_id("ENG"), w.team_id("SEC")]
        w.team_scope = ("in", {"ENG", "SEC"})
        w.set_filters(team_filter(chosen))
        assert succeeded(await w.enable())
        await w.assert_matches_source("Teams In [ENG, SEC]")
        w.team_scope = ("not_in", {"ENG", "SEC"})
        assert succeeded(await w.change_filters(team_filter(chosen, "not_in")))
        await w.assert_matches_source("Teams Not in [ENG, SEC]")

    async def test_tc_linsim_flt_002_created_after(self, linear_world: LinearWorld) -> None:
        w = linear_world
        await w.start(workspace(), enable=False)
        # Between hr-1 (14 days old) and ops-1 (13 days old).
        cutoff = between(w.issue("hr-1")["created"], w.issue("ops-1")["created"])
        created = {p: c for p, (c, _) in project_dates(w).items()}
        w.issue_in = lambda i: i["created"] >= cutoff
        w.project_in = lambda p: created.get(p["id"], 0) >= cutoff
        w.set_filters(date_filter("created", after_ms=cutoff))
        assert succeeded(await w.enable())
        await w.assert_matches_source("Created after the cutoff")

    async def test_tc_linsim_flt_003_modified_before(self, linear_world: LinearWorld) -> None:
        w = linear_world
        assert succeeded(await w.start(workspace()))
        # Issues edited after the first sync fall after the cutoff; everything else was last changed before it.
        cutoff = int(time.time() * 1000)
        await asyncio.sleep(2)
        w.ops({"op": "edit_issue", "issue": "eng-2", "title": "Edited late"},
              {"op": "edit_issue", "issue": "sec-1", "title": "Edited late too"},
              {"op": "edit_project", "project": "p1", "name": "Launch, edited late"})
        updated = {p: u for p, (_, u) in project_dates(w).items()}
        w.issue_in = lambda i: i["updated"] <= cutoff
        w.project_in = lambda p: updated.get(p["id"], 0) <= cutoff
        assert succeeded(await w.change_filters(date_filter("modified", before_ms=cutoff)))
        await w.assert_matches_source("Modified before the cutoff")


@pytest.mark.integration
@pytest.mark.linear_sim
@pytest.mark.asyncio(loop_scope="session")
class TestLinearSimIndexing:

    async def test_tc_linsim_idx_001_manual_indexing(self, linear_world: LinearWorld) -> None:
        w = linear_world
        assert succeeded(await w.start(workspace(), manual_indexing=True))
        records = await w.records()
        assert records and {r["indexingStatus"] for r in records} == {NOT_INDEXED}, (
            f"with manual indexing every record waits: {sorted({str(r['indexingStatus']) for r in records})}")
        one = await w.record_of(w.ext_id("issues", "eng-1"))
        bob = w.accounts[email("bob")]
        resp = await asyncio.to_thread(requests.post, f"{bob.base_url}{w.client._reindex_record_path(one['id'])}",
                                       headers=bob.headers, timeout=bob.timeout)
        assert resp.status_code < 300, f"indexing ENG-1 on demand: HTTP {resp.status_code} {resp.text[:300]}"
        deadline = time.monotonic() + INDEX_WAIT_SEC
        while (await w.record_of(one["externalRecordId"]))["indexingStatus"] == NOT_INDEXED:
            assert time.monotonic() < deadline, "indexing ENG-1 on demand never started"
            await asyncio.sleep(5)
        others = [r for r in await w.records() if r["id"] != one["id"]]
        assert {r["indexingStatus"] for r in others} == {NOT_INDEXED}, "indexing one record on demand indexed others"

    @pytest.mark.parametrize("off", [("issues", "projects"), ("issue_attachments", "documents", "files")],
                             ids=["issues-projects", "attachments-documents-files"])
    async def test_tc_linsim_idx_002_indexing_filters(self, linear_world: LinearWorld, off: tuple[str, ...]) -> None:
        w = linear_world
        values = {name: {"operator": "is", "type": "boolean", "value": False} for name in off}
        assert succeeded(await w.start(workspace(), manual_indexing=False, indexing=values))
        switch = indexing_switches(w)
        records = await w.records()
        wrong = [(r["recordType"], r["recordName"], switch[r["externalRecordId"]], r["indexingStatus"])
                 for r in records if (r["indexingStatus"] == NOT_INDEXED) != (switch[r["externalRecordId"]] in off)]
        assert not wrong, f"with indexing off for {off}, these records are (not) indexed against their switch: {wrong}"
        assert {switch[r["externalRecordId"]] for r in records} >= set(off), "a switched-off kind had no record"
        await w.assert_matches_source(f"with indexing off for {', '.join(off)}")


def indexing_switches(w: LinearWorld) -> dict[str, str]:
    """External record id -> the indexing switch that governs it (connector.py): an issue's attachments, documents and
    files have their own switches; a project's documents, links and files follow the project's."""
    x = w.oracle()
    out = {i["id"]: "issues" for i in x["issues"]}
    owner_kind = {i["id"]: "issue" for i in x["issues"]} | {p["id"]: "project" for p in x["projects"]}
    out |= {p["id"]: "projects" for p in x["projects"]} | {link["id"]: "projects" for link in x["links"]}
    out |= {a["id"]: "issue_attachments" for a in x["attachments"]}
    out |= {d["id"]: "documents" if d["owner_kind"] == "issue" else "projects" for d in x["documents"]}
    for upload in x["uploads"]:
        for ref in upload["linked_from"]:
            owner = next((o for o in (x["issues"] if ref["kind"] == "issue" else x["projects"]) if o["key"] == ref["key"]))
            out[f"{upload['url']}{FILE_PARENT_MARK}{owner['id']}"] = (
                "files" if owner_kind[owner["id"]] == "issue" else "projects")
    return out
