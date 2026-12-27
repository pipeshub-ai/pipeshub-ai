"""A deleted user's knowledge bases, agents, templates and skills pass to the heir."""

from __future__ import annotations

import copy
from unittest.mock import ANY, AsyncMock

import pytest

from app.agents.agent_loop.skills.graph_store import move_skills, transfer_skill_author
from app.services.principal_lifecycle.user_transfer import (
    HeirNotActiveError,
    HeirNotFoundError,
    transfer_user_ownership,
)
from tests.unit.services.principal_lifecycle.support import FakeGraph

ORG = "org-1"


def _world() -> FakeGraph:
    g = FakeGraph()
    g.put("users", "uk", userId="u1", email="u1@test.local", defaultKnowledgeBaseId="kb-private")
    g.put("users", "hk", userId="admin1", email="a1@test.local")
    g.put("users", "u2k", userId="u2")
    g.put("apps", "kb-1", orgId=ORG, type="KB", createdBy="u1", name="U1-kb")
    g.put("apps", "kb-private", orgId=ORG, type="KB", createdBy="u1", name="Private", hideConnector=True)
    g.put("apps", "kb-other", orgId=ORG, type="KB", createdBy="u2", name="U2-kb")
    for kb in ("kb-1", "kb-private"):
        g.link("permission", "users", "uk", "apps", kb, role="OWNER")
    g.link("permission", "users", "u2k", "apps", "kb-1", role="READER")
    g.put("agentInstances", "ag-1", createdBy="uk", isActive=True)
    g.put("agentInstances", "ag-svc", createdBy="uk", isActive=True, isServiceAccount=True)
    g.put("agentInstances", "ag-bound", createdBy="uk", isActive=True, isServiceAccount=True, serviceAccountUserId="sa")
    g.put("agentTemplates", "tp-1", createdBy="uk")
    for coll, key in (("agentInstances", "ag-1"), ("agentInstances", "ag-svc"), ("agentInstances", "ag-bound"), ("agentTemplates", "tp-1")):
        g.link("permission", "users", "uk", coll, key, role="OWNER")
    return g


async def _transfer(g: FakeGraph, **kw: object):  # noqa: ANN202
    return await transfer_user_ownership(g, ORG, user_key="uk", user_id="u1", heir_user_id="admin1", **kw)


async def test_kb_owner_edge_moves_to_heir() -> None:
    g = _world()
    result = await _transfer(g)
    assert result.kbs == 2 and result.heir_key == "hk"
    assert g.docs["apps"]["kb-1"]["createdBy"] == "admin1"
    assert g.edge("permission", "users", "hk", "apps", "kb-1")["role"] == "OWNER"
    assert g.edge("permission", "users", "uk", "apps", "kb-1") is None
    assert g.edge("userAppRelation", "users", "hk", "apps", "kb-1") is not None
    assert g.docs["apps"]["kb-other"]["createdBy"] == "u2"


async def test_existing_heir_edge_upgraded_to_owner() -> None:
    g = _world()
    g.link("permission", "users", "hk", "apps", "kb-1", role="READER")
    await _transfer(g)
    assert g.edge("permission", "users", "hk", "apps", "kb-1")["role"] == "OWNER"


async def test_other_users_edges_kept() -> None:
    g = _world()
    await _transfer(g)
    assert g.edge("permission", "users", "u2k", "apps", "kb-1")["role"] == "READER"


async def test_default_kb_unhidden_and_renamed() -> None:
    g = _world()
    await _transfer(g)
    kb = g.docs["apps"]["kb-private"]
    assert kb["hideConnector"] is False
    assert kb["name"] == "Private (u1@test.local)"
    assert g.docs["apps"]["kb-1"]["name"] == "U1-kb"


async def test_agents_and_templates_moved_by_graph_key() -> None:
    g = _world()
    result = await _transfer(g)
    assert (result.agents, result.templates) == (3, 1)
    assert all(g.docs["agentInstances"][k]["createdBy"] == "hk" for k in ("ag-1", "ag-svc", "ag-bound"))
    assert g.docs["agentTemplates"]["tp-1"]["createdBy"] == "hk"
    assert g.edge("permission", "users", "hk", "agentTemplates", "tp-1")["role"] == "OWNER"
    assert g.edge("permission", "users", "uk", "agentInstances", "ag-1") is None


