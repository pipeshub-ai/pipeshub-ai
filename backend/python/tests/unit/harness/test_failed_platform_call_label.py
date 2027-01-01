"""What an answer's label says after a platform tool's call that failed."""

from __future__ import annotations

import contextlib
import json
import re
from pathlib import Path
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.entity_search_surface import (
    FIND_RECORDS_TOOL_NAME,
)
from app.agents.actions.knowledge_graph.ops import record_query
from app.agents.agent_loop.artifact_provenance import (
    answer_sources_read,
    request_provenance,
    request_sources,
)
from app.agents.agent_loop.tool_adapter import PipesHubStructuredToolAdapter
from app.config.constants.arangodb import CollectionNames
from app.harness.assembly.tool_sources import PLATFORM
from app.harness.citations import EVENT as CITATIONS_EVENT
from app.harness.gateway.citations import JournalCitationSink
from app.harness.labels import (
    SessionSourceLedger,
    _accounted_call,
    _failed_opaque_calls,
    known_tools,
    marks_unnamed,
)
from app.harness.tool_provenance import platform_rule
from app.models.entities import ArtifactType
from app.services.artifact_registry.access import (
    ARTIFACT_SHARE_GRANT,
    ArtifactNotFoundError,
)
from app.services.artifact_registry.models import Actor
from app.services.artifact_registry.viewer_access import artifact_viewer_access
from app.utils import execute_query
from harness_core.effects.types import ToolExecution
from harness_core.kernel.core.messages import ToolCall
from harness_core.kernel.core.types import ToolResult as CoreToolResult
from harness_core.kernel.durable import ToolContext, classify_tool_effect
from harness_core.provenance.rules import OPAQUE_RULE
from harness_core.provenance.stamp import PROVENANCE_EVENT, ProvenanceStamp
from harness_core.testing.contracts.source_ledger import ATTEMPT, ENGINE, Stream
from harness_core.tools.durable_port import RegistryToolPort
from harness_core.tools.registry import ToolRegistry
from harness_core.tools.tags import TAG_EFFECT_WRITE, TAG_PROVIDER_PLATFORM
from tests.unit.agents.actions.knowledge_graph.test_find_records_clear_answers import (
    Asker,
    field,
)
from tests.unit.agents.actions.knowledge_graph.test_find_records_names_what_it_tells import (
    tracker,
)
from tests.unit.harness.engines.test_named_records import (  # noqa: F401
    ORG,
    OWNER,
    _answers,
    _Turn,
    world,
)
from tests.unit.harness.engines.test_source_ledger import _intent, _outcome

VALUE = "value 4711"
NAME = "sql__execute_sql_query"


async def _asked(monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any]) -> tuple[ToolExecution, Stream]:
    """The chat's SQL tool, called through the run's own tool port against a database that gives ``answer``."""
    client = MagicMock(connect=AsyncMock(), close=AsyncMock(), execute_query_raw=AsyncMock(**answer))
    builder = MagicMock()
    builder.get_client.return_value = client
    monkeypatch.setattr("app.sources.client.postgres.postgres.PostgreSQLClientBuilder.build_from_services", AsyncMock(return_value=builder))
    monkeypatch.setattr(execute_query, "_connector_is_accessible", AsyncMock(return_value=True))
    monkeypatch.setattr(execute_query, "_connector_is_public_only", AsyncMock(return_value=True))
    query = execute_query.create_execute_query_tool(
        config_service=MagicMock(), graph_provider=MagicMock(), org_id="org1", user_id="u1", allowed_connector_ids={"db-1"},
    )
    adapter = PipesHubStructuredToolAdapter(query, "sql", "execute_sql_query", effect=TAG_EFFECT_WRITE, provider=TAG_PROVIDER_PLATFORM)
    registry = ToolRegistry()
    registry.register_tool(adapter)
    [name] = registry.names()
    assert name == NAME
    tool_id = f"{PLATFORM}@sql/execute_sql_query"
    effect = classify_tool_effect(tool_id, registry.tags_for_name(name))
    stamp = ProvenanceStamp.for_tools([name], {name: platform_rule(name, tool_id)}, journal=True)
    port = RegistryToolPort(registry, {name: effect}, provenance=stamp)
    call = ToolCall(id="c1", name=name, arguments={"query": "SELECT amount::int FROM orders", "source_name": "PostgreSQL", "connector_id": "db-1", "reason": "r"})
    done = await port.execute(call, ToolContext("run1", "org1", "inv-1", "a1", "org1:run1:inv-1"))
    stream = Stream()
    _ = stream.add("run.admitted", {"runKind": "interactive", "principalRef": "p_alice"}, run_id=ENGINE, writer="node")
    _intent(stream, ENGINE, "inv-1", tool_id)
    _outcome(stream, ENGINE, "inv-1", done.status)
    for event in done.events:
        _ = stream.add(event.type, cast("dict[str, Any]", dict(event.data)), run_id=ENGINE)
    return done, stream


