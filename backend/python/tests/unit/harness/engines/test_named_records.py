"""The records a run's own person read, named even when the run's context is not known (``NamesRecords``), and how
they reach the files an engine publishes."""

from __future__ import annotations

import asyncio
import itertools
import json
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import pytest

from app.agents.actions.artifacts.artifacts import ArtifactManager
from app.agents.agent_loop.artifact_provenance import (
    adds_no_content,
    bind_session_records,
    note_artifact_inputs,
    note_unlabelled_workspace,
    noted_inputs,
    reads_chat_file,
    request_provenance,
    request_sources,
)
from app.agents.agent_loop.domain_agents import DOMAIN_AGENT_DEFINITIONS
from app.agents.agent_loop.skills.labelled_manager import SKILL_LABELS_STATE
from app.config.constants.arangodb import CollectionNames
from app.harness.artifacts.registry_store import RegistryArtifactStore
from app.harness.citations import EVENT as CITATIONS_EVENT
from app.harness.citations import CitationJournal, citations_event
from app.harness.engines.inputs import run_input_source
from app.harness.engines.presenter import PipesHubEngineRunPresenter
from app.harness.labels import (
    ANSWER_EVENT,
    ANSWER_SOURCES,
    HISTORY_LABELLED_EVENT,
    INHERITED_LABEL_KEY,
    MEMORY_RECALLED_EVENT,
    SUB_AGENTS,
    LabelSource,
    SessionSourceLedger,
    call_said,
    citation_provenance,
    citation_sources,
    inherited_label,
    inherited_records,
    inherited_unnamed_reads,
    label_from_wire,
    marks_unnamed,
    tallied_entry,
    unknown_label,
)
from app.harness.presentation import PipesHubPresenter
from app.harness.web_reachability import PageReview, SitesOnRecord, mark_org_only_reads
from app.models.entities import ArtifactType
from app.modules.agents.privacy.ledger import remember_named
from app.services.artifact_registry.access import (
    ARTIFACT_SHARE_GRANT,
    ArtifactNotFoundError,
)
from app.services.artifact_registry.models import Actor, ArtifactVersionPin
from app.services.artifact_registry.registry import ArtifactRegistryService
from harness_core.artifacts.errors import ArtifactNotWritable
from harness_core.artifacts.types import Provenance, artifact_id_for
from harness_core.effects.flow import GrantingLedger, sensitivity_of
from harness_core.effects.log import RequestEffectLog
from harness_core.engines.durable.ports import ProgressStamp
from harness_core.interactions.ports import RunBinding
from harness_core.journal.types import InputArtifactRef
from harness_core.kernel.core.messages import AssistantMessage
from harness_core.kernel.core.types import ToolCall, ToolResult
from harness_core.kernel.durable.ports import RunEnding
from harness_core.kernel.hooks.events import HookEvent
from harness_core.kernel.hooks.middleware.context import (
    ToolCallContext,
    ToolResultContext,
)
from harness_core.kernel.hooks.registry import HookRegistry
from harness_core.logs import HarnessLog
from harness_core.memories import MEMORY_LABEL_PREFIX
from harness_core.provenance.stamp import PROVENANCE_EVENT
from harness_core.sandbox.types import EgressDestination
from harness_core.security.labels import SourceLabel, file_records, named_records
from harness_core.security.reachability import PublicReachability
from harness_core.testing.contracts.source_ledger import (
    ATTEMPT,
    EARLIER,
    ENGINE,
    Stream,
)
from harness_core.testing.engines.durable import engine_profile
from harness_core.tools.base import ToolOutput
from harness_core.tools.registry import ToolRegistry
from harness_core.tools.tags import (
    TAG_SINK_EXTERNAL,
    TAG_SINK_NONE,
    TAG_SINK_SELF,
    Tag,
)
from harness_core.workspace.forks import session_scope
from harness_core.workspace.memory import InMemoryBinaryObjectStore
from tests.unit.agents.adapter.conftest import make_context
from tests.unit.harness.assembly import world as w
from tests.unit.harness.engines.test_source_ledger import (
    DIGEST,
    TOOL_NAMES,
    PipesHubLedgerWorld,
    _intent,
    _outcome,
)
from tests.unit.harness.pinning.support import EngineRig, PendingHold
from tests.unit.services.artifact_registry.fakes import FakeBlobStore, FakeGraphProvider

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from harness_core.journal.types import NewEvent

ORG = "org-1"
OWNER = Actor(org_id=ORG, user_id="owner")
RUN = RunBinding(ORG, "conv-1", ENGINE)


def _admit(stream: Stream, run_id: str, principal: str) -> None:
    """The run is admitted, and its first attempt says that it marks what no id names."""
    _ = stream.add("run.admitted", {"runKind": "interactive", "principalRef": principal}, run_id=run_id, writer="node")
    _marks(stream, run_id)


def _marks(stream: Stream, run_id: str, *, attempt_id: str = ATTEMPT, of: str | None = None) -> None:
    said = {"skillLabels": [marks_unnamed(of or attempt_id)]}
    _ = stream.add(CITATIONS_EVENT, said, run_id=run_id, attempt_id=attempt_id)


def _history_named(stream: Stream, run_id: str, *records: str) -> None:
    """Node's word for the earlier answers ``run_id`` was given, with no import of its own."""
    label = {"complete": False, "sources": [{"kind": "indexed", "recordId": r} for r in records]}
    _ = stream.add(HISTORY_LABELLED_EVENT, {"transcriptDigest": "sha256:" + "0" * 64, "label": label}, run_id=run_id, writer="node")


def _session(earlier_person: str = "p_alice") -> SessionSourceLedger:
    """An earlier run that read ``rec-earlier``, then this one, which read ``rec-1`` and called a connector."""
    world, stream = PipesHubLedgerWorld(), Stream()
    _admit(stream, EARLIER, earlier_person)
    world.recorded(stream, EARLIER, "inv-e", ["rec-earlier"])
    _admit(stream, ENGINE, "p_alice")
    world.recorded(stream, ENGINE, "inv-1", ["rec-1"])
    world.unrecorded(stream, ENGINE, "inv-j")
    world.ledger.apply(stream.events)
    return world.ledger


def test_the_person_s_records_are_named_though_the_context_is_unknown() -> None:
    ledger = _session()
    assert ledger.source_records(ENGINE) is None
    assert named_records(ledger, ENGINE) == {"rec-earlier", "rec-1"}
    assert named_records(GrantingLedger(ledger), ENGINE) == {"rec-earlier", "rec-1"}


def test_what_another_person_s_run_of_the_chat_read_is_not_named() -> None:
    assert named_records(_session("p_bob"), ENGINE) == {"rec-1"}


def test_what_only_a_figure_rests_on_closes_a_file_to_others_and_not_to_the_person_who_was_told_it() -> None:
    data: dict[str, Any] = {"knownRecordIds": ["rec-1"], "skillLabels": [marks_unnamed(ATTEMPT), tallied_entry({"rec-counted"})]}
    stream, ledger = Stream(), SessionSourceLedger()
    _admit(stream, ENGINE, "p_alice")
    _ = stream.add(CITATIONS_EVENT, {**data, "callId": "c1"}, run_id=ENGINE, attempt_id=ATTEMPT)
    found = citation_provenance(data)
    assert {s.record_id for s in found.sources} == {"rec-1", "rec-counted"}  # type: ignore[union-attr]
    _ = stream.add(PROVENANCE_EVENT, {
        "invocationId": "inv-1", "toolId": "pipeshub@knowledgegraph/find_records", "rule": "records", "provenance": found.to_wire(),
    }, run_id=ENGINE)
    ledger.apply(stream.events)
    assert named_records(ledger, ENGINE) == {"rec-1"}
    assert ledger.source_records(ENGINE) == {"rec-1", "rec-counted"}
    assert ledger.every_source(ENGINE, accounted=adds_no_content) == {"rec-1", "rec-counted"}


@pytest.mark.parametrize("told", ["memory", "skill"])
def test_a_record_a_figure_rests_on_is_named_when_a_memory_or_a_skill_gave_it_too(told: str) -> None:
    """The person was told the figure, and read what the memory or the skill says of the record: a file of it closes with it."""
    label = {"complete": True, "sources": [{"kind": "indexed", "recordId": "rec-told"}]}
    stream, ledger = Stream(), SessionSourceLedger()
    _admit(stream, ENGINE, "p_alice")
    figures: dict[str, Any] = {"skillLabels": [marks_unnamed(ATTEMPT), tallied_entry({"rec-told", "rec-counted"})]}
    _ = stream.add(CITATIONS_EVENT, {**figures, "callId": "c1"}, run_id=ENGINE, attempt_id=ATTEMPT)
    if told == "memory":
        _ = stream.add(MEMORY_RECALLED_EVENT, {"entries": [{"label": label}]}, run_id=ENGINE)
    else:
        _ = stream.add(CITATIONS_EVENT, {"callId": "c2", "skillLabels": [{"skill": "how-to", "label": label}]}, run_id=ENGINE, attempt_id=ATTEMPT)
    ledger.apply(stream.events)
    assert named_records(ledger, ENGINE) == {"rec-told"}
    assert {"rec-told", "rec-counted"} <= (ledger.source_records(ENGINE) or set())