async def test_agent_running_as_its_creator_switched_off() -> None:
    g = _world()
    result = await _transfer(g)
    assert result.deactivated_agents == 1
    assert g.docs["agentInstances"]["ag-svc"]["isActive"] is False
    assert g.docs["agentInstances"]["ag-1"]["isActive"] is True
    assert g.docs["agentInstances"]["ag-bound"]["isActive"] is True


async def test_second_run_is_noop() -> None:
    g = _world()
    await _transfer(g)
    again = await _transfer(g)
    assert (again.kbs, again.agents, again.templates) == (0, 0, 0)


async def test_dry_run_counts_only() -> None:
    g = _world()
    planned = await _transfer(g, dry_run=True)
    assert (planned.kbs, planned.agents, planned.templates, planned.deactivated_agents) == (2, 3, 1, 1)
    assert g.docs["apps"]["kb-1"]["createdBy"] == "u1"


async def test_heir_without_graph_node_raises() -> None:
    g = _world()
    del g.docs["users"]["hk"]
    with pytest.raises(HeirNotFoundError):
        await _transfer(g)


@pytest.mark.parametrize("only_shared", [False, True])
@pytest.mark.parametrize("state", [{"isActive": False}, {"isDisabled": True}])
async def test_an_heir_removed_or_switched_off_gets_nothing(state: dict, only_shared: bool) -> None:
    g = _with_teams()
    g.docs["users"]["hk"].update(state)
    docs, edges = copy.deepcopy(g.docs), copy.deepcopy(g.edges)
    record = AsyncMock()
    for dry_run in (True, False):
        with pytest.raises(HeirNotActiveError):
            await _transfer(g, record=record, only_shared=only_shared, dry_run=dry_run)
    record.assert_not_called()
    assert (g.docs, g.edges, g.calls) == (docs, edges, [])


@pytest.mark.parametrize(("state", "files_moved"), [({"isActive": False}, 0), ({"isDisabled": True}, 1)])
async def test_an_heir_who_cannot_act_gets_only_the_project_files_or_everything(state: dict, files_moved: int) -> None:
    """A removed heir has no projects any more, so no files of them either."""
    g = _with_teams()
    g.docs["users"]["hk"].update(state)
    g.put("apps", "kb-project", orgId=ORG, type="KB", createdBy="u1", name="project:p1", isHidden=True)
    g.link("permission", "users", "uk", "apps", "kb-project", role="OWNER")
    recorded: list[str] = []

    async def record(items: list[dict]) -> None:
        recorded.extend(i["id"] for i in items)

    files = await _transfer(g, record=record, also_to_inactive="project files")
    assert (files.kbs, files.agents, files.templates, files.teams) == (files_moved, 0, 0, 0)
    assert recorded == ["kb-project"] * files_moved
    owner, former = ("hk", "uk") if files_moved else ("uk", "hk")
    assert g.docs["apps"]["kb-project"]["createdBy"] == ("admin1" if files_moved else "u1")
    assert g.edge("permission", "users", owner, "apps", "kb-project")["role"] == "OWNER"
    assert g.edge("permission", "users", former, "apps", "kb-project") is None
    assert g.docs["apps"]["kb-1"]["createdBy"] == "u1"

    rest = await _transfer(g, record=record, also_to_inactive="everything")
    assert (rest.kbs, rest.agents, rest.templates, rest.teams) == (3 - files_moved, 3, 1, 4)


@pytest.mark.parametrize("state", [{"isActive": False}, {"isDisabled": True}])
async def test_a_projects_files_go_to_its_named_owner_whatever_became_of_the_heir(state: dict) -> None:
    g = _with_teams()
    g.docs["users"]["hk"].update(state)
    g.put("apps", "kb-project", orgId=ORG, type="KB", createdBy="u1", name="project:p1", isHidden=True)
    g.link("permission", "users", "uk", "apps", "kb-project", role="OWNER")

    moved = await _transfer(g, also_to_inactive="project files", project_owners={"kb-project": "u2"})

    assert (moved.kbs, moved.agents, moved.templates, moved.teams) == (1, 0, 0, 0)
    assert g.docs["apps"]["kb-project"]["createdBy"] == "u2"
    assert g.edge("permission", "users", "u2k", "apps", "kb-project")["role"] == "OWNER"
    assert g.edge("permission", "users", "hk", "apps", "kb-project") is None
    assert g.docs["apps"]["kb-1"]["createdBy"] == "u1"


