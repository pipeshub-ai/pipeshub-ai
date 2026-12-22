"""Shared skills and /commands, through the real skills routes over a real store.

Who sees a shared skill (the people, teams and org it is shared with; never another org), what each role may do (its
owner everything; an editor its content; a viewer reads and uses it; an org admin nothing of their own), that a run
keeps the command content it was admitted with (the SKP1 pin), and what happens to a deleted user's skills (O3:
those shared with no one are erased, shared ones pass to the org) or to a user's skills an admin transfers.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.agent_loop_lib.commands.render import render_command
from app.agent_loop_lib.core.exceptions import RegistryError
from app.agent_loop_lib.modules.providers.skills.base import SkillConflictError
from app.agent_loop_lib.modules.providers.skills.loader import parse_skill_md
from app.agents.agent_loop.skills.bundle_source import (
    SKILL_READER_IDENTITY,
    PinnedSkills,
)
from app.agents.agent_loop.skills.graph_store import (
    GraphSkillStore,
    SkillGraphUnreadable,
    SkillSharing,
    SkillVisibility,
    erase_skill_author,
    member_teams,
    move_skills,
)
from app.api.routes.skills import (
    DeprecateRequest,
    ExpandRequest,
    PublishRequest,
    ShareEntry,
    SkillWriteRequest,
    TransferRequest,
    command_provenance,
    create_skill,
    delete_skill,
    deprecate_skill,
    disable_skill,
    expand_command,
    export_skill,
    get_categories,
    get_skill,
    get_version,
    list_skills,
    list_versions,
    publish_command,
    search_skills,
    transfer_skills,
    update_skill,
)
from app.harness.contracts.state import RunCommand
from app.schema.arango.documents import agent_skills_schema
from tests.support.bound_org import another_request, bind_test_org
from tests.support.skill_stores import delete_keeping_history
from tests.unit.api.routes.test_skill_commands import TRIAGE
from tests.unit.api.routes.test_skills_custom_lifecycle import (
    _as_role,
    _LifecycleGraphProvider,
    _request,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator
    from unittest.mock import MagicMock

ORG, OTHER_ORG = "org-1", "org-2"


@pytest.fixture
def graph() -> _LifecycleGraphProvider:
    g = _LifecycleGraphProvider()
    for user, name, org in (("asha", "Asha Rao", ORG), ("bo", "Bo Lin", ORG), ("cy", "Cy Park", ORG), ("dee", "Dee Ng", OTHER_ORG)):
        doc = {"_key": f"{user}-key", "userId": user, "orgId": org, "fullName": name}
        g._users[user] = g._col("users")[f"{user}-key"] = doc
    g._col("teams")["ops"] = {"name": "Ops", "orgId": ORG}
    g._col("teams")["sales"] = {"name": "Sales", "orgId": ORG}
    g._col("teams")["foreign"] = {"name": "Foreign", "orgId": OTHER_ORG}
    # Asha owns Ops, Bo is a member of it; Cy is in no team. Dee is in another org.
    g.team_roles[("asha-key", ORG)] = [{"teamId": "ops", "role": "OWNER"}]
    g.team_roles[("bo-key", ORG)] = [{"teamId": "ops", "role": "MEMBER"}]
    return g


def _req(graph: _LifecycleGraphProvider, user: str, org: str = ORG) -> MagicMock:
    return _request(user, org, graph)


async def _menu(req) -> dict[str, dict]:
    return {c["name"]: c for c in json.loads((await list_skills(req, invocation="user")).body)["skills"]}


async def _page(req) -> dict[str, dict]:
    return {s["name"]: s for s in json.loads((await list_skills(req)).body)["skills"]}


async def _team_triage(graph) -> None:
    """Asha's /triage, shared with the Ops team (the older body: a viewer share)."""
    asha = _req(graph, "asha")
    await create_skill(asha, TRIAGE)
    await publish_command(asha, "triage", PublishRequest(scope="team", teamId="ops"))


async def _share(graph, name: str, *shares: ShareEntry, owner: str = "asha") -> dict:
    return json.loads((await publish_command(_req(graph, owner), name, PublishRequest(shares=list(shares)))).body)


