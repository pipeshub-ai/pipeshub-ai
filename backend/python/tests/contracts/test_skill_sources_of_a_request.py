"""What an answer names when its run loads a skill another run wrote: through the chat and agent routes, the agent
factory, the skill tools and the store as they are. The model is scripted and the skills are kept in memory."""

from __future__ import annotations

import inspect
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.agent_loop_lib.core.messages import ToolCall
from app.agent_loop_lib.modules.providers.skills.base import SkillStatus
from app.agents.agent_loop.skills.graph_store import GraphSkillStore
from tests.contracts import golden_support as gs
from tests.unit.agents.adapter.test_skills_graph_store import FakeGraphProvider

if TYPE_CHECKING:
    from collections.abc import Callable

RECORD = "rec-refund"
BY_HAND = "---\nname: refund-help\ndescription: Use when asked about refunds\n---\n\nBe kind.\n"
LOAD = ToolCall(id="call-load", name="load_skill", arguments={"name": "refund-help"})
SAVE = ToolCall(id="call-save", name="skill_manage", arguments={
    "action": "create", "name": "refund-help", "description": "Use when asked about refunds", "body": "30 days."})
ADD_FILE = ToolCall(id="call-file", name="skill_manage", arguments={
    "action": "write_file", "name": "refund-help", "path": "rules.md", "file_content": "30 days."})
CHANGE = ToolCall(id="call-save", name="skill_manage", arguments={
    "action": "patch", "name": "refund-help", "old_string": "Be kind.", "new_string": "Be kind. 30 days."})


def _of_skills(value: object) -> bool:
    if isinstance(value, str):
        return value.startswith("agentSkill")
    if isinstance(value, dict):
        return any(_of_skills(v) for k, v in value.items() if k.endswith("collection"))
    return isinstance(value, (list, tuple)) and any(_of_skills(v) for v in value if isinstance(v, dict))