def _imported(*, writer: str = "node", person: str = "p_alice", sources: Any = None) -> SessionSourceLedger:  # noqa: ANN401
    """An earlier run whose history was imported from answers of which one used a connector, then this one."""
    stream, ledger = Stream(), SessionSourceLedger()
    digest = "sha256:" + "a" * 64
    _ = stream.add("session.imported", {"upToMessageSeq": 2, "transcriptDigest": digest}, run_id=EARLIER, writer="node")
    label = {"complete": False, "sources": [{"kind": "indexed", "recordId": "rec-off"}] if sources is None else sources}
    _ = stream.add(HISTORY_LABELLED_EVENT, {"transcriptDigest": digest, "label": label}, run_id=EARLIER, writer=writer)
    _admit(stream, EARLIER, person)
    _admit(stream, ENGINE, "p_alice")
    ledger.apply(stream.events)
    return ledger


def test_what_the_imported_answers_used_is_named_and_the_context_stays_unknown() -> None:
    ledger = _imported()
    assert named_records(ledger, ENGINE) == named_records(ledger, EARLIER) == {"rec-off"}
    assert ledger.source_records(ENGINE) is None
    assert ledger.every_source(ENGINE, accounted=adds_no_content) is None


def test_only_node_s_own_word_for_the_person_s_own_run_counts() -> None:
    assert named_records(_imported(writer="worker"), ENGINE) == frozenset()
    assert named_records(_imported(person="p_bob"), ENGINE) == frozenset()
    odd = [{"kind": "live", "connector": "DRIVE", "externalRecordId": "f"}, {"kind": "indexed", "recordId": "r", "publicationId": "p"}, 7]
    # What was published to the person is named too: what they make of it closes when the publication ends.
    assert named_records(_imported(sources=odd), ENGINE) == {"r"}


async def test_a_file_made_after_the_chat_moved_closes_with_what_the_earlier_answers_used(
    world: tuple[FakeGraphProvider, ArtifactRegistryService],
) -> None:
    """An answer outside the durable loop used rec-1, the next one a connector; then a durable run makes a file."""
    graph, registry = world
    ledger = _imported(sources=[{"kind": "indexed", "recordId": "rec-1"}])
    state: dict[str, Any] = {"org_id": ORG, "user_id": "owner", "all_tool_results": []}
    bind_session_records(
        state, lambda: ledger.named_records(ENGINE), lambda: ledger.every_source(ENGINE, accounted=adds_no_content),
    )
    made = await registry.register(
        actor=OWNER, name="tool.md", artifact_type=ArtifactType.DOCUMENT, mime_type="text/markdown", content=b"v1", conversation_id="conv-1",
    )
    await registry.record_derivation(
        output_artifact_id=made.artifact_id, output_version=1, provenance=request_provenance(state, task_id="t"),
    )
    engine_s = await _published(RegistryArtifactStore(registry, OWNER), sources=None, named=ledger.named_records(ENGINE))
    for artifact_id in (made.artifact_id, engine_s):
        assert await registry.get_content(actor=OWNER, artifact_id=artifact_id) == b"v1"
        graph.access.revoke("rec-1", user="owner")
        with pytest.raises(ArtifactNotFoundError):
            _ = await registry.get_content(actor=OWNER, artifact_id=artifact_id)
        graph.access.grant("rec-1", user="owner")
        assert await registry.get_content(actor=OWNER, artifact_id=artifact_id) == b"v1"


@pytest.mark.parametrize("pinned", [False, True])
def test_a_run_given_turns_of_its_own_names_those_and_its_own_reads(pinned: bool) -> None:
    """It is given them because its person has lost a source of the chat; any other run could open all of it."""
    stream, world = Stream(), PipesHubLedgerWorld()
    ledger = SessionSourceLedger(tool_names=TOOL_NAMES, pinned_run=ENGINE if pinned else None)
    _admit(stream, EARLIER, "p_alice")
    world.recorded(stream, EARLIER, "inv-e", ["rec-earlier"])
    _history_named(stream, ENGINE, "rec-given")
    _admit(stream, ENGINE, "p_alice")
    world.recorded(stream, ENGINE, "inv-1", ["rec-1"])
    ledger.apply(stream.events)
    assert named_records(ledger, ENGINE) == {"rec-1", "rec-given"} | (set() if pinned else {"rec-earlier"})


async def test_what_node_says_a_person_s_later_run_was_given_closes_their_file(
    world: tuple[FakeGraphProvider, ArtifactRegistryService],
) -> None:
    """Somebody else's run brought the chat's earlier answers in; this run's person is named theirs beside its own run."""
    graph, registry = world
    stream, ledger = Stream(), SessionSourceLedger()
    _history_named(stream, EARLIER, "rec-theirs")
    _admit(stream, EARLIER, "p_bob")
    _history_named(stream, ENGINE, "rec-1")
    _admit(stream, ENGINE, "p_alice")
    ledger.apply(stream.events)
    named = named_records(ledger, ENGINE)
    assert named == {"rec-1"}
    made = await _published(RegistryArtifactStore(registry, OWNER), sources=None, named=named)
    assert await registry.get_content(actor=OWNER, artifact_id=made) == b"v1"
    graph.access.revoke("rec-1", user="owner")
    with pytest.raises(ArtifactNotFoundError):
        _ = await registry.get_content(actor=OWNER, artifact_id=made)
    graph.access.grant("rec-1", user="owner")
    assert await registry.get_content(actor=OWNER, artifact_id=made) == b"v1"


async def test_an_engine_s_file_stays_its_maker_s_after_a_record_the_session_read_was_deleted(
    world: tuple[FakeGraphProvider, ArtifactRegistryService],
) -> None:
    graph, registry = world
    graph.add_record("rec-gone", org_id=ORG)
    graph.nodes[CollectionNames.RECORDS.value]["rec-gone"]["isDeleted"] = True
    made = await _published(RegistryArtifactStore(registry, OWNER), sources=None, named=frozenset({"rec-1", "rec-gone"}))
    assert await registry.get_content(actor=OWNER, artifact_id=made) == b"v1"
    graph.access.revoke("rec-1", user="owner")
    with pytest.raises(ArtifactNotFoundError):
        _ = await registry.get_content(actor=OWNER, artifact_id=made)


def test_a_child_names_what_its_parent_s_label_names() -> None:
    inherited = SourceLabel[LabelSource](
        True, frozenset({LabelSource("indexed", record_id="rec-parent"), LabelSource("live", connector="DRIVE", external_record_id="f")}),
    )
    assert named_records(SessionSourceLedger(inherited=inherited), ENGINE) == {"rec-parent"}


def test_a_child_names_what_its_parent_s_person_read_though_the_parent_s_context_is_unknown() -> None:
    label = _session().context_label(ENGINE)
    assert (label["complete"], label_from_wire(label)) == (False, unknown_label())
    spec: Any = SimpleNamespace(extensions={"x.pipeshub": {INHERITED_LABEL_KEY: label}})
    child, stream = SessionSourceLedger(inherited=inherited_label(spec), inherited_records=inherited_records(spec)), Stream()
    admitted = {"runKind": "child", "principalRef": "p_alice", "parentRunId": ENGINE}
    _ = stream.add("run.admitted", admitted, run_id="run_child", writer="node")
    child.apply(stream.events)
    assert named_records(child, "run_child") == {"rec-earlier", "rec-1"}
    assert child.source_records("run_child") is None
    # So does a child of that child.
    assert label_from_wire(child.context_label("run_child")) == unknown_label()
    assert child.context_label("run_child")["sources"] == label["sources"]


READ: frozenset[str] = frozenset({"rec-1", "rec-earlier"})


def _every(
    *steps: Callable[[PipesHubLedgerWorld, Stream], None], accounted: Callable[[str], bool] = adds_no_content,
    earlier_person: str = "p_alice", **init: Any,  # noqa: ANN401
) -> frozenset[str] | None:
    """`every_source` of a run that read ``rec-1``, after an earlier run that read ``rec-earlier`` and `steps`."""
    stream, world = Stream(), PipesHubLedgerWorld()
    ledger = SessionSourceLedger(tool_names=TOOL_NAMES, **init)
    _admit(stream, EARLIER, earlier_person)
    world.recorded(stream, EARLIER, "inv-e", ["rec-earlier"])
    _admit(stream, ENGINE, "p_alice")
    world.recorded(stream, ENGINE, "inv-1", ["rec-1"])
    for step in steps:
        step(world, stream)
    ledger.apply(stream.events)
    return ledger.every_source(ENGINE, accounted=accounted)


def _ran_code(_: PipesHubLedgerWorld, stream: Stream) -> None:
    _intent(stream, ENGINE, "inv-c", "pipeshub@sandbox/run_code")
    _outcome(stream, ENGINE, "inv-c")


def _took_in(label: dict[str, Any]) -> Callable[[PipesHubLedgerWorld, Stream], None]:
    """Code that took in a file: what its call says of the file's own sources."""

    def step(world: PipesHubLedgerWorld, stream: Stream) -> None:
        _ran_code(world, stream)
        _ = stream.add(
            CITATIONS_EVENT, {"callId": "inv-c", "skillLabels": [{"skill": "artifact", "label": label}]}, run_id=ENGINE,
        )

    return step


def test_a_session_that_read_only_records_names_all_it_read() -> None:
    assert _every() == READ


def test_what_was_read_as_an_agent_or_for_somebody_else_counts_for_a_file_s_readers() -> None:
    """Its owner is asked for less (`named_records`): a later turn can repeat any of it to anybody."""
    assert _every(reads_as_agent=True) == READ
    assert _every(earlier_person="p_bob") == READ


@pytest.mark.parametrize("run", [EARLIER, ENGINE], ids=["an-earlier-run", "an-earlier-attempt-of-this-run"])
def test_a_connector_s_result_anywhere_in_the_session_is_not_named(run: str) -> None:
    """The run's own tool list starts empty when it goes on in another process; its stream does not."""
    assert _every(lambda world, stream: world.unrecorded(stream, run, "inv-j")) is None


