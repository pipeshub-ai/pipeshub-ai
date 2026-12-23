"""The records a run's own person read, named even when the run's context is not known (``NamesRecords``), and how
they reach the files an engine publishes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.agents.agent_loop.artifact_provenance import (
    adds_no_content,
    bind_session_records,
    request_provenance,
)
from app.harness.artifacts.registry_store import RegistryArtifactStore
from app.harness.labels import (
    HISTORY_LABELLED_EVENT,
    LabelSource,
    SessionSourceLedger,
)
from app.models.entities import ArtifactType
from app.services.artifact_registry.access import ArtifactNotFoundError
from app.services.artifact_registry.models import Actor, ArtifactVersionPin
from app.services.artifact_registry.registry import ArtifactRegistryService
from harness_core.artifacts.errors import ArtifactNotWritable
from harness_core.artifacts.types import Provenance, artifact_id_for
from harness_core.effects.flow import GrantingLedger
from harness_core.interactions.ports import RunBinding
from harness_core.security.labels import SourceLabel, named_records
from harness_core.testing.contracts.source_ledger import EARLIER, ENGINE, Stream
from tests.unit.harness.engines.test_source_ledger import (
    TOOL_NAMES,
    PipesHubLedgerWorld,
    _intent,
    _outcome,
)
from tests.unit.services.artifact_registry.fakes import FakeBlobStore, FakeGraphProvider

if TYPE_CHECKING:
    from collections.abc import Callable

ORG = "org-1"
OWNER = Actor(org_id=ORG, user_id="owner")
RUN = RunBinding(ORG, "conv-1", ENGINE)


def _admit(stream: Stream, run_id: str, principal: str) -> None:
    _ = stream.add("run.admitted", {"runKind": "interactive", "principalRef": principal}, run_id=run_id, writer="node")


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
    assert not ledger.names_every_source(ENGINE, accounted=adds_no_content)


def test_only_node_s_own_word_for_the_person_s_own_run_counts() -> None:
    assert named_records(_imported(writer="worker"), ENGINE) == frozenset()
    assert named_records(_imported(person="p_bob"), ENGINE) == frozenset()
    odd = [{"kind": "live", "connector": "DRIVE", "externalRecordId": "f"}, {"kind": "indexed", "recordId": "r", "publicationId": "p"}, 7]
    assert named_records(_imported(sources=odd), ENGINE) == frozenset()


async def test_a_file_made_after_the_chat_moved_closes_with_what_the_earlier_answers_used(
    world: tuple[FakeGraphProvider, ArtifactRegistryService],
) -> None:
    """An answer outside the durable loop used rec-1, the next one a connector; then a durable run makes a file."""
    graph, registry = world
    ledger = _imported(sources=[{"kind": "indexed", "recordId": "rec-1"}])
    state: dict[str, Any] = {"org_id": ORG, "user_id": "owner", "all_tool_results": []}
    bind_session_records(
        state, lambda: ledger.named_records(ENGINE), lambda: ledger.names_every_source(ENGINE, accounted=adds_no_content),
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
def test_a_run_given_the_whole_chat_could_open_all_of_it(pinned: bool) -> None:
    """One given turns of its own is so because its person has lost a source of the chat."""
    state: dict[str, Any] = {"org_id": ORG, "user_id": "owner", "all_tool_results": []}
    bind_session_records(state, frozenset, lambda: True, pinned=pinned)
    assert request_provenance(state, task_id="t").given_opened is not pinned


def test_a_child_names_what_its_parent_s_label_names() -> None:
    inherited = SourceLabel[LabelSource](
        True, frozenset({LabelSource("indexed", record_id="rec-parent"), LabelSource("live", connector="DRIVE", external_record_id="f")}),
    )
    assert named_records(SessionSourceLedger(inherited=inherited), ENGINE) == {"rec-parent"}


def _names_all(*steps: Callable[[PipesHubLedgerWorld, Stream], None], accounted: Callable[[str], bool] = adds_no_content, **init: Any) -> bool:  # noqa: ANN401
    """`names_every_source` of a run that read ``rec-1``, after an earlier run that read ``rec-earlier`` and `steps`."""
    stream, world = Stream(), PipesHubLedgerWorld()
    ledger = SessionSourceLedger(tool_names=TOOL_NAMES, **init)
    _admit(stream, EARLIER, "p_alice")
    world.recorded(stream, EARLIER, "inv-e", ["rec-earlier"])
    _admit(stream, ENGINE, "p_alice")
    world.recorded(stream, ENGINE, "inv-1", ["rec-1"])
    for step in steps:
        step(world, stream)
    ledger.apply(stream.events)
    return ledger.names_every_source(ENGINE, accounted=accounted)


def _ran_code(_: PipesHubLedgerWorld, stream: Stream) -> None:
    _intent(stream, ENGINE, "inv-c", "pipeshub@sandbox/run_code")
    _outcome(stream, ENGINE, "inv-c")


def test_a_session_that_read_only_records_names_all_it_read() -> None:
    assert _names_all()


@pytest.mark.parametrize("run", [EARLIER, ENGINE], ids=["an-earlier-run", "an-earlier-attempt-of-this-run"])
def test_a_connector_s_result_anywhere_in_the_session_is_not_named(run: str) -> None:
    """The run's own tool list starts empty when it goes on in another process; its stream does not."""
    assert not _names_all(lambda world, stream: world.unrecorded(stream, run, "inv-j"))


def test_code_that_ran_adds_nothing_the_session_does_not_name() -> None:
    assert _names_all(_ran_code)
    assert not _names_all(_ran_code, accounted=lambda _: False)


def test_what_a_run_started_with_must_be_known_too() -> None:
    assert _names_all(inherited=SourceLabel[LabelSource](True, frozenset()))
    assert not _names_all(inherited=SourceLabel[LabelSource](False, frozenset()))
    assert not _names_all(pinned_run=ENGINE)


def test_a_session_nothing_was_read_from_yet_names_nothing() -> None:
    assert not SessionSourceLedger().names_every_source(ENGINE, accounted=adds_no_content)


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
    made = await _published(store, sources=frozenset({"rec-1"}), named=frozenset({"rec-1"}))
    assert await store.content(RUN, made, 1) == b"v1"


@pytest.mark.parametrize("bind", [True, False])
def test_a_run_s_tools_are_told_what_the_session_read(bind: bool) -> None:
    state: dict[str, Any] = {"org_id": ORG, "user_id": "owner", "all_tool_results": []}
    records: Callable[[], frozenset[str]] = lambda: _session().named_records(ENGINE)  # noqa: E731
    if bind:
        bind_session_records(state, records, lambda: True)
    assert request_provenance(state, task_id="t").given_record_ids == (["rec-1", "rec-earlier"] if bind else [])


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
