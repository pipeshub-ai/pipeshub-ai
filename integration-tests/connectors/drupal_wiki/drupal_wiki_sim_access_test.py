# pyright: ignore-file

"""
Drupal Wiki on the simulator – who can open what
================================================

Each test changes who may read something in the simulated wiki, syncs, and checks that every probed person (the
sync account, direct and group-only members of protected spaces, people with a role but no Reader role, blocked
people, the e-mail of a replaced account, people in no protected space, someone who is nobody in the wiki) opens in
PipesHub exactly what the simulator's oracle says they may read (sim_world.py).

  TC-DWSIM-ACL-001  First sync of the whole wiki (23 spaces, every edge-case space): access parity for every person
  TC-DWSIM-ACL-002  A Reader role given to a person on a protected space, then taken away (incremental syncs)
  TC-DWSIM-ACL-003  A group given Reader on a protected space; a member added to it, removed from it; the group
                    deleted (incremental syncs)
  TC-DWSIM-ACL-004  A protected space opened to every user, then made protected again
  TC-DWSIM-ACL-005  A reader of a protected space blocked, then unblocked
  TC-DWSIM-ACL-006  A reader's e-mail changed in the wiki: the old address loses the space
  TC-DWSIM-ACL-K01  [strict xfail] A role without Reader on a protected space reads nothing (node 363)
  TC-DWSIM-ACL-K02  [strict xfail] An account replaced by a new one with the same e-mail: the blocked old account's
                    roles grant nothing to the new one
  TC-DWSIM-ACL-K03  [strict xfail] A page shared into another space is read by that space's readers (node 461)
  TC-DWSIM-ACL-K04  [strict xfail] A blocked or deleted wiki user no longer reads an open space
"""

from __future__ import annotations

import pytest

from connectors.drupal_wiki.sim_world import (
    DIRECT,
    KNOWN,
    NO_PROTECTED,
    DrupalWikiWorld,
    of_type,
    op,
    succeeded,
)

# A protected space some probed people read and some do not, an open space, the space read only through groups and
# the space whose members hold no Reader role, as the generated wiki (seed 42) has them; tests look the ids up in the
# oracle by name so a different seed fails loudly instead of testing nothing.
PROTECTED, OPEN_SPACE = "Platform", "Payments"
GROUPS_ONLY, NO_READER_SPACE = "Protected space read through groups only", "Protected space whose members hold no Reader role"


def space_id(w: DrupalWikiWorld, name: str) -> int:
    return next(int(s) for s, sp in w.x["spaces"].items() if sp["name"] == name)


def outsider_of(w: DrupalWikiWorld, sid: int) -> str:
    """A probed person with an enabled wiki account who does not read space ``sid``."""
    readers = w._readers_of(sid)
    enabled = {(u["email"] or "").lower() for u in w.x["users"] if u["status"] == "ENABLED"}
    return next(p.email for p in w.people.values() if p.why == NO_PROTECTED and p.email in enabled
                and p.email not in readers)


def reader_of(w: DrupalWikiWorld, sid: int) -> str:
    """A probed person (not the sync account) who reads space ``sid`` through a role of their own."""
    token = next(u["email"].lower() for u in w.x["users"] if u["id"] == w.x["token_user"])
    members = {m["email"].lower() for m in w.sim.members(sid)[0] if m.get("email")}
    return next(e for e in sorted(w._readers_of(sid) & members & set(w.people)) if e != token)


