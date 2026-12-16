"""A group chat run on the harness (BUG-G2): admission pins the asker's own skills, but a run others read is not
offered them (the edition's ``reads_own_skills``). They are withheld from the run, not lost, so it starts instead of
waiting ~10 minutes on "missing" skills; nobody else's own skill is ever withheld into or loaded by it."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.agents.agent_loop.skills.builtin_seeder import SEED_IDENTITY
from app.agents.agent_loop.skills.graph_store import GraphSkillStore
from app.harness.assembly.assembler import without_room_withheld_skills
from app.harness.assembly.context import RunContext
from app.harness.assembly.tool_sources import SkillsSource
from tests.unit.agents.adapter.test_skills_graph_store import FakeGraphProvider

from . import world as w

OWNER, MEMBER = "user-owner", "user-member"


def _md(name: str) -> str:
    return f"---\nname: {name}\ndescription: Use {name} when needed\n---\n\nSteps for {name}.\n"


async def _graph() -> FakeGraphProvider:
    graph = FakeGraphProvider()
    await GraphSkillStore(graph, w.ORG, SEED_IDENTITY).create_skill("pdf-tools", _md("pdf-tools"))
    graph._col("agentSkills")[f"{w.ORG}_pdf-tools"]["source"] = "builtin"
    await GraphSkillStore(graph, w.ORG, OWNER).create_skill("owner-runbook", _md("owner-runbook"))
    await GraphSkillStore(graph, w.ORG, MEMBER).create_skill("member-notes", _md("member-notes"))
    return graph


def _run(*skills: str, agent: bool = True) -> RunContext:
    run = RunContext.from_claim(w.claim(w.pinned_spec(tool_ids=[], kb=[], agent=agent)))  # type: ignore[arg-type]
    return run.model_copy(update={"skills": skills, "skill_digests": {name: f"sha256:{name}" for name in skills}})


async def _narrowed(run: RunContext, *, asker: str, read_by_others: bool) -> RunContext:
    env = SimpleNamespace(context=SimpleNamespace(graph_provider=await _graph(), user_id=asker, user_info={"_key": asker}))
    extension = MagicMock()
    extension.reads_own_skills = MagicMock(return_value=not read_by_others)
    with patch("app.modules.agents.chat_extension.get_chat_extension", return_value=extension):
        return await without_room_withheld_skills(env, run)  # type: ignore[arg-type]


def _missing(run: RunContext, offered: set[str]) -> list[str]:
    """The check that failed the run: pinned skills the run's skill manager does not offer."""
    source = SkillsSource()
    source._manager = SimpleNamespace(catalog_snapshot=lambda: [SimpleNamespace(name=n) for n in offered])
    return source.missing(run)


async def test_a_members_group_run_starts_without_their_own_skills_instead_of_missing_them() -> None:
    pinned = _run("pdf-tools", "member-notes")
    # Others read the answer, so the manager offers the builtin only: before the fix the member's pin read as lost.
    assert _missing(pinned, {"pdf-tools"}) == ["skill:member-notes"]

    run = await _narrowed(pinned, asker=MEMBER, read_by_others=True)

    assert run.skills == ("pdf-tools",)
    assert run.skill_digests == {"pdf-tools": "sha256:pdf-tools"}
    assert _missing(run, {"pdf-tools"}) == []


async def test_a_members_group_run_never_takes_the_owners_skill_as_its_own() -> None:
    run = await _narrowed(_run("pdf-tools", "owner-runbook"), asker=MEMBER, read_by_others=True)

    # Not the member's: it is not withheld as theirs, and the member's run still cannot hold it.
    assert run.skills == ("pdf-tools", "owner-runbook")
    assert _missing(run, {"pdf-tools"}) == ["skill:owner-runbook"]


async def test_the_owners_group_run_withholds_the_owners_skill_and_never_the_members() -> None:
    run = await _narrowed(_run("owner-runbook", "member-notes"), asker=OWNER, read_by_others=True)

    assert run.skills == ("member-notes",)


async def test_a_one_to_one_run_is_unchanged() -> None:
    pinned = _run("pdf-tools", "member-notes")

    assert await _narrowed(pinned, asker=MEMBER, read_by_others=False) is pinned


async def test_a_deleted_own_skill_still_reads_as_lost_in_a_group_run() -> None:
    run = await _narrowed(_run("pdf-tools", "gone-skill"), asker=MEMBER, read_by_others=True)

    assert run.skills == ("pdf-tools", "gone-skill")


async def test_a_default_assistant_group_run_withholds_the_askers_own_skills_and_keeps_builtins() -> None:
    run = await _narrowed(
        _run("pdf-tools", "member-notes", "owner-runbook", agent=False), asker=MEMBER, read_by_others=True
    )

    assert run.agent is None
    assert run.skills == ("pdf-tools", "owner-runbook")