def test_code_that_ran_adds_nothing_the_session_does_not_name() -> None:
    assert _every(_ran_code) == READ
    assert _every(_ran_code, accounted=lambda _: False) is None


READ_BACK = "artifacts__get_artifact_content"


@pytest.mark.parametrize("tool_id", ["pipeshub@artifacts/get_artifact_content", f"pipeshub@artifacts/{READ_BACK}"])
@pytest.mark.parametrize("earlier", [False, True], ids=["this-turn", "an-earlier-turn"])
async def test_a_file_made_after_one_was_read_back_names_what_that_one_was_made_from(
    world: tuple[FakeGraphProvider, ArtifactRegistryService], earlier: bool, tool_id: str,
) -> None:
    graph, registry = world
    graph.add_record("rec-file", org_id=ORG, readers=("owner",))
    store = RegistryArtifactStore(registry, OWNER)
    known = await _published(store, sources=frozenset({"rec-file"}), named=None)

    async def every(*files: str | None, tool_id: str = tool_id) -> frozenset[str] | None:
        """One call for each of `files`; `None`: one by a worker that did not look."""
        turn = _Turn(run_id=EARLIER if earlier else ENGINE)
        for file in files:
            call, invocation = turn.asked(READ_BACK, tool_id)
            if file is not None:
                await note_artifact_inputs(turn.state, registry, OWNER, [{"artifact_id": file, "version": 1}], read_back=True)
            turn.worked(READ_BACK)
            if file is not None:
                await turn.answered(call)
            _outcome(turn.stream, turn.run_id, invocation)
        return _Turn(stream=turn.stream).every() if earlier else turn.every()

    assert await every(known) == await every(known, known) == {"rec-file"}
    # A worker that did not look, or the read of somebody else's tool, says nothing.
    assert await every(None) is await every(known, None) is None
    assert await every(known, tool_id="mcp-1@artifacts/get_artifact_content") is None
    # Its next version was made from what nobody can name.
    assert await every(await _published(store, sources=None, named=None)) is None


@pytest.mark.parametrize("how", ["cut-off-then-again", "side-by-side"])
async def test_a_read_of_a_file_never_goes_by_a_look_up_that_did_not_end(
    world: tuple[FakeGraphProvider, ArtifactRegistryService], monkeypatch: pytest.MonkeyPatch, how: str,
) -> None:
    graph, registry = world
    graph.add_record("rec-file", org_id=ORG, readers=("owner",))
    made = await _published(RegistryArtifactStore(registry, OWNER), sources=frozenset({"rec-file"}), named=None)
    state: dict[str, Any] = {SKILL_LABELS_STATE: [], "all_tool_results": []}
    asked, look = asyncio.Event(), registry.lineage.sources_of

    async def never(*_: object) -> None:
        asked.set()
        await asyncio.Event().wait()

    def read() -> Any:  # noqa: ANN401
        return note_artifact_inputs(state, registry, OWNER, [{"artifact_id": made, "version": 1}], read_back=True)

    monkeypatch.setattr(registry.lineage, "sources_of", never)
    first = asyncio.create_task(read())
    await asked.wait()
    if how == "cut-off-then-again":
        first.cancel()
        _ = await asyncio.wait([first])
    monkeypatch.setattr(registry.lineage, "sources_of", look)
    await read()
    state["all_tool_results"].append({"tool_name": "artifacts__get_artifact_content", "status": "success"})
    assert request_sources(state) == {"rec-file"}
    assert CitationJournal(SimpleNamespace(tool_state=state)).delta("inv-r") == {"callId": "inv-r", "knownRecordIds": ["rec-file"]}
    # A second read that no look-up stands for is not known, whatever the first one said.
    state["all_tool_results"].append({"tool_name": "artifacts__get_artifact_content", "status": "success"})
    assert request_sources(state) is None
    _ = first.cancel()


@pytest.mark.parametrize("later_turn", [False, True], ids=["the-same-turn", "a-later-turn"])
@pytest.mark.parametrize("write", ["save_artifact", "update_artifact"])
async def test_a_file_written_after_one_was_read_back_opens_with_that_one_s_sources(
    world: tuple[FakeGraphProvider, ArtifactRegistryService], monkeypatch: pytest.MonkeyPatch, write: str, later_turn: bool,
) -> None:
    """Through the tools themselves, in a durable run: read back, then saved under the same name or updated."""
    graph, registry = world
    graph.add_record("rec-file", org_id=ORG, readers=("owner", "reader"))
    for person in ("owner", "reader", "stranger"):
        graph.add_user(person)
        graph.access.user(person, ORG)
    blob = registry._blob_store

    async def fetch(*, org_id: str, storage_document_id: str, version: int | None = None, **_: object) -> bytes:
        return await blob.get_buffer(org_id, storage_document_id, version)

    monkeypatch.setattr("app.agents.actions.util.blob_staging.fetch_blob_bytes", fetch)
    made = await _published(RegistryArtifactStore(registry, OWNER), sources=frozenset({"rec-file"}), named=None)
    tools = {"conversation_id": "conv-1", "graph_provider": graph, "blob_store": blob}
    turn = _Turn(run_id=EARLIER, **tools)
    call, invocation = turn.asked(READ_BACK, "pipeshub@artifacts/get_artifact_content")
    ok, body = await ArtifactManager(turn.state).get_artifact_content(made)  # type: ignore[arg-type]
    assert ok, body
    turn.worked(READ_BACK)
    await turn.answered(call)
    _outcome(turn.stream, EARLIER, invocation)
    if later_turn:
        turn = _Turn(stream=turn.stream, **tools)
    manager = ArtifactManager(turn.state)  # type: ignore[arg-type]
    if write == "save_artifact":
        ok, body = await manager.save_artifact(name="a.md", content="# v2", mime_type="text/markdown")
    else:
        ok, body = await manager.update_artifact(made, "# v2")
    assert ok, body
    assert json.loads(body)["version"] == 2
    entry = max(await registry.lineage.provenance_of(made), key=lambda e: e.version)
    assert (entry.version, entry.source_record_ids) == (2, ["rec-file"])
    await graph.batch_create_edges([{
        "from_id": person, "from_collection": "users", "to_id": made, "to_collection": CollectionNames.RECORDS.value,
        "role": "READER", "type": "USER", "grantedVia": ARTIFACT_SHARE_GRANT,
    } for person in ("reader", "stranger")], CollectionNames.PERMISSION.value)
    for person in ("reader", "stranger"):
        graph.access.grant(made, user=person)
    assert await registry.get_content(actor=Actor(org_id=ORG, user_id="reader"), artifact_id=made) == b"# v2"
    with pytest.raises(ArtifactNotFoundError):
        _ = await registry.get_content(actor=Actor(org_id=ORG, user_id="stranger"), artifact_id=made)


def test_what_code_took_in_is_known_only_where_the_call_says_it() -> None:
    assert _every(_took_in(
        {"complete": True, "sources": [{"kind": "indexed", "recordId": "rec-file"}], "unnamedReads": False},
    )) == READ | {"rec-file"}
    assert _every(_took_in({"complete": False, "sources": []})) is None
    live = {"kind": "live", "connector": "DRIVE", "externalRecordId": "f"}
    assert _every(_took_in({"complete": True, "sources": [live], "unnamedReads": False})) is None


def _spawned(child_run_id: str) -> dict[str, Any]:
    """What Node writes of a child on its parent's stream. Without one of these fields the whole run is unreadable."""
    return {"childRunId": child_run_id, "invocationId": "inv-1", "grantDigest": DIGEST}


def test_what_a_child_run_read_is_not_in_the_session() -> None:
    def spawned(_: PipesHubLedgerWorld, stream: Stream) -> None:
        _ = stream.add("child.spawned", _spawned("run_child"), run_id=ENGINE, writer="node")

    assert _every(spawned) is None


def _asked_for_a_child(run: str) -> SessionSourceLedger:
    """A session whose ``run`` asked for a child that handed ``rec-1`` back, seen by the later run ``ENGINE``."""
    stream, world = Stream(), PipesHubLedgerWorld()
    _admit(stream, EARLIER, "p_alice")
    if run == ENGINE:
        world.ended(stream, EARLIER)
        _admit(stream, ENGINE, "p_alice")
    _ = stream.add("child.spawned", _spawned("run_first"), run_id=run, writer="node")
    world.recorded(stream, run, "inv-1", ["rec-1"])
    if run == EARLIER:
        world.ended(stream, EARLIER)
        _admit(stream, ENGINE, "p_alice")
    world.ledger.apply(stream.events)
    return world.ledger


def _child_of(ledger: SessionSourceLedger | GrantingLedger) -> SessionSourceLedger:
    """The ledger of a child ``ENGINE`` asks for now, from the label its admission pins."""
    spec: Any = SimpleNamespace(extensions={"x.pipeshub": {INHERITED_LABEL_KEY: ledger.context_label(ENGINE)}})
    child, stream = SessionSourceLedger(
        inherited=inherited_label(spec), inherited_records=inherited_records(spec),
        inherited_unnamed=inherited_unnamed_reads(spec),
    ), Stream()
    admitted = {"runKind": "child", "principalRef": "p_alice", "parentRunId": ENGINE}
    _ = stream.add("run.admitted", admitted, run_id="run_child", writer="node")
    child.apply(stream.events)
    return child


ASKED = pytest.mark.parametrize("run", [EARLIER, ENGINE], ids=["in-an-earlier-turn", "in-the-same-run"])


