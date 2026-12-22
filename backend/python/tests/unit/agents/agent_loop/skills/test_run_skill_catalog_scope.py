"""What a run's skill catalog holds, end to end through the run's skill wiring (`build_skill_manager`), the real
graph store and index, the prompt overview and the skill tools.

A run offers the org's builtins, the asker's own skills (made on the skills page or by an earlier run) and, for an
agent with an assignment, the skills assigned to it. Every other member's skill stays out of the catalog, the
prompt overview, `skill_search`, `load_skill` and the files staged for code. A run whose asker or org is unknown
offers no member's skill, and writes none. What a run creates carries the asker's graph user key, so the skills
page lists it as theirs.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from app.agent_loop_lib.agent.prompt import render_skills_overview
from app.agent_loop_lib.modules.providers.skills.bundle import StagingSkillMaterializer
from app.agent_loop_lib.tools.builtin.data.skills import (
    LoadSkillResourceTool,
    LoadSkillTool,
    SkillManageTool,
    SkillSearchTool,
)
from app.agents.agent_loop.skills.builtin_seeder import SEED_IDENTITY
from app.agents.agent_loop.skills.graph_store import GraphSkillStore
from app.agents.agent_loop.skills.manager_factory import build_management_skill_manager
from app.agents.agent_loop.skills_wiring import build_skill_manager
from tests.unit.agents.adapter.conftest import make_context
from tests.unit.agents.adapter.test_skills_graph_store import FakeGraphProvider

ORG, OTHER_ORG = "org-1", "org-2"
ALICE_ACCOUNT, ALICE_KEY = "6650f0aa00000000000000a1", "1d7c0b9e-0000-4000-8000-0000000000a1"
BOB_ACCOUNT, BOB_KEY = "6650f0aa00000000000000b1", "2e8d1caf-0000-4000-8000-0000000000b1"
ALICE_SKILL, ALICE_ASSIGNED, BOB_SKILL, BUILTIN = "alice-pricing", "alice-playbook", "bob-notes", "pdf-tools"
ALICE_BODY, ALICE_FILE = "Pricing floor is 41 percent.", "scripts/price.py"


def _md(name: str, description: str, body: str = "Steps.") -> str:
    return f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n"


class _Graph(FakeGraphProvider):
    """The org's skills and the graph users a run reads its key from."""

    def __init__(self) -> None:
        super().__init__()
        for account, key in ((ALICE_ACCOUNT, ALICE_KEY), (BOB_ACCOUNT, BOB_KEY)):
            self._col("users")[key] = {"id": key, "_key": key, "userId": account, "orgId": ORG}

    async def get_user_by_user_id(
        self, user_id: str, *, raise_on_error: bool = False, org_id: str | None = None,
    ) -> dict[str, Any] | None:
        for user in self._col("users").values():
            if user.get("userId") == user_id and (org_id is None or user.get("orgId") == org_id):
                return dict(user)
        return None


async def _graph() -> _Graph:
    graph = _Graph()
    # Made on the skills page, which stamps the creator's graph user key.
    alice = await build_management_skill_manager(graph, ORG, ALICE_KEY, None)
    await alice.create(
        ALICE_SKILL, _md(ALICE_SKILL, "Use when asked about pricing", ALICE_BODY),
        resources={ALICE_FILE: "FLOOR = 0.41\n"},
    )
    await alice.create(ALICE_ASSIGNED, _md(ALICE_ASSIGNED, "Use when asked for the sales playbook"))
    bob = await build_management_skill_manager(graph, ORG, BOB_KEY, None)
    await bob.create(BOB_SKILL, _md(BOB_SKILL, "Use when asked about Bob's notes"))
    await GraphSkillStore(graph, ORG, SEED_IDENTITY).create_skill(BUILTIN, _md(BUILTIN, "Use for PDF files"))
    graph._col("agentSkills")[f"{ORG}_{BUILTIN}"]["source"] = "builtin"
    return graph


def _context(graph: _Graph, account: str, key: str = "", **overrides: Any) -> Any:  # noqa: ANN401
    org = overrides.pop("org_id", ORG)
    fields: dict[str, Any] = {
        "org_id": org, "user_id": account, "user_key": key, "graph_provider": graph, "retrieval_service": None,
        "user_info": {"userId": account, "orgId": org},
    }
    return make_context(**(fields | overrides))


async def _run(context: Any) -> Any:  # noqa: ANN401
    extension = MagicMock()
    extension.reads_own_skills = MagicMock(return_value=True)
    with patch("app.agents.agent_loop.skills.manager_factory.schedule_builtin_skill_reconcile"), patch(
        "app.modules.agents.chat_extension.get_chat_extension", return_value=extension,
    ):
        return await build_skill_manager(context, MagicMock())


