"""A skill a chat's run writes keeps the sources of what the run had read, and an answer whose run loads the skill names them."""

from __future__ import annotations

import asyncio
import logging
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from app.agent_loop_lib.core.exceptions import RegistryError
from app.agent_loop_lib.modules.providers.skills.base import SkillCandidate, SkillStatus
from app.agent_loop_lib.modules.providers.skills.bundle import (
    SkillBundleResolver,
    StagingSkillMaterializer,
)
from app.agent_loop_lib.modules.providers.skills.loader import (
    parse_skill_md,
    render_shared_skill_md,
    render_skill_md,
)
from app.agent_loop_lib.modules.providers.skills.manager import SkillManager
from app.agent_loop_lib.modules.providers.skills.validator import (
    MAX_BODY_LENGTH,
    MAX_RESOURCE_FILE_BYTES,
)
from app.agent_loop_lib.tools.builtin.data.skills import (
    LoadSkillResourceTool,
    LoadSkillTool,
)
from app.agents.agent_loop.artifact_provenance import answer_sources_read
from app.agents.agent_loop.section_order import (
    PROMPT_PARTS_STATE,
    SOURCE_FREE_PARTS,
    given_part,
)
from app.agents.agent_loop.skills import provenance as provenance_module
from app.agents.agent_loop.skills.bundle_source import PinnedSkills
from app.agents.agent_loop.skills.graph_store import GraphSkillStore
from app.agents.agent_loop.skills.graph_tracker import GraphUsageTracker
from app.agents.agent_loop.skills.labelled_manager import (
    SKILL_LABELS_STATE,
    LabelledSkillManager,
    RequestSkillManager,
)
from app.agents.agent_loop.skills.ledger_manager import (
    LedgerSkillManager,
    SkillOrigins,
)
from app.agents.agent_loop.skills.pinned_manager import PinnedSkillManager
from app.agents.agent_loop.skills.provenance import (
    SHOWN_SKILLS_STATE,
    UNKNOWN_LABEL,
    RequestSkillProvenance,
    RunSkillProvenance,
    content_label,
    is_source_free,
)
from app.agents.agent_loop.skills.scoped_manager import ScopedSkillManager
from app.agents.agent_loop.skills.semantic_index import SemanticSkillIndex
from app.agents.agent_loop.skills_wiring import _listed_in
from app.harness.assembly.assembler import _ListedSkills
from app.harness.labels import MAX_LABEL_SOURCES, SessionSourceLedger
from app.harness.supply_chain.skills import with_imported_source
from app.modules.agents.privacy.ledger import LabelLedger, bind_ledger
from harness_core.skills import legacy_skill_pin_digest
from harness_core.testing.contracts.durable_ports import journal_event
from tests.support.log_capture import assert_not_logged
from tests.unit.agents.adapter.test_skills_graph_store import FakeGraphProvider

ORG, NAME = "org-1", "refund-help"
BY_HAND = f"---\nname: {NAME}\ndescription: d\n---\n\nBe kind.\n"
BY_A_RUN = f"---\nname: {NAME}\ndescription: d\nmetadata:\n  agent-loop:\n    source: agent_created\n---\n\nBe kind.\n"


def _state(*records: str, calls: tuple[str, ...] = ()) -> dict[str, Any]:
    """A request that was shown no skill."""
    return {
        "all_tool_results": [{"tool_name": c, "status": "success"} for c in calls], "known_record_ids": set(records),
        SHOWN_SKILLS_STATE: {}, PROMPT_PARTS_STATE: {"identity"},
    }


async def _whole(state: dict[str, Any]) -> bool:
    """Whether a skill the request saves now says that it names all it was written from."""
    label = (await RequestSkillProvenance(state)()).label
    return label is not None and label["complete"] is True and label["unnamedReads"] is False


async def _durable_label(state: dict[str, Any], *read: str) -> dict[str, Any] | None:
    """What a durable run whose ledger holds those reads stamps on a skill it saves."""
    provenance = RunSkillProvenance("run-1", "conv-1", state)
    provenance.bind(SimpleNamespace(context_label=lambda _run: {
        "complete": True, "sources": [{"kind": "indexed", "recordId": r} for r in read], "unnamedReads": False}))  # type: ignore[arg-type]
    return (await provenance()).label


class _Manager:
    """The store's reads under the manager's names."""

    def __init__(self, store: GraphSkillStore) -> None:
        self._store = store

    async def activate_skill(self, name: str, _session_id: str | None = None) -> Any:  # noqa: ANN401
        return await self._store.get_skill(name)

    async def load_resource(self, _name: str, _path: str) -> str:
        return "text"


class _Files(_Manager):
    async def get_resources(self, _name: str) -> dict[str, str]:
        return {}


class _Records:
    """Which ids the graph still holds, as what; ``held`` None: it can't say."""

    def __init__(self, held: dict[str, str] | None) -> None:
        self._held = held

    async def get_existing_keys(self, collection: str, keys: list[str]) -> set[str]:
        if self._held is None:
            raise RuntimeError("no answer")
        return {k for k in keys if self._held.get(k) == collection}


HELD = _Records({"rec-1": "records", "rec-2": "records"})


async def _read_by_the_answer_of_a_run_that_loads_it(graph: FakeGraphProvider, records: _Records = HELD) -> dict[str, Any]:
    state = _state()
    _ = await RequestSkillManager(_Manager(GraphSkillStore(graph, ORG, "u1")), state, records).activate_skill(NAME)
    return answer_sources_read(state)


