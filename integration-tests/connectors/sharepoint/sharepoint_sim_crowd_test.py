# pyright: ignore-file

"""Many people at once, and the changes and full resync the other SharePoint simulator tests do not make.

``crowd_tenant`` adds a dozen people to the base tenant; each is given one kind of access before the first sync
(nested group, direct file grant, sharing link, SharePoint group, site owner, guest grant, none), so a mix-up
between any two kinds shows as a LEAK or DENIED for a named person.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

from connectors.sharepoint.sim_tenants import crowd_tenant
from connectors.sharepoint.sim_world import SharePointWorld, succeeded
from helper.local_auth import log_in
from helper.second_user import SecondUser

# No ``integration`` marker: dispatch only, so the core shard must not collect these.
pytestmark = [pytest.mark.sharepoint_sim_extended, pytest.mark.asyncio(loop_scope="session")]


def _email(world: SharePointWorld, key: str) -> str:
    user = next(u for u in world.expected["users"] if u["key"] == key)
    return (user["mail"] or user["upn"]).lower()


def _reads(world: SharePointWorld, person: str, item_key: str) -> bool:
    expected = world.sim.expected()
    item = next(i for i in expected["items"] if i["id"] == expected["keys"][item_key])
    return expected["keys"][person] in item["readers"]


def _access_ops() -> list[dict[str, Any]]:
    def grant(target: str, who: str) -> dict[str, Any]:
        return {"op": "grant", "target": target, "kind": "user", "ref": who, "roles": ["Read"]}

    return [
        {"op": "add_group", "key": "eng-deep", "display_name": "Engineering Deep"},
        {"op": "add_member", "group": "eng-leads", "member": "eng-deep", "kind": "group"},
        {"op": "add_member", "group": "eng-deep", "member": "gina"},
        {"op": "add_member", "group": "fin", "member": "hank"},
        {"op": "add_member", "group": "fin", "member": "nate"},
        {"op": "add_member", "group": "fin", "member": "mona"},
        grant("hr-handbook", "ivy"), grant("intranet-news", "gwen"), grant("hr-welcome", "mona"),
        grant("hr-welcome", "nate"), grant("hr-welcome", "paul"),
        grant("eng", "pinned.one"), grant("hr-salaries", "pinned.two"), grant("fin", "olga"),
        {"op": "share_link", "item": "eng-design", "scope": "users", "users": ["jack", "mona", "nate"]},
        # SharePoint group ids restart per site collection, and older simulator builds mixed a sharing link's group up
        # with another collection's group of the same number: the unused group keeps the two numbers apart.
        {"op": "add_sp_group", "site": "fin", "key": "unused", "title": "Unused"},
        {"op": "add_sp_group", "site": "fin", "key": "auditors", "title": "Auditors"},
        {"op": "add_sp_group_member", "site": "fin", "sp_group": "auditors", "kind": "user", "ref": "kim"},
        {"op": "grant", "target": "fin-docs", "kind": "spgroup", "ref": "auditors", "roles": ["Read"]},
        {"op": "set_user", "user": "mona", "enabled": False},
    ]


async def _crowd(world: SharePointWorld) -> None:
    """The crowd tenant with its grants made before the first sync, which then runs."""
    await world.start(crowd_tenant(), enable=False, guests=True)
    world.ops(*_access_ops())
    # The org admin and a PipesHub user who is not in the tenant must open nothing.
    admin_email = os.environ["PIPESHUB_TEST_USER_EMAIL"]
    world.probed[admin_email.lower()] = SecondUser(
        user_id="", graph_id="", email=admin_email, base_url=world.client.base_url,
        timeout=world.client.timeout_seconds,
        token=log_in(world.client.base_url, admin_email, os.environ["PIPESHUB_TEST_USER_PASSWORD"]))
    assert succeeded(await world.enable())


async def test_crowd_001_first_sync_parity(sharepoint_world: SharePointWorld) -> None:
    """Twenty accounts, one of them disabled before the first sync: each opens exactly what it may read."""
    w = sharepoint_world
    await _crowd(w)
    assert len(w.probed) >= 20
    for person, item in (("gina", "eng-roadmap"), ("ivy", "hr-handbook"), ("jack", "eng-design"),
                         ("kim", "fin-budget"), ("gwen", "intranet-news"), ("olga", "fin-budget"),
                         ("pinned.one", "eng-sub-file"),
                         ("pinned.two", "hr-q1")):
        assert _reads(w, person, item), f"the tenant does not give {person} {item}: the case proves nothing"
    for person, item in (("liam", "fin-budget"), ("mona", "hr-welcome"), ("ivy", "hr-welcome")):
        assert not _reads(w, person, item)
    await w.assert_matches_source("CROWD-001 first sync")


async def test_crowd_002_incremental_access_changes(sharepoint_world: SharePointWorld) -> None:
    """One incremental sync: a direct grant revoked and another added, a member added to a nested group, and a
    person with a direct grant deleted."""
    w = sharepoint_world
    await _crowd(w)
    await w.assert_matches_source("CROWD-002 before")
    w.ops(
        {"op": "revoke", "target": "hr-handbook", "kind": "user", "ref": "ivy"},
        {"op": "grant", "target": "fin-budget", "kind": "user", "ref": "liam", "roles": ["Read"]},
        {"op": "add_member", "group": "eng-deep", "member": "liam"},
        {"op": "delete_user", "user": "paul"},
    )
    assert _reads(w, "liam", "eng-roadmap") and not _reads(w, "paul", "hr-welcome")
    assert succeeded(await w.sync())
    await w.assert_matches_source("CROWD-002 after one incremental sync")


async def test_crowd_003_restore_move_and_odd_names(sharepoint_world: SharePointWorld) -> None:
    """A deleted folder restored, a file moved into a restricted folder and out again, and files with names in
    other scripts and near the length limit."""
    w = sharepoint_world
    await _crowd(w)
    salaries = w.key("hr-salaries")
    w.ops({"op": "delete", "item": "hr-salaries"})
    assert succeeded(await w.sync())
    await w.assert_matches_source("CROWD-003 folder deleted")
    long_name = "ü" * 120 + ".docx"
    w.ops(
        {"op": "restore", "item": salaries},
        {"op": "move", "item": "eng-design", "parent": "eng-restricted"},
        {"op": "add_file", "parent": "eng-specs", "key": "uni", "name": "Überblick 概要 🚀.pdf"},
        {"op": "add_file", "parent": "eng-specs", "key": "long", "name": long_name},
    )
    assert succeeded(await w.sync())
    await w.assert_matches_source("CROWD-003 restored, moved in, added")
    await w.assert_hierarchy_matches_source("CROWD-003 parents")
    w.ops({"op": "move", "item": "eng-design", "parent": "eng-specs"})
    assert succeeded(await w.sync())
    await w.assert_matches_source("CROWD-003 moved out again")


async def test_crowd_004_full_resync_keeps_ids(sharepoint_world: SharePointWorld) -> None:
    """A full resync keeps every surviving record's id and picks up a file added meanwhile."""
    w = sharepoint_world
    await _crowd(w)
    before = {r["externalRecordId"]: r["id"] for r in await w.records()}
    w.ops({"op": "add_file", "parent": "eng-specs", "key": "unseen", "name": "unseen.docx"},
          {"op": "delete", "item": "fin-budget"})
    assert succeeded(await w.sync(full=True))
    await w.assert_matches_source("CROWD-004 full resync")
    after = {r["externalRecordId"]: r["id"] for r in await w.records() if not r.get("isDeleted")}
    changed = {e for e in before.keys() & after.keys() if before[e] != after[e]}
    assert not changed, f"records got new ids: {changed}"
    lost = before.keys() - after.keys() - {w.key("fin-budget")}
    assert not lost, f"records lost by the full resync: {lost}"


