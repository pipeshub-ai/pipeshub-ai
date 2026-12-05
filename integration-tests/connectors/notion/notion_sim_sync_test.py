# pyright: ignore-file

"""
Notion on the simulator – what reaches PipesHub, and when
=========================================================

Every test builds its own tree (notion_sim_world.py), syncs in workspace mode, changes the tree through Notion's
API or the simulator's control API, syncs once more and checks the records and every probed person's access
against the model (MISSING, STALE, DUPLICATE, LEAK, DENIED).

  TC-NSIM-INC-001  New pages (nested), a new database row, an edited page and a renamed page arrive on one
                   incremental sync; the edited and renamed pages keep their record ids
  TC-NSIM-INC-002  Moves between teamspaces: a subtree moved from the open into the closed teamspace keeps its
                   records, one moved out of what the integration sees is served to nobody, one moved in arrives
  TC-NSIM-INC-003  A page with its child, a database row and a whole database moved to the trash are served to
                   nobody after one sync; restored, they come back as one live record each
  TC-NSIM-INC-004  A teamspace unshared from the integration is served to nobody after one sync
  TC-NSIM-RES-001  A full resync keeps every record id, picks up a teamspace shared after the first sync (its pages
                   are older than the incremental checkpoint) and drops a page trashed meanwhile
  TC-NSIM-IDX-001  Manual indexing: every record is synced but left unindexed; indexing one on demand queues it
                   and leaves the others alone
  TC-NSIM-EDGE-001 429s with Retry-After on search and 503s on block children during a sync lose nothing
  TC-NSIM-EDGE-002 More pages than one search page and one block-children page, with Unicode, RTL and emoji
                   titles: all arrive
  TC-NSIM-EDGE-003 The connector's token revoked: the sync fails and nobody loses or gains access; restored, the
                   next sync succeeds
"""

import asyncio
import logging

import pytest
import requests

from connectors.notion.notion_sim_world import LONG, NotionSimWorld, email_of

logger = logging.getLogger("notion-sim")

pytestmark = [pytest.mark.integration, pytest.mark.notion_sim, pytest.mark.asyncio(loop_scope="session")]


def succeeded(outcome: object) -> bool:
    return str(outcome).lower() == "succeeded"


async def _ids(w: NotionSimWorld) -> dict[str, str]:
    return {str(r["ext"]): r["id"] for r in await w.records()}