async def test_every_skill_of_theirs_moves_to_the_heir_shared_ones_with_their_shares() -> None:
    g = _world()
    g.put("agentSkills", "org-1_mine", orgId=ORG, name="mine", createdBy="uk")
    g.put("agentSkills", "org-1_team", orgId=ORG, name="team", createdBy="u1", scope="team", teamId="t1")
    g.link("permission", "users", "uk", "agentSkills", "org-1_mine", role="OWNER")
    moved, reassigned = await transfer_skill_author(g, ORG, ["uk", "u1"], "hk")
    assert (moved, reassigned) == (2, 0)
    assert g.docs["agentSkills"]["org-1_mine"]["createdBy"] == "hk"
    assert g.edge("permission", "users", "hk", "agentSkills", "org-1_mine")["role"] == "OWNER"
    assert g.edge("permission", "users", "uk", "agentSkills", "org-1_mine") is None
    team = g.docs["agentSkills"]["org-1_team"]
    assert (team["createdBy"], team["scope"], team["teamId"]) == ("hk", "team", "t1")


def _changed_before_the_move(g: FakeGraph, change) -> None:
    """Runs ``change`` on the skill once, between the transfer's read and its write."""
    write = g.update_node_fields_if_match

    async def first_change(*args: object, **kwargs: object) -> bool:
        g.update_node_fields_if_match = write  # type: ignore[method-assign]
        change(g.docs["agentSkills"])
        return await write(*args, **kwargs)  # type: ignore[arg-type]

    g.update_node_fields_if_match = first_change  # type: ignore[method-assign]


async def test_a_share_revoked_during_the_move_stays_revoked() -> None:
    g = _world()
    g.put("agentSkills", "org-1_mine", orgId=ORG, name="mine", createdBy="uk", updatedAtTimestamp=5,
          shares=["user:hk:editor", "user:x:viewer"])

    def revoke(skills: dict) -> None:
        skills["org-1_mine"].update(shares=["user:hk:editor"], updatedAtTimestamp=6)

    _changed_before_the_move(g, revoke)
    assert await transfer_skill_author(g, ORG, ["uk", "u1"], "hk") == (1, 0)
    doc = g.docs["agentSkills"]["org-1_mine"]
    assert (doc["createdBy"], doc["shares"]) == ("hk", [])


async def test_a_skill_deleted_during_the_move_is_not_counted_and_gets_no_heir_edge() -> None:
    g = _world()
    g.put("agentSkills", "org-1_mine", orgId=ORG, name="mine", createdBy="uk", updatedAtTimestamp=5)
    _changed_before_the_move(g, lambda skills: skills.pop("org-1_mine"))
    assert await transfer_skill_author(g, ORG, ["uk", "u1"], "hk") == (0, 0)
    assert g.edge("permission", "users", "hk", "agentSkills", "org-1_mine") is None


def _owned_by_uk() -> FakeGraph:
    g = FakeGraph()
    g.put("agentSkills", "org-1_mine", orgId=ORG, name="mine", createdBy="uk", generation="gen-1", updatedAtTimestamp=5)
    g.link("permission", "users", "uk", "agentSkills", "org-1_mine", role="OWNER")
    return g


def _edges_unmoved(g: FakeGraph) -> bool:
    return (g.edge("permission", "users", "uk", "agentSkills", "org-1_mine") == {"role": "OWNER"}
            and g.edge("permission", "users", "hk", "agentSkills", "org-1_mine") is None)


async def test_a_replacement_created_by_the_same_owner_during_the_move_is_not_transferred() -> None:
    g = _owned_by_uk()

    def recreate(skills: dict) -> None:
        skills["org-1_mine"] = {"_key": "org-1_mine", "orgId": ORG, "name": "mine", "createdBy": "uk",
                                "generation": "gen-2", "updatedAtTimestamp": 7}

    _changed_before_the_move(g, recreate)
    assert await move_skills(g, ORG, ["uk", "u1"], "hk") == 0
    assert g.docs["agentSkills"]["org-1_mine"]["createdBy"] == "uk"
    assert _edges_unmoved(g)


