# pyright: ignore-file

"""Jira Cloud against the simulator: what one incremental sync does with each kind of change.

One connector over three small projects (Browse through a group, through project roles, and one with issue
security levels). Each test changes Jira through its own REST API (or, where Jira has no call for it, the
simulator's ``/_sim/jira/mutate``), runs one incremental sync and then requires parity for every probed person
(``jira_sim_world.py``); it puts the change back afterwards, and the next test's sync takes that in too.

  TC-JSIM-INC-001  a new issue with an attachment: listed, with its file, for exactly the people Jira shows it to
  TC-JSIM-INC-002  summary and description edited: the same record, renamed, new revision
  TC-JSIM-INC-003  a comment added, an attachment removed and another added: the files follow
  TC-JSIM-INC-004  an issue moved to a project other people may browse: access follows the new project
  TC-JSIM-INC-005  an issue given a security level, then cleared: only the level's holders, then everyone again
  TC-JSIM-INC-006  an issue deleted: its record and its files are gone for everyone
  TC-JSIM-ACC-002  a person added to, then removed from, the group that may browse a project
  TC-JSIM-ACC-003  a person added to, then removed from, a project role that may browse a project
  TC-JSIM-ACC-004  a person added to, then removed from, a security level (no issue's ``updated`` moves)
  TC-JSIM-ACC-005  a person deactivated in Jira, then reactivated
  TC-JSIM-EDGE-001 the sync meets 429s (Atlassian's rate limit headers) and 503s on the issue search, and recovers
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
import pytest_asyncio

from connectors.jira.jira_sim_world import JiraSimWorld, World, adf, pick_projects

pytestmark = [pytest.mark.integration, pytest.mark.jira_sim, pytest.mark.asyncio(loop_scope="session")]


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def inc(jira_sim_world: JiraSimWorld) -> dict[str, str]:
    projects = pick_projects(jira_sim_world.sim, ("group", "role", "secured"))
    if len(projects) < 3:
        pytest.skip(f"the site lacks a group, a role or a secured project: {projects}")
    outcome = await jira_sim_world.start(projects.values())
    assert str(outcome).lower() == "succeeded", f"first sync ended {outcome!r}"
    await jira_sim_world.assert_matches_source(f"first sync of {projects}")
    return projects


def _tag(kind: str) -> str:
    return f"jira-sim {kind} {uuid.uuid4().hex[:8]}"


async def _record(world: JiraSimWorld, ext: str) -> dict[str, Any] | None:
    return next((r for r in await world.records() if str(r["ext"]) == ext), None)


def _in_scope(world: JiraSimWorld, email: str) -> int:
    """How many issues of the connector's projects Jira shows ``email`` now."""
    scope = {i for i, t in World.read(world.sim).issues.items() if t["project"] in world.scope_keys}
    return len(world.visible_to(email) & scope)