class TestNotionSimSync:

    async def test_tc_nsim_inc_001_add_edit_rename(self, notion_sim_world: NotionSimWorld) -> None:
        w = notion_sim_world
        tree = w.build()
        assert succeeded(await w.start())
        before = await _ids(w)
        w.add_page("new", "open", "New page")
        w.add_page("new_child", "new", "New child")
        w.add_row("row3", "tasks", "Row three")
        w.append("open_a", "Second edition.")
        w.rename("open_a1", "Renamed child")
        assert succeeded(await w.sync())
        after = {str(r["ext"]): r for r in await w.records()}
        for key in ("open_a", "open_a1"):
            assert after[tree[key]]["id"] == before[tree[key]], f"{key} got a new record"
        assert after[tree["open_a1"]]["name"].endswith("Renamed child")
        assert {tree["new"], tree["new_child"], tree["row3"]} <= set(after)
        await w.assert_matches("TC-NSIM-INC-001 after new, edited and renamed pages")

    async def test_tc_nsim_inc_002_moves_between_teamspaces(self, notion_sim_world: NotionSimWorld) -> None:
        w = notion_sim_world
        tree = w.build()
        assert succeeded(await w.start())
        before = await _ids(w)
        w.move("open_a", "closed")
        w.move("closed_a", "unshared")
        w.move("unshared_a", "open")
        assert succeeded(await w.sync())
        after = await _ids(w)
        assert after.get(tree["open_a2"]) == before[tree["open_a2"]], "a moved page got a new record"
        await w.assert_matches("TC-NSIM-INC-002 after moves into, within and out of the shared teamspaces")

    async def test_tc_nsim_inc_003_trash_and_restore(self, notion_sim_world: NotionSimWorld) -> None:
        w = notion_sim_world
        tree = w.build()
        assert succeeded(await w.start())
        w.trash("open_a1")
        w.trash("row1")
        w.write("PATCH", f"/databases/{tree['tasks']}", {"in_trash": True})
        assert succeeded(await w.sync())
        await w.assert_matches("TC-NSIM-INC-003 after a subtree, a row and a database were trashed")
        w.trash("open_a1", False)
        w.trash("row1", False)
        w.write("PATCH", f"/databases/{tree['tasks']}", {"in_trash": False})
        assert succeeded(await w.sync())
        await w.assert_matches("TC-NSIM-INC-003 after they were restored")

    async def test_tc_nsim_inc_004_unshared_teamspace(self, notion_sim_world: NotionSimWorld) -> None:
        w = notion_sim_world
        tree = w.build()
        assert succeeded(await w.start())
        w.sim.share(tree["closed"], w.it_id, shared=False)
        assert succeeded(await w.sync())
        await w.assert_matches("TC-NSIM-INC-004 after the closed teamspace was unshared from the integration")

    async def test_tc_nsim_res_001_full_resync(self, notion_sim_world: NotionSimWorld) -> None:
        w = notion_sim_world
        tree = w.build()
        assert succeeded(await w.start())
        before = await _ids(w)
        w.sim.share(tree["unshared"], w.it_id)
        assert succeeded(await w.sync())
        seen = await _ids(w)
        logger.info("TC-NSIM-RES-001: an incremental sync picked up %d of the 2 pages of a newly shared teamspace",
                    len({tree["unshared"], tree["unshared_a"]} & set(seen)))
        w.trash("closed_a1")
        assert succeeded(await w.sync(full=True))
        after = await _ids(w)
        kept = {e: i for e, i in before.items() if e != tree["closed_a1"]}
        assert {e: after.get(e) for e in kept} == kept, "a full resync changed record ids"
        await w.assert_matches("TC-NSIM-RES-001 after a full resync")

    async def test_tc_nsim_idx_001_manual_indexing(self, notion_sim_world: NotionSimWorld) -> None:
        w = notion_sim_world
        tree = w.build()
        assert succeeded(await w.start())
        await w.assert_matches("TC-NSIM-IDX-001 with manual indexing")
        records = {str(r["ext"]): r for r in await w.records()}
        queued = {r["name"]: r["indexing"] for r in records.values() if r["indexing"] != "AUTO_INDEX_OFF"}
        assert not queued, f"records were queued for indexing with manual indexing on: {queued}"
        # As a member: the creator is not in the Notion workspace, so the record is not theirs to index (403).
        member = w.people[email_of("plain")]
        url = f"{member.base_url}{w.client._reindex_record_path(records[tree['open_a']]['id'])}"
        resp = await asyncio.to_thread(requests.post, url, headers=member.headers, timeout=member.timeout)
        assert resp.status_code == 200, f"indexing on demand as a member: HTTP {resp.status_code} {resp.text[:300]}"
        for _ in range(30):
            records = {str(r["ext"]): r for r in await w.records()}
            if records[tree["open_a"]]["indexing"] != "AUTO_INDEX_OFF":
                break
            await asyncio.sleep(2)
        assert records[tree["open_a"]]["indexing"] != "AUTO_INDEX_OFF", "indexing on demand did not queue the page"
        others = [r["name"] for e, r in records.items() if e != tree["open_a"] and r["indexing"] != "AUTO_INDEX_OFF"]
        assert not others, f"indexing one page queued others: {others}"

    async def test_tc_nsim_edge_001_rate_limits_and_5xx(self, notion_sim_world: NotionSimWorld) -> None:
        w = notion_sim_world
        w.build()
        w.sim.add_faults(
            {"match": {"method": "POST", "path_regex": "^/v1/search$"}, "trigger": {"first_n": 2},
             "effect": {"type": "status", "code": 429}},
            {"match": {"method": "GET", "path_regex": "^/v1/blocks/[^/]+/children$"}, "trigger": {"every_nth": 4,
                                                                                               "max_times": 4},
             "effect": {"type": "status", "code": 503}})
        outcome = await w.start()
        fired = w.sim.clear_faults()
        assert fired, "no injected fault fired, so the test proves nothing"
        assert succeeded(outcome), f"a sync through 429s and 503s ended {outcome}"
        await w.assert_matches("TC-NSIM-EDGE-001 after a sync through 429s and 503s")

    @LONG
    async def test_tc_nsim_edge_002_pagination_and_unicode(self, notion_sim_world: NotionSimWorld) -> None:
        w = notion_sim_world
        w.build(extra_pages=105)
        assert succeeded(await w.start())
        counts = await w.assert_matches("TC-NSIM-EDGE-002 after a first sync of more than one search page")
        assert max(c[1] for c in counts.values()) > 120

    async def test_tc_nsim_edge_003_revoked_connector_token(self, notion_sim_world: NotionSimWorld) -> None:
        w = notion_sim_world
        w.build()
        assert succeeded(await w.start())
        before = await w.assert_matches("TC-NSIM-EDGE-003 before")
        w.sim.call("POST", "/_sim/notion/tokens/revoke", {"integration_id": w.it_id})
        try:
            w.add_page("late", "open", "Added while revoked")
            outcome = await w.sync()
            assert not succeeded(outcome), "a sync with a revoked token reported success"
            # Nothing lost and nobody's access changed: the only difference is the page added meanwhile.
            problems, _ = await w.differences()
            assert all(p["type"] == "MISSING" and p["id"] == w.tree["late"] for p in problems), problems[:10]
        finally:
            w.sim.call("POST", "/_sim/notion/tokens/revoke", {"integration_id": w.it_id, "revoked": False})
        assert succeeded(await w.sync())
        after = await w.assert_matches("TC-NSIM-EDGE-003 after the token works again")
        assert all(after[e][0] >= before[e][0] for e in before)
