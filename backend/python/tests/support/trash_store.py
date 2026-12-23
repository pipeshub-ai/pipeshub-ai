"""An in-memory store that keeps trashed rows, under the real ``DataSourceEntitiesProcessor``.

The connector suites' own fakes delete a record for good, so a sync that leaves a restored item in the trash looks right
to them. Here a delete marks the stored row and keeps its edges, an upsert never clears that mark, and only
``restore_records`` does, as every graph store behaves with the trash on. Everything between a connector and those calls
is the real processor, so its own rules decide what comes back and with whose grants.

    trash = TrashWorld()
    connector = SomeConnector(logger, trash.processor, trash.provider, ...)
    ...
    assert trash.where("file-1") == LIVE        # or TRASH, or None when it is not stored
    assert trash.readers("file-1") == {"bob@example.com"}
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

from app.config.constants.arangodb import (
    CollectionNames,
    DeleteSource,
    ProgressStatus,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.models.entities import AppUserGroup, FileRecord, Record, RecordGroup, User
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    is_live_record,
    matches_visibility,
)
from app.services.graph_db.common.utils import (
    RECORD_UPDATE_DROPPED_FIELDS,
    TRASH_STATE_FIELDS,
    restore_items,
    soft_delete_result,
)
from tests.unit.connectors.sources.test_connector_workflow_integration import (
    MockDataStoreProvider,
    MockNeo4jProvider,
    MockTransactionStore,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

__all__ = ["LIVE", "TRASH", "TrashStore", "TrashWorld"]

LIVE = "live"
TRASH = "trash"
RECORDS = CollectionNames.RECORDS.value
GROUPS = CollectionNames.RECORD_GROUPS.value
USERS = CollectionNames.USERS.value
PERMISSION = CollectionNames.PERMISSION.value


class TrashStore(MockTransactionStore):
    """The workflow suite's transaction store, with a store's trash calls and the reads a sync makes."""

    txn = None
    explicit = True

    @property
    def _records(self) -> dict[str, dict[str, Any]]:
        return self._s.collections.setdefault(RECORDS, {})

    def _doc_to_record(self, doc: dict) -> Record:
        """A plain ``Record`` with every stored field, as the providers' lookups answer."""
        return Record.from_arango_base_record(doc)

    async def batch_upsert_records(self, records: list[Record], *, release_trashed_external_ids: bool = False) -> None:
        for record in records:
            doc = record.to_arango_base_record()
            stored = self._records.get(record.id)
            if stored is not None:
                doc = {**stored, **{k: v for k, v in doc.items() if k not in RECORD_UPDATE_DROPPED_FIELDS}}
            self._s.upsert_node(RECORDS, {k: v for k, v in doc.items() if v is not None})
            if isinstance(record, FileRecord):
                self._s.upsert_node(CollectionNames.FILES.value, record.to_arango_record())

    # --- the trash --------------------------------------------------------------------------------------------

    async def soft_delete_records(
        self, record_ids: list[str], connector_id: str, *, delete_source: str, batch_id: str,
        deleted_by_user_id: str | None = None, follow: tuple[str, ...] = ("PARENT_CHILD", "ATTACHMENT"),
        within_folder_id: str | None = None, include_trashed_roots: bool = False,
    ) -> dict:
        assert within_folder_id is None, "not modelled"
        roots = [
            rid for rid in dict.fromkeys(record_ids)
            if (doc := self._records.get(rid)) and doc["connectorId"] == connector_id
            and (include_trashed_roots or is_live_record(doc))
        ]
        reached = dict.fromkeys(rid for root in roots for rid in self._containment_subtree(root, connector_id, follow))
        marked = [self._records[rid] for rid in reached if is_live_record(self._records[rid])]
        for doc in marked:
            doc.update(isDeleted=True, deletedAtTimestamp=1, deleteSource=delete_source, deleteBatchId=batch_id)
            if deleted_by_user_id:
                doc["deletedByUserId"] = deleted_by_user_id
        return soft_delete_result(record_ids, roots, [
            {"id": d["_key"], "name": d.get("recordName"), "vrid": d.get("virtualRecordId"), "orgId": d.get("orgId")}
            for d in marked
        ], batch_id)

    async def restore_records(
        self, restores: list[dict], batch_id: str | None, *, connector_id: str | None = None,
        require_live_parent: bool = False,
    ) -> list[str]:
        """All or none, and only what is in the trash under this batch."""
        items, reclaims = restore_items(restores, connector_id)
        assert not reclaims and not require_live_parent, "not modelled"
        docs = [self._records.get(item["id"]) for item in items]
        if not all(d is not None and not is_live_record(d) and d.get("deleteBatchId") == batch_id for d in docs):
            return []
        for doc, item in zip(docs, items):
            for name in TRASH_STATE_FIELDS:
                doc.pop(name, None)
            doc.update(isDeleted=False)
            for name, value in item["set"].items():
                if value is None:
                    doc.pop(name, None)
                else:
                    doc[name] = value
        return [item["id"] for item in items]

    # --- reads -------------------------------------------------------------------------------------------------

    async def get_records_by_status(
        self, org_id: str, connector_id: str, status_filters: list[str] | None, limit: int | None = None,
        offset: int = 0, record_group_id: str | None = None, is_placeholder: bool | None = None,
        after_key: str | None = None, exclude_statuses: list[str] | None = None,
        visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> list[Record]:
        found = sorted(
            (d for d in self._records.values()
             if d["connectorId"] == connector_id
             and (not status_filters or d.get("indexingStatus") in status_filters)
             and (not exclude_statuses or d.get("indexingStatus") not in exclude_statuses)
             and (record_group_id is None or d.get("recordGroupId") == record_group_id)
             and (is_placeholder is None or bool(d.get("isPlaceholder")) == is_placeholder)
             and (after_key is None or d["_key"] > after_key) and matches_visibility(d, visibility)),
            key=lambda d: d["_key"],
        )[offset:]
        return [self._doc_to_record(d) for d in (found[:limit] if limit else found)]

    async def get_records_by_record_type(self, connector_id: str, record_type: str) -> list[Record]:
        """Trashed records too, as every provider answers."""
        return [self._doc_to_record(d) for d in self._records.values()
                if d["connectorId"] == connector_id and d["recordType"] == record_type]

    async def get_record_by_external_revision_id(
        self, connector_id: str, external_revision_id: str, *, visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> Record | None:
        return next((self._doc_to_record(d) for d in self._records.values()
                     if d["connectorId"] == connector_id and d.get("externalRevisionId") == external_revision_id
                     and matches_visibility(d, visibility)), None)

    async def get_file_record_by_id(self, record_id: str) -> FileRecord | None:
        doc, file_doc = self._records.get(record_id), self._s.get_node(CollectionNames.FILES.value, record_id)
        return FileRecord.from_arango_record(file_doc, doc) if doc and file_doc else None

    async def get_nodes_by_filters(
        self, collection: str, filters: dict, return_fields: list[str] | None = None, *, raise_on_error: bool = False,
    ) -> list[dict]:
        found = self._s.find_nodes(collection, filters)
        return [{k: d.get(k) for k in return_fields} if return_fields else dict(d) for d in found]

    async def get_record_group_by_external_id(
        self, connector_id: str, external_id: str, *, raise_on_error: bool = False,
    ) -> RecordGroup | None:
        return next((RecordGroup.from_arango_base_record_group(d) for d in self._s.collections.get(GROUPS, {}).values()
                     if d.get("connectorId") == connector_id and d.get("externalGroupId") == external_id), None)

    async def get_users_with_permission_to_node(
        self, node_id: str, node_collection: str, *, raise_on_error: bool = False,
    ) -> list[User]:
        users = [self._s.get_node(USERS, e["_from"].partition("/")[2])
                 for e in self._s.get_edges_to_node(f"{node_collection}/{node_id}", PERMISSION)
                 if e["_from"].startswith(f"{USERS}/")]
        return [User(id=u["_key"], email=u["email"], org_id=u["orgId"], is_active=True) for u in users if u]

    async def get_groups_with_permission_to_node(
        self, node_id: str, node_collection: str, *, raise_on_error: bool = False,
    ) -> list[AppUserGroup]:
        return []

    # --- sync points -------------------------------------------------------------------------------------------

    async def get_sync_point(self, key: str, raise_on_error: bool = False) -> dict[str, Any] | None:
        stored = self._s.sync_points.get(key)
        return dict(stored) if stored is not None else None

    async def update_sync_point(self, key: str, data: dict[str, Any]) -> None:
        self._s.sync_points.setdefault(key, {}).update(data)

    async def delete_sync_point(self, key: str) -> None:
        self._s.sync_points.pop(key, None)


class _Provider(MockDataStoreProvider):
    @asynccontextmanager
    async def transaction(self, explicit: bool | None = None) -> AsyncIterator[TrashStore]:
        yield TrashStore(self._store)


class TrashWorld:
    """The store, the real processor over it, and what a test reads or stages in it."""

    def __init__(self, connector_id: str = "conn-1", org_id: str = "org-1") -> None:
        self.connector_id = connector_id
        self.org_id = org_id
        self.graph = MockNeo4jProvider()
        self.graph.sync_points = {}
        self.provider = _Provider(self.graph)
        config = AsyncMock()
        config.get_config.return_value = None      # no saved setting: the trash is on, as by default
        self.processor = DataSourceEntitiesProcessor(logging.getLogger("trash-world"), self.provider, config)
        self.processor.org_id = org_id
        self.events: list[tuple[str, str]] = []
        self.processor.messaging_producer = AsyncMock()
        self.processor.messaging_producer.send_messages.side_effect = self._published
        self.processor.messaging_producer.send_message.side_effect = self._published_one
        self.processor._publish_record_titles = AsyncMock()      # its own events: test_dsp_record_title_events.py

    async def _published(self, _topic: str, messages: list[tuple[str, dict]]) -> list[bool]:
        self.events += [(key, message["eventType"]) for key, message in messages]
        return [True] * len(messages)

    async def _published_one(self, _topic: str, message: dict, key: str | None = None) -> bool:
        self.events.append((key or "", message["eventType"]))
        return True

    # --- reading it ---------------------------------------------------------------------------------------------

    def row(self, external_id: str) -> dict[str, Any] | None:
        rows = [d for d in self.graph.collections.get(RECORDS, {}).values()
                if d["externalRecordId"] == external_id and d["connectorId"] == self.connector_id]
        assert len(rows) <= 1, f"{external_id} is stored {len(rows)} times"
        return rows[0] if rows else None

    def where(self, external_id: str) -> str | None:
        row = self.row(external_id)
        return None if row is None else LIVE if is_live_record(row) else TRASH

    def readers(self, external_id: str) -> set[str]:
        """Who holds a grant of their own on the record: the person's email, or a group's id at the source."""
        found: set[str] = set()
        for edge in self.graph.get_edges_to_node(f"{RECORDS}/{self.row(external_id)['_key']}", PERMISSION):
            node = self.graph.get_node(*edge["_from"].split("/", 1)) or {}
            found.add(node.get("email") or node.get("externalGroupId") or edge["_from"])
        return found

    def inherits_from(self, external_id: str) -> set[str]:
        """The external ids of the records and record groups the record takes its access from."""
        node = f"{RECORDS}/{self.row(external_id)['_key']}"
        above = [self.graph.get_node(*e["_to"].split("/", 1)) or {}
                 for e in self.graph.get_edges_from_node(node, CollectionNames.INHERIT_PERMISSIONS.value)]
        return {str(n.get("externalRecordId") or n.get("externalGroupId")) for n in above}

    def indexed_again(self, external_id: str) -> bool:
        """Whether the record was sent for indexing since ``mark_indexed``."""
        row = self.row(external_id)
        return row["indexingStatus"] == ProgressStatus.QUEUED.value and any(key == row["_key"] for key, _ in self.events)

    # --- staging it ---------------------------------------------------------------------------------------------

    def add_user(self, email: str) -> str:
        user_id = f"user-{email}"
        self.graph.upsert_node(USERS, {
            "_key": user_id, "userId": user_id, "email": email, "orgId": self.org_id, "fullName": email, "isActive": True,
        })
        return user_id

    def mark_indexed(self) -> None:
        """Indexing caught up: every record is COMPLETED and what was published before is forgotten."""
        for row in self.graph.collections.get(RECORDS, {}).values():
            row["indexingStatus"] = ProgressStatus.COMPLETED.value
        self.events.clear()

    def grant(self, external_id: str, email: str) -> None:
        """Store a grant of the person's own on the record, one the source no longer has."""
        user_id = next((k for k, u in self.graph.collections.get(USERS, {}).items() if u["email"] == email), None)
        edge = Permission(email=email, type=PermissionType.READ, entity_type=EntityType.USER).to_arango_permission(
            user_id or self.add_user(email), USERS, self.row(external_id)["_key"], RECORDS,
        )
        self.graph.add_edge(PERMISSION, edge)

    def deleted_by_user(self, external_id: str) -> None:
        """Turn the trashed record into one a person deleted, which a sync must never bring back."""
        row = self.row(external_id)
        assert not is_live_record(row)
        row["deleteSource"] = DeleteSource.USER.value

    def snapshot(self, external_id: str) -> dict[str, Any]:
        return dict(self.row(external_id))
