"""A twin, its duplicate and the shared virtual record's points, stored content and mapping row, for races between a duplicate
attaching to the virtual record and a delete letting go of it.

The graph is a dict; the points live in the in-memory vector store; the delete side is the real ``IndexingPipeline`` and the
attach side the real ``EventProcessor._reuse_finished_duplicate``. Only what neither race is about is stubbed: the parser check,
edge copies, entity sync, and the membership rewrite (which keeps the points of a virtual record that still has holders).

``Gates`` pause one side at a named point, so a test can run the other side into exactly the window between its read and its write.
"""
from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

from app.config.constants.arangodb import CollectionNames
from app.events.dedup import DuplicateMatch
from app.events.events import EventProcessor
from app.modules.indexing import run as run_mod
from app.modules.indexing import vrid_guard
from app.modules.indexing.run import IndexingPipeline
from app.modules.pipeline import leases as leases_mod
from app.modules.pipeline.leases import RecordLeases
from app.modules.transformers.vectorstore import VectorStore
from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    is_live_record,
)
from app.services.vector_db.models import CollectionConfig, VectorPoint
from tests.support.lease_fakes import OwnedLeases
from tests.support.vector_db import make_collection_registry

if TYPE_CHECKING:
    from tests.support.in_memory_vector_db import InMemoryVectorDBService

ORG = "org-1"
V = "vr-shared"
OWN = "vr-own"
COLL = "records"
TWIN, DUP = "twin", "dup"
CONN_X, CONN_Y = "conn-x", "conn-y"


class Gates:
    """Named pause points. ``arm`` one, and the first task to reach it waits there until the test lets it go."""

    def __init__(self) -> None:
        self._armed: dict[str, tuple[asyncio.Event, asyncio.Event]] = {}

    def arm(self, name: str) -> tuple[asyncio.Event, asyncio.Event]:
        pair = (asyncio.Event(), asyncio.Event())
        self._armed[name] = pair
        return pair

    async def at(self, name: str) -> None:
        pair = self._armed.pop(name, None)
        if pair is not None:
            pair[0].set()
            await pair[1].wait()