@pytest.mark.xfail(strict=True, reason=(
    "PipesHub bug: a person disabled in Entra ID keeps their own grants (a direct file grant, a sharing link) after "
    "an incremental sync. The disabled set filters grants as they are written and re-reads group members "
    "(sharepoint_online/connector.py _sync_users, _user_may_be_granted); unchanged items are not rewritten"))
async def test_crowd_005_disabled_person_keeps_no_direct_grant(sharepoint_world: SharePointWorld) -> None:
    w = sharepoint_world
    await _crowd(w)
    await w.assert_matches_source("CROWD-005 before")
    w.ops({"op": "set_user", "user": "nate", "enabled": False})
    assert not _reads(w, "nate", "hr-welcome") and not _reads(w, "nate", "eng-design")
    assert succeeded(await w.sync())
    await w.assert_matches_source("CROWD-005 disabled, one incremental sync")


async def test_crowd_006_full_resync_removes_a_disabled_persons_grants(sharepoint_world: SharePointWorld) -> None:
    """What CROWD-005's gap leaves behind goes with a full resync."""
    w = sharepoint_world
    await _crowd(w)
    w.ops({"op": "set_user", "user": "nate", "enabled": False})
    assert succeeded(await w.sync())
    assert succeeded(await w.sync(full=True))
    await w.assert_matches_source("CROWD-006 disabled, then a full resync")
