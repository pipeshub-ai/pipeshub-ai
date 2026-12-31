"""What indexing reads out of an item's text (topics, categories, languages, organisations, named entities, values) goes
with that text: the push that replaces it removes it, and no job of the earlier text puts it back.
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app import edition_services
from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.arangodb import Connectors, EntityOrigin, ProgressStatus
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.models.blocks import BlocksContainer, SemanticMetadata
from app.modules.entity_resolution.models import (
    ORGANIZATION,
    EntityResolution,
    ResolutionMode,
    ResolvedEntity,
)
from app.modules.entity_resolution.organizations import extracted_organization_id
from app.modules.indexing import page_limit
from app.modules.indexing.derived_data import hold_text, text_of
from app.modules.indexing.duplicate_reconcile import DuplicateReconciler
from app.modules.named_entities.domain.kinds import EntityKind
from app.modules.named_entities.domain.models import (
    Mention,
    NamedEntity,
    NamedEntityExtraction,
)
from app.modules.named_entities.domain.values import MoneyValue
from app.modules.named_entities.graph_writer import (
    NamedEntityGraphWriter,
    PersistRetrySupersededError,
    mention_snapshot,
)
from app.modules.named_entities.keys import named_entity_key
from app.modules.named_entities.resolution import (
    ResolvedEntity as ResolvedName,
)
from app.modules.pipeline.coordinator import Coordinator
from app.modules.pipeline.leases import RevisionSuperseded
from app.modules.pipeline.models import Priority
from app.modules.pipeline.policy import DEFAULT_POLICY
from app.modules.pipeline.registry import StageRegistry
from app.modules.pipeline.stages.classify import ClassifyStage
from app.modules.pipeline.stages.classify_io import GraphClassifyIO
from app.modules.pipeline.stages.entities import EntitiesStage
from app.modules.pipeline.stages.entities_io import GraphEntitiesIO
from app.modules.pipeline.stages.record_io import _is_current
from app.modules.pipeline.state import (
    GraphHeadlineStatusWriter,
    GraphStageStateStore,
)
from app.modules.pipeline.worker import StageJobHandler
from app.modules.transformers.graphdb import GraphDBTransformer
from app.services.graph_db.common.record_visibility import INDEXED_REVISION
from app.services.messaging.config import StreamMessage
from tests.integration.graph_db.test_custom_source_old_text import (  # noqa: F401 - p, source: the fixtures
    Pushed,
    access,
    logger,
    p,
    source,
)
from tests.support.stage_worker_harness import make_job
from tests.unit.modules.pipeline.fakes import RecordingProducer

if TYPE_CHECKING:
    from app.models.entities import FileRecord

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

TOPIC, CATEGORY, LANGUAGE, COMPANY, PERSON = "Closing the Lyon site", "Restructuring", "French", "Blue Harbor", "Mara Quill"


class Job:
    """An enrichment job of the item: it reads the record when it starts and writes when it is told to."""

    def __init__(self, p: Pushed, record: dict) -> None:  # noqa: F811
        self.p, self.key, self.record = p, record.get("_key") or record["id"], record
        self.store = GraphDataStore(logger, p.provider)
        self.text = text_of(record["connectorName"], record["externalRevisionId"])

    @classmethod
    async def reads(cls, p: Pushed, external_id: str = "doc") -> Job:  # noqa: F811
        record = await p.record(external_id)
        return cls(p, {**record, "_key": p.id(external_id)})

    async def classify(self) -> None:
        metadata = SemanticMetadata(topics=[TOPIC], categories=[CATEGORY], languages=[LANGUAGE], departments=[])
        await GraphDBTransformer(self.p.provider, logger).write_taxonomy(self.key, metadata, text=self.text)

    async def companies(self) -> None:
        org = self.p.world.org
        resolution = EntityResolution(org_id=org, mode=ResolutionMode.APPLY)
        resolution.add(ResolvedEntity(ORGANIZATION, extracted_organization_id(org, COMPANY), COMPANY, COMPANY.lower(), True, "new",
                                      extracted_names=[COMPANY]))
        record: FileRecord | Any = type("Read", (), {
            "id": self.key, "org_id": org, "connector_name": Connectors.CUSTOM_SOURCE,
            "external_revision_id": self.record["externalRevisionId"],
            "semantic_metadata": SemanticMetadata(organizations=[COMPANY]),
        })()
        await GraphDBTransformer(self.p.provider, logger).link_organizations(record, resolution)

    async def names(self) -> None:
        org = self.p.world.org

        def named(kind: EntityKind, name: str, value: Any = None) -> ResolvedName:  # noqa: ANN401
            mention = Mention(block_index=0, char_start=0, char_end=len(name), surface=name, extractor="value")
            entity = NamedEntity(kind=kind, display_name=name, norm_key=name.lower(), value=value, mentions=[mention])
            return ResolvedName(entity=entity, graph_key=named_entity_key(org, kind.value, entity.norm_key))

        price = MoneyValue(amount=Decimal(870), amount_float=870.0, currency="EUR", amount_high=None)
        await NamedEntityGraphWriter(self.p.provider, self.store, logger).write(
            org, self.key, [named(EntityKind.PERSON, PERSON), named(EntityKind.CURRENCY, "EUR 870", price)], text=self.text,
        )

    async def all(self) -> None:
        await self.classify()
        await self.companies()
        await self.names()


async def told(p: Pushed, external_id: str = "doc") -> set[str]:  # noqa: F811
    """What the item's reader is told of what was read out of its text, over every way there is."""
    key, (_, ann), found = p.id(external_id), p.world.people["ann"], set()
    details = await p.provider.check_record_access_with_details(ann, p.world.org, key)
    if details:
        found |= {entry["name"] for entries in (details.get("metadata") or {}).values() for entry in entries or []}
    found |= {link["name"] for link in await p.provider.get_record_taxonomy_links([key], include_departments=True)}
    found |= {str(node.get("name")) for node in await p.provider.get_named_entities_for_record(key)}
    edges = await p.provider.get_edges_from_node(f"{C.RECORDS.value}/{key}", C.ENTITY_RELATIONS.value)
    found |= {COMPANY for e in edges if e.get("origin") == EntityOrigin.EXTRACTED.value}
    return found


