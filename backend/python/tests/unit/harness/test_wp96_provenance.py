"""WP-96 (WP96-PORT, WP96-DECL, WP96-FLOW, WP96-REPLAY, WP96-CITE, WP96-BOUND): ADR-RUN-01 D3 in PipesHub runs.

Every tool result is recorded with its provenance by the tool port (``x.pipeshub.provenance.recorded``) and the
session's ``ProvenanceLedger`` is the one store the flow guard, the answer's citations and audit read. A tool
source cannot declare a tool without a rule, and the port refuses a granted tool without one. An older run's
results are replayed from its outcomes and citation deltas as before (WP-62, WP-83 keep passing). Links into a
repository the session fetched publicly, at the fetched commit, are cited as the files they name, and a child's
sources are narrowed before they are bounded (WP-81) because ``CitationJournal`` offers no other way.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.agents.agent_loop.web_tool_adapter import accumulate_web_records
from app.harness.assembly.tool_sources import SourcedTool
from app.harness.citations import EVENT as CITATIONS_EVENT
from app.harness.citations import CitationJournal
from app.harness.contracts.generated.pipeshub.event_catalog import EVENT_MODELS
from app.harness.engines.answer import EngineAnswer
from app.harness.engines.child_result import EngineChildResult
from app.harness.engines.repository_citations import cite_repository_links
from app.harness.labels import (
    SessionSourceLedger,
    call_provenance,
    citation_provenance,
    citation_sources,
    own_work_label,
)
from app.harness.repositories import TOOL_ID as REPOSITORY_ID
from app.harness.tool_provenance import connector_rule, platform_rule
from app.utils.chat_helpers import CitationRefMapper
from app.utils.tool_handlers import ToolHandlerRegistry
from app.web.addresses import web_addresses
from harness_core.contracts import validate_contract
from harness_core.contracts.generated.sink import SinkDescriptor
from harness_core.effects.flow import FlowGuardedPolicy, FlowRule
from harness_core.effects.types import ToolEffect, ToolExecution
from harness_core.gateway.endpoint import (  # pyright: ignore[reportPrivateUsage]
    _CitingCatalog,
)
from harness_core.journal.types import NewEvent
from harness_core.kernel.core.messages import ToolCall
from harness_core.kernel.durable import ToolContext, classify_tool_effect
from harness_core.provenance.repository import RepositoryTree
from harness_core.provenance.rules import (
    CONNECTOR_RULE,
    MCP_RULE,
    NO_CONTENT_RULE,
    OPAQUE_RULE,
    RECORDS_RULE,
    REPOSITORY_RULE,
    WEB_RULE,
    UndeclaredProvenance,
)
from harness_core.provenance.stamp import PROVENANCE_EVENT, ProvenanceStamp
from harness_core.provenance.types import (
    ConnectorItem,
    MemoryRef,
    RecordRef,
    RepositoryRef,
    ResultProvenance,
    SkillSourceRef,
    WebPage,
    provenance_from_wire,
)
from harness_core.testing.contracts.source_ledger import Stream
from harness_core.tools.base import ParameterType, Tag, ToolParameter
from harness_core.tools.decorators import tool
from harness_core.tools.durable_port import RegistryToolPort
from harness_core.tools.registry import ToolRegistry
from harness_core.tools.toolset import ToolsetBuilder
from tests.unit.harness.engines.test_source_ledger import (
    DIGEST,
    SEARCH_ID,
    TOOL_NAMES,
    WEB_ID,
)

if TYPE_CHECKING:
    from pydantic import BaseModel, JsonValue

    from harness_core.provenance.rules import ProvenanceRule

CONTRACTS = Path(__file__).resolve().parents[5] / "contracts" / "harness" / "ext" / "pipeshub" / "events"
ENGINE = "run-engine"
COMMIT = "4f83564c1f0e8596be3f71d78f847a96447a3bdd"
ONYX = RepositoryRef("https://github.com/onyx-dot-app/onyx", COMMIT)
NAMES = {**TOOL_NAMES, REPOSITORY_ID: "repository_fetch"}
_CTX = ToolContext("run1", "org1", "inv-1", "a1", "org1:run1:inv-1")


# ---- the tool port records every result (WP96-PORT) ----


class _Docs:
    @tool(
        path="/tools/docs/search",
        short_description="Search",
        description="Search the docs.",
        parameters=[ToolParameter(name="q", type=ParameterType.STRING, description="Query", required=True)],
    )
    async def search(self, q: str) -> str:
        return f"found {q}"


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    ToolsetBuilder(_Docs(), name="docs", description="Docs", path_prefix="/tools/docs").register_into(registry)
    return registry


async def _cited(call: ToolCall, result: object) -> tuple[NewEvent, ...]:
    del call, result
    delta: dict[str, JsonValue] = {"callId": "c1", "records": {"vr-1": {"id": "rec-1"}}}
    return (NewEvent("x.pipeshub.citations.recorded", delta, critical=False),)


async def test_wp96_port_1_each_result_rides_its_provenance_record() -> None:
    registry = _registry()
    effects = {"docs__search": classify_tool_effect("docs__search", [Tag("category", "read")])}
    stamp = ProvenanceStamp.for_tools(effects, {"docs__search": RECORDS_RULE}, journal=True, sources_of=call_provenance)
    port = RegistryToolPort(registry, effects, present=_cited, provenance=stamp)
    done = await port.execute(ToolCall(id="c1", name="docs__search", arguments={"q": "x"}), _CTX)
    record = done.events[-1]
    assert record.type == PROVENANCE_EVENT
    data = cast("dict[str, Any]", record.data)
    assert (data["invocationId"], data["rule"]) == ("inv-1", "records")
    assert provenance_from_wire(data["provenance"]) == ResultProvenance("principals", "first_party", (RecordRef("rec-1"),))


async def test_wp96_port_1b_a_connector_call_that_went_out_and_failed_says_so_and_asks_no_more() -> None:
    """What approvals read of a failure is unchanged; the record's rule says that its error is not named (``unnamed_reads``)."""
    stamp = ProvenanceStamp({"tracker__get": CONNECTOR_RULE, "mcp__get": MCP_RULE}, journal=True)

    def rule(execution: ToolExecution, name: str = "tracker__get") -> tuple[object, object]:
        data = cast("dict[str, Any]", stamp.stamp(name, "tracker@1/get", "inv-1", execution).events[-1].data)
        return data["rule"], provenance_from_wire(data["provenance"])

    assert rule(ToolExecution("ok", "found")) == ("connector", ResultProvenance("unknown", "first_party", ()))
    for failed in (ToolExecution("error", "Bad credentials", error_code="failed"), ToolExecution("timeout", "late", error_code="timeout"), ToolExecution("error", "no code")):
        assert rule(failed) == ("connector_failed", ResultProvenance("public", "first_party", ()))
    # Refused before it went out: it says so.
    assert rule(ToolExecution("error", "not approved", refused=True)) == ("connector_refused", ResultProvenance("public", "first_party", ()))
    # An MCP server's errors are not known already.
    assert rule(ToolExecution("error", "no", error_code="failed"), "mcp__get")[0] == "mcp"


