"""A duplicate is found by its own reader while its twin's classification and entities have not run, on a real Neo4j and ArangoDB.

Fifty files in one collection: 10 twins with an attached copy, 10 twins with a
copy that waited QUEUED and was promoted, and 10 files with no copy. Each twin is COMPLETED with its extraction
QUEUED. The classify and entities stages are never started, so they stay blocked for the whole test. The copies go
through the real code: the attach is ``EventProcessor._check_duplicate_by_md5`` over the real graph provider, and the
promotion is ``update_queued_duplicates_status`` followed by the real ``QueuedCopies`` release. Only the vector store
is out of the process: ``sync_vector_membership`` is a recorder, and the test asserts it ran for every copy's vrid
(the vector search of a copy returns it only after that sync).

Then, for each copy, before any stage returns:
- it is COMPLETED, holds the twin's vrid, extraction NOT_STARTED, and owes both enrichments (markers and due times);
- its own reader gets it, and only it, from ``filter_accessible_virtual_record_ids`` (the adjudication of vector,
  grep and KG-lookup hits), the twin's owner gets the twin, and a user with no access gets neither.

Then the stages end, and the real ``FollowerEnrichment`` settles every copy over the real graph and stage-state
store: outcome written, markers gone, and the output written to each copy is the twin's.

  docker compose -f deployment/docker-compose/docker-compose.integration.graph-db.yml \
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && NEO4J_IT_URI=bolt://localhost:17687 ARANGO_IT_URL=http://localhost:18529 \
    pytest tests/integration/test_duplicate_searchable_while_classifying_e2e.py -m integration

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import random
import uuid
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.core.org_context import for_org
from app.events.events import EventProcessor
from app.models.entities import FileRecord, RecordType
from app.modules.pipeline.duplicates import QueuedCopies
from app.modules.pipeline.followers import FollowerEnrichment, RevisionState
from app.modules.pipeline.models import StageJob, StageState
from app.modules.pipeline.state import GraphStageStateStore
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.interface.graph_db_provider import (
    CLASSIFY_OWED_DUE_AT_FIELD,
    CLASSIFY_OWED_FIELD,
    DUPLICATE_RECONCILE_GRACE_MS,
    ENTITIES_OWED_DUE_AT_FIELD,
    ENTITIES_OWED_FIELD,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.resource_governor.models import ParseTier
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support import it_backends

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

NEO4J_PASSWORD = os.environ.get("NEO4J_IT_PASSWORD", "ensure-it-pass")
ARANGO_PASSWORD = os.environ.get("ARANGO_IT_PASSWORD", "ensure-it-pass")
ARANGO_DB = "duplicate_searchable_while_classifying_e2e"
logger = logging.getLogger("duplicate-searchable-it")

ATTACHED, PROMOTED, ALONE = 10, 10, 10
COMPLETED = ProgressStatus.COMPLETED.value


@dataclass
class _File:
    twin_id: str
    vrid: str
    content: bytes
    copy_id: str | None = None
    rev: str = ""


@dataclass
class _World:
    graph: IGraphDBProvider
    org_id: str
    owner1: str  # user id of the twins' owner (connector K1)
    owner2: str  # user id of the copies' owner (connector K2, the same connector type)
    nobody: str
    k1: str
    k2: str
    files: dict[str, _File] = field(default_factory=dict)  # name -> file
    synced: list[str] = field(default_factory=list)
    keys: dict[str, str] = field(default_factory=dict)
    ids: list[str] = field(default_factory=list)

    def copies(self) -> list[_File]:
        return [f for f in self.files.values() if f.copy_id]


async def _connect_neo4j(monkeypatch: pytest.MonkeyPatch) -> IGraphDBProvider:
    monkeypatch.setenv("NEO4J_URI", it_backends.endpoint("NEO4J_IT_URI"))
    monkeypatch.setenv("NEO4J_USERNAME", "neo4j")
    monkeypatch.setenv("NEO4J_PASSWORD", NEO4J_PASSWORD)
    monkeypatch.setenv("NEO4J_DATABASE", "neo4j")
    provider = Neo4jProvider(logger, MagicMock())
    if not await asyncio.wait_for(provider.connect(), timeout=60):
        raise ConnectionError("Neo4jProvider.connect returned False")
    await provider.ensure_schema()
    return provider


async def _connect_arango() -> IGraphDBProvider:
    config_service = MagicMock()
    config_service.get_config = AsyncMock(
        return_value={"url": it_backends.endpoint("ARANGO_IT_URL"), "username": "root",
                      "password": ARANGO_PASSWORD, "db": ARANGO_DB}
    )
    provider = ArangoHTTPProvider(logger, config_service)
    if not await asyncio.wait_for(provider.connect(), timeout=60):
        raise ConnectionError("ArangoHTTPProvider.connect returned False")
    await provider.ensure_schema()
    return provider


def _record(w: _World, record_id: str, name: str, connector_id: str, status: str) -> FileRecord:
    return FileRecord(
        id=record_id, org_id=w.org_id, record_name=f"{name}.txt", record_type=RecordType.FILE,
        external_record_id=f"ext-{record_id}", version=1, origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.GOOGLE_DRIVE, connector_id=connector_id, mime_type="text/plain",
        weburl=f"https://source.example/{record_id}", indexing_status=status, is_file=True, extension="txt",
        size_in_bytes=64,
    )


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    async with contextlib.AsyncExitStack() as cleanup:
        variable = "NEO4J_IT_URI" if request.param == "neo4j" else "ARANGO_IT_URL"
        try:
            graph = await (_connect_neo4j(monkeypatch) if request.param == "neo4j" else _connect_arango())
        except Exception as exc:
            it_backends.unavailable(variable, exc)
        cleanup.push_async_callback(graph.disconnect)
        suffix = uuid.uuid4().hex[:10]
        w = _World(
            graph=graph, org_id=f"org-dup-{suffix}", owner1=f"u1-{suffix}", owner2=f"u2-{suffix}",
            nobody=f"u3-{suffix}", k1=f"drive1-{suffix}", k2=f"drive2-{suffix}",
        )
        cleanup.push_async_callback(_remove, w)
        await _seed(w)
        yield w


async def _seed(w: _World) -> None:
    g = w.graph
    now = get_epoch_timestamp_in_ms()
    for user in (w.owner1, w.owner2, w.nobody):
        w.keys[user] = f"key-{user}"
        w.ids.append(w.keys[user])
    await g.batch_upsert_nodes(
        [{"id": w.keys[u], "userId": u, "orgId": w.org_id, "email": f"{u}@example.com", "fullName": u,
          "isActive": True, "createdAtTimestamp": now, "updatedAtTimestamp": now}
         for u in (w.owner1, w.owner2, w.nobody)],
        collection=CollectionNames.USERS.value,
    )
    await g.batch_upsert_nodes(
        [{"id": k, "orgId": w.org_id, "name": "Drive", "type": "Drive", "appGroup": "Google Workspace",
          "scope": "team", "isActive": True, "createdAtTimestamp": now, "updatedAtTimestamp": now,
          "vectorMembershipBackfilled": True} for k in (w.k1, w.k2)],
        collection=CollectionNames.APPS.value,
    )
    w.ids += [w.k1, w.k2]
    kinds = ["attached"] * ATTACHED + ["promoted"] * PROMOTED + ["alone"] * ALONE
    twins, copies = [], []
    for index, kind in enumerate(kinds):
        name = f"{kind}-{index}"
        f = _File(twin_id=f"twin-{index}-{uuid.uuid4().hex[:8]}", vrid=f"vrid-{index}-{uuid.uuid4().hex[:8]}",
                  content=f"file {index} {w.org_id}".encode())
        w.files[name] = f
        # An attached copy's twin is already indexed; a promoted copy's twin is still indexing while the copy waits.
        status = ProgressStatus.IN_PROGRESS.value if kind == "promoted" else COMPLETED
        twins.append(_record(w, f.twin_id, name, w.k1, status))
        w.ids.append(f.twin_id)
        if kind != "alone":
            f.copy_id = f"copy-{index}-{uuid.uuid4().hex[:8]}"
            copies.append(_record(w, f.copy_id, f"{name}-copy", w.k2, ProgressStatus.QUEUED.value))
            w.ids.append(f.copy_id)
    await g.batch_upsert_records(twins + copies)

    def edge(user: str, to_id: str, to_collection: str, **extra: object) -> dict:
        return {"from_id": w.keys[user], "from_collection": CollectionNames.USERS.value, "to_id": to_id,
                "to_collection": to_collection, "createdAtTimestamp": now, "updatedAtTimestamp": now, **extra}

    await g.batch_create_edges(
        [edge(w.owner1, f.twin_id, CollectionNames.RECORDS.value, role="OWNER", type="USER") for f in w.files.values()]
        + [edge(w.owner2, f.copy_id, CollectionNames.RECORDS.value, role="OWNER", type="USER") for f in w.copies()],
        collection=CollectionNames.PERMISSION.value,
    )
    await g.batch_create_edges(
        [edge(w.owner1, w.k1, CollectionNames.APPS.value, syncState="COMPLETED", lastSyncUpdate=now),
         edge(w.owner2, w.k2, CollectionNames.APPS.value, syncState="COMPLETED", lastSyncUpdate=now)],
        collection=CollectionNames.USER_APP_RELATION.value,
    )
    processor = _processor(w)
    for f in w.files.values():
        md5 = processor._hash_for_dedup(f.content, "FILE", None)
        for record_id in (f.twin_id, f.copy_id):
            if record_id:
                assert await g.update_node(record_id, CollectionNames.RECORDS.value, {"md5Checksum": md5})
        twin_fields: dict[str, Any] = {"virtualRecordId": f.vrid, "hasIndexedCopy": True,
                                       "contentRev": f"rev-{f.vrid}"}
        twin_fields["extractionStatus"] = ProgressStatus.QUEUED.value
        assert await g.update_node(f.twin_id, CollectionNames.RECORDS.value, twin_fields)
        f.rev = twin_fields["contentRev"]


async def _remove(w: _World) -> None:
    ids = list(w.ids)
    g = w.graph
    if isinstance(g, Neo4jProvider):
        await g.client.execute_query("MATCH (n) WHERE n.id IN $ids OR n.virtualRecordId STARTS WITH 'vrid-' AND n.orgId = $o DETACH DELETE n",
                                     parameters={"ids": ids, "o": w.org_id})
        return
    for collection in (CollectionNames.RECORDS.value, CollectionNames.FILES.value, CollectionNames.USERS.value,
                       CollectionNames.APPS.value, "stageStates"):
        await g.http_client.execute_aql(
            f"FOR d IN {collection} FILTER d._key IN @ids OR d.orgId == @o REMOVE d IN {collection}",
            {"ids": ids, "o": w.org_id},
        )
    for edges in (CollectionNames.PERMISSION.value, CollectionNames.IS_OF_TYPE.value,
                  CollectionNames.USER_APP_RELATION.value):
        await g.http_client.execute_aql(
            f"FOR e IN {edges} FILTER PARSE_IDENTIFIER(e._from).key IN @ids OR PARSE_IDENTIFIER(e._to).key IN @ids "
            f"REMOVE e IN {edges}", {"ids": ids},
        )


async def _stored_head(w: _World, vrid: str, _org_id: str, *, head_only: bool) -> dict[str, str]:
    """Each stored copy of this world is of the content its holders have."""
    assert head_only
    holders = await w.graph.get_records_by_virtual_record_id(vrid, raise_on_error=True)
    return {"md5_hash": (await w.graph.get_document(holders[0], CollectionNames.RECORDS.value))["md5Checksum"]}


def _processor(w: _World) -> EventProcessor:
    host = MagicMock()
    host.indexing_pipeline = AsyncMock()
    host.indexing_pipeline.vector_db_service = None  # no vector store here: the attach's points check takes the twin as holding them
    host.sink_orchestrator.blob_storage.get_actual_content_path = AsyncMock(return_value="stored/path")
    host.sink_orchestrator.blob_storage.get_record_from_storage = partial(_stored_head, w)
    processor = EventProcessor(MagicMock(), host, w.graph, MagicMock())

    async def membership(vrid: str) -> None:
        w.synced.append(vrid)

    processor.sync_vector_membership = membership  # type: ignore[method-assign]
    processor._sync_entities_for_attached_copy = AsyncMock()  # type: ignore[method-assign]
    return processor


@pytest.fixture(autouse=True)
def named_entities_on(monkeypatch: pytest.MonkeyPatch) -> None:
    async def enabled(_config_service: object, **_kwargs: object) -> bool:
        return True

    monkeypatch.setattr("app.services.featureflag.platform_settings.is_named_entity_extraction_enabled", enabled)


async def _attach_and_promote(w: _World) -> None:
    """The real attach for the 'attached' files, then the real promotion and release for the 'promoted' ones."""
    processor = _processor(w)
    for name, f in w.files.items():
        if name.startswith("attached"):
            doc = await w.graph.get_document(f.copy_id, CollectionNames.RECORDS.value)
            decision = await processor._check_duplicate_by_md5(f.content, dict(doc))
            assert decision.skip_indexing is True, name
    queued = QueuedCopies(w.graph, None, logger)
    queued.bind(processor.sync_vector_membership)
    queued.bind_named_entities_enabled(AsyncMock(return_value=True))
    for name, f in w.files.items():
        if name.startswith("promoted"):
            # The twin's indexing ends with its enrichment queued: the promotion does not wait for it.
            assert await w.graph.update_node(
                f.twin_id, CollectionNames.RECORDS.value,
                {"indexingStatus": COMPLETED, "extractionStatus": ProgressStatus.QUEUED.value},
            )
            await queued.release([f.twin_id])


async def _visible(w: _World, user: str, vrids: list[str]) -> dict[str, str]:
    return dict(await w.graph.filter_accessible_virtual_record_ids(vrids, user, w.org_id))


async def test_copies_are_found_while_enrichment_is_blocked(world: _World) -> None:
    await _attach_and_promote(world)
    vrids = [f.vrid for f in world.files.values()]
    mine = await _visible(world, world.owner2, vrids)
    theirs = await _visible(world, world.owner1, vrids)
    stranger = await _visible(world, world.nobody, vrids)
    now = get_epoch_timestamp_in_ms()
    for name, f in world.files.items():
        assert theirs.get(f.vrid) == f.twin_id, name
        assert f.vrid not in stranger, name
        if not f.copy_id:
            assert f.vrid not in mine, name
            continue
        copy = await world.graph.get_document(f.copy_id, CollectionNames.RECORDS.value)
        assert copy["indexingStatus"] == COMPLETED and copy["virtualRecordId"] == f.vrid, name
        assert copy["extractionStatus"] == ProgressStatus.NOT_STARTED.value, name
        assert copy[CLASSIFY_OWED_FIELD] is True and copy[ENTITIES_OWED_FIELD] is True, name
        assert copy[CLASSIFY_OWED_DUE_AT_FIELD] > now and copy[ENTITIES_OWED_DUE_AT_FIELD] > now, name
        assert "lastExtractionTimestamp" not in copy or copy["lastExtractionTimestamp"] is None, name
        # Found by its own reader (and it resolves to the copy, not the twin).
        assert mine.get(f.vrid) == f.copy_id, name
        assert f.vrid in world.synced, f"{name}: vector membership was never synced"
    assert len(world.copies()) == ATTACHED + PROMOTED


class _RecordingIO:
    """The per-copy writers of the follower: they record what each copy was given."""

    def __init__(self) -> None:
        self.classified: dict[str, str] = {}
        self.mentions: dict[str, Mapping[str, Any]] = {}

    async def write_classification(self, job: StageJob, copy_id: str, output: str, snapshot: object) -> bool:
        self.classified[copy_id] = output
        return True

    async def write_mentions(self, job: StageJob, copy_id: str, snapshot: Mapping[str, Any]) -> bool:
        self.mentions[copy_id] = snapshot
        return True


def _state(w: _World, f: _File, stage: str, output: str) -> StageState:
    job = StageJob.model_validate({
        "stage": stage, "stage_version": 1, "org_id": w.org_id, "virtual_record_id": f.vrid, "rev": f.rev,
        "record_ids": (f.twin_id,), "connector_id": w.k1, "tier": ParseTier.LIGHT, "priority": "bulk",
        "trigger": "embed", "text_digest": "t", "blocks_digest": "b", "text_chars": 10, "has_tables": False,
        "has_images": False,
    })
    return StageState.from_job(job, ProgressStatus.COMPLETED, get_epoch_timestamp_in_ms()).model_copy(
        update={"attempt": 1, "output": output, "followers_due": True}
    )


async def test_copies_get_classification_and_mentions_after(world: _World) -> None:
    await _attach_and_promote(world)
    states = GraphStageStateStore(world.graph)
    io = _RecordingIO()
    enrichment = FollowerEnrichment(world.graph, states, lambda _job: io, logger=logger)  # type: ignore[arg-type]
    outputs = {}
    for f in world.copies():
        outputs[f.vrid] = {
            "classify": '{"summary": "%s", "resolutionSnapshot": {"entries": []}}' % f.vrid,
            "entities": '{"mentions": [], "mentionSnapshot": {"targets": ["%s"]}}' % f.vrid,
        }
        for stage in ("classify", "entities"):
            assert await states.create_if_absent(_state(world, f, stage, outputs[f.vrid][stage])), (f.vrid, stage)
    # The stages end: every copy still owes, and the follower settles each one from the revision's state.
    for f in world.copies():
        for stage in ("classify", "entities"):
            rows = await world.graph.owed_copies_for_revision(world.org_id, f.vrid, f.rev, stage, "", 64)
            assert [r.get("id") or r.get("_key") for r in rows] == [f.copy_id], (f.vrid, stage)
            state = await states.get(f"{f.vrid}:{f.rev}:{stage}")
            with for_org(world.org_id, job="dup-follower"):  # the follower job binds its org; the owed-copy writes are org-scoped
                await enrichment.settle_or_defer(rows[0], stage, RevisionState(state=state, recorded=True))
    for f in world.copies():
        copy = await world.graph.get_document(f.copy_id, CollectionNames.RECORDS.value)
        assert copy["extractionStatus"] == COMPLETED, f.vrid
        for marker in (CLASSIFY_OWED_FIELD, CLASSIFY_OWED_DUE_AT_FIELD, ENTITIES_OWED_FIELD, ENTITIES_OWED_DUE_AT_FIELD):
            assert copy.get(marker) is None, (f.vrid, marker)  # absent, never false
        assert io.classified[f.copy_id] == outputs[f.vrid]["classify"], "the copy got its twin's taxonomy output"
        assert io.mentions[f.copy_id] == {"targets": [f.vrid]}, "and its twin's mentions"
    assert len(io.classified) == ATTACHED + PROMOTED


async def test_copies_get_the_twins_taxonomy_and_mentions_through_the_real_writers(world: _World) -> None:
    """the follower's per-copy writers are the real ones (``GraphFollowerIO`` over ``GraphClassifyIO`` and
    ``GraphEntitiesIO``, the real graph transformer and named-entity writer), and the edges are read back by key from the store:
    each copy ends with the same taxonomy links and the same named-entity node as its twin, and nothing else."""
    from app.events.processor import convert_record_dict_to_record
    from app.models.blocks import SemanticMetadata
    from app.modules.named_entities.domain.models import (
        EntityKind,
        Mention,
        NamedEntity,
    )
    from app.modules.named_entities.graph_writer import (
        NamedEntityGraphWriter,
        mention_snapshot,
    )
    from app.modules.named_entities.keys import named_entity_key
    from app.modules.named_entities.resolution import ResolvedEntity
    from app.modules.pipeline.followers_io import GraphFollowerIO
    from app.modules.pipeline.leases import RecordLeases
    from app.modules.pipeline.policy import DEFAULT_POLICY
    from app.modules.pipeline.stage import Deadline
    from app.modules.pipeline.stages.classify_io import GraphClassifyIO
    from app.modules.pipeline.stages.entities_io import GraphEntitiesIO
    from app.modules.transformers.graphdb import GraphDBTransformer
    from app.modules.transformers.sink_orchestrator import SinkOrchestrator

    g = world.graph
    await _attach_and_promote(world)
    transformer = GraphDBTransformer(g, logger)
    sink = SinkOrchestrator(graphdb=transformer, blob_storage=AsyncMock(), vector_store=AsyncMock(), graph_provider=g,
                            logger=MagicMock(), config_service=MagicMock())
    sink.sync_entities_for_duplicate = AsyncMock(return_value=True)  # type: ignore[method-assign]
    writer = NamedEntityGraphWriter(g, transformer.graph_data_store, logger)

    def io_for(job: StageJob) -> object:
        common = {"policy": DEFAULT_POLICY, "graph": g, "blob_storage": AsyncMock(), "sink": sink,
                  "config_service": MagicMock(), "record_from_document": convert_record_dict_to_record,
                  "record_leases": RecordLeases()}
        if job.stage == "classify":
            return GraphClassifyIO(job, Deadline(60), classifier=AsyncMock(), **common)  # type: ignore[arg-type]
        return GraphEntitiesIO(job, Deadline(60), **common)  # type: ignore[arg-type]

    states = GraphStageStateStore(g)
    enrichment = FollowerEnrichment(g, states, lambda job: GraphFollowerIO(io_for, g), logger=logger)  # type: ignore[arg-type]
    now = get_epoch_timestamp_in_ms()
    expected: dict[str, tuple[list[tuple[str, str]], list[str]]] = {}
    with for_org(world.org_id, job="dup-real-writers"):
        for f in world.copies():
            metadata = SemanticMetadata(categories=[f"Cat {f.vrid}"], topics=[f"Topic {f.vrid}"], languages=["English"], departments=[])
            await transformer.write_taxonomy(f.twin_id, metadata)
            entity = NamedEntity(kind=EntityKind.ORGANIZATION, display_name=f"Org {f.vrid}", norm_key=f"org {f.vrid}",
                                 mentions=[Mention(block_index=0, char_start=0, char_end=3, surface="Org", extractor="value")])
            key = named_entity_key(world.org_id, entity.kind.value, entity.norm_key)
            resolved = ResolvedEntity(entity=entity, graph_key=key)
            await writer.write(world.org_id, f.twin_id, [resolved])
            snapshot = mention_snapshot(world.org_id, [resolved], now)
            twin_links = await g.get_record_taxonomy_links([f.twin_id], include_departments=True)
            twin_entities = await g.get_named_entities_for_record(f.twin_id)
            assert twin_links and twin_entities, "the twin has what the copies must end with"
            expected[f.copy_id] = (sorted((r["collection"], r["name"]) for r in twin_links), sorted(e.get("name") or e.get("displayName") for e in twin_entities))
            outputs = {
                "classify": metadata.model_dump_json()[:-1] + ', "resolutionSnapshot": {"entries": []}}',
                "entities": '{"mentionSnapshot": %s}' % json.dumps(snapshot),
            }
            for stage in ("classify", "entities"):
                assert await states.create_if_absent(_state(world, f, stage, outputs[stage])), (f.vrid, stage)
            for stage in ("classify", "entities"):
                rows = await g.owed_copies_for_revision(world.org_id, f.vrid, f.rev, stage, "", 64)
                state = await states.get(f"{f.vrid}:{f.rev}:{stage}")
                result = await enrichment.settle_or_defer(rows[0], stage, RevisionState(state=state, recorded=True))
                assert result.value == "settled", (f.vrid, stage, result)
        for f in world.copies():
            links = await g.get_record_taxonomy_links([f.copy_id], include_departments=True)
            entities = await g.get_named_entities_for_record(f.copy_id)
            assert sorted((r["collection"], r["name"]) for r in links) == expected[f.copy_id][0], f.vrid
            assert sorted(e.get("name") or e.get("displayName") for e in entities) == expected[f.copy_id][1], f.vrid
            copy = await g.get_document(f.copy_id, CollectionNames.RECORDS.value)
            assert copy["extractionStatus"] == COMPLETED
            assert all(copy.get(m) is None for m in (CLASSIFY_OWED_FIELD, ENTITIES_OWED_FIELD))


async def test_a_snapshot_naming_a_taxonomy_node_that_was_removed_gets_the_node_back_with_the_copys_link(world: _World) -> None:
    """The kept resolution names canonical nodes by key. A node deleted since (a connector's deletion removes a category no record refers to)
    is written again under the same key by the settle, and the copy ends linked to it: the settle never reports success with the link missing."""
    from app.events.processor import convert_record_dict_to_record
    from app.models.blocks import SemanticMetadata
    from app.modules.entity_resolution.models import KINDS_BY_COLLECTION
    from app.modules.pipeline.followers_io import GraphFollowerIO
    from app.modules.pipeline.leases import RecordLeases
    from app.modules.pipeline.policy import DEFAULT_POLICY
    from app.modules.pipeline.stage import Deadline
    from app.modules.pipeline.stages.classify_io import GraphClassifyIO
    from app.modules.pipeline.stages.entities_io import GraphEntitiesIO
    from app.modules.transformers.graphdb import GraphDBTransformer
    from app.modules.transformers.sink_orchestrator import SinkOrchestrator

    g = world.graph
    await _attach_and_promote(world)
    transformer = GraphDBTransformer(g, logger)
    sink = SinkOrchestrator(graphdb=transformer, blob_storage=AsyncMock(), vector_store=AsyncMock(), graph_provider=g,
                            logger=MagicMock(), config_service=MagicMock())
    sink.sync_entities_for_duplicate = AsyncMock(return_value=True)  # type: ignore[method-assign]

    def io_for(job: StageJob) -> object:
        common = {"policy": DEFAULT_POLICY, "graph": g, "blob_storage": AsyncMock(), "sink": sink,
                  "config_service": MagicMock(), "record_from_document": convert_record_dict_to_record,
                  "record_leases": RecordLeases()}
        if job.stage == "classify":
            return GraphClassifyIO(job, Deadline(60), classifier=AsyncMock(), **common)  # type: ignore[arg-type]
        return GraphEntitiesIO(job, Deadline(60), **common)  # type: ignore[arg-type]

    states = GraphStageStateStore(g)
    enrichment = FollowerEnrichment(g, states, lambda job: GraphFollowerIO(io_for, g), logger=logger)  # type: ignore[arg-type]
    f = world.copies()[0]
    metadata = SemanticMetadata(categories=[f"Cat {f.vrid}"], topics=[], languages=[], departments=[])
    with for_org(world.org_id, job="dup-removed-node"):
        await transformer.write_taxonomy(f.twin_id, metadata)
        (link,) = [r for r in await g.get_record_taxonomy_links([f.twin_id], include_departments=True) if r["collection"] == CollectionNames.CATEGORIES.value]
        key, collection = link["entityId"], link["collection"]
        entry = {"slot": KINDS_BY_COLLECTION[collection].slot, "collection": collection, "key": key, "name": link["name"],
                 "normalized": str(link["name"]).lower(), "extractedNames": [link["name"]]}
        assert await g.delete_nodes([key], collection), "the category is removed after the snapshot was kept"
        assert await g.get_document(key, collection) is None
        output = metadata.model_dump_json()[:-1] + ', "resolutionSnapshot": %s}' % json.dumps({"mode": "apply", "entries": [entry]})
        assert await states.create_if_absent(_state(world, f, "classify", output))
        rows = await g.owed_copies_for_revision(world.org_id, f.vrid, f.rev, "classify", "", 64)
        state = await states.get(f"{f.vrid}:{f.rev}:classify")
        result = await enrichment.settle_or_defer(rows[0], "classify", RevisionState(state=state, recorded=True))

        assert result.value == "settled"
        restored = await g.get_document(key, collection)
        assert restored is not None, "the node is written again under the same key"
        links = await g.get_record_taxonomy_links([f.copy_id], include_departments=True)
        assert [(r["collection"], r["entityId"]) for r in links] == [(collection, key)], "and the copy is linked to it"


# ---- on real stores: the real attach, promotion and worker hook, with a random mode -------------------------


def _hook_seeds() -> list[int]:
    """Fixed seeds on every run; ``DUP_E2E_SEED`` adds a fresh one (nightly), ``DUP_E2E_FULL=1`` runs 12."""
    seeds = [11, 4242]
    if os.environ.get("DUP_E2E_FULL") == "1":
        seeds += list(range(100, 110))
    if os.environ.get("DUP_E2E_SEED"):
        seeds.append(int(os.environ["DUP_E2E_SEED"]))
    return seeds


class _LossyBroker:
    """Accepts the follower job like the producer and loses each message with probability ``loss`` (the broker drops an
    accepted message); what survives is delivered in a random order."""

    def __init__(self, rng: random.Random, loss: float) -> None:
        self.rng, self.loss, self.queue, self.sent, self.lost = rng, loss, [], 0, 0

    async def send_event(self, topic: str, event_type: str, payload: dict[str, Any], key: str | None = None) -> bool:
        self.sent += 1
        if self.rng.random() < self.loss:
            self.lost += 1
        else:
            self.queue.append(payload)
        return True


@pytest.mark.parametrize("seed", _hook_seeds())
async def test_the_real_hook_publisher_handler_and_sweep_settle_every_copy_whatever_the_broker_loses(world: _World, seed: int) -> None:
    """The copies come from the real attach (``_check_duplicate_by_md5``) and promotion (``QueuedCopies.release``). Each
    revision's stage states then end through the real worker hook (``StageJobHandler._settle`` writes ``followersDue`` in the
    terminal CAS and publishes the follower job); the broker loses some of those messages and delivers the rest in a random
    order to the real ``FollowerJobHandler``; the real ``FollowerSweep`` then runs as the recovery pass does. After that no copy
    owes anything, and each copy was settled by the fenced CAS."""
    from app.modules.pipeline.coordinator import Coordinator
    from app.modules.pipeline.followers import (
        FollowerJobHandler,
        FollowerPublisher,
        FollowerSweep,
        RepresentativePicker,
    )
    from app.modules.pipeline.policy import DEFAULT_POLICY
    from app.modules.pipeline.registry import StageRegistry
    from app.modules.pipeline.worker import StageJobHandler
    from app.services.messaging.config import StreamMessage

    rng = random.Random(seed)
    g = world.graph
    await _attach_and_promote(world)
    states = GraphStageStateStore(g)
    broker = _LossyBroker(rng, loss=0.5)
    publisher = FollowerPublisher(broker, states, logger=logger)  # type: ignore[arg-type]
    io = _RecordingIO()
    clock = [get_epoch_timestamp_in_ms()]
    enrichment = FollowerEnrichment(g, states, lambda _job: io, logger=logger, clock_ms=lambda: clock[0])  # type: ignore[arg-type]
    registry = StageRegistry()
    coordinator = Coordinator(registry, states, MagicMock(), broker, policy_for=lambda _org: DEFAULT_POLICY, logger=logger)  # type: ignore[arg-type]
    handler = FollowerJobHandler(g, states, enrichment, publisher, coordinator, RepresentativePicker(), logger=logger)
    sweep = FollowerSweep(g, states, enrichment, coordinator, RepresentativePicker(), logger=logger, clock_ms=lambda: clock[0])
    worker = StageJobHandler(registry, states, MagicMock(), coordinator, lambda *_a: MagicMock(), logger=logger, followers=publisher)

    with for_org(world.org_id, job="dup-hook"):
        jobs = []
        for f in world.copies():
            for stage in ("classify", "entities"):
                running = _state(world, f, stage, "").model_copy(update={"status": ProgressStatus.IN_PROGRESS, "followers_due": False, "output": None})
                assert await states.create_if_absent(running), (f.vrid, stage)
                jobs.append((running.to_job(), f, stage))
        rng.shuffle(jobs)
        for job, f, stage in jobs:
            output = '{"summary": "%s", "resolutionSnapshot": {"entries": []}}' % f.vrid if stage == "classify" else '{"mentionSnapshot": {"nodes": [], "values": []}}'
            assert await worker._settle(job, ProgressStatus.COMPLETED, attempt=1, output=output), (f.vrid, stage)
        assert broker.sent == len(jobs), "the hook published one follower job per terminal state"
        rng.shuffle(broker.queue)
        while broker.queue:
            payload = broker.queue.pop(0)
            _ = [event async for event in handler(StreamMessage(eventType="followerJob", payload=payload))]
        for _pass in range(3):  # the recovery pass: the copy sweep reads each owing copy once, at its due time
            clock[0] += DUPLICATE_RECONCILE_GRACE_MS + 1
            _ = await sweep.run_org(world.org_id)
    for f in world.copies():
        copy = await g.get_document(f.copy_id, CollectionNames.RECORDS.value)
        assert copy["extractionStatus"] == COMPLETED, (seed, f.vrid, broker.lost, "lost", broker.sent)
        for marker in (CLASSIFY_OWED_FIELD, CLASSIFY_OWED_DUE_AT_FIELD, ENTITIES_OWED_FIELD, ENTITIES_OWED_DUE_AT_FIELD):
            assert copy.get(marker) is None, (seed, f.vrid, marker)
    assert len(io.classified) == ATTACHED + PROMOTED and len(io.mentions) == ATTACHED + PROMOTED
