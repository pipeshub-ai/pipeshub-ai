"""Fakes for behaviour tests of the Microsoft 365 connectors.

Only Microsoft's HTTP endpoints and our own databases are faked. The Graph SDK
(``GraphServiceClient``, its kiota request adapter and retry middleware) and
the Azure ``ClientSecretCredential`` are real; their HTTP traffic is answered by
``MicrosoftCloudStub``, one in-memory server for both ``graph.microsoft.com``
and ``login.microsoftonline.com``. Records, groups and sync points live in
memory so a second sync sees what the first one wrote.
"""

from __future__ import annotations

import importlib.metadata
import inspect
import io
import json
import logging
import re
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import requests
from azure.core.pipeline.transport import AsyncioRequestsTransport
from azure.identity.aio import ClientSecretCredential
from kiota_http.kiota_client_factory import KiotaClientFactory
from msgraph_core.middleware.async_graph_transport import AsyncGraphTransport
from packaging.version import Version
from requests.structures import CaseInsensitiveDict

from app.config.configuration_service import NO_CHANGE
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    SavedRecords,
)
from app.connectors.core.base.data_processor.source_accounts import SourceAccounts
from app.services.graph_db.common.record_visibility import is_live_record
from tests.support.neo4j_values import storable

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.models.entities import FileRecord, Record

GRAPH = "https://graph.microsoft.com/v1.0"
TENANT = "tenant-1"
TOKEN_PATH = f"/{TENANT}/oauth2/v2.0/token"

# kiota-http 1.13 moved request options from ``request.options`` to ``request.extensions``,
# but msgraph-core 1.5.1 still runs its middleware (retry, redirect, URL replace) only
# when ``request.options`` exists, so with both installed no Graph request is retried.
GRAPH_MIDDLEWARE_SKIPPED = Version(importlib.metadata.version("microsoft-kiota-http")) >= Version("1.13") and (
    "hasattr(request, 'options')" in inspect.getsource(AsyncGraphTransport.handle_async_request)
)
graph_retry_skipped = pytest.mark.xfail(
    GRAPH_MIDDLEWARE_SKIPPED,
    strict=True,
    reason=(
        "With microsoft-kiota-http 1.13 or later next to msgraph-core 1.5.1, the Graph SDK skips its "
        "retry middleware, so a throttled (429) or unavailable (503) request fails at once instead of "
        "waiting and retrying. pyproject.toml does not pin kiota-http."
    ),
)