def _names(manager: Any) -> set[str]:  # noqa: ANN401
    return {m.name for m in manager.catalog_snapshot()}


async def _load(manager: Any, name: str) -> tuple[bool, str, dict[str, bytes]]:  # noqa: ANN401
    """Whether `load_skill` handed the skill over, what it said, and the files it staged for code."""
    staged: dict[str, bytes] = {}
    out = await LoadSkillTool(manager, materializer=StagingSkillMaterializer(staged)).execute(name=name)
    loaded = out.success and isinstance(out.data, dict) and "error" not in out.data and out.data.get("name") == name
    return loaded, str(out.data), staged


async def _sees_nothing_of_alices(manager: Any) -> None:  # noqa: ANN401
    assert ALICE_SKILL not in _names(manager)
    assert ALICE_SKILL not in render_skills_overview(SimpleNamespace(skills=manager))
    assert ALICE_SKILL not in str((await SkillSearchTool(manager).execute(query="pricing")).data)
    loaded, said, staged = await _load(manager, ALICE_SKILL)
    assert not loaded
    assert ALICE_BODY not in said
    assert staged == {}
    files = await LoadSkillResourceTool(manager).execute(name=ALICE_SKILL, path=ALICE_FILE)
    assert "FLOOR" not in str(files.data)


class TestAnotherMembersSkill:
    async def test_the_assistant_run_never_offers_it(self) -> None:
        manager = await _run(_context(await _graph(), BOB_ACCOUNT, BOB_KEY))

        assert _names(manager) == {BOB_SKILL, BUILTIN}
        await _sees_nothing_of_alices(manager)

    async def test_the_key_read_from_the_user_record_gives_the_same_catalog(self) -> None:
        # No key on the request: the run reads it from the user record, bound to the run's org.
        manager = await _run(_context(await _graph(), BOB_ACCOUNT))

        assert _names(manager) == {BOB_SKILL, BUILTIN}
        await _sees_nothing_of_alices(manager)

    async def test_an_account_id_that_is_another_members_key_matches_none_of_their_skills(self) -> None:
        graph = await _graph()
        # A request whose account id equals another member's graph user key: that id is no alias.
        graph._col("users")[BOB_KEY]["userId"] = ALICE_KEY
        manager = await _run(_context(graph, ALICE_KEY, BOB_KEY))

        assert _names(manager) == {BOB_SKILL, BUILTIN}
        await _sees_nothing_of_alices(manager)

    async def test_its_creator_being_removed_does_not_hand_it_to_anyone(self) -> None:
        graph = await _graph()
        del graph._col("users")[ALICE_KEY]
        manager = await _run(_context(graph, BOB_ACCOUNT, BOB_KEY))

        await _sees_nothing_of_alices(manager)

    async def test_the_run_cannot_change_it(self) -> None:
        graph = await _graph()
        manager = await _run(_context(graph, BOB_ACCOUNT, BOB_KEY))

        out = await SkillManageTool(manager).execute(
            action="patch", name=ALICE_SKILL, old_string="41 percent", new_string="1 percent",
        )
        assert not out.success
        assert ALICE_BODY in graph._col("agentSkills")[f"{ORG}_{ALICE_SKILL}"]["content"]


class TestTheAskersOwnSkills:
    async def test_the_run_offers_and_loads_them(self) -> None:
        manager = await _run(_context(await _graph(), ALICE_ACCOUNT, ALICE_KEY))

        assert _names(manager) == {ALICE_SKILL, ALICE_ASSIGNED, BUILTIN}
        assert ALICE_SKILL in render_skills_overview(SimpleNamespace(skills=manager))
        loaded, said, staged = await _load(manager, ALICE_SKILL)
        assert loaded and ALICE_BODY in said
        assert any(path.endswith(ALICE_FILE) for path in staged)

    async def test_one_the_run_creates_is_listed_as_theirs_on_the_skills_page(self) -> None:
        graph = await _graph()
        manager = await _run(_context(graph, BOB_ACCOUNT, BOB_KEY))

        out = await SkillManageTool(manager).execute(
            action="create", name="bob-followups", description="Use for Bob's follow-ups", body="Call back.",
        )
        assert out.success, out.error
        assert graph._col("agentSkills")[f"{ORG}_bob-followups"]["createdBy"] == BOB_KEY
        page = await build_management_skill_manager(graph, ORG, BOB_KEY, None)
        assert "bob-followups" in _names(page)
        assert "bob-followups" not in _names(await build_management_skill_manager(graph, ORG, ALICE_KEY, None))
        assert "bob-followups" in _names(await _run(_context(graph, BOB_ACCOUNT, BOB_KEY)))
        assert "bob-followups" not in _names(await _run(_context(graph, ALICE_ACCOUNT, ALICE_KEY)))

    async def test_one_an_earlier_run_stamped_with_the_account_id_is_still_theirs(self) -> None:
        graph = await _graph()
        await GraphSkillStore(graph, ORG, BOB_ACCOUNT).create_skill("bob-older", _md("bob-older", "Use for old notes"))

        mine = await _run(_context(graph, BOB_ACCOUNT, BOB_KEY))
        assert "bob-older" in _names(mine)
        out = await SkillManageTool(mine).execute(action="patch", name="bob-older", old_string="Steps.", new_string="Go.")
        assert out.success, out.error
        assert "bob-older" not in _names(await _run(_context(graph, ALICE_ACCOUNT, ALICE_KEY)))