def test_wp96_port_2_a_granted_tool_without_a_rule_is_refused() -> None:
    registry = _registry()
    effects = {"docs__search": classify_tool_effect("docs__search", [Tag("category", "read")])}
    with pytest.raises(UndeclaredProvenance):
        _ = RegistryToolPort(registry, effects, provenance=ProvenanceStamp({}, journal=True))


# ---- the record always fits its event ----

LONG_LINK = f"https://example.com/?q={'x' * 4400}"


def _valid(event: NewEvent) -> dict[str, Any]:
    """The event's data, checked against the contract the journal holds it to."""
    assert event.type == PROVENANCE_EVENT
    model = cast("type[BaseModel]", EVENT_MODELS[PROVENANCE_EVENT].model_fields["data"].annotation)
    _ = validate_contract(model, event.data)
    return cast("dict[str, Any]", event.data)


def _journaled(payload: dict[str, Any]) -> dict[str, JsonValue]:
    """What a web call with this payload journals as its citation state, held to the event's contract."""
    state: dict[str, Any] = {"citation_ref_mapper": CitationRefMapper()}
    web_addresses(state).note_result(payload)
    records = ToolHandlerRegistry.get_handler(payload).extract_records(payload, org_id="org-1")
    accumulate_web_records(state, records)
    for record in records:
        state["citation_ref_mapper"].get_or_create_ref(record["url"])
    delta = CitationJournal(SimpleNamespace(tool_state=state)).delta("c1") or {}
    model = cast("type[BaseModel]", EVENT_MODELS[CITATIONS_EVENT].model_fields["data"].annotation)
    _ = validate_contract(model, delta)
    json.dumps(delta, ensure_ascii=False).encode()
    return delta


def _delta(way: str, *, record: bool = False) -> dict[str, JsonValue]:
    """The citation delta of a call that read ``LONG_LINK``: a page the person or the model named, or a search hit."""
    if way == "fetch":
        payload: dict[str, Any] = {
            "ok": True, "result_type": "url_content", "url": LONG_LINK,
            "blocks": [{"type": "text", "content": f"See https://onyx.app/docs and {LONG_LINK}2 ."}],
        }
    else:
        payload = {
            "ok": True, "result_type": "web_search", "query": "q",
            "web_results": [
                {"title": "Long", "link": LONG_LINK, "snippet": "A hit."},
                {"title": "Short", "link": "https://onyx.app/", "snippet": "Another."},
            ],
        }
    delta = _journaled(payload)
    assert any(LONG_LINK in r["url"] for r in cast("list[dict[str, Any]]", delta["webRecords"]))
    return {**delta, "records": {"vr-1": {"id": "rec-1"}}} if record else delta


async def _served(served_by: str, delta: dict[str, JsonValue], rule: ProvenanceRule = WEB_RULE) -> dict[str, Any]:
    """The record of one call whose citation delta is ``delta``, by the loop's tool port or the Tool Gateway."""
    registry = _registry()
    effects = {"docs__search": classify_tool_effect("docs__search", [Tag("category", "read")])}
    stamp = ProvenanceStamp.for_tools(effects, {"docs__search": rule}, journal=True, sources_of=call_provenance)
    cited = (NewEvent("x.pipeshub.citations.recorded", delta, critical=False),)

    async def present(call: ToolCall, result: object) -> tuple[NewEvent, ...]:
        del call, result
        return cited

    port: Any = (
        RegistryToolPort(registry, effects, present=present, provenance=stamp)
        if served_by == "port"
        else _CitingCatalog(
            RegistryToolPort(registry, effects), cast("Any", SimpleNamespace(record=lambda _id: cited)), stamp
        )
    )
    done = await port.execute(ToolCall(id="c1", name="docs__search", arguments={"q": "x"}), _CTX)
    return _valid(done.events[-1])["provenance"]


def test_the_links_a_page_gave_are_journaled_whole_or_left_out() -> None:
    assert _delta("fetch")["webLinks"] == [{"page": "", "links": ["https://onyx.app/docs"]}]
    short = {"ok": True, "result_type": "url_content", "url": "https://onyx.app/", "blocks": [{"type": "text", "content": f"{LONG_LINK} "}]}
    assert "webLinks" not in _journaled(short)


def test_a_call_whose_address_utf_8_cannot_hold_is_journaled_with_its_numbers_and_says_it_is_incomplete() -> None:
    page = "https://example.com/\ud800"
    block = {"type": "text", "content": "See https://onyx.app/docs"}
    delta = _journaled({"ok": True, "result_type": "url_content", "url": page, "blocks": [block]})
    refs = cast("list[dict[str, str]]", delta["refs"])
    assert [r["url"].split("#")[0] for r in refs] == ["https://example.com/?"] and refs[0]["ref"]
    read = cast("list[dict[str, Any]]", delta["webRecords"])
    assert read and all(record["trimmed"] and "url" not in record for record in read), "never another address"
    assert citation_sources(delta).complete is False


