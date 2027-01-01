"""Confidentiality labels of PipesHub turns and engine work (P2.5a).

The evidence is the run's journal. Each tool call journals what it added to the
citation state with its outcome (``x.pipeshub.citations.recorded``, PA-8) and
the pre-run commit what the run started with, so the records and live items
whose content reached the model are on the stream, read or cited. A label is
complete only when every tool outcome the model saw is accounted for:

- a knowledge tool, whose results are drawn only from the records it puts in
  the citation state;
- a tool whose results carry no record content (asking the user, planning,
  tool disclosure, reading the agent's installed skills; a skill an agent wrote
  brings the label it was written under, journaled with the read as
  ``skillLabels``);
- a web search or page fetch, whose results are public web content (FG2:
  ``fetch_url`` is an unauthenticated GET of a public address, refused for any
  private one whatever the deployment's settings);
- a tool outcome labelled public with no sources (``labels.confidentiality``): a public repository the worker
  fetched with no credential from a public address (WP-83), which anyone may read, as a web page;
- a platform tool that declares its result derived from its own arguments
  (``TAG_OUTPUT_DERIVED``: the calculators, the image generator), which shows
  the model nothing the run had not read already (FLOWTRUST, D3);
- a refusal or a cancellation, which is the harness's own text;
- a child run, whose own label Node joins with this one.

Anything else (connector actions, MCP tools) reached the model
with content nobody can name, and leaves the label incomplete: such a turn is
shown to nobody but its actor. History imported into the session counts by the
label Node derived for it (``x.pipeshub.history.labelled``, UX2); an import
without one is unknown, as is any answer legacy wrote.
Web pages are public and never named. Who may read a source is decided when a
viewer asks, from the platform's permissions, never stored here.
"""

from __future__ import annotations

import dataclasses
import re
from collections import Counter
from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING, Final, Literal, cast