@pytest.mark.parametrize(("answer", "status"), [
    ({"return_value": (["amount"], [(VALUE,)])}, "ok"),
    ({"side_effect": RuntimeError(f'invalid input syntax for type integer: "{VALUE}"')}, "error"),
], ids=["answered", "failed"])
async def test_an_answer_after_a_query_has_no_whole_label(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any], status: str,
) -> None:
    done, stream = await _asked(monkeypatch, answer)
    assert done.status == status
    assert VALUE in str(done.content)
    ledger = SessionSourceLedger()
    ledger.apply(stream.events)
    # What approvals read of it is unchanged; what it read is not known, whether a record of the call was kept or not.
    assert ledger.label_for(ENGINE).complete is (status == "error")
    assert _failed_opaque_calls(stream.events) is (status == "error")
    assert ledger.every_source(ENGINE, accounted=lambda _: False) is None
    assert _failed_opaque_calls([e for e in stream.events if e.type != PROVENANCE_EVENT]) is (status == "error")


def _unnamed(
    tool_id: str, *, rule: str | None = None, status: str = "error", denied: bool = False,
    pinned: object = None, by: Literal["node", "worker"] = "node", completed: bool = False,
) -> bool:
    stream = Stream()
    _ = stream.add("run.admitted", {"runKind": "interactive", "principalRef": "p_alice"}, run_id=ENGINE, writer="node")
    if pinned is not None:
        _ = stream.add("run.spec_pinned", {"spec": cast("Any", pinned)}, run_id=ENGINE, writer=by)
    _intent(stream, ENGINE, "inv-1", tool_id)
    if denied:
        _ = stream.add("tool.denied", {"invocationId": "inv-1", "rule": "policy"}, run_id=ENGINE)
    _outcome(stream, ENGINE, "inv-1", status)
    if rule is not None:
        provenance: Any = {"readers": "public", "integrity": "first_party", "sources": []}
        _ = stream.add(PROVENANCE_EVENT, {"invocationId": "inv-1", "toolId": tool_id, "rule": rule, "provenance": provenance}, run_id=ENGINE)
    if completed:
        _ = stream.add("run.completed", {"outcome": "answer"}, run_id=ENGINE)
    return _failed_opaque_calls(stream.events)


@pytest.mark.parametrize("tool", ["sql/execute_sql_query", "knowledgegraph/export_records"])
def test_a_call_still_open_when_its_run_ended_counts_unless_it_was_stopped_on_the_loop(tool: str) -> None:
    tool_id = f"{PLATFORM}@{tool}"
    for spec in ({}, {"executor": {"kind": "loop"}}):
        assert not _unnamed(tool_id, status="cancelled", pinned=spec)
        assert _unnamed(tool_id, status="cancelled", pinned=spec, completed=True)
        assert _unnamed(tool_id, status="cancelled", pinned=spec, by="worker"), "not the server's word"
        assert _unnamed(tool_id, status="error", pinned=spec), "one that failed"
    for spec in (None, "x", {"executor": None}, {"executor": {"kind": "engine"}}, {"executor": {"kind": "later"}}):
        assert _unnamed(tool_id, status="cancelled", pinned=spec), spec
        assert not _unnamed(tool_id, status="cancelled", pinned=spec, denied=True), "refused before it ran"


# Whose records are named beside the call's own, whose labels are, and what the web said: known only once those were kept.
NAMED_BESIDE = ("knowledgegraph/lookup_record", "knowledgegraph/search", "knowledgegraph/fetch_record", "skills/load_skill", "memory/recall_memories", "schedules/find", "dynamic/web_search")


