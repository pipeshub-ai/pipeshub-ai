"""``RegistryArtifactStore`` and ``EventPublicationLog`` pass the P3.5 contract suites,
over ``ArtifactRegistryService`` with the registry's own fake graph and blob."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from hashlib import sha256
from typing import TYPE_CHECKING

import pytest

from app.harness.artifacts.events import EventPublicationLog
from app.harness.artifacts.registry_store import RegistryArtifactStore
from app.models.entities import ArtifactType
from app.services.artifact_registry.lineage import parse_provenance
from app.services.artifact_registry.models import Actor
from app.services.artifact_registry.registry import ArtifactRegistryService
from harness_core.artifacts.errors import ArtifactNotWritable
from harness_core.artifacts.memory import InMemoryPublicationLog
from harness_core.artifacts.publisher import WorkspaceArtifactPublisher
from harness_core.artifacts.types import OutputFile, artifact_id_for, publish_intent_id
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
    from harness_core.artifacts.types import PublishReport, SettleReport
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
    "get_document", "get_documents_paginated", "get_edge", "get_nodes_by_field_in", "get_edges_from_node",
    "get_edges_to_node", "get_typed_records_batch",
)
NAMES = ("a.md", "b.md", "c.md")
# What the run did to the three files before, and what it does to them while one of them cannot be read.
STEPS = {
    "prepare": ("", "prepare"),
    "save new files": ("", "save"),
    "save over a version": ("version", "save"),
    "save over a draft": ("draft", "save"),
    "save a draft over a version": ("version", "save a draft"),
    "publish what an earlier attempt left": ("intents", "publish pending"),
    "publish what an earlier attempt left over a version": ("version intents", "publish pending"),
    "make the drafts final": ("draft", "finalize"),
    "discard new drafts": ("draft", "discard"),
    "discard drafts over a version": ("version draft", "discard"),
}


@dataclass
class ThreeFiles:
    """A run that saves three files, over the registry with its fake graph and blob."""

    world: RegistryWorld
    told: bool
    log: InMemoryPublicationLog = field(default_factory=InMemoryPublicationLog)
    objects: InMemoryBinaryObjectStore = field(default_factory=InMemoryBinaryObjectStore)
    scope: ObjectScope = field(default_factory=lambda: ObjectScope(TENANT, SCOPE))

    def __post_init__(self) -> None:
        self.attempt()

    def attempt(self, *, run: bool = True) -> None:
        """Another attempt of the run, or (`run` False) one whose log holds nothing yet."""
        from app.modules.agents.context.told_files import ToldFiles

        if not run:
            self.log = InMemoryPublicationLog()
        store = RegistryArtifactStore(
            self.world.registry, Actor(org_id=TENANT, user_id=USER, run_id="run-1"),
            told=ToldFiles(this_run_only=True, run_ids=frozenset({"run-1"})) if self.told else None,
        )
        self.publisher = WorkspaceArtifactPublisher(store, self.log, self.objects, object_scope=lambda _b: self.scope)

    async def outputs(self, text: str, names: tuple[str, ...] = NAMES) -> list[OutputFile]:
        return [
            OutputFile(name, await self.objects.put(self.scope, f"{text} {name}".encode()), "text/markdown")
            for name in names
        ]

    async def save(self, text: str, *, draft: bool = False, names: tuple[str, ...] = NAMES) -> PublishReport:
        return await self.publisher.publish_changes(
            binding(), manifest(), await self.outputs(text, names), draft=draft, derivation=DERIVATION,
        )

    async def before(self, before: str) -> None:
        if "version" in before:
            assert (await self.save("one")).refused == ()
            self.attempt(run=False)
        if "draft" in before:
            assert (await self.save("two", draft=True)).refused == ()
        if "intents" in before:
            await self.publisher.prepare(binding(), await self.outputs("last"))
            self.attempt()

    async def act(self, act: str) -> PublishReport | SettleReport | None:
        if act == "prepare":
            return await self.publisher.prepare(binding(), await self.outputs("last"))
        if act == "publish pending":
            return await self.publisher.publish_pending(
                binding(), manifest(), await self.outputs("last"), draft=False, derivation=DERIVATION,
            )
        if act == "finalize":
            return await self.publisher.finalize(binding())
        if act == "discard":
            return await self.publisher.discard_drafts(binding())
        return await self.save("last", draft=act == "save a draft")

    def stored(self, name: str) -> tuple[int, str, list[int]] | None:
        """The one file of the name: its version, its state, and the versions known to be made from something."""
        nodes = self.world.graph.nodes
        found = [(key, doc) for key, doc in nodes["artifacts"].items() if doc["name"] == name]
        if not found:
            return None
        ((key, doc),) = found
        state = "deleted" if nodes["records"][key].get("isDeleted") else doc["lifecycleStatus"]
        return nodes["records"][key]["version"], state, [e.version for e in parse_provenance(key, doc.get("provenance"))]

    async def ids_of(self, name: str) -> tuple[str, ...]:
        """How a read of the file names it: by its name, its id, or the id it will have."""
        (last,) = await self.outputs("last", (name,))
        intent = publish_intent_id("run-1", name, last.content.content_hash)
        known = [key for key, doc in self.world.graph.nodes["artifacts"].items() if doc["name"] == name]
        return repr(name), artifact_id_for(intent), *known


@pytest.mark.parametrize("told", [False, True])
@pytest.mark.parametrize("step", STEPS)
async def test_whichever_read_of_one_file_fails_only_that_file_is_left_and_the_run_can_finish_it(
    monkeypatch: pytest.MonkeyPatch, step: str, told: bool,
) -> None:
    """The first read of the file that fails is each one it takes in turn, and every read of it after fails too. None of
    the five ends the call, and what is told of the file is what is stored of it."""
    monkeypatch.setattr("app.services.artifact_registry.lineage._READ_AGAIN_S", 0)
    before, act = STEPS[step]

    async def with_reads_away_from(first: int) -> bool:
        """Whether that many reads of the file were made, so that one failed."""
        files = ThreeFiles(served(registry_world(), monkeypatch), told)
        await files.before(before)
        ids, was, reads = await files.ids_of("a.md"), files.stored("a.md"), 0

        def failing(read):  # noqa: ANN202
            async def one(*args: object, **kwargs: object) -> object:
                nonlocal reads
                if any(known in f"{args}{kwargs}" for known in ids):
                    reads += 1
                    if reads >= first:
                        raise ConnectionError("graph down")
                return await read(*args, **kwargs)

            return one

        with monkeypatch.context() as down:
            for name in GRAPH_READS:
                down.setattr(files.world.graph, name, failing(getattr(files.world.graph, name)))
            report = await files.act(act)
        refused = [(r.path, r.reason_code) for r in report.refused] if report is not None else []
        unread, unfinished = [("a.md", "artifact_not_storable")], [("a.md", "artifact_not_finished")]
        assert refused in ([], unread, unfinished), first
        if refused == unread:
            assert files.stored("a.md") == was, first
        if refused == unfinished:
            assert files.stored("a.md")[0] == (was[0] if was else 0) + 1, first
        others = [files.stored(name) for name in NAMES[1:]]
        newest = {"": 0, "intents": 0, "version draft": 2}.get(before, 1) + (
            0 if act in ("prepare", "finalize") or step == "discard new drafts" else 1
        )
        state = {"save a draft": "DRAFT", "discard": "deleted" if before == "draft" else "PUBLISHED"}.get(act, "PUBLISHED")
        whole = (newest, state, list(range(1, newest + 1)))
        if act == "prepare":
            assert others == [None, None] and len((await files.log.history(binding())).intents) == 3
            assert (await files.save("last")).refused == ()
            assert [files.stored(name) for name in NAMES] == [(1, "PUBLISHED", [1])] * 3
        else:
            assert others == [whole, whole], first
        # The reads are back: the same step again finishes the file, and nothing is left open.
        if act in ("save", "save a draft", "publish pending"):
            again = await files.act(act)
            assert again is not None and again.refused == ()
            # A version already there as final is not made a draft again.
            assert files.stored("a.md") in ((whole,) if act != "save a draft" else (whole, (newest, "PUBLISHED", whole[2]))), first
        elif act == "finalize":
            left = [card.name for card in (await files.publisher.finalize(binding())).settled]
            assert left == [path for path, _ in refused] and files.stored("a.md") == whole, first
        elif refused == unread:
            assert [c.name for c in (await files.publisher.discard_drafts(binding())).settled if c.lifecycle != "final"] == ["a.md"]
            assert files.stored("a.md") == whole, first
        return reads >= first

    first = 1
    while await with_reads_away_from(first):
        first += 1
    assert first > (1 if act == "prepare" else 4)


@pytest.mark.parametrize("step", ["save over a version", "discard drafts over a version"])
async def test_a_storage_outage_ends_the_call_and_the_next_one_goes_on(monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    from app.modules.transformers.blob_storage import TransientStorageError

    before, act = STEPS[step]
    files = ThreeFiles(served(registry_world(), monkeypatch), told=False)
    await files.before(before)

    async def outage(**_: object) -> dict[str, object]:
        raise TransientStorageError("status: 503")

    with monkeypatch.context() as down:
        down.setattr(files.world.blob, "upload_artifact_version", outage)
        with pytest.raises(TransientStorageError):
            _ = await files.act(act)
    files.attempt()
    report = await files.act(act)
    assert report is not None and report.refused == ()
    newest = 3 if act == "discard" else 2
    assert [files.stored(name) for name in NAMES] == [(newest, "PUBLISHED", list(range(1, newest + 1)))] * 3


def unfinished(patch: pytest.MonkeyPatch) -> None:
    """Every version is stored, and what it was made from is not."""
    from harness_core.artifacts.errors import ArtifactNotFinished

    async def away(*_: object) -> None:
        raise ArtifactNotFinished("down")

    patch.setattr(RegistryArtifactStore, "record_provenance", away)


def holds(files: ThreeFiles, name: str, text: str) -> bool:
    (doc,) = [doc for doc in files.world.graph.nodes["artifacts"].values() if doc["name"] == name]
    return doc["contentHash"].removeprefix("sha256:") == sha256(text.encode()).hexdigest()


@pytest.mark.parametrize("draft", [False, True])
@pytest.mark.parametrize("then", ["finalize", "discard", "save"])
async def test_a_version_not_finished_is_never_put_over_a_newer_one_of_another_writer(
    monkeypatch: pytest.MonkeyPatch, then: str, draft: bool,
) -> None:
    files = ThreeFiles(served(registry_world(), monkeypatch), told=False)
    with monkeypatch.context() as down:
        unfinished(down)
        report = await files.save("old", names=("a.md",), draft=draft)
        assert [(r.path, r.reason_code) for r in report.refused] == [("a.md", "artifact_not_finished")]
    await files.world.registry.register_output(
        actor=Actor(org_id=TENANT, user_id=USER, run_id="run-1"), name="a.md", artifact_type=ArtifactType.DOCUMENT,
        mime_type="text/markdown", content=b"newer", conversation_id=SCOPE,
    )
    if then == "finalize":
        assert (await files.publisher.finalize(binding())).refused == ()
    elif then == "discard":
        assert (await files.publisher.discard_drafts(binding())).refused == ()
    else:
        assert [p.path for p in (await files.save("other", names=("b.md",))).published] == ["b.md"]
    assert holds(files, "a.md", "newer") and files.stored("a.md")[0] == 2


async def test_a_newer_save_of_a_file_follows_the_one_not_finished_and_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    files = ThreeFiles(served(registry_world(), monkeypatch), told=False)
    with monkeypatch.context() as down:
        unfinished(down)
        assert (await files.save("one", names=("a.md",), draft=True)).published == ()
    assert (await files.save("two", names=("a.md",), draft=True)).refused == ()
    assert [card.name for card in (await files.publisher.finalize(binding())).settled] == ["a.md"]
    # What the first was made from stays unknown: only its owner is shown that version.
    assert holds(files, "a.md", "two a.md") and files.stored("a.md") == (2, "PUBLISHED", [2])


@pytest.mark.parametrize("carded", [False, True])
@pytest.mark.parametrize("failing", ["x.md", "report.md", None])
async def test_a_cut_short_turn_names_its_partial_answer_only_when_that_file_is_saved_whole(
    monkeypatch: pytest.MonkeyPatch, failing: str | None, carded: bool,
) -> None:
    """`x.md`: another file of the run is not finished, and the partial answer itself cannot be stored. `carded`: the
    file's placeholder was saved before, and is never what the run ends with as its file."""
    from harness_core.artifacts.errors import ArtifactNotReadable
    from harness_core.engines.durable.handoff import save_handoff
    from harness_core.engines.outcome.deliverable import Deliverable
    from harness_core.workspace.memory import InMemoryWorkspaceStore

    files = ThreeFiles(served(registry_world(), monkeypatch), told=False)
    if carded:
        assert (await files.save("placeholder", names=("report.md",), draft=True)).refused == ()
    with monkeypatch.context() as down:
        unfinished(down)
        assert (await files.save("placeholder", names=("x.md",), draft=True)).published == ()
        if failing != "report.md":
            down.undo()
        if failing == "x.md":
            async def unread(*_: object) -> None:
                raise ArtifactNotReadable("down")

            down.setattr(RegistryArtifactStore, "current" if carded else "find_by_name", unread)
        saved = await save_handoff(
            store=InMemoryWorkspaceStore(), objects=files.objects, publisher=files.publisher, binding=binding(),
            object_scope=files.scope, workspace_id="ws1", request="q", answer="the partial answer", reason="time",
            calls=[], wrote_outputs=False, derivation=DERIVATION, deliverable=Deliverable("file", "report.md"), banner="B",
        )
    assert saved.deliverable == ("report.md" if failing is None else None)
    # As the run's end does: a file it still owes stays a draft.
    owed = frozenset({"report.md"}) if saved.deliverable is None else frozenset[str]()
    settled = await files.publisher.finalize(binding(), keep_drafts=owed)
    assert "report.md" not in [card.name for card in settled.settled]
    if failing is None:
        assert files.stored("report.md") == ((2, "PUBLISHED", [1, 2]) if carded else (1, "PUBLISHED", [1]))
    assert files.stored("x.md") == (1, "DRAFT", [])