class TestWhoSeesASharedCommand:
    async def test_a_team_member_sees_it_with_its_author_and_team(self, graph) -> None:
        await _team_triage(graph)
        triage = (await _menu(_req(graph, "bo")))["triage"]
        assert (triage["owner"], triage["author"], triage["team"], triage["scope"]) == ("team", "Asha Rao", "Ops", "team")

        body = json.loads((await expand_command(_req(graph, "bo"), "triage", ExpandRequest(args="INC-1"))).body)
        assert body["expanded"] == "Look up incident INC-1 in Jira. Depth: quick."
        # A sent command keeps ids, never names; "What was sent" reads the names when shown.
        assert (body["owner"], body["authorId"], body["teamId"], body["authorFormer"]) == ("team", "asha", "ops", False)
        assert "author" not in body and "team" not in body
        names = json.loads((await command_provenance(_req(graph, "bo"), author_id="asha", team_id="ops")).body)
        assert names == {"author": "Asha Rao", "authorFormer": False, "team": "Ops"}

    async def test_a_deleted_or_foreign_author_reads_as_a_former_member(self, graph) -> None:
        graph._users["asha"]["isActive"] = False
        bo = _req(graph, "bo")
        assert json.loads((await command_provenance(bo, author_id="asha")).body)["authorFormer"] is True
        foreign = json.loads((await command_provenance(bo, author_id="dee", team_id="foreign")).body)
        assert foreign == {"author": None, "authorFormer": True, "team": None}

    async def test_the_author_is_looked_up_in_the_callers_org(self, graph) -> None:
        asked: list[dict] = []
        original = graph.get_user_by_user_id

        async def spy(user_id: str, **kwargs: object) -> object:
            asked.append(kwargs)
            return await original(user_id, **kwargs)

        graph.get_user_by_user_id = spy
        await command_provenance(_req(graph, "bo"), author_id="asha")
        assert asked and all(kwargs.get("org_id") == ORG for kwargs in asked)

    async def test_someone_outside_the_team_neither_sees_nor_runs_it(self, graph) -> None:
        await _team_triage(graph)
        cy = _req(graph, "cy")
        assert "triage" not in await _menu(cy)
        with pytest.raises(HTTPException) as exc:
            await expand_command(cy, "triage", ExpandRequest(args="INC-1"))
        assert exc.value.detail["code"] == "command_not_found"

    async def test_an_org_command_reaches_everyone_in_the_org_and_no_other_org(self, graph) -> None:
        asha = _req(graph, "asha")
        await create_skill(asha, TRIAGE)
        with _as_role("member"):
            await publish_command(asha, "triage", PublishRequest(scope="org"))
        assert (await _menu(_req(graph, "cy")))["triage"]["owner"] == "org"

        graph.team_roles[("dee-key", OTHER_ORG)] = [{"teamId": "ops", "role": "OWNER"}]
        dee = _req(graph, "dee", OTHER_ORG)
        with another_request(OTHER_ORG):
            assert "triage" not in await _menu(dee)
            with pytest.raises(HTTPException) as exc:
                await expand_command(dee, "triage", ExpandRequest(args="INC-1"))
        assert exc.value.status_code == 404

    async def test_the_skills_page_lists_shared_skills_with_the_callers_role(self, graph) -> None:
        await _team_triage(graph)
        await _share(graph, "triage", ShareEntry(target="team", id="ops"), ShareEntry(target="user", id="cy", role="editor"))
        roles = [(await _page(_req(graph, who)))["triage"]["role"] for who in ("asha", "bo", "cy")]
        assert roles == ["owner", "viewer", "editor"]
        seen = (await _page(_req(graph, "bo")))["triage"]
        assert (seen["author"], seen["authorFormer"]) == ("Asha Rao", False)
        # Who else it is shared with is its owner's to see.
        assert json.loads((await get_skill(_req(graph, "bo"), "triage")).body)["shares"] == []
        owners = json.loads((await get_skill(_req(graph, "asha"), "triage")).body)["shares"]
        assert owners == [
            {"target": "team", "id": "ops", "role": "viewer", "name": "Ops"},
            {"target": "user", "id": "cy", "role": "editor", "name": "Cy Park"},
        ]

    async def test_a_skill_stored_before_roles_reads_as_a_viewer_share(self, graph) -> None:
        asha = _req(graph, "asha")
        await create_skill(asha, TRIAGE)
        doc = graph._col("agentSkills")[f"{ORG}_triage"]
        doc.update(scope="team", teamId="ops")
        doc.pop("shares", None)
        assert (await _page(_req(graph, "bo")))["triage"]["role"] == "viewer"
        with pytest.raises(HTTPException) as exc:
            await update_skill(_req(graph, "bo"), "triage", SkillWriteRequest(description="T", body="Changed."))
        assert exc.value.status_code == 403

    async def test_a_deleted_teams_share_no_longer_applies(self, graph) -> None:
        await _team_triage(graph)
        assert "triage" in await _page(_req(graph, "bo"))
        del graph._col("teams")["ops"]
        graph.team_roles[("bo-key", ORG)] = []  # a deleted team has no members
        assert "triage" not in await _page(_req(graph, "bo"))
        assert json.loads((await get_skill(_req(graph, "asha"), "triage")).body)["shares"] == []
        assert "triage" in await _page(_req(graph, "asha"))