@ASKED
def test_a_file_made_after_a_child_ran_does_not_say_it_names_every_source(run: str) -> None:
    parent = _asked_for_a_child(run)
    child = _child_of(GrantingLedger(parent))
    grandchild = _child_of(parent)
    for ledger, made_by in ((parent, ENGINE), (child, "run_child"), (GrantingLedger(child), "run_child"), (grandchild, "run_child")):
        assert file_records(ledger, made_by) is None
        assert named_records(ledger, made_by) == {"rec-1"}
    assert child.every_source("run_child", accounted=adds_no_content) is None
    assert child.context_label("run_child")["unnamedReads"] is True


@ASKED
def test_what_an_approval_goes_by_is_the_same_after_a_child_ran(run: str) -> None:
    """The flow rule reads ``source_records``, for the run and for a child it asks for: no question more than before."""
    parent = _asked_for_a_child(run)
    child = _child_of(parent)
    assert parent.source_records(ENGINE) == child.source_records("run_child") == {"rec-1"}
    stream = Stream()
    _admit(stream, ENGINE, "p_alice")
    _ = stream.add("child.spawned", _spawned("run_first"), run_id=ENGINE, writer="node")
    nothing_read = SessionSourceLedger()
    nothing_read.apply(stream.events)
    assert sensitivity_of(nothing_read.source_records(ENGINE)) == "public"
    assert sensitivity_of(_child_of(nothing_read).source_records("run_child")) == "public"
    assert file_records(_child_of(nothing_read), "run_child") is None


def test_the_first_child_s_file_names_every_source() -> None:
    parent = PipesHubLedgerWorld()
    stream = Stream()
    _admit(stream, ENGINE, "p_alice")
    parent.recorded(stream, ENGINE, "inv-1", ["rec-1"])
    parent.ledger.apply(stream.events)
    assert parent.ledger.context_label(ENGINE)["unnamedReads"] is False
    child = _child_of(parent.ledger)
    assert file_records(child, "run_child") == {"rec-1"}
    # So does a file of a child that child asks for.
    assert child.context_label("run_child")["unnamedReads"] is False


def test_a_child_whose_label_does_not_say_whether_reads_are_missing_names_not_every_source() -> None:
    """The label of an older worker, or of a child admitted before the update."""
    label = {"complete": True, "sources": [{"kind": "indexed", "recordId": "rec-1"}]}
    for said, names in ((label, None), ({**label, "unnamedReads": True}, None), ({**label, "unnamedReads": False}, {"rec-1"})):
        child = _child_of(SimpleNamespace(context_label=lambda _, said=said: said))  # type: ignore[arg-type]
        assert file_records(child, "run_child") == names
        assert child.source_records("run_child") == named_records(child, "run_child") == {"rec-1"}


@ASKED
async def test_the_second_child_s_file_is_its_maker_s_and_closes_with_what_the_first_handed_back(
    world: tuple[FakeGraphProvider, ArtifactRegistryService], run: str,
) -> None:
    graph, registry = world
    reader = Actor(org_id=ORG, user_id="reader")
    graph.add_user("reader")
    graph.access.user("reader", ORG)
    child = _child_of(_asked_for_a_child(run))
    made = await _published(
        RegistryArtifactStore(registry, OWNER), sources=file_records(child, "run_child"),
        named=named_records(child, "run_child"),
    )
    await graph.batch_create_edges([{
        "from_id": "reader", "from_collection": "users", "to_id": made, "to_collection": CollectionNames.RECORDS.value,
        "role": "READER", "type": "USER", "grantedVia": ARTIFACT_SHARE_GRANT,
    }], CollectionNames.PERMISSION.value)
    graph.access.grant(made, user="reader")
    with pytest.raises(ArtifactNotFoundError):
        _ = await registry.get_content(actor=reader, artifact_id=made)
    assert await registry.get_content(actor=OWNER, artifact_id=made) == b"v1"
    graph.access.revoke("rec-1", user="owner")
    with pytest.raises(ArtifactNotFoundError):
        _ = await registry.get_content(actor=OWNER, artifact_id=made)


@pytest.mark.parametrize("said", [{"unnamedReads": True}, {}], ids=["written-after-a-child-ran", "saved-before-labels-said-it"])
def test_a_skill_whose_reads_are_not_all_named_makes_a_file_s_sources_unknown(said: dict[str, Any]) -> None:
    label = {"complete": True, "sources": [], **said}
    assert _every(_took_in(label)) is None
    stream, world = Stream(), PipesHubLedgerWorld()
    _admit(stream, ENGINE, "p_alice")
    _took_in(label)(world, stream)
    world.ledger.apply(stream.events)
    assert file_records(world.ledger, ENGINE) is None
    assert world.ledger.context_label(ENGINE)["unnamedReads"] is True


def _given_a_memory(said: dict[str, bool], *, looked_up: bool) -> Callable[[PipesHubLedgerWorld, Stream], None]:
    """The run is given a memory at its start, or looks it up: with what its label says of missing reads."""
    label = {"complete": True, "sources": [{"kind": "indexed", "recordId": "rec-told"}], **said}

    def step(_: PipesHubLedgerWorld, stream: Stream) -> None:
        if looked_up:
            entry = {"skill": f"{MEMORY_LABEL_PREFIX}mem-1", "label": label}
            _ = stream.add(CITATIONS_EVENT, {"callId": "inv-m", "skillLabels": [entry]}, run_id=ENGINE)
        else:
            entry = {"memoryId": "mem-1", "scope": "user", "kind": "fact", "label": label}
            _ = stream.add(MEMORY_RECALLED_EVENT, {"entries": [entry], "chars": 1, "truncated": False}, run_id=ENGINE)

    return step


@pytest.mark.parametrize("looked_up", [False, True], ids=["given-at-the-start", "looked-up"])
def test_a_file_names_every_source_only_when_a_memory_says_nothing_is_missing(looked_up: bool) -> None:
    assert _every(_given_a_memory({"unnamedReads": False}, looked_up=looked_up)) == READ | {"rec-told"}
    assert _every(_given_a_memory({"unnamedReads": True}, looked_up=looked_up)) is None
    # Stored before memories said it.
    assert _every(_given_a_memory({}, looked_up=looked_up)) is None


@pytest.mark.parametrize("missing", [False, True], ids=["all-named", "reads-missing"])
@pytest.mark.parametrize("looked_up", [False, True], ids=["given-at-the-start", "looked-up"])
async def test_a_file_made_with_a_memory_is_its_maker_s(
    world: tuple[FakeGraphProvider, ArtifactRegistryService], looked_up: bool, missing: bool,
) -> None:
    graph, registry = world
    reader = Actor(org_id=ORG, user_id="reader")
    graph.add_user("reader")
    graph.access.user("reader", ORG)
    graph.add_record("rec-told", org_id=ORG, readers=("owner", "reader"))
    stream, made_by = Stream(), PipesHubLedgerWorld()
    _admit(stream, ENGINE, "p_alice")
    _given_a_memory({"unnamedReads": missing}, looked_up=looked_up)(made_by, stream)
    made_by.ledger.apply(stream.events)
    made = await _published(
        RegistryArtifactStore(registry, OWNER), sources=file_records(made_by.ledger, ENGINE),
        named=named_records(made_by.ledger, ENGINE),
    )
    await graph.batch_create_edges([{
        "from_id": "reader", "from_collection": "users", "to_id": made, "to_collection": CollectionNames.RECORDS.value,
        "role": "READER", "type": "USER", "grantedVia": ARTIFACT_SHARE_GRANT,
    }], CollectionNames.PERMISSION.value)
    graph.access.grant(made, user="reader")
    # A memory is one person's: whoever else may read all it was learned from does not open the file, its maker does.
    with pytest.raises(ArtifactNotFoundError):
        _ = await registry.get_content(actor=reader, artifact_id=made)
    assert await registry.get_content(actor=OWNER, artifact_id=made) == b"v1"


def test_the_earlier_answers_a_run_was_given_are_among_its_sources() -> None:
    assert _every(lambda _, stream: _history_named(stream, EARLIER, "rec-given")) == READ | {"rec-given"}


def test_what_a_run_started_with_must_be_known_too() -> None:
    parent = SourceLabel[LabelSource](True, frozenset({LabelSource("indexed", record_id="rec-parent")}))
    assert _every(inherited=parent, inherited_unnamed=False) == READ | {"rec-parent"}
    assert _every(inherited=parent) is None
    assert _every(inherited=SourceLabel[LabelSource](False, frozenset()), inherited_unnamed=False) is None
    live = LabelSource("live", connector="DRIVE", external_record_id="f")
    assert _every(inherited=SourceLabel[LabelSource](True, frozenset({live})), inherited_unnamed=False) is None
    assert _every(pinned_run=ENGINE) is None


def test_a_session_nothing_was_read_from_yet_names_nothing() -> None:
    assert SessionSourceLedger().every_source(ENGINE, accounted=adds_no_content) is None


@pytest.mark.parametrize("sources", [["rec-1"], [], None])
async def test_what_a_run_s_input_files_were_made_from_is_among_its_sources(
    world: tuple[FakeGraphProvider, ArtifactRegistryService], sources: list[str] | None,
) -> None:
    """The run is handed the files, no tool call reads them: its first turn says what they were made from."""
    _, registry = world
    given = await _published(
        RegistryArtifactStore(registry, OWNER), sources=None if sources is None else frozenset(sources), named=None,
    )
    state: dict[str, Any] = {}
    source = run_input_source(
        registry, OWNER, InMemoryBinaryObjectStore(), object_scope=lambda b: session_scope(b.tenant, b.scope),
        deployment_max_bytes=1 << 20, pinned_max_mb=None, state=state,
    )
    (file,) = await source.resolve(RUN, [InputArtifactRef(given)])
    assert [(p.artifact_id, p.version) for p in noted_inputs(state)] == [(given, file.source.version)]

    citations, log = CitationJournal(SimpleNamespace(tool_state=state)), HarnessLog.named("t")

    def recorded() -> NewEvent | None:
        delta = citations.delta()
        return citations_event(delta, log=log) if delta is not None else None

    presenter = PipesHubEngineRunPresenter(given=recorded)
    events = presenter.started(ProgressStamp("t", "turn-1", itertools.count(1).__next__), "sum it up")
    stream, ledger = Stream(), SessionSourceLedger()
    _admit(stream, ENGINE, "p_alice")
    for event in events:
        if event.type == CITATIONS_EVENT:
            _ = stream.add(event.type, dict(event.data), run_id=ENGINE)
    ledger.apply(stream.events)
    assert file_records(ledger, ENGINE) == (None if sources is None else frozenset(sources))
    assert ledger.answer_label(ENGINE)["complete"] is (sources is not None)