from app.config.constants.arangodb import Connectors, RecordTypes
from app.harness.citations import EVENT as CITATIONS_EVENT
from app.harness.classification import classification_port
from app.harness.knowledge.provenance import untrusted_in
from app.harness.memories import RECALLED_EVENT as MEMORY_RECALLED_EVENT
from app.models.citation_source import LIVE_SOURCE_KIND, is_live_record_id
from harness_core.artifacts.types import MAX_PROVENANCE_SOURCES
from harness_core.effects.flow import ConversationGrants, grants_from_wire
from harness_core.engines.durable.ledger import HARNESS_OUTCOMES
from harness_core.kernel.durable.slots import PRE_RUN_SLOT_PREFIX
from harness_core.kernel.fold import FoldIncompatible, fold_run
from harness_core.memories import MEMORY_LABEL_PREFIX
from harness_core.memories.packet import PACKET_SLOT, gave_passages
from harness_core.provenance.ledger import ProvenanceFact, ProvenanceLedger
from harness_core.provenance.rules import (
    is_failed_connector_call,
    is_failed_opaque_call,
)
from harness_core.provenance.stamp import PROVENANCE_EVENT
from harness_core.provenance.types import (
    NO_ATTRIBUTES,
    NO_CONTENT,
    ConnectorItem,
    Integrity,
    RecordRef,
    RepositoryRef,
    ResultProvenance,
    SourceAttributes,
    WebPage,
    join_all,
)
from harness_core.security.labels import (
    MAX_LABEL_SOURCES,
    AskSource,
    SourceLabel,
    join_labels,
    label_of,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping, Sequence

    from pydantic import JsonValue

    from harness_core.contracts.generated.run_spec import RunSpec
    from harness_core.journal.types import JournalEvent, NewEvent
    from harness_core.kernel.fold import Invocation

ANSWER_EVENT = "x.pipeshub.answer.finalized"
# The repository fetch's record (``app.harness.repositories.FETCHED_EVENT``; that module imports this one).
REPOSITORY_FETCHED_EVENT = "x.pipeshub.repository.fetched"
HISTORY_LABELLED_EVENT = "x.pipeshub.history.labelled"
INHERITED_LABEL_KEY = "inheritedLabel"
INHERITED_GRANTS_KEY = "inheritedGrants"
UNNAMED_READS_KEY = "unnamedReads"
#: The sub-agents that work inside their caller's run, on its state: their calls are on no stream of their own. Any other
#: kind has a run of its own (``child.spawned``) or is a tool nobody declared, and what it read is not known.
SUB_AGENTS: Final = frozenset({"web_agent", "coding_agent", "internal_exploration_agent"})
#: The name under which such a call, or one that read a file of the chat back, says among its ``skillLabels`` whether all
#: it brought is named (``<name>/<call id>``). No skill can have it. A worker that did not look says nothing.
CALL_READ: Final = "harness/call_read"
#: The name under which an attempt says, among its first ``skillLabels``, that it marks whatever it hands the model that
#: no id names. A worker from before it did says nothing.
MARKS_UNNAMED: Final = "harness/marks_unnamed"
#: The name under which a run, right before its answer, lists every record that reached the answer: what no step says of
#: code it ran. It brings the model nothing, so it is no label of what the run was given. No list: not known.
ANSWER_SOURCES: Final = "harness/answer_sources"
#: The name under which a call lists, among its ``skillLabels``, the records its result only counted: it told the model
#: nothing in them, so the answer outlives them (``remember_counted``).
COUNTED: Final = "harness/counted"
#: The name under which a call lists, among its ``skillLabels``, the records the figures of its result rest on
#: (``remember_tallied``). Named here alone, never in ``knownRecordIds``: they count for everyone the answer or a file of
#: it is shown to, as the sources of any entry do, but not for the person who asked, nor for what a deletion takes along.
TALLIED: Final = "harness/tallied"
SourceKind = Literal["indexed", "attachment", "generated", "live"]
ToolKind = Literal["records", "none", "public", "opaque"]


_GENERATING = frozenset(
    {Connectors.CODING_SANDBOX.value, Connectors.DATABASE_SANDBOX.value, Connectors.IMAGE_GENERATION.value}
)
_SKILL_LISTINGS: Final = ("/skills_list", "/skill_search")
_TERMINAL = frozenset({"run.completed", "run.failed", "run.cancelled"})


@dataclass(frozen=True, slots=True, order=True)
class LabelSource:
    """A source as a viewer's access is decided on (``PipeshubCitationSource`` without ``web``, C-18)."""

    kind: SourceKind
    record_id: str = ""
    connector: str = ""
    connector_id: str = ""
    external_record_id: str = ""
    #: The publication through which the record reached the turn (P2.13): only its audience may be shown it.
    publication_id: str = ""
    #: What the edition recorded of it when it was read (``ClassificationPort.record_attributes``); not part of who
    #: may read it, nor on the label's wire.
    attributes: SourceAttributes = dataclasses.field(default=NO_ATTRIBUTES, compare=False)

    def to_wire(self) -> dict[str, str]:
        if self.kind == LIVE_SOURCE_KIND:
            wire = {"kind": self.kind, "connector": self.connector, "externalRecordId": self.external_record_id}
            if self.connector_id:
                wire["connectorId"] = self.connector_id
            return wire
        wire = {"kind": self.kind, "recordId": self.record_id}
        if self.publication_id:
            wire["publicationId"] = self.publication_id
        return wire

    @classmethod
    def from_wire(cls, data: Mapping[str, JsonValue]) -> LabelSource | None:
        kind = data.get("kind")
        if kind == LIVE_SOURCE_KIND:
            connector, external = _text(data, "connector"), _text(data, "externalRecordId")
            if connector is None or external is None:
                return None
            return cls("live", connector=connector, connector_id=_text(data, "connectorId") or "", external_record_id=external)
        record = _text(data, "recordId")
        if kind in ("indexed", "attachment", "generated") and record is not None:
            return cls(cast("SourceKind", kind), record_id=record, publication_id=_text(data, "publicationId") or "")
        return None


TurnLabel = SourceLabel[LabelSource]


def unknown_label() -> TurnLabel:
    return SourceLabel[LabelSource](False, frozenset())


def _text(data: Mapping[str, object], *keys: str) -> str | None:
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def classify_record(record: Mapping[str, object]) -> LabelSource | Literal["web"] | None:
    """A record or citation metadata (snake or camel case) as a source; ``None``: it names nothing checkable."""
    if record.get("sourceKind") == "web" or record.get("origin") == "WEB_SEARCH":
        return "web"
    record_id = _text(record, "recordId", "record_id", "id", "_key")
    connector = _text(record, "connector", "connector_name", "connectorName")
    attributes = classification_port().record_attributes(record, connector)
    if record.get("sourceKind") == LIVE_SOURCE_KIND or is_live_record_id(record_id):
        external = _text(record, "externalRecordId", "external_record_id")
        if connector is None or external is None:
            return None
        return LabelSource(
            "live",
            connector=connector,
            connector_id=_text(record, "connectorId", "connector_id") or "",
            external_record_id=external,
            attributes=attributes,
        )
    if record_id is None:
        return None
    if (connector or "").upper() == Connectors.ATTACHMENTS.value:
        return LabelSource("attachment", record_id=record_id)
    if _text(record, "recordType", "record_type") == RecordTypes.ARTIFACT.value or connector in _GENERATING:
        return LabelSource("generated", record_id=record_id)
    return LabelSource(
        "indexed",
        record_id=record_id,
        publication_id=_text(record, "publicationId", "publication_id") or "",
        attributes=attributes,
    )


def citation_sources(data: Mapping[str, JsonValue]) -> TurnLabel:
    """What one ``x.pipeshub.citations.recorded`` names; incomplete when a record names nothing checkable. A record
    named with attributes and again without them (a bare id) keeps them."""
    found, complete = _found_sources(data)
    own = label_of(_published_wins(found), complete=complete)
    return join_labels([own, *skill_labels(data)])


def own_record_ids(data: Mapping[str, JsonValue]) -> frozenset[str]:
    """The records one ``x.pipeshub.citations.recorded`` names that the reader was given on their own access or
    through a publication, whatever else it holds that names nothing: not a live item."""
    found, _ = _found_sources(data)
    return frozenset(s.record_id for s in found if s.record_id)


def _found_sources(data: Mapping[str, JsonValue]) -> tuple[set[LabelSource], bool]:
    """The sources a citation delta names, and whether every record in it named one."""
    found: dict[LabelSource, LabelSource] = {}
    complete = True
    items: list[object] = []
    records = data.get("records")
    if isinstance(records, dict):
        items.extend(records.values())
    for field in ("toolRecords", "finalResults"):
        value = data.get(field)
        if isinstance(value, list):
            items.extend(value)
    known = data.get("knownRecordIds")
    if isinstance(known, list):
        items.extend({"id": k} for k in known)
    for item in items:
        if not isinstance(item, dict):
            complete = False
            continue
        entry = cast("dict[str, object]", item)
        metadata = entry.get("metadata")
        source = classify_record(cast("dict[str, object]", metadata) if isinstance(metadata, dict) else entry)
        if source is None:
            complete = False
        elif source != "web" and (source not in found or not found[source].attributes):
            found[source] = source
    return set(found.values()), complete


def skill_labels(data: Mapping[str, JsonValue]) -> list[TurnLabel]:
    """The labels of earlier-written content a call handed the model: agent-written skill content (FOLLOWUPS1-1) and
    memories ``recall_memories`` found (ADR-MEM-03 D3). What the run that wrote it had read reached this one too, as a
    recalled memory's sources do. Unreadable: unknown."""
    entries = data.get("skillLabels")
    if not isinstance(entries, list):
        return []
    labels: list[TurnLabel] = []
    for entry in entries:
        if isinstance(entry, dict) and entry.get("skill") in (ANSWER_SOURCES, COUNTED):
            continue
        label = label_from_wire(entry.get("label")) if isinstance(entry, dict) else None
        labels.append(label if label is not None else unknown_label())
    return labels


def _told_beside_figures(events: Iterable[JournalEvent]) -> set[str]:
    """The records the labels of recalled memories, skills and other earlier-written content name in ``events``: what a
    run was given to read, also where a figure of it rests on the same record (``TALLIED``)."""
    labels: list[TurnLabel] = []
    for event in events:
        if event.type == MEMORY_RECALLED_EVENT:
            labels += recalled_labels(event.data)
        elif event.type == CITATIONS_EVENT and isinstance(entries := event.data.get("skillLabels"), list):
            others: list[JsonValue] = [e for e in entries if not (isinstance(e, dict) and e.get("skill") == TALLIED)]
            labels += skill_labels({"skillLabels": others})
    return {s.record_id for label in labels for s in label.sources if s.record_id}


def marks_unnamed(attempt_id: str) -> dict[str, JsonValue]:
    """The entry of an attempt's ``skillLabels`` that says it (``MARKS_UNNAMED``). It names the attempt: what another
    one journaled never stands for it."""
    return {"skill": f"{MARKS_UNNAMED}/{attempt_id}", "label": {"complete": True, "sources": [], UNNAMED_READS_KEY: False}}


def call_said(call_id: str, *, named: bool) -> dict[str, JsonValue]:
    """The entry of a call's ``skillLabels`` that says whether all it brought the run is named (``CALL_READ``)."""
    label: dict[str, JsonValue] = {"complete": True, "sources": [], UNNAMED_READS_KEY: not named}
    return {"skill": f"{CALL_READ}/{call_id}", "label": label}


def answer_sources(records: Collection[str]) -> dict[str, JsonValue] | None:
    """The ``skillLabels`` entry that lists all that reached an answer (``ANSWER_SOURCES``); none when it can't hold it."""
    if len(records) > MAX_LABEL_SOURCES:
        return None
    sources: list[JsonValue] = [{"kind": "indexed", "recordId": rid} for rid in sorted(records)]
    return {"skill": ANSWER_SOURCES, "label": {"complete": True, "sources": sources, UNNAMED_READS_KEY: False}}


def counted_entry(records: Collection[str]) -> dict[str, JsonValue]:
    """The ``skillLabels`` entry that lists the records a call only counted (``COUNTED``), which ``knownRecordIds`` names."""
    sources: list[JsonValue] = [{"kind": "indexed", "recordId": rid} for rid in sorted(records)]
    return {"skill": COUNTED, "label": {"complete": True, "sources": sources, UNNAMED_READS_KEY: False}}


def tallied_entry(records: Collection[str]) -> dict[str, JsonValue]:
    """The ``skillLabels`` entry that lists the records a call's figures rest on (``TALLIED``)."""
    return {**counted_entry(records), "skill": TALLIED}


def counted_in(data: Mapping[str, JsonValue], *, skill: str = COUNTED) -> set[str]:
    """The records one ``x.pipeshub.citations.recorded`` says a call only counted (``counted_entry``), or, under
    ``TALLIED``, that its figures rest on."""
    entries = data.get("skillLabels")
    counted = [e for e in entries if isinstance(e, dict) and e.get("skill") == skill] if isinstance(entries, list) else []
    labels = [label_from_wire(entry.get("label")) for entry in counted]
    return {source.record_id for label in labels if label is not None for source in label.sources if source.record_id}


def _is_sub_agent(tool_id: str) -> bool:
    source, _, name = tool_id.partition("@agents/")
    return source == "pipeshub" and name in SUB_AGENTS


def _calls_said(events: Sequence[JournalEvent], run_id: str, invocations: Iterable[str | None]) -> bool:
    """Whether each of ``invocations`` said it itself (``CALL_READ``): what one says never stands for another, also
    where a provider gives two calls one id. One the run's fold does not know (an engine's) has not said it; one refused
    or cancelled brought nothing."""
    try:
        known = fold_run(events, run_id=run_id).invocations
    except FoldIncompatible:
        return False
    calls = [known.get(invocation or "") for invocation in invocations]
    if None in calls:
        return False
    asked = Counter(
        f"{CALL_READ}/{call.call_id}" for call in calls if call and call.status != "cancelled" and not call.denied_rule
    )
    said: Counter[str] = Counter()
    for event in events:
        entries = event.data.get("skillLabels") if event.type == CITATIONS_EVENT else None
        said.update(str(e.get("skill")) for e in (entries if isinstance(entries, list) else ()) if isinstance(e, dict))
    return asked <= said


def _took_in(event: JournalEvent) -> bool:
    """Whether by this event something may have reached the model that only its worker could mark: the steps before
    the first model call, a model call, the files an engine started with, a tool's result. An engine's own answer takes
    nothing in that its calls and its files did not."""
    data = event.data
    match event.type:
        case "loop.state_saved":
            slots = data.get("slots")
            return isinstance(slots, dict) and any(key.startswith(PRE_RUN_SLOT_PREFIX) for key in slots)
        case "model.response":
            return data.get("provider") != "engine"
        case "turn.started":
            return bool(data.get("inputs"))
        case "tool.outcome":
            return data.get("status") != "cancelled"
        case _:
            return False


def _unmarked_attempts(events: Iterable[JournalEvent]) -> bool:
    """Whether an attempt took something in and never said that it marks what no id names (``MARKS_UNNAMED``)."""
    took: set[tuple[str | None, str | None]] = set()
    said: set[tuple[str | None, str | None]] = set()
    for event in events:
        if event.writer != "worker":
            continue
        if _took_in(event):
            took.add((event.run_id, event.attempt_id))
        elif event.type == CITATIONS_EVENT and event.attempt_id:
            entries = event.data.get("skillLabels")
            if isinstance(entries, list) and marks_unnamed(event.attempt_id) in entries:
                said.add((event.run_id, event.attempt_id))
    return not took <= said


def _accounted_call(tool_id: str) -> bool:
    """Whether what the call brings is told by other means than its result's provenance, answered or failed: what code
    was given, a file read back, a sub-agent's own calls, the call's own arguments; or it brings nothing."""
    from app.agents.agent_loop.artifact_provenance import (
        adds_no_content,
        reads_chat_file,
    )

    source, _, rest = tool_id.partition("@")
    toolset, _, name = rest.partition("/")
    return (
        adds_no_content(tool_id) or reads_chat_file(tool_id) or _is_sub_agent(tool_id) or derived_output(tool_id)
        or (source == "pipeshub" and not _brings_nothing().isdisjoint({name, f"{toolset}__{name}"}))
    )


def _ran_on_loop(spec: JsonValue) -> bool:
    """Whether the spec the server pinned a run to ran on the loop: one that names no executor is older than engines."""
    if not isinstance(spec, dict):
        return False
    executor = spec.get("executor", {"kind": "loop"})
    return isinstance(executor, dict) and executor.get("kind") == "loop"


def _failed_opaque_calls(events: Sequence[JournalEvent]) -> bool:
    """Whether a platform tool nobody can name the results of ran and failed in one of these runs, or was still open
    when its run ended: it counts as a call that names nothing. Read from the records, and from the outcome itself where
    none was kept (an older worker, one that died): there any tool counts but an accounted one, since what a search or a
    listing named is journaled beside its record. An open one does not count when its run was stopped on the loop, which
    hands a model nothing before the call has its outcome."""
    recorded = {(e.run_id, str(e.data.get("invocationId"))) for e in events if e.type == PROVENANCE_EVENT}
    denied = {(e.run_id, str(e.data.get("invocationId"))) for e in events if e.type == "tool.denied"}
    intents = {(e.run_id, str(e.data.get("invocationId"))): str(e.data.get("toolId") or "") for e in events if e.type == "tool.intent"}
    completed = {e.run_id for e in events if e.type == "run.completed"}
    stopped_on_loop = {
        e.run_id for e in events if e.type == "run.spec_pinned" and e.writer == "node" and _ran_on_loop(e.data.get("spec"))
    } - completed
    for event in events:
        if event.type == PROVENANCE_EVENT and is_failed_opaque_call(event.data):
            if not _accounted_call(str(event.data.get("toolId") or "")):
                return True
        elif event.type == "tool.outcome" and (
            event.data.get("status") in ("error", "timeout")
            or (event.data.get("status") == "cancelled" and event.run_id not in stopped_on_loop)
        ):
            call = (event.run_id, str(event.data.get("invocationId")))
            if call not in recorded and call not in denied and not _accounted_call(intents.get(call, "")):
                return True
    return False


def unnamed_reads(label: object) -> bool:
    """Whether what a child run read may be missing from a label's wire form: unless it says no. One that says nothing
    is from a writer that did not know to (an older worker, a skill saved before)."""
    return not (isinstance(label, dict) and label.get(UNNAMED_READS_KEY) is False)


def brought_unnamed_reads(data: Mapping[str, JsonValue]) -> bool:
    """As ``unnamed_reads``, of the earlier-written content one event brought: the skills and looked-up memories of a
    ``x.pipeshub.citations.recorded``, the memories of a ``x.pipeshub.memory.recalled``."""
    entries = data.get("skillLabels", data.get("entries"))
    return isinstance(entries, list) and any(isinstance(e, dict) and unnamed_reads(e.get("label")) for e in entries)


def _http(value: str | None) -> str | None:
    return value if value is not None and value.startswith(("https://", "http://")) else None


def described_sources(data: Mapping[str, JsonValue]) -> list[tuple[LabelSource, AskSource]]:
    """The records one ``x.pipeshub.citations.recorded`` names, titled, for the approval card (UX1). An indexed
    record links to its PipesHub page (the viewer's access is checked there); a live item to its own page."""
    found: list[tuple[LabelSource, AskSource]] = []
    records = data.get("records")
    items: list[object] = list(records.values()) if isinstance(records, dict) else []
    for field in ("toolRecords", "finalResults"):
        value = data.get(field)
        if isinstance(value, list):
            items.extend(value)
    for item in items:
        if not isinstance(item, dict):
            continue
        entry = cast("dict[str, object]", item)
        metadata = entry.get("metadata")
        record = cast("dict[str, object]", metadata) if isinstance(metadata, dict) else entry
        source = classify_record(record)
        if source is None or source == "web":
            continue
        title = _text(record, "recordName", "record_name", "title", "name")
        url = _http(_text(record, "webUrl", "web_url")) if source.kind == LIVE_SOURCE_KIND else None
        found.append((source, AskSource(title=title, record_id=source.record_id or None, url=url)))
    return found


def _published_wins(found: set[LabelSource]) -> set[LabelSource]:
    """A bare id of a record the same citation state names through a publication is the same content: kept once,
    with its publication, so the label never asks a viewer for more than the audience check (P2.13)."""
    published = {s.record_id for s in found if s.publication_id}
    return {s for s in found if s.publication_id or s.kind != "indexed" or s.record_id not in published}


# The model-facing name of the knowledge graph's record lookup (``KnowledgeGraph.lookup_record``).
LOOKUP_RECORD_TOOL_NAME: Final = "knowledgegraph__lookup_record"
# The model-facing names of the listings: the knowledge graph's and the knowledge hub's.
LISTING_TOOL_NAMES: Final = frozenset(
    {"knowledgegraph__navigate", "knowledgegraph__list_files", "knowledgehub__list_files"}
)


@cache
def _brings_nothing() -> frozenset[str]:
    """The tools whose results hold nothing the run did not have: the question to the user, planning over the model's
    own context, tool disclosure, ``remember``'s id and status. Not the skill reads, ``recall_memories`` and the
    schedule tools: what those hand over is named, if at all, beside the call's record."""
    from app.agents.agent_loop.lazy_tools_wiring import META_TOOL_NAMES
    from app.harness.assembly.deep import ROUTED_TOOLS
    from app.harness.assembly.disclosure import ROUTED
    from app.harness.assembly.plan import PLAN_TOOL
    from app.harness.assembly.tool_sources import ASKS_USER
    from harness_core.memories import REMEMBER_TOOL
    from harness_core.tools.call_tool import CALL_TOOL

    # ``call_tool`` is unwrapped into the call it makes.
    return (ASKS_USER | {*ROUTED_TOOLS, *ROUTED, *META_TOOL_NAMES, REMEMBER_TOOL, PLAN_TOOL}) - {CALL_TOOL}


@cache
def known_tools() -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """(tools whose results are drawn only from records they put in the citation state, tools whose
    results carry no record content: the question to the user, planning over the model's own context,
    tool disclosure, the agent's skills, tools whose results are public web content). Read on first use: the idle worker
    never loads the agent stack (D-7)."""
    from app.agents.actions.knowledge_graph.entity_search_surface import (
        FIND_RECORDS_BY_ENTITY_TOOL_NAME,
        FIND_RECORDS_BY_PERSON_TOOL_NAME,
        FIND_RECORDS_BY_VALUE_TOOL_NAME,
        FIND_RECORDS_TOOL_NAME,
        SEARCH_ENTITIES_TOOL_NAME,
    )
    from app.agents.actions.knowledge_graph.ops.fetch import FETCH_RECORD_TOOL_NAME
    from app.agents.actions.knowledge_graph.ops.summarize import SUMMARIZE_TOOL_NAME
    from app.agents.actions.knowledge_graph.ops.timeline import TIMELINE_TOOL_NAME
    from app.agents.agent_loop.hooks._tool_naming import (
        INTERNAL_SEARCH_DELEGATE_NAME,
        INTERNAL_SEARCH_TOOL_NAMES,
    )
    from app.agents.agent_loop.knowledge_graph_policy import (
        SEARCH_BY_ENTITIES_TOOL_NAME,
    )
    from app.agents.agent_loop.skills_wiring import DOMAIN_SHARED_SKILL_TOOL_NAMES
    from app.harness.assembly.tool_sources import WEB_TOOLS
    from app.harness.schedules import SCHEDULE_CREATE_TOOL
    from app.schedules.arguments import TOOL_IDS
    from harness_core.memories import RECALL_MEMORIES_TOOL

    # The delegate is a child run: its own label is joined by Node.
    # The quarantined summary (G-58) is drawn only from the records its search put in the citation state.
    # A record lookup lists only the records it resolved, each a surfaced id (``knownRecordIds``), as the chat loop's
    # label names them. The other listings (navigate, list_files) also name folders, record groups and apps by name:
    # each is a surfaced id too (``note_named``), which the reader's access check reads as it reads a record's.
    # The entity-linked tools show only records, each a surfaced id or a citation-state record (beside counts of them,
    # which the chat loop's label leaves out too): the entity search's record hits and previews, the records of an
    # entity, a person or a value, an entity-scoped search and the timeline. ``find_records`` (totals and groups) names
    # what its figures rest on apart (``TALLIED``), or marks its reply as one no id names (``note_unnamed``).
    # ``find_co_mentioned_entities`` reports on records it does not list, which the chat loop's label names and the
    # citation state does not hold: it stays unknown. An entity search's apps are surfaced ids too (``note_named``).
    # The member lookup stays unknown too: it shows the organization's own names and addresses, and no record to name.
    # The dashboard tools stay unknown too: they name what they counted, and not what the words of a dashboard tell.
    records = (INTERNAL_SEARCH_TOOL_NAMES - {INTERNAL_SEARCH_DELEGATE_NAME}) | {
        FETCH_RECORD_TOOL_NAME,
        SUMMARIZE_TOOL_NAME,
        LOOKUP_RECORD_TOOL_NAME,
        *LISTING_TOOL_NAMES,
        SEARCH_ENTITIES_TOOL_NAME,
        FIND_RECORDS_BY_ENTITY_TOOL_NAME,
        FIND_RECORDS_BY_PERSON_TOOL_NAME,
        FIND_RECORDS_BY_VALUE_TOOL_NAME,
        FIND_RECORDS_TOOL_NAME,
        SEARCH_BY_ENTITIES_TOOL_NAME,
        TIMELINE_TOOL_NAME,
    }
    # ``remember`` answers with an id and a status, never record content (P7.3); ``recall_memories`` hands over memories,
    # whose own labels ride the call's ``skillLabels`` (ADR-MEM-03 D3); the schedule tools with the person's
    # own schedules (ADR-SCH-01, ADR-SCH-03).
    # The skill reads answer the agent's own configuration: the skills its owner installed, pinned at admission, the
    # same text the start hooks preload into the prompt and an engine mounts in its workspace. What an agent wrote
    # into a skill is journaled with the read as its writing run's label (``skill_labels``). The write surface,
    # ``skill_manage``, is not among them.
    no_content = (
        _brings_nothing() | DOMAIN_SHARED_SKILL_TOOL_NAMES | {RECALL_MEMORIES_TOOL, SCHEDULE_CREATE_TOOL, *TOOL_IDS}
    )
    return frozenset(records), no_content, frozenset(WEB_TOOLS)


def tool_kind(name: str) -> ToolKind:
    """By the model-facing name, or a tool id's (``source@instance/name``)."""
    bare = name.rpartition("/")[2] if "@" in name else name
    records, no_content, public = known_tools()
    if bare in records:
        return "records"
    if bare in no_content:
        return "none"
    if bare in public:
        return "public"
    return "opaque"


def toolset_key(group: str) -> str:
    """The registry's key (``ToolsetRegistry._normalize_toolset_name``) for the toolset whose tools' ids say ``group``.
    An id has the group of the tool's path, which is the toolset's name but for the Artifact Manager's."""
    key = group.lower().replace(" ", "").replace("_", "")
    return "artifactmanager" if key == "artifacts" else key


@cache
def derived_output(tool_id: str) -> bool:
    """Whether ``tool_id`` is a platform tool (``pipeshub@<toolset>/<tool>``) whose registration in the release's
    toolset registry declares ``TAG_OUTPUT_DERIVED``. Only the platform's own tools get that id (``ToolsetSource``);
    a connector, MCP or web tool never does, whatever its name. Code, not configuration: the same journal gives the
    same label on every worker of a release."""
    from app.agents.registry.toolset_registry import get_toolset_registry
    from app.harness.assembly.tool_sources import PLATFORM
    from harness_core.tools.tags import TAG_OUTPUT_DERIVED

    source, _, rest = tool_id.partition("@")
    toolset, _, method = rest.partition("/")
    if source != PLATFORM or not toolset or not method:
        return False
    registry = get_toolset_registry()
    toolsets = registry.get_all_toolsets()
    if not toolsets:
        registry.auto_discover_toolsets()
        toolsets = registry.get_all_toolsets()
    declared = {"key": TAG_OUTPUT_DERIVED.key, "value": TAG_OUTPUT_DERIVED.value}
    tools = (toolsets.get(toolset_key(toolset)) or {}).get("tools") or []
    return any(t.get("name") == method and declared in (t.get("tags") or []) for t in tools)


def own_work_label(
    events: Iterable[JournalEvent],
    run_id: str,
    *,
    tool_names: Mapping[str, str] | None = None,
    history_pinned: bool = False,
) -> TurnLabel:
    """The run's own work: what its tool results and pre-run steps journaled (not the history it saw:
    Node joins that), read from the run's ``ProvenanceLedger`` (ADR-RUN-01 D3). ``tool_names``: tool id -> name for
    calls the loop's fold does not name (an engine's), which the replay of older outcomes needs. ``history_pinned``:
    the run's model was given its host's earlier turns instead of the session's journal (``pinned_history``), so
    history imported into the journal at its admission never reached it and does not count; the host labels what it
    pinned."""
    return own_work(events, run_id, tool_names=tool_names, history_pinned=history_pinned)[0]


def own_work(
    events: Iterable[JournalEvent],
    run_id: str,
    *,
    tool_names: Mapping[str, str] | None = None,
    history_pinned: bool = False,
) -> tuple[TurnLabel, Integrity]:
    """``own_work_label`` and the run's integrity: ``external`` once any result an outsider could write reached it
    (the ``untrusted_content_read`` taint), which Node's memory settlement reads (SEC-B-05, ADR-MEM-01)."""
    ledger = ProvenanceLedger(PipeshubReplay(tool_names, imports_shown=not history_pinned))
    ledger.apply([e for e in events if e.run_id == run_id])
    integrity: Integrity = "external" if ledger.untrusted(run_id) else "first_party"
    return turn_label(ledger.run_provenance(run_id)), integrity


def turn_label(provenance: ResultProvenance) -> TurnLabel:
    """A provenance as the turn label Node keeps (P2.5a): unknown readers is unknown; otherwise the records and
    connector items it names, which a viewer's access is checked on. Web pages and repositories are public and never
    named."""
    if provenance.readers == "unknown":
        return unknown_label()
    return label_of(_published_wins({_label_source(s) for s in provenance.checked}), complete=True)


def _label_source(source: RecordRef | ConnectorItem) -> LabelSource:
    if isinstance(source, ConnectorItem):
        return LabelSource(
            "live", connector=source.connector, connector_id=source.connector_id,
            external_record_id=source.external_record_id, attributes=source.attributes,
        )
    return LabelSource(
        source.record_kind, record_id=source.record_id, publication_id=source.publication_id,
        attributes=source.attributes,
    )


def _source_ref(source: LabelSource) -> RecordRef | ConnectorItem:
    if source.kind == LIVE_SOURCE_KIND:
        return ConnectorItem(
            source.connector, source.external_record_id, source.connector_id, attributes=source.attributes
        )
    return RecordRef(source.record_id, source.kind, source.publication_id, attributes=source.attributes)


def classified_source_id(source: LabelSource) -> str:
    """The id a conversation's classification ranks a turn label's source by (``classified_id`` of its D3 ref)."""
    from harness_core.provenance.types import classified_id

    return classified_id(_source_ref(source))


def label_provenance(label: TurnLabel | None, *, integrity: Integrity = "first_party") -> ResultProvenance:
    """A recorded turn label (a memory's, a skill's, imported history's) as a provenance; ``None`` is unknown."""
    if label is None or not label.complete:
        return ResultProvenance("unknown", integrity, ())
    sources = tuple(_source_ref(s) for s in sorted(label.sources))
    return ResultProvenance("principals" if sources else "public", integrity, sources)


def _web_pages(data: Mapping[str, JsonValue], fetched_at: str) -> tuple[WebPage, ...]:
    pages: dict[str, WebPage] = {}
    web = data.get("webRecords")
    for record in web if isinstance(web, list) else []:
        url = _http(_text(cast("dict[str, object]", record), "url")) if isinstance(record, dict) else None
        if url is not None:
            _ = pages.setdefault(url, WebPage(url, fetched_at))
    return tuple(pages.values())


def citation_provenance(data: Mapping[str, JsonValue], *, fetched_at: str = "") -> ResultProvenance:
    """What one ``x.pipeshub.citations.recorded`` names, as a provenance: its records and live items (readable by
    the principals their permissions name; unknown when one names nothing checkable, or an agent-written skill's
    label is unknown), its web pages, and ``external`` when an outsider wrote any of it (KN-08)."""
    label = citation_sources(data)
    integrity: Integrity = "external" if untrusted_in(data) else "first_party"
    named = label_provenance(label, integrity=integrity)
    pages = _web_pages(data, fetched_at)
    return named.join(ResultProvenance("public", integrity, pages)) if pages else named


def call_provenance(events: Sequence[NewEvent]) -> ResultProvenance | None:
    """``ProvenanceStamp``'s ``sources_of``: what a call's citation delta names; ``None`` when it journaled none."""
    found = [citation_provenance(e.data) for e in events if e.type == CITATIONS_EVENT]
    return join_all(found) if found else None


class PipeshubReplay:
    """The ``ProvenanceLedger``'s ``Replay`` for PipesHub runs: what a run's events say about every result the stamp
    did not record (an older worker's run, or a Node that does not keep the records), the pre-run steps (their
    citation delta), recalled memories, imported history and fetched repositories. An outcome counts as before
    ADR-RUN-01 D3:

    - a refusal, a cancellation, a child run (its own label is joined by Node) or a failed call of the platform's own
      tool (its error text, WP-62) carries nothing; an outside tool's error (an MCP server's) is unknown;
    - an outcome whose item labels say public readers and no sources is public (WP-83);
    - a knowledge tool, a tool with no record content, a web tool, and a platform tool declaring
      ``TAG_OUTPUT_DERIVED`` carry what their citation delta names; anything else is unknown.
    """

    def __init__(self, tool_names: Mapping[str, str] | None = None, *, imports_shown: bool = True) -> None:
        """``imports_shown``: False for a run whose model was given its host's earlier turns (``pinned_history``),
        which never saw what was imported into the session's journal."""
        self._tool_names = dict(tool_names or {})
        self._imports_shown = imports_shown

    def facts(self, events: Sequence[JournalEvent], run_id: str, recorded: frozenset[str]) -> list[ProvenanceFact]:
        try:
            invocations = fold_run(events, run_id=run_id).invocations
        except FoldIncompatible:
            return [ProvenanceFact(run_id, _UNKNOWN, None, "", "incompatible", recorded=False)]
        denied: set[str] = set()
        intents: dict[str, str] = {}
        imports: list[str] = []
        history: dict[str, TurnLabel | None] = {}
        facts: list[ProvenanceFact] = []

        def fact(provenance: ResultProvenance, rule: str, invocation: str | None = None, tool_id: str = "") -> None:
            facts.append(ProvenanceFact(run_id, provenance, invocation, tool_id, rule, recorded=False))

        for event in events:
            data = event.data
            match event.type:
                case "session.imported":
                    imports.append(str(data.get("transcriptDigest")))
                case _ if event.type == HISTORY_LABELLED_EVENT and event.writer == "node":
                    history[str(data.get("transcriptDigest"))] = label_from_wire(data.get("label"))
                case "tool.denied":
                    denied.add(str(data.get("invocationId")))
                case "tool.intent":
                    intents[str(data.get("invocationId"))] = str(data.get("toolId") or "")
                case _ if event.type == CITATIONS_EVENT:
                    # A call the stamp recorded has its delta in its record already.
                    if data.get("callId") not in recorded:
                        fact(citation_provenance(data, fetched_at=event.ts), "citations")
                case _ if event.type == MEMORY_RECALLED_EVENT:
                    for label in recalled_labels(data):
                        fact(label_provenance(label), "memory")
                case _ if event.type == REPOSITORY_FETCHED_EVENT:
                    fetched = _fetched_repository(data)
                    if fetched is not None:
                        # The repository as a source only: who may read it is its outcome's to say.
                        fact(ResultProvenance("public", "external", (fetched,)), "repository")
                case _:
                    pass
        for digest in imports if self._imports_shown else ():
            fact(label_provenance(history.get(digest)), "history")
        for event in events:
            if event.type != "tool.outcome":
                continue
            invocation = str(event.data.get("invocationId"))
            if invocation in recorded:
                continue
            tool_id = intents.get(invocation, "")
            fact(self._outcome(event.data, denied=invocation in denied, loop=invocations.get(invocation), tool_id=tool_id), "replay",
                 invocation, tool_id)
        return facts

    def _outcome(
        self, data: Mapping[str, JsonValue], *, denied: bool, loop: Invocation | None, tool_id: str
    ) -> ResultProvenance:
        integrity: Integrity = "external" if _external(data) else "first_party"
        if denied or data.get("status") in HARNESS_OUTCOMES:
            return ResultProvenance("public", integrity, ())
        if data.get("status") == "error" and integrity != "external":
            # A failed call of the platform's own tool returns its own error text, no record content (WP-62: six
            # "Bad credentials" GitHub failures made a research run unknown, and 20 public web reads asked).
            return NO_CONTENT
        if public_result(data):
            # WP-83: two public clones in one run made the context unknown, and 23 public web reads asked.
            return ResultProvenance("public", integrity, ())
        name = loop.name if loop is not None else self._tool_names.get(tool_id, tool_id)
        if tool_kind(name) == "opaque" and not derived_output(tool_id):
            return ResultProvenance("unknown", integrity, ())
        return ResultProvenance("public", integrity, ())


_UNKNOWN = ResultProvenance("unknown", "first_party", ())


def _fetched_repository(data: Mapping[str, JsonValue]) -> RepositoryRef | None:
    host, repository, commit = data.get("host"), data.get("repository"), data.get("commit")
    if not (isinstance(host, str) and isinstance(repository, str) and isinstance(commit, str) and commit):
        return None
    return RepositoryRef(f"https://{host}/{repository}", commit)


def public_result(data: Mapping[str, JsonValue]) -> bool:
    """A tool outcome whose item labels say anyone may read its result and name no source (REPORT 6.5.1): what the
    host's own tool journals for a public repository fetched with no credential from a public address (WP-83)."""
    labels = data.get("labels")
    confidentiality = labels.get("confidentiality") if isinstance(labels, dict) else None
    if not isinstance(confidentiality, dict):
        return False
    return confidentiality.get("readers") == "public" and confidentiality.get("sources") in (None, [])


def _external(data: Mapping[str, JsonValue]) -> bool:
    """A tool outcome labelled ``integrity: external`` (an MCP server, the web, an outsider-written record)."""
    labels = data.get("labels")
    return isinstance(labels, dict) and labels.get("integrity") == "external"


def recalled_labels(data: Mapping[str, JsonValue]) -> list[TurnLabel]:
    """The labels of the memories a run was given (P7.3): their sources reached the model like a search's."""
    entries = data.get("entries")
    if not isinstance(entries, list):
        return [unknown_label()]
    labels: list[TurnLabel] = []
    for entry in entries:
        label = label_from_wire(entry.get("label")) if isinstance(entry, dict) else None
        labels.append(label if label is not None else unknown_label())
    return labels


def label_wire(label: TurnLabel, *, integrity: Integrity | None = None) -> dict[str, JsonValue]:
    """``PipeshubTurnLabel``: sources sorted, so the same label is the same document. ``integrity``: a turn's
    answer always says it (SEC-B-05); Node treats a label without it as possibly outsider-led."""
    wire: dict[str, JsonValue] = {
        "complete": label.complete,
        "sources": cast("list[JsonValue]", [s.to_wire() for s in sorted(label.sources)]),
    }
    if integrity is not None:
        wire["integrity"] = integrity
    return wire


def label_from_wire(value: object) -> TurnLabel | None:
    """A recorded label; ``None`` when absent or unreadable (unknown, never empty)."""
    if not isinstance(value, dict):
        return None
    data = cast("dict[str, JsonValue]", value)
    complete, sources = data.get("complete"), data.get("sources")
    if not isinstance(complete, bool) or not isinstance(sources, list):
        return None
    parsed = [LabelSource.from_wire(cast("dict[str, JsonValue]", s)) if isinstance(s, dict) else None for s in sources]
    if any(p is None for p in parsed):
        return None
    return label_of((p for p in parsed if p is not None), complete=complete)


def inherited_label(spec: RunSpec) -> TurnLabel | None:
    """A child's inherited context as its admission pinned it (``x.pipeshub.inheritedLabel``, UX2); ``None`` when
    absent or unreadable (the child's parent then counts as unknown)."""
    extension = (spec.extensions or {}).get("x.pipeshub")
    return label_from_wire(extension.get(INHERITED_LABEL_KEY)) if isinstance(extension, dict) else None


def inherited_records(spec: RunSpec) -> frozenset[str]:
    """The records the label a child's admission pinned of its parent names, also when it says that more is not known
    (``context_label``)."""
    extension = (spec.extensions or {}).get("x.pipeshub")
    return _wire_records(extension.get(INHERITED_LABEL_KEY)) if isinstance(extension, dict) else frozenset()


def inherited_unnamed_reads(spec: RunSpec) -> bool:
    """Whether the label a child's admission pinned of its parent says that it may not name all it was given."""
    extension = (spec.extensions or {}).get("x.pipeshub")
    label = extension.get(INHERITED_LABEL_KEY) if isinstance(extension, dict) else None
    return label is not None and unnamed_reads(label)


# The turn label's own fields; any other is an edition's (``x-extensible``), carried for its ports.
_LABEL_FIELDS: Final = frozenset({"complete", "sources", "integrity", UNNAMED_READS_KEY})
_CARRIED = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,63}$")
_CARRIED_VALUE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def inherited_fields(spec: RunSpec) -> Mapping[str, str]:
    """The fields an edition adds to the label a child's admission pinned of its parent (``label_fields``), by
    name; empty for a root run or a parent that added none."""
    extension = (spec.extensions or {}).get("x.pipeshub")
    label = extension.get(INHERITED_LABEL_KEY) if isinstance(extension, dict) else None
    if not isinstance(label, dict):
        return {}
    return {
        key: value
        for key, value in cast("dict[str, JsonValue]", label).items()
        if key not in _LABEL_FIELDS
        and _CARRIED.fullmatch(key)
        and isinstance(value, str)
        and _CARRIED_VALUE.fullmatch(value)
    }