class TestWhoMayPublishAndChange:
    async def test_only_the_owner_shares_whatever_the_callers_role(self, graph) -> None:
        await _team_triage(graph)
        for who, role in (("bo", "member"), ("bo", "admin"), ("cy", "admin")):
            with _as_role(role), pytest.raises(HTTPException) as exc:
                await publish_command(_req(graph, who), "triage", PublishRequest(scope="org"))
            assert exc.value.status_code == (403 if who == "bo" else 404)
            if who == "bo":
                assert exc.value.detail == "Only the skill's owner can share it."

    async def test_any_owner_shares_any_skill_with_the_org(self, graph) -> None:
        asha = _req(graph, "asha")
        await create_skill(asha, SkillWriteRequest(name="runbook", description="d", body="b"))
        with _as_role("member"):
            body = await _share(graph, "runbook", ShareEntry(target="org", role="viewer"))
        assert (body["scope"], body["role"]) == ("org", "owner")
        assert "runbook" in await _page(_req(graph, "cy"))

    async def test_a_share_replaces_the_last_and_is_audited(self, graph) -> None:
        await _team_triage(graph)
        await _share(graph, "triage", ShareEntry(target="user", id="bo", role="editor"))
        doc = graph._col("agentSkills")[f"{ORG}_triage"]
        assert doc["shares"] == ["user:bo-key:editor"]
        assert (doc["auditActions"][-1], doc["auditActorIds"][-1], doc["auditReasons"][-1]) == (
            "shared", "asha-key", "user:bo-key:editor",
        )
        await _share(graph, "triage")
        assert graph._col("agentSkills")[f"{ORG}_triage"]["shares"] == []
        assert "triage" not in await _page(_req(graph, "bo"))

    @pytest.mark.parametrize(
        ("share", "status"),
        [
            (ShareEntry(target="team", id="foreign"), 404),
            (ShareEntry(target="team", id="nowhere"), 404),
            (ShareEntry(target="user", id="dee"), 404),
            (ShareEntry(target="user", id="nobody"), 404),
            (ShareEntry(target="team"), 400),
        ],
        ids=["team-of-another-org", "unknown-team", "user-of-another-org", "unknown-user", "no-id"],
    )
    async def test_a_target_outside_the_org_is_refused(self, graph, share: ShareEntry, status: int) -> None:
        await create_skill(_req(graph, "asha"), TRIAGE)
        with pytest.raises(HTTPException) as exc:
            await _share(graph, "triage", share)
        assert exc.value.status_code == status
        assert not graph._col("agentSkills")[f"{ORG}_triage"].get("shares")

    async def test_a_viewer_cannot_edit_an_editor_can_and_only_the_owner_disables_or_deletes(self, graph) -> None:
        await create_skill(_req(graph, "asha"), TRIAGE)
        await _share(graph, "triage", ShareEntry(target="team", id="ops"), ShareEntry(target="user", id="cy", role="editor"))
        edit = SkillWriteRequest(description="Triage", body="Changed $incident.")
        with pytest.raises(HTTPException) as viewer:
            await update_skill(_req(graph, "bo"), "triage", edit)
        assert viewer.value.status_code == 403
        assert (await update_skill(_req(graph, "cy"), "triage", edit)).status_code == 200
        for act in (
            disable_skill(_req(graph, "cy"), "triage"),
            delete_skill(_req(graph, "cy"), "triage"),
            publish_command(_req(graph, "cy"), "triage", PublishRequest(scope="org")),
        ):
            with pytest.raises(HTTPException) as exc:
                await act
            assert exc.value.status_code == 403
        assert (await disable_skill(_req(graph, "asha"), "triage")).status_code == 200

    async def test_versions_of_a_skill_the_caller_cannot_see_or_a_deleted_one_are_not_found(self, graph) -> None:
        await create_skill(_req(graph, "asha"), TRIAGE)
        bo = _req(graph, "bo")
        assert json.loads((await list_versions(_req(graph, "asha"), "triage")).body)["versions"]
        for act in (list_versions(bo, "triage"), get_version(bo, "triage", "1.0.0")):
            with pytest.raises(HTTPException) as exc:
                await act
            assert exc.value.status_code == 404
        await delete_skill(_req(graph, "asha"), "triage")
        with pytest.raises(HTTPException) as gone:
            await list_versions(_req(graph, "asha"), "triage")
        assert gone.value.status_code == 404

    async def test_an_org_admin_has_no_access_to_a_members_skill(self, graph) -> None:
        await create_skill(_req(graph, "asha"), TRIAGE)
        cy = _req(graph, "cy")
        with _as_role("admin"):
            assert "triage" not in await _page(cy)
            for act in (
                get_skill(cy, "triage"),
                update_skill(cy, "triage", SkillWriteRequest(description="T", body="x")),
                disable_skill(cy, "triage"),
                delete_skill(cy, "triage"),
            ):
                with pytest.raises(HTTPException) as exc:
                    await act
                assert exc.value.status_code == 404

    async def test_no_run_changes_a_shared_skill_not_even_its_authors_own_agent(self, graph) -> None:
        """What others run is changed by people: a model's write (a prompt could steer it) is refused on any shared
        skill. Its owner still changes it from the Skills page, and a run still changes its owner's private skill."""
        await _team_triage(graph)
        md = "---\nname: triage\ndescription: x\n---\n\nChanged.\n"
        run = GraphSkillStore(graph, ORG, "asha-key", run_writes=True)  # type: ignore[arg-type]
        with pytest.raises(RegistryError):
            await run.update_skill("triage", md.replace("Changed", "Injected"))
        with pytest.raises(RegistryError):
            await run.deprecate_skill("triage", "injected")
        assert "Injected" not in graph._col("agentSkills")[f"{ORG}_triage"]["content"]
        await GraphSkillStore(graph, ORG, "asha-key").update_skill("triage", md)  # type: ignore[arg-type]
        viewer = GraphSkillStore(graph, ORG, "bo-key", visibility=SkillVisibility.of(["bo-key"], teams=["ops"]))  # type: ignore[arg-type]
        assert await viewer.get_skill("triage") is not None
        with pytest.raises(RegistryError):
            await viewer.update_skill("triage", md)
        await run.create_skill("mine", "---\nname: mine\ndescription: x\n---\n\nv1\n")
        await run.update_skill("mine", "---\nname: mine\ndescription: x\n---\n\nv2\n")

    async def test_only_the_owner_deprecates(self, graph) -> None:
        await create_skill(_req(graph, "asha"), TRIAGE)
        await _share(graph, "triage", ShareEntry(target="user", id="cy", role="editor"))
        with pytest.raises(HTTPException) as exc:
            await deprecate_skill(_req(graph, "cy"), "triage", DeprecateRequest(reason="old"))
        assert (exc.value.status_code, exc.value.detail) == (403, "Only the skill's owner can deprecate it.")
        editor = GraphSkillStore(graph, ORG, "cy-key", visibility=SkillVisibility.of(["cy-key"]))  # type: ignore[arg-type]
        with pytest.raises(RegistryError):
            await editor.deprecate_skill("triage", "old")
        assert graph._col("agentSkills")[f"{ORG}_triage"]["status"] == "active"
        assert (await deprecate_skill(_req(graph, "asha"), "triage", DeprecateRequest(reason="old"))).status_code == 200
        assert graph._col("agentSkills")[f"{ORG}_triage"]["status"] == "deprecated"

    async def test_a_builtin_is_refused_as_a_builtin_before_anyone_is_asked_for_ownership(self, graph) -> None:
        await create_skill(_req(graph, "asha"), SkillWriteRequest(name="pack", description="d", body="b"))
        graph._col("agentSkills")[f"{ORG}_pack"].update(source="builtin", createdBy="system:builtin-seeder")
        with pytest.raises(HTTPException) as exc:
            await _share(graph, "pack", ShareEntry(target="org"), owner="bo")
        assert (exc.value.status_code, exc.value.detail) == (403, "A built-in skill cannot be shared.")

    async def test_a_share_list_read_before_another_change_is_refused(self, graph) -> None:
        """The panel sends the save it read the shares at (If-Match): a list read before another tab's change
        would otherwise put the earlier shares back."""
        await create_skill(_req(graph, "asha"), TRIAGE)
        read_at = graph._col("agentSkills")[f"{ORG}_triage"]["updatedAtTimestamp"]
        await _share(graph, "triage", ShareEntry(target="user", id="bo"))
        stale = PublishRequest(shares=[ShareEntry(target="user", id="cy")])
        with pytest.raises(HTTPException) as exc:
            await publish_command(_req(graph, "asha"), "triage", stale, if_match=str(read_at))
        assert exc.value.status_code == 409
        assert graph._col("agentSkills")[f"{ORG}_triage"]["shares"] == ["user:bo-key:viewer"]
        fresh = str(graph._col("agentSkills")[f"{ORG}_triage"]["updatedAtTimestamp"])
        await publish_command(_req(graph, "asha"), "triage", stale, if_match=fresh)
        assert graph._col("agentSkills")[f"{ORG}_triage"]["shares"] == ["user:cy-key:viewer"]