class TestJiraSimIncremental:
    async def test_tc_jsim_inc_001_new_issue_with_attachment(self, jira_sim_world: JiraSimWorld, inc) -> None:
        w = jira_sim_world
        try:
            issue = w.create_issue(inc["group"], _tag("new"))
            w.attach(issue["key"], "notes.txt", b"jira sim attachment")
            await w.sync()
            await w.assert_matches_source("TC-JSIM-INC-001 new issue")
            assert await _record(w, str(issue["id"])), f"{issue['key']} has no record"
        finally:
            w.undo()

    async def test_tc_jsim_inc_002_edit(self, jira_sim_world: JiraSimWorld, inc) -> None:
        w = jira_sim_world
        try:
            issue = w.create_issue(inc["group"], _tag("edit"))
            await w.sync()
            before = await _record(w, str(issue["id"]))
            assert before, f"{issue['key']} has no record"
            renamed = _tag("renamed")
            w.sim.jira("PUT", f"/rest/api/3/issue/{issue['key']}",
                       json={"fields": {"summary": renamed, "description": adf("edited")}})
            await w.sync()
            after = await _record(w, str(issue["id"]))
            assert after and after["id"] == before["id"], f"the edit replaced the record: {before} -> {after}"
            assert renamed in str(after["name"]), f"the record kept its old name: {after['name']!r}"
            await w.assert_matches_source("TC-JSIM-INC-002 edit")
        finally:
            w.undo()

    async def test_tc_jsim_inc_003_comment_and_attachments(self, jira_sim_world: JiraSimWorld, inc) -> None:
        w = jira_sim_world
        try:
            issue = w.create_issue(inc["group"], _tag("files"))
            first = w.attach(issue["key"], "first.txt", b"first")
            await w.sync()
            assert await _record(w, f"attachment_{first}"), "the first attachment has no record"
            w.sim.jira("POST", f"/rest/api/3/issue/{issue['key']}/comment", json={"body": adf("a plain comment")})
            w.sim.jira("DELETE", f"/rest/api/3/attachment/{first}")
            second = w.attach(issue["key"], "second.txt", b"second")
            await w.sync()
            assert not await _record(w, f"attachment_{first}"), "a removed attachment still has a live record"
            assert await _record(w, f"attachment_{second}"), "the new attachment has no record"
            await w.assert_matches_source("TC-JSIM-INC-003 comment and attachments")
        finally:
            w.undo()

    async def test_tc_jsim_inc_004_move_between_projects(self, jira_sim_world: JiraSimWorld, inc) -> None:
        w = jira_sim_world
        try:
            issue = w.create_issue(inc["group"], _tag("move"))
            await w.sync()
            new_key = w.move(issue["key"], inc["role"])
            assert new_key.startswith(inc["role"] + "-"), new_key
            await w.sync()
            await w.assert_matches_source(f"TC-JSIM-INC-004 {issue['key']} moved to {new_key}")
        finally:
            w.undo()

    async def test_tc_jsim_inc_005_security_level(self, jira_sim_world: JiraSimWorld, inc) -> None:
        w = jira_sim_world
        project = inc["secured"]
        levels = w.sim.jira("GET", f"/rest/api/3/project/{project}/securitylevel")["levels"]
        world = World.read(w.sim)
        free = [t["key"] for t in world.issues.values() if t["project"] == project and not t["level"]
                and not t["parent_id"]]
        assert levels and free, f"{project} has no level or no issue without one"
        key = free[0]
        try:
            for level in levels:
                w.sim.jira("PUT", f"/rest/api/3/issue/{key}", json={"fields": {"security": {"id": level["id"]}}})
                w.on_teardown(lambda: w.sim.jira("PUT", f"/rest/api/3/issue/{key}",
                                                 json={"fields": {"security": None}}))
                await w.sync()
                await w.assert_matches_source(f"TC-JSIM-INC-005 {key} at level {level['name']}")
            w.undo()
            await w.sync()
            await w.assert_matches_source(f"TC-JSIM-INC-005 {key} level cleared")
        finally:
            w.undo()

    async def test_tc_jsim_inc_006_delete(self, jira_sim_world: JiraSimWorld, inc) -> None:
        w = jira_sim_world
        try:
            issue = w.create_issue(inc["group"], _tag("delete"))
            attachment = w.attach(issue["key"], "doomed.txt", b"doomed")
            await w.sync()
            assert await _record(w, str(issue["id"])), f"{issue['key']} has no record"
            w.sim.jira("DELETE", f"/rest/api/3/issue/{issue['id']}")
            await w.sync()
            assert not await _record(w, str(issue["id"])), "a deleted issue still has a live record"
            assert not await _record(w, f"attachment_{attachment}"), "a deleted issue's attachment is still live"
            await w.assert_matches_source("TC-JSIM-INC-006 delete")
        finally:
            w.undo()


