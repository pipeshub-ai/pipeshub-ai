"""The push routes, through the connectors service's own app.

The binding (``credentials.bind``), the writer and the stores are fakes behind their real signatures;
authentication, the flag gate, the decoder, the places and the answers are the real ones.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import threading
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import httpx
import jwt
import pytest
from fastapi import HTTPException
from jsonschema import Draft4Validator

import app.edition_config  # noqa: F401
from app import connectors_main, edition_services
from app.api.middlewares import auth as auth_module
from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from app.api.middlewares.ingest_scope import INGEST_SCOPE
from app.config.constants.service import config_node_constants
from app.connectors.sources.custom_source import (
    contract,
    credentials,
    entrance,
    entries,
    router,
    rules,
)
from app.connectors.sources.custom_source.model import (
    IngestContext,
    LedgerRow,
    Outcome,
    Problem,
    Warn,
)
from app.connectors.sources.custom_source.places import Caps, Places, PlacesBusy
from app.connectors.sources.custom_source.upload_storage import (
    StorageBusy,
    StorageRejected,
)
from app.connectors.sources.custom_source.writer import RequestRefused
from app.services.featureflag.config.config import CONFIG
from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY
from app.services.graph_db.ingest_rows import DetailsRow, Page
from tests.support.eventually import until
from tests.support.log_capture import failure_line
from tests.support.openapi_spec import openapi_spec
from tests.support.schema_config import SchemaConfig
from tests.unit.connectors.sources.custom_source.test_sweep import Store, own_app

REAL_BIND = credentials.bind

ORG, OTHER_ORG = "64b0000000000000000000a1", "64b0000000000000000000b2"
SOURCE = "conn-crm"
if TYPE_CHECKING:
    from collections.abc import AsyncIterator

BASE = f"/api/v1/connectors/{SOURCE}/ingest"
SECRET = "router-test-jwt-secret-0123456789abcdef"
ACCESS = {"version": 1, "inheritFrom": "none", "grants": [{"type": "user", "email": "dana@acme.com"}]}
NOTE = {"id": "note-1", "version": 1, "title": "Hello",
        "content": {"mimeType": "text/plain", "text": "My first note"}, "access": ACCESS}


def matches_spec(component: str, value: object) -> None:
    def json_schema(node: object) -> object:
        if isinstance(node, list):
            return [json_schema(n) for n in node]
        if not isinstance(node, dict):
            return node
        out = {k: json_schema(v) for k, v in node.items() if k != "nullable"}
        # OpenAPI 3.0 honours `nullable` only beside a `type`.
        return {"anyOf": [out, {"type": "null"}]} if node.get("nullable") is True and "type" in node else out

    root = {"components": {"schemas": json_schema(openapi_spec()["components"]["schemas"])},
            "$ref": f"#/components/schemas/{component}"}
    Draft4Validator(root).validate(value)


class Graph:
    """The few reads the routes make. It ignores org on a read by id, as some stores do: the routes filter."""

    def __init__(self) -> None:
        self.apps = [{"id": SOURCE, "orgId": ORG, "isActive": True, "ingestTotals": json.dumps({"items": 3})}]
        self.records: list[dict] = []
        self.documents: dict[str, list[dict]] = {}
        self.statuses: dict[str, int] = {"COMPLETED": 2, "QUEUED": 1, "PAUSED": 3, "IN_PROGRESS": 1, "FAILED": 1, "EMPTY": 5}
        self.stats_calls = 0
        self.stats_ok = True
        self.open: list[str] = []

    async def get_documents_paginated(self, collection, *, limit, filters, sort_field, after_key, raise_on_error,
                                      return_fields=None) -> list:
        assert collection == "records" and sort_field == "_key" and raise_on_error
        found = sorted(
            ({"_key": r["id"], **r} for r in self.records
             if all(r.get(k) == v for k, v in filters.items()) and r["id"] > (after_key or "")),
            key=lambda r: r["_key"],
        )
        return found[:limit]

    async def get_nodes_by_field_in(self, collection, field, values, return_fields=None, *, raise_on_error=False) -> list:
        assert raise_on_error, "a failed read must not look like an absent source or record"
        found = {"apps": self.apps, "records": self.records}.get(collection, self.documents.get(collection, []))
        return [dict(d) for d in found if d.get("id" if field == "_key" else field) in values]

    async def get_nodes_by_filters(self, collection: str, filters: dict, *_: object, **__: object) -> list[dict]:
        """As the stores answer: the documents that match every filter; none unless a test put some in."""
        return [dict(d) for d in self.documents.get(collection, []) if all(d.get(k) == v for k, v in filters.items())]

    async def count_connector_records_by_status(self, connector_id, statuses) -> dict:
        self.stats_calls += 1
        assert connector_id == SOURCE
        if not self.stats_ok:
            raise RuntimeError("store unreachable")
        return {status: n for status, n in self.statuses.items() if status in statuses}

    async def begin_transaction(self, read, write, explicit=None) -> str:
        assert write == [] and explicit is True
        self.open.append("tx")
        return "tx"

    async def rollback_transaction(self, tx) -> None:
        self.open.remove(tx)


class Rows:
    """``IngestRows`` reads, over a list."""

    def __init__(self) -> None:
        self.rows: list[LedgerRow] = []
        self.details: dict[str, DetailsRow] = {}

    def add(self, entity: str, external_id: str, *, org: str = ORG, source: str = SOURCE, **more: object) -> LedgerRow:
        row = LedgerRow(org, source, rules.internal_id(org, source, entity, external_id), entity, external_id,
                        **{"state": "live", "updated_at": 1_700_000_000_000, **more})
        self.rows.append(row)
        return row

    async def read_rows(self, tx, org_id, connector_id, ids) -> dict:
        return {r.id: r for r in self.rows if (r.org_id, r.connector_id) == (org_id, connector_id) and r.id in ids}

    async def read_details(self, tx, org_id, connector_id, ids) -> dict:
        return {i: d for i, d in self.details.items() if (d.org_id, d.connector_id) == (org_id, connector_id) and i in ids}

    async def page_problems(self, org_id, connector_id, after, limit) -> Page:
        found = sorted(
            (r for r in self.rows if (r.org_id, r.connector_id) == (org_id, connector_id) and r.id > (after or "")
             and r.state != "deleted" and (r.problem or r.access_state == "unresolved")),
            key=lambda r: r.id,
        )
        return Page(tuple(found[:limit]), found[limit - 1].id if len(found) > limit else None)

    async def page(self, org_id, connector_id, entity, after, limit) -> Page:
        assert limit >= 1
        found = sorted(
            (r for r in self.rows
             if (r.org_id, r.connector_id, r.entity) == (org_id, connector_id, entity) and r.id > (after or "")),
            key=lambda r: r.id,
        )
        return Page(tuple(found[:limit]), found[limit - 1].id if len(found) > limit else None)


class Writer:
    """Answers ``applied`` for everything, unless a test says otherwise. Keeps what it was given."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.answer = None
        # No full sync is kept: what ``GET /`` reads where there can be one.
        self.rows = SimpleNamespace(list_sessions=AsyncMock(return_value=[]))

    @asynccontextmanager
    async def writing(self):  # noqa: ANN201
        yield SimpleNamespace(txn="tx")

    async def _write(self, method, ctx, changes, deadline) -> list:
        self.calls.append((method, ctx, list(changes), deadline))
        if self.answer is not None:
            return await self.answer(method, changes)
        return [self.applied(method, change) for change in changes]

    @staticmethod
    def applied(method, change) -> Outcome:
        if method == "change_access":
            parts = {"access": "applied"}
        elif method == "delete" or change.entity == "group":
            parts = {"result": "applied"}
        else:
            parts = {"content": None if change.content is not None and type(change.content).__name__ == "Unset"
                     else "applied",
                     "access": "applied"}
        return Outcome(0, change.entity, change.external_id, **parts)

    async def apply(self, ctx, changes, guard=None, *, deadline=None) -> list:
        return await self._write("apply", ctx, changes, deadline)

    async def delete(self, ctx, targets, guard=None, *, deadline=None) -> list:
        return await self._write("delete", ctx, targets, deadline)

    async def change_access(self, ctx, changes, guard=None, *, deadline=None) -> list:
        return await self._write("change_access", ctx, changes, deadline)


class Config(SchemaConfig):
    def __init__(self) -> None:
        super().__init__(
            {config_node_constants.SECRET_KEYS.value: {"jwtSecret": SECRET, "scopedJwtSecret": SECRET[::-1]}},
            flags={CONFIG.ENABLE_CUSTOM_SOURCES: True},
        )


def token(scope: str = INGEST_SCOPE) -> str:
    claims = {"userId": "ingest-client", "client_id": "ingest-client", "orgId": ORG, "tokenType": "oauth",
              "iss": "https://issuer.invalid", "scope": scope, "exp": 4_000_000_000}
    return jwt.encode(claims, SECRET, algorithm="HS256")


