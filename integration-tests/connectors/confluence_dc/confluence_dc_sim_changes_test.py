# pyright: ignore-file

"""
Confluence Data Center on the simulator – changes between syncs
================================================================

One connector over the whole site; each test changes the site the way a Data Center user or administrator would, runs
one incremental sync, and checks that every probed person still lists exactly what Data Center lets them read (pages,
blog posts, comments and attachments each, cdc_sim_world.py). The tests share the connector and run in order; each
one also checks that its change moved at least one probed person's view, or it would prove nothing.

Content changes go through Data Center's REST API as the connector's account; permission, group, account and move
changes through the simulator's ``/_sim/confluencedc/change``, which writes the audit event Data Center logs for
each (a restriction change, a move and a delete give the page no new version, so the connector must find them in
the audit log). Old pages (months untouched) are used for those, so the 24-hour look-back of an incremental sync
does not find them by accident.

  TC-CDCSIM-INC-001  A new page under an old one, a blog post, a comment on the old page and an attachment arrive
                     (strict xfail: the comment does not)
  TC-CDCSIM-INC-002  A page edited and renamed keeps its record; its revision is the new version
  TC-CDCSIM-INC-003  A page edited three times between syncs is one record at the last version (page history)
  TC-CDCSIM-INC-004  A view restriction on an old parent page reaches its whole subtree; removing it gives it back
  TC-CDCSIM-INC-005  An old page with children moved into a team-only space takes that space's readers
  TC-CDCSIM-INC-006  A page trashed (its children move up), restored, and another trashed and purged
  TC-CDCSIM-ACC-002  Space View granted to a user, a group and anonymous on the team-only space, then revoked
  TC-CDCSIM-ACC-003  A person added to a space's group, then removed; a group nested in it, then taken out
  TC-CDCSIM-ACC-004  A person disabled, another deleted, a third losing "Can use" (strict xfail: the disabled one
                     keeps access)
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from connectors.confluence_dc.cdc_sim_world import (
    KNOWN_BUGS,
    ConfluenceDcSimWorld,
    KnownBug,
    Viewer,
    World,
    raise_known,
    xfail_known,
)

TAG = uuid.uuid4().hex[:6]


async def _ready(w: ConfluenceDcSimWorld) -> None:
    if not w.connector_id:
        assert str(await w.start()).lower() == "succeeded"
        await w.assert_matches_source("first sync")


def _counts(w: ConfluenceDcSimWorld, world: World | None = None) -> dict[str, int]:
    world = world or World.read(w.sim)
    return {v.email: sum(1 for it in world.items.values() if v.expect_as in it.readers and not it.archived)
            for v in w.people}


def _moved(before: dict[str, int], after: dict[str, int], what: str) -> None:
    assert before != after, f"{what} changed no probed person's view: the test proves nothing"


def _open_spaces(world: World) -> list[str]:
    """Shared spaces whose items the most people read, most read first."""
    readers: dict[str, set[str]] = {}
    for it in world.items.values():
        key = world.space_of.get(world.owner(it))
        if key and not it.archived and not key.startswith("~"):
            readers.setdefault(key, set()).update(it.readers)
    return sorted(readers, key=lambda k: -len(readers[k]))


def _team_space(world: World) -> str:
    return _open_spaces(world)[-1]


def _old_unique_parent(world: World, space: str, *, exclude: set[str] = frozenset()) -> str:
    """An old page of ``space`` with children, whose title no other content has."""
    titles = [t for t in world.titles.values()]
    children = {}
    for pid, anc in world.ancestors.items():
        if anc:
            children.setdefault(anc[-1], []).append(pid)
    for pid in sorted(world.space_of, key=lambda p: world.modified.get(p, 0)):
        if (world.space_of[pid] == space and pid in children and world.ancestors.get(pid) and pid not in exclude
                and titles.count(world.titles[pid]) == 1 and world.items.get(pid) and world.items[pid].kind == "page"):
            return pid
    pytest.skip(f"space {space} has no old page with children and a unique title")


def _member_of(w: ConfluenceDcSimWorld, world: World, space: str, inside: bool) -> Viewer:
    """A probed simulated member who can (or cannot) read ``space``."""
    owners = [i for i, k in world.space_of.items() if k == space]
    for v in w.people:
        if v.category in ("member", "reads-everything", "space-user-grant", "nested-group", "named-on-restriction",
                          "personal-space-owner") and v.email == v.expect_as:
            reads = any(v.email in world.items[o].readers for o in owners if o in world.items)
            if reads == inside and (inside or v.category != "reads-everything"):
                return v
    pytest.skip(f"no probed member {'inside' if inside else 'outside'} space {space}")


def _username(w: ConfluenceDcSimWorld, email: str) -> str:
    return next(u["username"] for u in w.sim.users() if u["email"].lower() == email)


@pytest.mark.integration
@pytest.mark.confluence_dc_sim
@pytest.mark.asyncio(loop_scope="session")
class TestConfluenceDcSimChanges:

    @pytest.mark.xfail(strict=True, raises=KnownBug, reason=KNOWN_BUGS["new-comment-on-unchanged-page"])
    async def test_tc_cdcsim_inc_001_new_content(self, confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        await _ready(w)
        world = World.read(w.sim)
        space = _open_spaces(world)[0]
        parent = _old_unique_parent(world, space)
        page = w.create(space, f"CDC IT new page {TAG}", f"New page of run {TAG}.", parent=parent)
        blog = w.create(space, f"CDC IT new blog post {TAG}", f"New blog post of run {TAG}.", kind="blogpost")
        comment = w.comment(parent, f"A new comment of run {TAG} on an old page.")
        att = w.attach(page, f"notes-{TAG}.txt", f"attachment of run {TAG}".encode())
        await w.sync()
        for ext in (page, blog, att):
            assert await w.record_of(ext), f"{ext} has no record after the incremental sync"
        await w.assert_matches_source(
            "TC-CDCSIM-INC-001 after new content",
            known=lambda p: "new-comment-on-unchanged-page" if p.get("id") == comment else None)
        raise_known(w, "new-comment-on-unchanged-page")

    async def test_tc_cdcsim_inc_002_edit_and_rename(self, confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        await _ready(w)
        world = World.read(w.sim)
        page = _old_unique_parent(world, _open_spaces(world)[0])
        before = await w.record_of(page)
        assert before, f"page {page} has no record"
        w.update(page, title=f"CDC IT renamed {TAG}", text=f"Second edition of run {TAG}.")
        version = int(w.current(page)["version"]["number"])
        await w.sync()
        after = await w.record_of(page)
        assert after and after["id"] == before["id"], "an edited page got a new record"
        assert after["name"] == f"CDC IT renamed {TAG}", f"the record kept the old name: {after['name']!r}"
        assert str(after["revision"]) == str(version), f"revision {after['revision']!r}, page version {version}"
        await w.assert_matches_source("TC-CDCSIM-INC-002 after an edit and a rename")
        xfail_known(w)

    async def test_tc_cdcsim_inc_003_page_history(self, confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        await _ready(w)
        world = World.read(w.sim)
        page = next(p for p in sorted(world.space_of) if world.space_of[p] == _open_spaces(world)[1]
                    and world.items.get(p) and world.items[p].kind == "page")
        before = await w.record_of(page)
        for n in range(3):
            w.update(page, text=f"Version {n} of run {TAG}.")
        version = int(w.current(page)["version"]["number"])
        await w.sync()
        rows = [r for r in await w.records() if str(r["ext"]) == page]
        assert len(rows) == 1 and rows[0]["id"] == before["id"], f"page history made {len(rows)} records"
        assert str(rows[0]["revision"]) == str(version), f"revision {rows[0]['revision']!r}, last version {version}"
        await w.assert_matches_source("TC-CDCSIM-INC-003 after three versions")
        xfail_known(w)

    async def test_tc_cdcsim_inc_004_inherited_restriction(self, confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        await _ready(w)
        world = World.read(w.sim)
        space = _open_spaces(world)[0]
        parent = _old_unique_parent(world, space)
        reader = _member_of(w, world, space, inside=True)
        before = _counts(w, world)
        w.sim.change("restrict", title=world.titles[parent], users=[_username(w, reader.email)])
        _moved(before, _counts(w), "a view restriction")
        await w.sync()
        await w.assert_matches_source("TC-CDCSIM-INC-004 after a view restriction on a parent")
        w.sim.change("unrestrict", title=world.titles[parent])
        await w.sync()
        await w.assert_matches_source("TC-CDCSIM-INC-004 after the restriction was removed")
        xfail_known(w)

    async def test_tc_cdcsim_inc_005_move_to_team_space(self, confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        await _ready(w)
        world = World.read(w.sim)
        source, team = _open_spaces(world)[0], _team_space(world)
        page = _old_unique_parent(world, source, exclude={world.by_title(f"CDC IT renamed {TAG}")}
                                  if f"CDC IT renamed {TAG}" in world.titles.values() else set())
        target = next((p for p in sorted(world.space_of) if world.space_of[p] == team and not world.ancestors.get(p)
                       and list(world.titles.values()).count(world.titles[p]) == 1), None)
        if target is None:
            pytest.skip(f"the team space {team} has no root page with a unique title")
        before = _counts(w, world)
        w.sim.change("move", title=world.titles[page], parent=world.titles[target])
        _moved(before, _counts(w), "a move into the team space")
        await w.sync()
        await w.assert_matches_source(f"TC-CDCSIM-INC-005 after a subtree moved from {source} to {team}")
        xfail_known(w)

    async def test_tc_cdcsim_inc_006_trash_restore_purge(self, confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        await _ready(w)
        world = World.read(w.sim)
        space = _open_spaces(world)[1]
        page = _old_unique_parent(world, space)
        doomed = w.create(space, f"CDC IT to purge {TAG}", "Trashed, then purged.")
        await w.sync()
        before = w.trash(page)
        w.trash(doomed)
        w.purge(doomed)
        await w.sync()
        assert not await w.record_of(page), "a trashed page is still live"
        assert not await w.record_of(doomed), "a purged page is still live"
        await w.assert_matches_source("TC-CDCSIM-INC-006 after a trash (children lifted) and a purge")
        w.restore(before)
        await w.sync()
        restored = await w.record_of(page)
        assert restored, "a restored page did not come back"
        await w.assert_matches_source("TC-CDCSIM-INC-006 after the page was restored")
        xfail_known(w)

    async def test_tc_cdcsim_acc_002_space_grants(self, confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        await _ready(w)
        world = World.read(w.sim)
        team = _team_space(world)
        outsider = _member_of(w, world, team, inside=False)
        group = _group_outside(w, team)
        steps: list[dict[str, Any]] = [
            {"who_type": "user", "who": _username(w, outsider.email)},
            {"who_type": "group", "who": group},
            {"who_type": "anonymous", "who": ""},
        ]
        try:
            for step in steps:
                before = _counts(w)
                w.sim.change("grant_space", space=team, **step)
                _moved(before, _counts(w), f"space View for {step['who_type']}")
                await w.sync()
                await w.assert_matches_source(f"TC-CDCSIM-ACC-002 after {team} View granted to {step['who_type']}")
        finally:
            for step in reversed(steps):
                w.sim.change("revoke_space", space=team, **step)
        await w.sync()
        await w.assert_matches_source(f"TC-CDCSIM-ACC-002 after every grant on {team} was revoked")
        xfail_known(w)

    async def test_tc_cdcsim_acc_003_group_membership(self, confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        await _ready(w)
        world = World.read(w.sim)
        team = _team_space(world)
        grants = [g for g in w.sim.space_reads(team) if g["type"] == "group"]
        if not grants:
            pytest.skip(f"no group holds View on {team}")
        group = grants[0]["name"]
        person = _member_of(w, world, team, inside=False)
        before = _counts(w, world)
        w.sim.change("member_add", group=group, who=_username(w, person.email))
        _moved(before, _counts(w), "a group membership")
        await w.sync()
        await w.assert_matches_source(f"TC-CDCSIM-ACC-003 after a person joined {group}")
        w.sim.change("member_remove", group=group, who=_username(w, person.email))
        await w.sync()
        await w.assert_matches_source(f"TC-CDCSIM-ACC-003 after the person left {group}")
        child = _group_outside(w, team)
        before = _counts(w)
        w.sim.change("nest", parent=group, child=child)
        _moved(before, _counts(w), "a nested group")
        await w.sync()
        await w.assert_matches_source(f"TC-CDCSIM-ACC-003 after {child} was nested in {group}")
        w.sim.change("unnest", parent=group, child=child)
        await w.sync()
        await w.assert_matches_source(f"TC-CDCSIM-ACC-003 after {child} was taken out of {group}")
        xfail_known(w)

    @pytest.mark.xfail(strict=True, raises=KnownBug, reason=KNOWN_BUGS["disabled-user-keeps-access"])
    async def test_tc_cdcsim_acc_004_accounts(self, confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        await _ready(w)
        members = [v for v in w.people if v.category == "member"]
        if len(members) < 3:
            pytest.skip("fewer than three probed members")
        before = _counts(w)
        w.sim.change("deactivate", who=_username(w, members[0].email))
        w.sim.change("delete_user", who=_username(w, members[1].email))
        w.sim.change("member_remove", group="confluence-users", who=_username(w, members[2].email))
        _moved(before, _counts(w), "disabling, deleting and unlicensing accounts")
        await w.sync()
        await w.assert_matches_source("TC-CDCSIM-ACC-004 after a person was disabled, one deleted, one unlicensed")
        raise_known(w, "disabled-user-keeps-access")


def _group_outside(w: ConfluenceDcSimWorld, space: str) -> str:
    """A team group holding no View on ``space`` with a probed, active member who cannot read ``space`` now."""
    inside = {g["name"] for g in w.sim.space_reads(space) if g["type"] == "group"}
    groups = w.sim.dc("GET", "/rest/api/group", params={"limit": 200})["results"]
    world = World.read(w.sim)
    readers = {r for o, k in world.space_of.items() if k == space and o in world.items for r in world.items[o].readers}
    active = {u["email"].lower() for u in w.sim.users() if u["email"] and u["active"] and u["canUse"]}
    probed = {v.email for v in w.people} & active - readers
    for g in sorted(groups, key=lambda g: g["name"]):
        name = g["name"]
        if name in inside or name.startswith(("confluence-", "jira-", "atlassian-")):
            continue
        members = w.sim.dc("GET", f"/rest/api/group/{name}/member", params={"limit": 200})["results"]
        if any((m.get("email") or "").lower() in probed for m in members):
            return name
    pytest.skip(f"no team group with probed members outside {space}")