def test_an_address_left_out_for_its_length_leaves_what_was_read_named() -> None:
    """Only the list of links a page offers leaves a long address out: the page and a record keep their entries."""
    delta = _delta("fetch")
    assert LONG_LINK not in json.dumps(delta["webLinks"])
    assert any(LONG_LINK in r["url"] for r in cast("list[dict[str, Any]]", delta["webRecords"]))
    state = {"virtual_record_id_to_result": {"vr-1": {"id": "rec-1", "record_name": "Plan", "weburl": LONG_LINK}}}
    read = CitationJournal(SimpleNamespace(tool_state=state)).delta("c1") or {}
    label = citation_sources(read)
    assert label.complete and [s.record_id for s in label.sources] == ["rec-1"]
    record = cast("dict[str, Any]", read["records"])["vr-1"]
    assert (record["record_name"], record["weburl"]) == ("Plan", LONG_LINK)


@pytest.mark.parametrize("served_by", ["port", "gateway"])
async def test_a_page_whose_address_the_record_cannot_hold_is_a_public_page_without_its_address(served_by: str) -> None:
    assert await _served(served_by, _delta("fetch")) == {"readers": "public", "integrity": "external", "sources": []}


@pytest.mark.parametrize("served_by", ["port", "gateway"])
async def test_a_search_keeps_the_hits_the_record_can_hold(served_by: str) -> None:
    kept = await _served(served_by, _delta("search"))
    assert (kept["readers"], kept["integrity"]) == ("public", "external")
    assert [s["url"].split("#")[0] for s in kept["sources"]] == ["https://onyx.app/"]


@pytest.mark.parametrize("served_by", ["port", "gateway"])
async def test_a_record_read_beside_such_a_page_keeps_its_readers_and_its_name(served_by: str) -> None:
    kept = await _served(served_by, _delta("fetch", record=True))
    assert kept == {
        "readers": "principals", "integrity": "external",
        "sources": [{"kind": "record", "recordId": "rec-1", "recordKind": "indexed"}],
    }


def test_a_page_already_held_to_unknown_readers_stays_unknown_without_its_address() -> None:
    stamp = ProvenanceStamp({"fetch_url": WEB_RULE}, journal=True, sources_of=call_provenance)
    held = ToolExecution(
        "ok", "text", provenance=ResultProvenance("unknown", "external", ()),
        events=(NewEvent("x.pipeshub.citations.recorded", _delta("fetch"), critical=False),),
    )
    data = _valid(stamp.record("fetch_url", WEB_ID, "inv-1", held))
    assert data["provenance"] == {"readers": "unknown", "integrity": "external", "sources": []}


def _of_length(field: str, size: int) -> Any:  # noqa: ANN401 - each SourceRef kind
    text = "x" * size
    url = ("https://e.com/" + text)[:size]
    return {
        "web.url": WebPage(url, "T"),
        "web.fetchedAt": WebPage("https://e.com/", text),
        "repository.url": RepositoryRef(url, COMMIT),
        "repository.path": RepositoryRef("https://e.com/r", COMMIT, text),
        "record.recordId": RecordRef(text),
        "record.publicationId": RecordRef("rec-1", "indexed", text),
        "connector.connector": ConnectorItem(text, "file-1"),
        "connector.externalRecordId": ConnectorItem("DRIVE", text),
        "connector.connectorId": ConnectorItem("DRIVE", "file-1", text),
        "memory.memoryId": MemoryRef(text),
        "skill.name": SkillSourceRef(text),
    }[field]


def _limits() -> dict[str, int]:
    """Every text of a source the contract limits, from the contract itself."""
    schema = json.loads((CONTRACTS / f"{PROVENANCE_EVENT}.schema.json").read_text())
    return {
        f"{source['properties']['kind']['const']}.{name}": spec["maxLength"]
        for source in schema["$defs"].values()
        if "kind" in source["properties"]
        for name, spec in source["properties"].items()
        if "maxLength" in spec
    }


@pytest.mark.parametrize(("field", "limit"), sorted(_limits().items()))
def test_every_text_of_a_source_is_kept_at_its_limit_and_the_source_left_out_above_it(field: str, limit: int) -> None:
    stamp = ProvenanceStamp({"t": RECORDS_RULE}, journal=True)
    execution = ToolExecution("ok", "text")
    whole = ResultProvenance("principals", "first_party", (RecordRef("rec-0"), _of_length(field, limit)))
    assert _valid(stamp.record("t", "a@b/t", "inv-1", execution, whole))["provenance"] == whole.to_wire()
    over = ResultProvenance("principals", "first_party", (RecordRef("rec-0"), _of_length(field, limit + 1)))
    kept = _valid(stamp.record("t", "a@b/t", "inv-1", execution, over))["provenance"]
    assert [s["recordId"] for s in kept["sources"]] == ["rec-0"]
    public = field.split(".")[0] in ("web", "repository")
    assert (kept["readers"], kept["integrity"]) == (("principals", "external") if public else ("unknown", "first_party"))


@pytest.mark.parametrize("source", [
    WebPage("https://e.com/\ud800", "T"), WebPage("ftp://e.com/", "T"), RepositoryRef("https://e.com/r", "main"),
    RecordRef(""),
], ids=["not-encodable", "not-a-web-address", "not-a-commit", "empty"])
def test_a_source_the_contract_refuses_for_another_reason_is_left_out_too(source: Any) -> None:  # noqa: ANN401
    stamp = ProvenanceStamp({"t": WEB_RULE}, journal=True)
    whole = ResultProvenance("public", "external", (source,))
    assert _valid(stamp.record("t", "a@b/t", "inv-1", ToolExecution("ok", ""), whole))["provenance"]["sources"] == []


