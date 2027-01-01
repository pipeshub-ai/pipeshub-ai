"""In-memory `IGraphDBProvider`/`BlobStorage` test doubles shared by every
`artifact_registry` unit test module — one implementation so a bug in the
fake itself surfaces consistently everywhere instead of being fixed
piecemeal per test file (DRY)."""

from __future__ import annotations

import json
from collections import defaultdict
from typing import Any

from app.schema.node_validator import NodeSchemaValidator
from tests.support.record_access import InMemoryRecordAccess

_PRIMITIVES = (str, int, float, bool, type(None))
_VALIDATOR = NodeSchemaValidator()


def assert_valid_write(collection: str, doc: dict[str, Any]) -> None:
    """Apply BOTH gates a real write passes: Neo4j's property-type rules
    and the collection's declared JSON schema.

    Checking only the first is how the `versions` bump broke twice — a
    list-of-dicts failed Neo4j's type rule, and JSON-encoding it to satisfy
    that then failed the schema, which still declared `array`. The fake
    enforced one gate, so both regressions passed their tests.
    """
    assert_storable_properties(collection, doc)
    _VALIDATOR.validate_node_update(collection, doc)


def assert_storable_properties(collection: str, doc: dict[str, Any]) -> None:
    """Reject property values Neo4j cannot store.

    Neo4j allows only primitives and arrays of primitives as node
    properties; a dict or a list-of-dicts raises `CypherTypeError` at
    write time. ArangoDB stores both natively, so a fake that accepts
    anything makes every test pass while production explodes on half the
    supported backends — which is exactly how a list-of-dicts `versions`
    write reached a live Neo4j deployment and broke every artifact
    version bump. Enforcing the stricter of the two backends here keeps
    that honest.
    """
    for key, value in doc.items():
        if isinstance(value, _PRIMITIVES):
            continue
        if isinstance(value, (list, tuple)) and all(isinstance(v, _PRIMITIVES) for v in value):
            continue
        raise TypeError(
            f"{collection}.{key} is not storable on Neo4j: property values must be "
            f"primitives or arrays of primitives, got {type(value).__name__} ({value!r}). "
            "Serialize it (see `entities.serialize_artifact_versions`)."
        )


def stored_provenance(*versions: list[str] | None) -> str:
    """The `provenance` an artifact document stores: what each version was made from, the first first; None: not known."""
    return json.dumps([
        {"version": number, "runId": "run-1", "taskId": "t", "sourceRecordIds": sources}
        for number, sources in enumerate(versions, start=1)
    ])