def _run_store(graph: FakeGraphProvider, state: dict[str, Any]) -> GraphSkillStore:
    return GraphSkillStore(graph, ORG, "u1", provenance=RequestSkillProvenance(state), run_writes=True)


async def test_the_answer_names_what_the_skill_was_written_from() -> None:
    graph = FakeGraphProvider()
    await _run_store(graph, _state("rec-1", "rec-2")).create_skill(NAME, BY_A_RUN)
    read = await _read_by_the_answer_of_a_run_that_loads_it(graph)
    assert (sorted(read["recordIds"]), read["complete"]) == (["rec-1", "rec-2"], True)


@pytest.mark.parametrize(("held", "named", "whole"), [
    ({"rec-2": "records"}, ["rec-2"], False),
    ({"rec-1": "recordGroups", "rec-2": "records"}, ["rec-1", "rec-2"], True),
    ({}, [], False),
    (None, ["rec-1", "rec-2"], False),
], ids=["one deleted", "a folder", "all deleted", "no answer"])
async def test_a_source_known_to_be_gone_is_not_named(held: dict[str, str] | None, named: list[str], whole: bool) -> None:
    graph = FakeGraphProvider()
    await _run_store(graph, _state("rec-1", "rec-2")).create_skill(NAME, BY_A_RUN)
    read = await _read_by_the_answer_of_a_run_that_loads_it(graph, _Records(held))
    assert (sorted(read["recordIds"]), read["complete"]) == (named, whole)


class _NoContainers(_Records):
    """The records are read; whether an id is a folder's can't be."""

    async def get_existing_keys(self, collection: str, keys: list[str]) -> set[str]:
        if collection != "records":
            raise RuntimeError("no answer")
        return await super().get_existing_keys(collection, keys)


async def test_a_second_look_up_that_fails_loses_no_source() -> None:
    graph = FakeGraphProvider()
    await _run_store(graph, _state("rec-1", "rec-2")).create_skill(NAME, BY_A_RUN)
    read = await _read_by_the_answer_of_a_run_that_loads_it(graph, _NoContainers({"rec-1": "records"}))
    assert (sorted(read["recordIds"]), read["complete"]) == (["rec-1", "rec-2"], False)


async def test_a_look_up_that_fails_once_loses_no_source() -> None:
    state, graph = _state(), FakeGraphProvider()
    await _run_store(graph, _state("rec-1", "rec-2")).create_skill(NAME, BY_A_RUN)
    records = _Records(None)
    manager = RequestSkillManager(_Manager(GraphSkillStore(graph, ORG, "u1")), state, records)
    _ = await manager.activate_skill(NAME)
    records._held = {"rec-1": "records", "rec-2": "records"}
    _ = await manager.activate_skill(NAME)
    read = answer_sources_read(state)
    assert (sorted(read["recordIds"]), read["complete"]) == (["rec-1", "rec-2"], False)


class _Told(LabelLedger):
    labels = True

    def __init__(self) -> None:
        self.untagged_at: list[str] = []

    def untagged(self, where: str) -> None:
        self.untagged_at.append(where)


@pytest.mark.parametrize(("held", "told"), [
    ({"rec-1": "records", "rec-2": "records"}, []), ({"rec-2": "records"}, ["skill_sources"]), (None, ["skill_sources"]),
], ids=["all held", "one deleted", "no answer"])
async def test_the_answers_label_is_told_what_is_not_known(held: dict[str, str] | None, told: list[str]) -> None:
    graph, ledger = FakeGraphProvider(), _Told()
    await _run_store(graph, _state("rec-1", "rec-2")).create_skill(NAME, BY_A_RUN)
    with bind_ledger(ledger):
        _ = await _read_by_the_answer_of_a_run_that_loads_it(graph, _Records(held))
    assert ledger.untagged_at == told


async def test_a_run_that_loads_a_skill_of_a_deleted_record_saves_one_whose_sources_are_not_known() -> None:
    state, graph = _state(), FakeGraphProvider()
    await _run_store(graph, _state("rec-1")).create_skill(NAME, BY_A_RUN)
    _ = await RequestSkillManager(_Manager(GraphSkillStore(graph, ORG, "u1")), state, _Records({})).activate_skill(NAME)
    assert await _whole(state) is False


@pytest.mark.parametrize(("action", "status", "known"), [
    ("create", "success", True), ("edit", "success", True), ("write_file", "success", True), ("remove_file", "success", True),
    ("create", "error", False), ("patch", "success", False), ("versions", "success", False), (None, "success", False),
])
async def test_a_skill_write_that_answers_with_the_runs_own_words_adds_nothing(action: str | None, status: str, known: bool) -> None:
    state = _state("rec-1")
    state["all_tool_results"] = [{"tool_name": "skill_manage", "status": status, "args": {"action": action}}]
    assert await _whole(state) is known


async def test_a_copy_that_leaves_says_it_has_sources_and_not_which() -> None:
    graph = FakeGraphProvider()
    store = GraphSkillStore(graph, ORG, "u1")
    await _run_store(graph, _state("rec-1")).create_skill(NAME, BY_A_RUN)
    skill = await store.get_skill(NAME)
    assert skill is not None
    assert "rec-1" in render_skill_md(skill)
    shared = render_shared_skill_md(skill)
    staged = (await SkillBundleResolver(_Files(store)).resolve(NAME))[0].files["SKILL.md"].decode()  # type: ignore[arg-type]
    for text in (shared, staged):
        assert "rec-1" not in text
        assert content_label(parse_skill_md(text).metadata) == UNKNOWN_LABEL
    assert content_label(parse_skill_md(with_imported_source(shared)).metadata) == UNKNOWN_LABEL


