# pyright: ignore-file

"""
Zammad on the simulator – many people, deleted and renamed users, filters, indexing settings and listing faults
===============================================================================================================

  TC-ZMSIM-PAR-001   Twenty-two people (direct, role-only, change-only, deactivated, customers, an admin without
                     groups, a PipesHub account Zammad does not know) read exactly what Zammad lets them
  TC-ZMSIM-ACL-007   A deleted agent loses every ticket
  TC-ZMSIM-ACL-008   A changed e-mail address: the account with the old address loses access, the new one gains it
  TC-ZMSIM-ACL-009   An agent taken out of a role loses the role's group; tickets of a deleted group that moved away
                     follow their new group
  TC-ZMSIM-SYNC-007  A deleted article takes its attachment away; a renamed group keeps its records
  TC-ZMSIM-SYNC-008  A full sync keeps every record id
  TC-ZMSIM-FILT-001  A "not in" group filter leaves that group out
  TC-ZMSIM-FILT-002  A created-date filter keeps only newer tickets, and removes older ones already synced
  TC-ZMSIM-FILT-003  The same for the modified-date filter
  TC-ZMSIM-IDX-001   Manual indexing: records are synced and not indexed until one is asked for
  TC-ZMSIM-IDX-002   Each indexing toggle (tickets, ticket attachments, knowledge base) leaves only its own records
                     unindexed
  TC-ZMSIM-FAIL-007  A full sync whose user and role listings fail takes nobody's access away
"""

import re
import time
import uuid
from typing import Any

import pytest
from connectors.zammad.sim_instances import KB_TOKEN, USERS, base_instance, plain_instance
from connectors.zammad.sim_world import ZammadWorld, _active_user, fault, succeeded
from helper.second_user import source_user_account
from helper.sim_indexing import (
    MANUAL,
    UNINDEXED,
    index_on_demand,
    indexing_statuses,
    off,
    record_group_names,
)

DAY = 86400


async def _accounts(w: ZammadWorld, users_client: Any, *emails: str) -> None:
    """Probe these people too, each with a PipesHub account made before the sync that maps them."""
    w.people = dict(w.people)
    for email in emails:
        w.people[email] = await _active_user(users_client, w.graph, email)


async def _ids(w: ZammadWorld) -> dict[str, str]:
    return {str(r["externalRecordId"]): r["id"] for r in await w.records()}


def _tickets(ids: dict[str, str]) -> set[int]:
    return {int(ext.split("_")[0]) for ext in ids if re.match(r"^\d", ext)}