def json_response(payload: object, status: int = 200, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(
        status, content=json.dumps(payload).encode(), headers={"content-type": "application/json", **(headers or {})}
    )


def graph_error(status: int, code: str, message: str = "error", headers: dict[str, str] | None = None) -> httpx.Response:
    return json_response({"error": {"code": code, "message": message}}, status=status, headers=headers)


def page(values: list, *, next_link: str | None = None, delta_link: str | None = None, count: int | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"value": values}
    if count is not None:
        body["@odata.count"] = count
    if next_link:
        body["@odata.nextLink"] = next_link
    if delta_link:
        body["@odata.deltaLink"] = delta_link
    return body


class MicrosoftCloudStub:
    """Routes requests by method and path (host ignored); records every request.

    A route's response may be a JSON payload, an ``httpx.Response``, a callable
    taking the request, or a list consumed one item per call (the last item
    repeats), which is how "fail once, then succeed" is staged. Unrouted
    requests get a 404 and are kept in ``unrouted``.
    """

    def __init__(self) -> None:
        self._routes: list[tuple[str, str, object]] = []
        self.requests: list[httpx.Request] = []
        self.unrouted: list[str] = []
        self.tokens_issued = 0
        self.token_lifetime_s = 3600
        self.token_failure: httpx.Response | None = None
        self.on("POST", TOKEN_PATH, self._issue_token)

    def on(self, method: str, path: str, response: object) -> "MicrosoftCloudStub":
        self._routes.insert(0, (method.upper(), path, response))
        return self

    @staticmethod
    def path_of(request: httpx.Request) -> str:
        # The SDK joins its base URL and path templates with a doubled slash; Graph accepts both.
        return re.sub("/+", "/", request.url.path)

    def calls(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method.upper() and self.path_of(r) == path]

    def shown(self, path: str) -> dict[str, Any]:
        """What this address shows now, looked up without a request; {} when it refuses, or answers by what it is asked."""
        response = next((r for method, p, r in self._routes if (method, p) == ("GET", path)), None)
        while isinstance(response, list):
            response = response[0]
        return response if isinstance(response, dict) else {}

    def token_requests(self) -> list[dict[str, str]]:
        """The form fields of every sign-in request, parsed rather than searched as text."""
        return [
            {k: v[0] for k, v in parse_qs(r.content.decode(), keep_blank_values=True).items()}
            for r in self.calls("POST", TOKEN_PATH)
        ]

    def graph_calls(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host == "graph.microsoft.com"]

    @staticmethod
    def query(request: httpx.Request) -> dict[str, str]:
        return {k: v[0] for k, v in parse_qs(urlparse(str(request.url)).query, keep_blank_values=True).items()}

    def _issue_token(self, request: httpx.Request) -> httpx.Response:
        if self.token_failure is not None:
            return self.token_failure
        self.tokens_issued += 1
        return json_response({
            "token_type": "Bearer",
            "expires_in": self.token_lifetime_s,
            "ext_expires_in": self.token_lifetime_s,
            "access_token": f"fake-graph-token-{self.tokens_issued}",
        })

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for method, path, response in self._routes:
            if method == request.method and path == self.path_of(request):
                return self._render(response, request)
        self.unrouted.append(f"{request.method} {request.url}")
        return graph_error(404, "itemNotFound", "not stubbed")

    def _render(self, response: object, request: httpx.Request) -> httpx.Response:
        if isinstance(response, list):
            item = response.pop(0) if len(response) > 1 else response[0]
            return self._render(item, request)
        if isinstance(response, httpx.Response):
            return httpx.Response(response.status_code, headers=response.headers, content=response.content)
        if callable(response):
            return response(request)
        return json_response(response)


class _StubAdapter(requests.adapters.BaseAdapter):
    """Lets azure-core's real requests transport talk to the stub."""

    def __init__(self, stub: MicrosoftCloudStub) -> None:
        super().__init__()
        self.stub = stub

    def send(self, request: requests.PreparedRequest, **_: object) -> requests.Response:
        body = request.body or b""
        answer = self.stub(httpx.Request(
            request.method or "GET", request.url or "", headers=dict(request.headers),
            content=body.encode() if isinstance(body, str) else body,
        ))
        response = requests.Response()
        response.status_code = answer.status_code
        response.headers = CaseInsensitiveDict(answer.headers)
        response._content = answer.content
        response.raw = io.BytesIO(answer.content)
        response.encoding = "utf-8"
        response.url = request.url or ""
        response.request = request
        return response

    def close(self) -> None:
        return None


def route_microsoft_http(monkeypatch: pytest.MonkeyPatch, stub: MicrosoftCloudStub, *credential_modules: str) -> None:
    """Point every Graph SDK client, and the credential in each module, at the stub."""

    def _default_client() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(stub))

    monkeypatch.setattr(KiotaClientFactory, "get_default_client", staticmethod(_default_client))
    monkeypatch.setattr("app.sources.client.microsoft.send_safe_middleware.http1_client", _default_client)

    def _credential(**kwargs: str) -> ClientSecretCredential:
        session = requests.Session()
        session.mount("https://", _StubAdapter(stub))
        return ClientSecretCredential(**kwargs, transport=AsyncioRequestsTransport(session=session))

    for module in credential_modules:
        monkeypatch.setattr(f"{module}.ClientSecretCredential", _credential)


def bearer(request: httpx.Request) -> str:
    return request.headers.get("Authorization", "")