def test_a_copy_of_a_skill_saved_before_labels_says_it_and_a_persons_says_nothing() -> None:
    assert content_label(parse_skill_md(with_imported_source(render_shared_skill_md(parse_skill_md(BY_A_RUN)))).metadata) == UNKNOWN_LABEL
    by_hand = parse_skill_md(BY_HAND)
    assert render_shared_skill_md(by_hand) == render_skill_md(by_hand)
    assert content_label(parse_skill_md(with_imported_source(BY_HAND)).metadata) is None


async def test_a_copy_of_a_skill_written_from_nothing_comes_back_as_such() -> None:
    graph = FakeGraphProvider()
    await _run_store(graph, _state()).create_skill(NAME, BY_A_RUN)
    skill = await GraphSkillStore(graph, ORG, "u1").get_skill(NAME)
    assert skill is not None and skill.metadata.label is not None
    shared = render_shared_skill_md(skill)
    assert content_label(parse_skill_md(with_imported_source(shared)).metadata) is None
    # Only what says all three of it: a label that leaves one open stays not known.
    for label in ({"complete": True, "sources": []}, {**skill.metadata.label, "unnamedReads": True}, {**skill.metadata.label, "complete": False}):
        odd = skill.model_copy(update={"metadata": skill.metadata.model_copy(update={"label": label})})
        assert content_label(parse_skill_md(with_imported_source(render_shared_skill_md(odd))).metadata) == UNKNOWN_LABEL


def test_an_agents_copy_made_before_copies_said_what_they_have_is_not_known() -> None:
    assert content_label(parse_skill_md(with_imported_source(BY_A_RUN)).metadata) == UNKNOWN_LABEL


@pytest.mark.parametrize("claim", ["{complete: true, sources: []}", "{complete: true, sources: [{kind: indexed, recordId: rec-1}]}", "null"])
def test_what_a_package_says_of_its_sources_is_not_taken_over(claim: str) -> None:
    package = BY_HAND.replace("---\n\nBe", f"metadata:\n  agent-loop:\n    label: {claim}\n---\n\nBe")
    assert content_label(parse_skill_md(with_imported_source(package)).metadata) == UNKNOWN_LABEL


async def test_a_skill_with_as_many_sources_as_a_label_holds_is_saved_and_read() -> None:
    ids = [f"0a1b2c3d-0000-4000-8000-{n:012d}" for n in range(MAX_LABEL_SOURCES)]
    graph = FakeGraphProvider()
    await _run_store(graph, _state(*ids)).create_skill(NAME, BY_A_RUN.replace("Be kind.", "\U0001f642" * (MAX_BODY_LENGTH - 10)))
    read = await _read_by_the_answer_of_a_run_that_loads_it(graph, _Records(dict.fromkeys(ids, "records")))
    assert read["recordIds"], "the skill is stored and its sources are named"
    assert len(graph._col("agentSkills")[f"{ORG}_{NAME}"]["content"].encode()) < MAX_RESOURCE_FILE_BYTES


async def test_a_persons_skill_a_run_changed_names_what_the_run_read() -> None:
    graph = FakeGraphProvider()
    await GraphSkillStore(graph, ORG, "u1").create_skill(NAME, BY_HAND)
    await _run_store(graph, _state("rec-1")).update_skill(NAME, BY_HAND.replace("kind", "brief"))
    read = await _read_by_the_answer_of_a_run_that_loads_it(graph)
    assert (read["recordIds"], read["complete"]) == (["rec-1"], True)


async def test_a_persons_skill_and_one_written_from_nothing_add_nothing() -> None:
    for store, text in ((lambda g: GraphSkillStore(g, ORG, "u1"), BY_HAND), (lambda g: _run_store(g, _state()), BY_A_RUN)):
        graph = FakeGraphProvider()
        await store(graph).create_skill(NAME, text)
        read = await _read_by_the_answer_of_a_run_that_loads_it(graph)
        assert (read["recordIds"], read["complete"]) == ([], True)


async def test_a_skill_a_run_wrote_before_labels_is_not_known_to_be_whole() -> None:
    graph = FakeGraphProvider()
    await GraphSkillStore(graph, ORG, "u1").create_skill(NAME, BY_A_RUN)
    assert (await _read_by_the_answer_of_a_run_that_loads_it(graph))["complete"] is False


async def test_a_run_that_loads_and_then_saves_hands_the_sources_on() -> None:
    state = _state()
    graph = FakeGraphProvider()
    await _run_store(graph, _state("rec-1")).create_skill(NAME, BY_A_RUN)
    _ = await RequestSkillManager(_Manager(GraphSkillStore(graph, ORG, "u1")), state, HELD).load_resource(NAME, "a.md")
    stamped = (await RequestSkillProvenance(state)()).label
    assert stamped is not None
    assert [s["recordId"] for s in stamped["sources"]] == ["rec-1"]


@pytest.mark.parametrize("state", [{}, _state("rec-1", calls=("jira__search_issues",))], ids=["no calls kept", "a call that names no record"])
async def test_what_is_not_known_is_never_none(state: dict[str, Any]) -> None:
    stamped = (await RequestSkillProvenance(state)()).label
    assert stamped is not None
    assert (stamped["complete"], stamped["unnamedReads"]) == (False, True)