class TestJiraSimAccessChanges:
    async def test_tc_jsim_acc_002_group_membership(self, jira_sim_world: JiraSimWorld, inc) -> None:
        w = jira_sim_world
        project = inc["group"]
        group = next(h for h in w.browse_holders(project) if h["type"] == "group"
                     and not str(h.get("parameter", "")).startswith("jira-"))
        person = w.outsider_of(project)
        account = w.account_of(person.email)
        try:
            w.sim.jira("POST", "/rest/api/3/group/user", params={"groupId": group["value"]}, json={"accountId": account})
            w.on_teardown(lambda: w.sim.jira("DELETE", "/rest/api/3/group/user",
                                             params={"groupId": group["value"], "accountId": account}))
            await w.sync()
            counts = await w.assert_matches_source(f"TC-JSIM-ACC-002 {person.email} joined {group['parameter']}")
            assert counts[person.email], f"{person.email} sees nothing after joining {group['parameter']}"
            w.undo()
            await w.sync()
            await w.assert_matches_source(f"TC-JSIM-ACC-002 {person.email} left {group['parameter']}")
        finally:
            w.undo()

    async def test_tc_jsim_acc_003_project_role(self, jira_sim_world: JiraSimWorld, inc) -> None:
        w = jira_sim_world
        project = inc["role"]
        role = next(h for h in w.browse_holders(project) if h["type"] == "projectRole")["parameter"]
        person = w.outsider_of(project)
        account = w.account_of(person.email)
        before = _in_scope(w, person.email)
        try:
            w.sim.jira("POST", f"/rest/api/3/project/{project}/role/{role}", json={"user": [account]})
            w.on_teardown(lambda: w.sim.jira("DELETE", f"/rest/api/3/project/{project}/role/{role}",
                                             params={"user": account}))
            await w.sync()
            counts = await w.assert_matches_source(f"TC-JSIM-ACC-003 {person.email} given role {role} in {project}")
            assert counts[person.email] > before, f"the role gave {person.email} nothing: the case proves nothing"
            w.undo()
            await w.sync()
            await w.assert_matches_source(f"TC-JSIM-ACC-003 {person.email} lost role {role} in {project}")
        finally:
            w.undo()

    async def test_tc_jsim_acc_004_security_level_member(self, jira_sim_world: JiraSimWorld, inc) -> None:
        w = jira_sim_world
        project = inc["secured"]
        world = World.read(w.sim)
        leveled = {t["level"] for t in world.issues.values() if t["project"] == project and t["level"]}
        levels = [lv for lv in w.sim.jira("GET", f"/rest/api/3/project/{project}/securitylevel")["levels"]
                  if int(lv["id"]) in leveled]
        assert levels, f"no issue of {project} has a level"
        person = next(v for v in w.people if v.category == "member" and w.sim.access(v.email).get("licensed")
                      and {i for i, t in world.issues.items() if t["level"] and t["project"] == project}
                      - w.visible_to(v.email))
        account = w.account_of(person.email)
        before = _in_scope(w, person.email)
        step = {"op": "level_member", "project": project, "level": levels[0]["name"], "holder": "user",
                "parameter": account}
        try:
            w.sim.mutate(step)
            w.on_teardown(lambda: w.sim.mutate({**step, "present": False}))
            await w.sync()
            counts = await w.assert_matches_source(
                f"TC-JSIM-ACC-004 {person.email} added to level {levels[0]['name']}")
            assert counts[person.email] > before, f"the level gave {person.email} nothing: the case proves nothing"
            w.undo()
            await w.sync()
            await w.assert_matches_source(f"TC-JSIM-ACC-004 {person.email} removed from level {levels[0]['name']}")
        finally:
            w.undo()

    async def test_tc_jsim_acc_005_deactivated_user(self, jira_sim_world: JiraSimWorld, inc) -> None:
        w = jira_sim_world
        person = next(v for v in w.people if v.category == "member" and w.visible_to(v.email))
        try:
            w.sim.mutate({"op": "user_active", "user": person.email, "active": False})
            w.on_teardown(lambda: w.sim.mutate({"op": "user_active", "user": person.email, "active": True}))
            await w.sync()
            counts = await w.assert_matches_source(f"TC-JSIM-ACC-005 {person.email} deactivated")
            assert not counts[person.email], counts
            w.undo()
            await w.sync()
            await w.assert_matches_source(f"TC-JSIM-ACC-005 {person.email} reactivated")
        finally:
            w.undo()


class TestJiraSimEdges:
    async def test_tc_jsim_edge_001_rate_limit_and_5xx(self, jira_sim_world: JiraSimWorld, inc) -> None:
        w = jira_sim_world
        rules = [
            {"match": {"path_regex": r"^/rest/api/3/search"}, "trigger": {"first_n": 2},
             "effect": {"type": "status", "code": 503}},
            {"match": {"path_regex": r"^/rest/api/3/"}, "effect": {"type": "rate_limit", "capacity": 5,
                                                                   "refill_per_s": 3}},
        ]
        try:
            issue = w.create_issue(inc["group"], _tag("faults"))
            w.sim.call("PUT", "/_sim/faults", {"enabled": True, "rules": rules})
            w.on_teardown(lambda: w.sim.call("DELETE", "/_sim/faults"))
            await w.sync()
            fired = w.sim.call("GET", "/_sim/faults/log")
            w.sim.call("DELETE", "/_sim/faults")
            assert fired, "no injected fault fired, so the test proves nothing"
            assert await _record(w, str(issue["id"])), f"{issue['key']} was not synced through the faults"
            await w.assert_matches_source("TC-JSIM-EDGE-001 after 429s and 503s")
        finally:
            w.undo()