def inherited_grants(spec: RunSpec, *, enabled: bool = True) -> ConversationGrants:
    """The conversation grants a child's admission pinned (``x.pipeshub.inheritedGrants``, FLOWASK), which its own
    stream never holds; none for a root run or a child whose parent held none. ``enabled`` false (C4.10
    ``interactions.conversationGrants``): none, and none offered. A grant read later from the stream counts only when
    the run's actor gave it (R38-AUTHZ): the pin holds only what the parent's actor held, and a child runs as them."""
    extension = (spec.extensions or {}).get("x.pipeshub")
    pinned = extension.get(INHERITED_GRANTS_KEY) if isinstance(extension, dict) else None
    return ConversationGrants(grants_from_wire(pinned), enabled=enabled, principal=spec.principal_ref)


def _pins_history(spec: object) -> bool:
    """Whether a pinned spec (``run.spec_pinned``'s ``spec``, as wire JSON) says its host pinned the run's earlier
    turns (``x.pipeshub.history`` ``earlierTurns: pinned``)."""
    extensions = spec.get("extensions") if isinstance(spec, dict) else None
    extension = extensions.get("x.pipeshub") if isinstance(extensions, dict) else None
    history = extension.get("history") if isinstance(extension, dict) else None
    return isinstance(history, dict) and history.get("earlierTurns") == "pinned"