@pytest.mark.parametrize("tool", NAMED_BESIDE)
def test_a_call_that_names_what_it_read_counts_only_when_no_record_of_it_was_kept(tool: str) -> None:
    tool_id, engine = f"{PLATFORM}@{tool}", {"executor": {"kind": "engine"}}
    for status in ("error", "timeout"):
        assert _unnamed(tool_id, status=status)
        assert not _unnamed(tool_id, status=status, denied=True)
        # What it named is in the same commit as its record.
        for rule in ("records", "no_content", "web"):
            assert not _unnamed(tool_id, status=status, rule=rule)
    assert _unnamed(tool_id, status="cancelled", pinned=engine, completed=True)
    assert not _unnamed(tool_id, status="cancelled", pinned={})


def test_which_failed_calls_leave_what_a_run_read_unnamed() -> None:
    sql = f"{PLATFORM}@sql/execute_sql_query"
    assert _unnamed(sql) and _unnamed(sql, rule="opaque_failed")
    # A worker from before it said which: it recorded both by the plain rule.
    assert _unnamed(sql, rule="opaque")
    # One that never ran brought nothing.
    assert not _unnamed(sql, rule="opaque_refused") and not _unnamed(sql, denied=True)
    assert not _unnamed(f"{PLATFORM}@coding_sandbox/run_code", status="cancelled")
    # Nor did one whose results are accounted for by other means, or that only answers from its arguments or in its own words.
    for tool_id in ("coding_sandbox/run_code", "agents/coding_agent", "artifacts/get_artifact_content", "calculator/evaluate_expression"):
        for rule in (None, "opaque_failed", "opaque") if "/run_code" in tool_id or "agents/" in tool_id or "artifacts/" in tool_id else (None,):
            assert not _unnamed(f"{PLATFORM}@{tool_id}", rule=rule), (tool_id, rule)


@pytest.mark.parametrize("tool_id", [None, "pipeshub@later/a_new_tool", "jira@main/search", "no id at all"])
def test_a_failed_call_whose_tool_nobody_can_tell_names_nothing(tool_id: str | None) -> None:
    """No record of it was kept. Without an intent there isn't even a tool's id."""
    stream, ledger = Stream(), SessionSourceLedger()
    _ = stream.add("run.admitted", {"runKind": "interactive", "principalRef": "p_alice"}, run_id=ENGINE, writer="node")
    _ = stream.add(CITATIONS_EVENT, {"skillLabels": [marks_unnamed(ATTEMPT)]}, run_id=ENGINE, attempt_id=ATTEMPT)
    ledger.apply(stream.events)
    assert not ledger.unnamed_reads(ENGINE)
    if tool_id is not None:
        _intent(stream, ENGINE, "inv-1", tool_id)
    _ = stream.add("tool.outcome", {"invocationId": "inv-1", "status": "error"}, run_id=ENGINE, attempt_id=ATTEMPT)
    ledger = SessionSourceLedger()
    ledger.apply(stream.events)
    assert ledger.unnamed_reads(ENGINE)
    assert ledger.every_source(ENGINE, accounted=lambda _: False) is None


@pytest.mark.parametrize("beside", [None, "a call that failed"])
async def test_a_tool_the_model_made_up_never_ran_and_leaves_what_the_run_read_named(beside: str | None) -> None:
    """It leaves an outcome, and a record that nothing was read; a call that failed beside it still counts."""
    port = RegistryToolPort(ToolRegistry(), {}, provenance=ProvenanceStamp({}, journal=True))
    done = await port.execute(ToolCall(id="c1", name="sql__made_up", arguments={}), ToolContext("run1", "org1", "inv-1", "a1", "org1:run1:inv-1"))
    assert done.status == "error"
    turn = _Turn(run_id="run-1")
    await turn.sub_agent("internal_exploration_agent", "knowledgegraph__search", reads=["rec-open"])
    for name, events in [("sql__made_up", done.events), *([(NAME, ())] if beside is not None else [])]:
        call, invocation = turn.asked(name, f"{PLATFORM}@{name.replace('__', '/')}")
        turn.state["all_tool_results"].append({"tool_name": name, "status": "error"})
        await turn.answered(call, error=True)
        _outcome(turn.stream, "run-1", invocation, "error")
        for event in events:
            _ = turn.stream.add(event.type, {**dict(event.data), "invocationId": invocation}, run_id="run-1")
    assert _failed_opaque_calls(turn.stream.events) is (beside is not None)
    turn.state["all_tool_results"] = []
    _ = turn.asked("coding_agent")
    turn.worked("run_code")
    # Without the record of the refusal, the run's files would be of nobody knows what.
    assert request_sources(turn.state) == (None if beside is not None else {"rec-open"})
    turn.stream.events = [e for e in turn.stream.events if e.type != PROVENANCE_EVENT]
    assert _failed_opaque_calls(turn.stream.events)