class World:
    def __init__(self) -> None:
        self.graph, self.rows, self.writer, self.config = Graph(), Rows(), Writer(), Config()
        self.context = IngestContext(ORG, SOURCE, "service-user", "ingest-client", "req-1",
                                     frozenset({"combineAll"}))
        self.refusal: HTTPException | None = None
        self.bound: list[str] = []

    async def bind(self, request, connector_id) -> IngestContext:
        self.bound.append(connector_id)
        if self.refusal is not None:
            raise self.refusal
        return self.context

    async def send(self, method: str, path: str = "", *, body: object = None, content: bytes | None = None,
                   headers: dict | None = None, auth: str | None = None) -> httpx.Response:
        sent = {"Authorization": f"Bearer {auth if auth is not None else token()}"}
        if body is not None:
            content = json.dumps(body).encode()
        if content is not None:
            sent["Content-Type"] = "application/json"
        transport = httpx.ASGITransport(app=connectors_main.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, BASE + path, content=content, headers={**sent, **(headers or {})})

    async def post(self, path: str, body: object, **more: object) -> httpx.Response:
        return await self.send("POST", path, body=body, **more)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    world = World()
    service = connectors_main.app
    container = MagicMock()
    container.config_service.return_value = world.config
    monkeypatch.setattr(service, "container", container, raising=False)
    for name in ("get_initialized_container", "ensure_org_context"):
        if dependency := getattr(connectors_main, name, None):
            monkeypatch.setitem(service.dependency_overrides, dependency, lambda: None)
    monkeypatch.setattr(service.state, "graph_provider", world.graph, raising=False)
    monkeypatch.setattr(service.state, "custom_source_writer", world.writer, raising=False)
    monkeypatch.setattr(service.state, "custom_source_push", None, raising=False)
    monkeypatch.setattr(router, "ingest_rows_for", lambda provider: world.rows)
    # The waiting rows: entry ids of the source that are to be sent again, per organization and source.
    world.ready = {}

    async def ready(_graph: object, org_id: str, connector_id: str, after: str | None, limit: int) -> list[str]:
        return [i for i in sorted(world.ready.get((org_id, connector_id), ())) if i > (after or "")][:limit]

    async def resend_needed(_graph: object, org_id: str, connector_id: str) -> int:
        return len(world.ready.get((org_id, connector_id), ()))

    monkeypatch.setattr(router.problems, "_ready", ready)
    monkeypatch.setattr(router.problems, "resend_needed", resend_needed)
    monkeypatch.setattr(auth_module, "fetch_caller_role",
                        AsyncMock(return_value=CallerRole(CallerRoleStatus.VALID, "admin")))
    monkeypatch.setattr(router.credentials, "bind", world.bind)
    return world


def reason(response: httpx.Response) -> tuple[int, str]:
    return response.status_code, response.json()["detail"]["reasonCode"]


# ---------------------------------------------------------------- GET /


async def test_a_new_source_says_what_it_can_do(world: World) -> None:
    answer = await world.send("GET")

    assert answer.status_code == 200, answer.text
    body = answer.json()
    matches_spec("IngestSource", body)
    assert body["state"] == "active" and body["openSession"] is None and body["resendNeeded"] == 0
    assert body["capabilities"] == {"groups": False, "orgGrants": False, "fullSync": False, "listFiles": False,
                                    "attributes": True, "attributeFilters": False, "uploads": False, "combineAll": True}
    assert {k: v for k, v in body["counts"].items() if k != "at"} == {"live": 3, "indexed": 2, "indexing": 5, "failed": 1}
    assert body["limits"]["requestBytes"] == contract.LIMITS["requestBytes"]
    assert body["limits"]["fileBytes"] == 30 * 1024 * 1024
    assert "itemsPerSource" not in body["limits"] and "resyncRequired" not in body


@pytest.mark.parametrize("granted", [frozenset(), frozenset({"groups", "orgGrants", "combineAll"})])
async def test_a_capability_is_only_said_of_routes_the_app_has(
    world: World, monkeypatch: pytest.MonkeyPatch, granted: frozenset[str],
) -> None:
    monkeypatch.setattr(router.UploadStorage, "sign", AsyncMock(return_value={}))
    world.graph.apps[0]["orgGrantsAllowed"] = True
    world.context = replace(world.context, capabilities=granted)
    registered = {route.path for route in connectors_main.app.routes}
    mounted = "/api/v1/connectors/{connectorId}/ingest"
    declared = openapi_spec()["components"]["schemas"]["IngestCapabilities"]["properties"]

    said = (await world.send("GET")).json()["capabilities"]

    assert set(said) == set(router.CAPABILITY_ROUTES) == set(declared)
    for name, routes in router.CAPABILITY_ROUTES.items():
        built = all(mounted + route in registered for route in routes)
        edition = name not in ("groups", "orgGrants", "combineAll") or name in granted
        # A list file needs a field that names it, not only the upload routes.
        taken = name != "listFiles" or not {"grantsRef", "membersRef"} & set(contract.RESERVED_FIELDS)
        # The session routes are there to say that a full sync is not offered.
        # A person is not shown an attribute, and cannot ask about one yet.
        offered = name not in ("fullSync", "attributeFilters")
        assert said[name] is (built and edition and taken and offered), name


async def test_the_source_s_own_settings_are_answered(world: World) -> None:
    world.graph.apps[0] |= {"isActive": False, "ingestItemLimit": 5, "resyncRequired": True, "restoreId": "r-1",
                            "orgGrantsAllowed": True, "ingestTotals": {"items": 4}}
    world.context = replace(world.context, capabilities=frozenset({"groups", "orgGrants"}))
    settings = await world.config.get_config(PLATFORM_SETTINGS_KEY)
    world.config._nodes[PLATFORM_SETTINGS_KEY] = {**settings, "fileUploadMaxSizeBytes": 1234}

    body = (await world.send("GET")).json()

    matches_spec("IngestSource", body)
    assert (body["state"], body["resyncRequired"], body["restoreId"]) == ("paused", True, "r-1")
    assert (body["counts"]["live"], body["limits"]["itemsPerSource"], body["limits"]["fileBytes"]) == (4, 5, 1234)
    assert body["capabilities"]["groups"] and body["capabilities"]["orgGrants"]
    assert not body["capabilities"]["combineAll"]