def _with_skills(graph: Any, skills: FakeGraphProvider) -> Any:  # noqa: ANN401
    """The route's graph double, with everything of a skill read from and written to ``skills``."""
    for name in dir(FakeGraphProvider):
        if name.startswith("_") or not inspect.iscoroutinefunction(getattr(skills, name)):
            continue

        def routed(name: str = name, double: Callable[..., Any] = getattr(graph, name)) -> Callable[..., Any]:
            async def call(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
                if any(_of_skills(a) for a in (*args, *kwargs.values())):
                    return await getattr(skills, name)(*args, **kwargs)
                if name == "get_document" and "users" in args:
                    return _user(args[0])
                answer = double(*args, **kwargs)
                return await answer if inspect.isawaitable(answer) else answer
            return call

        setattr(graph, name, routed())

    async def by_account(user_id: str, **_: object) -> dict[str, Any] | None:
        return _user(user_id)

    async def held(collection: str, keys: list[str]) -> set[str]:
        return {k for k in keys if collection == "records" and k not in skills._col("deleted")}

    graph.get_user_by_user_id = by_account
    graph.get_existing_keys = held
    return graph


def _user(key: str) -> dict[str, Any] | None:
    """The agent's owner, whose grant of the skill is looked up."""
    return {"_key": key, "id": key, "userId": key, "orgId": gs.ORG_ID, "isActive": True} if key == gs.USER_ID else None


@pytest.fixture
def skills(monkeypatch: pytest.MonkeyPatch) -> FakeGraphProvider:
    kept, double = FakeGraphProvider(), gs._graph_provider
    monkeypatch.setattr(gs, "_graph_provider", lambda *a: _with_skills(double(*a), kept))
    monkeypatch.setattr("app.agents.agent_loop.skills.manager_factory.schedule_builtin_skill_reconcile", lambda *_: None)
    return kept


async def _run(*calls: ToolCall, route: str = "chat", reads: bool = False, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    """The finished answer of one question whose model makes ``calls``; with ``reads`` the run was given the record first."""
    transport = gs.GoldenTransport()
    for call in calls:
        transport.add_tool_call(call)
    transport.add_text_chunks(["Done [source](ref1)." if reads else "30 days."])
    mode = "quick" if route == "agent" else "internal_search" if reads else "web_search"
    sse = await gs.record_stream(gs.Scenario(
        name="skill", route=route, chat_mode=mode, query="q", script=lambda _t: None, extra_body=extra,
        env={"PIPESHUB_ENABLE_SKILLS": "true"},
    ), transport=transport)
    events = [json.loads(line[5:]) for line in sse.splitlines() if line.startswith("data:") and line[5:].strip().startswith("{")]
    told = [str(e.get("content")) for e in events if e.get("type") == "TOOL_CALL_RESULT"]
    assert len(told) == len(calls), "the tools ran"
    assert not [t for t in told if "error" in t], told
    return next(e for e in reversed(events) if e.get("type") == "RUN_FINISHED")["result"]["sourcesRead"]


async def _hand_written(skills: FakeGraphProvider) -> None:
    await GraphSkillStore(skills, gs.ORG_ID, gs.USER_ID).create_skill("refund-help", BY_HAND)


@pytest.mark.parametrize("saved", ["created", "changed"])
@pytest.mark.parametrize("asked", ["chat", "agent"])
async def test_the_answer_names_what_the_loaded_skill_was_written_from(skills: FakeGraphProvider, asked: str, saved: str) -> None:
    if saved == "changed":
        await _hand_written(skills)
    assert RECORD in (await _run(SAVE if saved == "created" else CHANGE, reads=True))["recordIds"]
    read = await _run(LOAD, route=asked, **({"skills": ["refund-help"], "agentOwnerKey": gs.USER_ID} if asked == "agent" else {}))
    assert (read["recordIds"], read["complete"]) == ([RECORD], True)


async def test_a_persons_skill_adds_nothing(skills: FakeGraphProvider) -> None:
    await _hand_written(skills)
    read = await _run(LOAD)
    assert (read["recordIds"], read["complete"]) == ([], True)


async def test_a_skill_saved_without_its_sources_is_not_known_to_be_whole(skills: FakeGraphProvider, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as before:
        before.setattr(GraphSkillStore, "_write_provenance", AsyncMock(return_value=None))
        _ = await _run(SAVE, reads=True)
    assert (await _run(LOAD))["complete"] is False


async def test_a_skill_saved_with_its_files_names_what_it_was_written_from(skills: FakeGraphProvider) -> None:
    _ = await _run(SAVE, ADD_FILE, reads=True)
    read = await _run(LOAD)
    assert (read["recordIds"], read["complete"]) == ([RECORD], True)


async def test_a_deleted_record_a_skill_was_written_from_is_not_named(skills: FakeGraphProvider) -> None:
    _ = await _run(SAVE, reads=True)
    skills._col("deleted")[RECORD] = {}
    read = await _run(LOAD)
    assert (read["recordIds"], read["complete"]) == ([], False)


async def test_an_answer_whose_run_patched_a_skill_is_not_known_to_be_whole(skills: FakeGraphProvider) -> None:
    await _hand_written(skills)
    _ = await _run(CHANGE, reads=True)
    again = ToolCall(id="call-save", name="skill_manage", arguments={**CHANGE.arguments, "old_string": "30 days.", "new_string": "10 days."})
    assert (await _run(again))["complete"] is False


def _second(call: ToolCall) -> ToolCall:
    return ToolCall(id=call.id, name=call.name, arguments={**call.arguments, "name": "second"})


async def test_a_run_that_only_had_the_catalog_saves_a_skill_that_names_its_sources(skills: FakeGraphProvider) -> None:
    _ = await _run(SAVE, reads=True)
    _ = await _run(_second(SAVE))
    read = await _run(_second(LOAD))
    assert (read["recordIds"], read["complete"]) == ([RECORD], True)


async def test_a_description_whose_sources_are_not_known_counts_beside_what_the_run_read(
    skills: FakeGraphProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as before:
        before.setattr(GraphSkillStore, "_write_provenance", AsyncMock(return_value=None))
        _ = await _run(SAVE)
    _ = await _run(_second(SAVE), reads=True)
    read = await _run(_second(LOAD))
    assert (read["recordIds"], read["complete"]) == ([RECORD], False)


async def test_a_run_that_only_had_a_persons_skills_saves_one_that_adds_nothing(skills: FakeGraphProvider) -> None:
    await _hand_written(skills)
    _ = await _run(_second(SAVE))
    read = await _run(_second(LOAD))
    assert (read["recordIds"], read["complete"]) == ([], True)


async def test_a_run_given_a_projects_instructions_saves_a_skill_whose_sources_are_not_known(skills: FakeGraphProvider) -> None:
    _ = await _run(SAVE, projectInstructions="Refunds take 30 days.")
    read = await _run(LOAD)
    assert (read["recordIds"], read["complete"]) == ([], False)


@pytest.mark.parametrize(("called", "listed"), [("skills_list", True), ("skill_search", True), ("load_skill", False)])
async def test_a_follow_up_counts_the_skills_an_earlier_turn_listed(skills: FakeGraphProvider, called: str, listed: bool) -> None:
    """The catalog leaves a disabled skill out; the list the chat holds from its earlier turn doesn't. No save of a
    follow-up says that it names all its sources."""
    _ = await _run(SAVE, reads=True)
    text = skills._col("agentSkills")[f"{gs.ORG_ID}_refund-help"]["content"]
    await GraphSkillStore(skills, gs.ORG_ID, gs.USER_ID).update_skill("refund-help", text, status=SkillStatus.DISABLED)
    earlier = [
        {"role": "user_query", "content": "Which skills are off?"},
        {"role": "bot_response", "content": "One.", "tool_results": [
            {"tool_name": called, "tool_id": "t1", "status": "success", "result": "30 days"}]},
    ]
    _ = await _run(_second(SAVE), previousConversations=earlier, sourcesGiven={"recordIds": [], "complete": True})
    read = await _run(_second(LOAD))
    assert (read["recordIds"], read["complete"]) == ([RECORD] if listed else [], False)