ALL = {TOPIC, CATEGORY, LANGUAGE, COMPANY, PERSON, "EUR 870"}


@pytest.fixture
async def read(p: Pushed) -> Pushed:  # noqa: F811
    """The item, and another one with the same topics, both read by ann."""
    await p.item(1, "first text", id="twin", container="box", access=access(1, "ann"))
    await p.indexed("twin")
    for name in ("doc", "twin"):
        await (await Job.reads(p, name)).all()
        assert await told(p, name) == ALL
    return p


async def test_a_replaced_text_takes_what_was_read_out_of_it_along(read: Pushed) -> None:
    await read.item(2, "second text", container="box", access=access(2, "ann"))
    assert await told(read) == set()
    record = await read.record()
    assert record.get("contentRev") is None
    assert await told(read, "twin") == ALL, "another item keeps its own"
    await read.indexed()
    assert await told(read) == set(), "the new text is indexed, but not yet read"
    await (await Job.reads(read)).all()
    assert await told(read) == ALL


async def test_an_edition_is_told_of_replaced_texts_in_their_transaction(p: Pushed, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """What it does belongs to the push: when it fails, the earlier text is still the item's."""
    calls, fails, edition = [], [], edition_services.custom_source_edition()

    async def told_of(tx: Any, org_id: str, record_ids: Any) -> None:  # noqa: ANN401
        stored = await tx.get_record_by_key(p.id("doc"), raise_on_error=True)
        calls.append((org_id, set(record_ids), stored["externalRevisionId"]))
        if fails:
            raise RuntimeError("not removed")

    monkeypatch.setattr(
        edition_services, "custom_source_edition", lambda: dataclasses.replace(edition, on_text_replaced=told_of))
    await p.item(2, container="box", access=access(2, "ann", "bob"))
    await p.item(3, "first text", container="box", access=access(3, "ann", "bob"))
    assert calls == [], "no text was replaced"
    first = (await p.record())["externalRevisionId"]
    fails.append(1)
    with contextlib.suppress(RuntimeError, AssertionError):
        await p.item(4, "second text", container="box", access=access(4, "ann", "bob"))
    assert calls and (await p.record())["externalRevisionId"] == first
    fails.clear()
    calls.clear()
    await p.item(4, "second text", container="box", access=access(4, "ann", "bob"))
    second = (await p.record())["externalRevisionId"]
    assert second != first
    assert calls == [(p.world.org, {p.id("doc")}, second)], "told once, after the new text is stored in the same transaction"
    calls.clear()
    await p.item(5, "second text", container="box", access=access(5, "ann", "bob"))
    assert calls == [], "the same text again replaces nothing"


@pytest.mark.parametrize("content", [{"text": "second text"}, {"none": "removed"}], ids=["text", "none"])
@pytest.mark.parametrize("deleted", [False, True], ids=["live", "deleted-and-restored"])
async def test_an_edition_is_told_however_the_text_goes(
    p: Pushed, monkeypatch: pytest.MonkeyPatch, deleted: bool, content: dict,  # noqa: F811
) -> None:
    calls, edition = [], edition_services.custom_source_edition()

    async def told_of(_tx: object, org_id: str, record_ids: Any) -> None:  # noqa: ANN401
        calls.append((org_id, set(record_ids)))

    monkeypatch.setattr(
        edition_services, "custom_source_edition", lambda: dataclasses.replace(edition, on_text_replaced=told_of))
    await p.item(1, "a new item", id="new", container="box", access=access(1, "ann"))
    assert calls == [], "a new item replaces nothing"
    back = {}
    if deleted:
        await p.send("/delete", deletes=[{"entity": "item", "id": "doc", "version": 2}])
        back = {"restoreOf": 2}
    await p.send("/items", items=[{"id": "doc", "version": 3, "title": "doc", "container": "box", "access": access(3, "ann", "bob"),
                                   "content": content, **back}])
    assert calls == [(p.world.org, {p.id("doc")})]


async def test_other_changes_leave_it(read: Pushed) -> None:
    await read.item(2, container="box", access=access(2, "ann", "bob"))
    await read.item(3, "first text", container="box", access=access(3, "ann", "bob"))
    assert await told(read) == ALL


async def test_a_text_taken_away_takes_it_along(read: Pushed) -> None:
    await read.send("/items", items=[{"id": "doc", "version": 2, "title": "doc", "container": "box", "access": access(2, "ann"),
                                      "content": {"none": "removed"}}])
    assert await told(read) == set()


@pytest.mark.parametrize("indexed", [False, True], ids=["waiting", "indexed"])
@pytest.mark.parametrize("comes_back", [False, True], ids=["another-text", "the-same-text-again"])
async def test_a_late_job_of_the_earlier_text_writes_nothing(p: Pushed, indexed: bool, comes_back: bool) -> None:  # noqa: F811
    first = await Job.reads(p)
    await p.item(2, "second text", container="box", access=access(2, "ann"))
    late = first
    if comes_back:
        await p.indexed()
        late = await Job.reads(p)
        await p.item(3, "first text", container="box", access=access(3, "ann"))
    if indexed:
        await p.indexed()
    with pytest.raises(RevisionSuperseded):
        await late.classify()
    await late.companies()
    with pytest.raises(PersistRetrySupersededError):
        await late.names()
    assert await told(p) == set()


async def test_a_job_that_starts_while_the_text_waits_reads_the_earlier_copy(p: Pushed) -> None:  # noqa: F811
    """What is stored then is still the earlier text's, whatever revision the record names."""
    rev = "rev-of-first"
    await p.provider.batch_update_nodes([{"_key": p.id("doc"), "id": p.id("doc"), "contentRev": rev}], C.RECORDS.value)
    assert _is_current(await p.record(), rev)
    await p.item(2, "second text", container="box", access=access(2, "ann"))
    record = await p.record()
    assert not _is_current(record, rev)
    assert not _is_current({**record, "contentRev": rev}, rev), "a revision written late says nothing"
    with pytest.raises(RevisionSuperseded):
        await (await Job.reads(p)).classify()
    assert await told(p) == set()


async def test_a_push_during_the_write_waits_for_it_and_removes_it(p: Pushed) -> None:  # noqa: F811
    """The push is sent while the job holds the item, and the job writes its link only after that."""
    job, held, go = await Job.reads(p), asyncio.Event(), asyncio.Event()

    async def writes() -> None:
        async with job.store.transaction(explicit=True) as tx:
            await hold_text(tx, job.key, job.text)
            held.set()
            await go.wait()
            await job.store.graph_provider.batch_create_entity_relations([{
                "_from": f"{C.RECORDS.value}/{job.key}", "_to": f"{C.ORGS.value}/{p.world.org}", "origin": EntityOrigin.EXTRACTED.value,
                "edgeType": "MENTIONED_IN", "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
            }], transaction=tx.txn)

    writing = asyncio.create_task(writes())
    await held.wait()
    push = asyncio.create_task(p.item(2, "second text", container="box", access=access(2, "ann")))
    done, _ = await asyncio.wait({push}, timeout=1)
    assert not done, "the push did not wait for the job that holds the item"
    go.set()
    await writing
    await push
    assert await told(p) == set()
    with pytest.raises(RevisionSuperseded):
        await job.classify()


class Classifies(GraphClassifyIO):
    """The classification with a stand-in for the model and for the stored record; what it asks the graph is real."""

    runs, stored, finds = 0, False, True
    pushed: Pushed

    async def model_identity(self, org_id: str) -> str:
        return "model"

    async def departments(self, org_id: str) -> list[str]:
        return []

    async def classify_config(self, job: Any) -> dict[str, Any]:  # noqa: ANN401
        return {}

    async def load_blocks(self, job: Any) -> BlocksContainer:  # noqa: ANN401
        return BlocksContainer(blocks=[], block_groups=[])

    async def classify(self, *_: object) -> SemanticMetadata:
        type(self).runs += 1
        return SemanticMetadata(summary="A text.", topics=[TOPIC] if self.finds else [])

    async def stored_metadata_present(self, job: Any) -> bool:  # noqa: ANN401
        return self.stored

    async def restore_stored_metadata(self, *_: object, **__: object) -> None:
        type(self).stored = True

    async def save(self, job: Any, record_ids: list[str], metadata: SemanticMetadata) -> None:  # noqa: ANN401
        if metadata.topics:
            await (await Job.reads(self.pushed)).classify()
        type(self).stored = True


class Names(GraphEntitiesIO):
    """The same for named entities."""

    runs, stored, finds = 0, False, True
    pushed: Pushed

    async def entities_config(self, job: Any) -> dict[str, Any]:  # noqa: ANN401
        return {}

    async def load_blocks(self, job: Any) -> BlocksContainer:  # noqa: ANN401
        return BlocksContainer(blocks=[], block_groups=[])

    async def extract(self, *_: object) -> NamedEntityExtraction:
        type(self).runs += 1
        return NamedEntityExtraction(status="COMPLETED")

    async def save(self, *_: object) -> str:
        org, found = self.pushed.world.org, []
        if self.finds:
            await (await Job.reads(self.pushed)).names()
            mention = Mention(block_index=0, char_start=0, char_end=len(PERSON), surface=PERSON, extractor="value")
            entity = NamedEntity(kind=EntityKind.PERSON, display_name=PERSON, norm_key=PERSON.lower(), mentions=[mention])
            found = [ResolvedName(entity=entity, graph_key=named_entity_key(org, EntityKind.PERSON.value, entity.norm_key))]
        self._mention_snapshot = mention_snapshot(org, found, 1)
        return "written"


@pytest.mark.parametrize("finds", [True, False], ids=["something", "nothing"])
@pytest.mark.parametrize(("stage", "io", "name"), [(ClassifyStage(), Classifies, TOPIC), (EntitiesStage(), Names, PERSON)],
                         ids=["topics", "names"])
async def test_a_text_that_comes_back_is_read_again(
    p: Pushed, stage: Any, io: Any, name: str, finds: bool, monkeypatch: pytest.MonkeyPatch,  # noqa: F811, ANN401
) -> None:
    """A finished stage belongs to its text: an item that gets the text back gets its names back too. The model is asked again
    only for that, never because a text has nothing to find."""
    for field, value in (("runs", 0), ("stored", False), ("finds", finds), ("pushed", p)):
        monkeypatch.setattr(io, field, value, raising=False)
    graph, key = p.provider, p.id("doc")
    registry, states, headlines = StageRegistry(), GraphStageStateStore(graph), GraphHeadlineStatusWriter(graph)
    registry.register_external("embed")
    registry.register(stage)
    coordinator = Coordinator(registry, states, headlines, RecordingProducer(), policy_for=lambda _: DEFAULT_POLICY, logger=logger)

    def io_for(job: Any, deadline: Any) -> Any:  # noqa: ANN401
        unused = ("blob_storage", "sink", "config_service", "record_from_document", "record_leases")
        model = {"classifier": None} if io is Classifies else {}
        return io(job, deadline, policy=DEFAULT_POLICY, graph=graph, **dict.fromkeys(unused), **model)

    handler = StageJobHandler(registry, states, headlines, coordinator, io_for, logger=logger, worker_id="w1")
    revisions = {"first text": f"rev-1-{key}", "second text": f"rev-2-{key}"}

    async def asked(text: str) -> None:
        """Somebody's question wants the stage for the item, and the job runs."""
        job = make_job(stage=stage.name, org_id=p.world.org, virtual_record_id=f"v-{key}", rev=revisions[text], record_ids=(key,),
                       connector_id=p.world.conn, text_digest=text)
        await coordinator.redrive(job.view, stage.name, priority=Priority.BULK, force=False)
        job = (await states.get(job.state_key)).to_job()
        async for _ in handler(StreamMessage(eventType="stageJob", payload=job.model_dump(mode="json", by_alias=True))):
            pass
        assert (await states.get(job.state_key)).status is ProgressStatus.COMPLETED

    async def indexed(text: str) -> None:
        """The index run of the text ends; it writes the stored record anew."""
        await p.indexed()
        io.stored = False
        await graph.batch_update_nodes([{"_key": key, "id": key, "contentRev": revisions[text]}], C.RECORDS.value)

    there = {name} if finds else set()
    await indexed("first text")
    await asked("first text")
    await asked("first text")
    await indexed("first text")
    await asked("first text")
    assert io.runs == 1, "nothing was replaced: the finished stage counts"
    assert await told(p) & {name} == there
    for version, text in ((2, "second text"), (3, "first text")):
        await p.item(version, text, container="box", access=access(version, "ann"))
        await indexed(text)
        await asked(text)
        await asked(text)
        assert await told(p) & {name} == there, "the text is indexed, and what was read out of it is missing"
    assert io.runs == (3 if finds else 2)


async def test_a_finished_item_gives_a_waiting_one_nothing(read: Pushed) -> None:
    """Both hold the same virtual record; one was given another text since."""
    ids, shared = [read.id("doc"), read.id("twin")], f"v-shared-{read.world.conn}"
    await read.provider.batch_update_nodes(
        [{"_key": i, "id": i, "virtualRecordId": shared, "contentRev": "same"} for i in ids], C.RECORDS.value)
    await read.item(2, "second text", container="box", access=access(2, "ann"))
    assert await DuplicateReconciler(
        graph_provider=read.provider, sink=None, sync_vector_membership=AsyncMock(), logger=logger,
    ).reconcile(read.id("twin"), shared)
    assert await told(read) == set()
    # The page limit asks whether the index is of the bytes it read: nothing says so here.
    record = await read.record()
    long = page_limit.LongDocument(read.id("doc"), record, read.world.org, b"%PDF", "rev-of-second", None, host=AsyncMock())
    assert not await page_limit._keep_eligible(long)


async def test_a_waiting_copy_is_not_finished_by_a_text_it_was_given_before(p: Pushed) -> None:  # noqa: F811
    """The item waits behind another one with its second text, gets its first text back, and the other one finishes."""
    doc, other = p.id("doc"), p.id("other-doc")
    await p.item(2, "second text", container="box", access=access(2, "ann"))
    await p.item(1, "second text", id="other-doc", container="box", access=access(1, "ann"))
    await p.provider.batch_update_nodes([
        {"_key": doc, "id": doc, "md5Checksum": "md5-second", "indexingStatus": "QUEUED"},
        {"_key": other, "id": other, "md5Checksum": "md5-second"},
    ], C.RECORDS.value)
    await p.item(3, "first text", container="box", access=access(3, "ann"))
    await p.provider.batch_update_nodes([
        {"_key": doc, "id": doc, "indexingStatus": "QUEUED"},
        {"_key": other, "id": other, "indexingStatus": "COMPLETED", "virtualRecordId": "v-other"},
    ], C.RECORDS.value)
    await p.provider.update_queued_duplicates_status(other, "COMPLETED", "v-other", run_md5="md5-second")
    record = await p.record()
    assert record["indexingStatus"] == "QUEUED"
    assert record[INDEXED_REVISION] != record["externalRevisionId"]
    assert record.get("virtualRecordId") != "v-other"