def test_a_tool_id_the_record_cannot_hold_is_left_empty() -> None:
    stamp = ProvenanceStamp({"t": WEB_RULE}, journal=True)
    assert _valid(stamp.record("t", "x" * 512, "inv-1", ToolExecution("ok", "")))["toolId"] == "x" * 512
    assert _valid(stamp.record("t", "x" * 513, "inv-1", ToolExecution("ok", "")))["toolId"] == ""


# ---- declarations (WP96-DECL) ----


def test_wp96_decl_1_a_tool_source_cannot_declare_a_tool_without_a_rule() -> None:
    field = next(f for f in dataclasses.fields(SourcedTool) if f.name == "provenance")
    assert field.default is dataclasses.MISSING and field.default_factory is dataclasses.MISSING
    with pytest.raises(TypeError):
        _ = cast("Any", SourcedTool)("t", "pipeshub@x/t", None)


@pytest.mark.parametrize(
    ("name", "tool_id", "rule"),
    [
        ("knowledgegraph__search", "pipeshub@knowledgegraph/search", RECORDS_RULE),
        ("internaltools__ask_user_question", "pipeshub@internaltools/ask_user_question", NO_CONTENT_RULE),
        ("dynamic__fetch_url", "web@default/fetch_url", WEB_RULE),
        ("codingsandbox__run_code", "pipeshub@sandbox/run_code", OPAQUE_RULE),
    ],
)
def test_wp96_decl_2_platform_tools_by_what_they_return(name: str, tool_id: str, rule: object) -> None:
    assert platform_rule(name, tool_id) is rule


def test_wp96_decl_3_every_connector_action_has_one_rule() -> None:
    assert connector_rule("jira__create_issue", "jira@inst-1/create_issue") is CONNECTOR_RULE
    assert connector_rule("slack__send_message", "slack@unknown/send_message") is CONNECTOR_RULE
    assert (CONNECTOR_RULE.answered.readers, CONNECTOR_RULE.answered.integrity) == ("unknown", "first_party")
    assert MCP_RULE.failed == MCP_RULE.answered


# ---- the flow guard reads the ledger (WP96-FLOW) ----


def _call(stream: Stream, invocation: str, tool_id: str, labels: dict[str, JsonValue], *, egress: str = "external") -> None:
    _ = stream.add(
        "tool.intent",
        {
            "invocationId": invocation, "toolId": tool_id, "argsDigest": DIGEST, "effect": "read",
            "sink": cast("JsonValue", {"egress": egress, "argsLeaveBoundary": egress == "external"}),
        },
        run_id=ENGINE,
    )
    _ = stream.add("tool.outcome", {"invocationId": invocation, "status": "ok", "labels": labels}, run_id=ENGINE)


def _recorded(stream: Stream, invocation: str, tool_id: str, rule: str, provenance: ResultProvenance) -> None:
    _ = stream.add(
        PROVENANCE_EVENT,
        {"invocationId": invocation, "toolId": tool_id, "rule": rule, "provenance": provenance.to_wire()},
        run_id=ENGINE,
    )


def _fetch_url_decision(stream: Stream) -> str:
    ledger = SessionSourceLedger(tool_names=NAMES)
    ledger.apply(stream.events)
    policy = FlowGuardedPolicy(lambda call, effect: "allow", FlowRule("ask"), ledger, ENGINE)
    effect = ToolEffect(WEB_ID, "read", True, SinkDescriptor(egress="external", args_leave_boundary=True))
    return policy(ToolCall(id="c9", name="dynamic__fetch_url", arguments={"url": "https://onyx.app/"}), effect)


def test_wp96_flow_1_a_recorded_public_clone_keeps_web_reads_unasked_whatever_its_labels() -> None:
    """Run 7's shape on the new design: the record decides, not the outcome's labels (which say nothing here)."""
    stream = Stream()
    stream.admitted(ENGINE)
    for clone in ("clone-1", "clone-2"):
        _call(stream, clone, REPOSITORY_ID, {"integrity": "external"})
        _recorded(stream, clone, REPOSITORY_ID, "repository", ResultProvenance("public", "external", (ONYX,)))
    assert _fetch_url_decision(stream) == "allow"
    label = own_work_label(stream.events, ENGINE, tool_names=NAMES)
    assert (label.complete, label.sources) == (True, frozenset())


def test_wp96_flow_2_a_recorded_unknown_result_holds_web_reads_whatever_its_labels() -> None:
    stream = Stream()
    stream.admitted(ENGINE)
    _call(stream, "mcp-1", WEB_ID, {"integrity": "external", "confidentiality": {"readers": "public", "sources": []}})
    _recorded(stream, "mcp-1", "mcp@srv/read", "mcp", ResultProvenance("unknown", "external", ()))
    assert _fetch_url_decision(stream) == "ask"


def test_wp96_flow_3_a_recorded_private_read_holds_a_web_read_and_names_its_record() -> None:
    stream = Stream()
    stream.admitted(ENGINE)
    _call(stream, "search-1", SEARCH_ID, {"integrity": "internal"}, egress="none")
    _ = stream.add("x.pipeshub.citations.recorded", {"callId": "search-1", "records": {"vr": {"id": "rec-1"}}}, run_id=ENGINE)
    _recorded(stream, "search-1", SEARCH_ID, "records", ResultProvenance("principals", "first_party", (RecordRef("rec-1"),)))
    ledger = SessionSourceLedger(tool_names=NAMES)
    ledger.apply(stream.events)
    assert ledger.source_records(ENGINE) == frozenset({"rec-1"})
    assert _fetch_url_decision(stream) == "ask"


# ---- older runs replay as before (WP96-REPLAY) ----