def named_in(label: object) -> frozenset[LabelSource]:
    """The sources a label's wire form names, whether or not it is complete (``label_from_wire`` keeps none then)."""
    listed = label.get("sources") if isinstance(label, dict) else None
    sources = [LabelSource.from_wire(s) for s in listed if isinstance(s, dict)] if isinstance(listed, list) else []
    return frozenset(s for s in sources if s is not None)


def _wire_records(label: object) -> frozenset[str]:
    """The records a label's wire form names, whether or not it is complete."""
    return frozenset(s.record_id for s in named_in(label) if s.record_id)


def spec_pins_history(spec: RunSpec) -> bool:
    """Whether the claim's spec says its host pinned the run's earlier turns (``SessionSourceLedger``'s
    ``pinned_run``)."""
    return _pins_history({"extensions": spec.extensions or {}})


MEMORY_SOURCE_PREFIX: Final = "memory:"


def _names_memory(entry: Mapping[str, JsonValue]) -> bool:
    """A ``skillLabels`` entry of a memory the run looked up: named by its skill, or by a key of its own, as before."""
    return "memory" in entry or str(entry.get("skill")).startswith(MEMORY_LABEL_PREFIX)


def _gave_memory(entries: JsonValue | None, *, looked_up: bool = False) -> bool:
    """A recall slot or a tool call that handed the model at least one memory; ``looked_up``: only entries naming one
    (a call's ``skillLabels`` also carries skills). Anything unreadable counts as given: the safe side."""
    if entries is None:
        return False
    if not isinstance(entries, list):
        return True
    return any(not isinstance(e, dict) or not looked_up or _names_memory(e) for e in entries)