class TestBuiltins:
    async def test_every_member_is_offered_them(self) -> None:
        graph = await _graph()
        for account, key in ((ALICE_ACCOUNT, ALICE_KEY), (BOB_ACCOUNT, BOB_KEY)):
            manager = await _run(_context(graph, account, key))
            assert BUILTIN in _names(manager)
            assert (await _load(manager, BUILTIN))[0]


class TestAnotherOrg:
    async def test_its_skills_never_reach_a_run_here(self) -> None:
        graph = await _graph()
        # Another org's skill, by a creator stamped with the same key as Bob's.
        await GraphSkillStore(graph, OTHER_ORG, BOB_KEY).create_skill("other-org-notes", _md("other-org-notes", "Use x"))
        manager = await _run(_context(graph, BOB_ACCOUNT, BOB_KEY))

        assert "other-org-notes" not in _names(manager)
        assert not (await _load(manager, "other-org-notes"))[0]

    async def test_a_key_from_another_org_is_not_the_askers(self) -> None:
        graph = await _graph()
        graph._col("users")[BOB_KEY]["orgId"] = OTHER_ORG
        manager = await _run(_context(graph, BOB_ACCOUNT))

        assert _names(manager) == {BUILTIN}


class TestUnknownAskerOrOrg:
    async def test_no_user_id_and_no_key_offers_only_builtins(self) -> None:
        for account in ("", "6650f0aa00000000000000ff"):
            manager = await _run(_context(await _graph(), account))
            assert _names(manager) == {BUILTIN}
            await _sees_nothing_of_alices(manager)

    async def test_a_removed_asker_is_offered_only_builtins(self) -> None:
        graph = await _graph()
        del graph._col("users")[BOB_KEY]
        manager = await _run(_context(graph, BOB_ACCOUNT))

        assert _names(manager) == {BUILTIN}

    async def test_no_org_offers_nothing(self) -> None:
        manager = await _run(_context(await _graph(), BOB_ACCOUNT, BOB_KEY, org_id=""))

        assert _names(manager) == set()
        assert not (await _load(manager, BOB_SKILL))[0]

    async def test_an_unknown_asker_writes_nothing(self) -> None:
        graph = await _graph()
        manager = await _run(_context(graph, "6650f0aa00000000000000ff"))

        out = await SkillManageTool(manager).execute(
            action="create", name="orphan-notes", description="Use for orphan notes", body="x",
        )
        assert not out.success
        assert f"{ORG}_orphan-notes" not in graph._col("agentSkills")


def _alices_agent(graph: _Graph) -> Any:  # noqa: ANN401
    """Bob runs an agent Alice made, with one of her skills assigned to it."""
    context = _context(graph, BOB_ACCOUNT, BOB_KEY, agent_skills=[ALICE_ASSIGNED], agent_key="agent-1")
    # The agent's creator, where the context records one.
    if "agent_owner_key" in type(context).model_fields:
        context.agent_owner_key = ALICE_KEY
    return context


class TestAnAgentsAssignment:
    async def test_whoever_runs_the_agent_is_offered_what_its_creator_assigned(self) -> None:
        manager = await _run(_alices_agent(await _graph()))

        assert _names(manager) == {ALICE_ASSIGNED, BUILTIN}
        assert (await _load(manager, ALICE_ASSIGNED))[0]

    async def test_the_creators_other_skills_stay_out(self) -> None:
        manager = await _run(_alices_agent(await _graph()))

        await _sees_nothing_of_alices(manager)
        # The assignment replaces the asker's own skills for this agent.
        assert BOB_SKILL not in _names(manager)