class FakeGraphProvider:
    """Minimal in-memory stand-in for `IGraphDBProvider`. Backend-agnostic
    on purpose — the artifact_registry package only calls the generic
    `get_document`/`batch_upsert_nodes`/`get_edge`/etc. methods that exist
    identically on both the ArangoDB and Neo4j providers, so exercising
    against this fake is representative of both. Writes go through
    `assert_valid_write` so "works against the fake" cannot mean "works on
    Arango only" or "storable but schema-invalid"."""

    def __init__(self) -> None:
        self.nodes: dict[str, dict[str, dict]] = defaultdict(dict)
        self.edges: dict[str, list[dict]] = defaultdict(list)
        self.users: dict[str, dict] = {}
        # Shares the records collection so a source deleted or trashed here stops being readable, as on a real graph.
        self.access = InMemoryRecordAccess(records=self.nodes["records"])
        self.access.serve(self)
        # Method names that raise, to test failure part-way through a delete.
        self.failing: set[str] = set()
        # Every batch lookup by field, in order: (collection, values).
        self.batch_reads: list[tuple[str, list[str]]] = []
        self.config_service = None

    def add_user(self, user_id: str, *, key: str | None = None) -> None:
        self.users[user_id] = {"_key": key or user_id, "userId": user_id}

    def add_record(self, record_id: str, *, org_id: str, readers: tuple[str, ...] = ()) -> None:
        """A knowledge record (a source an artifact can be derived from) and who may read it."""
        self.nodes["records"][record_id] = {
            "_key": record_id, "id": record_id, "orgId": org_id, "recordType": "FILE", "recordName": record_id,
        }
        for user_id in readers:
            if user_id not in self.access.users:
                self.access.user(user_id, org_id)
            self.access.grant(record_id, user=user_id)

    async def get_typed_records_batch(self, record_ids: list[str], *, raise_on_error: bool = False) -> dict[str, dict]:
        records = self.nodes["records"]
        return {rid: records[rid] for rid in record_ids if rid in records}

    async def get_user_by_user_id(
        self, user_id: str, org_id: str | None = None, *, raise_on_error: bool = False,
    ) -> dict | None:
        return self.users.get(user_id)

    async def get_document(
        self, doc_id: str, collection: str, transaction: str | None = None, *, raise_on_error: bool = False,
    ) -> dict | None:
        return self.nodes[collection].get(doc_id)

    async def batch_upsert_nodes(self, docs: list[dict], collection: str) -> bool:
        for doc in docs:
            assert_valid_write(collection, doc)
            key = doc.get("_key") or doc.get("id")
            self.nodes[collection][key] = dict(doc)
        return True

    async def ensure_nodes(self, docs: list[dict], collection: str, transaction: str | None = None) -> None:
        """Creates each node whose key is new; an existing one is left as it is, as on both providers."""
        for doc in docs:
            assert_valid_write(collection, doc)
            key = doc.get("_key") or doc.get("id")
            self.nodes[collection].setdefault(key, {**doc, "_key": key})

    async def batch_create_edges(self, edges: list[dict], collection: str) -> bool:
        self.edges[collection].extend(dict(e) for e in edges)
        return True

    async def get_edge(
        self, *, from_id: str, from_collection: str, to_id: str, to_collection: str, collection: str,
        raise_on_error: bool = False,
    ) -> dict | None:
        for edge in self.edges[collection]:
            if edge["from_id"] == from_id and edge["to_id"] == to_id:
                return edge
        return None

    async def update_node(self, doc_id: str, collection: str, updates: dict[str, Any]) -> bool:
        assert_valid_write(collection, updates)
        doc = self.nodes[collection].setdefault(doc_id, {})
        doc.update(updates)
        return True

    async def get_documents_paginated(
        self, collection: str, *, skip: int = 0, limit: int = 100, filters: dict[str, Any] | None = None,
        sort_field: str | None = None, after_key: str | None = None, **_ignored: Any,
    ) -> list[dict]:
        self._raise_if_failing("get_documents_paginated")
        filters = filters or {}
        matches = [
            doc for doc in self.nodes[collection].values()
            if all(doc.get(k) == v for k, v in filters.items())
        ]
        if sort_field == "_key":
            matches.sort(key=lambda d: d.get("_key") or d.get("id"))
            if after_key is not None:
                matches = [d for d in matches if (d.get("_key") or d.get("id")) > after_key]
        return matches[skip:skip + limit]

    async def get_nodes_by_filters(self, collection: str, filters: dict[str, Any], **_ignored: object) -> list[dict]:
        self._raise_if_failing("get_nodes_by_filters")
        return [dict(doc) for doc in self.nodes[collection].values() if all(doc.get(k) == v for k, v in filters.items())]

    async def get_records_by_virtual_record_id(self, virtual_record_id: str, **_ignored: object) -> list[str]:
        return [
            key for key, doc in self.nodes["records"].items()
            if doc.get("virtualRecordId") == virtual_record_id and not doc.get("isDeleted")
        ]

    async def get_edges_from_node(self, node_ref: str, collection: str) -> list[dict]:
        node_id = node_ref.split("/", 1)[1]
        return [e for e in self.edges[collection] if e["from_id"] == node_id]

    async def get_nodes_by_field_in(
        self, collection: str, field_name: str, field_values: list[Any], return_fields: list[str] | None = None,
        transaction: str | None = None, *, raise_on_error: bool = False,
    ) -> list[dict]:
        self._raise_if_failing("get_nodes_by_field_in")
        self.batch_reads.append((collection, list(field_values)))
        if collection == "users":
            rows = [{**doc, "id": doc["_key"]} for doc in self.users.values() if doc["_key"] in field_values]
        elif collection in ("artifacts", "records"):
            rows = [
                {**doc, "_key": key, "id": key} for key, doc in self.nodes[collection].items()
                if (key if field_name in ("id", "_key") else doc.get(field_name)) in field_values
            ]
        else:
            return await self.access.get_nodes_by_field_in(collection, field_name, field_values, return_fields=return_fields)
        return [{field: row.get(field) for field in return_fields} for row in rows] if return_fields else rows

    async def get_user_team_roles(self, user_key: str, org_id: str, transaction: str | None = None) -> list[dict]:
        return []

    async def get_edges_to_node(
        self, node_ref: str, collection: str, transaction: str | None = None, *, raise_on_error: bool = False,
    ) -> list[dict]:
        node_id = node_ref.split("/", 1)[1]
        return [e for e in self.edges[collection] if e["to_id"] == node_id]

    def _raise_if_failing(self, method: str) -> None:
        if method in self.failing:
            raise RuntimeError(f"{method} failed")

    async def delete_nodes_and_edges(
        self, keys: list[str], collection: str, graph_name: str = "knowledgeGraph", transaction: str | None = None,
    ) -> None:
        """Like both real providers: the nodes go with every edge touching them,
        in any edge collection and either direction."""
        self._raise_if_failing("delete_nodes_and_edges")
        doomed = set(keys)
        for edge_collection, edges in self.edges.items():
            self.edges[edge_collection] = [
                e for e in edges
                if not (
                    (e["from_id"] in doomed and e.get("from_collection") == collection)
                    or (e["to_id"] in doomed and e.get("to_collection") == collection)
                )
            ]
        for key in keys:
            self.nodes[collection].pop(key, None)

    async def create_node_if_absent(
        self, key: str, collection: str, node: dict[str, Any], transaction: str | None = None,
    ) -> bool:
        """Insert-only, as both providers: an existing key is left as it is and answers False."""
        if key in self.nodes[collection]:
            return False
        self.nodes[collection][key] = {**node, "_key": key}
        return True

    async def update_node_if_match(
        self, key: str, collection: str, node: dict[str, Any], match_field: str, match_value: object,
        transaction: str | None = None,
    ) -> bool:
        existing = self.nodes[collection].get(key)
        if existing is None or existing.get(match_field) != match_value:
            return False
        self.nodes[collection][key] = {**node, "_key": key}
        return True

    async def update_node_fields_if_match(
        self, key: str, collection: str, updates: dict[str, Any], expected: dict[str, Any],
        transaction: str | None = None, **_ignored: object,
    ) -> bool:
        """Merges ``updates`` only while every ``expected`` field holds its value (None: absent), as all three providers."""
        if not expected:
            raise ValueError("update_node_fields_if_match needs an expectation")
        existing = self.nodes[collection].get(key)
        if existing is None or any(existing.get(f) != v for f, v in expected.items()):
            return False
        assert_valid_write(collection, updates)
        existing.update(updates)
        return True

    async def delete_node_if_match(
        self, key: str, collection: str, expected: dict[str, Any],
        graph_name: str = "knowledgeGraph", transaction: str | None = None,
    ) -> bool:
        existing = self.nodes[collection].get(key)
        if existing is None or any(existing.get(field) != value for field, value in expected.items()):
            return False
        del self.nodes[collection][key]
        return True

    async def delete_nodes(self, keys: list[str], collection: str, transaction: str | None = None) -> bool:
        self._raise_if_failing("delete_nodes")
        for key in keys:
            self.nodes[collection].pop(key, None)
        return True

    def edges_touching(self, node_id: str) -> list[dict]:
        return [
            e for edges in self.edges.values() for e in edges
            if node_id in (e["from_id"], e["to_id"])
        ]


