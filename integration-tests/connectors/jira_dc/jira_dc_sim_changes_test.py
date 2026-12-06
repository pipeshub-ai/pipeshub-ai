# pyright: ignore-file

"""
Jira Data Center on the simulator – incremental changes to issues and to who may browse them
============================================================================================

One connector over the whole site, synced once; each test changes the site, runs one incremental sync and checks
that every probed person lists exactly what Jira lets them browse (jdc_sim_world.py). A test that changes access
also checks that the change moved a probed person's view, or it would prove nothing; the change is undone at its end
(and checked again), so the tests do not depend on each other's order.

  TC-JDCSIM-INC-001  A new issue with an attachment; an attachment and a comment on an old issue
  TC-JDCSIM-INC-002  Summary and description edited: the same record, renamed, at the new revision
  TC-JDCSIM-INC-003  An issue moved to another project: the same record, the new project's readers
  TC-JDCSIM-INC-004  An issue given a security level, then cleared
  TC-JDCSIM-INC-005  An issue deleted (Data Center tells only its audit log), with its attachments
  TC-JDCSIM-ACC-003  Group membership granted, then revoked
  TC-JDCSIM-ACC-004  A group nested in a group a project grants Browse to, then un-nested
  TC-JDCSIM-ACC-005  Project role membership granted, then revoked
  TC-JDCSIM-ACC-006  Browse granted to a user, then to "anyone" (every logged-in user), then revoked
  TC-JDCSIM-ACC-007  Security level membership granted, then revoked (no issue changes)
  TC-JDCSIM-ACC-008  A person deactivated, then reactivated; a person's Jira product access removed, then given back
"""

from __future__ import annotations

from typing import Any

import pytest
from connectors.jira_dc.jdc_sim_world import FILE_PREFIX, JiraDcSimWorld, Viewer, World

MEMBERS = ("member", "group-member", "role-member", "browse-user-holder", "project-lead")


async def _started(w: JiraDcSimWorld) -> None:
    if not w.connector_id:
        assert str(await w.start()).lower() == "succeeded"
        await w.assert_matches_source("first sync")


def _project_with(w: JiraDcSimWorld, holder: str) -> tuple[str, dict[str, Any]]:
    """A project whose Browse holders include one of this kind, with issues: (key, that holder)."""
    sizes = {p: len(World.read(w.sim).project_issues(p)) for p in (x["key"] for x in w.sim.projects())}
    for key in sorted(sizes, key=lambda k: (sizes[k], k)):
        if not sizes[key]:
            continue
        found = next((h for h in w.sim.browse_holders(key) if h.get("type") == holder), None)
        if found:
            return key, found
    pytest.skip(f"no project grants Browse to a {holder} holder")


def _sync_only_project(w: JiraDcSimWorld) -> str:
    """A project with issues only the connector's account browses (its one Browse holder)."""
    svc = next(u for u in w.sim.users() if u["idx"] == 0)
    for p in w.sim.projects():
        holders = w.sim.browse_holders(p["key"])
        if World.read(w.sim).project_issues(p["key"]) and all(
                h.get("type") == "user" and h.get("parameter") in (svc["key"], svc["username"]) for h in holders):
            return p["key"]
    pytest.skip("no project only the connector's account browses")


def _outsider_of(w: JiraDcSimWorld, project: str) -> Viewer:
    """A probed, active, licensed member who browses no issue of ``project`` now."""
    issues = set(World.read(w.sim).project_issues(project))
    for v in w.people:
        if v.category in MEMBERS:
            a = w.sim.access(v.email)
            if a.get("active") and a.get("licensed") and not issues & {str(i) for i in a.get("jira_ids") or []}:
                return v
    pytest.skip(f"every probed member already browses {project}")


def _username(w: JiraDcSimWorld, email: str) -> str:
    return next(u["username"] for u in w.sim.users() if (u["email"] or "").lower() == email.lower())


