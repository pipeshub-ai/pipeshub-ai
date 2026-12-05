# pyright: ignore-file

"""
Zendesk on the simulator – what reaches PipesHub, and when
==========================================================

The connector reads tickets from Zendesk's incremental ticket export (a cursor it keeps between syncs), agents from
the user export, and Help Center articles from the incremental article export. Each test changes the account, syncs
once, and checks that every person opens exactly what Zendesk shows them (sim_world.py).

  TC-ZDSIM-SYNC-001  First sync matches Zendesk; a sync with nothing changed keeps every record id and version
  TC-ZDSIM-SYNC-002  Ticket changes reach PipesHub on the next sync: a new ticket, a retitled one (same record,
                     higher version), a new public comment with a file, a public comment made internal, a ticket
                     moved to another group and to none, requester and CC changes, a first public reply on a ticket
                     that was internal only, solved then closed, deleted
  TC-ZDSIM-SYNC-003  Merged tickets: the source is closed with a note and stays; the target carries the merged
                     comment and its file
  TC-ZDSIM-SYNC-004  Help Center changes: an article edited, a draft published, an article restricted to a segment
                     (it leaves PipesHub), moved to another section, a section renamed and moved, a new article, an
                     article deleted, an article back to draft
  TC-ZDSIM-SYNC-005  Full resync: the same record ids, nothing lost; a move the incremental export never reports (no
                     timestamp records it) is picked up, a new ticket is there and a deleted one gone
  TC-ZDSIM-SYNC-006  Paging: every list and export spans pages of two; nothing dropped or read twice, then a second
                     sync of seven changed tickets
  TC-ZDSIM-SYNC-007  A change that lands between two pages of the ticket export is in PipesHub after the next sync
  TC-ZDSIM-SYNC-008  A ticket that names a deleted ticket as its problem leaves no placeholder record for it [strict
                     xfail: the link stands up a placeholder record that no sync ever fills or removes]
  TC-ZDSIM-SYNC-009  Unicode subjects and bodies, an empty-bodied comment and a large file sync and open
"""

import time

import pytest
from connectors.zendesk.sim_instances import desk, small
from connectors.zendesk.sim_world import _connector_indexing_models_configured  # noqa: F401 - fixture
from connectors.zendesk.sim_world import ZendeskWorld, succeeded

PLACEHOLDER_KEPT = (
    "A ticket's problem_id (or followup) link to a ticket that is deleted, or that the sync never stores, makes the "
    "processor stand up a placeholder ticket record (version 0, no grants, named after the id) that no later sync "
    "fills or removes (connector.py _parse_ticket_links)."
)


def bulk(n_tickets: int, n_users: int, n_articles: int) -> list[dict]:
    return ([{"op": "add_user", "key": f"bulk_{n}", "name": f"Bulk {n}", "email": f"bulk{n}@simcorp.example.com",
              "organization": "org_shared" if n % 2 else None} for n in range(n_users)]
            + [{"op": "add_ticket", "subject": f"Bulk ticket {n}", "requester": f"bulk_{n % n_users}",
                "group": ("support", "billing", None)[n % 3]} for n in range(n_tickets)]
            + [{"op": "add_article", "title": f"Bulk article {n}", "section": "sec"} for n in range(n_articles)])