class Graph:
    """The records, apps and mapping rows the two sides read and write, as the providers answer for them."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.records: dict[str, dict[str, Any]] = {}
        self.apps: dict[str, dict[str, Any]] = {
            CONN_X: {"_key": CONN_X, "status": "ACTIVE"},
            CONN_Y: {"_key": CONN_Y, "status": "ACTIVE"},
        }
        self.mapping: set[str] = set()

    async def accepts_owed_copy_fields(self) -> bool:
        return True

    async def get_document(self, key: str, collection: str, *_a: object, **_k: object) -> dict[str, Any] | None:
        if collection == CollectionNames.RECORDS.value:
            return dict(self.records[key]) if key in self.records else None
        if collection == CollectionNames.APPS.value:
            await self.world.gates.at("apps.read")
            return dict(self.apps[key]) if key in self.apps else None
        if collection == CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value:
            return {"_key": key, "orgId": ORG} if key in self.mapping else None
        return None

    def holders(self, vrid: str, visibility: RecordVisibility = RecordVisibility.LIVE) -> list[str]:
        return [
            key for key, record in self.records.items()
            if record.get("virtualRecordId") == vrid and (visibility == RecordVisibility.ALL or is_live_record(record))
        ]

    async def get_records_by_virtual_record_id(
        self, vrid: str, *_a: object, visibility: RecordVisibility = RecordVisibility.LIVE, **_k: object
    ) -> list[str]:
        keys = self.holders(vrid, visibility)
        await self.world.gates.at(f"holders.read.{self.world.holder_reads}")
        self.world.holder_reads += 1
        return keys

    async def get_nodes_by_field_in(
        self, collection: str, field: str, values: list[Any], *_a: object, return_fields: list[str] | None = None,
        **_k: object,
    ) -> list[dict[str, Any]]:
        """The owner read of the holders (``own_record_keys``): every record here is the world's one org's."""
        if collection != CollectionNames.RECORDS.value:
            return []
        rows = [{"id": key, "orgId": ORG, **record} for key, record in self.records.items()]
        rows = [r for r in rows if r.get(field) in set(values)]
        return [{f: r.get(f) for f in return_fields} for r in rows] if return_fields else rows

    async def update_node(self, key: str, collection: str, fields: dict[str, Any], *_a: object, **_k: object) -> bool:
        table = self.apps if collection == CollectionNames.APPS.value else self.records
        if key not in table:
            return False
        table[key].update(fields)
        return True

    # What the scope fence writes on an app document when a record leaves a virtual record others still stand for.
    async def update_node_fields_if_match(self, key: str, collection: str, updates: dict[str, Any], expected: dict[str, Any],
                                          *_a: object, **_k: object) -> bool:
        table = self.apps if collection == CollectionNames.APPS.value else self.records
        doc = table.get(key)
        if doc is None or any(doc.get(f) != v for f, v in expected.items()):
            return False
        doc.update(updates)
        return True

    async def increment_node_field(self, key: str, collection: str, field: str, *_a: object, **_k: object) -> int | None:
        doc = (self.apps if collection == CollectionNames.APPS.value else self.records).get(key)
        if doc is None:
            return None
        doc[field] = int(doc.get(field) or 0) + 1
        return doc[field]

    async def store_time(self) -> float:
        return time.time()

    async def delete_nodes(self, keys: list[str], collection: str, *_a: object, **_k: object) -> bool:
        if collection == CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value:
            self.mapping.difference_update(keys)
        return True

    async def stage_states_delete_for_virtual_records(self, _ids: list[str]) -> None:
        return None

    async def find_next_queued_duplicate(self, record_id: str, *, raise_on_error: bool = False) -> dict[str, Any] | None:
        ref = self.records.get(record_id, {})
        if not ref.get("orgId"):
            return None
        return next((r for k, r in self.records.items() if k != record_id and r.get("indexingStatus") == "QUEUED"
                     and (r.get("md5Checksum"), r.get("orgId")) == (ref.get("md5Checksum"), ref["orgId"])), None)

    async def update_queued_duplicates_status(
        self, record_id: str, status: str, vrid: str | None, *, entities_owed: bool = False, promoted_ids: list[str] | None = None,
        run_md5: str | None,
    ) -> int:
        """Promotes the reference's QUEUED copies, but only for a live reference (as every provider now reads it)."""
        ref = self.records.get(record_id)
        if not ref or not ref.get("orgId") or not is_live_record(ref) or run_md5 is None or ref.get("md5Checksum") != run_md5:
            return 0
        promoted = 0
        for key, record in self.records.items():
            if record.get("indexingStatus") == "QUEUED" and (record.get("md5Checksum"), record.get("orgId")) == (ref.get("md5Checksum"), ref["orgId"]):
                record.update({"indexingStatus": status, "virtualRecordId": vrid})
                promoted += 1
                if promoted_ids is not None:
                    promoted_ids.append(key)
        return promoted


class StoredContent:
    """``StoredContentCleanup.release_virtual_records``: re-reads the holders (all visibility), then purges the envelope and
    drops the mapping row of each virtual record nobody holds."""

    def __init__(self, world: World) -> None:
        self.world = world

    async def release_virtual_records(self, vrids: list[str], org_id: str | None = None) -> list[str]:
        graph = self.world.graph
        free = [v for v in vrids if not graph.holders(v, RecordVisibility.ALL)]
        await self.world.gates.at("release.checked")
        for vrid in free:
            self.world.envelope.discard(vrid)
            graph.mapping.discard(vrid)
        return []