def test_wp96_replay_1_an_older_run_reads_as_its_outcomes_did() -> None:
    stream = Stream()
    stream.admitted(ENGINE)
    _call(stream, "web-1", WEB_ID, {"integrity": "external"})
    _ = stream.add(
        "x.pipeshub.repository.fetched",
        {"host": "github.com", "repository": "onyx-dot-app/onyx", "bytes": 1, "cached": False, "full": False,
         "commit": COMMIT},
        run_id=ENGINE,
    )
    _call(stream, "clone-1", REPOSITORY_ID, {"integrity": "external", "confidentiality": {"readers": "public", "sources": []}})
    ledger = SessionSourceLedger(tool_names=NAMES)
    ledger.apply(stream.events)
    assert ledger.source_records(ENGINE) == frozenset()
    # Its repository is a source of the run's record, replayed from the fetch's own event.
    assert ONYX in ledger.provenance.citable(ENGINE)
    assert all(not f.recorded for f in ledger.provenance.facts(ENGINE))


def test_wp96_replay_2_a_citation_delta_of_a_recorded_call_is_not_counted_twice() -> None:
    stream = Stream()
    stream.admitted(ENGINE)
    _call(stream, "search-1", SEARCH_ID, {"integrity": "internal"}, egress="none")
    _ = stream.add("x.pipeshub.citations.recorded", {"callId": "search-1", "records": {"vr": {"id": "rec-1"}}}, run_id=ENGINE)
    # The record says the call named nothing private (what the stamp decided): the delta is not read again.
    _recorded(stream, "search-1", SEARCH_ID, "records", ResultProvenance("public", "first_party", ()))
    ledger = SessionSourceLedger(tool_names=NAMES)
    ledger.apply(stream.events)
    assert ledger.source_records(ENGINE) == frozenset()


def test_wp96_replay_3_a_delta_names_web_pages_and_untrusted_records() -> None:
    data: dict[str, JsonValue] = {
        "webRecords": [{"url": "https://onyx.app/", "content": "x"}],
        "records": {"vr": {"id": "rec-1", "connector": "SLACK"}},
    }
    provenance = citation_provenance(data, fetched_at="T")
    assert provenance.readers == "principals" and provenance.integrity == "external"
    assert WebPage("https://onyx.app/", "T") in provenance.sources and RecordRef("rec-1") in provenance.sources


# ---- repository files are cited (WP96-CITE) ----


def _context() -> Any:  # noqa: ANN401 - a stand-in AgentContext
    return SimpleNamespace(tool_state={"citation_ref_mapper": CitationRefMapper()})


class _Fetched:
    """``CitableRepositories``: ONYX fetched publicly, with its tree at the fetched commit."""

    def __init__(self, *fetched: RepositoryRef) -> None:
        self._fetched = fetched

    def fetched(self) -> tuple[RepositoryRef, ...]:
        return self._fetched

    def tree(self, source: RepositoryRef) -> RepositoryTree | None:
        return ONYX_TREE if source.commit == COMMIT else None


ONYX_TREE = RepositoryTree(frozenset({"backend/onyx/main.py"}), frozenset({"backend", "backend/onyx"}))
MAIN_PY = f"https://github.com/onyx-dot-app/onyx/blob/{COMMIT}/backend/onyx/main.py"


def test_wp96_cite_1_a_link_into_the_fetched_tree_becomes_a_source_and_a_branch_link_its_permalink() -> None:
    context = _context()
    text = cite_repository_links(
        f"See [main.py]({MAIN_PY}) and {MAIN_PY}. The [same at main](https://github.com/onyx-dot-app/onyx/blob/main/"
        "backend/onyx/main.py), not [a gone file](https://github.com/onyx-dot-app/onyx/blob/main/x.py).",
        context,
        _Fetched(ONYX),
    )
    assert text.startswith(
        "See [main.py](ref1) and [onyx-dot-app/onyx · backend/onyx/main.py](ref1). The [same at main](ref1)"
    ), text
    assert "blob/main/x.py" in text
    records = context.tool_state["web_records"]
    assert [(r["url"], r["title"], r["sourceKind"]) for r in records] == [
        (MAIN_PY, "onyx-dot-app/onyx · backend/onyx/main.py", "repository")
    ]


def test_wp96_cite_2_the_engine_answer_cites_repository_files() -> None:
    context = SimpleNamespace(tool_state={})
    answer = EngineAnswer(context, lambda: (), _Fetched(ONYX))
    text, citations = answer(f"The app starts in [main.py]({MAIN_PY}).")
    assert len(citations) == 1, text
    metadata = citations[0]["metadata"]
    assert (metadata["webUrl"], metadata["recordName"], metadata["connector"], citations[0]["citationType"]) == (
        MAIN_PY, "onyx-dot-app/onyx · backend/onyx/main.py", "REPOSITORY", "web|repository",
    )
    # Without the ledger's repository, the same link is a plain link and no source.
    _, none = EngineAnswer(SimpleNamespace(tool_state={}), lambda: (), _Fetched())(f"[main.py]({MAIN_PY})")
    assert none == []


def test_wp96_cite_3_a_child_hands_its_repository_sources_to_its_parent() -> None:
    from app.harness.citations import CHILD_SOURCES_KEY

    context = SimpleNamespace(tool_state={}, include_retrieval_context=False)
    link = f"https://github.com/onyx-dot-app/onyx/blob/{COMMIT}/backend"
    out = EngineChildResult(context, lambda: (), _Fetched(ONYX))({"output": f"See [backend]({link})."}, [])
    sources = cast("dict[str, Any]", out[CHILD_SOURCES_KEY])
    # A folder opens the host's tree view at the fetched commit.
    page = f"https://github.com/onyx-dot-app/onyx/tree/{COMMIT}/backend"
    assert [r["url"] for r in sources["webRecords"]] == [page]
    assert [p["url"] for p in sources["refs"]] == [page]


