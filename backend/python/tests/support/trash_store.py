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
from typing import TYPE_CHECKING, Any, Protocol
from unittest.mock import AsyncMock

from app.config.constants.arangodb import (
    RECORD_TYPE_COLLECTION_MAPPING,
    CollectionNames,
    DeleteSource,
    ProgressStatus,
    RecordRelations,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.data_store import TransactionStore
from app.models.entities import (
    AppUser,
    AppUserGroup,
    FileRecord,
    Record,
    RecordGroup,
    User,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.modules.indexing import derived_data
from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    is_live_record,
    matches_visibility,
)
from app.services.graph_db.common.typed_record import typed_record
from app.services.graph_db.common.utils import (
    RECORD_UPDATE_DROPPED_FIELDS,
    TRASH_STATE_FIELDS,
    restore_items,
    soft_delete_result,
)
from app.services.graph_db.conditions import EdgeSpec
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.unit.connectors.sources.test_connector_workflow_integration import (
    MockDataStoreProvider,
    MockNeo4jProvider,
    MockTransactionStore,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Collection, Iterator

__all__ = ["LIVE", "TRASH", "RestoredItemContract", "Source", "TrashStore", "TrashWorld"]

LIVE = "live"
TRASH = "trash"
RECORDS = CollectionNames.RECORDS.value
GROUPS = CollectionNames.RECORD_GROUPS.value
USERS = CollectionNames.USERS.value
PERMISSION = CollectionNames.PERMISSION.value
# The values (amounts, dates) indexing read out of a text, by record id.
VALUES_READ_OUT = "values read out"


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
            if type(record) is not Record:
                self._s.upsert_node(RECORD_TYPE_COLLECTION_MAPPING[record.record_type.value], record.to_arango_record())
            self._s.written.append(record.external_record_id)

    async def get_record_group_grantees(self, connector_id: str, groups: list[str]) -> dict[str, list[str]]:
        found = {}
        for key, row in self._s.collections.get("recordGroups", {}).items():
            if row["connectorId"] == connector_id and row["externalGroupId"] in groups:
                holders = [edge["_from"].partition("/") for edge in self._s.get_edges_to_node(f"recordGroups/{key}", "permission")]
                found[row["externalGroupId"]] = [person for kind, _, person in holders if kind == "users"]
        return {group: people for group, people in found.items() if people}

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

    async def filter_linked_record_ids(self, record_ids: list[str]) -> list[str]:
        """Those filed in a record group or below something: a full sync takes that from each record it did not see."""
        return [i for i in record_ids
                if self._s.get_edges_from_node(f"{RECORDS}/{i}", CollectionNames.BELONGS_TO.value)
                or any(edge.get("relationshipType") in (RecordRelations.PARENT_CHILD.value, RecordRelations.ATTACHMENT.value)
                       for edge in self._s.get_edges_to_node(f"{RECORDS}/{i}", CollectionNames.NODE_RELATIONS.value))]

    async def keys_with_edges(
        self, collection: str, keys: list[str], *, match: tuple[EdgeSpec, ...] = (EdgeSpec(),),
        ignore: tuple[EdgeSpec, ...] = (), transaction: str | None = None,
    ) -> set[str]:
        return {key for key, _, seen in self._edges_around(collection, keys)
                if any(s.matches(*seen) for s in match) and not any(s.matches(*seen) for s in ignore)}

    async def edge_neighbors(
        self, collection: str, keys: list[str], *, match: EdgeSpec, transaction: str | None = None,
    ) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for key, other, seen in self._edges_around(collection, keys):
            if match.matches(*seen):
                found.setdefault(key, []).append(other)
        return found

    def _edges_around(self, collection: str, keys: list[str]) -> Iterator[tuple[str, str, tuple[str, str, str, str | None]]]:
        """Each edge of these nodes, with the node at its other end and what ``EdgeSpec.matches`` asks about it."""
        asked = {f"{collection}/{key}": key for key in keys if self._s.get_node(collection, key) is not None}
        for name, edges in self._s.edges.items():
            for edge in edges:
                for direction, node, other in (("out", edge["_from"], edge["_to"]), ("in", edge["_to"], edge["_from"])):
                    if node in asked:
                        yield asked[node], other, (name, direction, other.partition("/")[0], edge.get("relationshipType"))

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

    async def get_records_by_file_path(self, connector_id: str, path: str) -> list[Record]:
        """Trashed records too, as every provider answers."""
        files = self._s.collections.get(CollectionNames.FILES.value, {})
        return [self._doc_to_record(d) for d in self._records.values()
                if d["connectorId"] == connector_id and files.get(d["_key"], {}).get("path") == path]

    async def get_file_record_by_id(self, record_id: str) -> FileRecord | None:
        doc, file_doc = self._records.get(record_id), self._s.get_node(CollectionNames.FILES.value, record_id)
        return FileRecord.from_arango_record(file_doc, doc) if doc and file_doc else None

    async def get_typed_records_batch(self, record_ids: list[str], *, raise_on_error: bool = False) -> dict[str, Record]:
        docs = [self._records[i] for i in record_ids if i in self._records]
        return {d["_key"]: typed_record(d, self._s.get_node(RECORD_TYPE_COLLECTION_MAPPING[d["recordType"]], d["_key"]))
                for d in docs}

    async def get_record_by_id(self, record_id: str, *, raise_on_error: bool = False) -> Record | None:
        return (await self.get_typed_records_batch([record_id])).get(record_id)

    async def update_nodes_fields_if_match(
        self, collection: str, rows: list[tuple[str, dict, dict]], transaction: str | None = None,
    ) -> list[str]:
        """Each row's fields apply only while the expected ones hold (None: absent)."""
        written = []
        for key, updates, expected in rows:
            doc = self._s.get_node(collection, key)
            if doc is not None and all(doc.get(f) == v for f, v in expected.items()):
                doc.update(updates)
                written.append(key)
        return written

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

    async def get_record_group_by_id(self, group_id: str) -> RecordGroup | None:
        group = self._s.get_node(GROUPS, group_id)
        return RecordGroup.from_arango_base_record_group(group) if group is not None else None

    async def take_back_kept_record_group(self, group_id: str) -> bool:
        group = self._s.get_node(GROUPS, group_id)
        if group is not None:
            group.update(isDeletedAtSource=False, deletedAtSourceTimestamp=None)
        return group is not None

    async def get_record_group_organization(self, *_: object, **__: object) -> None:
        return None      # no record group stands for a customer's organization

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

    def _path(self, doc: dict[str, Any]) -> list[str]:
        above = next((d for d in self._records.values() if d["connectorId"] == doc["connectorId"]
                      and d["externalRecordId"] == doc.get("externalParentId")), None)
        return [*(self._path(above) if above else []), doc["recordName"]]

    async def get_record_path(self, record_id: str) -> str | None:
        return "/".join(self._path(self._records[record_id])) if record_id in self._records else None

    async def get_record_by_path(self, connector_id: str, path: list[str], external_record_group_id: str) -> dict | None:
        """A trashed record too, as the providers answer."""
        return next((dict(d) for d in self._records.values() if d["connectorId"] == connector_id
                     and d.get("externalGroupId") == external_record_group_id and self._path(d) == list(path)), None)

    async def get_user_by_user_id(
        self, user_id: str, *, raise_on_error: bool = False, org_id: str | None = None,
    ) -> dict | None:
        return next((dict(u) for u in self._s.collections.get(USERS, {}).values() if u["userId"] == user_id), None)

    async def get_record_owner_source_user_email(self, record_id: str, *, raise_on_error: bool = False) -> str | None:
        for edge in self._s.get_edges_to_node(f"{RECORDS}/{record_id}", PERMISSION):
            if edge.get("role") == PermissionType.OWNER.value and edge["_from"].startswith(f"{USERS}/"):
                return self._s.get_node(USERS, edge["_from"].partition("/")[2])["email"]
        return None

    async def reap_stale_external_app_relations(self, connector_id: str) -> int:
        return 0

    async def ensure_team_app_edge(self, connector_id: str, org_id: str) -> None:
        """The edge that lets the org's team pass the connector gate: no test here reads it."""

    async def get_edge(
        self, from_id: str, from_collection: str, to_id: str, to_collection: str, collection: str,
        *, raise_on_error: bool = False,
    ) -> dict | None:
        return self._s.get_edge(collection, from_id, from_collection, to_id, to_collection)

    async def get_user_granted_records(self, connector_id: str, user_node_id: str) -> list[dict]:
        """Trashed records too, as every provider answers."""
        held = {e["_to"].partition("/")[2] for e in self._s.get_edges_from_node(f"{USERS}/{user_node_id}", PERMISSION)}
        return [{"id": d["_key"], "externalRecordId": d["externalRecordId"], "recordType": d["recordType"]}
                for d in self._records.values() if d["_key"] in held and d["connectorId"] == connector_id]

    async def remove_user_access_to_connector(self, connector_id: str, user_id: str) -> int:
        held = [r["id"] for r in await self.get_user_granted_records(connector_id, user_id)]
        return sum(self._s.delete_edge(PERMISSION, user_id, USERS, record_id, RECORDS) for record_id in held)

    async def remove_authenticated_as(self, connector_id: str) -> bool:
        return False      # nobody here signed the connector in as another person's account

    async def get_app_users(self, org_id: str, connector_id: str, *, raise_on_error: bool = False) -> list[AppUser]:
        """Active is who has an account, as every store answers: a connector links the others too."""
        accounts = {user.email for user in await self.get_users(org_id)}
        return [person.model_copy(update={"is_active": person.email in accounts})
                for person in await super().get_app_users(org_id, connector_id)]

    async def get_app_user_by_email(self, email: str, connector_id: str, **_: object) -> AppUser | None:
        users = self._s.collections.get(USERS, {}).values()
        org_id = next((u["orgId"] for u in users if u["email"] == email), "")
        return next((u for u in await self.get_app_users(org_id, connector_id) if u.email == email), None)

    async def get_app_user_links(self, org_id: str, connector_id: str) -> list[dict]:
        """The connector's source users that have a PipesHub account, by its id."""
        accounts = {u.email: u.id for u in await self.get_users(org_id)}
        return [{"id": accounts[u.email], "sourceUserId": u.source_user_id, "email": u.email}
                for u in await self.get_app_users(org_id, connector_id) if u.email in accounts]

    async def delete_edges_by_relationship_types(
        self, from_id: str, from_collection: str, collection: str, relationship_types: list[str],
        *, keep_address_matched: bool = False,
    ) -> int:
        found = [e for e in self._s.edges.get(collection, []) if keep_address_matched and e.get("matchedBy")]
        self._s.edges[collection] = [e for e in self._s.edges.get(collection, []) if e not in found]
        gone = await super().delete_edges_by_relationship_types(from_id, from_collection, collection, relationship_types)
        self._s.edges[collection] += found
        return gone

    replace_records_entity_relations = TransactionStore.replace_records_entity_relations

    async def drop_derived_data(self, record_ids: Collection[str]) -> None:
        await derived_data.drop(self, record_ids, "")

    async def clear_named_entity_persist_retry(self, *_: object) -> bool:
        return False      # nobody here retries

    async def replace_named_entity_values(self, record_id: str, docs: list[dict], transaction: str | None = None) -> None:
        self._s.collections.setdefault(VALUES_READ_OUT, {})[record_id] = docs

    async def delete_edges_by_source_keys(
        self, source_keys: list[str], edge_collection: str, filters: dict[str, Any] | None = None, transaction: str | None = None,
    ) -> int:
        edges = self._s.edges.get(edge_collection, [])
        kept = [e for e in edges if e["_from"] not in source_keys or any(e.get(k) != v for k, v in (filters or {}).items())]
        self._s.edges[edge_collection] = kept
        return len(edges) - len(kept)

    async def delete_nodes_and_edges(self, keys: list[str], collection: str) -> None:
        gone = {f"{collection}/{key}" for key in keys}
        for name, edges in self._s.edges.items():
            self._s.edges[name] = [e for e in edges if not gone & {e["_from"], e["_to"]}]
        for key in keys:
            self._s.delete_node(collection, key)

    async def get_user_groups(self, connector_id: str, org_id: str, *, raise_on_error: bool = False) -> list[AppUserGroup]:
        return []

    # --- sync points -------------------------------------------------------------------------------------------

    async def get_sync_point(self, key: str, raise_on_error: bool = False) -> dict[str, Any] | None:
        stored = self._s.sync_points.get(key)
        return dict(stored) if stored is not None else None

    async def update_sync_point(self, key: str, data: dict[str, Any]) -> None:
        """Every write says when it was, and a None clears a property, as in every store."""
        point = self._s.sync_points.setdefault(key, {})
        point.update(data, updatedAtTimestamp=get_epoch_timestamp_in_ms())
        for name in [name for name, value in point.items() if value is None]:
            del point[name]

    async def create_sync_point_if_absent(self, key: str, data: dict[str, Any]) -> bool:
        if key in self._s.sync_points:
            return False
        self._s.sync_points[key] = dict(data)
        return True

    async def update_sync_point_if(self, key: str, expected: dict[str, Any], data: dict[str, Any]) -> bool:
        stored = self._s.sync_points.get(key)
        if stored is None or any(stored.get(name) != value for name, value in expected.items()):
            return False
        stored.update(data)
        return True

    async def delete_sync_point(self, key: str) -> None:
        self._s.sync_points.pop(key, None)


class _Provider(MockDataStoreProvider):
    @property
    def graph_provider(self) -> TrashStore:
        """The graph store itself, for the calls the processor makes outside a transaction."""
        return TrashStore(self._store)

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
        self.graph.written = []      # external ids, in the order their rows were written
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

    def _holders(self, node_id: str) -> set[str]:
        found: set[str] = set()
        for edge in self.graph.get_edges_to_node(node_id, PERMISSION):
            node = self.graph.get_node(*edge["_from"].split("/", 1)) or {}
            found.add(node.get("email") or node.get("externalGroupId") or edge["_from"])
        return found

    def readers(self, external_id: str) -> set[str]:
        """Who holds a grant of their own on the record: the person's email, or a group's id at the source."""
        return self._holders(f"{RECORDS}/{self.row(external_id)['_key']}")

    def _group_key(self, external_group_id: str) -> str:
        return next(k for k, g in self.graph.collections[GROUPS].items() if g["externalGroupId"] == external_group_id)

    def group_readers(self, external_group_id: str) -> set[str]:
        """Who holds a grant on the record group (a folder, a space, a drive), as ``readers`` names them."""
        return self._holders(f"{GROUPS}/{self._group_key(external_group_id)}")

    def inherits_from(self, external_id: str) -> set[str]:
        """The external ids of the records and record groups the record takes its access from."""
        node = f"{RECORDS}/{self.row(external_id)['_key']}"
        above = [self.graph.get_node(*e["_to"].split("/", 1)) or {}
                 for e in self.graph.get_edges_from_node(node, CollectionNames.INHERIT_PERMISSIONS.value)]
        return {str(n.get("externalRecordId") or n.get("externalGroupId")) for n in above}

    def children(self, external_id: str) -> list[str]:
        """The external ids of the records stored under it, live or not."""
        return sorted(d["externalRecordId"] for d in self.graph.collections.get(RECORDS, {}).values()
                      if d.get("externalParentId") == external_id)

    def relations(self, relation: RecordRelations) -> set[tuple[str, str]]:
        """The (from, to) record ids that hold this relation."""
        edges = self.graph.edges.get(CollectionNames.NODE_RELATIONS.value, [])
        return {(e["_from"].partition("/")[2], e["_to"].partition("/")[2]) for e in edges
                if e.get("relationshipType") == relation.value}

    def indexed_again(self, external_id: str) -> bool:
        """Whether the record was sent for indexing since ``settle``."""
        row = self.row(external_id)
        return row["indexingStatus"] == ProgressStatus.QUEUED.value and any(key == row["_key"] for key, _ in self.events)

    # --- staging it ---------------------------------------------------------------------------------------------

    def add_user(self, email: str) -> str:
        user_id = f"user-{email}"
        self.graph.upsert_node(USERS, {
            "_key": user_id, "userId": user_id, "email": email, "orgId": self.org_id, "fullName": email, "isActive": True,
        })
        return user_id

    def settle(self, *, version: int = 5) -> None:
        """Indexing caught up: every record is COMPLETED at ``version``, and what was written and published is forgotten."""
        for row in self.graph.collections.get(RECORDS, {}).values():
            row.update(indexingStatus=ProgressStatus.COMPLETED.value, version=version)
        self.events.clear()
        self.graph.written.clear()

    @property
    def written(self) -> list[str]:
        """The external ids of the records written since ``settle``."""
        return self.graph.written

    def _store_grant(self, email: str, key: str, collection: str) -> None:
        user_id = next((k for k, u in self.graph.collections.get(USERS, {}).items() if u["email"] == email), None)
        edge = Permission(email=email, type=PermissionType.READ, entity_type=EntityType.USER).to_arango_permission(
            user_id or self.add_user(email), USERS, key, collection,
        )
        self.graph.add_edge(PERMISSION, edge)

    def grant(self, external_id: str, email: str) -> None:
        """Store a grant of the person's own on the record, one the source no longer has."""
        self._store_grant(email, self.row(external_id)["_key"], RECORDS)

    def grant_on_group(self, external_group_id: str, email: str) -> None:
        """Store a grant on the record group, one the source no longer has."""
        self._store_grant(email, self._group_key(external_group_id), GROUPS)

    def deleted_by_user(self, external_id: str) -> None:
        """Turn the trashed record, with all that is under it, into one a person deleted: a sync must never bring it back."""
        row = self.row(external_id)
        assert not is_live_record(row)
        row["deleteSource"] = DeleteSource.USER.value
        for child in self.children(external_id):
            self.deleted_by_user(child)

    def snapshot(self, external_id: str) -> dict[str, Any]:
        return dict(self.row(external_id))


class Source(Protocol):
    """One connector over a fake source that holds ``item``, as ``RestoredItemContract`` drives it."""

    trash: TrashWorld
    item: str
    # What a write of the unchanged item adds to its stored version: a mail connector counts every write.
    version_step: int = 0

    async def sync(self) -> None: ...
    def delete(self) -> None: ...
    def restore(self) -> None: ...


class RestoredItemContract:
    """What a connector does with an item the source deletes and then restores unchanged. The test class of a connector
    inherits this and provides a ``source`` fixture."""

    REVOKED = "revoked@example.com"

    async def deleted_at_the_source(self, source: Source) -> dict[str, Any]:
        """The item synced, indexed, then deleted at the source and synced again; its row as it was while live."""
        await source.sync()
        assert source.trash.where(source.item) == LIVE
        source.trash.settle()
        before = source.trash.snapshot(source.item)
        source.delete()
        await source.sync()
        assert source.trash.where(source.item) == TRASH
        source.trash.settle()
        return before

    async def test_it_comes_back_as_the_same_record_and_is_indexed_again(self, source: Source) -> None:
        before = await self.deleted_at_the_source(source)

        source.restore()
        await source.sync()

        assert source.trash.where(source.item) == LIVE
        row = source.trash.row(source.item)
        assert (row["_key"], row["version"]) == (before["_key"], before["version"] + source.version_step)
        assert source.trash.indexed_again(source.item)

    async def test_access_revoked_while_it_was_in_the_trash_does_not_return(self, source: Source) -> None:
        await self.deleted_at_the_source(source)
        source.trash.grant(source.item, self.REVOKED)
        assert self.REVOKED in source.trash.readers(source.item)

        source.restore()
        await source.sync()

        assert source.trash.where(source.item) == LIVE
        assert self.REVOKED not in source.trash.readers(source.item)

    async def test_one_a_person_deleted_stays_in_the_trash(self, source: Source) -> None:
        await self.deleted_at_the_source(source)
        source.trash.deleted_by_user(source.item)

        source.restore()
        await source.sync()

        assert source.trash.where(source.item) == TRASH
        assert source.trash.events == []

    async def test_a_live_unchanged_item_is_neither_written_nor_indexed_again(self, source: Source) -> None:
        await source.sync()
        assert source.trash.where(source.item) == LIVE
        source.trash.settle()

        await source.sync()

        assert source.item not in source.trash.written
        assert source.trash.events == []