def test_a_record_tells_a_call_that_failed_from_one_that_never_ran() -> None:
    stamp = ProvenanceStamp({NAME: OPAQUE_RULE}, journal=True)

    def rule(execution: ToolExecution) -> object:
        return cast("dict[str, Any]", stamp.stamp(NAME, "t", "inv-1", execution).events[-1].data)["rule"]

    assert rule(ToolExecution("ok", "found")) == "opaque"
    assert rule(ToolExecution("error", "x", error_code="failed")) == rule(ToolExecution("timeout", "x", error_code="timeout")) == "opaque_failed"
    assert rule(ToolExecution("error", "not approved", refused=True)) == rule(ToolExecution("error", "bad arguments", error_code="invalid_call")) == "opaque_refused"
    # One that says neither why it failed nor that it was refused may have run.
    assert rule(ToolExecution("error", "x")) == rule(ToolExecution("timeout", "x")) == "opaque_failed"


@pytest.mark.parametrize(("ending", "recorded"), [
    ({}, "opaque_failed"), ({"error_code": "a_code_nobody_knows"}, "opaque_failed"), ({"error_code": "timeout"}, "opaque_failed"),
    ({"denied": True}, "opaque_refused"), ({"error_code": "invalid_call"}, "opaque_refused"),
], ids=["no code", "an unknown code", "out of time", "refused by a hook", "called in a way it does not take"])
async def test_only_a_call_known_to_be_refused_is_recorded_as_one_that_never_ran(
    monkeypatch: pytest.MonkeyPatch, ending: dict[str, Any], recorded: str,
) -> None:
    registry = ToolRegistry()
    registry.register_tool(PipesHubStructuredToolAdapter(
        execute_query.create_execute_query_tool(config_service=MagicMock(), graph_provider=MagicMock(), org_id="org1", user_id="u1", allowed_connector_ids={"db-1"}),
        "sql", "execute_sql_query", effect=TAG_EFFECT_WRITE, provider=TAG_PROVIDER_PLATFORM,
    ))
    tool_id = f"{PLATFORM}@sql/execute_sql_query"
    port = RegistryToolPort(
        registry, {NAME: classify_tool_effect(tool_id, registry.tags_for_name(NAME))}, provenance=ProvenanceStamp({NAME: OPAQUE_RULE}, journal=True),
    )
    result = CoreToolResult.model_construct(**{**CoreToolResult(tool_call_id="c1", name=NAME, content="x", is_error=True).__dict__, **ending})
    monkeypatch.setattr(port._executor, "call_tool", AsyncMock(return_value=result))
    done = await port.execute(ToolCall(id="c1", name=NAME, arguments={}), ToolContext("run1", "org1", "inv-1", "a1", "org1:run1:inv-1"))
    assert cast("dict[str, Any]", done.events[-1].data)["rule"] == recorded


def test_a_call_whose_worker_died_counts_though_no_record_of_it_was_kept() -> None:
    """The next attempt settles it with an outcome alone (``_settle_dead_effects``)."""
    assert _unnamed(f"{PLATFORM}@sql/execute_sql_query", status="error") and _unnamed(f"{PLATFORM}@sql/execute_sql_query", status="timeout")