def test_wp96_cite_4_session_repositories_read_the_fetch_listing_from_the_cache(tmp_path: Path) -> None:
    from app.harness.repositories import SessionRepositories
    from harness_core.repos.cache import TREE_FILE, RepositoryCache
    from harness_core.repos.fetch import MIB

    stream = Stream()
    stream.admitted(ENGINE)
    _call(stream, "clone-1", REPOSITORY_ID, {"integrity": "external"})
    _recorded(stream, "clone-1", REPOSITORY_ID, "repository", ResultProvenance("public", "external", (ONYX,)))
    sessions = SessionSourceLedger(tool_names=NAMES)
    sessions.apply(stream.events)
    cache = RepositoryCache(tmp_path / "cache", max_bytes=64 * MIB, max_age_s=3600)
    staged = cache.temporary()
    (staged / "repo.tar").write_bytes(b"x")
    (staged / TREE_FILE).write_text(json.dumps({"files": ["backend/onyx/main.py"], "folders": ["backend"]}))
    _ = cache.put("k", staged, head=COMMIT, ref=None, label="github.com/onyx-dot-app/onyx", public=True)
    repositories = SessionRepositories(sessions.provenance, lambda: cache)
    assert repositories.fetched() == (ONYX,)
    tree = repositories.tree(ONYX)
    assert tree is not None and tree.kind("backend/onyx/main.py") == "file"


# ---- narrowing precedes the bound (WP96-BOUND) ----


def test_wp96_bound_1_citation_journal_offers_no_unbounded_delta() -> None:
    import inspect

    assert "bounded" not in inspect.signature(CitationJournal.delta).parameters
    context = SimpleNamespace(tool_state={"web_records": [{"url": "https://a/", "content": "x"}]})
    seen: list[dict[str, Any]] = []

    def narrow(whole: dict[str, Any]) -> dict[str, Any]:
        seen.append(dict(whole))
        return {"webRecords": []}

    assert CitationJournal(context).cited(narrow) == {"webRecords": []}
    assert seen and seen[0]["webRecords"] == [{"url": "https://a/", "content": "x"}]


def test_wp96_repo_tool_declares_its_rule() -> None:
    from app.harness.repositories import REPOSITORY_FETCH, RepositoryCatalog

    class _Bare:
        def schemas(self) -> list[Any]:
            return [SimpleNamespace(name=REPOSITORY_FETCH)]

        def effect(self, name: str) -> None:
            return None

        def provenance(self, name: str) -> None:
            return None

    with pytest.raises(UndeclaredProvenance):
        _ = RepositoryCatalog(cast("Any", None), cast("Any", _Bare()))
    assert REPOSITORY_RULE.provenance(
        cast("Any", SimpleNamespace(status="ok", claim=None))
    ).readers == "unknown"
    assert ToolExecution("ok", "{}", provenance=ResultProvenance("public", "external", (ONYX,))).public


# ---- the outcome lists the ledger's sources (WP96-OUTCOME) ----


def test_wp96_outcome_1_sources_gathered_are_the_ledgers_by_their_ids() -> None:
    from harness_core.effects.flow import GrantingLedger
    from harness_core.engines.outcome.gathered import gathered_sources
    from harness_core.provenance.types import source_id

    stream = Stream()
    stream.admitted(ENGINE)
    page = WebPage("https://onyx.app/", "T")
    _call(stream, "clone-1", REPOSITORY_ID, {"integrity": "external"})
    _recorded(stream, "clone-1", REPOSITORY_ID, "repository", ResultProvenance("public", "external", (ONYX,)))
    _call(stream, "web-1", WEB_ID, {"integrity": "external"})
    _recorded(stream, "web-1", WEB_ID, "web", ResultProvenance("public", "external", (page,)))
    _call(stream, "search-1", SEARCH_ID, {"integrity": "internal"}, egress="none")
    _recorded(stream, "search-1", SEARCH_ID, "records", ResultProvenance("principals", "first_party", (RecordRef("rec-1"),)))
    sessions = SessionSourceLedger(tool_names=NAMES)
    ledger = GrantingLedger(sessions)
    ledger.apply(stream.events)
    gathered = gathered_sources(ledger, ENGINE)
    assert [g.ref for g in gathered] == [source_id(ONYX), source_id(page), source_id(RecordRef("rec-1"))]
    assert (gathered[0].url, gathered[0].title) == (f"https://github.com/onyx-dot-app/onyx/commit/{COMMIT}", "onyx-dot-app/onyx")
    assert gathered[1].url == "https://onyx.app/" and gathered[2].url is None
    assert gathered_sources(object(), ENGINE) == ()


# ---- approvals follow main #4313: the flow guard is unchanged (WP96-APPROVALS) ----

DRIVE_READ = "drive@inst-1/read_file"
JIRA_WRITE = ToolEffect("jira@inst-2/update_issue", "write", False, SinkDescriptor(egress="external", args_leave_boundary=True))


def _connector_read(stream: Stream, invocation: str, tool_id: str, rule: Any, *, recorded: bool, labels: dict[str, JsonValue]) -> None:  # noqa: ANN401
    """A toolset read whose citation delta names the live item it read; ``recorded``: with the stamp's record, made by
    the rule the tool is declared with (as the port makes it), else as a worker before WP-96 journaled it."""
    delta: dict[str, JsonValue] = {
        "callId": invocation,
        "toolRecords": [{"metadata": {"sourceKind": "live", "connector": "DRIVE", "externalRecordId": "file-1",
                                      "recordId": "live:file-1"}}],
    }
    _call(stream, invocation, tool_id, labels)
    _ = stream.add("x.pipeshub.citations.recorded", delta, run_id=ENGINE)
    if recorded:
        stamp = ProvenanceStamp({"read": rule}, journal=True, sources_of=call_provenance)
        execution = ToolExecution("ok", "x", events=(NewEvent("x.pipeshub.citations.recorded", delta),))
        record = stamp.record("read", tool_id, invocation, execution)
        _ = stream.add(record.type, cast("dict[str, JsonValue]", record.data), run_id=ENGINE)