class TestARunUsesASharedSkill:
    async def test_it_stays_in_force_for_a_team_member_and_not_for_someone_outside(self, graph) -> None:
        await _team_triage(graph)
        reader = GraphSkillStore(graph, ORG, SKILL_READER_IDENTITY)  # type: ignore[arg-type]
        assert await reader.in_force("triage", "agent-1", ["bo", "bo-key"])
        assert not await reader.in_force("triage", "agent-1", ["cy", "cy-key"])

    async def test_without_an_agent_a_withdrawn_share_ends_the_pinned_skill(self, graph) -> None:
        await create_skill(_req(graph, "asha"), SkillWriteRequest(name="runbook", description="d", body="b"))
        await _share(graph, "runbook", ShareEntry(target="user", id="bo"))
        reader = GraphSkillStore(graph, ORG, SKILL_READER_IDENTITY)  # type: ignore[arg-type]
        assert await reader.in_force("runbook", None, ["bo", "bo-key"])
        assert await reader.in_force("runbook", None, ["asha", "asha-key"])
        assert not await reader.in_force("runbook", None, ["cy", "cy-key"])
        await _share(graph, "runbook")
        assert not await reader.in_force("runbook", None, ["bo", "bo-key"])
        assert await reader.in_force("runbook", None, ["asha", "asha-key"])

    async def test_the_offer_includes_skills_shared_with_the_person(self, graph) -> None:
        from app.agents.agent_loop.skills.offer import offered_skills

        await create_skill(_req(graph, "asha"), SkillWriteRequest(name="runbook", description="d", body="b"))
        await _share(graph, "runbook", ShareEntry(target="team", id="ops"))
        with patch("app.agents.agent_loop.skills.manager_factory.reconcile_builtin_skills", new=AsyncMock()):
            bo = {m.name for m in await offered_skills(graph, ORG, ("bo", "bo-key"))}  # type: ignore[arg-type]
            cy = {m.name for m in await offered_skills(graph, ORG, ("cy", "cy-key"))}  # type: ignore[arg-type]
        assert "runbook" in bo and "runbook" not in cy


class TestAnAgentGivesOnlyWhatItsOwnerStillSees:
    """Bo attaches a skill Asha shared with him to his agent; Cy runs the agent. Taking the share back, or Bo
    leaving the team it was shared with, ends it for the agent's runs as well."""

    @staticmethod
    async def _bos_agent(graph, share: ShareEntry) -> None:
        await create_skill(_req(graph, "asha"), SkillWriteRequest(name="runbook", description="d", body="b"))
        await _share(graph, "runbook", share)
        graph._col("agentInstances")["agent-bo"] = {"_key": "agent-bo", "name": "Bo's", "createdBy": "bo-key", "orgId": ORG}
        await graph.batch_create_edges([{
            "from_id": "agent-bo", "from_collection": "agentInstances", "to_id": f"{ORG}_runbook",
            "to_collection": "agentSkills", "skillName": "runbook",
        }], "agentHasSkill")

    @staticmethod
    async def _cys_run_sees(graph) -> bool:
        """Cy's run of Bo's agent, with the store `build_runtime_skill_manager` builds, and a run pinned to it."""
        run = GraphSkillStore(  # type: ignore[arg-type]
            graph, ORG, "cy-key", visibility=SkillVisibility.of(["cy-key"], shared=["runbook"]),
            also_visible=["runbook"], agent_grant_owners=["bo-key"],
            agent_grant_teams=await member_teams(graph, ORG, ["bo-key"]),
        )
        seen = await run.get_skill("runbook") is not None
        pinned = await GraphSkillStore(graph, ORG, SKILL_READER_IDENTITY).in_force(  # type: ignore[arg-type]
            "runbook", "agent-bo", ["cy", "cy-key"],
        )
        assert seen == pinned
        return seen

    async def test_taking_the_share_back_ends_it_for_the_agents_runs(self, graph) -> None:
        await self._bos_agent(graph, ShareEntry(target="user", id="bo"))
        assert await self._cys_run_sees(graph)
        await _share(graph, "runbook")
        assert not await self._cys_run_sees(graph)

    @staticmethod
    async def _cys_offer(graph) -> tuple[set[str], set[str]]:
        """What admission offers Cy's run of Bo's agent, and what the run definition it pins then grants."""
        from app.agents.agent_loop.skills.offer import offered_skills
        from app.agents.run_definition import (
            AgentRunDefinition,
            RunDefinitionSkill,
            with_offered_skills,
        )

        agent = AgentRunDefinition(agentKey="agent-bo", definitionVersion=1, skills=(RunDefinitionSkill(name="runbook"),))
        with patch("app.agents.agent_loop.skills.manager_factory.reconcile_builtin_skills", new=AsyncMock()):
            offer = await offered_skills(graph, ORG, ("cy", "cy-key"), ["runbook"], "agent-bo")  # type: ignore[arg-type]
            granted = await with_offered_skills(agent, graph, ORG, ("cy", "cy-key"), enabled=True)
        return {m.name for m in offer}, {s.name for s in granted.skills}

    async def test_taking_the_share_back_ends_its_offer_to_the_agents_runs(self, graph) -> None:
        await self._bos_agent(graph, ShareEntry(target="user", id="bo"))
        assert await self._cys_offer(graph) == ({"runbook"}, {"runbook"})
        await _share(graph, "runbook")
        assert await self._cys_offer(graph) == (set(), set())

    async def test_the_runners_own_share_does_not_keep_an_assignment_its_owner_lost(self, graph) -> None:
        await self._bos_agent(graph, ShareEntry(target="user", id="bo"))
        await _share(graph, "runbook", ShareEntry(target="user", id="bo"), ShareEntry(target="user", id="cy"))
        assert await self._cys_offer(graph) == ({"runbook"}, {"runbook"})
        await _share(graph, "runbook", ShareEntry(target="user", id="cy"))  # Bo's share goes, Cy's stays
        assert await self._cys_offer(graph) == (set(), set())
        assert not await self._cys_run_sees(graph)

    async def test_the_runners_own_skill_is_not_offered_once_the_agents_owner_lost_it(self, graph) -> None:
        await create_skill(_req(graph, "cy"), SkillWriteRequest(name="runbook", description="d", body="b"))
        await _share(graph, "runbook", ShareEntry(target="user", id="bo"), owner="cy")
        graph._col("agentInstances")["agent-bo"] = {"_key": "agent-bo", "name": "Bo's", "createdBy": "bo-key", "orgId": ORG}
        await graph.batch_create_edges([{
            "from_id": "agent-bo", "from_collection": "agentInstances", "to_id": f"{ORG}_runbook",
            "to_collection": "agentSkills", "skillName": "runbook",
        }], "agentHasSkill")
        assert await self._cys_offer(graph) == ({"runbook"}, {"runbook"})
        await _share(graph, "runbook", owner="cy")
        assert await self._cys_offer(graph) == (set(), set())

    async def test_an_agent_whose_owner_was_switched_off_offers_not_even_the_runners_own(self, graph) -> None:
        await create_skill(_req(graph, "cy"), SkillWriteRequest(name="runbook", description="d", body="b"))
        await _share(graph, "runbook", ShareEntry(target="user", id="bo"), owner="cy")
        graph._col("agentInstances")["agent-bo"] = {"_key": "agent-bo", "name": "Bo's", "createdBy": "bo-key", "orgId": ORG}
        assert await self._cys_offer(graph) == ({"runbook"}, {"runbook"})
        graph._col("users")["bo-key"]["isActive"] = False
        assert await self._cys_offer(graph) == (set(), set())

    async def test_the_owner_leaving_the_team_ends_its_offer_to_the_agents_runs(self, graph) -> None:
        await self._bos_agent(graph, ShareEntry(target="team", id="ops"))
        assert await self._cys_offer(graph) == ({"runbook"}, {"runbook"})
        graph.team_roles[("bo-key", ORG)] = []
        assert await self._cys_offer(graph) == (set(), set())

    async def test_the_owner_leaving_the_team_ends_it_for_the_agents_runs(self, graph) -> None:
        await self._bos_agent(graph, ShareEntry(target="team", id="ops"))
        assert await self._cys_run_sees(graph)
        graph.team_roles[("bo-key", ORG)] = []
        assert not await self._cys_run_sees(graph)

    async def test_an_owner_who_was_removed_gives_nothing(self, graph) -> None:
        await self._bos_agent(graph, ShareEntry(target="user", id="bo"))
        graph._col("users")["bo-key"]["isActive"] = False
        assert not await GraphSkillStore(graph, ORG, SKILL_READER_IDENTITY).in_force(  # type: ignore[arg-type]
            "runbook", "agent-bo", ["cy", "cy-key"],
        )

    async def test_no_owner_id_gives_nothing_not_even_what_the_org_shares(self, graph) -> None:
        """`_agent_grant_owners` answers no id for an owner it cannot resolve; a run whose answer others read sees
        only what the agent gives, so an org share must not slip through an empty owner."""
        await self._bos_agent(graph, ShareEntry(target="org"))
        run = GraphSkillStore(  # type: ignore[arg-type]
            graph, ORG, "cy-key", visibility=SkillVisibility.of(["cy-key"]), also_visible=["runbook"],
            agent_grant_owners=(), own_skills=False,
        )
        assert await run.get_skill("runbook") is None

    async def test_the_owner_deleting_it_names_only_the_agents_they_can_open(self, graph) -> None:
        await self._bos_agent(graph, ShareEntry(target="user", id="bo"))
        with pytest.raises(HTTPException) as exc:
            await delete_skill(_req(graph, "asha"), "runbook")
        assert exc.value.status_code == 409
        assert (exc.value.detail["usedByAgents"], exc.value.detail["otherAgentCount"]) == ([], 1)