@pytest.mark.parametrize(("answer", "error"), [
    ({"return_value": (["amount"], [(VALUE,)])}, False),
    ({"side_effect": RuntimeError(f'invalid input syntax for type integer: "{VALUE}"')}, True),
], ids=["answered", "failed"])
async def test_a_later_answer_does_not_say_it_names_all_after_a_query(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any], error: bool,
) -> None:
    done, _ = await _asked(monkeypatch, answer)
    turn = _Turn(run_id="run-0")
    call, invocation = turn.asked(NAME, f"{PLATFORM}@sql/execute_sql_query")
    turn.state["all_tool_results"].append({"tool_name": NAME, "status": "error" if error else "success"})
    await turn.answered(call, error=error)
    _outcome(turn.stream, "run-0", invocation, done.status)
    for event in done.events:
        _ = turn.stream.add(event.type, {**dict(event.data), "invocationId": invocation}, run_id="run-0")
    # Code in the same chat: what makes a worker list what reached an answer at all.
    await turn.sub_agent("coding_agent", "run_code")
    assert not await _answers(turn), "the run that asked"
    later = _Turn(stream=turn.stream, run_id="run-1")
    assert not await _answers(later), "the run after it"


FILES = [(call, table, when) for call in ("failed", "ok") for table in ("no record", "an open table record", "a closed table record") for when in ("same attempt", "new attempt", "the run after")]


@pytest.mark.parametrize("kept", [False, True], ids=["no record", "a record"])
@pytest.mark.parametrize("ending", ["error", "timeout", "cancelled"])
@pytest.mark.parametrize("tool", ["lookup_record", "search"])
async def test_a_file_made_after_a_search_nobody_kept_a_record_of_opens_for_its_maker_only(
    world: tuple[Any, Any], tool: str, ending: str, *, kept: bool,  # noqa: F811
) -> None:
    """With a record, what the search had named by then was kept beside it, so the file has all its sources."""
    graph, files = world
    turn = _Turn(run_id="run-1")
    await turn.sub_agent("internal_exploration_agent", "knowledgegraph__search", reads=["rec-open"])
    _, invocation = turn.asked(f"knowledgegraph__{tool}", f"{PLATFORM}@knowledgegraph/{tool}")
    _outcome(turn.stream, "run-1", invocation, ending)
    if kept:
        record = {"readers": "public", "integrity": "first_party", "sources": []}
        _ = turn.stream.add(PROVENANCE_EVENT, {
            "invocationId": invocation, "toolId": f"{PLATFORM}@knowledgegraph/{tool}", "rule": "records", "provenance": cast("Any", record),
        }, run_id="run-1")
    if ending == "cancelled":
        # Still open when its run ended, on nobody knows what: the file is of the run after it.
        turn = _Turn(stream=turn.stream, run_id="run-2")
    turn.state["all_tool_results"] = []
    _ = turn.asked("coding_agent")
    turn.worked("run_code")
    assert request_sources(turn.state) == ({"rec-open"} if kept else None)
    made = await files.register(
        actor=OWNER, name="report.md", artifact_type=ArtifactType.DOCUMENT, mime_type="text/markdown", content=b"report", conversation_id="conv-1",
    )
    await files.record_derivation(output_artifact_id=made.artifact_id, output_version=1, provenance=request_provenance(turn.state, task_id="t"))
    graph.add_user("carol")
    graph.access.user("carol", ORG)
    graph.access.grant(made.artifact_id, user="carol")
    await graph.batch_create_edges([{
        "from_id": "carol", "from_collection": "users", "to_id": made.artifact_id, "to_collection": CollectionNames.RECORDS.value,
        "role": "READER", "type": "USER", "grantedVia": ARTIFACT_SHARE_GRANT,
    }], CollectionNames.PERMISSION.value)
    graph.add_record("rec-open", org_id=ORG, readers=("owner", "carol"))
    assert await files.get_content(actor=OWNER, artifact_id=made.artifact_id) == b"report"
    status = (await artifact_viewer_access(graph).decide(Actor(org_id=ORG, user_id="carol"), [made.artifact_id])).get(made.artifact_id)
    assert (status == "readable") is kept
    with contextlib.nullcontext() if kept else pytest.raises(ArtifactNotFoundError):
        _ = await files.get_content(actor=Actor(org_id=ORG, user_id="carol"), artifact_id=made.artifact_id)