async def test_counts_are_worked_out_at_most_once_a_minute(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    first = (await world.send("GET")).json()["counts"]
    world.graph.statuses = {"COMPLETED": 9}
    assert (await world.send("GET")).json()["counts"] == first
    assert world.graph.stats_calls == 1

    monkeypatch.setattr(router, "COUNTS_SECONDS", 0)
    # The old counts are answered at once; the new ones are ready for the next question.
    assert (await world.send("GET")).json()["counts"]["indexed"] == 2
    for _ in range(100):
        if (await world.send("GET")).json()["counts"]["indexed"] == 9:
            return
    pytest.fail("the counts were never refreshed")


async def test_counts_that_cannot_be_read_are_not_zero(world: World) -> None:
    world.graph.stats_ok = False
    answer = await world.send("GET")
    assert reason(answer) == (503, "server_busy") and answer.headers["Retry-After"]


async def test_a_file_limit_that_cannot_be_read_is_not_guessed(world: World) -> None:
    read = world.config.get_config

    async def failing(key, *args, **kwargs) -> object:
        if key == PLATFORM_SETTINGS_KEY and kwargs.get("raise_on_error"):
            raise RuntimeError("store unreachable")
        return await read(key, *args, **kwargs)

    world.config.get_config = failing
    assert reason(await world.send("GET")) == (503, "server_busy")


# ---------------------------------------------------------------- pushes


async def test_the_first_push(world: World) -> None:
    containers = await world.post("/containers", {"containers": [
        {"id": "deals", "name": "Deals", "version": 1, "access": ACCESS}]})
    items = await world.post("/items", {"items": [NOTE]})

    assert containers.status_code == items.status_code == 200, (containers.text, items.text)
    matches_spec("IngestPartsAnswer", containers.json())
    matches_spec("IngestPartsAnswer", items.json())
    assert containers.json() == {"failed": 0, "resendNeeded": 0, "results": [
        {"index": 0, "entity": "container", "id": "deals", "content": "applied", "access": "applied"}]}
    assert items.json() == {"failed": 0, "resendNeeded": 0, "results": [
        {"index": 0, "entity": "item", "id": "note-1", "content": "applied", "access": "applied",
         "recordId": rules.internal_id(ORG, SOURCE, "item", "note-1")}]}
    (method, ctx, changes, deadline), = world.writer.calls[1:]
    assert method == "apply" and ctx is world.context
    assert [c.external_id for c in changes] == ["note-1"]
    assert 20 < deadline - time.monotonic() <= 25


async def test_the_same_push_twice_answers_the_same_shape(world: World) -> None:
    first = await world.post("/items", {"items": [NOTE]})
    second = await world.post("/items", {"items": [NOTE]})
    assert first.json() == second.json()


async def test_refused_entries_keep_their_place_and_are_counted(world: World) -> None:
    async def answer(method, changes) -> list:
        return [
            Outcome(0, "item", "a", content="applied", access="applied", warnings=(Warn("email_pending", "new@acme.com"),)),
            Outcome(0, "item", "c", error=Problem("invalid_entry", False, {"field": "access.grants"})),
            Outcome(0, "item", "d", error=Problem("not_processed", True)),
        ]

    world.writer.answer = answer
    entries = [{**NOTE, "id": "a"}, {**NOTE, "id": "b", "colour": "red"}, {**NOTE, "id": "c"}, {**NOTE, "id": "d"}]

    body = (await world.post("/items", {"items": entries})).json()

    matches_spec("IngestPartsAnswer", body)
    assert body["failed"] == 3 == sum("error" in r for r in body["results"])
    assert [(r["index"], r["id"]) for r in body["results"]] == [(0, "a"), (1, "b"), (2, "c"), (3, "d")]
    assert [c.external_id for c in world.writer.calls[0][2]] == ["a", "c", "d"]
    ok, unknown, rule, late = body["results"]
    assert ok["warnings"] == [{"code": "email_pending", "ref": "new@acme.com"}]
    assert unknown["error"]["fieldErrors"][0]["field"] == "colour" and "recordId" not in unknown
    assert rule["error"] == {"code": "invalid_entry", "message": router.ENTRY_MESSAGES["invalid_entry"],
                             "retryable": False,
                             "fieldErrors": [{"field": "access.grants",
                                              "message": router.ENTRY_MESSAGES["invalid_entry"]}]}
    assert late["error"]["retryable"] and late["error"]["retryAfterSeconds"] == 1


async def test_a_request_with_nothing_to_write_does_not_need_the_writer(world: World) -> None:
    connectors_main.app.state.custom_source_writer = None
    body = (await world.post("/items", {"items": [{"id": "a"}]})).json()
    assert body["failed"] == 1
    assert reason(await world.post("/items", {"items": [NOTE]})) == (503, "server_busy")


async def test_groups_are_answered_by_the_writer(world: World) -> None:
    answer = await world.post("/groups", {"groups": [
        {"id": "sales", "name": "Sales", "version": 1, "members": ["omar@acme.com"]}]})
    matches_spec("IngestResultAnswer", answer.json())
    assert answer.json()["results"] == [{"index": 0, "entity": "group", "id": "sales", "result": "applied"}]


async def test_item_access_and_delete(world: World) -> None:
    access = await world.post("/items/access", {"items": [{"id": "note-1", "access": {**ACCESS, "version": 2}}]})
    delete = await world.post("/delete", {"deletes": [{"entity": "item", "id": "note-1", "version": 2}]})

    matches_spec("IngestPartsAnswer", access.json())
    matches_spec("IngestResultAnswer", delete.json())
    assert access.json()["results"][0]["access"] == "applied" and "content" not in access.json()["results"][0]
    assert delete.json() == {"failed": 0, "resendNeeded": 0, "results": [
        {"index": 0, "entity": "item", "id": "note-1", "result": "applied"}]}
    assert [call[0] for call in world.writer.calls] == ["apply", "delete"]


@pytest.mark.parametrize("path", ["/items/access", "/access/changes", "/delete", "/status"])
async def test_urgent_bodies_are_smaller(world: World, path: str) -> None:
    answer = await world.send("POST", path, content=b" " * (contract.LIMITS["urgentRequestBytes"] + 1))
    assert reason(answer) == (413, "body_too_large")
    assert answer.json()["detail"]["details"] == {"limit": "urgentRequestBytes",
                                                  "max": contract.LIMITS["urgentRequestBytes"]}


async def test_restore_flags_are_on_every_push_answer(world: World) -> None:
    world.graph.apps[0] |= {"resyncRequired": True, "restoreId": "r-1"}
    body = (await world.post("/items", {"items": [NOTE]})).json()
    assert (body["resyncRequired"], body["restoreId"]) == (True, "r-1")


# ---------------------------------------------------------------- refusing a whole request


@pytest.mark.parametrize(("content", "headers", "expected"), [
    (b"{", {}, (400, "invalid_request")),
    (b'{"items": []}', {"Content-Type": "text/plain"}, (415, "unsupported_media_type")),
    (b'{"items": []}', {"Content-Encoding": "gzip"}, (415, "unsupported_media_type")),
    (b" " * (8 * 1024 * 1024 + 1), {}, (413, "body_too_large")),
], ids=["not json", "not the media type", "compressed", "too large"])
async def test_a_bad_body_writes_nothing(world: World, content: bytes, headers: dict, expected: tuple) -> None:
    answer = await world.send("POST", "/items", content=content, headers=headers)
    assert reason(answer) == expected
    assert world.writer.calls == []


async def test_a_body_sent_in_pieces_is_cut_off_at_the_limit(world: World) -> None:
    sent = []

    async def pieces() -> AsyncIterator[bytes]:
        for _ in range(20):
            sent.append(1)
            yield b" " * (1024 * 1024)

    answer = await world.send("POST", "/items", content=pieces(), headers={"Content-Type": "application/json"})
    assert reason(answer) == (413, "body_too_large")


async def test_a_body_that_does_not_arrive_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entrance, "LIMITS", {**contract.LIMITS, "bodySeconds": 0.05})

    async def stream() -> AsyncIterator[bytes]:
        yield b"{"
        await asyncio.sleep(5)

    request = SimpleNamespace(headers={"content-type": "application/json"}, stream=stream)
    with pytest.raises(HTTPException) as refused:
        await entrance.read_body(request)
    assert (refused.value.status_code, refused.value.detail["reasonCode"]) == (408, "body_timeout")
    assert refused.value.headers["Retry-After"]


ROUTES = sorted(
    (method, route.path.removeprefix(router.ingest_router.prefix))
    for route in router.ingest_router.routes for method in route.methods
)


def test_the_routes_of_this_release() -> None:
    assert ROUTES == [
        ("GET", ""), ("GET", "/problems"), ("GET", "/schema"), ("GET", "/sessions/{sessionId}"),
        ("POST", "/access/changes"), ("POST", "/containers"), ("POST", "/delete"), ("POST", "/groups"),
        ("POST", "/items"), ("POST", "/items/access"), ("POST", "/sessions"), ("POST", "/sessions/{sessionId}/abort"),
        ("POST", "/sessions/{sessionId}/complete"), ("POST", "/status"), ("POST", "/uploads"),
        ("POST", "/uploads/abort"), ("POST", "/uploads/complete"), ("PUT", "/schema"),
    ]
    assert all(getattr(r.endpoint, "__accepts_ingest_token__", False) for r in router.ingest_router.routes)