@pytest.mark.parametrize("other", [None, "a newer text", "one a.md"])
async def test_a_changed_save_follows_the_runs_own_version_not_finished_and_no_other(
    monkeypatch: pytest.MonkeyPatch, other: str | None,
) -> None:
    """`other`: what another run stores on top of it. The very text the run stored counts as the run's own version."""
    files = ThreeFiles(served(registry_world(), monkeypatch), told=False)
    assert (await files.save("zero", names=("a.md",), draft=True)).refused == ()
    with monkeypatch.context() as down:
        unfinished(down)
        assert (await files.save("one", names=("a.md",), draft=True)).published == ()
    if other is not None:
        _, version = await files.world.registry.register_output(
            actor=Actor(org_id=TENANT, user_id=USER, run_id="run-2"), name="a.md", artifact_type=ArtifactType.DOCUMENT,
            mime_type="text/markdown", content=other.encode(), conversation_id=SCOPE,
        )
        assert version is not None and version.deduplicated is (other == "one a.md")
    report = await files.save("two", names=("a.md",), draft=True)
    if other == "a newer text":
        assert [(r.path, r.reason_code) for r in report.refused] == [("a.md", "artifact_version_conflict")]
        assert holds(files, "a.md", other) and files.stored("a.md")[0] == 3
        return
    assert report.refused == ()
    final = (await files.publisher.finalize(binding())).settled
    assert [(card.name, card.version, card.lifecycle) for card in final] == [("a.md", 3, "final")]
    # The version not finished stays without its sources, so only its owner is shown it.
    assert holds(files, "a.md", "two a.md") and files.stored("a.md") == (3, "PUBLISHED", [1, 3])