@pytest.mark.integration
@pytest.mark.zammad_sim
@pytest.mark.asyncio(loop_scope="session")
class TestZammadSimGaps:

    async def test_tc_zmsim_par_001_many_people(self, zammad_world: ZammadWorld, users_client: Any) -> None:
        w = zammad_world
        extra = [
            ("hal", {"roles": ["Agent"], "groups": {"support": ["read"]}}),
            ("ida", {"roles": ["Agent"], "groups": {"billing": ["change", "create", "overview"]}}),
            ("jay", {"roles": ["billing_agents"]}),
            ("kay", {"roles": ["Agent"]}),
            ("lou", {"roles": ["Customer"]}),
            ("mo", {"roles": ["Customer"], "organization": "acme", "active": False}),
            ("nat", {"roles": ["billing_agents"], "active": False}),
            ("oz", {"roles": ["Admin"]}),
            ("pia", {"roles": ["Agent", "billing_agents"], "groups": {"support": ["full"]}}),
        ]
        users = USERS + [{"key": k, "email": f"{k}@example.com", "firstname": k.title(), **spec} for k, spec in extra]
        await _accounts(w, users_client, *(f"{k}@example.com" for k, _ in extra), "outsider-zm@example.com")
        assert succeeded(await w.start(base_instance(users=users), token=KB_TOKEN))
        assert len(w.people) >= 22, sorted(w.people)
        await w.assert_matches_source(f"{len(w.people)} people after the first sync")

    async def test_tc_zmsim_acl_007_deleted_agent(self, zammad_world: ZammadWorld) -> None:
        w = zammad_world
        assert succeeded(await w.start(plain_instance()))
        await w.assert_matches_source("before the deletion")
        w.ops({"op": "delete_user", "user": "ben"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after Ben was deleted from Zammad")
        assert not (await w.readable(await w.records()))["ben@example.com"]

    async def test_tc_zmsim_acl_008_changed_email(self, zammad_world: ZammadWorld, users_client: Any) -> None:
        w = zammad_world
        new = f"ann-{uuid.uuid4().hex[:6]}@example.com"
        await _accounts(w, users_client, new)
        assert succeeded(await w.start(plain_instance()))
        await w.assert_matches_source("before the e-mail change")
        w.ops({"op": "update_user", "user": "ann", "data": {"email": new}})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after Ann's e-mail address changed")

    async def test_tc_zmsim_acl_009_role_removed_and_group_deleted(self, zammad_world: ZammadWorld) -> None:
        w = zammad_world
        assert succeeded(await w.start(base_instance()))
        await w.assert_matches_source("after the first sync")
        w.ops({"op": "set_user_roles", "user": "eva", "roles": ["Customer"]})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after Eva left the billing agents role")
        w.ops({"op": "move_ticket", "ticket": "invoice", "group": "support"},
              {"op": "delete_group", "group": "billing"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the Billing group was deleted")

    async def test_tc_zmsim_sync_007_deleted_article_and_renamed_group(self, zammad_world: ZammadWorld) -> None:
        w = zammad_world
        assert succeeded(await w.start(plain_instance()))
        before = await _ids(w)
        w.ops({"op": "delete_article", "article": "laptop_note"},
              {"op": "update_group", "group": "billing", "data": {"name": "Accounts receivable"}})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after an article was deleted and a group renamed")
        after = await _ids(w)
        assert len(after) == len(before) - 1 and all(before[ext] == rid for ext, rid in after.items()), (before, after)
        names = await record_group_names(w.graph, w.connector_id)
        assert names[f"group_{w.key('group', 'billing')}"] == "Accounts receivable", names

    async def test_tc_zmsim_sync_008_full_sync_keeps_ids(self, zammad_world: ZammadWorld) -> None:
        w = zammad_world
        assert succeeded(await w.start(base_instance(), token=KB_TOKEN))
        before = await _ids(w)
        assert succeeded(await w.sync(full=True))
        assert await _ids(w) == before, "a full sync with nothing changed changed record ids"
        await w.assert_matches_source("after a full sync")

    async def test_tc_zmsim_filt_001_group_not_in(self, zammad_world: ZammadWorld) -> None:
        w = zammad_world
        await w.start(plain_instance(), enable=False)
        filters = {"sync": {"values": {"group_ids": {
            "operator": "not_in", "value": [str(w.key("group", "billing"))], "type": "list"}}}}
        assert succeeded(await w.restart(filters=filters))
        await w.assert_matches_source("with Billing filtered out")
        assert str(w.key("ticket", "invoice")) not in await _ids(w)

    @pytest.mark.parametrize("filter_name", ["created", "modified"])
    async def test_tc_zmsim_filt_002_003_date_filters(self, zammad_world: ZammadWorld, filter_name: str) -> None:
        w = zammad_world
        assert succeeded(await w.start(plain_instance()))
        old = _tickets(await _ids(w))
        w.ops({"op": "advance", "seconds": 2 * DAY},
              {"op": "create_ticket", "key": "fresh", "title": "Fresh", "group": "support", "customer": "carol"})
        assert succeeded(await w.sync())
        fresh = w.key("ticket", "fresh")
        after = {"sync": {"values": {filter_name: {"operator": "is_after", "type": "datetime",
                                                   "value": {"start": int((time.time() + DAY) * 1000), "end": None}}}}}
        assert succeeded(await w.restart(filters=after))
        got = _tickets(await _ids(w))
        assert got == {fresh}, f"{filter_name} filter holds tickets {sorted(got)}, not only {fresh}"
        assert succeeded(await w.restart(filters={"sync": {"values": {}}}))
        assert _tickets(await _ids(w)) == old | {fresh}, "clearing the filter"

    async def test_tc_zmsim_idx_001_manual_indexing(self, zammad_world: ZammadWorld) -> None:
        w = zammad_world
        await w.start(plain_instance(), enable=False)
        assert succeeded(await w.restart(filters=MANUAL))
        rows = await indexing_statuses(w.graph, w.connector_id)
        assert rows and {r["status"] for r in rows} == {UNINDEXED}, rows
        ticket = next(r for r in rows if str(r["externalRecordId"]) == str(w.key("ticket", "laptop")))
        ann = source_user_account(w.client, "ann@example.com", "Zammad sim Ann")
        await index_on_demand(ann, w.graph, w.connector_id, ticket["id"])
        await w.assert_matches_source("with manual indexing")

    @pytest.mark.parametrize(("toggle", "pattern"), [
        ("tickets", r"^\d+$"),
        ("issue_attachments", r"^\d+_\d+_\d+$"),
        ("knowledge_base", r"^kb_answer_"),
    ])
    async def test_tc_zmsim_idx_002_indexing_toggles(self, zammad_world: ZammadWorld, toggle: str,
                                                     pattern: str) -> None:
        w = zammad_world
        await w.start(base_instance(), token=KB_TOKEN, enable=False)
        assert succeeded(await w.restart(filters=off(toggle)))
        rows = await indexing_statuses(w.graph, w.connector_id)
        # Folders and other records no indexing service reads carry a status of their own; judge the item kinds.
        hit = [r for r in rows if re.match(pattern, str(r["externalRecordId"]))]
        rest = [r for r in rows if r not in hit]
        assert hit and rest, rows
        wrong = [r for r in hit if r["status"] != UNINDEXED] + [r for r in rest if r["status"] == UNINDEXED]
        assert not wrong, f"with {toggle} off: {[(r['externalRecordId'], r['status']) for r in wrong]}"
        await w.assert_matches_source(f"with {toggle} off")

    async def test_tc_zmsim_fail_007_user_and_role_listings_fail(self, zammad_world: ZammadWorld) -> None:
        w = zammad_world
        assert succeeded(await w.start(plain_instance()))
        await w.assert_matches_source("after the first sync")
        before = await w.holdings()
        w.faults(fault(r"^/api/v1/(users|roles)(/|$)", 503, max_times=500))
        outcome = await w.sync(full=True)
        w.clear_faults()
        assert not succeeded(outcome), "a full sync that could not list users and roles reported success"
        await w.assert_holdings_kept(before, "after a full sync without users and roles")
