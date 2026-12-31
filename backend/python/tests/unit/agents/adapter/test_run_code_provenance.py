"""OI-B1 (PR1): a `run_code` output records what it was derived from, so SS0 shows it to the viewers who
may read those sources and to nobody else, instead of hiding every one (unknown provenance)."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from app.agent_loop_lib.hooks.middleware.context import ToolCallContext
from app.agents.agent_loop.artifact_provenance import (
    answer_sources_read,
    named_sources,
    note_staged_inputs,
    note_unlabelled_workspace,
    request_provenance,
)
from app.agents.agent_loop.context import AgentContext
from app.agents.agent_loop.sandbox_bridge import (
    _capture_code_artifact,
    _register_and_deliver,
)
from app.models.entities import ArtifactType
from app.services.artifact_registry import Actor, ArtifactRegistryService
from app.services.artifact_registry.models import ArtifactProvenance
from app.services.artifact_registry.viewer_access import ArtifactViewerAccess
from tests.unit.services.artifact_registry.fakes import FakeBlobStore, FakeGraphProvider

ORG = "org-1"
OWNER = Actor(org_id=ORG, user_id="owner")
READER = Actor(org_id=ORG, user_id="reader")
OUTSIDER = Actor(org_id=ORG, user_id="outsider")
SEARCH = {"tool_name": "knowledgegraph__search", "status": "success"}
RUN_CODE = {"tool_name": "run_code", "status": "success"}


def _world(grants: dict[str, set[str]]) -> tuple[ArtifactRegistryService, ArtifactViewerAccess]:
    graph = FakeGraphProvider()
    for user in ("owner", "reader", "outsider"):
        graph.add_user(user)
    for record in ("rec-A", "rec-R"):
        may_open = ("owner", *(user for user, records in grants.items() if record in records))
        graph.add_record(record, org_id=ORG, readers=may_open)
    registry = ArtifactRegistryService(graph, FakeBlobStore())
    access = ArtifactViewerAccess(graph)
    return registry, access


def _context(**tool_state: Any) -> AgentContext:  # noqa: ANN401
    context = AgentContext(
        org_id=ORG, user_id="owner", user_email="o@example.com", logger=MagicMock(),
        retrieval_service=MagicMock(config_service=MagicMock()), conversation_id="conv-1",
    )
    context.tool_state.update(tool_state)
    return context


def _shown(record_id: str) -> dict[str, Any]:
    return {"vr-" + record_id: {"metadata": {"recordId": record_id, "connector": "CONFLUENCE"}}}


async def _run_code_output(context: AgentContext, registry: ArtifactRegistryService, name: str = "chart.png") -> str:
    made = await _register_and_deliver(
        context, registry, [(f"output/{name}", b"bytes of " + name.encode())], {f"output/{name}": name}, None,
        source_tool="/toolsets/coding_sandbox/run_code", code_artifact_id=None, code_artifact_version=None,
    )
    (metadata,) = made
    return metadata.artifact_id


async def test_an_output_of_a_turn_that_read_r_is_shown_to_readers_of_r_only() -> None:
    registry, access = _world({"reader": {"rec-R"}})
    context = _context(virtual_record_id_to_result=_shown("rec-R"), all_tool_results=[SEARCH, RUN_CODE])
    artifact = await _run_code_output(context, registry)
    assert await registry.lineage.sources_of(ORG, [artifact]) == {artifact: frozenset({"rec-R"})}
    assert (await access.decide(READER, [artifact]))[artifact] == "readable"
    assert (await access.decide(OUTSIDER, [artifact]))[artifact] == "denied"


async def test_the_program_of_a_run_is_kept_with_what_it_was_written_from() -> None:
    registry, _ = _world({})
    context = _context(virtual_record_id_to_result=_shown("rec-R"), all_tool_results=[SEARCH, RUN_CODE])
    ctx = ToolCallContext(tool_path="/toolsets/coding_sandbox/run_code", tool_input={"code": "print('quoted from R')", "language": "python"})
    await _capture_code_artifact(context, registry, ctx)
    program = ctx.metadata["code_artifact_id"]
    assert await registry.lineage.sources_of(ORG, [program]) == {program: frozenset({"rec-R"})}


async def test_an_output_with_no_knowledge_inputs_is_shown_to_every_participant() -> None:
    registry, access = _world({})
    artifact = await _run_code_output(_context(all_tool_results=[RUN_CODE]), registry)
    assert await registry.lineage.sources_of(ORG, [artifact]) == {artifact: frozenset()}
    assert (await access.decide(OUTSIDER, [artifact]))[artifact] == "readable"


async def test_a_staged_input_artifact_carries_its_own_sources_through() -> None:
    registry, access = _world({"reader": {"rec-A", "rec-R"}, "outsider": {"rec-R"}})
    source, _ = await registry.register_output(
        actor=OWNER, name="data.csv", artifact_type=ArtifactType.SPREADSHEET, mime_type="text/csv",
        content=b"a,b", conversation_id="conv-1",
    )
    await registry.record_derivation(
        output_artifact_id=source.artifact_id, output_version=1,
        provenance=ArtifactProvenance(version=0, run_id="r", task_id="t", source_record_ids=["rec-A"]),
    )
    context = _context(virtual_record_id_to_result=_shown("rec-R"), all_tool_results=[SEARCH, RUN_CODE])
    note_staged_inputs(context, [{"artifact_id": source.artifact_id, "version": 1}, {"artifact_id": "artifact_4", "version": 0}])
    artifact = await _run_code_output(context, registry)
    assert await registry.lineage.sources_of(ORG, [artifact]) == {artifact: frozenset({"rec-A", "rec-R"})}
    stored = await registry.lineage.provenance_of(artifact)
    assert [(p.artifact_id, p.version) for p in stored[0].input_artifacts] == [(source.artifact_id, 1)]
    assert (await access.decide(READER, [artifact]))[artifact] == "readable"
    assert (await access.decide(OUTSIDER, [artifact]))[artifact] == "denied"


async def test_a_staged_input_of_unknown_provenance_makes_the_output_unknown() -> None:
    registry, access = _world({"reader": {"rec-R"}})
    legacy, _ = await registry.register_output(
        actor=OWNER, name="old.csv", artifact_type=ArtifactType.SPREADSHEET, mime_type="text/csv",
        content=b"x", conversation_id="conv-1",
    )
    context = _context(all_tool_results=[RUN_CODE])
    note_staged_inputs(context, [{"artifact_id": legacy.artifact_id, "version": 1}])
    artifact = await _run_code_output(context, registry)
    assert (await access.decide(READER, [artifact]))[artifact] == "unresolved"


@pytest.mark.parametrize(
    ("tool_state", "why"),
    [
        ({"all_tool_results": [{"tool_name": "jira__search_issues"}, RUN_CODE]}, "a connector action's content names no record"),
        ({"all_tool_results": [{"tool_name": "web_search"}, RUN_CODE]}, "a web fetch is opaque"),
        ({}, "no record of the request's tool calls"),
        (
            {
                "all_tool_results": [SEARCH, RUN_CODE],
                "virtual_record_id_to_result": {"vr": {"metadata": {"recordId": "live:drive:f1", "sourceKind": "live", "connector": "DRIVE", "externalRecordId": "f1"}}},
            },
            "a live file has no record a viewer's access can be decided on",
        ),
    ],
)
async def test_content_nobody_can_name_leaves_the_output_hidden(tool_state: dict[str, Any], why: str) -> None:
    registry, access = _world({"reader": {"rec-R"}})
    context = _context(**tool_state)
    if not tool_state:
        context.tool_state.pop("all_tool_results", None)
    artifact = await _run_code_output(context, registry)
    assert (await access.decide(READER, [artifact]))[artifact] == "unresolved", why


async def test_staged_workspace_files_leave_the_output_hidden() -> None:
    registry, access = _world({})
    context = _context(all_tool_results=[RUN_CODE])
    note_unlabelled_workspace(context)
    artifact = await _run_code_output(context, registry)
    assert (await access.decide(READER, [artifact]))[artifact] == "unresolved"


async def test_the_sources_of_an_answer_and_a_file_are_named_without_copying_what_the_records_say() -> None:
    """A copy of every document read held up all the requests of the process."""
    copies: list[str] = []

    class Text:
        def __str__(self) -> str:
            copies.append("copied")
            return "a row"

    record = {"id": "rec-R", "block_containers": {"blocks": [{"data": Text()}], "block_groups": []}}
    context = _context(
        virtual_record_id_to_result={"vr-R": record}, tool_records=[record], all_tool_results=[SEARCH, RUN_CODE],
    )
    assert answer_sources_read(context.tool_state) == {
        "recordIds": ["rec-R"], "complete": True, "allNamed": True, "callsCounted": True,
    }
    made = request_provenance(context, task_id="t")
    assert (made.source_record_ids, made.named_record_ids) == (["rec-R"], ["rec-R"])
    assert named_sources(context) == {"rec-R"}
    assert copies == []


# ---- what the owner must still be able to open ----


async def _entry(registry: ArtifactRegistryService, artifact_id: str) -> ArtifactProvenance:
    (entry,) = await registry.lineage.provenance_of(artifact_id)
    return entry


async def test_an_opaque_tool_hides_the_rest_but_the_records_read_stay_named() -> None:
    registry, _ = _world({})
    context = _context(
        virtual_record_id_to_result=_shown("rec-R"), all_tool_results=[SEARCH, {"tool_name": "jira__search_issues"}, RUN_CODE],
    )
    entry = await _entry(registry, await _run_code_output(context, registry))
    assert (entry.source_record_ids, entry.named_record_ids) == (None, ["rec-R"])


@pytest.mark.parametrize("sent", [[], [{"role": "user_query", "content": "before"}]])
async def test_a_turn_that_read_nothing_takes_over_the_sources_of_the_answers_before_it(sent: list[dict[str, str]]) -> None:
    """Whether or not their turns are sent with it: its question can carry what they said."""
    registry, access = _world({"reader": {"rec-A"}})
    context = _context(
        all_tool_results=[RUN_CODE],
        history_label={"complete": True, "sources": [{"kind": "indexed", "recordId": "rec-A"}]},
        previous_conversations=sent,
    )
    artifact = await _run_code_output(context, registry)
    entry = await _entry(registry, artifact)
    assert (entry.source_record_ids, entry.named_record_ids) == (["rec-A"], None)
    assert (await registry.resolve(actor=OWNER, ref=artifact)).artifact_id == artifact
    assert [(await access.decide(who, [artifact]))[artifact] for who in (OWNER, READER, OUTSIDER)] == [
        "readable", "readable", "denied",
    ]


async def test_a_report_read_back_as_text_gives_its_sources_to_the_next_one() -> None:
    registry, _ = _world({})
    first, _ = await registry.register_output(
        actor=OWNER, name="first.md", artifact_type=ArtifactType.DOCUMENT, mime_type="text/markdown",
        content=b"a", conversation_id="conv-1",
    )
    await registry.record_derivation(
        output_artifact_id=first.artifact_id, output_version=1,
        provenance=ArtifactProvenance(version=0, run_id="r", task_id="t", source_record_ids=["rec-A"]),
    )
    context = _context(all_tool_results=[{"tool_name": "artifacts__get_artifact_content"}, RUN_CODE])
    note_staged_inputs(context.tool_state, [{"artifact_id": first.artifact_id, "version": 1}])
    entry = await _entry(registry, await _run_code_output(context, registry))
    assert entry.named_record_ids == ["rec-A"]


async def test_a_run_that_reads_as_its_agent_names_nothing_for_the_asker() -> None:
    registry, _ = _world({})
    context = _context(
        virtual_record_id_to_result=_shown("rec-R"), all_tool_results=[SEARCH, RUN_CODE], knowledge_user_id="agent-account",
    )
    entry = await _entry(registry, await _run_code_output(context, registry))
    assert (entry.source_record_ids, entry.named_record_ids) == (["rec-R"], [])