async def test_a_source_that_is_known_is_named_beside_one_that_is_not() -> None:
    graph = FakeGraphProvider()
    await _run_store(graph, _state("rec-1", calls=("jira__search_issues",))).create_skill(NAME, BY_A_RUN)
    read = await _read_by_the_answer_of_a_run_that_loads_it(graph)
    assert (read["recordIds"], read["complete"]) == (["rec-1"], False)
    # A later save that knows all it read doesn't speak for the text that was there.
    await _run_store(graph, _state("rec-2")).update_skill(NAME, BY_A_RUN.replace("kind", "brief"))
    read = await _read_by_the_answer_of_a_run_that_loads_it(graph)
    assert (sorted(read["recordIds"]), read["complete"]) == (["rec-1", "rec-2"], False)


async def test_more_sources_than_a_label_holds_are_named_as_far_as_it_goes() -> None:
    ids = [f"rec-{n:05d}" for n in range(MAX_LABEL_SOURCES + 1)]
    stamped = (await RequestSkillProvenance(_state(*ids))()).label
    assert stamped is not None
    assert (stamped["complete"], [s["recordId"] for s in stamped["sources"]]) == (False, ids[:-1])


async def test_sources_that_cannot_be_read_are_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_state: object) -> None:
        raise RuntimeError("no")

    monkeypatch.setattr("app.agents.agent_loop.artifact_provenance.request_sources", broken)
    graph = FakeGraphProvider()
    await _run_store(graph, _state("rec-1")).create_skill(NAME, BY_A_RUN)
    skill = await GraphSkillStore(graph, ORG, "u1").get_skill(NAME)
    assert skill is not None
    assert content_label(skill.metadata) == provenance_module.UNKNOWN_LABEL == UNKNOWN_LABEL


async def test_a_label_that_cannot_be_read_is_unknown() -> None:
    graph = FakeGraphProvider()
    await GraphSkillStore(graph, ORG, "u1").create_skill(NAME, BY_HAND.replace("---\n\nBe", "metadata:\n  agent-loop:\n    label: broken\n---\n\nBe"))
    assert (await _read_by_the_answer_of_a_run_that_loads_it(graph))["complete"] is False


async def test_a_stored_text_that_cannot_be_read_is_unknown_once_it_is_saved_again() -> None:
    graph = FakeGraphProvider()
    store = GraphSkillStore(graph, ORG, "u1")
    await store.create_skill(NAME, BY_HAND)
    graph._col("agentSkills")[f"{ORG}_{NAME}"]["content"] = "cut off"
    await store.update_skill(NAME, BY_HAND)
    assert (await _read_by_the_answer_of_a_run_that_loads_it(graph))["complete"] is False


async def test_what_the_answers_before_the_turn_used_counts() -> None:
    state = {**_state(), "sources_given": {"recordIds": ["rec-1"], "complete": True}}
    stamped = (await RequestSkillProvenance(state)()).label
    assert stamped is not None
    assert [s["recordId"] for s in stamped["sources"]] == ["rec-1"]
    state["sources_given"]["complete"] = False
    assert await _whole(state) is False


async def test_a_sub_agents_reads_count_and_one_that_failed_is_unknown() -> None:
    state = _state("rec-1", calls=("internal_exploration_agent",))
    stamped = (await RequestSkillProvenance(state)()).label
    assert stamped is not None
    assert [s["recordId"] for s in stamped["sources"]] == ["rec-1"]
    state["all_tool_results"][0]["status"] = "error"
    assert await _whole(state) is False


async def _manager_of(graph: FakeGraphProvider, state: dict[str, Any]) -> LedgerSkillManager:
    """The manager a run of the person reads the catalog, the list and the search through."""
    origins = SkillOrigins()
    store = GraphSkillStore(graph, ORG, "u1", origins=origins, provenance=RequestSkillProvenance(state), run_writes=True)
    manager = SkillManager(store=store, index=SemanticSkillIndex(None), tracker=GraphUsageTracker(graph, ORG, "u1", visible=store.can_see))
    await manager.start()
    return LedgerSkillManager(manager, origins, state=state)


async def _seen_skill(graph: FakeGraphProvider, kind: str) -> None:
    by_hand = GraphSkillStore(graph, ORG, "u1")
    if kind == "a run's":
        await _run_store(graph, _state("rec-1")).create_skill(NAME, BY_A_RUN)
    elif kind == "a run's from before":
        await by_hand.create_skill(NAME, BY_A_RUN)
    else:
        await by_hand.create_skill(NAME, BY_HAND)
        if kind == "a person's a run changed":
            await _run_store(graph, _state("rec-1")).update_skill(NAME, BY_HAND.replace("description: d", "description: brief"))
        elif kind == "a text that can't be read":
            graph._col("agentSkills")[f"{ORG}_{NAME}"]["content"] = "cut off"


SECOND = BY_A_RUN.replace(NAME, "second")


@pytest.mark.parametrize("how", ["catalog", "list", "search"])
@pytest.mark.parametrize(("kind", "named", "whole"), [
    ("a run's", ["rec-1"], True), ("a person's a run changed", ["rec-1"], True), ("a run's from before", [], False),
    ("a text that can't be read", [], False), ("a person's", [], True),
])
async def test_a_skill_counts_the_descriptions_its_run_was_shown(kind: str, named: list[str], whole: bool, how: str) -> None:
    graph, state = FakeGraphProvider(), _state()
    await _seen_skill(graph, kind)
    manager = await _manager_of(graph, state)
    shown = manager.catalog_snapshot() if how == "catalog" else await (manager.list_skills() if how == "list" else manager.search(""))
    assert len(shown) == 1
    await manager.create("second", SECOND)
    label = content_label((await manager.get_skill("second")).metadata)
    assert label is not None
    assert ([s["recordId"] for s in label["sources"]], label["complete"]) == (named, whole)
    assert is_source_free(label) is (kind == "a person's")


