"""A small world for the release of an abandoned virtual record: an in-memory graph, vector store and blob storage that record the
order of their calls, and a real ``IndexingPipeline`` and ``StoredContentCleanup`` over them."""
from __future__ import annotations

import logging
from typing import Any
from unittest.mock import MagicMock

from app.config.constants.arangodb import CollectionNames
from app.modules.indexing.run import IndexingPipeline
from app.modules.indexing.stored_content_cleanup import StoredContentCleanup
from app.services.graph_db.common.record_visibility import RecordVisibility

MAPPING = CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value
RECORDS = CollectionNames.RECORDS.value


class FakeGraph:
    """Just what the release reads and writes. ``records`` maps a record key to its document."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.rows: dict[str, dict[str, Any]] = {}
        self.records: dict[str, dict[str, Any]] = {}
        self.delete_raises: Exception | None = None
        self.delete_returns = True
        self.row_deletes: list[list[str]] = []
        self.tombstones: list[tuple[str, dict[str, Any]]] = []
        self.after_tombstone: Any = None  # an awaitable factory run once the tombstone is written

    async def get_document(self, key: str, collection: str, transaction: str | None = None, *, raise_on_error: bool = False) -> dict | None:
        if collection == RECORDS:
            doc = self.records.get(key)
            return {"_key": key, **doc} if doc else None
        assert collection == MAPPING
        row = self.rows.get(key)
        return dict(row) if row else None

    async def update_node(self, key: str, collection: str, fields: dict, transaction: Any = None) -> bool:  # noqa: ANN401
        table = self.rows if collection == MAPPING else self.records
        table.setdefault(key, {}).update(fields)
        return True

    async def update_node_fields_if_match(
        self, key: str, collection: str, updates: dict, expected: dict, transaction: Any = None, **_: Any  # noqa: ANN401
    ) -> bool:
        table = self.rows if collection == MAPPING else self.records
        row = table.get(key)
        if row is None or any(row.get(k) != v for k, v in expected.items()):
            return False
        row.update(updates)
        return True

    async def get_records_by_virtual_record_id(
        self, virtual_record_id: str, accessible_record_ids: Any = None, transaction: Any = None, *,  # noqa: ANN401
        raise_on_error: bool = False, visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> list[str]:
        out = []
        for key, doc in self.records.items():
            if doc.get("virtualRecordId") != virtual_record_id:
                continue
            if doc.get("isDeleted") and visibility != RecordVisibility.ALL:
                continue
            out.append(key)
        return out

    async def get_nodes_by_field_in(self, collection: str, field: str, values: list[str], return_fields: Any = None, transaction: Any = None, *, raise_on_error: bool = False) -> list[dict]:  # noqa: ANN401
        return [{"id": k, "orgId": self.records[k].get("orgId")} for k in values if k in self.records]

    async def create_node_if_absent(self, key: str, collection: str, node: dict, transaction: Any = None) -> bool:  # noqa: ANN401
        assert collection == MAPPING
        self.events.append("tombstone")
        if key in self.rows:
            return False
        self.rows[key] = dict(node)
        self.tombstones.append((key, dict(node)))
        if self.after_tombstone is not None:
            await self.after_tombstone()
        return True

    async def batch_upsert_nodes(self, nodes: list[dict], collection: str, transaction: Any = None) -> bool:  # noqa: ANN401
        table = self.records if collection == RECORDS else self.rows
        for node in nodes:
            table[node["id"]] = {k: v for k, v in node.items() if k != "id"} if collection == RECORDS else dict(node)
        return True

    async def remove_nodes_by_field(self, collection: str, field_name: str, *, field_value: Any, transaction: Any = None) -> int:  # noqa: ANN401
        from app.services.graph_db.interface.graph_db_provider import refuse_key_field

        refuse_key_field(field_name)
        gone = [k for k, row in self.rows.items() if row.get(field_name) == field_value]
        for key in gone:
            del self.rows[key]
        return len(gone)

    async def delete_nodes(self, keys: list[str], collection: str, transaction: Any = None) -> bool:  # noqa: ANN401
        if collection == RECORDS:
            for key in keys:
                self.records.pop(key, None)
            return True
        assert collection == MAPPING
        self.events.append("mapping")
        if self.delete_raises is not None:
            raise self.delete_raises
        self.row_deletes.append(list(keys))
        if self.delete_returns:
            for key in keys:
                self.rows.pop(key, None)
        return self.delete_returns

    async def stage_states_delete_for_virtual_records(self, ids: list[str]) -> None:
        self.events.append("stage_states")

    async def stage_state_org_for_virtual_record(self, vrid: str) -> str | None:
        return None


class FakeVectors:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.deletes = 0
        # The orgs with points of the copy, for a legacy copy shared by orgs. Empty: only the caller's org.
        self.point_orgs: set[str] = set()

    def get_capabilities(self) -> Any:  # noqa: ANN401
        return MagicMock()

    async def filter_collection(self, must: dict | None = None, must_not: dict | None = None) -> dict:
        return {"must": must, "must_not": must_not}

    async def delete_points(self, collection_name: str, filter: dict) -> None:  # noqa: A002
        self.events.append("points")
        self.deletes += 1
        self.point_orgs.discard((filter.get("must") or {}).get("orgId"))

    async def other_orgs_hold_virtual_record(self, vrid: str, org_id: str) -> bool:
        return bool(self.point_orgs - {org_id})


class FakeLocator:
    async def all_collections(self, *, fresh: bool = False, strict: bool = False) -> list[str]:
        return ["coll"]


class FakeBlobs:
    """Storage that records each purge. ``fail`` lists the calls (1-based) that raise."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.purges: list[tuple[str, str]] = []
        self.fail: set[int] = set()

    async def purge_virtual_record_documents(self, org_id: str, vrid: str) -> int:
        self.events.append("blobs")
        self.purges.append((org_id, vrid))
        if len(self.purges) in self.fail:
            raise ConnectionError("storage unavailable")
        return 2


class World:
    def __init__(self, graph: Any = None) -> None:  # noqa: ANN401
        self.events: list[str] = []
        self.graph = graph if graph is not None else FakeGraph(self.events)
        self.vectors = FakeVectors(self.events)
        self.blobs = FakeBlobs(self.events)
        self.logger = logging.getLogger("vrid-release-world")
        self.cleanup = StoredContentCleanup(self.logger, self.graph, self.blobs)  # type: ignore[arg-type]
        pipeline = object.__new__(IndexingPipeline)
        pipeline.logger = self.logger
        pipeline.graph_provider = self.graph
        pipeline.vector_db_service = self.vectors
        pipeline.collection_locator = FakeLocator()
        pipeline.stored_content = self.cleanup
        self.pipeline = pipeline

    def hold(self, vrid: str, *, org: str = "org-1", key: str = "rec-1", trashed: bool = False) -> None:
        self.graph.records[key] = {"orgId": org, "virtualRecordId": vrid, "isDeleted": trashed}