def _unreadable(answer: object, *, only: str | None = None, read=None) -> Callable[..., Awaitable[object]]:
    """A graph read that fails as the providers do: raises with ``raise_on_error``, else answers ``answer`` (the
    same as nothing there). ``only``: fail only for that collection, else ``read``."""

    async def fake(*args: object, raise_on_error: bool = False, **kwargs: object) -> object:
        if only is not None and only not in args:
            return await read(*args, raise_on_error=raise_on_error, **kwargs)
        if raise_on_error:
            raise ConnectionError("graph unreachable")
        return answer

    return fake


class TestAnUnreadableGraphIsAFailureNotAnAbsence:
    """A read that fails must not read as "no teams", "no owner" or "no skills": that would drop shares, withdraw an
    agent's skills or report an empty transfer."""

    async def test_a_skill_that_cannot_be_read_is_a_failure_on_get_and_delete_and_stays(self, graph) -> None:
        await create_skill(_req(graph, "asha"), TRIAGE)
        stored = graph._col("agentSkills")[f"{ORG}_triage"]
        read = graph.get_document
        graph.get_document = _unreadable(None, only="agentSkills", read=read)
        with pytest.raises(SkillGraphUnreadable):
            await get_skill(_req(graph, "asha"), "triage")
        with pytest.raises(SkillGraphUnreadable):
            await delete_skill(_req(graph, "asha"), "triage")
        graph.get_document = read
        assert graph._col("agentSkills")[f"{ORG}_triage"] is stored

    @pytest.mark.parametrize("edges", ["agentHasSkill", "agentSkillRelation"])
    async def test_a_delete_whose_usage_cannot_be_read_fails_and_the_skill_stays(self, graph, edges: str) -> None:
        from app.agents.agent_loop.skills.graph_store import SkillGraphUnreadable

        await create_skill(_req(graph, "asha"), TRIAGE)
        graph.get_edges_to_node = _unreadable([], only=edges, read=graph.get_edges_to_node)
        with pytest.raises(SkillGraphUnreadable):
            await delete_skill(_req(graph, "asha"), "triage")
        assert f"{ORG}_triage" in graph._col("agentSkills")

    async def test_member_teams_raises(self, graph) -> None:
        graph.get_user_team_roles = AsyncMock(side_effect=ConnectionError("graph unreachable"))
        with pytest.raises(ConnectionError):
            await member_teams(graph, ORG, ["bo-key"])  # type: ignore[arg-type]

    async def test_the_agent_owner_lookup_raises(self, graph) -> None:
        from app.agents.agent_loop.skills.manager_factory import (
            agent_grant,
            agent_grant_owners,
        )

        assert await agent_grant_owners(graph, ORG, "bo") == ("bo-key", "bo")  # type: ignore[arg-type]
        graph.get_user_by_user_id = _unreadable(None)
        with pytest.raises(ConnectionError):
            await agent_grant_owners(graph, ORG, "bo")  # type: ignore[arg-type]
        graph.get_document = _unreadable(None)
        with pytest.raises(ConnectionError):
            await agent_grant_owners(graph, ORG, "bo-key")  # type: ignore[arg-type]
        with pytest.raises(ConnectionError):
            await agent_grant(graph, ORG, "agent-bo")  # type: ignore[arg-type]

    async def test_an_assigned_skill_is_not_withdrawn_when_its_agent_cannot_be_read(self, graph) -> None:
        await TestAnAgentGivesOnlyWhatItsOwnerStillSees._bos_agent(graph, ShareEntry(target="user", id="bo"))
        graph.get_document = _unreadable(None, only="agentInstances", read=graph.get_document)
        with pytest.raises(ConnectionError):
            await GraphSkillStore(graph, ORG, SKILL_READER_IDENTITY).in_force(  # type: ignore[arg-type]
                "runbook", "agent-bo", ["cy", "cy-key"],
            )

    async def test_a_pinned_skill_is_not_withdrawn_when_it_cannot_be_read(self, graph) -> None:
        await TestAnAgentGivesOnlyWhatItsOwnerStillSees._bos_agent(graph, ShareEntry(target="user", id="bo"))
        graph.get_document = _unreadable(None, only="agentSkills", read=graph.get_document)
        with pytest.raises(ConnectionError):
            await GraphSkillStore(graph, ORG, SKILL_READER_IDENTITY).in_force(  # type: ignore[arg-type]
                "runbook", "agent-bo", ["cy", "cy-key"],
            )

    async def test_a_transfer_whose_users_cannot_be_read_is_a_503_not_a_404(self, graph) -> None:
        await create_skill(_req(graph, "asha"), TRIAGE)
        graph.get_document = _unreadable(None, only="users", read=graph.get_document)
        graph.get_user_by_user_id = _unreadable(None)
        with _as_role("admin"), pytest.raises(HTTPException) as exc:
            await transfer_skills(_req(graph, "cy"), TransferRequest(fromUserId="asha", toUserId="bo"))
        assert exc.value.status_code == 503
        assert graph._col("agentSkills")[f"{ORG}_triage"]["createdBy"] == "asha-key"

    async def test_a_share_whose_user_cannot_be_read_is_a_503_not_a_404(self, graph) -> None:
        await create_skill(_req(graph, "asha"), TRIAGE)
        graph.get_document = _unreadable(None, only="users", read=graph.get_document)
        graph.get_user_by_user_id = _unreadable(None)
        with pytest.raises(HTTPException) as exc:
            await _share(graph, "triage", ShareEntry(target="user", id="cy"))
        assert exc.value.status_code == 503

    async def test_a_share_whose_team_cannot_be_read_is_a_503_not_a_404(self, graph) -> None:
        await create_skill(_req(graph, "asha"), TRIAGE)
        graph.get_document = _unreadable(None, only="teams", read=graph.get_document)
        with pytest.raises(HTTPException) as exc:
            await _share(graph, "triage", ShareEntry(target="team", id="ops"))
        assert exc.value.status_code == 503

    async def test_the_owners_share_list_is_a_503_when_a_recipient_cannot_be_read(self, graph) -> None:
        """The panel writes this list back whole: a share whose name could not be read must not drop out of it."""
        await create_skill(_req(graph, "asha"), TRIAGE)
        await _share(graph, "triage", ShareEntry(target="user", id="cy"), ShareEntry(target="team", id="ops"))
        read = graph.get_document
        for only in ("users", "teams"):
            graph.get_document = _unreadable(None, only=only, read=read)
            graph.get_user_by_user_id = _unreadable(None) if only == "users" else graph.get_user_by_user_id
            with pytest.raises(HTTPException) as exc:
                await get_skill(_req(graph, "asha"), "triage")
            assert exc.value.status_code == 503

    async def test_skills_that_cannot_be_listed_are_unreadable_not_an_error_of_another_kind(self, graph) -> None:
        from app.agents.agent_loop.skills.graph_store import SkillGraphUnreadable

        await create_skill(_req(graph, "asha"), TRIAGE)
        graph.get_nodes_by_filters = _unreadable([], only="agentSkills", read=graph.get_nodes_by_filters)
        with pytest.raises(SkillGraphUnreadable):
            await GraphSkillStore(graph, ORG, "asha-key").list_skills()  # type: ignore[arg-type]

    async def test_a_skill_page_whose_startup_listing_fails_answers_503_with_retry_after(self, graph) -> None:
        """Through the router's route class: the manager's start-up listing fails, and GET answers 503, not 500."""
        from fastapi import APIRouter, FastAPI
        from httpx import ASGITransport, AsyncClient

        from app.api.routes.skills import _SkillRoute

        await create_skill(_req(graph, "asha"), TRIAGE)
        graph.get_nodes_by_filters = _unreadable([], only="agentSkills", read=graph.get_nodes_by_filters)
        probe = APIRouter(route_class=_SkillRoute)

        @probe.get("/skills/{name}")
        async def page(name: str) -> object:
            return await get_skill(_req(graph, "asha"), name)

        app = FastAPI()
        app.include_router(probe)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            resp = await client.get("/skills/triage")
        assert resp.status_code == 503
        assert resp.headers["Retry-After"] == "5"

    async def test_an_offer_whose_skills_cannot_be_listed_raises_instead_of_offering_none(self, graph) -> None:
        await TestAnAgentGivesOnlyWhatItsOwnerStillSees._bos_agent(graph, ShareEntry(target="user", id="bo"))
        graph.get_nodes_by_filters = _unreadable([], only="agentSkills", read=graph.get_nodes_by_filters)
        with pytest.raises(SkillGraphUnreadable):
            await TestAnAgentGivesOnlyWhatItsOwnerStillSees._cys_offer(graph)
        with pytest.raises(SkillGraphUnreadable):
            await GraphSkillStore(graph, ORG, "asha-key").sharings()  # type: ignore[arg-type]
        with pytest.raises(SkillGraphUnreadable):
            await GraphSkillStore(graph, ORG, "asha-key").labels()  # type: ignore[arg-type]

    async def test_a_transfer_whose_skills_cannot_be_listed_raises(self, graph) -> None:
        await create_skill(_req(graph, "asha"), SkillWriteRequest(name="runbook", description="d", body="b"))
        graph.get_nodes_by_filters = _unreadable([])
        with pytest.raises(ConnectionError):
            await move_skills(graph, ORG, ["asha-key"], "bo-key")  # type: ignore[arg-type]