@pytest.mark.parametrize(("call", "table", "when"), FILES, ids=[", ".join(f) for f in FILES])
async def test_a_file_made_after_a_query_opens_for_its_maker_only(
    monkeypatch: pytest.MonkeyPatch, world: tuple[Any, Any], call: str, table: str, when: str,  # noqa: F811
) -> None:
    graph, files = world
    failed = call == "failed"
    done, _ = await _asked(monkeypatch, {
        **({"side_effect": RuntimeError(f'invalid input syntax for type integer: "{VALUE}"')} if failed else {"return_value": (["amount"], [(VALUE,)])}),
    })
    turn = _Turn(run_id="run-1")
    await turn.sub_agent("coding_agent", "run_code")
    if table != "no record":
        await turn.sub_agent("internal_exploration_agent", "knowledgegraph__search", reads=["rec-table"])
    asked, invocation = turn.asked(NAME, f"{PLATFORM}@sql/execute_sql_query")
    turn.state["all_tool_results"].append({"tool_name": NAME, "status": "error" if failed else "success"})
    await turn.answered(asked, error=failed)
    _outcome(turn.stream, "run-1", invocation, done.status)
    for event in done.events:
        _ = turn.stream.add(event.type, {**dict(event.data), "invocationId": invocation}, run_id="run-1")
    if when == "new attempt":
        turn.state["all_tool_results"] = []
    if when == "the run after":
        _ = await _answers(turn)
        turn = _Turn(stream=turn.stream, run_id="run-2")
    _ = turn.asked("coding_agent")
    turn.worked("run_code")
    made = await files.register(
        actor=OWNER, name="report.md", artifact_type=ArtifactType.DOCUMENT, mime_type="text/markdown", content=b"report", conversation_id="conv-1",
    )
    await files.record_derivation(output_artifact_id=made.artifact_id, output_version=1, provenance=request_provenance(turn.state, task_id="t"))
    graph.add_user("carol")
    graph.access.user("carol", ORG)
    graph.access.grant(made.artifact_id, user="carol")
    await graph.batch_create_edges([{
        "from_id": "carol", "from_collection": "users", "to_id": made.artifact_id, "to_collection": CollectionNames.RECORDS.value,
        "role": "READER", "type": "USER", "grantedVia": ARTIFACT_SHARE_GRANT,
    }], CollectionNames.PERMISSION.value)
    graph.add_record("rec-table", org_id=ORG, readers=("owner", *(["carol"] if table == "an open table record" else [])))
    said = f"request_sources={request_sources(turn.state)}"
    # A share of the chat gives a reader the edge to every file of it that this finds readable, whatever becomes of the
    # answer beside it; its own route then serves it.
    status = (await artifact_viewer_access(graph).decide(Actor(org_id=ORG, user_id="carol"), [made.artifact_id])).get(made.artifact_id)
    try:
        _ = await files.get_content(actor=Actor(org_id=ORG, user_id="carol"), artifact_id=made.artifact_id)
        served = True
    except ArtifactNotFoundError:
        served = False
    assert (status == "readable", served) == (False, False), said


VECTOR = json.loads((Path(__file__).resolve().parents[5] / "contracts/harness/vectors/accounted-tools.json").read_text())


def test_the_tools_accounted_for_by_other_means_are_the_ones_the_contract_lists() -> None:
    """Asked of every tool of the release's own registry too: one added later counts as not accounted for."""
    from app.agents.registry.toolset_registry import get_toolset_registry

    listed = {*VECTOR["tools"].values(), *VECTOR["subAgents"]}
    assert all(_accounted_call(tool_id) for tool_id in listed)
    assert not any(_accounted_call(tool_id) for tool_id in VECTOR["notAccounted"])
    registry = get_toolset_registry()
    registry.auto_discover_toolsets()
    accounted = set()
    for key in registry.list_toolsets():
        for tool in (registry.get_toolset_metadata(key, serialize=False) or {}).get("tools", []):
            name = tool["name"] if isinstance(tool, dict) else str(tool)
            group = {"artifactmanager": "artifacts", "codingsandbox": "coding_sandbox", "databasesandbox": "database_sandbox", "datecalculator": "date_calculator", "imagegenerator": "image_generator"}.get(key, key)
            tool_id = f"{PLATFORM}@{group}/{name}"
            if _accounted_call(tool_id):
                accounted.add(tool_id)
    assert accounted and accounted <= listed


def test_every_tool_the_labels_know_is_accounted_for_only_when_the_contract_lists_it() -> None:
    """One added to the labels' tables later counts until it is listed."""
    known = frozenset[str]().union(*known_tools())
    assert {name for name in known if _accounted_call(f"{PLATFORM}@builtin/{name}")} == known & VECTOR["tools"].keys()


