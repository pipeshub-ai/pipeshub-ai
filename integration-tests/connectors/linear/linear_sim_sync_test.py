# pyright: ignore-file

"""
Linear on the simulator – what reaches PipesHub, and when
=========================================================

Each test syncs the people workspace (linear_sim_workspaces.py), changes it, runs one incremental sync (or a full
one) and checks the graph against the simulator's oracle for every probed person (linear_sim_world.py).

  TC-LINSIM-SYNC-001  New, edited and renamed issues, comments with files, attachments, documents, projects and
                      links arrive on the next sync; a rename keeps its record; a file whose link a comment edit
                      removed goes
  TC-LINSIM-SYNC-002  Trashed and deleted issues, documents, attachments, projects and links disappear for everyone
  TC-LINSIM-SYNC-003  Archived, restored and unarchived issues, projects and documents: archived ones stay for
                      their readers, restored ones come back
  TC-LINSIM-SYNC-004  Issues moved into a private team (with their sub-issues), out of it, and into a team the sync
                      account cannot see, then moved back
  TC-LINSIM-SYNC-005  A full resync keeps every record id, picks up an issue the incremental syncs never listed and
                      drops what was deleted
  TC-LINSIM-SYNC-006  Listings of many pages (5 a page) with an issue deleted and another created between two pages
"""

from __future__ import annotations

import pytest
from connectors.linear.linear_sim_workspaces import workspace
from connectors.linear.linear_sim_world import FILE_PARENT_MARK, LinearWorld, succeeded


