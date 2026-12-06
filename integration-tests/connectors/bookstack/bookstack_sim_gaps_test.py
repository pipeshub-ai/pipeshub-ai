# pyright: ignore-file

"""
BookStack on the simulator – many people, identity changes, filters, indexing settings and listing faults
=========================================================================================================

  TC-BSSIM-PAR-001   Nineteen people (direct, several roles, no role, an owner-only role, no PipesHub account in
                     BookStack, the admin) open exactly what BookStack lets them view
  TC-BSSIM-ACL-007   A user whose e-mail address changes in BookStack: the account with the old address loses
                     access, the one with the new address gains it
  TC-BSSIM-ACL-008   A deleted role takes its pages away from its members
  TC-BSSIM-ACL-009   A user created after the first sync gains access; a user taken out of every role loses it
  TC-BSSIM-SYNC-009  A renamed book and chapter keep their pages' records; a full sync keeps every record id
  TC-BSSIM-FILT-001  An "in" book filter syncs only that book; changing it removes the old book's pages and adds
                     the new one's
  TC-BSSIM-FILT-002  A created-date filter keeps only newer pages, and removes older ones already synced
  TC-BSSIM-FILT-003  The same for the modified-date filter
  TC-BSSIM-IDX-001   Manual indexing: pages are synced and not indexed until one is asked for
  TC-BSSIM-FAIL-005  A full sync whose user and role listings fail takes nobody's access away
"""

import os
import time
import uuid

import pytest
from connectors.bookstack.sim_instances import USERS, base_instance, plain_instance
from connectors.bookstack.sim_world import BookStackWorld, fault, succeeded
from helper.second_user import SecondUser, source_user_account
from helper.sim_indexing import MANUAL, UNINDEXED, index_on_demand, indexing_statuses

DAY = 86400


def _account(w: BookStackWorld, email: str) -> SecondUser:
    """A PipesHub account for ``email``, kept for the session and probed by this test."""
    user = w.people.get(email) or source_user_account(w.client, email, f"BookStack sim {email.split('@')[0]}")
    w.people[email] = w.probed[email] = user
    return user


def _admin(w: BookStackWorld) -> None:
    """The PipesHub admin, held to the same rule as everyone: BookStack's answer for that e-mail address."""
    w.client._ensure_access_token()
    token = w.client._headers()["Authorization"].split(" ", 1)[1]
    email = os.environ["PIPESHUB_TEST_USER_EMAIL"].lower()
    w.probed[email] = SecondUser(user_id="", graph_id="", email=email, token=token,
                                 base_url=w.client.base_url, timeout=w.client.timeout_seconds)


async def _by_external(w: BookStackWorld) -> dict[str, str]:
    return {r["externalRecordId"]: r["id"] for r in await w.records()}


def _pages(w: BookStackWorld, *keys: str) -> set[str]:
    return {f"page/{w.key(k)}" for k in keys}


async def _restart(w: BookStackWorld, sync_filters: dict) -> str | None:
    w.client.toggle_sync(w.connector_id, enable=False)
    await w._wait_idle()
    w.client.update_connector_filters_sync_config(w.connector_id, filters={"sync": {"values": sync_filters}})
    return await w.enable()