@pytest.mark.integration
@pytest.mark.drupal_wiki_sim
@pytest.mark.asyncio(loop_scope="session")
class TestDrupalWikiSimAccess:

    async def test_tc_dwsim_acl_001_first_sync_whole_wiki(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        assert succeeded(await w.start())
        await w.assert_matches_source("first sync of the whole wiki")

    async def test_tc_dwsim_acl_002_user_role_granted_and_revoked(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        await w.start(enable=False)
        sid = space_id(w, PROTECTED)
        w.include = {sid, space_id(w, OPEN_SPACE)}
        w.set_filters()
        assert succeeded(await w.enable())
        who = w.user_id(outsider_of(w, sid))
        w.mutate(op("member", space=sid, principal_type="user", principal_id=who))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a Reader role was given on a protected space")
        assert who in w.x["pages"][str(w.pages_in(sid)[0])]["readers"], "the grant moved no reader"
        w.mutate(op("member", space=sid, principal_type="user", principal_id=who, add=False))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after that role was taken away")

    async def test_tc_dwsim_acl_003_group_membership(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        await w.start(enable=False)
        sid = space_id(w, PROTECTED)
        w.include = {sid}
        w.set_filters()
        assert succeeded(await w.enable())
        joiner = w.user_id(outsider_of(w, sid))
        group = w.mutate(op("group_create", name="it-drupal-wiki readers"))[0]["group"]
        w.mutate(op("member", space=sid, principal_type="group", principal_id=group))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after an empty group was given Reader")
        w.mutate(op("group_member", group=group, user=joiner))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a person joined that group")
        w.mutate(op("group_member", group=group, user=joiner, add=False))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after that person left the group")
        w.mutate(op("group_member", group=group, user=joiner), op("group_delete", id=group))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the group was deleted")

    async def test_tc_dwsim_acl_004_space_opened_and_closed(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        await w.start(enable=False)
        sid = space_id(w, PROTECTED)
        w.include = {sid}
        w.set_filters()
        assert succeeded(await w.enable())
        w.mutate(op("space_update", id=sid, access="AUTHENTICATED"))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the protected space was opened")
        w.mutate(op("space_update", id=sid, access="PRIVATE"))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after it was made protected again")

    async def test_tc_dwsim_acl_005_reader_blocked_and_unblocked(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        await w.start(enable=False)
        sid = space_id(w, PROTECTED)
        w.include = {sid}
        w.set_filters()
        assert succeeded(await w.enable())
        who = w.user_id(reader_of(w, sid))
        w.mutate(op("user_status", id=who, status="DISABLED"))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a reader was blocked")
        w.mutate(op("user_status", id=who, status="ENABLED"))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the reader was unblocked")

    async def test_tc_dwsim_acl_006_reader_email_changed(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        await w.start(enable=False)
        sid = space_id(w, PROTECTED)
        w.include = {sid}
        w.set_filters()
        assert succeeded(await w.enable())
        address = reader_of(w, sid)
        w.mutate(op("user_email", id=w.user_id(address), email=f"renamed.{address}"))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a reader's e-mail changed")

    @pytest.mark.xfail(strict=True, reason=KNOWN["LEAK_MEMBER_NOT_READER"])
    async def test_tc_dwsim_acl_k01_role_without_reader(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        await w.start(enable=False)
        sid = space_id(w, NO_READER_SPACE)
        w.include = {sid}
        w.set_filters()
        assert succeeded(await w.enable())
        found = await w.assert_matches_source("members of a space hold no Reader role")
        assert not of_type(found, "LEAK_MEMBER_NOT_READER"), of_type(found, "LEAK_MEMBER_NOT_READER")[:10]

    @pytest.mark.xfail(strict=True, reason=KNOWN["LEAK_SAME_EMAIL"])
    async def test_tc_dwsim_acl_k02_replaced_account(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        await w.start(enable=False)
        sid = space_id(w, PROTECTED)
        w.include = {sid}
        w.set_filters()
        assert succeeded(await w.enable())
        w.mutate(op("user_recreate", id=w.user_id(reader_of(w, sid))))
        assert succeeded(await w.sync())
        found = await w.assert_matches_source("after a reader's account was replaced by a new one")
        assert not of_type(found, "LEAK_SAME_EMAIL"), of_type(found, "LEAK_SAME_EMAIL")[:10]

    @pytest.mark.xfail(strict=True, reason=KNOWN["LEAK_BLOCKED"])
    @pytest.mark.parametrize("change", ["blocked", "deleted"])
    async def test_tc_dwsim_acl_k04_blocked_or_deleted_reader_of_open_space(
            self, drupal_wiki_world: DrupalWikiWorld, change: str) -> None:
        w = drupal_wiki_world
        await w.start(enable=False)
        w.include = {space_id(w, OPEN_SPACE)}
        w.set_filters()
        assert succeeded(await w.enable())
        who = w.user_id(next(p.email for p in w.people.values() if p.why == DIRECT))
        w.mutate(op("user_status", id=who, status="DISABLED") if change == "blocked" else op("user_delete", id=who))
        assert succeeded(await w.sync())
        found = await w.assert_matches_source(f"after a reader of an open space was {change}")
        assert not of_type(found, "LEAK_BLOCKED"), of_type(found, "LEAK_BLOCKED")[:10]

    @pytest.mark.xfail(strict=True, reason=KNOWN["DENIED_SHARE"])
    async def test_tc_dwsim_acl_k03_page_shared_into_open_space(self, drupal_wiki_world: DrupalWikiWorld) -> None:
        w = drupal_wiki_world
        await w.start(enable=False)
        sid, open_sid = space_id(w, PROTECTED), space_id(w, OPEN_SPACE)
        w.include = {sid, open_sid}
        w.set_filters()
        assert succeeded(await w.enable())
        w.mutate(op("page_share", id=w.pages_in(sid)[0], space=open_sid))
        assert succeeded(await w.sync())
        found = await w.assert_matches_source("after a protected page was shared into an open space")
        assert not of_type(found, "DENIED_SHARE"), of_type(found, "DENIED_SHARE")[:10]