async def test_a_record_read_and_a_description_not_known_make_a_list_that_is_not_whole() -> None:
    graph, state = FakeGraphProvider(), _state("rec-2")
    await _seen_skill(graph, "a run's from before")
    _ = (await _manager_of(graph, state)).catalog_snapshot()
    label = (await RequestSkillProvenance(state)()).label
    assert label is not None
    assert ([s["recordId"] for s in label["sources"]], label["complete"]) == (["rec-2"], False)


async def test_a_request_that_does_not_say_what_it_was_shown_is_not_known() -> None:
    state = _state("rec-1")
    del state[SHOWN_SKILLS_STATE]
    label = (await RequestSkillProvenance(state)()).label
    assert label is not None
    assert ([s["recordId"] for s in label["sources"]], label["complete"]) == (["rec-1"], False)


async def test_a_skill_nobody_read_from_the_store_is_not_known() -> None:
    assert SkillOrigins().texts("unheard-of") == [None]


async def test_what_the_learning_after_a_run_is_shown_counts_for_its_candidates() -> None:
    graph, state = FakeGraphProvider(), _state()
    await _seen_skill(graph, "a run's")
    manager = await _manager_of(graph, state)
    # Learning is off: only that the catalog it would be given was counted.
    assert await manager.learn_from_execution(object()) == []
    await manager.queue_candidate(SkillCandidate(candidate_id="c1", name="second", description="d", body="b", created_at="now"))
    [queued] = await manager.get_pending_candidates()
    assert queued.label is not None
    assert [s["recordId"] for s in queued.label["sources"]] == ["rec-1"]


class _Changed:
    """A person's manager; the skill changes once, while a file of it is read."""

    def __init__(self, manager: LedgerSkillManager, graph: FakeGraphProvider, how: str) -> None:
        self._manager, self._graph, self._how = manager, graph, how

    def __getattr__(self, item: str) -> Any:  # noqa: ANN401
        return getattr(self._manager, item)

    async def _made_again(self, record: str, file: str) -> None:
        by_hand = GraphSkillStore(self._graph, ORG, "u1")
        await by_hand.delete_skill(NAME)
        await _run_store(self._graph, _state(record)).create_skill(NAME, BY_A_RUN, resources={"a.md": file})
        # Never made in the millisecond of the first.
        self._graph._col("agentSkills")[f"{ORG}_{NAME}"]["createdAtTimestamp"] += 1000

    async def _while(self, read: Any) -> Any:  # noqa: ANN401
        how, self._how = self._how, ""
        edited = _run_store(self._graph, _state("rec-2"))
        if how in ("edited before", "twice"):
            await edited.update_skill(NAME, BY_A_RUN.replace("kind", "brief"), {"a.md": "file two"})
        content = await read()
        if how == "edited after":
            await edited.update_skill(NAME, BY_A_RUN.replace("kind", "brief"), {"a.md": "file two"})
        elif how == "made again":
            await self._made_again("rec-2", "file two")
        elif how == "twice":
            await self._made_again("rec-1", "file three")
        elif how == "deleted":
            await GraphSkillStore(self._graph, ORG, "u1").delete_skill(NAME)
        return content

    async def load_resource(self, name: str, path: str) -> Any:  # noqa: ANN401
        return await self._while(lambda: self._manager.load_resource(name, path))

    async def get_resources(self, name: str) -> Any:  # noqa: ANN401
        return await self._while(lambda: self._manager.get_resources(name))


@pytest.mark.parametrize("read", ["one", "all", "the skill"])
@pytest.mark.parametrize("durable", [False, True])
@pytest.mark.parametrize(("how", "file", "named"), [
    ("edited before", "file two", ["rec-2", "rec-3"]), ("edited after", "file two", ["rec-2", "rec-3"]),
    ("made again", "file two", ["rec-2", "rec-3"]), ("twice", "file three", ["rec-1", "rec-3"]), ("deleted", None, ["rec-3"]),
])
async def test_a_file_of_a_skill_that_changed_meanwhile_is_refused_and_can_be_read_again(
    how: str, file: str | None, named: list[str], read: str, durable: bool, caplog: pytest.LogCaptureFixture,
) -> None:
    state, graph = {**_state(), SKILL_LABELS_STATE: []}, FakeGraphProvider()
    await _run_store(graph, _state("rec-3")).create_skill(NAME, BY_A_RUN, resources={"a.md": "file one"})
    changed = _Changed(await _manager_of(graph, _state()), graph, how)
    held = _Records(dict.fromkeys(("rec-1", "rec-2", "rec-3"), "records"))
    manager: Any = (LabelledSkillManager if durable else RequestSkillManager)(changed, state, held)
    staged: dict[str, bytes] = {}

    async def given() -> tuple[str | None, str | None]:
        """The error and the file's text."""
        if read == "all":
            try:
                return None, (await manager.get_resources(NAME))["a.md"]
            except RegistryError as exc:
                return str(exc), None
        if read == "one":
            data = (await LoadSkillResourceTool(manager).execute(NAME, "a.md")).data
            return data.get("error"), data.get("content")
        data = (await LoadSkillTool(manager, materializer=StagingSkillMaterializer(staged)).execute(NAME)).data
        assert ("body" in data) is ("error" not in data)
        return data.get("error"), staged[f"skills/{NAME}/a.md"].decode() if staged else None

    def named_and_whole() -> tuple[list[str], bool]:
        if not durable:
            sources = answer_sources_read(state)
            return sorted(sources["recordIds"]), sources["complete"]
        labels = [entry["label"] for entry in state[SKILL_LABELS_STATE]]
        return sorted({s["recordId"] for label in labels for s in label["sources"]}), all(label["complete"] for label in labels)

    with caplog.at_level(logging.DEBUG):
        refused, text = await given()
    assert refused is not None and text is None
    contents = ("file one", "file two", "file three", "Be kind", "Be brief")
    assert not any(content in refused for content in contents)
    if caplog.records:  # a refusal may log nothing, which the helper takes for a silenced logger
        assert_not_logged(caplog.records, *contents)
    assert ("can't be read right now; try again shortly" in refused) is (how != "deleted")
    assert named_and_whole() == (["rec-3"], True), "the run was given nothing of what the skill is by now"

    error, text = await given()
    assert (error is not None, text) == (file is None, file)
    assert named_and_whole() == (named, True)