@pytest.mark.parametrize("marked", [True, False])
@pytest.mark.parametrize("files", [("art-1",), ()])
async def test_an_engine_run_is_built_to_say_what_its_input_files_were_made_from(files: tuple[str, ...], marked: bool) -> None:
    rig, seen = EngineRig(), []
    environment = rig.assembler._environment_factory

    async def remembered(*args: Any) -> Any:  # noqa: ANN401
        seen.append(await environment(*args))
        return seen[-1]

    rig.assembler._environment_factory = remembered
    rig.world.journal.admit("run-in", org_id=w.ORG, session_id="ses-in", spec=w.pinned_spec(tool_ids=[]), input_text="q")
    claimed = await rig.world.journal.claim("run-in", worker_id="w-in")
    assert claimed is not None
    claim = replace(w.node_claim(claimed), input_artifacts=tuple(InputArtifactRef(f) for f in files))
    if not marked:
        claim = replace(claim, accepts=frozenset())
    built = await rig.assembler.build(replace(
        rig.world.kernel().attempt_of(claim, engine_profile()), hold=PendingHold(), effect_log=RequestEffectLog(),
    ))
    state = seen[0].context.tool_state
    assert built.inputs is not None and built.inputs._state is state
    remember_named(state, ["rec-1"])
    events = built.presenter.started(ProgressStamp("t", "turn-1", itertools.count(1).__next__), "sum it up")
    said = {"knownRecordIds": ["rec-1"], "skillLabels": [marks_unnamed(claim.attempt_id)]}
    # A journal that can't take the mark is told of the files' sources alone.
    assert [e.data for e in events if e.type == CITATIONS_EVENT] == [said if marked else {"knownRecordIds": ["rec-1"]}][: marked or len(files)]


LATER = "att-later"
RESPONSE: dict[str, Any] = {"messageRef": {"sha256": "0" * 64, "size": 1}, "toolCalls": []}
TOOK_IN = pytest.mark.parametrize(("event", "data"), [
    ("loop.state_saved", {"slots": {"pre_run.goal": {}}}),
    ("model.response", {**RESPONSE, "provider": "anthropic"}),
    ("model.response", RESPONSE),
    ("turn.started", {"turn": 1, "inputs": [{"artifactId": "art-1"}]}),
    ("tool.outcome", {"invocationId": "inv-1", "status": "ok"}),
    ("tool.outcome", {"invocationId": "inv-1", "status": "error"}),
], ids=["before-the-first-call", "a-model-call", "a-call-of-no-provider", "an-engine-s-files", "a-result", "an-error"])


@TOOK_IN
@pytest.mark.parametrize("run", [EARLIER, ENGINE], ids=["an-earlier-turn", "this-run"])
def test_a_file_names_every_source_only_when_each_attempt_marks_what_no_id_names(
    event: str, data: dict[str, Any], run: str,
) -> None:
    """A worker from before the mark says nothing of the files it told the model of: whatever it took in is not known."""

    def lacks(*say: Callable[[Stream], None]) -> bool:
        stream, ledger = Stream(), SessionSourceLedger()
        _admit(stream, EARLIER, "p_alice")
        _admit(stream, ENGINE, "p_alice")
        if event == "tool.outcome":
            _intent(stream, run, "inv-1", "pipeshub@agents/coding_agent")
        _ = stream.add(event, data, run_id=run, attempt_id=LATER)
        for each in say:
            each(stream)
        ledger.apply(stream.events)
        if ledger.unnamed_reads(ENGINE):
            assert ledger.every_source(ENGINE, accounted=adds_no_content) is None
            assert file_records(ledger, ENGINE) is None
            assert ledger.context_label(ENGINE)["unnamedReads"] is True
        return ledger.unnamed_reads(ENGINE)

    assert lacks()
    assert not lacks(lambda s: _marks(s, run, attempt_id=LATER))
    # Another run's word, or another attempt's repeated in this one, is not this attempt's.
    other = ENGINE if run == EARLIER else EARLIER
    assert lacks(lambda s: _marks(s, other, attempt_id=LATER))
    assert lacks(lambda s: _marks(s, run, attempt_id=LATER, of=ATTEMPT))


@pytest.mark.parametrize(("event", "data", "writer"), [
    ("model.response", {**RESPONSE, "provider": "engine"}, "worker"),
    ("turn.started", {"turn": 2}, "worker"),
    ("loop.state_saved", {"slots": {"budget": 1}}, "worker"),
    ("tool.outcome", {"invocationId": "inv-1", "status": "cancelled"}, "worker"),
    ("tool.outcome", {"invocationId": "inv-1", "status": "error"}, "node"),
], ids=["an-engine-s-answer", "a-turn-without-files", "the-loop-s-own-state", "a-cancelled-call", "node-s-own"])
def test_an_attempt_that_took_nothing_in_need_not_say_it(event: str, data: dict[str, Any], writer: str) -> None:
    stream, ledger = Stream(), SessionSourceLedger()
    _admit(stream, EARLIER, "p_alice")
    if event == "tool.outcome":
        _intent(stream, EARLIER, "inv-1", "pipeshub@agents/coding_agent")
    _ = stream.add(event, data, run_id=EARLIER, writer=writer, attempt_id=LATER)
    ledger.apply(stream.events)
    assert not ledger.unnamed_reads(EARLIER)


async def test_each_attempt_says_once_that_it_marks_what_no_id_names() -> None:
    state: dict[str, Any] = {SKILL_LABELS_STATE: [], "known_record_ids": {"rec-1"}}
    journal = CitationJournal(SimpleNamespace(tool_state=state), attempt_id=ATTEMPT)
    first = journal.delta()
    assert first == {"knownRecordIds": ["rec-1"], "skillLabels": [marks_unnamed(ATTEMPT)]}
    assert journal.delta() is None
    # The next attempt reads that back, and says it for itself.
    stream = Stream()
    _ = stream.add(CITATIONS_EVENT, dict(first), run_id=ENGINE)
    resumed = CitationJournal(SimpleNamespace(tool_state={SKILL_LABELS_STATE: []}, root_agent_spec=None), attempt_id=LATER)
    await resumed.restore(stream.events)
    assert resumed.delta("c1") == {"callId": "c1", "skillLabels": [marks_unnamed(LATER)]}
    # What an answer or a sub-agent's journal reads of the state is not the attempt's word, nor can every journal take it.
    assert CitationJournal(SimpleNamespace(tool_state={SKILL_LABELS_STATE: []})).delta() is None
    assert CitationJournal(SimpleNamespace(tool_state={}), attempt_id=ATTEMPT).delta() is None


def test_an_attempt_that_takes_over_says_it_with_its_first_response() -> None:
    context: Any = SimpleNamespace(tool_state={SKILL_LABELS_STATE: []}, chat_state={}, include_retrieval_context=False)
    presenter = PipesHubPresenter(context, ToolRegistry(), citations=CitationJournal(context, attempt_id=LATER))
    first = presenter.response(AssistantMessage(content="Hello"))
    assert first[0].type == CITATIONS_EVENT and first[0].data == {"skillLabels": [marks_unnamed(LATER)]}
    assert [e for e in presenter.response(AssistantMessage(content="Hello again")) if e.type == CITATIONS_EVENT] == []