class SessionSourceLedger:
    """``SourceLedger`` for PipesHub runs: P3.5's conservative rule over the session's journal.

    A run's workspace may hold what any earlier turn of the session put there, and its goal comes from its
    parent's context. So its label joins every run of the session: a finished run by the label its answer
    recorded (none recorded: unknown), the run and its in-progress ancestors by their own work so far (imported
    history included, by the label Node derived for it), and any other run still in progress as unknown. A child
    run reads only its own stream: its parent's context is the label the parent passed at the spawn
    (``inherited``, UX2), and unknown when it passed none. A run whose host pinned its earlier turns, or whose
    in-progress ancestor's host did, was given turns no event of the stream names: its context is unknown, while the
    label its answer records still counts its own work only (``answer_label``). ``pinned_run``: the claim's run, when
    its spec says so (``spec_pins_history``), so the ledger knows before it reads the run's pinned spec.
    ``reads_as_agent``: the claim's run reads as a service agent, so what the session's runs read is not its person's
    (``named_records``).
    """

    def __init__(
        self,
        *,
        tool_names: Mapping[str, str] | None = None,
        inherited: TurnLabel | None = None,
        inherited_fields: Mapping[str, str] | None = None,
        inherited_records: frozenset[str] = frozenset(),
        inherited_unnamed: bool = True,
        pinned_run: str | None = None,
        reads_as_agent: bool = False,
    ) -> None:
        self._reads_as_agent = reads_as_agent
        self._tool_names = dict(tool_names or {})
        self._inherited = inherited
        self._inherited_fields = dict(inherited_fields or {})
        self._inherited_records = inherited_records
        self._inherited_unnamed = inherited is not None and inherited_unnamed
        # What an edition adds to the label a child this run asks for inherits (``bind_label_fields``).
        self._label_fields: Callable[[], Mapping[str, str]] | None = None
        self._seq = 0
        # The session's one record of what its results carried (ADR-RUN-01 D3): the runs' own work is read from it.
        self.provenance = ProvenanceLedger(PipeshubReplay(self._tool_names))
        self._parents: dict[str, str | None] = {}
        self._answers: dict[str, TurnLabel | None] = {}
        # Runs whose host pinned their earlier turns (their pinned spec's ``x.pipeshub.history``): an answer's label
        # counts the run's own work only, never the turns it was given.
        self._pinned: set[str] = {pinned_run} if pinned_run is not None else set()
        self._ended: set[str] = set()
        self._titled: dict[LabelSource, AskSource] = {}
        # The flow rule's memory facts (memory v2 I12): a session any of whose runs was given memory reads as private.
        self._principals: dict[str, str] = {}
        self._memory: set[str] = set()
        self._skills_listed = False

    def apply(self, events: Sequence[JournalEvent]) -> None:
        self.provenance.apply(events)
        for event in events:
            if event.seq <= self._seq:
                continue
            self._seq = event.seq
            run = event.run_id
            if run is None:
                continue
            if event.type == "run.admitted":
                parent = event.data.get("parentRunId")
                self._parents[run] = parent if isinstance(parent, str) else None
                principal = event.data.get("principalRef")
                if isinstance(principal, str):
                    self._principals[run] = principal
            elif event.type == MEMORY_RECALLED_EVENT:
                if _gave_memory(event.data.get("entries")):
                    self._memory.add(self._memory_source(run))
            elif event.type == "loop.state_saved":
                # The pre-run packet (memory v2 B1) gave the run passages of the person's other conversations.
                slots = event.data.get("slots")
                if isinstance(slots, dict) and gave_passages(slots.get(PACKET_SLOT)):
                    self._memory.add(self._memory_source(run))
            elif event.type == "tool.intent":
                self._skills_listed = self._skills_listed or str(event.data.get("toolId")).endswith(_SKILL_LISTINGS)
            elif event.type == "run.spec_pinned":
                if _pins_history(event.data.get("spec")):
                    self._pinned.add(run)
            elif event.type == ANSWER_EVENT:
                self._answers[run] = label_from_wire(event.data.get("label"))
            elif event.type in _TERMINAL:
                self._ended.add(run)
            elif event.type == CITATIONS_EVENT:
                for source, described in described_sources(event.data):
                    _ = self._titled.setdefault(source, described)
                if _gave_memory(event.data.get("skillLabels"), looked_up=True):
                    self._memory.add(self._memory_source(run))

    def skills_were_listed(self, run_id: str) -> bool:
        """Whether a run of the session listed or searched the skills so far, or, for a child, its parent may have."""
        return self._skills_listed or self._parent_unseen(run_id)

    def label_for(self, run_id: str) -> TurnLabel:
        """The run's context: what its model may hold, which the flow rule, a classification and a child it asks for
        read."""
        return self._label(run_id, context=True)

    def _label(self, run_id: str, *, context: bool) -> TurnLabel:
        """``context``: count the turns the host pinned for the run or an in-progress ancestor as unknown; else (the
        label the run's answer records) its own work only."""
        labels: list[TurnLabel | None] = []
        if self._parent_unseen(run_id):
            if self._inherited is None:
                return unknown_label()
            labels.append(self._inherited)
        working = {run_id, *self._ancestors(run_id)}
        if context and not working.isdisjoint(self._pinned):
            # The model was given the turns its host pinned, which no event names: unknown, even with no reads.
            labels.append(None)
        for run in self.provenance.runs:
            if run in working:
                labels.append(turn_label(self.provenance.run_provenance(run)))
            elif run in self._pinned:
                # Another run's answer built on the turns its host pinned, which its label leaves out: unknown.
                labels.append(None)
            else:
                labels.append(self._answers.get(run))
        return join_labels(labels)

    def describe_sources(self, run_id: str) -> tuple[AskSource, ...]:
        """The run's sources as the approval card names them (UX1), titled ones first, in the order the session met
        them. For a run whose context is unknown, every source the session cited: the card says the rest is unknown."""
        label = self.label_for(run_id)
        named = [s for s in self._titled if s in label.sources] if label.complete else list(self._titled)
        if label.complete:
            named += sorted(s for s in label.sources if s not in self._titled)
        described = [self._titled.get(s) or AskSource(record_id=s.record_id or None) for s in named]
        return tuple(sorted(described, key=lambda d: d.title is None))

    def context_label(self, run_id: str) -> dict[str, JsonValue]:
        """What a child this run asks for inherits (UX2): this run's label as it stands, in its wire form, with the
        fields an edition adds to it when bound (``bind_label_fields``). An unknown one still names what this run's
        person read (``named_records``): a file the child makes can repeat what it was told, and closes with it. For the
        same file it says whether a child asked for earlier may have read what it does not name (``unnamed_reads``)."""
        label = self.label_for(run_id)
        wire = label_wire(label)
        if not label.complete:
            named = sorted(self.named_records(run_id))[:MAX_PROVENANCE_SOURCES]
            wire["sources"] = [LabelSource("indexed", record_id=r).to_wire() for r in named]
        wire[UNNAMED_READS_KEY] = self.unnamed_reads(run_id)
        if self._label_fields is not None:
            wire.update({key: value for key, value in self._label_fields().items() if key not in _LABEL_FIELDS})
        return wire

    def bind_label_fields(self, fields: Callable[[], Mapping[str, str]]) -> None:
        """What an edition adds to the label a child this run asks for inherits, read when the child is asked for."""
        self._label_fields = fields

    def classified_sources(self, run_id: str) -> frozenset[str] | None:
        """``ClassifiedSources`` (OWD-15): the run's label's records and live items, by the id their labels are kept
        by; ``None`` when the label is unknown."""
        label = self.label_for(run_id)
        if not label.complete:
            return None
        return frozenset(classified_source_id(s) for s in label.sources)

    def inherited_field(self, name: str) -> str | None:
        return self._inherited_fields.get(name)

    def answer_label(self, run_id: str) -> dict[str, JsonValue]:
        """The label an engine run's answer records: ``label_for`` without the turns its host pinned, which count as
        Node seals them (its own work only), with the run's integrity (SEC-B-05), session-wide as ``untrusted_read``."""
        own = self._label(run_id, context=False)
        return label_wire(own, integrity="external" if self.untrusted_read(run_id) else "first_party")

    def untrusted_read(self, run_id: str) -> bool:
        """Session-wide, as the sources: what this stream shows. A child's inherited label names its parent's sources
        but not their integrity, so a child counts only what it read itself (its parent's sources still make its
        context private or unknown)."""
        del run_id
        return self.provenance.untrusted()

    def source_records(self, run_id: str) -> frozenset[str] | None:
        """The run's sources for the flow rule's sensitivity, with a ``memory:`` fact once the session was given memory
        (memory v2 I12): a memory may hold what no record names, so a run that saw one is private, not public. The
        facts are never part of a label (``label_for``, ``answer_label``), so an answer written after a memory serve
        stays readable by everyone its own sources allow, and no reader check is ever asked about them."""
        label = self.label_for(run_id)
        if not label.complete or any(s.kind == LIVE_SOURCE_KIND for s in label.sources):
            return None
        return frozenset(s.record_id for s in label.sources) | self._memory

    def _memory_source(self, run_id: str) -> str:
        principal = self._principals.get(run_id)
        return f"{MEMORY_SOURCE_PREFIX}{principal}" if principal is not None else f"{MEMORY_SOURCE_PREFIX}run:{run_id}"

    def unnamed_reads(self, run_id: str) -> bool:
        """``MissesReads``: whether a run of this session asked for a child, whose reads are in its own stream, or the
        run began with, or loaded, what such a session wrote, or a worker that could not mark what no id names took part
        in it (``MARKS_UNNAMED``), or a connector's call failed, or one of a platform tool whose results nobody can name. For the
        sources of a file alone: the flow rule goes by ``label_for``, which counts a child as Node does."""
        del run_id
        events = [event for run in self.provenance.runs for event in self.provenance.events_of(run)]
        return self._inherited_unnamed or _unmarked_attempts(events) or _failed_opaque_calls(events) or any(
            event.type == "child.spawned"
            or (event.type == PROVENANCE_EVENT and is_failed_connector_call(event.data))
            or (event.type in (CITATIONS_EVENT, MEMORY_RECALLED_EVENT) and brought_unnamed_reads(event.data))
            for event in events
        )

    def named_records(self, run_id: str) -> frozenset[str]:
        """``NamesRecords``: the records this run's person read with their own rights, in every run of theirs in the
        session, those of the earlier answers Node says those runs were given, and those of the label a child
        inherited. A run given turns of its own counts those and its own reads alone: it is given them because its
        person has lost a source of the chat, which it holds nothing of. Known even when the context is not: an unknown
        context says that something else reached it, not that these did not.

        A service agent's run names only what Node, or its parent, says its person could open: the rest was read as
        the agent, and a complete label doesn't tell the two apart."""
        principal = None if run_id in self._pinned else self._principal(run_id)
        as_agent = self._reads_as_agent
        whole = self._inherited is not None and self._inherited.complete
        named: set[str] = set() if as_agent and whole else set(self._inherited_records)
        for run in self.provenance.runs:
            if run != run_id and (principal is None or self._principal(run) != principal):
                continue
            if not as_agent:
                # What only a figure rests on (``TALLIED``) is no source of theirs to lose: they were told the figure.
                tallied = {
                    rid for event in self.provenance.events_of(run) if event.type == CITATIONS_EVENT
                    for rid in counted_in(event.data, skill=TALLIED)
                }
                tallied -= _told_beside_figures(self.provenance.events_of(run)) if tallied else set()
                named.update(
                    s.record_id for s in self.provenance.sources(run)
                    if isinstance(s, RecordRef) and s.record_id not in tallied
                )
            for event in self.provenance.events_of(run):
                if event.type == CITATIONS_EVENT and not as_agent:
                    named |= own_record_ids(event.data)
                elif event.type == HISTORY_LABELLED_EVENT and event.writer == "node":
                    label = event.data.get("label")
                    if as_agent and isinstance(label, dict) and label.get("complete") is True:
                        continue
                    # Read as sent: `label_from_wire` keeps no source of an unknown label.
                    named |= _wire_records(label)
        if self._inherited is not None and not as_agent:
            named.update(s.record_id for s in self._inherited.sources if s.record_id)
        return frozenset(named)

    def every_source(
        self, run_id: str, *, accounted: Callable[[str], bool], reads_file: Callable[[str], bool] = lambda _: False,
    ) -> frozenset[str] | None:
        """All the records that reached the session, in any run and attempt, whoever read them; ``None`` when something
        reached it that it can't name. ``accounted`` says of a tool id that its results add nothing to what the run held
        before the call; ``reads_file``, that it reads a file of the chat back. Such a call, and a sub-agent's, says
        itself whether all it brought is named (``CALL_READ``). A session that asked for a child run can't name it all (``unnamed_reads``).
        Read from the provenance record alone, which is fed when no rule reads the labels too; a session never fed
        names nothing."""
        runs = self.provenance.runs
        if run_id not in runs or run_id in self._pinned or (self._inherited is not None and not self._inherited.complete):
            return None
        if self.unnamed_reads(run_id):
            return None
        named = set(self._inherited_records)
        if self._inherited is not None:
            if any(s.kind == LIVE_SOURCE_KIND for s in self._inherited.sources):
                return None
            named.update(s.record_id for s in self._inherited.sources)
        for run in runs:
            asked: list[str | None] = []
            for fact in self.provenance.facts(run):
                unknown = fact.provenance.readers == "unknown" and not (fact.tool_id and accounted(fact.tool_id))
                # One that failed answers with its own words, of a work nobody saw the end of.
                if _is_sub_agent(fact.tool_id) or (unknown and fact.tool_id and reads_file(fact.tool_id)):
                    asked.append(fact.invocation_id)
                elif unknown:
                    return None
                if any(isinstance(s, ConnectorItem) for s in fact.provenance.sources):
                    return None
                named.update(s.record_id for s in fact.provenance.sources if isinstance(s, RecordRef))
            for event in self.provenance.events_of(run):
                if event.type == "run.spec_pinned" and _pins_history(event.data.get("spec")):
                    return None
                if (
                    event.type == "run.admitted" and self._inherited is None
                    and event.data.get("parentRunId") and event.data.get("parentRunId") not in runs
                ):
                    return None
                if event.type == CITATIONS_EVENT:
                    # An accounted call says what it took in here (an artifact whose own sources are not known).
                    label = citation_sources(event.data)
                    if not label.complete or any(s.kind == LIVE_SOURCE_KIND for s in label.sources):
                        return None
                    named.update(s.record_id for s in label.sources)
                elif event.type == HISTORY_LABELLED_EVENT and event.writer == "node":
                    named |= _wire_records(event.data.get("label"))
            if asked and not _calls_said(self.provenance.events_of(run), run, asked):
                return None
        return frozenset(named)

    def _principal(self, run_id: str) -> str | None:
        for event in self.provenance.events_of(run_id):
            if event.type == "run.admitted":
                principal = event.data.get("principalRef")
                return principal if isinstance(principal, str) and principal else None
        return None

    def _parent_unseen(self, run_id: str) -> bool:
        """A child run's own stream holds none of its parent's work (the goal it wrote came from there)."""
        parent = self._parents.get(run_id)
        return parent is not None and parent not in self.provenance.runs

    def _ancestors(self, run_id: str) -> list[str]:
        chain: list[str] = []
        parent = self._parents.get(run_id)
        while parent is not None and parent not in chain and parent not in self._ended:
            chain.append(parent)
            parent = self._parents.get(parent)
        return chain


__all__ = [
    "MEMORY_SOURCE_PREFIX",
    "LabelSource",
    "SessionSourceLedger",
    "TurnLabel",
    "citation_sources",
    "described_sources",
    "classify_record",
    "ANSWER_SOURCES",
    "SUB_AGENTS",
    "answer_sources",
    "derived_output",
    "classified_source_id",
    "inherited_fields",
    "inherited_grants",
    "inherited_label",
    "inherited_records",
    "inherited_unnamed_reads",
    "known_tools",
    "label_from_wire",
    "label_wire",
    "call_said",
    "marks_unnamed",
    "PipeshubReplay",
    "call_provenance",
    "citation_provenance",
    "label_provenance",
    "own_record_ids",
    "own_work",
    "own_work_label",
    "spec_pins_history",
    "public_result",
    "turn_label",
    "skill_labels",
    "tool_kind",
    "unknown_label",
    "brought_unnamed_reads",
    "unnamed_reads",
]