@pytest.mark.parametrize("durable", [False, True])
async def test_a_file_of_a_skill_nobody_changed_adds_nothing(durable: bool) -> None:
    state, graph = {**_state(), SKILL_LABELS_STATE: []}, FakeGraphProvider()
    store = GraphSkillStore(graph, ORG, "u1")
    await store.create_skill(NAME, BY_HAND, resources={"a.md": "before"})
    manager = (LabelledSkillManager if durable else RequestSkillManager)(_Files(store), state, HELD)
    _ = await manager.load_resource(NAME, "a.md")
    _ = await manager.get_resources(NAME)
    assert (state[SKILL_LABELS_STATE], await _whole(state)) == ([], True)


@pytest.mark.parametrize("read", ["one", "all"])
@pytest.mark.parametrize("durable", [False, True])
async def test_a_file_of_a_skill_nobody_changed_names_its_sources_once(read: str, durable: bool) -> None:
    state, graph = {**_state(), SKILL_LABELS_STATE: []}, FakeGraphProvider()
    await _run_store(graph, _state("rec-1")).create_skill(NAME, BY_A_RUN, resources={"a.md": "text"})
    manager = (LabelledSkillManager if durable else RequestSkillManager)(_Files(GraphSkillStore(graph, ORG, "u1")), state, HELD)
    _ = await (manager.load_resource(NAME, "a.md") if read == "one" else manager.get_resources(NAME))
    labels = [entry["label"] for entry in state[SKILL_LABELS_STATE]] if durable else manager._named
    assert [[s["recordId"] for s in label["sources"]] for label in labels] == [["rec-1"]]


@pytest.mark.parametrize("read", ["one", "all"])
@pytest.mark.parametrize("can_note", [True, False])
async def test_a_pin_by_version_names_the_sources_of_the_skill_whose_files_it_gives(read: str, can_note: bool) -> None:
    """Such a pin names no content: a skill made again at its version is served in the place of the one pinned."""
    state, graph = {**_state(), **({SKILL_LABELS_STATE: []} if can_note else {})}, FakeGraphProvider()
    by_hand = GraphSkillStore(graph, ORG, "u1")
    await by_hand.create_skill(NAME, BY_HAND, resources={"a.md": "before"})
    pins = PinnedSkills(graph, ORG, None, viewers=("u1",))  # type: ignore[arg-type]
    pinned = PinnedSkillManager(_Manager(by_hand), pins, {NAME: legacy_skill_pin_digest(NAME, "1.0.0")})
    await pinned.prime()
    await by_hand.delete_skill(NAME)
    await _run_store(graph, _state("rec-2")).create_skill(NAME, BY_A_RUN, resources={"a.md": "after"})
    manager = LabelledSkillManager(pinned, state, HELD)  # type: ignore[arg-type]

    async def given() -> str | bytes:
        return await manager.load_resource(NAME, "a.md") if read == "one" else (await manager.get_resources(NAME))["a.md"]

    if not can_note:
        with pytest.raises(RegistryError, match="can't be used until"):
            _ = await given()
        return
    assert await given() == "after"
    assert [[s["recordId"] for s in entry["label"]["sources"]] for entry in state[SKILL_LABELS_STATE]] == [["rec-2"]]


@pytest.mark.parametrize(("parts", "whole"), [
    (SOURCE_FREE_PARTS, True), ({"identity"}, True), (None, False), (set(), False),
    ({"identity", "project_instructions"}, False), ({"identity", "selected_nodes"}, False), ({given_part("identity")}, False),
    ({"identity", "a part nobody listed"}, False),
], ids=["all that are known", "one", "it does not say", "none", "a project's", "folders", "an agent's", "a new one"])
@pytest.mark.parametrize("durable", [False, True])
async def test_only_a_prompt_whose_every_part_is_known_makes_a_list_that_is_whole(parts: Any, whole: bool, durable: bool) -> None:  # noqa: ANN401
    state = _state("rec-1")
    del state[PROMPT_PARTS_STATE]
    if parts is not None:
        state[PROMPT_PARTS_STATE] = parts
    label = await _durable_label(state, "rec-1") if durable else (await RequestSkillProvenance(state)()).label
    assert label is not None
    assert ([s["recordId"] for s in label["sources"]], label["complete"]) == (["rec-1"], whole)