class _Turn:
    """A run whose calls are presented and journaled as the loop does it, with sub-agents that work on its own state."""

    def __init__(self, *, stream: Stream | None = None, run_id: str = ENGINE, **state: object) -> None:
        self.state: dict[str, Any] = {
            "org_id": ORG, "user_id": "owner", SKILL_LABELS_STATE: [], "all_tool_results": [], "virtual_record_id_to_result": {},
            **state,
        }
        self.stream, self.ledger, self.turns, self.run_id = stream or Stream(), SessionSourceLedger(), 0, run_id
        context = SimpleNamespace(tool_state=self.state, root_agent_spec=None, conversation_id=None)
        self.presenter = PipesHubPresenter(
            context, ToolRegistry(), citations=CitationJournal(context, attempt_id=ATTEMPT), lists_sources=True,
        )
        _ = self.stream.add("run.admitted", {"runKind": "interactive", "principalRef": "p_alice"}, run_id=run_id, writer="node")
        bind_session_records(self.state, lambda: self.ledger.named_records(run_id), self.every)

    def every(self) -> frozenset[str] | None:
        self.ledger.apply(self.stream.events)
        return self.ledger.every_source(self.run_id, accounted=adds_no_content, reads_file=reads_chat_file)

    def asked(self, name: str, tool_id: str | None = None, *, call_id: str | None = None) -> tuple[ToolCall, str]:
        self.turns += 1
        call, invocation = ToolCall(id=call_id or f"call-{self.turns}", name=name, arguments={"goal": "g"}), f"t{self.turns}.0"
        asked: Any = [{"callId": call.id, "modelName": name, "argsDigest": DIGEST}]
        usage: Any = {"inputTokens": 1, "outputTokens": 1}
        ref: Any = {"ref": "cas/m", "hash": DIGEST, "size": 1}
        _ = self.stream.add("turn.started", {"turn": self.turns}, run_id=self.run_id)
        _ = self.stream.add("model.response", {
            "messageRef": ref, "toolCalls": asked, "usage": usage, "provider": "p", "transport": "t",
        }, run_id=self.run_id)
        self.add(self.presenter.response(AssistantMessage(content="", tool_calls=[call])))
        _intent(self.stream, self.run_id, invocation, tool_id or f"pipeshub@agents/{name}")
        return call, invocation

    def add(self, events: Iterable[NewEvent]) -> None:
        for event in events:
            _ = self.stream.add(event.type, dict(event.data), run_id=self.run_id)

    def worked(self, *tools: str, reads: Iterable[str] = ()) -> None:
        self.state["all_tool_results"] += [{"tool_name": tool, "status": "success"} for tool in tools]
        self.state["virtual_record_id_to_result"] |= {
            f"vr-{r}": {"id": r, "connector_name": "CONFLUENCE"} for r in reads
        }

    async def answered(self, call: ToolCall, *, error: bool = False) -> None:
        result = ToolResult(tool_call_id=call.id, name=call.name, content="done", is_error=error)
        self.add(await self.presenter.result(call, result))

    async def sub_agent(self, name: str, *tools: str, reads: Iterable[str] = (), error: bool = False) -> None:
        call, invocation = self.asked(name)
        self.worked(*tools, reads=reads)
        self.worked(name)
        await self.answered(call, error=error)
        _outcome(self.stream, self.run_id, invocation, "error" if error else "ok")


SEARCHED = ("internal_exploration_agent", "knowledgegraph__search")


async def test_a_file_made_after_several_sub_agents_opens_for_whoever_can_open_every_source_of_each(
    world: tuple[FakeGraphProvider, ArtifactRegistryService],
) -> None:
    graph, registry = world
    turn, sources = _Turn(), ["rec-1", "rec-2", "rec-3"]
    await turn.sub_agent(*SEARCHED, reads=["rec-1", "rec-2"])
    await turn.sub_agent("coding_agent", "run_code")
    await turn.sub_agent("coding_agent", "dynamic__web_search", "web_agent", "run_code", reads=["rec-3"])
    # The third works on what those before it read, and its own code's files are made while it is still at work.
    _ = turn.asked("coding_agent")
    turn.worked("run_code")
    assert turn.every() == request_sources(turn.state) == frozenset(sources)
    made = await registry.register(
        actor=OWNER, name="report.md", artifact_type=ArtifactType.DOCUMENT, mime_type="text/markdown", content=b"v1", conversation_id="conv-1",
    )
    await registry.record_derivation(
        output_artifact_id=made.artifact_id, output_version=1, provenance=request_provenance(turn.state, task_id="t"),
    )
    for person in ("all", "lacks-first", "lacks-last"):
        graph.add_user(person)
        graph.access.user(person, ORG)
        graph.access.grant(made.artifact_id, user=person)
    await graph.batch_create_edges([{
        "from_id": person, "from_collection": "users", "to_id": made.artifact_id, "to_collection": CollectionNames.RECORDS.value,
        "role": "READER", "type": "USER", "grantedVia": ARTIFACT_SHARE_GRANT,
    } for person in ("all", "lacks-first", "lacks-last")], CollectionNames.PERMISSION.value)
    for record in sources:
        graph.add_record(record, org_id=ORG, readers=(
            "owner", "all", *(["lacks-first"] if record != "rec-1" else []), *(["lacks-last"] if record != "rec-3" else []),
        ))
    assert await registry.get_content(actor=Actor(org_id=ORG, user_id="all"), artifact_id=made.artifact_id) == b"v1"
    for person in ("lacks-first", "lacks-last"):
        with pytest.raises(ArtifactNotFoundError):
            _ = await registry.get_content(actor=Actor(org_id=ORG, user_id=person), artifact_id=made.artifact_id)


async def test_an_answer_that_ran_code_lists_all_that_reached_it_and_nothing_when_something_is_not_known() -> None:
    turn = _Turn()
    await turn.sub_agent(*SEARCHED, reads=["rec-2", "rec-1"])
    await turn.sub_agent("coding_agent", "run_code")
    listed = turn.presenter._answer_sources()
    assert listed is not None and listed.type == CITATIONS_EVENT
    [entry] = listed.data["skillLabels"]
    assert entry == {"skill": ANSWER_SOURCES, "label": {
        "complete": True, "unnamedReads": False,
        "sources": [{"kind": "indexed", "recordId": "rec-1"}, {"kind": "indexed", "recordId": "rec-2"}],
    }}
    # It told the run nothing: the run's label and what a later turn is told are as before.
    label = citation_sources(listed.data)
    assert label.complete and not label.sources
    turn.add([listed])
    assert turn.every() == frozenset({"rec-1", "rec-2"})

    await turn.sub_agent("coding_agent", "mcp_atlassian_search", "run_code")
    assert turn.presenter._answer_sources() is None


async def _answers(turn: _Turn) -> bool:
    """The run ends with an answer; whether all that reached it is listed right before it."""
    if not turn.turns:
        # What the first response of an attempt journals.
        turn.add(turn.presenter.response(AssistantMessage(content="42")))
    turn.ledger.apply(turn.stream.events)
    context = make_context(protocol="agui", run_id=turn.run_id)
    context.tool_state = turn.state
    presenter = PipesHubPresenter(context, ToolRegistry(), lists_sources=True)
    presenter.use_context(lambda: turn.ledger.label_for(turn.run_id).complete)
    ended = await presenter.finalize(RunEnding(
        outcome="answered", texts=("42",), events=tuple(e for e in turn.stream.events if e.run_id == turn.run_id),
    ))
    turn.add(ended)
    at = [e.type for e in ended].index(ANSWER_EVENT)
    return at > 0 and ANSWER_SOURCES in str(ended[at - 1].data)


@pytest.mark.parametrize("reader", [None, "agent-1"], ids=["one-s-own-agent", "a-service-agent"])
async def test_every_answer_after_one_that_ran_code_lists_what_reached_it_until_one_read_what_no_list_names(reader: str | None) -> None:
    state = {"service_agent": True, "knowledge_user_id": reader} if reader else {}
    turn = _Turn(run_id="run-0", **state)
    await turn.sub_agent(*SEARCHED, reads=["rec-1"])
    await turn.sub_agent("coding_agent", "run_code")
    assert await _answers(turn)
    # Plain answers: each one's own work is known and nothing, the turns before it are not.
    for n in range(1, 4):
        turn = _Turn(stream=turn.stream, run_id=f"run-{n}", **state)
        assert await _answers(turn), n
        assert turn.every() == frozenset({"rec-1"})
    # The one in the middle asked a connector: no list names what it brought, for it and for all that follow.
    turn = _Turn(stream=turn.stream, run_id="run-4", **state)
    await turn.sub_agent("coding_agent", "jira__search_issues", reads=["rec-1"])
    assert not await _answers(turn)
    for n in (5, 6):
        turn = _Turn(stream=turn.stream, run_id=f"run-{n}", **state)
        assert not await _answers(turn), n


async def test_a_chat_whose_answers_all_say_what_they_used_lists_nothing_beside_them() -> None:
    turn = _Turn(run_id="run-0")
    assert not await _answers(turn)
    turn = _Turn(stream=turn.stream, run_id="run-1")
    assert not await _answers(turn)


# What the fetch connected to for a page on each host; "gone.example.net" is one it can't tell for.
CONNECTED = {"wiki.example.com": "203.0.113.4", "docs.example.org": "151.101.0.223"}


def _page(*hosts: str, text: str = "The page's text.") -> ToolOutput:
    """What ``fetch_url`` answers: the page's text, and beside it the hosts and addresses it was read from."""
    return ToolOutput(
        success=True, data=text, read_hosts=hosts, read_addresses=tuple(CONNECTED[h] for h in hosts if h in CONNECTED),
    )


def _no_page(success: bool = True) -> ToolOutput:
    return ToolOutput(success=success, data=json.dumps({"ok": False, "error_type": "blocked"}) if success else "")


def _addressed(turn: _Turn, entries: list[str] | None) -> HookRegistry:
    """The hooks of a run whose organization declares `entries` as its own addresses; `None`: they can't be read."""

    async def reachability() -> PublicReachability:
        if entries is None:
            raise RuntimeError("not read")
        return PublicReachability.of(entries)

    hooks = HookRegistry()
    mark_org_only_reads(hooks, PageReview(reachability), turn.state)
    return hooks


def _scope(name: str) -> Any:  # noqa: ANN401
    """The scope of a call as `resolve_tool_name` reads it, whichever agent of the run makes it."""
    tools = SimpleNamespace(has_path=lambda _path: True, resolve=lambda _path: SimpleNamespace(name=name))
    return SimpleNamespace(turn=SimpleNamespace(run=SimpleNamespace(runtime=SimpleNamespace(tool_registry=tools))))


async def _fetched(hooks: HookRegistry, answer: ToolOutput, *, name: str = "dynamic__fetch_url") -> None:
    _ = await hooks.on(HookEvent.POST_TOOL_USE).dispatch(ToolResultContext(
        tool_path="/dynamic/fetch_url", tool_use_id=uuid4(), tool_response=answer,
        scope=_scope(name),
    ))


async def _runs_code(hooks: HookRegistry, *tags: Tag, denied: bool = False) -> None:
    ctx = ToolCallContext(tool_path="/toolsets/coding_sandbox/run_code", tool_input={}, tags=tags)
    if denied:
        ctx.deny("no")
    _ = await hooks.on(HookEvent.PRE_TOOL_USE).dispatch(ctx)