class TestAdminTransfer:
    async def test_an_admin_moves_every_skill_of_one_user_to_another_with_its_shares(self, graph) -> None:
        await _team_triage(graph)
        await create_skill(_req(graph, "asha"), SkillWriteRequest(name="runbook", description="d", body="b"))
        with _as_role("admin"):
            body = json.loads((await transfer_skills(_req(graph, "cy"), TransferRequest(fromUserId="asha", toUserId="bo"))).body)
        assert body == {"transferred": 2}
        skills = graph._col("agentSkills")
        assert (skills[f"{ORG}_triage"]["createdBy"], skills[f"{ORG}_runbook"]["createdBy"]) == ("bo-key", "bo-key")
        assert skills[f"{ORG}_triage"]["shares"] == ["team:ops:viewer"]
        for doc in (skills[f"{ORG}_triage"], skills[f"{ORG}_runbook"]):
            assert (doc["auditActions"][-1], doc["auditActorIds"][-1], doc["auditReasons"][-1]) == (
                "transferred", "cy-key", "from:asha-key,to:bo-key",
            )
        assert (await _page(_req(graph, "bo")))["runbook"]["role"] == "owner"
        assert "runbook" not in await _page(_req(graph, "asha"))

    async def test_a_removed_users_shared_skills_keep_working_and_can_still_be_transferred(self, graph) -> None:
        await _team_triage(graph)
        await _share(graph, "triage", ShareEntry(target="team", id="ops"), ShareEntry(target="user", id="cy", role="editor"))
        graph._users["asha"]["isActive"] = False
        assert await erase_skill_author(graph, ORG, ["asha-key", "asha"]) == (0, 1)  # type: ignore[arg-type]
        assert "triage" in await _menu(_req(graph, "bo"))
        md = "---\nname: triage\ndescription: x\n---\n\nChanged.\n"
        with pytest.raises(RegistryError):  # the removed author's id owns nothing
            await GraphSkillStore(graph, ORG, "asha-key").update_skill("triage", md)  # type: ignore[arg-type]
        assert json.loads((await get_skill(_req(graph, "bo"), "triage")).body)["authorFormer"] is True

        with _as_role("admin"):
            body = json.loads((await transfer_skills(_req(graph, "bo"), TransferRequest(fromUserId="asha", toUserId="cy"))).body)
        assert body == {"transferred": 1}
        doc = graph._col("agentSkills")[f"{ORG}_triage"]
        # The heir's own share goes: they own it now.
        assert (doc["createdBy"], doc["authorFormer"], doc["shares"]) == ("cy-key", False, ["team:ops:viewer"])
        assert (await _page(_req(graph, "cy")))["triage"]["role"] == "owner"

    async def test_an_edit_read_before_a_transfer_is_refused_instead_of_writing_the_old_owner_back(self, graph) -> None:
        await create_skill(_req(graph, "asha"), TRIAGE)
        await _share(graph, "triage", ShareEntry(target="user", id="cy", role="editor"))
        commit = graph.update_node_if_match

        async def transfer_first(*args: object, **kwargs: object) -> bool:
            graph.update_node_if_match = commit  # type: ignore[method-assign]
            assert await move_skills(graph, ORG, ["asha-key"], "bo-key") == 1  # type: ignore[arg-type]
            return await commit(*args, **kwargs)  # type: ignore[arg-type]

        graph.update_node_if_match = transfer_first  # type: ignore[method-assign]
        editor = GraphSkillStore(graph, ORG, "cy-key", visibility=SkillVisibility.of(["cy-key"]))  # type: ignore[arg-type]
        with pytest.raises(SkillConflictError):
            await editor.update_skill("triage", "---\nname: triage\ndescription: x\n---\n\nChanged.\n")
        assert graph._col("agentSkills")[f"{ORG}_triage"]["createdBy"] == "bo-key"

    async def test_a_disabled_member_cannot_be_made_the_new_owner(self, graph) -> None:
        await create_skill(_req(graph, "asha"), TRIAGE)
        graph._users["bo"]["isDisabled"] = True
        with _as_role("admin"), pytest.raises(HTTPException) as exc:
            await transfer_skills(_req(graph, "cy"), TransferRequest(fromUserId="asha", toUserId="bo"))
        assert exc.value.status_code == 404
        assert graph._col("agentSkills")[f"{ORG}_triage"]["createdBy"] == "asha-key"

    @pytest.mark.parametrize(
        ("role", "payload", "status"),
        [
            ("member", {"fromUserId": "asha", "toUserId": "bo"}, 403),
            ("admin", {"fromUserId": "asha", "toUserId": "dee"}, 404),
            ("admin", {"fromUserId": "dee", "toUserId": "bo"}, 404),
            ("admin", {"fromUserId": "asha", "toUserId": "asha"}, 400),
            ("admin", {"fromUserId": "asha", "toUserId": "cy"}, 400),
        ],
        ids=["member", "heir-of-another-org", "user-of-another-org", "same-user", "to-the-admin-themself"],
    )
    async def test_a_transfer_is_refused(self, graph, role: str, payload: dict, status: int) -> None:
        await create_skill(_req(graph, "asha"), TRIAGE)
        with _as_role(role), pytest.raises(HTTPException) as exc:  # type: ignore[arg-type]
            await transfer_skills(_req(graph, "cy"), TransferRequest(**payload))
        assert exc.value.status_code == status
        assert graph._col("agentSkills")[f"{ORG}_triage"]["createdBy"] == "asha-key"