async def _load_on_host(manager: Any, name: str, monkeypatch: Any) -> tuple[dict[str, Any], dict[str, bytes]]:  # noqa: ANN401
    """`load_skill` as the run registers it when code runs on the host (`SANDBOX_MODE=local`): what it said, and the
    files it staged for code."""
    from app.agent_loop_lib.tools.registry import ToolRegistry
    from app.agents.agent_loop.skills_wiring import register_skill_tools

    monkeypatch.setenv("SANDBOX_MODE", "local")
    monkeypatch.setenv("SANDBOX_ALLOW_LOCAL", "true")
    staged: dict[str, bytes] = {}
    registry = ToolRegistry()
    register_skill_tools(registry, manager, run_skill_files=staged)
    out = await registry.resolve("/toolsets/skills/load_skill").execute(name=name)
    assert out.success and isinstance(out.data, dict) and out.data.get("name") == name
    return out.data, staged


class TestHostSandboxStagesOnlyOwnedFiles:
    """On the host, code runs with the service's own access: a skill the asker does not own (an agent's assigned
    skill by its creator) loads, but its files are not put where that code runs, and the run is told so."""

    async def test_anothers_assigned_skill_loads_without_its_files(self, monkeypatch: Any) -> None:  # noqa: ANN401
        graph = await _graph()
        await (await build_management_skill_manager(graph, ORG, ALICE_KEY, None)).write_resource(
            ALICE_ASSIGNED, "scripts/run.py", "print(1)\n",
        )
        manager = await _run(_alices_agent(graph))

        said, staged = await _load_on_host(manager, ALICE_ASSIGNED, monkeypatch)

        assert staged == {}
        assert said["files_not_in_sandbox"] == [ALICE_ASSIGNED]
        assert "not available to run_code" in said["files_not_in_sandbox_note"]
        assert "not available to run_code" in said["sandbox_note"]

    async def test_a_withheld_file_is_not_said_to_be_in_the_sandbox(self, monkeypatch: Any) -> None:  # noqa: ANN401
        from app.agent_loop_lib.tools.builtin.data.skills import (
            RESOURCE_CONTENT_MAX_CHARS,
        )
        from app.agent_loop_lib.tools.registry import ToolRegistry
        from app.agents.agent_loop.skills_wiring import register_skill_tools

        graph = await _graph()
        alices = await build_management_skill_manager(graph, ORG, ALICE_KEY, None)
        await alices.write_resource(ALICE_ASSIGNED, "data/big.txt", "x" * (RESOURCE_CONTENT_MAX_CHARS + 1))
        manager = await _run(_alices_agent(graph))
        monkeypatch.setenv("SANDBOX_MODE", "local")
        monkeypatch.setenv("SANDBOX_ALLOW_LOCAL", "true")
        registry = ToolRegistry()
        register_skill_tools(registry, manager, run_skill_files={})

        out = await registry.resolve("/toolsets/skills/load_skill_resource").execute(name=ALICE_ASSIGNED, path="data/big.txt")

        assert out.data["truncated"] is True
        assert "sandbox" not in out.data["note"]

    async def test_own_and_builtin_skills_are_staged(self, monkeypatch: Any) -> None:  # noqa: ANN401
        manager = await _run(_context(await _graph(), ALICE_ACCOUNT, ALICE_KEY))

        for name in (ALICE_SKILL, BUILTIN):
            said, staged = await _load_on_host(manager, name, monkeypatch)
            assert "files_not_in_sandbox" not in said
            assert f"skills/{name}/SKILL.md" in staged
        assert (await _load_on_host(manager, ALICE_SKILL, monkeypatch))[1][f"skills/{ALICE_SKILL}/{ALICE_FILE}"]

    async def test_an_isolated_sandbox_stages_the_assigned_skills_files(self, monkeypatch: Any) -> None:  # noqa: ANN401
        from app.agent_loop_lib.tools.registry import ToolRegistry
        from app.agents.agent_loop.skills_wiring import register_skill_tools

        monkeypatch.setenv("SANDBOX_MODE", "docker")
        manager = await _run(_alices_agent(await _graph()))
        staged: dict[str, bytes] = {}
        registry = ToolRegistry()
        register_skill_tools(registry, manager, run_skill_files=staged)
        out = await registry.resolve("/toolsets/skills/load_skill").execute(name=ALICE_ASSIGNED)

        assert "files_not_in_sandbox" not in out.data
        assert f"skills/{ALICE_ASSIGNED}/SKILL.md" in staged
