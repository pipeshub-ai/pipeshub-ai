"""``RegistryArtifactStore`` and ``EventPublicationLog`` pass the P3.5 contract suites,
over ``ArtifactRegistryService`` with the registry's own fake graph and blob."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest

from app.harness.artifacts.events import EventPublicationLog
from app.harness.artifacts.registry_store import RegistryArtifactStore
from app.models.entities import ArtifactType
from app.services.artifact_registry.lineage import parse_provenance
from app.services.artifact_registry.models import Actor
from app.services.artifact_registry.registry import ArtifactRegistryService
from harness_core.artifacts.errors import ArtifactNotFinished, ArtifactNotWritable
from harness_core.artifacts.memory import InMemoryPublicationLog
from harness_core.artifacts.publisher import WorkspaceArtifactPublisher
from harness_core.artifacts.types import OutputFile, artifact_id_for
from harness_core.interactions.ports import RunBinding
from harness_core.testing.contracts.artifacts import (
    DERIVATION,
    SCOPE,
    TENANT,
    ArtifactPublisherContract,
    ArtifactStoreContract,
    PublicationLogContract,
    binding,
    manifest,
)
from harness_core.workspace.memory import InMemoryBinaryObjectStore
from harness_core.workspace.types import ObjectScope
from tests.support.log_capture import assert_text_free, logged_line
from tests.unit.services.artifact_registry.fakes import FakeBlobStore, FakeGraphProvider

if TYPE_CHECKING:
    from harness_core.journal.types import NewEvent

MAX_BYTES = 1024
USER = "user-1"


@dataclass
class RegistryWorld:
    store: RegistryArtifactStore
    registry: ArtifactRegistryService
    graph: FakeGraphProvider
    blob: FakeBlobStore
    max_bytes: int = MAX_BYTES


def registry_world() -> RegistryWorld:
    graph = FakeGraphProvider()
    graph.add_user(USER, key="ukey-1")
    # What the contracts say their files were made from: the actor read it, so they can open it.
    for record in ("rec-1", "rec-a", "rec-b"):
        graph.add_record(record, org_id=TENANT, readers=(USER,))
    blob = FakeBlobStore()
    registry = ArtifactRegistryService(graph, blob, max_bytes=MAX_BYTES)
    return RegistryWorld(RegistryArtifactStore(registry, Actor(org_id=TENANT, user_id=USER)), registry, graph, blob)


def served(world: RegistryWorld, monkeypatch: pytest.MonkeyPatch) -> RegistryWorld:
    """`get_content` reads through Node's blob route; serve it from the world's fake blob."""

    async def fetch(*, org_id: str, storage_document_id: str, version: int | None = None, **_: object) -> bytes:
        return await world.blob.get_buffer(org_id, storage_document_id, version)

    monkeypatch.setattr("app.agents.actions.util.blob_staging.fetch_blob_bytes", fetch)
    return world


class TestRegistryArtifactStore(ArtifactStoreContract):
    @pytest.fixture
    def store_world(self, monkeypatch: pytest.MonkeyPatch) -> RegistryWorld:
        return served(registry_world(), monkeypatch)


class TestWorkspaceArtifactPublisherOverRegistry(ArtifactPublisherContract):
    """The publisher over ``RegistryArtifactStore``: every write is an ``ArtifactRegistryService`` write."""

    @pytest.fixture
    def store_world(self, monkeypatch: pytest.MonkeyPatch) -> RegistryWorld:
        return served(registry_world(), monkeypatch)


class TestEventPublicationLog(PublicationLogContract):
    """The log as PipesHub events and back: what E0 (journal) and S1a (request) bind."""

    @pytest.fixture
    def publication_log(self) -> EventPublicationLog:
        streams: dict[str, list[NewEvent]] = {}

        async def append(b: RunBinding, event: NewEvent) -> None:
            streams.setdefault(b.run_id, []).append(event)

        async def events(b: RunBinding) -> list[NewEvent]:
            return streams.get(b.run_id, [])

        return EventPublicationLog(append, events)


async def test_a_run_of_another_org_is_refused() -> None:
    world = registry_world()
    with pytest.raises(ArtifactNotWritable):
        await world.store.find_by_name(RunBinding("org-2", "conv-1", "run-1"), "a.md")


async def test_a_run_kept_to_its_own_files_neither_finds_nor_writes_another_run_s() -> None:
    from app.modules.agents.context.told_files import ToldFiles

    world = registry_world()
    earlier = await world.registry.register(
        actor=Actor(org_id=TENANT, user_id=USER, run_id="earlier"), name="a.md", artifact_type=ArtifactType.DOCUMENT,
        mime_type="text/markdown", content=b"x", conversation_id="conv-1",
    )
    assert (await world.store.find_by_name(binding(), "a.md")) is not None
    store = RegistryArtifactStore(
        world.registry, Actor(org_id=TENANT, user_id=USER, run_id="run-1"),
        told=ToldFiles(this_run_only=True, run_ids=frozenset({"run-1"})),
    )
    assert await store.find_by_name(binding(), "a.md") is None
    with pytest.raises(ArtifactNotWritable):
        await store.current(binding(), earlier.artifact_id)
    made, outcome = await store.register_output(
        binding(), artifact_id=artifact_id_for("pi_own"), name="a.md", mime_type="text/markdown", content=b"y",
        lifecycle="final",
    )
    assert outcome == "created" and made.artifact_id != earlier.artifact_id
    assert (await store.current(binding(), made.artifact_id)).artifact_id == made.artifact_id


async def test_a_run_kept_to_its_own_files_publishes_anew_what_another_turn_wrote_to_meanwhile() -> None:
    from app.modules.agents.context.told_files import ToldFiles

    world = registry_world()
    store = RegistryArtifactStore(
        world.registry, Actor(org_id=TENANT, user_id=USER, run_id="run-1"),
        told=ToldFiles(this_run_only=True, run_ids=frozenset({"run-1"})),
    )
    objects, scope = InMemoryBinaryObjectStore(), ObjectScope(TENANT, SCOPE)
    publisher = WorkspaceArtifactPublisher(store, InMemoryPublicationLog(), objects, object_scope=lambda _b: scope)

    async def publish(content: bytes) -> tuple[str, int, str]:
        output = OutputFile("a.md", await objects.put(scope, content), "text/markdown")
        report = await publisher.publish_changes(binding(), manifest(), [output], draft=False, derivation=DERIVATION)
        assert report.refused == ()
        return report.published[0].artifact_id, report.published[0].version, report.published[0].outcome

    own, first, _ = await publish(b"one")
    assert (first, await publish(b"two")) == (1, (own, 2, "versioned"))
    _ = await world.registry.add_version(
        actor=Actor(org_id=TENANT, user_id=USER, run_id="web-run"), artifact_id=own, content=b"theirs",
    )
    separate, first, outcome = await publish(b"three")
    assert separate != own and (first, outcome) == (1, "created")
    assert await publish(b"four") == (separate, 2, "versioned")
    assert world.graph.nodes["records"][own]["version"] == 3


async def test_an_artifact_of_another_conversation_is_not_editable() -> None:
    world = registry_world()
    elsewhere = await world.registry.register(
        actor=Actor(org_id=TENANT, user_id=USER), name="a.md", artifact_type=ArtifactType.DOCUMENT,
        mime_type="text/markdown", content=b"x", conversation_id="conv-other",
    )
    with pytest.raises(ArtifactNotWritable):
        await world.store.current(binding(), elsewhere.artifact_id)


async def test_engine_artifacts_are_ordinary_registry_artifacts() -> None:
    """The record, card fields and lifecycle come from the registry: no parallel store."""
    world = registry_world()
    stored, _ = await world.store.register_output(
        binding(), artifact_id=artifact_id_for("pi_x"), name="deck.pptx",
        mime_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        content=b"pptx", lifecycle="draft",
    )
    record = world.graph.nodes["records"][stored.artifact_id]
    doc = world.graph.nodes["artifacts"][stored.artifact_id]
    assert (record["recordType"], doc["artifactType"], doc["lifecycleStatus"]) == ("ARTIFACT", "PRESENTATION", "DRAFT")
    assert doc["conversationId"] == "conv-1" and doc["sourceTool"] == "harness.artifact_publisher"
    assert stored.kind == "PRESENTATION" and stored.storage_ref == record["externalRecordId"]
    listed = await world.registry.list_for_conversation(actor=Actor(org_id=TENANT, user_id=USER), conversation_id="conv-1")
    assert [m.artifact_id for m in listed] == [stored.artifact_id]


async def test_a_file_the_blob_store_refuses_is_skipped_and_the_rest_published(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Codex run wrote ``fix.patch`` under out/; the upload answered 400 (a type storage does not take). That file
    is refused with a reason, the run's other output is still published, and nothing is raised that would end the
    run (before, the bare error failed the kernel and the reclaimed run looped to crash_loop)."""
    from app.exceptions.storage_exceptions import StorageRequestRejectedError
    from harness_core.artifacts.memory import InMemoryPublicationLog
    from harness_core.artifacts.publisher import WorkspaceArtifactPublisher
    from harness_core.artifacts.types import Derivation, OutputFile
    from harness_core.workspace.memory import InMemoryBinaryObjectStore
    from harness_core.workspace.types import ObjectScope, build_manifest

    world = served(registry_world(), monkeypatch)
    save = world.blob.save_versioned_artifact_to_storage

    async def refuse_patches(*, file_name: str, **kw: object) -> dict[str, object]:
        if file_name.endswith(".patch"):
            raise StorageRequestRejectedError("Local upload failed with status 400", 400, detail="unsupported file extension")
        return await save(file_name=file_name, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(world.blob, "save_versioned_artifact_to_storage", refuse_patches)
    objects = InMemoryBinaryObjectStore()
    publisher = WorkspaceArtifactPublisher(
        world.store, InMemoryPublicationLog(), objects, object_scope=lambda b: ObjectScope(b.tenant, b.scope),
    )
    scope = ObjectScope(TENANT, "conv-1")
    outputs = [
        OutputFile("fix.patch", await objects.put(scope, b"--- a/x\n+++ b/x\n"), "text/x-diff", None),
        OutputFile("notes.md", await objects.put(scope, b"why"), "text/markdown", None),
    ]
    report = await publisher.publish_changes(
        binding(), build_manifest("ws:conv-1", revision=1, parent_revision=0, files={}, created_at_ms=0), outputs,
        draft=False, derivation=Derivation(task_id="task-1", command="codex", source_records=frozenset()),
    )
    (refusal,) = report.refused
    assert refusal.reason_code == "artifact_not_storable"
    assert [p.path for p in report.published] == ["notes.md"]


@pytest.mark.parametrize("ahead", [True, False])
async def test_a_file_whose_name_cannot_be_looked_up_is_told_as_not_saved(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, ahead: bool,
) -> None:
    """The chat's files cannot be read when the output is published: it is refused with a reason, so the turn tells of
    it, and the file of that name keeps its content. The next save of it is published."""
    from app.modules.agents.context.told_files import ToldFiles
    from harness_core.artifacts.memory import InMemoryPublicationLog
    from harness_core.artifacts.publisher import WorkspaceArtifactPublisher
    from harness_core.artifacts.types import Derivation, OutputFile
    from harness_core.workspace.memory import InMemoryBinaryObjectStore
    from harness_core.workspace.types import ObjectScope, build_manifest

    world = served(registry_world(), monkeypatch)
    store = RegistryArtifactStore(
        world.registry, Actor(org_id=TENANT, user_id=USER, run_id="run-1"),
        told=ToldFiles(this_run_only=True, run_ids=frozenset({"run-1"})),
    )
    first, _ = await store.register_output(
        binding(), artifact_id=artifact_id_for("pi_first"), name="a.md", mime_type="text/markdown", content=b"one",
        lifecycle="final",
    )
    objects = InMemoryBinaryObjectStore()
    publisher = WorkspaceArtifactPublisher(
        store, InMemoryPublicationLog(), objects, object_scope=lambda b: ObjectScope(b.tenant, b.scope),
    )
    output = OutputFile("a.md", await objects.put(ObjectScope(TENANT, "conv-1"), b"two"), "text/markdown", None)

    async def publish():  # noqa: ANN202
        return await publisher.publish_changes(
            binding(), build_manifest("ws:conv-1", revision=1, parent_revision=0, files={}, created_at_ms=0), [output],
            draft=False, derivation=Derivation(task_id="task-1", command="codex", source_records=frozenset()),
        )

    async def away(*_: object, raise_on_error: bool = False, **__: object) -> list[dict]:
        if raise_on_error:
            raise ConnectionError("the graph is away")
        return []

    with monkeypatch.context() as down:
        down.setattr(world.graph, "get_documents_paginated", away)
        if ahead:
            await publisher.prepare(binding(), [output])
        report = await publish()
    assert report.published == () and [r.reason_code for r in report.refused] == ["artifact_not_storable"]
    _ = logged_line(caplog.records, logging.WARNING, "op=register_output", "errorType=ConnectionError")
    assert_text_free(caplog.records, "the graph is away")
    assert (await store.current(binding(), first.artifact_id)).version == 1
    (saved,) = (await publish()).published
    assert (saved.artifact_id, saved.version) == (first.artifact_id, 2)


async def test_a_draft_that_cannot_be_read_is_refused_and_the_others_are_discarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = served(registry_world(), monkeypatch)
    objects = InMemoryBinaryObjectStore()
    publisher = WorkspaceArtifactPublisher(
        world.store, InMemoryPublicationLog(), objects, object_scope=lambda b: ObjectScope(b.tenant, b.scope),
    )
    outputs = [
        OutputFile(name, await objects.put(ObjectScope(TENANT, SCOPE), name.encode()), "text/markdown", None)
        for name in ("a.md", "b.md", "c.md")
    ]
    made = (await publisher.publish_changes(
        binding(), manifest(), outputs, draft=True, derivation=DERIVATION,
    )).published
    unread = made[0].artifact_id
    read = world.graph.get_document

    async def away(key: str, collection: str, **kwargs: object) -> dict | None:
        if key == unread:
            raise ConnectionError("graph down")
        return await read(key, collection, **kwargs)

    with monkeypatch.context() as down:
        down.setattr(world.graph, "get_document", away)
        report = await publisher.discard_drafts(binding())
    assert [(r.artifact_id, r.reason_code) for r in report.refused] == [(unread, "artifact_not_storable")]
    assert len(report.settled) == 2


@pytest.mark.parametrize("call", ["add_version", "set_lifecycle", "discard", "content"])
async def test_a_read_that_fails_after_the_file_was_checked_refuses_that_file(
    monkeypatch: pytest.MonkeyPatch, call: str,
) -> None:
    """Checked as theirs to write to, then its record cannot be read: a refusal of this file, as in the check."""
    from harness_core.artifacts.errors import ArtifactNotStorable

    world = served(registry_world(), monkeypatch)
    stored, _ = await world.store.register_output(
        binding(), artifact_id=artifact_id_for("pi_x"), name="a.md", mime_type="text/markdown", content=b"v1",
        lifecycle="draft",
    )
    checked, read = world.store._writable, world.graph.get_document
    down = False

    async def then_away(*args: object) -> object:
        nonlocal down
        found = await checked(*args)
        down = True
        return found

    async def maybe(*args: object, **kwargs: object) -> dict | None:
        if down:
            raise ConnectionError("graph down")
        return await read(*args, **kwargs)

    monkeypatch.setattr(world.store, "_writable", then_away)
    monkeypatch.setattr(world.graph, "get_document", maybe)
    calls = {
        "add_version": lambda: world.store.add_version(
            binding(), stored.artifact_id, content=b"v2", mime_type="text/markdown", expected_version=1, lifecycle="draft",
        ),
        "set_lifecycle": lambda: world.store.set_lifecycle(binding(), stored.artifact_id, "final"),
        "discard": lambda: world.store.discard(binding(), stored.artifact_id),
        "content": lambda: world.store.content(binding(), stored.artifact_id, 1),
    }
    with pytest.raises(ArtifactNotStorable):
        await calls[call]()
    assert down


async def test_a_version_whose_storage_document_is_gone_is_refused_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    """The record is live but its storage document is gone (404): that file is refused, so the run's other outputs
    still publish; a 5xx stays an outage."""
    from app.modules.transformers.blob_storage import (
        StorageDocumentNotFoundError,
        TransientStorageError,
    )
    from harness_core.artifacts.errors import (
        ArtifactNotStorable,
        ArtifactPublishRefused,
    )

    world = served(registry_world(), monkeypatch)
    stored, _ = await world.store.register_output(
        binding(), artifact_id=artifact_id_for("pi_x"), name="a.md", mime_type="text/markdown",
        content=b"v1", lifecycle="draft",
    )

    async def gone(**_: object) -> dict[str, object]:
        raise StorageDocumentNotFoundError("Failed to upload artifact version (status: 404)")

    monkeypatch.setattr(world.blob, "upload_artifact_version", gone)
    with pytest.raises(ArtifactNotStorable):
        await world.store.add_version(
            binding(), stored.artifact_id, content=b"v2", mime_type="text/markdown",
            expected_version=stored.version, lifecycle="draft",
        )

    async def down(**_: object) -> dict[str, object]:
        raise TransientStorageError("Failed to upload artifact version (status: 503)")

    monkeypatch.setattr(world.blob, "upload_artifact_version", down)
    with pytest.raises(TransientStorageError) as raised:
        await world.store.add_version(
            binding(), stored.artifact_id, content=b"v2", mime_type="text/markdown",
            expected_version=stored.version, lifecycle="draft",
        )
    assert not isinstance(raised.value, ArtifactPublishRefused)


@pytest.mark.parametrize("site", ["register_output", "add_version"])
async def test_a_storage_size_refusal_is_too_large_not_unstorable(site: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Storage refused the file for its size (413): the refusal says too large, which the user can act on."""
    from app.exceptions.storage_exceptions import StorageRequestRejectedError
    from harness_core.artifacts.errors import ArtifactTooLarge

    world = served(registry_world(), monkeypatch)
    stored, _ = await world.store.register_output(
        binding(), artifact_id=artifact_id_for("pi_x"), name="a.md", mime_type="text/markdown",
        content=b"v1", lifecycle="draft",
    )

    async def too_big(**_: object) -> dict[str, object]:
        raise StorageRequestRejectedError("upload failed: the storage service refused it (HTTP 413)", 413, too_large=True)

    monkeypatch.setattr(world.blob, "save_versioned_artifact_to_storage", too_big)
    monkeypatch.setattr(world.blob, "upload_artifact_version", too_big)
    with pytest.raises(ArtifactTooLarge):
        if site == "register_output":
            await world.store.register_output(
                binding(), artifact_id=artifact_id_for("pi_y"), name="b.md", mime_type="text/markdown",
                content=b"v1", lifecycle="draft",
            )
        else:
            await world.store.add_version(
                binding(), stored.artifact_id, content=b"v2", mime_type="text/markdown",
                expected_version=stored.version, lifecycle="draft",
            )


async def test_a_save_whose_last_reads_fail_is_told_as_written_not_as_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    """The version is stored: nothing that handles a failed look for the file may take it for one not written."""
    from app.exceptions.graph_db_exceptions import (
        PermissionVerificationUnavailableError,
    )
    from app.models.entities import ArtifactVisibility
    from app.services.artifact_registry.access import ArtifactUnfinishedError

    world = registry_world()
    actor = Actor(org_id=TENANT, user_id=USER)

    async def save(content: bytes):  # noqa: ANN202
        return await world.registry.register_output(
            actor=actor, name="a.md", artifact_type=ArtifactType.DOCUMENT, mime_type="text/markdown", content=content,
            conversation_id=SCOPE, visibility=ArtifactVisibility.STAGING if content == b"one" else ArtifactVisibility.VISIBLE,
        )

    first, _ = await save(b"one")
    promote, read = world.registry.promote_to_visible, world.graph.get_document

    async def away(key: str, collection: str, **kwargs: object) -> dict | None:
        if collection == "artifacts":
            if kwargs.get("raise_on_error"):
                raise ConnectionError("graph down")
            return None
        return await read(key, collection, **kwargs)

    async def promoted(**kwargs: object):  # noqa: ANN202
        monkeypatch.setattr(world.graph, "get_document", away)
        return await promote(**kwargs)

    with monkeypatch.context() as down:
        down.setattr(world.registry, "promote_to_visible", promoted)
        with pytest.raises(ArtifactUnfinishedError) as unfinished:
            await save(b"two")
        assert not isinstance(unfinished.value, PermissionVerificationUnavailableError)
    monkeypatch.setattr(world.graph, "get_document", read)
    assert world.graph.nodes["records"][first.artifact_id]["version"] == 2
    again, version = await save(b"two")
    assert (again.version, again.visibility, version.deduplicated) == (2, ArtifactVisibility.VISIBLE, True)


@pytest.mark.parametrize("answer", ["AccessDeniedError", "ArtifactNotFoundError"])
def test_an_answer_given_while_looking_up_stays_that_answer(answer: str) -> None:
    from app.services.artifact_registry import access

    kind = getattr(access, answer)
    with pytest.raises(kind) as told, access.looking_up():
        raise kind("no")
    assert type(told.value) is kind


GRAPH_READS = (
    "get_document", "get_edge", "get_nodes_by_field_in", "get_edges_from_node", "get_edges_to_node",
    "get_typed_records_batch",
)


@pytest.mark.parametrize("told", [False, True])
@pytest.mark.parametrize("step", ["discard a new draft", "discard a draft over a version", "save a new version"])
async def test_whichever_read_of_one_file_fails_that_file_is_refused_and_the_others_go_on(
    monkeypatch: pytest.MonkeyPatch, step: str, told: bool,
) -> None:
    """The first read of the file that fails is each one it takes in turn, and every read of it after fails too."""
    from app.modules.agents.context.told_files import ToldFiles

    monkeypatch.setattr("app.services.artifact_registry.lineage._READ_AGAIN_S", 0)

    async def with_reads_away_from(first: int) -> bool:
        """Whether that many reads of the file were made, so that one failed."""
        world = served(registry_world(), monkeypatch)
        store = RegistryArtifactStore(
            world.registry, Actor(org_id=TENANT, user_id=USER, run_id="run-1"),
            told=ToldFiles(this_run_only=True, run_ids=frozenset({"run-1"})) if told else None,
        )
        objects, scope = InMemoryBinaryObjectStore(), ObjectScope(TENANT, SCOPE)

        def publisher() -> WorkspaceArtifactPublisher:
            return WorkspaceArtifactPublisher(store, InMemoryPublicationLog(), objects, object_scope=lambda _b: scope)

        async def save(by: WorkspaceArtifactPublisher, text: str, *, draft: bool):  # noqa: ANN202
            return await by.publish_changes(binding(), manifest(), [
                OutputFile(name, await objects.put(scope, f"{text} {name}".encode()), "text/markdown")
                for name in ("a.md", "b.md", "c.md")
            ], draft=draft, derivation=DERIVATION)

        run = publisher()
        if step != "discard a new draft":
            assert (await save(run, "one", draft=False)).refused == ()
            run = publisher()
        if step != "save a new version":
            assert (await save(run, "two", draft=True)).refused == ()
        unread = next(key for key, doc in world.graph.nodes["artifacts"].items() if doc["name"] == "a.md")
        reads = 0

        def failing(read):  # noqa: ANN202
            async def one(*args: object, **kwargs: object) -> object:
                nonlocal reads
                if unread in f"{args}{kwargs}":
                    reads += 1
                    if reads >= first:
                        raise ConnectionError("graph down")
                return await read(*args, **kwargs)

            return one

        with monkeypatch.context() as down:
            for name in GRAPH_READS:
                down.setattr(world.graph, name, failing(getattr(world.graph, name)))
            if step == "save a new version":
                try:
                    report = await save(run, "two", draft=False)
                except ArtifactNotFinished:
                    # The version is there and what it was made from is not: the save is tried again, and completes it.
                    down.undo()
                    assert world.graph.nodes["records"][unread]["version"] == 2
                    assert (await save(run, "two", draft=False)).refused == ()
                    entries = parse_provenance(unread, world.graph.nodes["artifacts"][unread]["provenance"])
                    assert [entry.version for entry in entries] == [1, 2]
                    return True
                others = [p.path for p in report.published if p.path != "a.md"]
            else:
                settled = await run.discard_drafts(binding())
                report, others = settled, sorted({c.name for c in settled.settled if c.name != "a.md"})
        assert others == ["b.md", "c.md"], first
        if reads < first:
            assert report.refused == ()
            return False
        refused = [(r.path, r.reason_code) for r in report.refused]
        codes = ["artifact_not_storable", *(["artifact_not_finished"] if step == "discard a draft over a version" else [])]
        assert refused in ([], *([("a.md", code)] for code in codes)), first
        if refused == [("a.md", "artifact_not_storable")]:
            versions = {"discard a new draft": 1, "discard a draft over a version": 2, "save a new version": 1}
            assert world.graph.nodes["records"][unread]["version"] == versions[step], first
            assert not world.graph.nodes["records"][unread].get("isDeleted"), first
        return True

    first = 1
    while await with_reads_away_from(first):
        first += 1
    assert first > 4