def _whole(turn: _Turn) -> tuple[bool, bool, bool]:
    """Whether the run, a file made now and an answer written now each name all that reached them."""
    return turn.every() is not None, request_sources(turn.state) is not None, turn.presenter._answer_sources() is not None


def _called(stream: Stream, run_id: str, rule: str, status: str) -> None:
    """A connector's call of ``run_id``, journaled with the rule its record names."""
    _intent(stream, run_id, "inv-c", "tracker@1/get")
    _outcome(stream, run_id, "inv-c", status)
    provenance = {"readers": "public", "integrity": "first_party", "sources": []}
    _ = stream.add(PROVENANCE_EVENT, {"invocationId": "inv-c", "toolId": "tracker@1/get", "rule": rule, "provenance": provenance}, run_id=run_id)


@pytest.mark.parametrize("run", [EARLIER, ENGINE], ids=["an-earlier-turn-s", "this-run-s"])
def test_a_connector_call_that_failed_leaves_the_session_s_later_files_unnamed_and_approvals_as_they_were(run: str) -> None:
    def ledger(*rules: str) -> SessionSourceLedger:
        stream, sessions = Stream(), SessionSourceLedger()
        for admitted in (EARLIER, ENGINE):
            _admit(stream, admitted, "p_alice")
        PipesHubLedgerWorld().recorded(stream, ENGINE, "inv-1", ["rec-1"])
        for rule in rules:
            _called(stream, run, rule, "error")
        sessions.apply(stream.events)
        return sessions

    for named in (ledger(), ledger("connector_refused")):
        assert not named.unnamed_reads(ENGINE)
        assert named.every_source(ENGINE, accounted=adds_no_content) == {"rec-1"}
    # An older worker recorded a failed call by the plain rule, as it did a refused one.
    for failed in (ledger("connector_failed"), ledger("connector")):
        assert failed.unnamed_reads(ENGINE)
        assert failed.every_source(ENGINE, accounted=adds_no_content) is None and file_records(failed, ENGINE) is None
        assert failed.context_label(ENGINE)["unnamedReads"] is True
        assert failed.label_for(ENGINE) == ledger().label_for(ENGINE)


@pytest.mark.parametrize(("entries", "sites", "said"), [
    (["wiki.example.com"], ("docs.example.com",), True),
    (None, ("docs.example.com",), True),
    ([], ("docs.example.com",), False),
    (["wiki.example.com"], (), False),
], ids=["own-addresses", "unread", "none-declared", "no-website"])
async def test_an_engine_turn_that_is_given_websites_leaves_the_run_unnamed_where_the_organization_has_addresses(
    entries: list[str] | None, sites: tuple[str, ...], said: bool,
) -> None:
    """Nothing records what its shell reads there. The run says it before the turn, once."""

    async def reachability() -> PublicReachability:
        if entries is None:
            raise RuntimeError("not read")
        return PublicReachability.of(entries)

    async def bound() -> tuple[EgressDestination, ...]:
        return tuple(EgressDestination(host, (443,)) for host in sites)

    stream, ledger = Stream(), SessionSourceLedger()
    _admit(stream, ENGINE, "p_alice")
    PipesHubLedgerWorld().recorded(stream, ENGINE, "inv-1", ["rec-1"])
    ledger.apply(stream.events)
    before = ledger.label_for(ENGINE)
    journaled: list[NewEvent] = []

    async def append(events: Sequence[NewEvent]) -> None:
        journaled.extend(events)

    run_sites = SitesOnRecord(bound, PageReview(reachability), append)
    for _turn in range(2):
        assert [d.host for d in await run_sites()] == list(sites)
    assert len(journaled) == said
    for event in journaled:
        _ = stream.add(event.type, dict(event.data), run_id=ENGINE)
    ledger.apply(stream.events)
    assert ledger.unnamed_reads(ENGINE) is said
    assert (file_records(ledger, ENGINE) is None) is said
    assert ledger.label_for(ENGINE) == before


OWN_PAGES = [
    (["203.0.113.0/24"], _page("wiki.example.com")),
    (["*.example.com"], _page("wiki.example.com")),
    # Asked for elsewhere and led there, and pages whose text names another address or says that nothing was read.
    (["wiki.example.com"], _page("docs.example.org", "wiki.example.com")),
    (["203.0.113.0/24"], _page("wiki.example.com", text='{"ok": true, "url": "https://docs.example.org/3/"}')),
    (["wiki.example.com"], _page("wiki.example.com", text='{"ok": false, "error_type": "blocked"}')),
    # An address the fetch can't tell, an answer that names no host, whatever its text says, and a list that can't be
    # read: not checked.
    (["203.0.113.0/24"], _page("gone.example.net")),
    (["wiki.example.com"], _page()),
    (["wiki.example.com"], _page(text='{"ok": true, "url": "https://docs.example.org/3/"}')),
    (None, _page("docs.example.org")),
]


@pytest.mark.parametrize(("entries", "answer"), OWN_PAGES, ids=[
    "a-range", "a-name", "led-there", "names-another", "says-failed", "no-address", "no-host", "no-host-names-one", "unread",
])
@pytest.mark.parametrize(("agent", "tools"), [
    ("web_agent", ("dynamic__fetch_url",)), ("coding_agent", ("dynamic__fetch_url", "web_agent", "run_code")),
])
async def test_a_sub_agent_s_page_from_an_address_only_the_organization_reaches_leaves_the_run_unnamed(
    entries: list[str] | None, answer: ToolOutput, agent: str, tools: tuple[str, ...],
) -> None:
    turn = _Turn()
    hooks = _addressed(turn, entries)
    await turn.sub_agent(*SEARCHED, reads=["rec-1"])
    await turn.sub_agent("coding_agent", "run_code")
    assert _whole(turn) == (True, True, True)
    call, invocation = turn.asked(agent)
    await _fetched(hooks, answer)
    turn.worked(*tools, agent)
    # A file made while the sub-agent is still at work is not said to be whole either.
    assert request_sources(turn.state) is None
    await turn.answered(call)
    _outcome(turn.stream, turn.run_id, invocation, "ok")
    assert _whole(turn) == (False, False, False)


@pytest.mark.parametrize(("entries", "answer"), [
    (["203.0.113.0/24"], _page("docs.example.org")),
    (["wiki.example.com"], _page("gone.example.net")),
    ([], _page("wiki.example.com")),
    ([], _page()),
    (["203.0.113.0/24"], _no_page()),
    (None, _no_page()),
    (["203.0.113.0/24"], _no_page(success=False)),
], ids=["a-public-page", "names-only", "none-declared", "none-declared-no-address", "failed", "failed-unread", "error"])
async def test_a_sub_agent_s_public_page_or_one_it_could_not_read_leaves_the_run_named(
    entries: list[str] | None, answer: ToolOutput,
) -> None:
    turn = _Turn()
    hooks = _addressed(turn, entries)
    call, invocation = turn.asked("coding_agent")
    await _fetched(hooks, answer)
    turn.worked("dynamic__fetch_url", "web_agent", "run_code", "coding_agent")
    await turn.answered(call)
    _outcome(turn.stream, turn.run_id, invocation, "ok")
    assert _whole(turn) == (True, True, True)


@pytest.mark.parametrize("agent", ["coding_agent", None], ids=["a-sub-agent-s", "the-run-s-own"])
async def test_code_that_reaches_the_network_is_unnamed_where_the_organization_declares_addresses(agent: str | None) -> None:
    for entries, tags, whole in (
        (["wiki.example.com"], (), False),
        (["203.0.113.0/24"], (TAG_SINK_EXTERNAL,), False),
        (None, (), False),
        ([], (), True),
        (["wiki.example.com"], (TAG_SINK_NONE,), True),
        (["wiki.example.com"], (TAG_SINK_SELF,), True),
    ):
        turn = _Turn()
        hooks = _addressed(turn, entries)
        call, invocation = turn.asked(agent or "run_code", None if agent else "pipeshub@coding_sandbox/run_code")
        await _runs_code(hooks, *tags, denied=True)
        assert request_sources(turn.state) is not None
        await _runs_code(hooks, *tags)
        # Noted before the code runs: the files it leaves are registered with its result.
        assert (request_sources(turn.state) is not None) is whole, (entries, tags)
        turn.worked("run_code", *([agent] if agent else []))
        await turn.answered(call)
        _outcome(turn.stream, turn.run_id, invocation, "ok")
        assert _whole(turn) == (whole, whole, whole), (entries, tags)


async def test_an_answer_lists_nothing_it_can_t_list_whole_or_to_a_node_that_does_not_read_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turn = _Turn()
    await turn.sub_agent(*SEARCHED, reads=["rec-1", "rec-2"])
    assert turn.presenter._answer_sources() is not None
    turn.presenter._lists_sources = False
    assert turn.presenter._answer_sources() is None
    turn.presenter._lists_sources = True
    monkeypatch.setattr("app.harness.labels.MAX_LABEL_SOURCES", 1)
    assert turn.presenter._answer_sources() is None


@pytest.mark.parametrize("tools", [("jira__search_issues",), ("mcp_atlassian_search",), ("spawn_agent",)], ids=[
    "a-connector-s-action", "a-server-s-tool", "a-sub-agent-of-another-kind",
])
async def test_a_sub_agent_that_used_what_names_no_record_says_so(tools: tuple[str, ...]) -> None:
    turn = _Turn()
    await turn.sub_agent("coding_agent", *tools, reads=["rec-1"])
    assert turn.every() is None and turn.ledger.unnamed_reads(ENGINE)
    # So for the rest of the chat, whatever a later one says of itself.
    await turn.sub_agent(*SEARCHED, reads=["rec-2"])
    assert turn.every() is None