class FakeCheckpointStore:
    """In-memory sync points with ArangoDB ``UPDATE`` (merge) semantics. Refuses the values that Neo4j refuses."""

    def __init__(self) -> None:
        self.sync_points: dict[str, dict[str, Any]] = {}
        self.writes: list[tuple[str, dict[str, Any]]] = []
        # Stored nodes ("records/<id>", "recordGroups/<id>") that have an inheritPermissions edge.
        self.inheriting: set[str] = set()

    async def get_sync_point(self, key: str, raise_on_error: bool = False) -> dict[str, Any] | None:
        stored = self.sync_points.get(key)
        return dict(stored) if stored is not None else None

    async def update_sync_point(self, key: str, data: dict[str, Any]) -> None:
        self.writes.append((key, storable(data)))
        self.sync_points.setdefault(key, {}).update(data)

    async def update_sync_point_if(self, key: str, expected: dict[str, Any], data: dict[str, Any]) -> bool:
        stored = self.sync_points.get(key)
        if stored is None or any(stored.get(field) != value for field, value in expected.items()):
            return False
        self.writes.append((key, storable(data)))
        stored.update(data)
        return True

    async def delete_sync_point(self, key: str) -> None:
        self.sync_points.pop(key, None)

    def values_for(self, key_suffix: str) -> dict[str, Any] | None:
        for key, value in self.sync_points.items():
            if key.endswith(key_suffix):
                return value
        return None

    @asynccontextmanager
    async def transaction(self, explicit: bool | None = None) -> AsyncIterator["FakeCheckpointStore"]:
        yield self

    async def execute_in_transaction(self, func, *args, **kwargs) -> object:
        async with self.transaction() as tx_store:
            return await func(tx_store, *args, **kwargs)

    async def get_edges_from_node(self, from_node_id: str, edge_collection: str, *, raise_on_error: bool = False) -> list[dict[str, Any]]:
        if edge_collection == "inheritPermissions" and from_node_id in self.inheriting:
            return [{"_from": from_node_id}]
        return []


class FakeConfigService:
    """The connector's config under its config path; any other key is kept as written (the KV store)."""

    def __init__(self, connector_id: str, config: dict[str, Any]) -> None:
        self.connector_id = connector_id
        self.config = config
        self.values: dict[str, Any] = {}
        self.writes: list[tuple[str, Any]] = []

    async def get_config(self, path: str, default: object = None, **_: object) -> object:
        if path == f"/services/connectors/{self.connector_id}/config":
            return self.config
        return json.loads(json.dumps(self.values[path])) if path in self.values else default

    async def set_config(self, path: str, value: object, **_: object) -> bool:
        self.writes.append((path, value))
        self.values[path] = json.loads(json.dumps(value))
        return True

    async def update_config(self, path: str, mutate: Any, *, default: object = None, **_: object) -> bool:  # noqa: ANN401
        # Through this fake's own set_config, so a test that makes it refuse or raise sees the write do the same.
        updated = mutate(await self.get_config(path, default))
        if inspect.isawaitable(updated):
            updated = await updated
        return True if updated is NO_CHANGE else await self.set_config(path, updated)
    async def compare_and_set_config(self, path: str, expected: object, new: object) -> bool:
        if await self.get_config(path) != expected:
            return False
        return await self.set_config(path, new)


class RecordingNotifications:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def publish_notification(self, **kwargs: object) -> bool:
        """Like the real service: True when the broker took it."""
        self.sent.append(kwargs)
        return True