async def test_a_move_that_fails_on_every_attempt_leaves_the_edges_as_they_were() -> None:
    g = _owned_by_uk()

    async def never(*_: object, **__: object) -> bool:
        return False

    g.update_node_fields_if_match = never  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="kept changing"):
        await transfer_skill_author(g, ORG, ["uk", "u1"], "hk")
    assert _edges_unmoved(g)


async def test_a_move_whose_reread_fails_leaves_the_edges_as_they_were() -> None:
    g = _owned_by_uk()

    async def never(*_: object, **__: object) -> bool:
        return False

    async def unreadable(*_: object, **__: object) -> None:
        raise ConnectionError("graph down")

    g.update_node_fields_if_match = never  # type: ignore[method-assign]
    g.get_document = unreadable  # type: ignore[method-assign]
    with pytest.raises(ConnectionError):
        await transfer_skill_author(g, ORG, ["uk", "u1"], "hk")
    assert _edges_unmoved(g)


async def test_a_skill_from_before_generations_has_its_history_stamped_before_it_moves() -> None:
    """Its generation derives from its author, and its unstamped history is told by the writer: both change here."""
    g = FakeGraph()
    g.put("agentSkills", "org-1_mine", orgId=ORG, name="mine", createdBy="uk", createdAtTimestamp=1, updatedAtTimestamp=5)
    g.put("agentSkillVersions", "mine_v1", orgId=ORG, name="mine", updatedBy="uk", createdAtTimestamp=2)
    assert await transfer_skill_author(g, ORG, ["uk", "u1"], "hk") == (1, 0)
    skill, version = g.docs["agentSkills"]["org-1_mine"], g.docs["agentSkillVersions"]["mine_v1"]
    assert skill["createdBy"] == "hk" and skill["generation"] and version["generation"] == skill["generation"]


async def test_a_move_stopped_before_its_edges_is_finished_by_running_it_again() -> None:
    g = _owned_by_uk()
    create = g.batch_create_edges

    async def crash(*_: object, **__: object) -> bool:
        raise ConnectionError("stopped after the author write")

    g.batch_create_edges = crash  # type: ignore[method-assign]
    with pytest.raises(ConnectionError):
        await move_skills(g, ORG, ["uk", "u1"], "hk")
    assert g.docs["agentSkills"]["org-1_mine"]["createdBy"] == "hk" and _edges_unmoved(g)
    g.batch_create_edges = create  # type: ignore[method-assign]
    assert await move_skills(g, ORG, ["uk", "u1"], "hk") == 0  # nothing left to move, only its edges
    assert g.edge("permission", "users", "hk", "agentSkills", "org-1_mine") == {
        "type": "USER", "role": "OWNER", "createdAtTimestamp": ANY, "updatedAtTimestamp": ANY,
    }
    assert g.edge("permission", "users", "uk", "agentSkills", "org-1_mine") is None


async def test_a_skill_created_again_by_its_old_owner_before_the_edges_keeps_its_own() -> None:
    """The heir deletes what moved to them and the previous owner creates the name again, all before the edge writes."""
    g = _owned_by_uk()
    write = g.update_node_fields_if_match

    async def then_recreated(*args: object, **kwargs: object) -> bool:
        landed = await write(*args, **kwargs)  # type: ignore[arg-type]
        g.put("agentSkills", "org-1_mine", orgId=ORG, name="mine", createdBy="uk", generation="gen-2", updatedAtTimestamp=9)
        return landed

    g.update_node_fields_if_match = then_recreated  # type: ignore[method-assign]
    assert await move_skills(g, ORG, ["uk", "u1"], "hk") == 1
    assert g.docs["agentSkills"]["org-1_mine"]["createdBy"] == "uk"
    assert _edges_unmoved(g)


def _with_teams() -> FakeGraph:
    g = _world()
    g.put("users", "gone", userId="u3", isActive=False)
    g.put("users", "off", userId="u4", isActive=True, isDisabled=True)
    for team, org in (("alone", ORG), ("joined", ORG), ("with-removed", ORG), ("with-deactivated", ORG), ("co-owned", ORG), ("member", ORG), (f"all_{ORG}", ORG), ("elsewhere", "org-2")):
        g.put("teams", team, orgId=org, name=team)
        g.link("permission", "users", "uk", "teams", team, role="READER" if team == "member" else "OWNER")
    g.link("permission", "users", "hk", "teams", "joined", role="READER", createdAtTimestamp=5)
    g.link("permission", "users", "gone", "teams", "with-removed", role="OWNER")
    g.link("permission", "users", "off", "teams", "with-deactivated", role="OWNER")
    g.link("permission", "users", "u2k", "teams", "co-owned", role="OWNER")
    g.link("permission", "users", "u2k", "teams", "alone", role="READER")
    return g