def _write_decision(stream: Stream) -> tuple[str, bool]:
    ledger = SessionSourceLedger(tool_names=NAMES)
    ledger.apply(stream.events)
    policy = FlowGuardedPolicy(lambda call, effect: "allow", FlowRule("ask", above="private"), ledger, ENGINE)
    decision = policy(ToolCall(id="w1", name="jira__update_issue", arguments={"key": "J-1"}), JIRA_WRITE)
    return decision, ledger.untrusted_read(ENGINE)


def _session(read: tuple[str, Any, dict[str, JsonValue]] | None, *, recorded: bool, private: bool) -> Stream:
    stream = Stream()
    stream.admitted(ENGINE)
    if private:
        _call(stream, "search-1", SEARCH_ID, {"integrity": "internal"}, egress="none")
        _ = stream.add("x.pipeshub.citations.recorded", {"callId": "search-1", "records": {"vr": {"id": "rec-1"}}},
                       run_id=ENGINE)
    if read is not None:
        tool_id, rule, labels = read
        _connector_read(stream, "read-1", tool_id, rule, recorded=recorded, labels=labels)
    return stream


CONNECTOR_READ = (DRIVE_READ, CONNECTOR_RULE, {"integrity": "internal"})
MCP_READ = ("mcp@srv/read", MCP_RULE, {"integrity": "external"})


@pytest.mark.parametrize("private", [False, True], ids=["after-nothing", "after-a-private-read"])
def test_wp96_approvals_1_a_connector_read_then_a_toolset_write_decides_as_before_wp96(private: bool) -> None:
    """Read a Drive file, then update a Jira issue (approvals follow main #4313,
    the flow guard unchanged). With the stamp's record the write is decided exactly as before WP-96, and the
    connector's result taints nothing: no Rule of Two card comes from it."""
    before = _write_decision(_session(CONNECTOR_READ, recorded=False, private=private))
    after = _write_decision(_session(CONNECTOR_READ, recorded=True, private=private))
    assert after == before
    assert after[1] is False


def test_wp96_approvals_2_without_any_read_a_toolset_write_runs() -> None:
    assert _write_decision(_session(None, recorded=True, private=False)) == ("allow", False)


@pytest.mark.parametrize("recorded", [False, True], ids=["before-wp96", "recorded"])
def test_wp96_approvals_3_an_mcp_result_keeps_its_behaviour(recorded: bool) -> None:
    assert _write_decision(_session(MCP_READ, recorded=recorded, private=False)) == ("ask", True)


def test_wp96_outcome_2_a_loop_run_journals_its_gathered_sources_from_the_ledger() -> None:
    """The loop's own outcome (no kernel ledger of its own): its facts from the journal, each call the provenance
    ledger names sources for counted by those sources, journaled once."""
    from app.harness.labels import PipeshubReplay
    from harness_core.engines.outcome.gathered import loop_outcome_events
    from harness_core.engines.outcome.ledger import ledger_from_events
    from harness_core.provenance.ledger import (
        ProvenanceFeed,
        ProvenanceLedger,
        provenance_of,
    )
    from harness_core.provenance.types import source_id

    stream = Stream()
    stream.admitted(ENGINE)
    page = WebPage("https://onyx.app/", "T")
    _call(stream, "web-1", WEB_ID, {"integrity": "external"})
    _recorded(stream, "web-1", WEB_ID, "web", ResultProvenance("public", "external", (page,)))
    _call(stream, "ask-1", "pipeshub@internaltools/ask_user_question", {"integrity": "internal"})
    _recorded(stream, "ask-1", "pipeshub@internaltools/ask_user_question", "no_content", ResultProvenance("public", "first_party", ()))
    fed = ProvenanceFeed(ProvenanceLedger(PipeshubReplay()))
    fed.apply(stream.events)
    assert provenance_of(fed) is fed.provenance
    events = loop_outcome_events(list(fed.provenance.events_of(ENGINE)), ENGINE, fed)
    for event in events:
        _ = stream.add(event.type, cast("dict[str, JsonValue]", event.data), run_id=ENGINE)
    refs = [f.ref for f in ledger_from_events(stream.events, run_id=ENGINE).sources]
    assert refs == [source_id(page), "invocation:ask-1"]
    # Journaled once: nothing is left to record on a later finalize.
    fed.apply(stream.events)
    assert loop_outcome_events(list(fed.provenance.events_of(ENGINE)), ENGINE, fed) == []


@pytest.mark.parametrize(
    "source",
    [
        WebPage("https://example.com/?q=" + "x" * 2048, "T"),
        RepositoryRef("https://github.com/onyx-dot-app/onyx", COMMIT, "docs/" + "x" * 2048 + ".md"),
    ],
    ids=["web", "repository"],
)
def test_wp96_outcome_3_a_source_too_long_for_the_journal_is_counted_and_journaled_once(source: WebPage | RepositoryRef) -> None:
    from app.harness.labels import PipeshubReplay
    from harness_core.engines.outcome.gathered import loop_outcome_events, with_sources
    from harness_core.engines.outcome.ledger import ledger_from_events
    from harness_core.provenance.ledger import ProvenanceFeed, ProvenanceLedger

    stream = Stream()
    stream.admitted(ENGINE)
    _call(stream, "read-1", WEB_ID, {"integrity": "external"})
    _recorded(stream, "read-1", WEB_ID, "web", ResultProvenance("public", "external", (source,)))
    fed = ProvenanceFeed(ProvenanceLedger(PipeshubReplay()))
    fed.apply(stream.events)
    for event in loop_outcome_events(list(fed.provenance.events_of(ENGINE)), ENGINE, fed):
        _ = stream.add(event.type, cast("dict[str, JsonValue]", event.data), run_id=ENGINE)
    fed.apply(stream.events)
    events = list(fed.provenance.events_of(ENGINE))
    live, replayed = with_sources(events, ENGINE, fed), ledger_from_events(events, run_id=ENGINE)
    assert len(live.sources) == 1 and live.sources == replayed.sources
    assert loop_outcome_events(events, ENGINE, fed) == []