class TestPinning:
    async def test_an_edit_after_admission_does_not_change_what_the_run_holds(self, graph) -> None:
        await _team_triage(graph)
        bo = _req(graph, "bo")
        admitted = json.loads((await expand_command(bo, "triage", ExpandRequest(args="INC-7 full"))).body)

        with _as_role("member"):
            await update_skill(_req(graph, "asha"), "triage", SkillWriteRequest(description="T", body="Other $incident."))
        later = json.loads((await expand_command(bo, "triage", ExpandRequest(args="INC-7 full"))).body)
        assert later["contentDigest"] != admitted["contentDigest"]

        files = await PinnedSkills(graph, ORG, None, viewers=("bo", "bo-key")).files("triage", admitted["contentDigest"])  # type: ignore[arg-type]
        pinned = parse_skill_md(files["SKILL.md"].decode("utf-8"))
        assert render_command(pinned.body, pinned.metadata.arguments, "INC-7 full").text == admitted["expanded"]


class TestAuthorLeaves:
    async def test_personal_commands_are_erased_and_shared_ones_pass_to_the_org(self, graph) -> None:
        await _team_triage(graph)
        asha = _req(graph, "asha")
        await create_skill(asha, TRIAGE.model_copy(update={"name": "mine"}))
        await update_skill(asha, "mine", SkillWriteRequest(description="v2", body="v2 $incident."))

        assert await erase_skill_author(graph, ORG, ["asha-key", "asha"]) == (1, 1)  # type: ignore[arg-type]
        assert f"{ORG}_mine" not in graph._col("agentSkills")
        assert not [v for v in graph._col("agentSkillVersions").values() if v["name"] == "mine"]

        doc = graph._col("agentSkills")[f"{ORG}_triage"]
        assert (doc["createdBy"], doc["authorFormer"], SkillSharing.of(doc).scope) == ("asha-key", True, "team")
        assert SkillSharing.of(doc).author_id is None
        assert not [e for e in graph._edges.get("permission", []) if e.get("to_id") == f"{ORG}_triage"]
        triage = (await _menu(_req(graph, "bo")))["triage"]
        assert (triage["author"], triage["authorFormer"]) == (None, True)
        body = json.loads((await expand_command(_req(graph, "bo"), "triage", ExpandRequest(args="INC-1"))).body)
        assert (body["authorFormer"], body["authorId"]) == (True, None)

        assert await erase_skill_author(graph, ORG, ["asha-key", "asha"]) == (0, 0)  # type: ignore[arg-type]

    @staticmethod
    async def _notes_recreated(graph) -> None:
        """Asha's personal `notes` with two archived states, deleted; then Bo's own `notes`, edited once."""
        md = "---\nname: notes\ndescription: d\n---\n\n{}\n"
        asha = GraphSkillStore(graph, ORG, "asha")
        await asha.create_skill("notes", md.format("asha v1"))
        await asha.update_skill("notes", md.format("asha v2"))
        assert await delete_keeping_history(asha, "notes")  # history left as by deletes before they took it
        bo = GraphSkillStore(graph, ORG, "bo")
        await bo.create_skill("notes", md.format("bo v1"))
        await bo.update_skill("notes", md.format("bo v2"))

    @staticmethod
    def _archived(graph) -> set[str]:
        return {v["content"].strip().rsplit("\n", 1)[-1] for v in graph._col("agentSkillVersions").values()}

    async def test_erasing_the_new_owner_of_a_name_keeps_the_previous_owners_history(self, graph) -> None:
        await self._notes_recreated(graph)
        assert self._archived(graph) == {"asha v1", "asha v2", "bo v1"}

        assert await erase_skill_author(graph, ORG, ["bo-key", "bo"]) == (1, 0)  # type: ignore[arg-type]
        assert f"{ORG}_notes" not in graph._col("agentSkills")
        assert self._archived(graph) == {"asha v1", "asha v2"}

    async def test_erasing_the_previous_owner_of_a_name_erases_their_history_only(self, graph) -> None:
        await self._notes_recreated(graph)

        assert await erase_skill_author(graph, ORG, ["asha-key", "asha"]) == (0, 0)  # type: ignore[arg-type]
        assert self._archived(graph) == {"bo v1"}
        assert graph._col("agentSkills")[f"{ORG}_notes"]["createdBy"] == "bo"

    @pytest.mark.parametrize("collection", ["agentSkills", "agentSkillVersions"])
    async def test_a_failed_read_erases_nothing_and_raises(self, graph, collection, monkeypatch) -> None:
        """As the providers do, a failed read is [] unless the caller asks it to raise: erasure must ask, so the
        user-deleted event fails and is redelivered instead of acting on an empty read."""
        await self._notes_recreated(graph)
        await _team_triage(graph)
        before = (dict(graph._col("agentSkills")), dict(graph._col("agentSkillVersions")))
        read = graph.get_nodes_by_filters

        async def failing(col, filters, *args, raise_on_error=False, **kwargs) -> list[dict]:
            if col == collection:
                if raise_on_error:
                    raise RuntimeError("store unavailable")
                return []
            return await read(col, filters, *args, raise_on_error=raise_on_error, **kwargs)

        monkeypatch.setattr(graph, "get_nodes_by_filters", failing)
        for who in (["asha-key", "asha"], ["bo-key", "bo"]):
            with pytest.raises(RuntimeError):
                await erase_skill_author(graph, ORG, who)  # type: ignore[arg-type]
        assert (dict(graph._col("agentSkills")), dict(graph._col("agentSkillVersions"))) == before

    async def test_a_command_whose_author_left_stays_usable_and_no_one_changes_it(self, graph) -> None:
        await _team_triage(graph)
        await erase_skill_author(graph, ORG, ["asha-key"])  # type: ignore[arg-type]
        assert "triage" in await _menu(_req(graph, "bo"))
        with _as_role("admin"), pytest.raises(HTTPException) as exc:
            await update_skill(_req(graph, "bo"), "triage", SkillWriteRequest(description="T", body="Kept $incident."))
        assert exc.value.status_code == 403