async def test_a_sub_agent_that_failed_is_not_known_whatever_it_read_before() -> None:
    turn = _Turn()
    await turn.sub_agent(*SEARCHED, reads=["rec-1"])
    assert turn.every() == {"rec-1"}
    await turn.sub_agent("coding_agent", "run_code", error=True)
    assert turn.every() is None and request_sources(turn.state) is None


async def test_a_workspace_whose_files_nobody_labelled_is_not_known_after_a_sub_agent() -> None:
    turn = _Turn()
    note_unlabelled_workspace(cast("Any", SimpleNamespace(tool_state=turn.state)))
    await turn.sub_agent("coding_agent", "run_code")
    assert turn.every() is None


@pytest.mark.parametrize("status", ["ok", "error"])
async def test_each_sub_agent_s_call_must_say_it_itself(status: str) -> None:
    """One whose process ended before it was presented left no word; another's does not stand for it."""
    turn = _Turn()
    await turn.sub_agent(*SEARCHED, reads=["rec-1"])
    call, invocation = turn.asked("coding_agent")
    assert turn.every() == {"rec-1"}
    _outcome(turn.stream, ENGINE, invocation, status)
    assert turn.every() is None
    _ = turn.stream.add(CITATIONS_EVENT, {"skillLabels": [call_said("call-1", named=True)]}, run_id=ENGINE)
    assert turn.every() is None
    _ = turn.stream.add(CITATIONS_EVENT, {"skillLabels": [call_said(call.id, named=True)]}, run_id=ENGINE)
    assert turn.every() == {"rec-1"}


async def test_one_word_never_stands_for_two_calls_of_one_id() -> None:
    """A provider can number its calls anew each turn."""
    turn = _Turn()
    for named in (frozenset(), None):
        call, invocation = turn.asked("coding_agent", call_id="call_0")
        turn.worked("coding_agent")
        if named is not None:
            await turn.answered(call)
        _outcome(turn.stream, ENGINE, invocation)
        assert turn.every() == named


async def test_a_sub_agent_s_word_is_needed_where_its_call_was_not_presented() -> None:
    for name in ("coding_agent", "call_tool"):
        turn = _Turn()
        _, invocation = turn.asked(name, "pipeshub@agents/coding_agent")
        _outcome(turn.stream, ENGINE, invocation)
        turn.stream.events[:] = [e for e in turn.stream.events if e.type != "x.pipeshub.tool.call_presented"]
        assert turn.every() is None, name


async def test_a_call_refused_or_cancelled_brought_nothing() -> None:
    turn = _Turn()
    _, refused = turn.asked("coding_agent")
    _ = turn.stream.add("tool.denied", {"invocationId": refused, "rule": "policy"}, run_id=ENGINE)
    _, cancelled = turn.asked("internal_exploration_agent")
    _outcome(turn.stream, ENGINE, cancelled, "cancelled")
    assert turn.every() == frozenset()


def test_every_composed_sub_agent_is_one_that_says_what_it_read() -> None:
    """A new one is not known until it is added, on purpose, to those that work on their caller's state."""
    assert {d.name for d in DOMAIN_AGENT_DEFINITIONS} == SUB_AGENTS


def test_a_ledger_without_the_facet_names_nothing_apart() -> None:
    assert named_records(object(), ENGINE) is None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeGraphProvider, ArtifactRegistryService]:
    graph, blob = FakeGraphProvider(), FakeBlobStore()
    graph.add_user("owner")
    graph.add_record("rec-1", org_id=ORG, readers=("owner",))

    async def fetch(*, org_id: str, storage_document_id: str, version: int | None = None, **_: object) -> bytes:
        return await blob.get_buffer(org_id, storage_document_id, version)

    monkeypatch.setattr("app.agents.actions.util.blob_staging.fetch_blob_bytes", fetch)
    return graph, ArtifactRegistryService(graph, blob)


async def _published(store: RegistryArtifactStore, *, sources: frozenset[str] | None, named: frozenset[str] | None) -> str:
    stored, _ = await store.register_output(
        RUN, artifact_id=artifact_id_for("pi_x"), name="a.md", mime_type="text/markdown", content=b"v1", lifecycle="final",
    )
    await store.record_provenance(RUN, stored.artifact_id, stored.version, Provenance(
        run_id=ENGINE, task_id=ENGINE, workspace_id=None, workspace_revision=None, command=None, input_paths=(),
        input_artifacts=(), source_records=sources, named_records=named,
    ))
    return stored.artifact_id


async def test_an_engine_s_file_closes_with_a_named_record_and_can_still_be_written(
    world: tuple[FakeGraphProvider, ArtifactRegistryService],
) -> None:
    graph, registry = world
    store = RegistryArtifactStore(registry, OWNER)
    made = await _published(store, sources=None, named=frozenset({"rec-1"}))
    assert await store.content(RUN, made, 1) == b"v1"
    graph.access.revoke("rec-1", user="owner")
    with pytest.raises(ArtifactNotWritable):
        await store.content(RUN, made, 1)
    found = await store.find_by_name(RUN, "a.md")
    assert found is not None and found.version == 1
    again, outcome = await store.add_version(
        RUN, made, content=b"v2", mime_type="text/markdown", expected_version=1, lifecycle="final",
    )
    assert (again.version, outcome) == (2, "versioned")


async def test_an_engine_run_that_read_as_its_agent_leaves_the_file_to_the_asker(
    world: tuple[FakeGraphProvider, ArtifactRegistryService],
) -> None:
    graph, registry = world
    graph.access.revoke("rec-1", user="owner")
    store = RegistryArtifactStore(registry, OWNER, read_as_agent=True)
    made = await _published(store, sources=frozenset({"rec-1"}), named=frozenset())
    assert await store.content(RUN, made, 1) == b"v1"


async def test_what_the_asker_brought_to_an_agent_s_chat_closes_the_engine_s_file(
    world: tuple[FakeGraphProvider, ArtifactRegistryService],
) -> None:
    graph, registry = world
    store = RegistryArtifactStore(registry, OWNER, read_as_agent=True)
    made = await _published(store, sources=None, named=frozenset({"rec-1"}))
    assert await store.content(RUN, made, 1) == b"v1"
    graph.access.revoke("rec-1", user="owner")
    with pytest.raises(ArtifactNotWritable):
        await store.content(RUN, made, 1)


def test_a_service_agent_s_run_names_only_what_its_person_is_said_to_have_brought() -> None:
    """The session's reads were the agent's, and so may be the sources of a complete label."""
    stream, world = Stream(), PipesHubLedgerWorld()
    ledger = SessionSourceLedger(tool_names=TOOL_NAMES, reads_as_agent=True)
    _history_named(stream, EARLIER, "rec-brought")
    whole = {"complete": True, "sources": [{"kind": "indexed", "recordId": "rec-agent"}]}
    _ = stream.add(HISTORY_LABELLED_EVENT, {"transcriptDigest": "sha256:" + "1" * 64, "label": whole}, run_id=EARLIER, writer="node")
    _admit(stream, EARLIER, "p_alice")
    world.recorded(stream, EARLIER, "inv-e", ["rec-earlier"])
    _admit(stream, ENGINE, "p_alice")
    world.recorded(stream, ENGINE, "inv-1", ["rec-1"])
    ledger.apply(stream.events)
    assert named_records(ledger, ENGINE) == {"rec-brought"}


@pytest.mark.parametrize("complete", [True, False])
def test_a_child_of_a_service_agent_s_run_names_what_its_parent_says_was_brought(complete: bool) -> None:
    inherited = label_from_wire({"complete": complete, "sources": [{"kind": "indexed", "recordId": "rec-x"}]})
    ledger = SessionSourceLedger(inherited=inherited, inherited_records=frozenset({"rec-x"}), reads_as_agent=True)
    assert named_records(ledger, ENGINE) == (frozenset() if complete else {"rec-x"})


@pytest.mark.parametrize("bind", [True, False])
def test_a_run_s_tools_are_told_what_the_session_read(bind: bool) -> None:
    state: dict[str, Any] = {"org_id": ORG, "user_id": "owner", "all_tool_results": []}
    records: Callable[[], frozenset[str]] = lambda: _session().named_records(ENGINE)  # noqa: E731
    if bind:
        bind_session_records(state, records, frozenset)
    assert request_provenance(state, task_id="t").opened_record_ids == (["rec-1", "rec-earlier"] if bind else [])


async def test_an_artifact_a_tool_gave_the_engine_passes_its_sources_on(
    world: tuple[FakeGraphProvider, ArtifactRegistryService],
) -> None:
    graph, registry = world
    first = await _published(RegistryArtifactStore(registry, OWNER), sources=frozenset({"rec-1"}), named=None)
    store = RegistryArtifactStore(registry, OWNER, read_back=lambda: [ArtifactVersionPin(artifact_id=first, version=1)])
    second, _ = await store.register_output(
        RUN, artifact_id=artifact_id_for("pi_y"), name="b.md", mime_type="text/markdown", content=b"v1", lifecycle="final",
    )
    await store.record_provenance(RUN, second.artifact_id, 1, Provenance(
        run_id=ENGINE, task_id=ENGINE, workspace_id=None, workspace_revision=None, command=None, input_paths=(),
        input_artifacts=(), source_records=None, named_records=frozenset(),
    ))
    assert await store.content(RUN, second.artifact_id, 1) == b"v1"
    graph.access.revoke("rec-1", user="owner")
    with pytest.raises(ArtifactNotWritable):
        await store.content(RUN, second.artifact_id, 1)