@pytest.mark.integration
@pytest.mark.linear_sim
@pytest.mark.asyncio(loop_scope="session")
class TestLinearSimSync:

    async def test_tc_linsim_sync_001_incremental_changes(self, linear_world: LinearWorld) -> None:
        w = linear_world
        assert succeeded(await w.start(workspace()))
        before = {r["externalRecordId"]: r["id"] for r in await w.records()}
        w.ops({"op": "add_upload", "key": "late", "name": "late.txt", "size": 400, "mime": "text/plain"},
              {"op": "add_issue", "key": "new-1", "team": "ENG", "title": "Brand new", "creator": "bob",
               "description": "Fresh file: [late]({{upload:late}})"},
              {"op": "add_issue", "key": "new-sec", "team": "SEC", "title": "New private issue", "creator": "erin"},
              {"op": "edit_issue", "issue": "eng-2", "title": "Renamed import"},
              {"op": "edit_issue", "issue": "ops-1", "description": "No more runbook link"},
              {"op": "add_comment", "issue": "portal-1", "user": "gail", "body": "Logs: [notes]({{upload:notes}})"},
              {"op": "edit_comment", "comment": "c1", "body": "Started. The notes file is gone from here"},
              {"op": "add_attachment", "issue": "sec-1", "key": "a9", "title": "Report",
               "url": "https://reports.example/9"},
              {"op": "add_document", "issue": "eng-4", "key": "d9", "title": "Postmortem", "content": "what happened"},
              {"op": "edit_document", "document": "d1", "title": "Design notes v2", "content": "# Design v2"},
              {"op": "add_project", "key": "p9", "name": "Brand new project", "teams": ["OPS"], "creator": "bob",
               "content": "new"},
              {"op": "edit_project", "project": "p2", "name": "Hardening 2027"},
              {"op": "add_link", "project": "p4", "key": "l9", "label": "Mockups", "url": "https://mock.example/4"})
        assert succeeded(await w.sync())
        after = {r["externalRecordId"]: r for r in await w.records()}
        renamed = after.get(w.ext_id("issues", "eng-2"))
        assert renamed and renamed["id"] == before[w.ext_id("issues", "eng-2")], "the renamed issue got a new record"
        assert "Renamed import" in renamed["recordName"], renamed
        late = next(u["url"] for u in w.oracle()["uploads"] if u["key"] == "late")
        assert f"{late}{FILE_PARENT_MARK}{w.ext_id('issues', 'new-1')}" in after, "the new issue's file is not synced"
        notes = next(u["url"] for u in w.oracle()["uploads"] if u["key"] == "notes")
        assert f"{notes}{FILE_PARENT_MARK}{w.ext_id('issues', 'eng-1')}" not in after, (
            "the file a comment edit unlinked is still a live record of ENG-1")
        await w.assert_matches_source("after new, edited and renamed issues, comments, documents and projects")

    async def test_tc_linsim_sync_002_trash_and_delete(self, linear_world: LinearWorld) -> None:
        w = linear_world
        assert succeeded(await w.start(workspace()))
        w.ops({"op": "trash_issue", "issue": "eng-4"},
              {"op": "delete_issue", "issue": "web-1"},
              {"op": "delete_attachment", "attachment": "a2"},
              {"op": "trash_document", "document": "d1"},
              {"op": "delete_document", "document": "d2"},
              {"op": "trash_project", "project": "p4"},
              {"op": "delete_project", "project": "p3"},
              {"op": "delete_link", "link": "l1"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after issues, documents, attachments, projects and links went")

    async def test_tc_linsim_sync_003_archive_and_restore(self, linear_world: LinearWorld) -> None:
        w = linear_world
        assert succeeded(await w.start(workspace()))
        w.ops({"op": "archive_issue", "issue": "eng-2"},
              {"op": "restore_issue", "issue": "ops-trash"},
              {"op": "archive_project", "project": "p1"},
              {"op": "unarchive_project", "project": "p7"},
              {"op": "restore_project", "project": "p5"},
              {"op": "restore_document", "document": "pd4"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after archives, restores and an unarchive")

    async def test_tc_linsim_sync_004_moves_between_teams(self, linear_world: LinearWorld) -> None:
        w = linear_world
        assert succeeded(await w.start(workspace()))
        w.ops({"op": "move_issue", "issue": "eng-1", "team": "SEC"},
              {"op": "move_issue", "issue": "sec-2", "team": "ENG"},
              {"op": "move_issue", "issue": "portal-1", "team": "VAULT"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the importer (with its sub-issues) moved into SEC, a SEC issue into "
                                      "ENG and a portal issue into VAULT, which the sync account cannot see")
        w.ops({"op": "move_issue", "issue": "eng-1", "team": "ENG"},
              {"op": "move_issue", "issue": "portal-1", "team": "PORTAL"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after both moved back")

    async def test_tc_linsim_sync_005_full_resync(self, linear_world: LinearWorld) -> None:
        w = linear_world
        assert succeeded(await w.start(workspace()))
        before = {r["externalRecordId"]: r["id"] for r in await w.records()}
        # An issue stamped long ago: listings since the last sync never return it.
        w.ops({"op": "add_issue", "key": "unseen", "team": "OPS", "title": "Never listed", "creator": "bob",
               "days_ago": 40, "updated_at": w.issue("ops-1")["updated"] - 86_400_000},
              {"op": "delete_issue", "issue": "eng-4"})
        assert succeeded(await w.sync(full=True))
        after = {r["externalRecordId"]: r["id"] for r in await w.records()}
        changed = {e: (before[e], after[e]) for e in before.keys() & after.keys() if before[e] != after[e]}
        assert not changed, f"a full resync gave records new ids: {list(changed.items())[:5]}"
        assert w.ext_id("issues", "unseen") in after, "the full resync did not pick up the issue it never saw"
        await w.assert_matches_source("after a full resync")

    async def test_tc_linsim_sync_006_many_pages(self, linear_world: LinearWorld) -> None:
        w = linear_world
        assert succeeded(await w.start(workspace(issues=40), behaviours={"max_page": 5, "over_page_limit": "clamp"}))
        await w.assert_matches_source("after a first sync of 5-node pages")
        w.ops(*({"op": "edit_issue", "issue": f"bulk-{n}", "title": f"Bulk issue {n} edited"} for n in range(20)))
        w.sim.call("POST", "/_sim/linear/deferred", {
            "operation": "issues", "after": 2,
            "ops": [{"op": "delete_issue", "issue": "bulk-3"},
                    {"op": "add_issue", "key": "between", "team": "ENG", "title": "Made between two pages",
                     "creator": "bob"}]})
        assert succeeded(await w.sync())
        assert w.sim.call("GET", "/_sim/linear/deferred")["applied"], "the change between two pages never ran"
        assert succeeded(await w.sync())
        await w.assert_matches_source("after 20 edits read over pages, with a delete and a create between two")