class FakeBlobStore:
    """Stand-in for `app.modules.transformers.blob_storage.BlobStorage` —
    tracks uploaded bytes per `documentId` so `VersionManager`/registry
    tests can assert on stored content without touching Mongo/S3.

    `documents[id]["versions"]` is a legacy simple "content history" list
    kept for older tests that just assert a count. `documents[id]["version_history"]`
    mimics Node's REAL `versionHistory` semantics (lazy v0 on first bump,
    0-indexed) so `upload_artifact_version`'s `storageVersion`/
    `priorStorageVersion` return values — and therefore
    `get_document_version_history`/version-pinned `get_buffer` below — are
    representative of production behaviour (see `storage.controller.ts`'s
    `uploadNextVersionDocument`)."""

    def __init__(self, *, signs_urls: bool = True) -> None:
        self.config_service = object()
        self._next_id = 0
        self.documents: dict[str, dict[str, Any]] = {}
        # False mimics local storage, which cannot issue signed URLs.
        self.signs_urls = signs_urls
        self.purge_calls: list[tuple[str, str]] = []
        # Raised by `purge_document` while set, like storage refusing the delete.
        self.purge_error: BaseException | None = None

    def _new_document_id(self) -> str:
        self._next_id += 1
        return f"doc-{self._next_id}"

    async def save_versioned_artifact_to_storage(
        self, *, org_id: str, conversation_id: str, file_name: str, file_bytes: bytes, content_type: str,
    ) -> dict[str, Any]:
        document_id = self._new_document_id()
        self.documents[document_id] = {
            "org_id": org_id, "file_name": file_name, "content": file_bytes,
            "content_type": content_type, "versions": [file_bytes], "version_history": [], "folder": conversation_id,
        }
        return {"documentId": document_id}

    async def upload_artifact_version(
        self, *, org_id: str, document_id: str, file_name: str, file_bytes: bytes, content_type: str,
    ) -> dict[str, Any]:
        doc = self.documents[document_id]
        version_history: list[bytes] = doc.setdefault("version_history", [])
        if not version_history:
            # Lazy v0: Node snapshots the pre-existing "current" content
            # the first time a document is ever bumped.
            version_history.append(doc["content"])
        version_history.append(file_bytes)
        storage_version = len(version_history) - 1

        doc["content"] = file_bytes
        doc["content_type"] = content_type
        doc["versions"].append(file_bytes)
        return {
            "documentId": document_id,
            "sizeBytes": len(file_bytes),
            "storageVersion": storage_version,
            # The entry before it, as `BlobStorage.upload_artifact_version` reads it off Node's answer.
            "priorStorageVersion": storage_version - 1,
        }

    async def purge_document(self, org_id: str, document_id: str) -> int:
        """Node's purge: every version gone; an absent or another org's document counts as 0 removed, not an error."""
        self.purge_calls.append((org_id, document_id))
        if self.purge_error is not None:
            raise self.purge_error
        document = self.documents.get(document_id)
        if document is None or document["org_id"] != org_id:
            return 0
        del self.documents[document_id]
        return 1

    def store(self, org_id: str, content: bytes, *, virtual_record_id: str | None = None) -> str:
        """A plain stored document (an upload, or a virtual record's blocks when filed under its id)."""
        document_id = self._new_document_id()
        self.documents[document_id] = {
            "org_id": org_id, "content": content, "versions": [content], "virtual_record_id": virtual_record_id,
        }
        return document_id

    async def purge_virtual_record_documents(self, org_id: str, virtual_record_id: str) -> int:
        filed = [
            document_id for document_id, document in self.documents.items()
            if document.get("virtual_record_id") == virtual_record_id and document["org_id"] == org_id
        ]
        for document_id in filed:
            del self.documents[document_id]
        return len(filed)

    async def get_document_version_history(self, org_id: str, document_id: str) -> list[dict]:
        version_history = self.documents[document_id].get("version_history") or []
        return [{"version": i} for i in range(len(version_history))]

    async def get_buffer(self, org_id: str, document_id: str, version: int | None = None) -> bytes:
        """Test-only helper mirroring the real `/buffer` route: `version`
        indexes into the storage layer's `version_history`, not the
        registry's version numbering."""
        doc = self.documents[document_id]
        if version is None:
            return doc["content"]
        return doc["version_history"][version]

    async def read_stored_version(self, org_id: str, document_id: str, version: int) -> bytes:
        return await self.get_buffer(org_id, document_id, version)

    async def get_direct_upload_url(self, org_id: str, document_id: str) -> str:
        return f"https://blob.example/upload/{document_id}"

    async def get_download_url(self, org_id: str, document_id: str, version: int | None = None) -> str | None:
        if not self.signs_urls:
            return None
        suffix = f"?version={version}" if version is not None else ""
        return f"https://blob.example/download/{document_id}{suffix}"

    async def get_record_stream_url(self, record_id: str, version: int | None = None) -> str:
        suffix = f"?version={version}" if version is not None else ""
        return f"https://app.example/api/v1/knowledgeBase/stream/record/{record_id}{suffix}"

    async def get_record_page_url(self, record_id: str) -> str:
        return f"https://app.example/record/{record_id}"