@pytest.mark.parametrize("only_shared", [False, True])
async def test_the_heir_owns_the_teams_left_without_an_active_owner(only_shared: bool) -> None:
    g = _with_teams()
    assert (await _transfer(g, dry_run=True, only_shared=only_shared)).teams == 4
    assert g.edge("permission", "users", "hk", "teams", "alone") is None
    assert (await _transfer(g, only_shared=only_shared)).teams == 4
    owned = {k[4] for k, e in g.edges.items() if k[:4] == ("permission", "users", "hk", "teams") and e["role"] == "OWNER"}
    # Not a team someone active owns, one the user was only a member of, the org's own, or another org's.
    assert owned == {"alone", "joined", "with-removed", "with-deactivated"}
    assert g.edge("permission", "users", "hk", "teams", "joined")["createdAtTimestamp"] == 5
    # The user's own memberships and everyone else's stay.
    assert g.edge("permission", "users", "uk", "teams", "alone")["role"] == "OWNER"
    assert g.edge("permission", "users", "u2k", "teams", "alone")["role"] == "READER"
    assert (await _transfer(g, only_shared=only_shared)).teams == 0


async def test_a_second_run_keeps_the_recorded_role_and_the_team_also_when_the_heir_was_switched_off_since() -> None:
    g = _with_teams()
    recorded: list[dict] = []

    async def record(items: list[dict]) -> None:
        recorded.extend(i for i in items if i["c"] == "teams")

    await _transfer(g, record=record)
    first = list(recorded)
    assert (await _transfer(g, record=record)).teams == 0
    g.docs["users"]["hk"]["isDisabled"] = True
    with pytest.raises(HeirNotActiveError):
        await _transfer(g, record=record)
    assert recorded == first  # "alone": no member before, not "OWNER"
    assert g.edge("permission", "users", "hk", "teams", "alone")["role"] == "OWNER"


async def test_an_owner_named_meanwhile_keeps_the_team_from_the_heir() -> None:
    g = _with_teams()
    alone = ("permission", "users", "u2k", "teams", "alone")

    def name_an_owner() -> None:
        g.edges[alone]["role"] = "OWNER"
        g.link("permission", "users", "hk", "teams", "alone", role="WRITER", updatedAtTimestamp=7)

    g.in_transaction = name_an_owner
    assert (await _transfer(g)).teams == 3
    assert g.edge("permission", "users", "hk", "teams", "alone") == {"role": "WRITER", "updatedAtTimestamp": 7}


async def test_a_role_the_heir_got_meanwhile_is_recorded_before_it_is_replaced() -> None:
    g = _with_teams()
    recorded: dict[str, str | None] = {}

    async def record(items: list[dict]) -> None:
        recorded.update({i["id"]: i["set"]["role"] for i in items if i["c"] == "teams"})

    g.in_transaction = lambda: g.link("permission", "users", "hk", "teams", "alone", role="WRITER")
    with pytest.raises(RuntimeError):
        await _transfer(g, record=record)
    assert g.edge("permission", "users", "hk", "teams", "alone")["role"] == "WRITER"

    await _transfer(g, record=record)  # delivered again
    assert recorded["alone"] == "WRITER"
    assert g.edge("permission", "users", "hk", "teams", "alone")["role"] == "OWNER"


@pytest.mark.parametrize("gone", ["deleted", "another org's"])
async def test_a_team_that_is_not_the_orgs_any_more_gets_no_owner(gone: str) -> None:
    g = _with_teams()

    def lose_it() -> None:
        if gone == "deleted":
            del g.docs["teams"]["alone"]
        else:
            g.docs["teams"]["alone"]["orgId"] = "org-2"

    g.in_transaction = lose_it
    await _transfer(g)
    assert g.edge("permission", "users", "hk", "teams", "alone") is None