# ---- a tool granted mid-run (WP96-LATE) ----


class _Knowledge:
    @tool(
        path="/tools/knowledgegraph/fetch_record",
        short_description="Fetch",
        description="Read whole records.",
        parameters=[ToolParameter(name="record_ids", type=ParameterType.STRING, description="Ids", required=True)],
        tags=[Tag("category", "read")],
    )
    async def fetch_record(self, record_ids: str) -> str:
        return f"read {record_ids}"


def _late_registry() -> ToolRegistry:
    registry = _registry()
    ToolsetBuilder(
        _Knowledge(), name="knowledgegraph", description="Knowledge", path_prefix="/tools/knowledgegraph"
    ).register_into(registry)
    return registry


async def _late_fetch(log: Any = None) -> NewEvent:  # noqa: ANN401 - a HarnessLog
    from app.harness.assembly.assembler import late_effect, late_rule

    registry = _late_registry()
    stamp = ProvenanceStamp(
        {}, journal=True, sources_of=call_provenance, late_rule=lambda name: late_rule(registry, name), log=log
    )
    port = RegistryToolPort(
        registry, {}, present=_cited, provenance=stamp, late=lambda name: late_effect(registry, name), log=log
    )
    done = await port.execute(ToolCall(id="c1", name="knowledgegraph__fetch_record", arguments={"record_ids": "rec-1"}), _CTX)
    return done.events[-1]


async def test_wp96_late_1_a_record_fetch_granted_mid_run_is_recorded_by_the_records_rule(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from harness_core.logs import HarnessLog

    with caplog.at_level("WARNING"):
        record = await _late_fetch(HarnessLog.named("tests.wp96.late"))
    data = cast("dict[str, Any]", record.data)
    assert (record.type, data["rule"]) == (PROVENANCE_EVENT, "records")
    assert provenance_from_wire(data["provenance"]) == ResultProvenance("principals", "first_party", (RecordRef("rec-1"),))
    assert "provenance_undeclared" not in caplog.text


def test_wp96_late_2_every_late_tool_has_the_rule_its_kind_gives() -> None:
    from app.harness.assembly.assembler import late_rule
    from app.harness.assembly.loop import LATE_TOOLS
    from app.harness.assembly.tool_sources import PLATFORM

    registry = _late_registry()
    for name in LATE_TOOLS:
        assert late_rule(registry, name) is platform_rule(name, f"{PLATFORM}@dynamic/{name}") is not None, name
    assert late_rule(registry, "knowledgegraph__fetch_record") is RECORDS_RULE
    # A tool no hook grants mid-run has no late rule: the stamp records it as unknown.
    assert late_rule(registry, "docs__search") is None


def test_wp96_late_3_a_lazy_mcp_tool_is_recorded_by_the_mcp_rule_whatever_its_name() -> None:
    from app.harness.assembly.assembler import late_rule

    lazy = cast("Any", SimpleNamespace(owns=lambda name: name == "knowledgegraph__fetch_record", tool_id=lambda _n: None))
    assert late_rule(_late_registry(), "knowledgegraph__fetch_record", lazy) is MCP_RULE


def test_wp96_late_4_a_name_added_to_the_late_tools_gets_a_rule_with_its_effect(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.harness.assembly import assembler

    registry = _registry()
    assert assembler.late_effect(registry, "docs__search") is None
    assert assembler.late_rule(registry, "docs__search") is None
    monkeypatch.setattr(assembler, "LATE_TOOLS", ("docs__search",))
    assert assembler.late_effect(registry, "docs__search") is not None
    assert assembler.late_rule(registry, "docs__search") is not None


async def test_wp96_late_5_the_turn_that_fetched_a_record_is_labelled_with_it() -> None:
    from app.harness.assembly.tool_sources import PLATFORM

    record = await _late_fetch()
    fetch_id = f"{PLATFORM}@dynamic/knowledgegraph__fetch_record"
    stream = Stream()
    stream.admitted(ENGINE)
    _call(stream, "inv-1", fetch_id, {"integrity": "internal"}, egress="none")
    _ = stream.add("x.pipeshub.citations.recorded", {"callId": "inv-1", "records": {"vr-1": {"id": "rec-1"}}}, run_id=ENGINE)
    data = cast("dict[str, Any]", record.data)
    _recorded(stream, "inv-1", fetch_id, data["rule"], provenance_from_wire(data["provenance"]) or ResultProvenance("unknown", "first_party", ()))
    label = own_work_label(stream.events, ENGINE, tool_names={**NAMES, fetch_id: "knowledgegraph__fetch_record"})
    assert (label.complete, {s.record_id for s in label.sources}) == (True, {"rec-1"})


async def test_wp96_late_6_a_late_tool_the_stamp_cannot_declare_runs_and_is_logged_once_when_admitted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.harness.assembly.assembler import late_effect
    from harness_core.logs import HarnessLog

    registry = _late_registry()
    log = HarnessLog.named("tests.wp96.late")
    # A journal that keeps no provenance records never stamps a result: the gap is still logged, at admission.
    port = RegistryToolPort(
        registry, {}, provenance=ProvenanceStamp({}, journal=False, log=log),
        late=lambda name: late_effect(registry, name), log=log,
    )
    with caplog.at_level("WARNING"):
        for n in (1, 2):
            done = await port.execute(
                ToolCall(id=f"c{n}", name="knowledgegraph__fetch_record", arguments={"record_ids": "rec-1"}), _CTX
            )
            assert done.status == "ok"
    assert caplog.text.count("tools.provenance_undeclared") == 1