class World:
    def __init__(self, db: InMemoryVectorDBService) -> None:
        self.db = db
        self.gates = Gates()
        self.holder_reads = 0
        self.graph = Graph(self)
        self.envelope: set[str] = set()
        self.pipeline = self._pipeline()
        self.ep = self._event_processor()

    # ---- seeding --------------------------------------------------------

    async def seed(self, *, points: int = 3) -> None:
        """Twin T (connector X) indexed under V; duplicate D (connector Y) arriving with the same bytes under its own id."""
        await self.db.create_collection(COLL, CollectionConfig(embedding_size=2))
        self.graph.records[TWIN] = {
            "_key": TWIN, "orgId": ORG, "connectorId": CONN_X, "virtualRecordId": V, "md5Checksum": "m",
            "indexingStatus": "COMPLETED", "extractionStatus": "COMPLETED", "hasIndexedCopy": True,
            "summaryDocumentId": "sum", "recordType": "FILE", "contentRev": "rev-1",
        }
        self.graph.records[DUP] = {
            "_key": DUP, "orgId": ORG, "connectorId": CONN_Y, "virtualRecordId": OWN, "md5Checksum": "m",
            "indexingStatus": "IN_PROGRESS", "recordType": "FILE",
        }
        await self.db.upsert_points(COLL, [
            VectorPoint(
                id=f"p{i}", dense_vector=[1.0, 0.0],
                payload={"metadata": {"orgId": ORG, "virtualRecordId": V}, "connectorIds": [CONN_X], "recordGroupIds": []},
            )
            for i in range(points)
        ])
        self.envelope.add(V)
        self.graph.mapping.add(V)

    async def add_virtual_record(self, vrid: str, *, points: int = 2) -> None:
        """Another virtual record of the org that no record holds any more: points, stored content and a mapping row."""
        await self.db.upsert_points(COLL, [
            VectorPoint(
                id=f"{vrid}-p{i}", dense_vector=[0.0, 1.0],
                payload={"metadata": {"orgId": ORG, "virtualRecordId": vrid}, "connectorIds": [CONN_X], "recordGroupIds": []},
            )
            for i in range(points)
        ])
        self.envelope.add(vrid)
        self.graph.mapping.add(vrid)

    # ---- observations ---------------------------------------------------

    def points_of(self, vrid: str | None) -> list[VectorPoint]:
        return [p for p in self.db.collections.get(COLL, {}).values() if p.payload["metadata"]["virtualRecordId"] == vrid]

    def stranded(self) -> list[str]:
        """Live COMPLETED records whose virtual record lost its points or its stored content: listed, never found."""
        return [
            key for key, record in self.graph.records.items()
            if is_live_record(record) and record.get("indexingStatus") == "COMPLETED"
            and (not self.points_of(record.get("virtualRecordId")) or record.get("virtualRecordId") not in self.envelope)
        ]

    def dup(self) -> dict[str, Any]:
        return self.graph.records[DUP]

    # ---- the two sides --------------------------------------------------

    def _pipeline(self) -> IndexingPipeline:
        pipeline = IndexingPipeline(
            logger=logging.getLogger("race.delete"),
            config_service=AsyncMock(),
            graph_provider=self.graph,
            collection_registry=make_collection_registry(COLL),
            vector_db_service=self.db,
        )
        pipeline.stored_content = StoredContent(self)
        real_delete = self.db.delete_points

        async def delete_points(collection_name: str, filter: Any, refresh: bool = False) -> None:  # noqa: A002, ANN401
            await self.gates.at("points.delete")
            await real_delete(collection_name=collection_name, filter=filter, refresh=refresh)

        self.db.delete_points = delete_points  # type: ignore[method-assign]
        return pipeline

    async def rewrite_or_delete(self, _vdb: object, _locator: object, graph: Graph, vrid: str, _logger: object, **_k: object) -> str:
        """The membership rewrite as far as these races go: a virtual record with holders keeps its points."""
        return "rewritten" if graph.holders(vrid) else "skipped"

    def _event_processor(self) -> EventProcessor:
        processor = MagicMock()

        async def head(vrid: str, org_id: str, *, head_only: bool) -> dict[str, Any] | None:
            assert (org_id, head_only) == (ORG, True)
            return {"md5_hash": "m"} if vrid in self.envelope else None  # every record of the world has these bytes

        processor.sink_orchestrator.blob_storage.get_record_from_storage = head
        processor.indexing_pipeline = SimpleNamespace(vector_db_service=self.db)
        ep = EventProcessor(logging.getLogger("race.dedup"), processor, self.graph, MagicMock())
        ep._twin_shares_parser = AsyncMock(return_value=True)
        ep._resolve_write_collection = MagicMock(return_value=COLL)
        ep._resolves_to_same_collection = MagicMock(return_value=True)
        ep._copy_twin_edges = AsyncMock()
        ep._clear_pending = AsyncMock()
        ep._sync_entities_for_attached_copy = AsyncMock()
        ep._vrid_has_stored_content = AsyncMock(side_effect=lambda _org, vrid: vrid in self.envelope)

        async def mark_record_status(doc: dict[str, Any], status: Any, **_k: object) -> None:  # noqa: ANN401
            self.graph.records[doc["_key"]]["indexingStatus"] = getattr(status, "value", status)

        async def update_record_fields(doc: dict[str, Any], fields: dict[str, Any], **_k: object) -> bool:
            ok = await self.graph.update_node(doc["_key"], CollectionNames.RECORDS.value, fields)
            doc.update(fields)
            if ok and "virtualRecordId" in fields and "indexingStatus" not in fields:
                await self.gates.at("dedup.vrid_written")
            return ok

        async def sync_vector_membership(vrid: str) -> None:
            """Adds the holders' connectors to the points the virtual record still has; never creates one."""
            connectors = sorted({str(self.graph.records[k].get("connectorId")) for k in self.graph.holders(vrid)})
            for point in self.points_of(vrid):
                point.payload["connectorIds"] = connectors
            await asyncio.sleep(0)

        real_reread = ep._reread_twin

        async def reread_twin(match: DuplicateMatch, doc: dict[str, Any]) -> dict[str, Any] | None:
            twin = await real_reread(match, doc)
            await self.gates.at("dedup.reread")
            return twin

        ep.mark_record_status = mark_record_status
        ep.update_record_fields = update_record_fields
        ep.sync_vector_membership = sync_vector_membership
        ep._reread_twin = reread_twin
        return ep

    def selected_twin(self) -> dict[str, Any]:
        """The twin as the dedup's selection read it (before any delete of it)."""
        return dict(self.graph.records[TWIN])

    async def attach(self, selected: dict[str, Any] | None = None) -> Any:  # noqa: ANN401
        """The duplicate's dedup decision against the twin as it was selected (live, COMPLETED, holding V)."""
        twin = selected if selected is not None else self.selected_twin()
        return await self.ep._reuse_finished_duplicate(
            dict(self.dup()), DuplicateMatch(record=twin, same_collection=True, is_processed=True)
        )

    async def delete_twin(self, *, keep_mapping: bool = False) -> dict[str, Any]:
        """The indexing side of the twin's ``deleteRecord`` (or ``softDeleteRecords``)."""
        return await self.pipeline.bulk_delete_embeddings([V], org_id=ORG, keep_mapping=keep_mapping)


def bind_leases(monkeypatch: Any, mode: str) -> OwnedLeases | None:  # noqa: ANN401
    """``distributed``: the lease the indexing processes share, through a fake store. ``local``: no lease manager bound."""
    env = SimpleNamespace(concurrency_lease_seconds=30.0, record_lease_wait_seconds=5.0)
    monkeypatch.setattr(leases_mod, "messaging_env", env)
    monkeypatch.setattr(vrid_guard, "messaging_env", env)
    monkeypatch.setattr(run_mod, "messaging_env", env)
    monkeypatch.setattr(leases_mod, "_POLL_S", 0.01)
    monkeypatch.setattr(run_mod, "EMPTY_CONFIRM_DELAY_SECONDS", 0)
    if mode == "local":
        monkeypatch.setattr(VectorStore, "vrid_leases", None)
        return None
    fake = OwnedLeases()
    leases = RecordLeases()
    leases.bind(fake)
    monkeypatch.setattr(VectorStore, "vrid_leases", leases)
    return fake