@pytest.mark.integration
@pytest.mark.bookstack_sim
@pytest.mark.asyncio(loop_scope="session")
class TestBookStackSimGaps:

    async def test_tc_bssim_par_001_many_people(self, bookstack_world: BookStackWorld) -> None:
        w = bookstack_world
        extra = [("ivy", ["editor"]), ("jon", ["viewer"]), ("kim", ["finance"]), ("lee", ["readers"]),
                 ("mia", ["authors"]), ("ned", []), ("oto", ["finance", "readers"]), ("pam", ["viewer", "authors"]),
                 ("quin", ["editor", "finance"])]
        users = USERS + [{"key": k, "name": k.title(), "email": f"{k}@example.com", "roles": r} for k, r in extra]
        for key, _ in extra:
            email = f"{key}@example.com"
            w.people.setdefault(email, source_user_account(w.client, email, f"BookStack sim {key}"))
        assert succeeded(await w.start(base_instance(users=users)))
        _account(w, "outsider-bs@example.com")  # a PipesHub user BookStack does not know
        _admin(w)
        assert len(w.probed) >= 16, sorted(w.probed)
        await w.assert_matches_source(f"{len(w.probed)} people after the first sync")

    async def test_tc_bssim_acl_007_changed_email(self, bookstack_world: BookStackWorld) -> None:
        w = bookstack_world
        old, new = "ren-old@example.com", f"ren-{uuid.uuid4().hex[:6]}@example.com"
        users = USERS + [{"key": "ren", "name": "Ren", "email": old, "roles": ["editor"]}]
        w.people.setdefault(old, source_user_account(w.client, old, "BookStack sim Ren"))
        w.people[new] = source_user_account(w.client, new, "BookStack sim Ren new")
        assert succeeded(await w.start(plain_instance(users=[dict(u) for u in users])))
        await w.assert_matches_source("before the e-mail change")
        w.ops({"op": "update_user", "id": "ren", "data": {"email": new}})
        await w.sync()
        w.probed[new] = w.people[new]
        await w.assert_matches_source("after Ren's e-mail address changed")

    async def test_tc_bssim_acl_008_deleted_role(self, bookstack_world: BookStackWorld) -> None:
        w = bookstack_world
        assert succeeded(await w.start(plain_instance()))
        w.ops({"op": "delete_role", "id": "role:finance"})
        await w.sync()
        await w.assert_matches_source("after the Finance role was deleted")

    async def test_tc_bssim_acl_009_new_user_and_user_without_roles(self, bookstack_world: BookStackWorld) -> None:
        w = bookstack_world
        email = f"new-{uuid.uuid4().hex[:6]}@example.com"
        w.people[email] = source_user_account(w.client, email, "BookStack sim New")
        assert succeeded(await w.start(plain_instance()))
        w.ops({"op": "create_user", "key": "newbie", "data": {"name": "New", "email": email,
                                                             "roles": ["@role:editor"]}},
              {"op": "update_user", "id": "bob", "data": {"roles": []}})
        await w.sync()
        w.probed[email] = w.people[email]
        await w.assert_matches_source("after a new editor joined and Bob lost every role")

    async def test_tc_bssim_sync_009_renamed_containers_and_full_sync(self, bookstack_world: BookStackWorld) -> None:
        w = bookstack_world
        assert succeeded(await w.start(plain_instance()))
        before = await _by_external(w)
        w.ops({"op": "update_book", "id": "handbook", "data": {"name": "Company handbook"}},
              {"op": "update_chapter", "id": "policies", "data": {"name": "Rules"}})
        assert succeeded(await w.sync())
        assert await _by_external(w) == before, "renaming a book and a chapter changed the pages' records"
        names = {g["externalGroupId"]: g["name"] for g in await w.record_groups()}
        assert names[f"book/{w.key('handbook')}"] == "Company handbook", names
        assert names[f"chapter/{w.key('policies')}"] == "Rules", names
        assert succeeded(await w.sync(full=True))
        assert await _by_external(w) == before, "a full sync changed record ids"
        await w.assert_matches_source("after renames and a full sync")

    async def test_tc_bssim_filt_001_book_in_filter(self, bookstack_world: BookStackWorld) -> None:
        w = bookstack_world
        await w.start(plain_instance(), enable=False)

        def book(key: str) -> dict:
            return {"book_ids": {"operator": "in", "value": [str(w.key(key))], "type": "list"}}

        w.client.update_connector_filters_sync_config(w.connector_id, filters={"sync": {"values": book("finance")}})
        assert succeeded(await w.enable())
        assert set(await _by_external(w)) == _pages(w, "budget", "frank_plan")
        assert succeeded(await _restart(w, book("engineering")))
        want = _pages(w, "internal_notes", "runbook", "secret")
        assert set(await _by_external(w)) == want, "after the filter moved from Finance to Engineering"

    @pytest.mark.parametrize("filter_name", ["created", "modified"])
    async def test_tc_bssim_filt_002_003_date_filters(self, bookstack_world: BookStackWorld,
                                                      filter_name: str) -> None:
        w = bookstack_world
        assert succeeded(await w.start(plain_instance()))
        old = set(await _by_external(w))
        w.ops({"op": "advance", "seconds": 2 * DAY},
              {"op": "create_page", "key": "fresh", "data": {"book_id": "@handbook", "name": "Fresh"}})
        assert succeeded(await w.sync())
        after = {filter_name: {"operator": "is_after", "type": "datetime",
                               "value": {"start": int((time.time() + DAY) * 1000), "end": None}}}
        assert succeeded(await _restart(w, after))
        got = set(await _by_external(w))
        assert got == _pages(w, "fresh"), f"{filter_name} filter kept {sorted(got & old)}"
        assert succeeded(await _restart(w, {}))
        assert set(await _by_external(w)) == old | _pages(w, "fresh"), "clearing the filter"

    async def test_tc_bssim_idx_001_manual_indexing(self, bookstack_world: BookStackWorld) -> None:
        w = bookstack_world
        await w.start(plain_instance(), enable=False)
        w.client.update_connector_filters_sync_config(w.connector_id, filters=MANUAL)
        assert succeeded(await w.enable())
        w.ops({"op": "create_page", "key": "later", "data": {"book_id": "@handbook", "name": "Later"}})
        assert succeeded(await w.sync())
        rows = await indexing_statuses(w.graph, w.connector_id)
        assert rows and {r["status"] for r in rows} == {UNINDEXED}, rows
        later = next(r for r in rows if r["externalRecordId"] == f"page/{w.key('later')}")
        await index_on_demand(w.probed["bob@example.com"], w.graph, w.connector_id, later["id"])
        await w.assert_matches_source("with manual indexing")

    async def test_tc_bssim_fail_005_user_and_role_listings_fail(self, bookstack_world: BookStackWorld) -> None:
        w = bookstack_world
        assert succeeded(await w.start(plain_instance()))
        w.faults(fault(r"^/api/(users|roles)(/|$)", 503, max_times=500))
        outcome = await w.sync(full=True)
        w.clear_faults()
        assert not succeeded(outcome), "a full sync that could not list users and roles reported success"
        await w.assert_matches_source("after a full sync without users and roles")