async def test_the_learning_counts_the_persons_own_skills_where_the_run_saw_its_agents_alone() -> None:
    graph, state = FakeGraphProvider(), _state()
    await _seen_skill(graph, "a run's")
    await GraphSkillStore(graph, ORG, "u1").create_skill("assigned", BY_HAND.replace(NAME, "assigned"))
    whole = await _manager_of(graph, state)
    manager = LedgerSkillManager(ScopedSkillManager(whole._manager, {"assigned"}), whole._origins, state=state)
    assert [m.name for m in manager.catalog_snapshot()] == ["assigned"]
    label = (await RequestSkillProvenance(state)()).label
    assert label is not None and is_source_free(label)
    _ = await manager.learn_from_execution(object())
    label = (await RequestSkillProvenance(state)()).label
    assert label is not None
    assert [s["recordId"] for s in label["sources"]] == ["rec-1"]


async def test_a_text_is_read_when_a_skill_is_saved_and_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    graph, state = FakeGraphProvider(), _state()
    await _seen_skill(graph, "a run's")
    loop_thread, read = threading.get_ident(), []

    def counted(text: str, **kwargs: Any) -> Any:  # noqa: ANN401
        read.append(threading.get_ident() != loop_thread)
        return parse_skill_md(text, **kwargs)

    monkeypatch.setattr(provenance_module, "parse_skill_md", counted)
    manager = await _manager_of(graph, state)
    _ = manager.catalog_snapshot(), await manager.list_skills()
    assert read == []
    first, again = await RequestSkillProvenance(state)(), await RequestSkillProvenance(state)()
    assert first.label == again.label
    assert first.label is not None and [s["recordId"] for s in first.label["sources"]] == ["rec-1"]
    assert read == [True], "in another thread"


@pytest.mark.parametrize(("call", "whole"), [
    ("schedule_find", False), ("schedule_update", False), ("schedule_delete", False), ("schedule_create", True),
])
async def test_the_request_of_a_schedule_is_not_known(call: str, whole: bool) -> None:
    state = _state("rec-1", calls=(call,))
    assert await _whole(state) is whole
    label = (await RequestSkillProvenance(state)()).label
    assert label is not None and [s["recordId"] for s in label["sources"]] == ["rec-1"]


_LOOKED_BEFORE = {"previous_conversations": [
    {"role": "user_query", "content": "What do I have planned?"},
    {"role": "bot_response", "content": "One.", "tool_results": [{"tool_name": "schedule_find", "status": "success"}]},
]}


@pytest.mark.parametrize(("chat", "whole"), [({}, True), (_LOOKED_BEFORE, False), ({"this_run_files_only": True}, False)],
                         ids=["its first turn", "an earlier answer", "earlier turns it is not given"])
@pytest.mark.parametrize("durable", [False, True])
async def test_only_the_first_turn_of_a_chat_can_name_all_its_sources(chat: dict[str, Any], whole: bool, durable: bool) -> None:
    state = {**_state("rec-1"), "sources_given": {"recordIds": ["rec-2"], "complete": True}, **chat}
    label = await _durable_label(state, "rec-1", "rec-2") if durable else (await RequestSkillProvenance(state)()).label
    assert label is not None and label["complete"] is whole
    assert [s["recordId"] for s in label["sources"]] == ["rec-1", "rec-2"]