@pytest.mark.integration
@pytest.mark.zendesk_sim
@pytest.mark.asyncio(loop_scope="session")
class TestZendeskSimSync:

    async def test_tc_zdsim_sync_001_first_and_unchanged_sync(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        assert succeeded(await w.start(desk()))
        await w.assert_matches_source("after the first sync")
        before = {r["externalRecordId"]: (r["id"], r["version"]) for r in await w.records()}
        assert succeeded(await w.sync())
        after = {r["externalRecordId"]: (r["id"], r["version"]) for r in await w.records()}
        assert after == before, f"a sync with nothing changed in Zendesk changed records: {before} -> {after}"

    async def test_tc_zdsim_sync_002_ticket_changes(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        assert succeeded(await w.start(desk()))
        billing = str(w.key("tickets", "t_billing"))
        before = await w.record_for(billing)
        w.ops({"op": "add_ticket", "key": "t_new", "subject": "New ticket", "requester": "carl", "group": "support"},
              {"op": "update_ticket", "ticket": "t_billing", "subject": "Billing ticket (escalated)"},
              {"op": "add_comment", "ticket": "t_cc", "author": "bill", "body": "Here is the credit note",
               "public": True, "attachments": [{"key": "att_credit", "name": "credit.txt", "content": "credit 42"}]},
              {"op": "update_comment", "comment": "c_public", "public": False},
              {"op": "update_ticket", "ticket": "t_assigned", "group": "billing"},
              {"op": "update_ticket", "ticket": "t_agent_req", "group": None},
              # The organization by id: the simulator's update_ticket does not resolve an organization's key.
              {"op": "update_ticket", "ticket": "t_secret", "requester": "carl",
               "organization": w.key("organizations", "org_shared"), "followers": []},
              {"op": "update_ticket", "ticket": "t_cc", "email_ccs": []},
              {"op": "add_comment", "ticket": "t_private_first", "author": "sam", "body": "Hello", "public": True},
              {"op": "update_ticket", "ticket": "t_support", "status": "solved"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after new, retitled, moved and reassigned tickets and new or hidden comments")
        after = await w.record_for(billing)
        assert before and after and after["id"] == before["id"], f"the retitled ticket got a new record: {before} -> {after}"
        assert (after["version"] or 0) > (before["version"] or 0), f"the retitled ticket kept its version: {after}"
        w.ops({"op": "update_ticket", "ticket": "t_support", "status": "closed"},
              {"op": "delete_ticket", "ticket": "t_new"},
              {"op": "delete_ticket", "ticket": "t_solved"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a ticket was closed and two were deleted")

    async def test_tc_zdsim_sync_003_merged_tickets(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        assert succeeded(await w.start(desk()))
        # Zendesk's merge (POST /api/v2/tickets/{id}/merge) closes the source with a note and adds the source's
        # comment to the target; the simulator does it with the same ops.
        source, target = w.key("tickets", "t_solved"), w.key("tickets", "t_support")
        w.ops({"op": "add_comment", "ticket": "t_solved", "author": "lead", "public": True,
               "body": f"This request was closed and merged into request #{target}."},
              {"op": "update_ticket", "ticket": "t_solved", "status": "closed", "tags": ["merged"]},
              {"op": "add_comment", "ticket": "t_support", "author": "lead", "public": True,
               "body": f"Request #{source} was closed and merged into this request. Printer fixed?",
               "attachments": [{"key": "att_merged", "name": "merged-boot.log", "content": "boot log, merged"}]})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the solved ticket was merged into the support ticket")

    async def test_tc_zdsim_sync_004_help_center_changes(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        assert succeeded(await w.start(desk()))
        w.ops({"op": "update_article", "article": "a_public", "title": "Renamed article", "body": "<p>NEW-BODY</p>"},
              {"op": "update_article", "article": "a_draft", "draft": False},
              {"op": "update_article", "article": "a_sub", "segment": "seg_signed_in"},
              {"op": "add_article", "key": "a_new", "title": "Brand new", "section": "sec",
               "attachments": [{"key": "hc_new", "name": "new.pdf", "content": "%PDF new"}]})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after an article was edited, a draft published, one restricted, one added")
        w.ops({"op": "update_article", "article": "a_public", "section": "subsec"},
              {"op": "update_section", "section": "subsec", "name": "Renamed section", "parent": None},
              {"op": "delete_article", "article": "a_new"},
              {"op": "update_article", "article": "a_draft", "draft": True})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after an article moved, a section was renamed and moved, one article was "
                                      "deleted and one went back to draft")

    async def test_tc_zdsim_sync_005_full_resync(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        # The virtual clock, two hours back, and a change an hour after the rest, so the first sync's export ends an
        # hour after the support ticket's last change: the connector re-reads only the last minute before its cursor.
        await w.start(desk(clock="virtual", now=int(time.time()) - 7200), enable=False)
        w.ops({"op": "tick", "seconds": 3600}, {"op": "update_ticket", "ticket": "t_billing", "priority": "high"})
        assert succeeded(await w.enable())
        before = {r["externalRecordId"]: r["id"] for r in await w.records()}
        support = str(w.key("tickets", "t_support"))
        # A move no timestamp records (a change the incremental export cannot report), a new ticket and a deletion.
        w.ops({"op": "update_ticket", "ticket": "t_support", "group": "secret", "silent": True},
              {"op": "add_ticket", "key": "t_new", "subject": "Filed after the first sync", "requester": "carl",
               "group": "support"},
              {"op": "delete_ticket", "ticket": "t_closed"})
        assert succeeded(await w.sync())
        moved = await w.record_for(support)
        assert moved and moved["externalGroupId"] == f"group_{w.key('groups', 'support')}", (
            f"the incremental sync saw a change Zendesk's export does not report, so the test proves nothing: {moved}")
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source("after a full sync")
        after = {r["externalRecordId"]: r["id"] for r in await w.records()}
        changed = {ext: (rid, after.get(ext)) for ext, rid in before.items() if ext in after and after[ext] != rid}
        assert not changed, f"a full sync gave records new ids: {changed}"

    async def test_tc_zdsim_sync_006_paging(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        # The virtual clock, two hours back: one change a second, so the article export can page by time.
        account = small(clock="virtual", now=int(time.time()) - 7200)
        await w.start(account, behaviours={"list_page_cap": 2, "incremental_page_size": 2}, enable=False)
        w.ops(*bulk(17, 7, 5))
        assert succeeded(await w.enable())
        await w.assert_matches_source("after a first sync of pages of two")
        w.ops(*[{"op": "update_ticket", "ticket": n, "status": "pending"} for n in range(1, 8)])
        assert succeeded(await w.sync())
        await w.assert_matches_source("after seven tickets changed, read in pages of two")

    async def test_tc_zdsim_sync_007_change_between_export_pages(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        assert succeeded(await w.start(desk(), behaviours={"incremental_page_size": 2}))
        w.sim.call("POST", "/_sim/zendesk/deferred", {"contains": "/incremental/tickets", "after": 2, "ops": [
            {"op": "add_ticket", "key": "t_late", "subject": "Created mid-export", "requester": "nora",
             "group": "support"},
            {"op": "update_ticket", "ticket": "t_billing", "group": "support"}]})
        w.ops(*[{"op": "update_ticket", "ticket": t, "priority": "high"}
                for t in ("t_support", "t_billing", "t_secret", "t_unassigned", "t_assigned")])
        assert succeeded(await w.sync())
        applied = w.sim.call("GET", "/_sim/zendesk/deferred")["applied"]
        assert len(applied) == 1, f"the change meant to land mid-export did not: {applied}"
        assert succeeded(await w.sync())
        await w.assert_matches_source("the sync after a change landed between two export pages")

    @pytest.mark.xfail(strict=True, reason=PLACEHOLDER_KEPT)
    async def test_tc_zdsim_sync_008_link_to_deleted_ticket(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        account = small()
        account["tickets"] += [{"id": 50, "key": "t_problem", "subject": "Printer fleet problem", "requester": "carl",
                                "group": "support", "type": "problem"},
                               {"key": "t_incident", "subject": "My printer jams", "requester": "carl",
                                "group": "support", "type": "incident", "problem_id": 50}]
        await w.start(account, enable=False)
        w.ops({"op": "delete_ticket", "ticket": "t_problem"})
        assert succeeded(await w.enable())
        await w.assert_matches_source("after a first sync where an incident names a deleted problem ticket")

    async def test_tc_zdsim_sync_009_unicode_and_large_items(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        account = small()
        account["tickets"].append({
            "key": "t_unicode", "subject": "Ünïcødé 工单 — émoji 🚀 «quotes»", "requester": "carl",
            "group": "support", "comments": [
                {"author": "carl", "body": "Привет, мир. 你好，世界。 مرحبا بالعالم", "public": True,
                 "attachments": [{"key": "att_big", "name": "großes Protokoll 📄.log", "size": 6_000_000}]},
                {"author": "sam", "body": "", "public": True}]})
        account["articles"].append({"key": "a_unicode", "title": "Überblick — 概要 ✅", "section": "sec",
                                    "body": "<p>" + "Zeichen ÄÖÜ ß 漢字 " * 2000 + "</p>"})
        assert succeeded(await w.start(account))
        await w.assert_matches_source("after a first sync of unicode subjects, a 6 MB file and a long article")