def _product_groups(w: JiraDcSimWorld, username: str) -> list[str]:
    """The groups of Jira's application roles this user is a member of: what gives them Jira product access."""
    roles = w.sim.jira("GET", "/rest/api/2/applicationrole")
    groups = sorted({g for r in roles if r.get("key") != "jira-product-discovery" for g in r.get("groups") or []})
    return [g for g in groups if username in w.sim.group_members(g)]


async def _changed(w: JiraDcSimWorld, label: str, who: Viewer, project: str, *, sees: bool) -> None:
    """One incremental sync; then ``who`` browses ``project`` in Jira (or not), and PipesHub matches Jira."""
    issues = set(World.read(w.sim).project_issues(project))
    assert bool(w.view(who.email) & issues) == sees, f"{label}: the change did not move {who.email}'s view in Jira"
    await w.sync()
    await w.assert_matches_source(label)


@pytest.mark.integration
@pytest.mark.jira_dc_sim
@pytest.mark.asyncio(loop_scope="session")
class TestJiraDcSimChanges:

    async def test_tc_jdcsim_inc_001_new_issue_attachment_comment(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        await _started(w)
        project, _ = _project_with(w, "group")
        made = w.create_issue(project, "TC-JDCSIM-INC-001 new issue", "Created by the jira_dc_sim suite.")
        new_file = w.attach(made["key"], "inc-001-new.txt", b"a file on a new issue")
        world = World.read(w.sim)
        old = next(i for i in world.project_issues(project) if i != str(made["id"]))
        old_key = world.issues[old]["key"]
        old_file = w.attach(old_key, "inc-001-old.txt", b"a file on an old issue")
        w.comment(old_key, "TC-JDCSIM-INC-001 a comment on an old issue")
        await w.sync()
        await w.assert_matches_source("TC-JDCSIM-INC-001")
        live = {str(r["ext"]) for r in await w.records()}
        for ext in (str(made["id"]), f"{FILE_PREFIX}{new_file}", f"{FILE_PREFIX}{old_file}"):
            assert ext in live, f"{ext} has no live record after the incremental sync"

    async def test_tc_jdcsim_inc_002_edit_and_rename(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        await _started(w)
        project, _ = _project_with(w, "group")
        iid = World.read(w.sim).project_issues(project)[0]
        before = await w.record_of(iid)
        assert before, f"issue {iid} has no record"
        key = World.read(w.sim).issues[iid]["key"]
        w.edit_issue(key, summary="TC-JDCSIM-INC-002 renamed", description="Edited by the jira_dc_sim suite.")
        await w.sync()
        await w.assert_matches_source("TC-JDCSIM-INC-002")
        after = await w.record_of(iid)
        assert after and after["id"] == before["id"], f"the edit gave {key} a new record: {before} -> {after}"
        assert "TC-JDCSIM-INC-002 renamed" in str(after["name"]), f"{key} was not renamed: {after['name']}"
        assert after["revision"] != before["revision"], f"{key} kept its revision {before['revision']}"

    async def test_tc_jdcsim_inc_003_move(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        await _started(w)
        views = {v.email: w.view(v.expect_as) for v in w.people}
        moved = (w.sim.advance(move=1).get("move") or [None])[0]
        if not moved:
            pytest.skip("the simulator found no issue to move")
        iid = str(moved["issue_id"])
        before = await w.record_of(iid)
        await w.sync()
        await w.assert_matches_source(f"TC-JDCSIM-INC-003 {moved['old_key']} -> {moved['new_key']}")
        after = await w.record_of(iid)
        assert before and after and after["id"] == before["id"], f"the move gave {moved['old_key']} a new record"
        changed = [v.email for v in w.people if (iid in views[v.email]) != (iid in w.view(v.expect_as))]
        assert changed, f"the move {moved} changed no probed person's view of the issue: it proves nothing"

    async def test_tc_jdcsim_inc_004_security_level(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        await _started(w)
        project = next((p["key"] for p in w.sim.projects()
                        if (w.sim.jira("GET", f"/rest/api/2/project/{p['key']}/securitylevel").get("levels"))
                        and World.read(w.sim).project_issues(p["key"])), None)
        if project is None:
            pytest.skip("no project with issue security levels")
        levels = [lv["name"] for lv in w.sim.jira("GET", f"/rest/api/2/project/{project}/securitylevel")["levels"]]
        world = World.read(w.sim)
        iid = next(i for i in world.project_issues(project) if world.issues[i].get("level") is None
                   and not world.issues[i].get("parent_id"))
        key = world.issues[iid]["key"]
        readers = {v.email for v in w.people if iid in w.view(v.expect_as)}
        w.sim.mutate({"op": "security", "issue": key, "level": levels[-1]})
        assert {v.email for v in w.people if iid in w.view(v.expect_as)} != readers, \
            f"level {levels[-1]} changed no probed person's view of {key}"
        await w.sync()
        await w.assert_matches_source(f"TC-JDCSIM-INC-004 {key} at level {levels[-1]}")
        w.sim.mutate({"op": "security", "issue": key, "level": None})
        await w.sync()
        await w.assert_matches_source(f"TC-JDCSIM-INC-004 {key} level cleared")

    async def test_tc_jdcsim_inc_005_delete(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        await _started(w)
        world = World.read(w.sim)
        iid = next(i for i in sorted(world.issues, key=int, reverse=True)
                   if world.issues[i]["files"] and not world.issues[i].get("parent_id"))
        key, files = world.issues[iid]["key"], world.issues[iid]["files"]
        assert await w.record_of(iid), f"{key} has no record before the delete"
        w.delete_issue(key)
        await w.sync()
        await w.assert_matches_source(f"TC-JDCSIM-INC-005 {key} deleted")
        live = {str(r["ext"]) for r in await w.records()}
        assert iid not in live and not {f"{FILE_PREFIX}{f}" for f in files} & live, f"{key} or its files still live"

    async def test_tc_jdcsim_acc_003_group_membership(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        await _started(w)
        project, holder = _project_with(w, "group")
        group = holder["parameter"]
        who = _outsider_of(w, project)
        user = _username(w, who.email)
        w.sim.mutate({"op": "group_member", "group": group, "user": user, "member": True})
        try:
            await _changed(w, f"TC-JDCSIM-ACC-003 {who.email} added to {group}", who, project, sees=True)
        finally:
            w.sim.mutate({"op": "group_member", "group": group, "user": user, "member": False})
        await _changed(w, f"TC-JDCSIM-ACC-003 {who.email} removed from {group}", who, project, sees=False)

    async def test_tc_jdcsim_acc_004_nested_group(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        await _started(w)
        project, holder = _project_with(w, "group")
        parent = holder["parameter"]
        who = _outsider_of(w, project)
        user = _username(w, who.email)
        child = f"it-jdc-nested-{user}"[:60]
        w.sim.mutate({"op": "group_create", "group": child, "members": [user]})
        w.sim.mutate({"op": "group_nest", "parent": parent, "child": child, "nested": True})
        try:
            await _changed(w, f"TC-JDCSIM-ACC-004 {child} nested in {parent}", who, project, sees=True)
        finally:
            w.sim.mutate({"op": "group_nest", "parent": parent, "child": child, "nested": False})
        await _changed(w, f"TC-JDCSIM-ACC-004 {child} taken out of {parent}", who, project, sees=False)

    async def test_tc_jdcsim_acc_005_project_role(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        await _started(w)
        project, holder = _project_with(w, "projectRole")
        role = int(holder["parameter"])
        who = _outsider_of(w, project)
        user = _username(w, who.email)
        step = {"op": "role_actor", "project": project, "role": role, "kind": "user", "who": user}
        w.sim.mutate({**step, "present": True})
        try:
            await _changed(w, f"TC-JDCSIM-ACC-005 {who.email} given role {role} in {project}", who, project, sees=True)
        finally:
            w.sim.mutate({**step, "present": False})
        await _changed(w, f"TC-JDCSIM-ACC-005 {who.email} out of role {role} in {project}", who, project, sees=False)

    async def test_tc_jdcsim_acc_006_browse_grants(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        await _started(w)
        project = _sync_only_project(w)
        who = _outsider_of(w, project)
        user = _username(w, who.email)
        grant = {"op": "grant", "project": project, "holder": "user", "parameter": user}
        w.sim.mutate({**grant, "present": True})
        try:
            await _changed(w, f"TC-JDCSIM-ACC-006 Browse {project} granted to {user}", who, project, sees=True)
        finally:
            w.sim.mutate({**grant, "present": False})
        await _changed(w, f"TC-JDCSIM-ACC-006 Browse {project} revoked from {user}", who, project, sees=False)
        anyone = {"op": "grant", "project": project, "holder": "anyone"}
        w.sim.mutate({**anyone, "present": True})
        try:
            await _changed(w, f"TC-JDCSIM-ACC-006 Browse {project} granted to anyone", who, project, sees=True)
        finally:
            w.sim.mutate({**anyone, "present": False})
        await _changed(w, f"TC-JDCSIM-ACC-006 Browse {project} revoked from anyone", who, project, sees=False)

    async def test_tc_jdcsim_acc_007_level_membership(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        await _started(w)
        world = World.read(w.sim)
        leveled = [i for i, t in world.issues.items() if t.get("level") is not None]
        if not leveled:
            pytest.skip("no issue at a security level")
        iid = leveled[0]
        project = world.issues[iid]["project"]
        level = next(lv["name"] for lv in w.sim.jira("GET", f"/rest/api/2/project/{project}/securitylevel")["levels"]
                     if str(lv["id"]) == str(world.issues[iid]["level"]))
        # A member who browses the project but not this issue: the level keeps them out.
        who = next((v for v in w.people if v.category in MEMBERS and iid not in w.view(v.email)
                    and set(world.project_issues(project)) & w.view(v.email)), None)
        if who is None:
            pytest.skip(f"no probed member browses {project} without the level of {world.issues[iid]['key']}")
        user = _username(w, who.email)
        step = {"op": "level_member", "project": project, "level": level, "holder": "user", "parameter": user}
        w.sim.mutate({**step, "present": True})
        try:
            assert iid in w.view(who.email), f"level {level} membership did not let {who.email} browse the issue"
            await w.sync()
            await w.assert_matches_source(f"TC-JDCSIM-ACC-007 {user} in level {level}")
        finally:
            w.sim.mutate({**step, "present": False})
        assert iid not in w.view(who.email)
        await w.sync()
        await w.assert_matches_source(f"TC-JDCSIM-ACC-007 {user} out of level {level}")

    async def test_tc_jdcsim_acc_008_deactivated_and_unlicensed(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        await _started(w)
        who = next((v for v in w.people if v.category in MEMBERS and w.view(v.email)), None)
        if who is None:
            pytest.skip("no probed member browses anything")
        user = _username(w, who.email)
        w.sim.mutate({"op": "user_active", "user": user, "active": False})
        try:
            assert not w.view(who.email), f"{user} still browses issues while deactivated"
            await w.sync()
            await w.assert_matches_source(f"TC-JDCSIM-ACC-008 {user} deactivated")
        finally:
            w.sim.mutate({"op": "user_active", "user": user, "active": True})
        assert w.view(who.email)
        await w.sync()
        await w.assert_matches_source(f"TC-JDCSIM-ACC-008 {user} reactivated")
        product = _product_groups(w, user)
        if not product:
            pytest.skip(f"{user} has Jira product access through no group this test can take away")
        w.sim.mutate(*({"op": "group_member", "group": g, "user": user, "member": False} for g in product))
        try:
            assert not w.view(who.email), f"{user} still browses issues without product access (a nested group?)"
            await w.sync()
            await w.assert_matches_source(f"TC-JDCSIM-ACC-008 {user} without Jira product access")
        finally:
            w.sim.mutate(*({"op": "group_member", "group": g, "user": user, "member": True} for g in product))
        await w.sync()
        await w.assert_matches_source(f"TC-JDCSIM-ACC-008 {user} given product access back")