def test_every_column_the_store_writes_is_in_the_arango_schema() -> None:
    """Arango validates `agentSkills` strictly (`additionalProperties: false`), so a column missing here fails the
    write on Arango only."""
    store = GraphSkillStore(None, ORG, "u")  # type: ignore[arg-type]
    skill = parse_skill_md("---\nname: t\ndescription: d\n---\n\nb\n")
    doc = store._skill_to_doc(skill, resources={}, created_by="u", created_at=1, updated_at=1)
    written = {*doc, "scope", "teamId", "shares", "authorFormer"} - {"id"}
    assert written <= set(agent_skills_schema["rule"]["properties"])


def test_a_worker_takes_the_command_node_sends_and_refuses_display_fields() -> None:
    """Node strips author and team from the run input (`workerCommand`): this strict model, which workers built
    before S4 also run, refuses fields it does not know."""
    sent = {
        "name": "triage", "version": "1.0.1", "contentDigest": "sha256:" + "a" * 64,
        "args": {"incident": "INC-1"}, "typed": "/triage INC-1", "owner": "team",
    }
    assert RunCommand.model_validate(sent).owner == "team"
    with pytest.raises(ValidationError):
        RunCommand.model_validate({**sent, "authorId": "u-asha"})


class TestOnlyARouteThatNeedsTheAnswerAsksForTheRole:
    """Node is asked whether the caller is an org admin only for a builtin's availability and a transfer: sharing,
    reading and changing a shared skill never ask, however the caller stands."""

    async def test_sharing_and_reading_an_org_command_never_asks_node(self, graph) -> None:
        asha = _req(graph, "asha")
        await create_skill(asha, TRIAGE)
        never = AsyncMock(side_effect=AssertionError("asked Node for the caller's role"))
        with patch("app.api.routes.skills.fetch_caller_role", new=never):
            await publish_command(asha, "triage", PublishRequest(scope="org"))
        cy = _req(graph, "cy")
        with patch("app.api.routes.skills.fetch_caller_role", new=never):
            assert "triage" in await _menu(cy)
            for read in (
                get_categories(cy),
                search_skills(cy, q="triage", limit=10),
                get_skill(cy, "triage"),
                export_skill(cy, "triage"),
                expand_command(cy, "triage", ExpandRequest(args="INC-1")),
            ):
                await read
        never.assert_not_awaited()


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[str]:
    """The auth middleware binds the verified token's org; these tests call the route functions directly."""
    yield from bind_test_org(ORG)