class FakeRecordsDb:
    """In-memory stand-in for ``DataSourceEntitiesProcessor``.

    Stores what the connector writes and answers its lookups from that store.
    Only the methods the Microsoft connectors call are implemented.
    """

    def __init__(self, org_id: str = "org-1") -> None:
        self.org_id = org_id
        # The licence gate's limit on the connector, as stored on its app.
        self.access_limit: str | None = None
        self.records: dict[str, Any] = {}
        self.unreadable_file_records: set[str] = set()
        self.record_permissions: dict[str, list[Any]] = {}
        self.record_batches: list[list[Any]] = []
        self.record_groups: dict[str, Any] = {}
        self.record_group_permissions: dict[str, list[Any]] = {}
        self.record_group_writes: list[tuple[Any, list[Any] | None]] = []
        self.app_users: list[Any] = []
        self.access_removed: list[str] = []
        self.active_users: list[Any] = []
        self.user_groups: dict[str, list[Any]] = {}
        self.kept_user_groups: list[str] = []
        self.kept_records: list[str] = []
        self.kept_record_groups: list[str] = []
        self.user_group_writes: list[tuple[Any, list[Any]]] = []
        self.fail_group_write: set[str] = set()
        self.deleted_groups: list[str] = []
        self.fail_group_delete: set[str] = set()
        self.removed_members: list[tuple[str, str]] = []
        self.fail_member_removal: set[tuple[str, str]] = set()
        self.deleted: list[str] = []
        self.metadata_updates: list[Any] = []
        self.content_updates: list[Any] = []
        self.permission_updates: list[tuple[Any, list[Any]]] = []
        self.reindexed: list[Any] = []
        # Per record, whether it has an inherit edge, as the last write left it. Every write
        # sets it from the record passed, including a permission update, as the processor does.
        self.inherit_edges: dict[str, bool] = {}
        # The store the processor reads stored edges from (the connector's data store provider).
        self.edge_store: Any = None
        # The trash, by external id, when a test models it (``keep_trash``): a delete moves the record here, marked
        # deleted by the connector, and lookups still find it. None: a delete removes the record, as before.
        self.trash: dict[str, Any] | None = None
        self.keep_trashed_groups = False

    def keep_trash(self, *, keep_groups: bool = False) -> None:
        """Model the processor's trash: a delete keeps the record, deleted by the connector; a full write
        (``on_new_records``) or a content update restores one the connector deleted, and nothing else does.
        With ``keep_groups``, a deleted record group with records in the trash is kept too, marked
        ``is_deleted_at_source``, as the processor keeps it; a write of the group clears the mark."""
        self.trash = {}
        self.keep_trashed_groups = keep_groups

    def _remove(self, external_id: str) -> Any:  # noqa: ANN401
        record = self.records.pop(external_id)
        self.record_permissions.pop(external_id, None)
        if self.trash is not None:
            from app.config.constants.arangodb import DeleteSource

            self.trash[external_id] = record.model_copy(
                update={"is_deleted": True, "delete_source": DeleteSource.CONNECTOR}
            )
        return record

    def _stays_in_trash(self, record: Any) -> bool:  # noqa: ANN401
        """Whether a write of ``record`` leaves it in the trash, as the processor's does; else it is restored."""
        from app.config.constants.arangodb import DeleteSource

        trashed = (self.trash or {}).get(record.external_record_id)
        if trashed is None:
            return False
        if trashed.delete_source != DeleteSource.CONNECTOR:
            return True
        del self.trash[record.external_record_id]
        self.__dict__.setdefault("restored", []).append(record.external_record_id)
        return False

    def add_active_user(self, email: str) -> None:
        self.active_users.append(type("ActiveUser", (), {"email": email})())

    def seed_record(self, record: Record, permissions: list[Any] | None = None) -> None:
        self.records[record.external_record_id] = record
        self.record_permissions[record.external_record_id] = list(permissions or [])

    def by_name(self, name: str) -> Record:
        matches = [r for r in self.records.values() if r.record_name == name]
        assert len(matches) == 1, f"expected one record named {name!r}, found {len(matches)}"
        return matches[0]

    async def skips_permission_writes(self, connector_id: str | None) -> bool:
        return False  # licensed: the licence gate has its own tests

    async def get_record_by_external_id(
        self, connector_id: str, external_record_id: str, *, raise_on_error: bool = False,
    ) -> Record | None:
        """A base ``Record`` rebuilt from the stored node, as both graph providers return it.

        No file-only fields (``quick_xor_hash``, ``path``, ``is_file``); those come
        from ``get_file_record_by_id``.
        """
        from app.models.entities import Record

        stored = self.records.get(external_record_id)
        if stored is None:
            stored = (self.trash or {}).get(external_record_id)
        if stored is None:
            return None
        return Record.from_arango_base_record(stored.to_arango_base_record())

    async def get_records_by_parent(self, connector_id: str, parent_external_record_id: str, record_type: str | None = None) -> list[Record]:
        """Children as base ``Record`` objects, the way ``Record.from_arango_base_record`` builds them.

        Production returns no subclass fields (no ``is_file``), so neither does this.
        """
        from app.models.entities import Record

        children = []
        for stored in self.records.values():
            if stored.parent_external_record_id != parent_external_record_id or not is_live_record(stored):
                continue
            stored_type = getattr(stored.record_type, "value", stored.record_type)
            if record_type and stored_type != record_type:
                continue
            children.append(Record.model_validate(stored.model_dump(include=set(Record.model_fields))))
        return children

    async def get_file_record_by_id(self, record_id: str) -> FileRecord | None:
        """A ``FileRecord`` rebuilt from the file and record nodes; None when no file node exists.

        A read that fails raises ``GraphQueryError``, as both providers do.
        """
        from app.exceptions.graph_db_exceptions import GraphQueryError
        from app.models.entities import FileRecord

        if record_id in self.unreadable_file_records:
            raise GraphQueryError(f"database unavailable for file record {record_id}")
        stored = next((r for r in self.records.values() if r.id == record_id), None)
        if not isinstance(stored, FileRecord):
            return None
        return FileRecord.from_arango_record(stored.to_arango_record(), stored.to_arango_base_record())

    async def on_new_records(
        self,
        records_with_permissions: list[tuple[Any, list[Any]]],
        *,
        replace_permissions: bool = False,
        report: bool = False,
        sent_again_if_failed: bool = False,
    ) -> SavedRecords | None:
        del replace_permissions
        self.record_batches.append([rec for rec, _ in records_with_permissions])
        saved: list[Any] = []
        for record, permissions in records_with_permissions:
            if self._stays_in_trash(record):
                continue
            saved.append(record)
            self.records[record.external_record_id] = record
            self.record_permissions[record.external_record_id] = list(permissions)
            self.inherit_edges[record.external_record_id] = bool(record.inherit_permissions)
        return SavedRecords(saved=saved, quarantined=[]) if report else None

    async def on_record_metadata_update(self, record: Record, *, content_follows: bool = False) -> None:
        self.metadata_updates.append(record)
        if record.external_record_id in (self.trash or {}):
            return  # a metadata update leaves a record in the trash
        self.records[record.external_record_id] = record
        self.inherit_edges[record.external_record_id] = bool(record.inherit_permissions)

    async def on_record_content_update(self, record: Record) -> None:
        self.content_updates.append(record)
        if self._stays_in_trash(record):
            return
        self.records[record.external_record_id] = record

    async def on_updated_record_permissions(self, record: Record, permissions: list[Any]) -> None:
        self.permission_updates.append((record, list(permissions)))
        self.record_permissions[record.external_record_id] = list(permissions)
        self.inherit_edges[record.external_record_id] = bool(record.inherit_permissions)

    async def inheritance_when_unreadable(
        self, collection: str, stored_id: str | None, *, raise_on_error: bool = False, written_back: bool = True,
    ) -> bool:
        """Whether the stored node has an inherit edge, read from the edge store as the processor
        does; without one, from the flag the node was saved with. A stand-in always has one: the store
        hangs it in the record group of what was written under it."""
        if not stored_id:
            return False
        if any(record.id == stored_id and record.is_placeholder for record in self.records.values()):
            return True
        if self.edge_store is not None:
            return bool(await self.edge_store.get_edges_from_node(f"{collection}/{stored_id}", "inheritPermissions"))
        stored = (
            self.record_groups.values() if collection == "recordGroups" else self.records.values()
        )
        node = next((n for n in stored if getattr(n, "id", None) == stored_id), None)
        return bool(node is not None and getattr(node, "inherit_permissions", False))

    async def get_roles_on_record(self, record_id: str) -> tuple[dict[str, str], dict[str, str]]:
        """The people (by lowercased email) and groups (by source id) with a stored grant on the record, and their roles."""
        stored = next((e for e, r in self.records.items() if r.id == record_id), None)
        people: dict[str, str] = {}
        groups: dict[str, str] = {}
        for grant in self.record_permissions.get(stored, []):
            if grant.entity_type.value == "USER":
                people[grant.email.lower()] = grant.type.value
            elif grant.entity_type.value == "GROUP":
                groups[grant.external_id] = grant.type.value
        return people, groups

    async def on_record_deleted(self, record_id: str, **_: object) -> None:
        self.deleted.append(record_id)
        for external_id, record in list(self.records.items()):
            if record.id == record_id:
                self._remove(external_id)

    async def on_records_deleted_cascade(self, record_ids: list[str], connector_id: str,
                                         cascade_children: bool = True, **_: object) -> dict:
        """Deletes the records and, with ``cascade_children``, everything stored under them."""
        doomed = {r.external_record_id for r in self.records.values() if r.id in record_ids}
        while cascade_children:
            children = {r.external_record_id for r in self.records.values()
                        if r.parent_external_record_id in doomed and r.external_record_id not in doomed}
            if not children:
                break
            doomed |= children
        for external_id in doomed:
            record = self._remove(external_id)
            self.deleted.append(record.id)
        return {"success": True}

    async def get_records_by_status(self, connector_id: str, status_filters: list[str] | None,
                                    limit: int | None = None, after_key: str | None = None,
                                    **_: object) -> list[Record]:
        """The connector's live records ordered by id, a page at a time, as base ``Record`` objects."""
        from app.models.entities import Record

        rows = sorted((r for r in self.records.values() if is_live_record(r)), key=lambda r: r.id)
        if after_key is not None:
            rows = [r for r in rows if r.id > after_key]
        return [Record.from_arango_base_record(r.to_arango_base_record()) for r in rows[:limit]]

    async def get_records_in_record_group(self, connector_id: str, external_group_id: str, limit: int,
                                          after_key: str | None = None, **_: object) -> list[Record]:
        """The group's live records ordered by id, a page at a time, as base ``Record`` objects."""
        from app.models.entities import Record

        rows = sorted((r for r in self.records.values()
                       if r.external_record_group_id == external_group_id and is_live_record(r)), key=lambda r: r.id)
        if after_key is not None:
            rows = [r for r in rows if r.id > after_key]
        return [Record.from_arango_base_record(r.to_arango_base_record()) for r in rows[:limit]]

    async def get_nodes_by_filters(self, collection: str, filters: dict[str, Any], **_: object) -> list[dict[str, Any]]:
        """Stored record groups matching ``connectorId``, ``groupType`` and ``parentExternalGroupId``; no other
        collection is stored as nodes."""
        if collection != "recordGroups":
            return []
        return [
            {"externalGroupId": group.external_group_id, "webUrl": group.web_url,
             "isDeletedAtSource": group.is_deleted_at_source}
            for group in self.record_groups.values()
            if group.connector_id == filters.get("connectorId", group.connector_id)
            and getattr(group.group_type, "value", group.group_type) == filters.get("groupType", group.group_type)
            and group.parent_external_group_id == filters.get("parentExternalGroupId", group.parent_external_group_id)
        ]

    async def on_record_group_deleted(self, external_group_id: str, connector_id: str, **_: object) -> bool:
        """Deletes the group with the groups below it (a site's libraries) and their records."""
        doomed = {external_group_id}
        while children := {g.external_group_id for g in self.record_groups.values()
                           if g.parent_external_group_id in doomed} - doomed:
            doomed |= children
        for external_id, record in list(self.records.items()):
            if record.external_record_group_id in doomed:
                self._remove(external_id)
                self.deleted.append(record.id)
        in_trash = any(r.external_record_group_id in doomed for r in (self.trash or {}).values())
        for group_id in doomed:
            if self.keep_trashed_groups and in_trash and group_id in self.record_groups:
                self.record_groups[group_id] = self.record_groups[group_id].model_copy(
                    update={"is_deleted_at_source": True})
            else:
                self.record_groups.pop(group_id, None)
        return True

    async def on_new_record_groups(self, groups: list[tuple[Any, list[Any] | None]]) -> None:
        """Like the real processor: ``None`` grants are unknown and keep the stored ones, ``[]`` removes them."""
        for group, permissions in groups:
            self.record_group_writes.append((group, permissions))
            stored = self.record_groups.get(group.external_group_id)
            if stored is not None:
                group.id = stored.id
            self.record_groups[group.external_group_id] = group
            if permissions is not None:
                self.record_group_permissions[group.external_group_id] = list(permissions)

    async def get_record_group_by_external_id(self, connector_id: str, external_id: str) -> object | None:
        return self.record_groups.get(external_id)

    async def delete_edges_between_collections(
        self, from_id: str, from_collection: str, edge_collection: str, to_collection: str, connector_id: str | None = None,
    ) -> None:
        """Noted, not modelled: the fake keeps no edges."""
        self.__dict__.setdefault("deleted_edges", []).append((from_id, from_collection, edge_collection, to_collection, connector_id))

    async def on_new_app_users(self, users: list[Any]) -> None:
        self.app_users.extend(users)

    async def get_all_app_users(self, connector_id: str, **_: object) -> list[Any]:
        return list(self.app_users)

    async def get_app_user_links(self, connector_id: str) -> list[Any]:
        return list(self.app_users)

    def source_accounts(self, connector_id: str, *, deleted_users: Any = None) -> Any:  # noqa: ANN401
        """A new one per connector, as a new process starts with nothing loaded."""
        return SourceAccounts(self, connector_id, FakeConfigService(connector_id, {}), logging.getLogger("t"),
                              deleted_users=deleted_users)

    async def get_user_by_email(self, email: str, **_: object) -> object | None:
        from types import SimpleNamespace

        return next((SimpleNamespace(id=u.id, email=u.email) for u in self.app_users
                     if (u.email or "").lower() == email.lower()), None)

    async def remove_user_access_to_connector(self, connector_id: str, user_email: str) -> int:
        self.access_removed.append(user_email.lower())
        return 0

    async def withdraw_app_user_access(self, connector_id: str, users: list[Any]) -> None:
        gone = {u.source_user_id for u in users}
        self.app_users = [u for u in self.app_users if u.source_user_id not in gone]

    async def withdraw_reported_unusable(self, connector_id: str, source_ids: set[str]) -> None:
        # As DataSourceEntitiesProcessor: the stored links whose account the source reported unusable.
        gone = [u for u in await self.get_app_user_links(connector_id) if u.source_user_id in source_ids]
        if gone:
            await self.withdraw_app_user_access(connector_id, gone)

    async def get_all_active_users(self, *, raise_on_error: bool = False) -> list[Any]:
        return list(self.active_users)

    def full_sync_running(self, connector_id: str) -> bool:
        return False

    async def get_access_limit(self, connector_id: str) -> str | None:
        return self.access_limit

    def note_kept_records(self, connector_id: str, record_ids: list[str]) -> None:
        self.kept_records.extend(record_ids)

    async def note_kept_record_group(self, connector_id: str, external_group_id: str) -> None:
        self.kept_record_groups.append(external_group_id)

    async def note_kept_user_group(self, connector_id: str, external_group_id: str) -> None:
        self.kept_user_groups.append(external_group_id)

    async def get_all_user_groups(self, connector_id: str, *, raise_on_error: bool = False) -> list[Any]:
        from types import SimpleNamespace

        return [SimpleNamespace(source_user_group_id=k) for k in self.user_groups]

    def note_kept_user_groups(self, connector_id: str, groups: list[Any]) -> None:
        self.kept_user_groups.extend(g.source_user_group_id for g in groups)

    async def on_new_user_groups(self, groups: list[tuple[Any, list[Any]]]) -> None:
        # Like the real processor: a write that fails raises, and none of the batch is saved.
        for group, _ in groups:
            if group.source_user_group_id in self.fail_group_write:
                raise RuntimeError(f"database unavailable saving group {group.source_user_group_id}")
        for group, members in groups:
            self.user_group_writes.append((group, list(members)))
            self.user_groups[group.source_user_group_id] = [m.email for m in members]

    async def get_user_group_by_external_id(
        self, connector_id: str, external_id: str, *, raise_on_error: bool = False,
    ) -> object | None:
        from types import SimpleNamespace

        return SimpleNamespace(source_user_group_id=external_id) if external_id in self.user_groups else None

    async def on_user_group_deleted(self, external_group_id: str, connector_id: str) -> bool:
        # Like the real processor: a delete that fails raises.
        if external_group_id in self.fail_group_delete:
            raise RuntimeError(f"database unavailable deleting group {external_group_id}")
        self.deleted_groups.append(external_group_id)
        self.user_groups.pop(external_group_id, None)
        return True

    async def on_user_group_member_removed(self, external_group_id: str, user_email: str, connector_id: str) -> bool:
        # Like the real processor: a delete that fails raises; False only when the
        # user or the membership isn't stored, so there was nothing to remove.
        if (external_group_id, user_email) in self.fail_member_removal:
            raise RuntimeError(f"database unavailable removing {user_email} from group {external_group_id}")
        members = self.user_groups.get(external_group_id, [])
        if user_email not in members:
            return False
        members.remove(user_email)
        self.removed_members.append((external_group_id, user_email))
        return True

    async def reindex_existing_records(self, records: list[Any], **_: object) -> None:
        self.reindexed.extend(records)