async def test_every_route_waits_for_the_binding_and_answers_its_refusal_alike(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.refusal = HTTPException(404, {"reasonCode": "not_found", "message": "Source not found."})

    def untouched(*args: object, **kwargs: object) -> None:
        pytest.fail("something was done before the binding passed")

    for name in ("_source_doc", "_writer", "_counts", "_limits", "ingest_rows_for", "_process"):
        monkeypatch.setattr(router, name, untouched)
    for name in ("read_body", "decode_push", "decode_request", "process"):
        monkeypatch.setattr(entrance, name, untouched)
    for name in ("get_nodes_by_field_in", "count_connector_records_by_status", "begin_transaction"):
        monkeypatch.setattr(world.graph, name, untouched)

    answers = set()
    for method, path in ROUTES:
        # A body and a query that would otherwise be refused, so looking at them first would show.
        answer = await world.send(method, f"{path}?limit=0", content=b"{" if method == "POST" else None)
        answers.add((answer.status_code, answer.content, answer.headers.get("retry-after")))

    assert len(world.bound) == len(ROUTES)
    assert answers == {(404, b'{"detail":{"reasonCode":"not_found","message":"Source not found."}}', None)}
    assert world.writer.calls == []


@pytest.mark.parametrize("change", [
    {"connector_id": "conn-other"}, {"org_id": ""}, {"client_id": ""},
])
async def test_a_binding_that_is_not_for_this_source_is_not_found(world: World, change: dict) -> None:
    world.context = replace(world.context, **change)
    assert reason(await world.send("GET")) == (404, "not_found")


async def test_a_source_of_another_org_is_not_found(world: World) -> None:
    world.graph.apps[0]["orgId"] = OTHER_ORG
    for answer in (await world.send("GET"), await world.post("/items", {"items": [NOTE]}),
                   await world.post("/status", {"items": ["a"]}), await world.send("GET", "/problems")):
        assert reason(answer) == (404, "not_found")
    assert world.writer.calls == []


async def test_a_connector_id_of_another_shape_is_not_bound(world: World) -> None:
    transport = httpx.ASGITransport(app=connectors_main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        answer = await client.get("/api/v1/connectors/a.b/ingest", headers={"Authorization": f"Bearer {token()}"})
    assert reason(answer) == (404, "not_found") and world.bound == []


async def test_a_paused_source_s_entries_reach_the_writer_and_each_is_answered(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The writer decides per entry, on the row it locks; nothing is declared for the source on the way."""
    declared = AsyncMock()
    monkeypatch.setattr(router.schemas.Schemas, "ensure_standard", declared)

    async def answer(method: str, changes: list) -> list:
        return [Outcome(0, c.entity, c.external_id, error=Problem("source_paused", False, {"currentAccessVersion": 6}))
                for c in changes]

    world.writer.answer = answer
    world.graph.apps[0]["isActive"] = False
    for path, body in (
        ("/items", {"items": [NOTE]}),
        ("/delete", {"deletes": [{"entity": "item", "id": "a", "version": 1}]}),
        ("/items/access", {"items": [{"id": "a", "access": NOTE["access"]}]}),
    ):
        response = await world.post(path, body)
        assert response.status_code == 200, response.text
        (result,) = response.json()["results"]
        assert result["error"]["code"] == "source_paused" and result["error"]["retryable"] is False
        assert result["error"]["details"] == {"currentAccessVersion": 6}
        assert "higher access version" in result["error"]["message"]
    assert len(world.writer.calls) == 3
    declared.assert_not_awaited()
    world.graph.apps[0]["isActive"] = True
    world.writer.answer = None
    assert (await world.post("/items", {"items": [NOTE]})).status_code == 200
    declared.assert_awaited_once()


async def test_a_source_resumed_during_a_push_of_items_gets_its_standard_definitions(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    declared = AsyncMock()
    monkeypatch.setattr(router.schemas.Schemas, "ensure_standard", declared)

    async def resumed(method: str, changes: list) -> list:
        world.graph.apps[0]["isActive"] = True
        return [world.writer.applied(method, change) for change in changes]

    world.writer.answer = resumed
    world.graph.apps[0]["isActive"] = False
    answer = await world.post("/items", {"items": [NOTE]})
    assert answer.status_code == 200 and answer.json()["results"][0]["content"] == "applied", answer.text
    declared.assert_awaited_once()


async def test_a_paused_source_takes_no_schema(world: World) -> None:
    world.graph.apps[0]["isActive"] = False
    answer = await world.send("PUT", "/schema", body={"properties": []})
    assert reason(answer) == (409, "source_paused") and world.writer.calls == []


@pytest.mark.parametrize(("code", "status"), [("not_found", 404), ("source_deleting", 409), ("not_authenticated", 401)])
async def test_what_the_writer_refuses_as_a_whole(world: World, code: str, status: int) -> None:
    class RequestRefused(RuntimeError):
        def __init__(self) -> None:
            super().__init__(code)
            self.code = code

    async def answer(method, changes) -> list:
        raise RequestRefused

    world.writer.answer = answer
    assert reason(await world.post("/items", {"items": [NOTE]})) == (status, code)


async def test_another_fault_of_the_writer_is_not_a_refusal(world: World) -> None:
    async def answer(method, changes) -> list:
        raise RuntimeError("secret store text")

    world.writer.answer = answer
    response = await world.post("/items", {"items": [NOTE]})
    assert response.status_code == 500 and "secret store text" not in response.text


async def test_without_a_token_nothing_answers(world: World) -> None:
    assert (await world.send("GET", auth="")).status_code == 401
    assert world.bound == []


@pytest.mark.parametrize("flag", [False, None], ids=["off", "unreadable"])
async def test_the_routes_do_not_exist_without_the_flag(world: World, flag: bool | None) -> None:
    if flag is False:
        world.config = Config()
        world.config._nodes[PLATFORM_SETTINGS_KEY]["featureFlags"][CONFIG.ENABLE_CUSTOM_SOURCES] = False
    read = world.config.get_config

    async def config_read(key, *args, **kwargs) -> object:
        if flag is None and key == PLATFORM_SETTINGS_KEY:
            raise RuntimeError("store unreachable")
        return await read(key, *args, **kwargs)

    world.config.get_config = config_read
    connectors_main.app.container.config_service.return_value = world.config
    # Off: a push token opens nothing, and any other token finds no route. Unreadable: neither is told either.
    push, other = (401, 404) if flag is False else (503, 503)
    assert (await world.send("GET")).status_code == push
    assert (await world.send("GET", auth=token("connector:write"))).status_code == other
    assert world.bound == []


# ---------------------------------------------------------------- with the real binding


@pytest.fixture
def bound_source(world: World, monkeypatch: pytest.MonkeyPatch) -> World:
    """``credentials.bind`` itself, over a source that holds the test's client."""
    monkeypatch.setattr(router.credentials, "bind", REAL_BIND)
    world.graph.apps[0] |= {"type": "Custom Source", "ingestMode": "push", "ingestCredentials": ["ingest-client"]}

    async def get_document(key, collection, transaction=None, *, raise_on_error=False) -> dict | None:
        assert raise_on_error
        if collection == "organizations":
            return {"id": key, "isActive": True} if key == ORG else None
        return next((dict(a) for a in world.graph.apps if a["id"] == key), None)

    world.graph.get_document = get_document
    return world


async def test_the_first_push_through_the_real_binding(bound_source: World) -> None:
    described = await bound_source.send("GET")
    pushed = await bound_source.post("/items", {"items": [NOTE]})

    assert described.status_code == pushed.status_code == 200, (described.text, pushed.text)
    (_, ctx, _, _), = bound_source.writer.calls
    assert (ctx.org_id, ctx.connector_id, ctx.client_id) == (ORG, SOURCE, "ingest-client")


@pytest.mark.parametrize("change", [
    {"orgId": OTHER_ORG}, {"ingestCredentials": ["ingest-other"]}, {"id": "conn-other"},
], ids=["another org", "another source's client", "no such source"])
async def test_a_source_that_is_not_the_caller_s_is_not_found(bound_source: World, change: dict) -> None:
    bound_source.graph.apps[0] |= change
    answers = {(a.status_code, a.content) for a in (
        await bound_source.send("GET"), await bound_source.send("GET", "/problems"),
        await bound_source.post("/items", {"items": [NOTE]}), await bound_source.post("/status", {"items": ["a"]}),
    )}
    assert answers == {(404, b'{"detail":{"reasonCode":"not_found","message":"Source not found."}}')}
    assert bound_source.writer.calls == [] and bound_source.graph.stats_calls == 0


async def test_a_key_left_over_from_a_removed_source_opens_no_route(bound_source: World) -> None:
    """A source being removed, and then gone: the client it accepted, with its token, is refused on every push route."""
    bound_source.graph.apps[0]["status"] = "DELETING"
    removing = {reason(await bound_source.send(method, path, body={} if method != "GET" else None))[1] for method, path in ROUTES}

    bound_source.graph.apps.clear()
    gone = {reason(await bound_source.send(method, path, body={} if method != "GET" else None)) for method, path in ROUTES}

    assert removing == {"source_deleting"} and gone == {(404, "not_found")}
    assert bound_source.writer.calls == [] and bound_source.graph.stats_calls == 0


@pytest.mark.parametrize("claims", [
    {"tokenType": "access", "client_id": None}, {"client_id": "some-app"}, {"scope": f"{INGEST_SCOPE} connector:write"},
], ids=["a person", "an ordinary app", "a second scope"])
async def test_only_a_push_client_is_bound(bound_source: World, claims: dict) -> None:
    mine = jwt.decode(token(), SECRET, algorithms=["HS256"])
    other = jwt.encode({k: v for k, v in (mine | claims).items() if v is not None}, SECRET, algorithm="HS256")
    for method, path in (("GET", ""), ("POST", "/items")):
        answer = await bound_source.send(method, path, auth=other, body={"items": [NOTE]} if path else None)
        assert answer.status_code in (401, 403), answer.text
    assert bound_source.writer.calls == [] and bound_source.graph.stats_calls == 0


# ---------------------------------------------------------------- places and time


async def test_a_full_source_answers_busy(world: World) -> None:
    state = entrance.Process()
    state.places = Places(Caps(source=1), wait_seconds=0.05)
    connectors_main.app.state.custom_source_push = state
    release = asyncio.Event()

    async def answer(method, changes) -> list:
        await release.wait()
        return [Writer.applied(method, c) for c in changes]

    world.writer.answer = answer
    first = asyncio.ensure_future(world.post("/items", {"items": [NOTE]}))
    assert await until(lambda: world.writer.calls)
    second = await world.post("/items", {"items": [NOTE]})
    # Reading has places of its own.
    assert (await world.send("GET")).status_code == 200
    release.set()

    assert reason(second) == (503, "server_busy") and int(second.headers["Retry-After"]) >= 1
    assert (await first).status_code == 200


async def test_what_the_writer_saved_is_answered_however_long_it_took(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entrance, "LIMITS", {**contract.LIMITS, "serverSeconds": 0.05})

    async def answer(method, changes) -> list:
        await asyncio.sleep(0.2)
        return [Outcome(0, "item", NOTE["id"], result="applied")]

    world.writer.answer = answer
    body = (await world.post("/items", {"items": [NOTE]})).json()

    assert body["failed"] == 0 and "error" not in body["results"][0]


async def test_a_request_that_is_given_up_leaves_the_writer_running_in_its_place(world: World) -> None:
    started, release, ended = asyncio.Event(), asyncio.Event(), []

    async def answer(method, changes) -> list:
        started.set()
        await release.wait()
        ended.append(method)
        return []

    world.writer.answer = answer
    state = entrance.process(SimpleNamespace(app=connectors_main.app))
    request = asyncio.create_task(router._write(state, world.writer.apply, world.context, [], 0.0, set()))
    await started.wait()
    request.cancel()
    assert not await until(request.done, timeout=0.1)
    assert ended == [] and len(state.writes) == 1

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert ended == ["apply"] and not state.writes


async def test_a_change_call_reaches_the_writer_as_an_access_change(world: World) -> None:
    change = {"entity": "item", "id": "note-1", "version": 3, "baseVersion": 2,
              "add": [{"type": "user", "email": "a@x.io"}]}

    answer = await world.post("/access/changes", {"changes": [change]})

    assert answer.status_code == 200
    [result] = answer.json()["results"]
    assert (result["access"], "content" in result, "error" in result) == ("applied", False, False)
    [(method, ctx, [sent], _)] = world.writer.calls
    assert (method, ctx.connector_id, sent.external_id, sent.base_version) == ("change_access", SOURCE, "note-1", 2)


async def test_a_timeout_of_the_writer_s_own_is_not_the_end_of_the_time(world: World) -> None:
    async def answer(method, changes) -> list:
        raise TimeoutError

    world.writer.answer = answer
    assert (await world.post("/items", {"items": [NOTE]})).status_code == 500


async def test_two_bodies_are_decoded_at_once_and_the_slot_outlives_its_request(monkeypatch: pytest.MonkeyPatch) -> None:
    running: list[bytes] = []
    finish = threading.Event()

    async def decode(body, route, *, now_ms) -> bytes:
        def work() -> bytes:
            running.append(body)
            finish.wait(5)
            return body

        return await asyncio.to_thread(work)

    monkeypatch.setattr(entrance, "decode_push", decode)
    state = entrance.Process()
    orgs = [IngestContext(f"org-{n}", SOURCE, "u", "c", "r") for n in range(5)]
    tasks = [asyncio.ensure_future(entrance.decoded(state, orgs[n], body, "/items", 5, urgent=False))
             for n, body in enumerate((b"1", b"2", b"3"))]
    assert await until(lambda: len(running) == 2)
    tasks[0].cancel()
    await asyncio.sleep(0.05)
    assert len(running) == 2, "a cancelled request gave its slot away while its thread still ran"
    # An urgent route does not wait.
    urgent = asyncio.ensure_future(entrance.decoded(state, orgs[3], b"u", "/delete", 5, urgent=True))
    assert await until(lambda: len(running) == 3)
    with pytest.raises(HTTPException) as refused:
        await entrance.decoded(state, orgs[4], b"4", "/containers", 0.05, urgent=False)
    assert refused.value.detail["reasonCode"] == "server_busy"
    finish.set()
    assert await tasks[1] == b"2" and await tasks[2] == b"3" and await urgent == b"u"
    for org in orgs[:entrance.DECODING]:
        async with state.decoding.take(org.org_id, SOURCE, wait_seconds=5):
            pass


async def test_an_org_has_one_decoding_slot_and_leaves_the_other(monkeypatch: pytest.MonkeyPatch) -> None:
    running: list[bytes] = []
    finish = asyncio.Event()

    async def decode(body, route, *, now_ms) -> bytes:
        running.append(body)
        await finish.wait()
        return body

    monkeypatch.setattr(entrance, "decode_push", decode)
    state = entrance.Process()

    def ask(org: str, source: str, body: bytes) -> asyncio.Future:
        ctx = IngestContext(org, source, "u", "c", "r")
        return asyncio.ensure_future(entrance.decoded(state, ctx, body, "/items", 5, urgent=False))

    tasks = [ask(ORG, "conn-1", b"a1"), ask(ORG, "conn-1", b"a2"), ask(ORG, "conn-2", b"a3")]
    await asyncio.sleep(0.05)
    assert running == [b"a1"]
    tasks.append(ask(OTHER_ORG, "conn-3", b"b1"))
    assert await until(lambda: running == [b"a1", b"b1"])
    finish.set()
    assert await asyncio.gather(*tasks) == [b"a1", b"a2", b"a3", b"b1"]


async def test_large_html_of_one_org_does_not_hold_up_another(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    theirs = IngestContext(OTHER_ORG, "conn-other", "u", "c", "r")
    world.graph.apps.append({"id": theirs.connector_id, "orgId": OTHER_ORG, "isActive": True})
    large_body = contract.LIMITS["inlineBytes"]
    started: list[int] = []
    finished: list[int] = []
    finished_before_small: list[int] = []
    decode = entrance.decode_push

    async def counted(body, route, *, now_ms) -> object:
        started.append(len(body))
        if len(body) < large_body:
            finished_before_small.extend(finished)
        decoded = await decode(body, route, now_ms=now_ms)
        finished.append(len(body))
        return decoded

    async def bind(request, connector_id) -> IngestContext:
        return theirs if connector_id == theirs.connector_id else world.context

    monkeypatch.setattr(entrance, "decode_push", counted)
    monkeypatch.setattr(router.credentials, "bind", bind)
    tags = "storage://<img>" + "<b>" * (contract.LIMITS["inlineBytes"] // 3 - 5)
    pages = [{**NOTE, "id": f"page-{n}", "content": {"mimeType": "text/html", "text": tags}} for n in range(2)]

    large = [asyncio.ensure_future(world.post("/items", {"items": pages})) for _ in range(3)]
    assert await until(lambda: started)
    transport = httpx.ASGITransport(app=connectors_main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        small = await client.post(
            BASE.replace(SOURCE, theirs.connector_id) + "/items", json={"items": [NOTE]},
            headers={"Authorization": f"Bearer {token()}"},
        )

    assert small.status_code == 200 and small.json()["failed"] == 0
    assert finished_before_small == [], "the small push waited for a large one"
    assert [(await one).status_code for one in large] == [200] * 3


async def test_entries_not_decoded_in_time_may_be_sent_again(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entries, "DECODE_SECONDS", -1)

    body = (await world.post("/items", {"items": [NOTE, {**NOTE, "id": "note-2"}]})).json()

    matches_spec("IngestPartsAnswer", body)
    assert (body["failed"], "error" in body["results"][0]) == (1, False)
    error = body["results"][1]["error"]
    assert (error["code"], error["retryable"]) == ("not_processed", True)


BODY_ROUTES = [("POST", "/items"), ("POST", "/status"), ("PUT", "/schema"), ("POST", "/uploads"),
               ("POST", "/uploads/complete"), ("POST", "/uploads/abort")]


@pytest.mark.parametrize(("method", "path"), BODY_ROUTES)
async def test_no_body_is_read_before_there_is_a_place_for_it(world: World, method: str, path: str) -> None:
    state = entrance.Process()
    state.bodies = Places(state.bodies._rule.caps, wait_seconds=0.05)
    connectors_main.app.state.custom_source_push = state
    most, pieces, arrive = contract.LIMITS["readingPlacesPerOrg"], 50, asyncio.Event()
    taken = [0] * (most + 3)

    async def body(sender: int) -> AsyncIterator[bytes]:
        for piece in range(pieces):
            if piece == pieces // 2:
                await arrive.wait()  # holds the places while the others are turned away
            taken[sender] += 1
            yield b" "

    tasks = [asyncio.ensure_future(world.send(method, path, content=body(i))) for i in range(most + 3)]
    assert await until(lambda: sum(t.done() for t in tasks) == 3), taken
    refused = [i for i, t in enumerate(tasks) if t.done()]
    # The request log reads two messages ahead of the app, for every request; the route adds nothing to that.
    assert all(taken[i] <= 2 for i in refused), taken
    arrive.set()
    answers = [await t for t in tasks]

    assert [a.status_code for a in answers].count(503) == 3
    assert [taken[i] for i in range(most + 3) if i not in refused] == [pieces] * most


async def test_a_body_keeps_its_reading_place_until_a_working_place_is_free(world: World) -> None:
    state = entrance.Process()
    state.bodies = Places(state.bodies._rule.caps, wait_seconds=0.05)
    connectors_main.app.state.custom_source_push = state
    most = contract.LIMITS["readingPlacesPerOrg"]
    async with AsyncExitStack() as stack:
        for _ in range(contract.LIMITS["requestsInFlight"]):
            await stack.enter_async_context(state.places.take(ORG, SOURCE))
        tasks = [asyncio.ensure_future(world.post("/items", {"items": [NOTE]})) for _ in range(most + 2)]
        assert await until(lambda: sum(t.done() for t in tasks) == 2)
    assert sorted([(await t).status_code for t in tasks]) == [200] * most + [503] * 2


async def test_a_write_keeps_its_place_when_its_request_is_cancelled(world: World) -> None:
    state = entrance.Process()
    state.places = Places(Caps(source=1), wait_seconds=0.05)
    connectors_main.app.state.custom_source_push = state
    release = asyncio.Event()

    async def answer(method, changes) -> list:
        await release.wait()
        return [Writer.applied(method, c) for c in changes]

    world.writer.answer = answer
    request = asyncio.ensure_future(world.post("/items", {"items": [NOTE]}))
    assert await until(lambda: state.writes)

    def cancelled() -> bool:
        request.cancel()  # again and again, as a service that shuts down does
        return request.done()

    assert await until(cancelled)
    assert len(state.writes) == 1
    with pytest.raises(PlacesBusy):
        async with state.places.take(ORG, SOURCE):
            pass

    release.set()
    assert await until(lambda: not state.writes)
    assert (await world.post("/items", {"items": [NOTE]})).status_code == 200


@pytest.mark.parametrize(("path", "body", "waits"), [
    ("/items", {"items": []}, True), ("/containers", {"containers": []}, True), ("/groups", {"groups": []}, True),
    ("/items/access", {"items": []}, False), ("/delete", {"deletes": []}, False),
])
async def test_which_routes_wait_to_be_decoded(world: World, path: str, body: dict, waits: bool) -> None:
    state = entrance.Process()
    connectors_main.app.state.custom_source_push = state

    async with state.decoding.take(ORG, "conn-sibling"):
        request = asyncio.ensure_future(world.post(path, body))
        done, _ = await asyncio.wait({request}, timeout=1 if waits else 30)
        assert bool(done) is not waits
    assert (await request).status_code == 200


# ---------------------------------------------------------------- status


async def test_status_of_each_state(world: World) -> None:
    live = world.rows.add("item", "a", version=2, access_version=3)
    world.rows.add("item", "gone", state="swept", delete_version=7)
    world.rows.add("item", "stub", state="undefined", access_state="unresolved")
    world.rows.add("container", "deals", version=1)
    world.graph.records.append({"id": live.id, "orgId": ORG, "connectorId": SOURCE, "indexingStatus": "FAILED",
                                "reason": "no text in the file"})
    world.rows.details[live.id] = DetailsRow(
        ORG, SOURCE, live.id, attributes={"schema_version": 1, "values": {"stage": "won"}},
        facts={"type": "ticket", "people": [{"role": "assignee", "email": "dana@acme.com"}],
               "links": [{"type": "related", "id": "b"}], "fields": {"state": "done"}},
    )

    answer = await world.post("/status", {"items": ["a", "gone", "stub", "never"], "containers": ["deals"]})

    body = answer.json()
    matches_spec("IngestStatusAnswer", body)
    assert body["failed"] == 0 and world.graph.open == []
    a, gone, stub, never, deals = body["results"]
    assert a == {
        "index": 0, "entity": "item", "id": "a", "state": "live", "version": 2, "accessVersion": 3,
        "accessState": "ok", "recordId": live.id, "indexing": "FAILED", "indexingReason": "no text in the file",
        "type": "ticket", "people": [{"role": "assignee", "email": "dana@acme.com"}],
        "links": [{"type": "related", "id": "b"}], "fields": {"state": "done"},
        "attributes": {"schemaVersion": 1, "values": {"stage": "won"}},
    }
    assert gone == {"index": 1, "entity": "item", "id": "gone", "state": "deleted", "deleteVersion": 7}
    assert (stub["state"], stub["accessState"]) == ("undefined", "unresolved")
    assert never == {"index": 3, "entity": "item", "id": "never", "state": "unknown"}
    assert (deals["entity"], deals["index"], deals["state"]) == ("container", 0, "live")


async def test_status_shows_nothing_of_another_org_or_source(world: World) -> None:
    mine = world.rows.add("item", "mine")
    world.rows.add("item", "theirs", org=OTHER_ORG)
    world.rows.add("item", "sibling", source="conn-other")
    # A record and details that claim another owner under this row's id.
    world.graph.records.append({"id": mine.id, "orgId": OTHER_ORG, "connectorId": SOURCE,
                                "indexingStatus": "FAILED", "reason": "their reason"})
    world.rows.details[mine.id] = DetailsRow(ORG, "conn-other", mine.id, facts={"type": "their type"})

    body = (await world.post("/status", {"items": ["mine", "theirs", "sibling"]})).json()

    assert [r["state"] for r in body["results"]] == ["live", "unknown", "unknown"]
    assert set(body["results"][0]) == {"index", "entity", "id", "state", "accessState"}


async def test_status_and_problems_give_the_same_reason_for_a_model_that_is_missing(world: World) -> None:
    live = world.rows.add("item", "scan")
    world.graph.records.append({"id": live.id, "orgId": ORG, "connectorId": SOURCE,
                                "indexingStatus": "ENABLE_MULTIMODAL_MODELS"})

    status = (await world.post("/status", {"items": ["scan"]})).json()["results"][0]
    listed = (await world.send("GET", "/problems")).json()["problems"]

    assert "model that reads images" in status["indexingReason"]
    assert [(p["id"], p["code"], p["message"]) for p in listed] == [("scan", "indexing_failed", status["indexingReason"])]


@pytest.mark.parametrize("raw", [b'{"items":["a"],"items":["b"]}', b'{"items":["a"],"x":1e999}', b"{"])
async def test_a_status_request_is_read_as_strictly_as_a_push(world: World, raw: bytes) -> None:
    assert reason(await world.send("POST", "/status", content=raw)) == (400, "invalid_request")


@pytest.mark.parametrize("body", [{}, {"items": []}, {"items": ["a"] * 101}, {"items": ["a"], "orgId": OTHER_ORG}, []],
                         ids=["no list", "empty", "too many", "unknown field", "not an object"])
async def test_a_bad_status_request(world: World, body: object) -> None:
    assert reason(await world.post("/status", body)) == (400, "invalid_request")


async def test_a_status_request_names_the_id_that_is_wrong(world: World) -> None:
    answer = await world.post("/status", {"items": ["a", "b\n"], "containers": ["ok"]})
    assert reason(answer) == (400, "invalid_request")
    assert [error["field"] for error in answer.json()["detail"]["fieldErrors"]] == ["items.1"]


# ---------------------------------------------------------------- what the description says


def test_the_description_names_the_routes_with_the_smaller_body() -> None:
    [said] = [re.search(r"\(1 MB for ([^)]*)\)", tag["description"]) for tag in openapi_spec()["tags"]
              if tag["name"] == "Custom Source Push"]
    assert set(re.findall(r"`(/[^`]*)`", said[1])) == {
        "/access/changes", "/items/access", "/delete", "/status", "/schema", "/uploads/complete", "/uploads/abort",
        "/sessions", "/sessions/{sessionId}/complete", "/sessions/{sessionId}/abort",
    }


async def test_the_example_of_a_source_has_the_capabilities_of_a_new_one(world: World) -> None:
    get = openapi_spec()["paths"]["/connectors/{connectorId}/ingest"]["get"]
    example = get["responses"]["200"]["content"]["application/json"]["examples"]["new-source"]["value"]
    # What a source is granted here, not what the other tests give it.
    granted = await edition_services.custom_source_edition().capabilities(ORG)
    world.context = replace(world.context, capabilities=granted)
    said, answered = dict(example["capabilities"]), (await world.send("GET")).json()["capabilities"]
    # Whether files can be uploaded depends on the storage service, and there is none here.
    assert said.pop("uploads") is True and answered.pop("uploads") is False
    # Whether there are groups is the one thing that depends on what runs: the example shows a source without them.
    assert said.pop("groups") is False and answered.pop("groups") is ("groups" in granted)
    assert said.pop("fullSync") is False and answered.pop("fullSync") is ("fullSync" in granted)
    assert said == answered


@pytest.mark.parametrize(("schema", "says"), [
    (("responses", "IngestNotAuthenticated"), "expired or revoked. "),
    (("responses", "IngestNotFound"), "replaced or removed"),
    (("responses", "IngestInvalidRequest"), "repeats a key outside its entries"),
])
def test_the_description_says_what_happens(schema: tuple, says: str) -> None:
    kind, name = schema
    assert says in " ".join(openapi_spec()["components"][kind][name]["description"].split())


# ---------------------------------------------------------------- problems


def every_problem(world: World) -> set[str]:
    bad = {"access_state": "unresolved"}
    for n in range(7):
        world.rows.add("item", f"i{n}", **bad)
        world.rows.add("item", f"fine{n}")
    world.rows.add("item", "hash", problem="hash_mismatch", problem_since=1_700_000_100_000)
    failed = world.rows.add("item", "failed")
    world.graph.records.append({"id": failed.id, "orgId": ORG, "connectorId": SOURCE, "indexingStatus": "FAILED"})
    world.rows.add("item", "deleted", state="deleted", **bad)
    world.rows.add("container", "c1", **bad, last_error="org_grants_not_supported")
    world.rows.add("group", "g1", **bad, last_error="something internal")
    world.rows.add("item", "theirs", org=OTHER_ORG, **bad)
    world.rows.add("item", "sibling", source="conn-other", **bad)
    return {*(f"i{n}" for n in range(7)), "hash", "failed", "c1", "g1"}


async def walk(world: World, limit: int, between=None) -> list[dict]:
    seen, cursor = [], None
    for _ in range(100):
        query = f"?limit={limit}" + (f"&cursor={cursor}" if cursor else "")
        body = (await world.send("GET", "/problems" + query)).json()
        matches_spec("IngestProblemList", body)
        assert len(body["problems"]) <= limit
        assert body["hasMore"] == (body["nextCursor"] is not None)
        seen += body["problems"]
        if not body["hasMore"]:
            return seen
        cursor = body["nextCursor"]
        if between:
            between()
    pytest.fail("the walk did not end")


@pytest.mark.parametrize("limit", [1, 3, 100])
async def test_problems_are_listed_once_each(world: World, limit: int) -> None:
    expected = every_problem(world)

    seen = await walk(world, limit)

    assert sorted(p["id"] for p in seen) == sorted(expected)
    by_id = {p["id"]: p for p in seen}
    assert {name: by_id[name]["code"] for name in ("i0", "hash", "failed", "c1", "g1")} == {
        "i0": "unresolved", "hash": "hash_mismatch", "failed": "indexing_failed",
        "c1": "org_grants_not_supported", "g1": "unresolved"}
    assert by_id["hash"]["at"] == "2023-11-14T22:15:00Z"


async def test_problems_have_no_gaps_while_rows_change(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    expected = every_problem(world)
    added = []

    def between() -> None:
        added.append(world.rows.add("item", f"new{len(added)}", access_state="unresolved"))
        if len(added) > 1:
            world.rows.rows.remove(added[-2])

    seen = [p["id"] for p in await walk(world, 2, between)]

    assert expected <= set(seen) and len(seen) == len(set(seen))


@pytest.mark.parametrize("query", [
    "limit=0", "limit=101", "limit=x", "limit=-1", "cursor=junk", "cursor=WzFd", f"limit={'9' * 5000}",
    "cursor=" + "W1tb" * 1000,
], ids=["0", "101", "x", "-1", "junk", "not a pair", "digits", "nested"])
async def test_a_bad_problems_query(world: World, query: str) -> None:
    assert reason(await world.send("GET", f"/problems?{query}")) == (400, "invalid_request")


async def test_a_cursor_of_another_source_is_refused(world: World) -> None:
    cursor = base64.urlsafe_b64encode(json.dumps(["conn-other", "a"]).encode()).decode()
    assert reason(await world.send("GET", f"/problems?cursor={cursor}")) == (400, "invalid_request")


# ---------------------------------------------------------------- the words


def test_an_error_may_say_what_works_instead() -> None:
    details = {"field": "access.combine", "message": router.rules.ALL_ONLY_LOSES}
    assert "/access/changes" in details["message"]
    assert router._error("not_supported_yet", retryable=False, details=details) == {
        "code": "not_supported_yet", "message": details["message"], "retryable": False,
        "fieldErrors": [{"field": "access.combine", "message": details["message"]}]}


def test_every_code_has_its_words_and_no_other_does() -> None:
    assert set(entrance.REQUEST_MESSAGES) == set(contract.REQUEST_CODES)
    assert set(router.ENTRY_MESSAGES) == set(contract.ENTRY_CODES)
    assert set(router.problems.PROBLEM_MESSAGES) == {
        "indexing_failed", "hash_mismatch", "unresolved", "resend_needed",
        "parent_not_defined", "group_not_defined", "repeated_large_list", "not_in_sync", "not_removed",
    }
    assert set(contract.PROBLEM_CODES) <= set(router.problems.PROBLEM_MESSAGES) | set(router.ENTRY_MESSAGES)


# ---------------------------------------------------------------- the writer of the process


class Processor:
    def __init__(self, logger, data_store_provider, config_service) -> None:
        self.data_store_provider = data_store_provider
        self.messaging_producer = SimpleNamespace(cleanup=AsyncMock())
        self.initialized: list[tuple] = []

    async def initialize(self, org_id=None, *, org_agnostic=False) -> None:
        self.initialized.append((org_id, org_agnostic))


@pytest.fixture
def starting(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """What ``start_custom_source_writer`` builds on, with the stores faked."""
    from app.connectors.sources.custom_source import writer
    from app.services.cache import invalidation_hooks
    from app.services.graph_db import ingest_rows

    seen = SimpleNamespace(
        rows=SimpleNamespace(ensure_schema=AsyncMock()),
        store=SimpleNamespace(graph_provider=MagicMock()),
        dropped=AsyncMock(),
        app=SimpleNamespace(state=SimpleNamespace()),
    )
    monkeypatch.setattr(connectors_main, "get_data_entities_processor_cls", lambda: Processor)
    monkeypatch.setattr(ingest_rows, "ingest_rows_for", lambda provider: seen.rows)
    monkeypatch.setattr(writer, "ingest_rows_for", lambda provider: seen.rows)
    monkeypatch.setattr(invalidation_hooks, "notify_connector_permissions_changed", seen.dropped)
    return seen


async def test_the_process_builds_one_writer_and_closes_its_producer(starting: SimpleNamespace) -> None:
    from app.connectors.sources.custom_source.content import Content
    from app.connectors.sources.custom_source.writer import Writer as CustomSourceWriter

    await connectors_main.start_custom_source_writer(starting.app, starting.store, MagicMock(), MagicMock())
    built = starting.app.state.custom_source_writer
    processor = starting.app.state.custom_source_processor

    assert isinstance(built, CustomSourceWriter) and isinstance(built._content, Content)
    assert built._store is starting.store and built._rows is starting.rows
    assert processor.initialized == [(None, True)]
    starting.rows.ensure_schema.assert_awaited_once_with()
    await built._drop(ORG, SOURCE)
    starting.dropped.assert_awaited_once_with(SOURCE, ORG, at_once=True)

    await connectors_main.stop_custom_source_writer(starting.app, MagicMock())
    assert starting.app.state.custom_source_writer is None
    processor.messaging_producer.cleanup.assert_awaited_once_with()


async def test_a_writer_that_cannot_be_built_does_not_stop_the_service(starting: SimpleNamespace) -> None:
    starting.rows.ensure_schema.side_effect = RuntimeError("no collection")
    logger = MagicMock()

    await connectors_main.start_custom_source_writer(starting.app, starting.store, MagicMock(), logger)

    assert getattr(starting.app.state, "custom_source_writer", None) is None
    logger.error.assert_called_once()
    await connectors_main.stop_custom_source_writer(starting.app, logger)


async def test_a_stop_during_a_build_closes_its_producer(starting: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connectors_main, "_WRITER_PAUSES", (0,))
    made: list[Processor] = []
    building = asyncio.Event()

    class Counted(Processor):
        def __init__(self, *args: object) -> None:
            super().__init__(*args)
            made.append(self)

    async def ensure_schema() -> None:
        if len(made) == 1:
            raise RuntimeError("no collection")
        building.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(connectors_main, "get_data_entities_processor_cls", lambda: Counted)
    starting.rows.ensure_schema = ensure_schema

    await connectors_main.start_custom_source_writer(starting.app, starting.store, MagicMock(), MagicMock())
    await asyncio.wait_for(building.wait(), 10)
    await connectors_main.stop_custom_source_writer(starting.app, MagicMock())

    assert [p.messaging_producer.cleanup.await_count for p in made] == [1, 1]


async def test_a_writer_is_built_once_what_it_needs_answers_again(
    starting: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(connectors_main, "_WRITER_PAUSES", (0,))
    closed: list[Processor] = []

    class Counted(Processor):
        def __init__(self, *args: object) -> None:
            super().__init__(*args)
            closed.append(self)

    monkeypatch.setattr(connectors_main, "get_data_entities_processor_cls", lambda: Counted)
    starting.rows.ensure_schema.side_effect = [RuntimeError("no collection"), RuntimeError("no collection"), None]

    await connectors_main.start_custom_source_writer(starting.app, starting.store, MagicMock(), MagicMock())
    await asyncio.wait_for(starting.app.state.custom_source_writer_retry, 5)

    assert starting.app.state.custom_source_writer is not None
    assert starting.app.state.custom_source_processor is closed[-1]
    assert [p.messaging_producer.cleanup.await_count for p in closed] == [1, 1, 0], "a failed build is closed"
    await connectors_main.stop_custom_source_writer(starting.app, MagicMock())


async def test_stopping_ends_the_attempts_to_build_the_writer(starting: SimpleNamespace) -> None:
    starting.rows.ensure_schema.side_effect = RuntimeError("no collection")
    await connectors_main.start_custom_source_writer(starting.app, starting.store, MagicMock(), MagicMock())
    retry = starting.app.state.custom_source_writer_retry

    await connectors_main.stop_custom_source_writer(starting.app, MagicMock())

    assert retry.cancelled() and starting.app.state.custom_source_writer_retry is None


# ---------------------------------------------------------------- sessions and typed attributes

SIGNED_AT = "2026-06-30T10:00:00+05:30"
SIGNED_MS = 1_782_793_800_000


@pytest.mark.parametrize("path", ["/sessions", "/sessions/s-1/complete", "/sessions/s-1/abort"])
async def test_a_full_sync_is_said_not_to_be_offered(world: World, path: str) -> None:
    body = {"counts": {"items": 0, "containers": 0, "groups": 0}} if path.endswith("complete") else {"syncId": "nightly"}
    assert reason(await world.post(path, body)) == (404, "not_offered")


async def test_a_push_cannot_name_a_full_sync_where_none_is_offered(world: World) -> None:
    answer = await world.post("/items", {"session": "s-1", "items": [{"id": "a", "version": 1, "title": "t"}]})
    assert reason(answer) == (404, "not_offered")
    assert world.writer.calls == []


async def test_what_was_sent_and_not_saved_is_noted_for_the_full_sync(world: World) -> None:
    noted: list[tuple] = []

    async def seen_in_session(ctx: IngestContext, session: str, keys: list, bad: list) -> None:
        noted.append((ctx.connector_id, session, list(keys), list(bad)))

    world.writer.seen_in_session = seen_in_session
    world.context = replace(world.context, capabilities=frozenset({"fullSync"}))
    answer = await world.post("/items", {"session": "s-1", "items": [
        {"id": "good", "version": 1, "title": "t"}, {"id": "bad", "version": "x"}, {"id": "a ", "version": 1, "title": "t"},
    ]})

    assert answer.status_code == 200, answer.text
    [(_, _, changes, _)] = world.writer.calls
    assert [(c.external_id, c.session) for c in changes] == [("good", "s-1")]
    assert noted == [(SOURCE, "s-1", [("item", "bad")], ["'a '"])]


@pytest.mark.parametrize("failures", [1, 9], ids=["once", "every-time"])
async def test_a_batch_that_cannot_be_noted_for_the_full_sync_is_asked_for_again(
    world: World, caplog: pytest.LogCaptureFixture, failures: int,
) -> None:
    tried: list = []

    async def seen_in_session(*_args: object) -> None:
        tried.append(1)
        if len(tried) <= failures:
            raise ConnectionError("words of the store")

    world.writer.seen_in_session = seen_in_session
    world.context = replace(world.context, capabilities=frozenset({"fullSync"}))
    batch = {"session": "s-1", "items": [{"id": "good", "version": 1, "title": "t"}, {"id": "bad", "version": "x"}]}
    answer = await world.post("/items", batch)

    if failures == 1:
        assert (answer.status_code, len(tried)) == (200, 2), answer.text
    else:
        # Also with an entry saved: sending it again is safe, and the session must hear of every entry.
        assert reason(answer) == (503, "server_busy")
        assert answer.headers["retry-after"]
        assert len(tried) == 3
        failure_line(
            caplog.records, "custom_source.full_sync_not_noted", "unavailable", logging.WARNING, "words of the store"
        )
    assert "words of the store" not in answer.text


async def test_a_session_that_closed_meanwhile_does_not_hide_what_was_saved(world: World) -> None:
    async def seen_in_session(*_args: object) -> None:
        raise RequestRefused("session_closed")

    world.writer.seen_in_session = seen_in_session
    world.context = replace(world.context, capabilities=frozenset({"fullSync"}))
    bad = {"id": "bad", "version": "x"}
    answer = await world.post("/items", {"session": "s-1", "items": [{"id": "good", "version": 1, "title": "t"}, bad]})

    assert answer.status_code == 200, answer.text
    assert [(r["id"], "error" in r) for r in answer.json()["results"]] == [("good", False), ("bad", True)]
    # Where nothing of the request was saved, the refusal says the session is over.
    assert reason(await world.post("/items", {"session": "s-1", "items": [bad]})) == (409, "session_closed")

    async def behind(_method: str, changes: list) -> list:
        return [
            Outcome(0, c.entity, c.external_id, content="stale", access="conflict", error=Problem("stale_version", False))
            for c in changes
        ]

    world.writer.answer = behind
    item = {"id": "good", "version": 1, "title": "t"}
    assert reason(await world.post("/items", {"session": "s-1", "items": [item]})) == (409, "session_closed")


async def test_the_routes_of_a_full_sync(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    store = Store()
    store.source()
    connectors_main.app.state.custom_source_writer = store  # the fixture takes it away again
    monkeypatch.setattr(router.sweep, "_own_app", own_app)
    world.context = replace(world.context, capabilities=frozenset({"fullSync"}))

    opened = await world.post("/sessions", {"syncId": "nightly"})
    assert opened.status_code == 201, opened.text
    matches_spec("IngestSession", opened.json())
    session = opened.json()["sessionId"]
    assert opened.headers["location"].endswith(f"/sessions/{session}")
    again = await world.post("/sessions", {"syncId": "nightly"})
    assert (again.status_code, again.json()["sessionId"]) == (200, session)
    second = await world.post("/sessions", {"syncId": "other"})
    assert reason(second) == (409, "session_open") and second.headers["retry-after"] == "30"
    assert (await world.send("GET", f"/sessions/{session}")).json()["state"] == "open"
    # What the source's state says of it, and what an admin is told when none waits.
    said = (await world.send("GET")).json()
    assert said["openSession"]["sessionId"] == session
    matches_spec("IngestSource", said)
    matches_spec("IngestHeldFullSync", openapi_spec()["components"]["schemas"]["IngestHeldFullSync"]["example"])
    assert reason(await world.post("/sessions", {"syncId": "a\u0000b"})) == (400, "invalid_request")
    assert reason(await world.post("/items/access", {"session": session, "items": []})) == (400, "invalid_request")
    assert reason(await world.send("GET", "/sessions/unknown")) == (404, "not_found")
    gone = await world.post(f"/sessions/{session}/abort", {})
    assert gone.json()["state"] == "aborted"
    late = await world.post(f"/sessions/{session}/complete", {"counts": {"items": 0, "containers": 0, "groups": 0}})
    assert reason(late) == (409, "session_closed")


async def test_more_entries_than_a_request_holds_names_the_limit(world: World) -> None:
    answer = await world.post("/items", {"items": [{"id": str(i)} for i in range(101)]})
    assert reason(answer) == (400, "invalid_request")
    assert answer.json()["detail"]["details"] == {"limit": "itemsPerRequest", "max": 100}


async def _declare(world: World, *properties: dict) -> httpx.Response:
    return await world.send("PUT", "/schema", body={"properties": [
        {"displayLabel": p["name"], **p} for p in properties
    ]})


def _typed_note(values: dict, version: int = 1, **more: object) -> dict:
    return {**NOTE, "attributes": {"schemaVersion": version, "values": values}, **more}


async def test_declared_attributes_are_answered_and_named_by_version(world: World) -> None:
    assert (await world.send("GET", "/schema")).json() == {"schemaVersion": 0, "properties": []}

    declared = await _declare(world, {"name": "signedAt", "type": "DATETIME", "filterable": True})

    assert declared.status_code == 200, declared.text
    matches_spec("IngestSchema", declared.json())
    assert (declared.json()["schemaVersion"], declared.json()["created"]) == (1, True)
    read = await world.send("GET", "/schema?schemaVersion=1")
    matches_spec("IngestSchema", read.json())
    assert read.json()["properties"] == declared.json()["properties"]
    assert reason(await world.send("GET", "/schema?schemaVersion=2")) == (404, "not_found")
    assert reason(await world.send("GET", "/schema?schemaVersion=x")) == (400, "invalid_request")
    changed = await _declare(world, {"name": "signedAt", "type": "INT"})
    assert reason(changed) == (400, "invalid_request")
    assert changed.json()["detail"]["fieldErrors"][0]["field"] == "properties.0.type"


@pytest.mark.parametrize(("prop", "code", "field"), [
    ({"name": "status", "type": "STRING"}, "invalid_request", "properties.0.name"),
    ({"name": "x", "type": "STRING", "facetable": True, "retrievable": False}, "invalid_request",
     "properties.0.facetable"),
    ({"name": "x", "type": "STRING", "searchable": True}, "not_supported_yet", "properties.0.searchable"),
])
async def test_a_refused_declaration_names_its_field(world: World, prop: dict, code: str, field: str) -> None:
    answer = await _declare(world, prop)
    assert answer.json()["detail"]["reasonCode"] == code
    assert [e["field"] for e in answer.json()["detail"]["fieldErrors"]] == [field]


async def test_values_are_checked_before_anything_is_written(world: World) -> None:
    await _declare(world, {"name": "signedAt", "type": "DATETIME"}, {"name": "seats", "type": "INT"})
    answer = await world.post("/items", {"items": [
        _typed_note({"signedAt": SIGNED_AT, "seats": 4}, fields={"dueAt": SIGNED_AT}),
        _typed_note({"seats": "4"}, id="note-2"),
        _typed_note({"other": 1}, id="note-3"),
        _typed_note({}, 9, id="note-4"),
    ]})

    results = answer.json()["results"]
    assert [r.get("error", {}).get("code") for r in results] == [None, *["attribute_invalid"] * 3]
    assert [r["error"]["fieldErrors"][0]["field"] for r in results[1:]] == [
        "attributes.values.seats", "attributes.values.other", "attributes.schemaVersion"]
    ((_, _, changes, _),) = world.writer.calls
    content = changes[0].content
    assert content.attributes["values"] == {"signedAt": SIGNED_MS, "seats": 4}
    assert content.attributes["sent"] == {"signedAt": SIGNED_AT}
    assert content.fields == {"dueAt": SIGNED_MS, "sent": {"dueAt": SIGNED_AT}}


async def test_status_answers_dates_and_times_as_they_were_sent(world: World) -> None:
    row = world.rows.add("item", "note-1", version=1, access_version=1, access_state="applied")
    world.rows.details[row.id] = DetailsRow(
        ORG, SOURCE, row.id, {"schema_version": 1, "values": {"signedAt": SIGNED_MS}, "sent": {"signedAt": SIGNED_AT}},
        {"fields": {"dueAt": SIGNED_MS, "sent": {"dueAt": SIGNED_AT}}},
    )

    (said,) = (await world.post("/status", {"items": ["note-1"]})).json()["results"]

    assert said["attributes"] == {"schemaVersion": 1, "values": {"signedAt": SIGNED_AT}}
    assert said["fields"] == {"dueAt": SIGNED_AT}


async def test_nothing_is_stored_unchecked_when_a_definition_cannot_be_read(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _declare(world, {"name": "seats", "type": "INT"})

    async def down(*args: object, **kwargs: object) -> None:
        raise ConnectionError("store down")

    monkeypatch.setattr(router.schemas.Schemas, "fields", down)
    answer = await world.post("/items", {"items": [_typed_note({"seats": 1})]})

    assert reason(answer) == (503, "server_busy") and answer.headers["Retry-After"]
    assert world.writer.calls == []


@pytest.mark.parametrize(("outcome", "said"), [
    (None, True), (StorageRejected(400), False), (StorageRejected(501), False), (StorageBusy(503), False),
])
async def test_uploads_are_offered_only_when_storage_gives_a_link(
    world: World, monkeypatch: pytest.MonkeyPatch, outcome: Exception | None, said: bool,
) -> None:
    async def sign(self: object, org_id: str, **body: object) -> dict:
        assert org_id == ORG and body["connectorId"] == SOURCE
        if outcome is not None:
            raise outcome
        return {}

    monkeypatch.setattr(router.UploadStorage, "sign", sign)

    assert (await world.send("GET")).json()["capabilities"]["uploads"] is said


async def test_every_answer_says_how_many_entries_of_this_source_are_to_be_sent_again(world: World) -> None:
    world.ready = {(ORG, SOURCE): {"a", "b"}, (OTHER_ORG, SOURCE): {"x", "y", "z"}, (ORG, "conn-other"): {"q"}}
    assert (await world.send("GET")).json()["resendNeeded"] == 2
    pushed = await world.post("/containers", {"containers": [{"id": "c", "name": "C", "version": 1, "access": ACCESS}]})
    assert pushed.json()["resendNeeded"] == 2