def test_only_tools_whose_refusals_were_read_answer_in_their_own_words() -> None:
    """``public_error`` text is built from the call's own arguments, so such a call counts as one that never ran. A new use belongs on
    this list only once its text was read for that."""
    app = Path(__file__).resolve().parents[3] / "app"
    used = {str(p.relative_to(app)) for p in app.rglob("*.py") if re.search(r"(?<![\w])public_error\(", p.read_text())} - {"agents/agent_loop/public_error.py"}
    assert used == {f"agents/actions/code_graph/{name}.py" for name in ("code_graph", "diff_impact", "neighbours", "path", "query", "read", "search", "semantic")}


def test_only_code_whose_texts_were_read_says_itself_that_a_call_was_not_valid() -> None:
    """The same of ``invalid_call``: each text was read. It holds the call's own arguments and the run's own source ids, or, for a
    record's download link, of a record the run has named by then."""
    root = Path(__file__).resolve().parents[3]
    code = re.compile(r"""["']invalid_call["']|\bINVALID_CALL\b""")
    used = {str(p.relative_to(root)) for top in ("app", "harness_core") for p in (root / top).rglob("*.py") if code.search(p.read_text())}
    assert used == {
        *(f"app/agents/actions/{name}.py" for name in ("artifacts/artifacts", "dashboards/tools", "knowledge_graph/knowledge_graph")),
        *(f"app/agents/actions/knowledge_graph/ops/{name}.py" for name in ("__init__", "search", "time_range", "timeline")),
        *(f"app/agents/agent_loop/{name}.py" for name in ("public_error", "schedule_tool", "tool_adapter", "tool_approvals")),
        *(f"app/harness/{name}.py" for name in ("assembly/plan", "memory_asks", "schedules")),
        *(f"harness_core/{name}.py" for name in (
            "contracts/generated/common", "contracts/generated/enums", "kernel/agent/tool_loop", "kernel/session_tools", "memories/forget_tool", "memories/recall_tool",
            "memories/tool", "provenance/stamp", "tools/durable_port", "tools/executor",
        )),
    }


@pytest.mark.parametrize("held", ["an attached spreadsheet", "a sheet of a collection"])
@pytest.mark.parametrize("ending", ["error", "ok"])
async def test_a_table_made_of_a_record_keeps_the_record_s_name_when_its_query_fails(held: str, ending: str) -> None:
    """A query over the run's own table brings nothing new: what filled the table is named by how it reached the run."""
    turn = _Turn(run_id="run-0")
    if held == "an attached spreadsheet":
        # `attachment_resolver` puts what came with the question into the state before the first call.
        turn.worked(reads=["rec-sheet"])
    else:
        await turn.sub_agent("internal_exploration_agent", "knowledgegraph__search", reads=["rec-sheet"])
    call, invocation = turn.asked("database_sandbox__execute_sqlite", f"{PLATFORM}@database_sandbox/execute_sqlite")
    turn.state["all_tool_results"].append({"tool_name": "database_sandbox__execute_sqlite", "status": "error" if ending == "error" else "success"})
    await turn.answered(call, error=ending == "error")
    _outcome(turn.stream, "run-0", invocation, ending)
    assert not _failed_opaque_calls(turn.stream.events)
    assert request_sources(turn.state) == {"rec-sheet"}