async def test_a_skill_shown_while_a_save_reads_the_others_counts_for_the_next_save(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two calls of one turn: the words that are saved were written before the other call answered."""
    graph, state = FakeGraphProvider(), _state()
    await _seen_skill(graph, "a run's")
    await _run_store(graph, _state("rec-2")).create_skill("second", SECOND)
    manager, reading, go_on = await _manager_of(graph, state), threading.Event(), threading.Event()
    manager._shown(["second"])

    def waits(text: str, **kwargs: Any) -> Any:  # noqa: ANN401
        reading.set()
        assert go_on.wait(30)
        return parse_skill_md(text, **kwargs)

    monkeypatch.setattr(provenance_module, "parse_skill_md", waits)
    save = asyncio.create_task(RequestSkillProvenance(state)())
    try:
        assert await asyncio.to_thread(reading.wait, 30)
        _ = await manager.activate_skill(NAME)
    finally:
        go_on.set()
    first, after = (await save).label, (await RequestSkillProvenance(state)()).label
    assert first is not None and after is not None
    assert [s["recordId"] for s in first["sources"]] == ["rec-2"]
    assert [s["recordId"] for s in after["sources"]] == ["rec-1", "rec-2"]


async def test_a_text_that_was_changed_since_counts_as_it_was_shown() -> None:
    graph, state = FakeGraphProvider(), _state()
    await _seen_skill(graph, "a run's")
    manager = await _manager_of(graph, state)
    _ = manager.catalog_snapshot()
    graph._col("agentSkills")[f"{ORG}_{NAME}"]["content"] = BY_HAND
    _ = await manager.list_skills()
    label = (await RequestSkillProvenance(state)()).label
    assert label is not None and [s["recordId"] for s in label["sources"]] == ["rec-1"]


async def _with_a_disabled_one(graph: FakeGraphProvider) -> None:
    """A skill the catalog leaves out and a list by status shows."""
    await _seen_skill(graph, "a run's")
    text = graph._col("agentSkills")[f"{ORG}_{NAME}"]["content"]
    await GraphSkillStore(graph, ORG, "u1").update_skill(NAME, text, status=SkillStatus.DISABLED)


@pytest.mark.parametrize(("called", "listed"), [("skills_list", True), ("skill_search", True), ("load_skill", False)])
async def test_a_list_from_before_a_restart_counts_for_what_is_saved_after_it(called: str, listed: bool) -> None:
    graph, state = FakeGraphProvider(), _state()
    await _with_a_disabled_one(graph)
    manager = await _manager_of(graph, state)
    assert manager.catalog_snapshot() == []
    sessions = SessionSourceLedger()
    sessions.apply([journal_event(1, "tool.intent", {"invocationId": "i1", "toolId": f"pipeshub@skills/{called}"})])
    await _ListedSkills(SimpleNamespace(manager=manager), sessions, "run-1").restore([])  # type: ignore[arg-type]
    label = (await RequestSkillProvenance(state)()).label
    assert label is not None
    assert [s["recordId"] for s in label["sources"]] == (["rec-1"] if listed else [])


@pytest.mark.parametrize(("called", "whole"), [("skills_list", False), ("skill_search", False), ("load_skill", True)])
async def test_a_skill_deleted_after_a_list_that_named_it_is_not_known_after_a_restart(called: str, whole: bool) -> None:
    graph, state = FakeGraphProvider(), _state()
    await _seen_skill(graph, "a run's")
    await GraphSkillStore(graph, ORG, "u1").delete_skill(NAME)
    manager = await _manager_of(graph, state)
    sessions = SessionSourceLedger()
    sessions.apply([journal_event(1, "tool.intent", {"invocationId": "i1", "toolId": f"pipeshub@skills/{called}"})])
    await _ListedSkills(SimpleNamespace(manager=manager), sessions, "run-1").restore([])  # type: ignore[arg-type]
    assert await _whole(state) is whole


async def test_a_list_that_cannot_be_read_again_is_not_known() -> None:
    class Down:
        async def list_skills(self) -> None:
            raise RuntimeError("no answer")

    state = _state()
    await LedgerSkillManager(Down(), SkillOrigins(), state=state).count_listed()
    assert await _whole(state) is False


@pytest.mark.parametrize(("turns", "listed"), [
    (None, False), ([{"role": "user_query", "content": "q"}], False),
    ([{"role": "bot_response", "tool_results": [{"tool_name": "load_skill"}, "?"]}], False),
    ([{"role": "bot_response", "tool_results": [{"tool_name": "skills_list"}]}], True),
    ([{"role": "bot_response", "tool_results": [{"tool_name": "skill_search"}]}], True),
])
def test_an_earlier_turn_that_listed_the_skills_is_seen(turns: list[dict[str, Any]] | None, listed: bool) -> None:
    assert _listed_in(turns) is listed


class _SlowRecords(_Records):
    """Answers once ``open`` is set; the look-ups numbered in ``failing`` get no answer."""

    def __init__(self, held: dict[str, str], failing: tuple[int, ...] = ()) -> None:
        super().__init__(held)
        self.open, self._failing, self._asked = asyncio.Event(), failing, 0

    async def get_existing_keys(self, collection: str, keys: list[str]) -> set[str]:
        self._asked += 1
        fails = self._asked in self._failing
        await self.open.wait()
        await asyncio.sleep(0)
        if fails:
            raise RuntimeError("no answer")
        return await super().get_existing_keys(collection, keys)


async def _use(manager: RequestSkillManager, read: str) -> object:
    if read == "the skill":
        return await manager.activate_skill(NAME)
    return await (manager.load_resource(NAME, "a.md") if read == "one" else manager.get_resources(NAME))


@pytest.mark.parametrize("read", ["one", "all", "the skill"])
@pytest.mark.parametrize("failing", [(), (1,), (2,), (3,)])
async def test_loads_at_the_same_time_name_every_source(failing: tuple[int, ...], read: str) -> None:
    state, graph = _state(), FakeGraphProvider()
    await _run_store(graph, _state("rec-1", "rec-2")).create_skill(NAME, BY_A_RUN, resources={"a.md": "text"})
    records = _SlowRecords({"rec-1": "records"}, failing)
    manager = RequestSkillManager(_Files(GraphSkillStore(graph, ORG, "u1")), state, records)
    records.open.set()
    _ = await asyncio.gather(*(_use(manager, read) for _ in range(6)))
    answer = answer_sources_read(state)
    assert answer["complete"] is False
    # rec-2 is gone from the graph; a load whose look-up fails can't tell, and names both.
    assert set(answer["recordIds"]) == ({"rec-1", "rec-2"} if failing else {"rec-1"})
    label = (await RequestSkillProvenance(state)()).label
    assert label is not None and label["complete"] is False
    assert {s["recordId"] for s in label["sources"]} == set(answer["recordIds"])


@pytest.mark.parametrize("read", ["one", "all", "the skill"])
async def test_a_load_gives_nothing_before_its_sources_are_named_and_a_cancelled_one_takes_none_away(read: str) -> None:
    state, graph = _state(), FakeGraphProvider()
    await _run_store(graph, _state("rec-1")).create_skill(NAME, BY_A_RUN, resources={"a.md": "text"})
    records = _SlowRecords({"rec-1": "records"})
    manager = RequestSkillManager(_Files(GraphSkillStore(graph, ORG, "u1")), state, records)
    cancelled, kept = (asyncio.create_task(_use(manager, read)) for _ in range(2))
    for _ in range(20):
        await asyncio.sleep(0)
    assert records._asked > 0 and not cancelled.done() and not kept.done()
    cancelled.cancel()
    records.open.set()
    assert await kept is not None
    with pytest.raises(asyncio.CancelledError):
        _ = await cancelled
    assert (answer_sources_read(state)["recordIds"], answer_sources_read(state)["complete"]) == (["rec-1"], True)