@pytest.mark.parametrize("through", ["the loop", "the gateway"])
@pytest.mark.parametrize("ends", ["error", "ok"])
async def test_a_record_query_that_failed_after_it_began_to_read_leaves_the_answer_not_whole(
    monkeypatch: pytest.MonkeyPatch, ends: str, through: str,
) -> None:
    """Its failure alone closes nothing, as that of any tool that names its records: only the mark it leaves does, so the
    mark has to reach the journal and the answer's own list with a call that failed too."""
    ask, graph = Asker(monkeypatch), tracker()
    turn = _Turn(run_id="run-0", **ask.state, graph_provider=graph)
    if ends == "error":
        monkeypatch.setattr(record_query, "run_record_query", AsyncMock(side_effect=record_query.QueryNotRunnable("too broad")))
    call, invocation = turn.asked(FIND_RECORDS_TOOL_NAME, f"{PLATFORM}@knowledgegraph/find_records")
    ok, _ = await record_query.execute_find_records(turn.state, where=[field("priority", "HIGH")], limit=0)
    assert ok is (ends == "ok")
    turn.state["all_tool_results"].append({"tool_name": FIND_RECORDS_TOOL_NAME, "status": "success" if ok else "error"})
    if through == "the loop":
        await turn.answered(call, error=not ok)
    else:
        turn.add(JournalCitationSink(turn.state, turn.presenter.citations_for).record(invocation))
    _outcome(turn.stream, "run-0", invocation, ends)

    recorded = [e.data for e in turn.stream.events if e.type == CITATIONS_EVENT]
    assert any("" in cast("list[str]", data.get("knownRecordIds") or []) for data in recorded) is not ok
    assert not _failed_opaque_calls([e for e in turn.stream.events if e.type != "tool.outcome"])
    turn.ledger.apply(turn.stream.events)
    assert (turn.ledger.source_records("run-0") is not None) is ok
    assert answer_sources_read(turn.state)["complete"] is ok
    assert (request_sources(turn.state) is not None) is ok


async def test_a_file_of_the_chat_loop_s_next_turn_names_no_source_after_a_failed_call() -> None:
    """The chat loop without durable runs: the turn that failed, and the next, whose history came with what Node said of it."""
    failed = {"tool_name": NAME, "status": "error"}
    assert request_sources({"org_id": ORG, "user_id": "owner", "all_tool_results": [failed], "virtual_record_id_to_result": {}}) is None
    later = {"org_id": ORG, "user_id": "owner", "all_tool_results": [], "virtual_record_id_to_result": {}, "previous_conversations": [{"role": "user", "content": "q"}]}
    # `failed-platform-call.test.ts` proves that Node sends it so.
    assert request_sources({**later, "sources_given": {"recordIds": [], "complete": False}}) is None
    assert request_sources({**later, "sources_given": {"recordIds": [], "complete": True}}) == frozenset()


@pytest.mark.parametrize(("said", "ok"), [
    ((True, "Login failure: exception in billing. error: failed"), True), ((False, "Too slow: narrow the query."), False),
])
async def test_a_tool_that_says_whether_it_worked_is_taken_at_its_word(said: tuple[bool, str], *, ok: bool) -> None:
    """As ``find_records`` and ``find_co_mentioned_entities`` answer: a title is never read as a failure."""
    adapter = PipesHubStructuredToolAdapter(
        MagicMock(coroutine=AsyncMock(return_value=said), args_schema=None), "knowledgegraph", "find_records", provider=TAG_PROVIDER_PLATFORM,
    )
    done = await adapter.execute()
    assert (done.success, done.data if ok else done.error) == (ok, said[1])


async def test_code_that_shows_a_file_and_exits_1_is_an_answered_call() -> None:
    """Its record has no readers, as for code that exits 0: nothing of a failed call's rule applies to it."""
    from app.agent_loop_lib.sandbox.coding.base import CodeRequest, CodeResult
    from app.agent_loop_lib.sandbox.manager import SandboxManager, SandboxType
    from app.agent_loop_lib.tools.builtin.sandbox.coding_sandbox import (
        CodingSandboxTool,
    )
    from tests.unit.agent_loop_lib.tools.builtin.sandbox.test_coding_sandbox import (
        _CapturingBackend,
    )

    class Exits1(_CapturingBackend):
        async def execute(self, request: CodeRequest) -> CodeResult:
            return CodeResult(stdout=VALUE, stderr="Traceback ...", exit_code=1, language=request.language, duration_ms=1.0)

    manager = SandboxManager()
    manager.register_backend_factory(SandboxType.CODING, Exits1)
    done = await CodingSandboxTool(manager).execute(code="print(open('f').read()); exit(1)", language="python")
    assert done.success and VALUE in str(done.data)
    execution = ToolExecution("ok", str(done.data))
    data = cast("dict[str, Any]", ProvenanceStamp({"run_code": OPAQUE_RULE}, journal=True).stamp("run_code", f"{PLATFORM}@sandbox/run_code", "inv-1", execution).events[-1].data)
    assert (data["rule"], data["provenance"]["readers"]) == ("opaque", "unknown")
