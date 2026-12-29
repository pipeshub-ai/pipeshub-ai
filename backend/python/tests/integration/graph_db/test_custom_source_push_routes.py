"""The push routes of a custom source over a real graph store: the real app, the writer as the service builds it,
and who reads what was pushed asked of the product. Containers carry no body, so no storage service is needed.

Environment: NEO4J_IT_URI, ARANGO_IT_URL (see ``tests/integration/real_graph.py``), PG_CORE_URL (a migrated database).
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import httpx
import jwt
import pytest

import app.edition_config  # noqa: F401
from app import connectors_main
from app.api.middlewares import auth as auth_module
from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from app.api.middlewares.ingest_scope import INGEST_SCOPE
from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.service import config_node_constants
from app.connectors.core.base.data_processor import (
    data_source_entities_processor as processor_module,
)
from app.connectors.core.base.data_store.graph_data_store import (
    GraphDataStore,
    GraphTransactionStore,
)
from app.connectors.sources.custom_source import push_addresses, rules
from app.core.org_context import for_org
from app.services.featureflag.config.config import CONFIG
from app.services.graph_db.ingest_rows import RowKey, ingest_rows_for
from tests.integration.graph_db.test_custom_source_graph_writes import (
    World,
    _connect,
    _disconnect,
)
from tests.support.saved_ingest_rows import saved_rows  # noqa: F401 - watches every test here
from tests.support.schema_config import SchemaConfig

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Collection

    from tests.support.saved_ingest_rows import SavedRows

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger(__name__)
SECRET = "push-routes-test-jwt-secret-0123456789"
CLIENT = "ingest-client"


class Source:
    """A push source of ``World`` and the app in front of it."""

    def __init__(self, world: World, config: SchemaConfig) -> None:
        self.world, self.config = world, config

    async def send(self, method: str, path: str = "", body: object = None, *, org: str | None = None) -> httpx.Response:
        claims = {"userId": CLIENT, "client_id": CLIENT, "orgId": org or self.world.org, "tokenType": "oauth",
                  "iss": "https://issuer.invalid", "scope": INGEST_SCOPE, "exp": 4_000_000_000}
        headers = {"Authorization": f"Bearer {jwt.encode(claims, SECRET, algorithm='HS256')}"}
        transport = httpx.ASGITransport(app=connectors_main.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            url = f"/api/v1/connectors/{self.world.conn}/ingest{path}"
            # A request comes with no org bound; the app binds the one of its token.
            sent = client.request(method, url, json=body, headers=headers)
            return await asyncio.create_task(sent, context=contextvars.Context())


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def source(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Source]:
    provider = await _connect(request.param, monkeypatch)
    world = World(provider)
    # Seeding and cleaning are this test's own reads and writes; each request binds its own org.
    with for_org(world.org, job="custom-source-test"):
        await world.seed()
        await provider.batch_update_nodes(
            [{"_key": world.conn, "id": world.conn, "type": "Custom Source", "ingestMode": "push",
              "ingestCredentials": [CLIENT]}], C.APPS.value)
        await world.open_doors()

        async def ask(org_id: str, addresses: Collection[str]) -> dict[str, push_addresses.AddressAnswer]:
            """The Node API's answer: who has each address."""
            known = {f"{n}@x.io": uid for n, (_, uid) in world.people.items()} if org_id == world.org else {}
            return {a: push_addresses.AddressAnswer(known.get(a)) for a in addresses}

        monkeypatch.setattr(push_addresses, "asker", lambda _config: ask)

        config = SchemaConfig(
            {config_node_constants.SECRET_KEYS.value: {"jwtSecret": SECRET, "scopedJwtSecret": SECRET[::-1]}},
            flags={CONFIG.ENABLE_CUSTOM_SOURCES: True},
        )
        service = connectors_main.app
        container = MagicMock()
        container.config_service.return_value = config
        monkeypatch.setattr(service, "container", container, raising=False)
        for name in ("get_initialized_container", "ensure_org_context"):
            if dependency := getattr(connectors_main, name, None):
                monkeypatch.setitem(service.dependency_overrides, dependency, lambda: None)
        monkeypatch.setattr(service.state, "graph_provider", provider, raising=False)
        monkeypatch.setattr(service.state, "custom_source_writer", None, raising=False)
        monkeypatch.setattr(service.state, "custom_source_processor", None, raising=False)
        monkeypatch.setattr(service.state, "custom_source_push", None, raising=False)
        monkeypatch.setattr(auth_module, "fetch_caller_role",
                            AsyncMock(return_value=CallerRole(CallerRoleStatus.VALID, "admin")))
        monkeypatch.setattr(processor_module.MessagingUtils, "create_producer_config_from_service", AsyncMock())
        monkeypatch.setattr(processor_module.MessagingFactory, "create_producer", MagicMock(return_value=AsyncMock()))
        await connectors_main.start_custom_source_writer(service, GraphDataStore(logger, provider), config, logger)
        try:
            yield Source(world, config)
        finally:
            try:
                await connectors_main.stop_custom_source_writer(service, logger)
                rows = ingest_rows_for(provider)
                for name, entity in (
                    (C.RECORDS.value, "item"), (C.RECORD_GROUPS.value, "container"), (C.GROUPS.value, "group"),
                ):
                    world.made[name] |= {row.id for row in (await rows.page(world.org, world.conn, entity, None, 1000)).rows}
                while await rows.delete_source_page(world.org, world.conn, 100):
                    pass
                await world.clean()
            finally:
                await _disconnect(provider)


def _access(version: int, *names: str) -> dict:
    grants = [{"type": "user", "email": f"{name}@x.io"} for name in names]
    return {"version": version, "inheritFrom": "none", "grants": grants}


async def test_a_container_pushed_over_the_route_is_stored_read_by_whom_it_names_and_deleted(source: Source) -> None:
    world = source.world
    box = {"id": "deals", "version": 1, "name": "Deals", "access": _access(1, "ann")}
    box_id = rules.internal_id(world.org, world.conn, "container", "deals")

    assert (await source.send("GET")).status_code == 200
    pushed = await source.send("POST", "/containers", {"containers": [box]})
    again = await source.send("POST", "/containers", {"containers": [box]})

    assert pushed.status_code == again.status_code == 200, (pushed.text, again.text)
    assert [r.get("error") for r in pushed.json()["results"]] == [None], pushed.text
    assert [r.get("error") for r in again.json()["results"]] == [None], again.text
    assert await world.readers(box_id) == {"ann"}

    status = await source.send("POST", "/status", {"containers": ["deals", "never-sent"]})
    assert status.status_code == 200, status.text
    known, unknown = status.json()["results"]
    assert "error" not in known and known["id"] == "deals", status.text
    assert (known["state"], unknown["state"]) == ("live", "unknown"), status.text
    assert (await source.send("GET", "/problems")).status_code == 200

    deleted = await source.send("POST", "/delete", {"deletes": [{"entity": "container", "id": "deals", "version": 2}]})
    assert deleted.status_code == 200 and deleted.json()["failed"] == 0, deleted.text
    assert await world.readers(box_id) == set()


@pytest.mark.parametrize("under_way", [False, True], ids=["deleted", "delete-under-way"])
async def test_nobody_gets_in_through_a_container_that_is_deleted(
    source: Source, monkeypatch: pytest.MonkeyPatch, saved_rows: SavedRows, under_way: bool,  # noqa: F811
) -> None:
    """``outer`` > ``mid`` > ``inner``, and ``mid`` goes. A delete is one transaction today: no step of it shows outside.
    The state in between is written here by hand: what is pushed below ``mid`` meanwhile must not reach ``mid``'s readers."""
    world = source.world
    follows = {"inheritFrom": "container", "combine": "any", "grants": []}

    def box(name: str, parent: str | None, *names: str) -> dict:
        own = _access(1, *names)
        return {"id": name, "version": 1, "name": name, "parent": parent,
                "access": {**own, "inheritFrom": "parent", "combine": "any"} if parent else own}

    def item(name: str, version: int, access: dict) -> dict:
        world.made[C.RECORDS.value].add(rules.internal_id(world.org, world.conn, "item", name))
        return {"id": name, "version": version, "title": name, "container": "inner", "content": {"none": "no_text"},
                "access": access}

    async def errors(path: str, body: dict) -> list[str | None]:
        answer = await source.send("POST", path, body)
        assert answer.status_code == 200, answer.text
        return [(r.get("error") or {}).get("code") for r in answer.json()["results"]]

    async def readers(entity: str, name: str) -> set[str]:
        return await world.readers(rules.internal_id(world.org, world.conn, entity, name))

    boxes = [box("outer", None, "ann"), box("mid", "outer", "bob"), box("inner", "mid")]
    assert await errors("/containers", {"containers": boxes}) == [None] * 3
    assert await errors("/items", {"items": [item("there", 1, _access(1, "ann"))]}) == [None]
    assert await readers("container", "inner") == {"ann", "bob"}

    if under_way:
        key = rules.internal_id(world.org, world.conn, "container", "mid")
        async with connectors_main.app.state.custom_source_processor.write_transaction() as tx:
            row = (await tx.lock_ingest_rows(world.org, world.conn, [RowKey(key, "container", "mid")]))[key]
            with saved_rows.by_hand():
                await tx.save_ingest_rows(world.org, [replace(row, state="deleting")])
    else:
        ids = [rules.internal_id(world.org, world.conn, *key) for key in
               (("container", "mid"), ("container", "inner"), ("item", "there"))]
        save, seen = GraphTransactionStore.save_ingest_rows, []

        async def watched(tx: GraphTransactionStore, *args: object) -> None:
            await save(tx, *args)
            rows = await _rows(source, ids)
            seen.append(([rows[i].state for i in ids], await world.readers(ids[1]), await world.readers(ids[2])))

        with monkeypatch.context() as patched:
            patched.setattr(GraphTransactionStore, "save_ingest_rows", watched)
            delete = {"entity": "container", "id": "mid", "version": 2, "cascade": True}
            assert await errors("/delete", {"deletes": [delete]}) == [None]
        assert len(seen) >= len(ids)
        assert all(step == (["live"] * 3, {"ann", "bob"}, {"ann"}) for step in seen), seen
        assert {row.state for row in (await _rows(source, ids)).values()} == {"deleted"}

    pushed = [item("there", 2, {"version": 2, **follows}), item("new", 2, {"version": 2, **follows})]
    refused = await errors("/items", {"items": pushed})

    assert refused == (["entity_deleting"] * 2 if under_way else ["item_deleted", "container_not_found"])
    assert await readers("item", "there") == ({"ann"} if under_way else set())
    assert await readers("item", "new") == set()
    if under_way:  # who is named on the entry itself is let in as ever
        assert await errors("/items", {"items": [item("there", 3, _access(3, "cat"))]}) == [None]
        assert await readers("item", "there") == {"cat"}
    else:
        assert await readers("container", "outer") == {"ann"}


async def _rows(source: Source, ids: list[str]) -> dict:
    provider = source.world.provider
    async with GraphDataStore(logger, provider).transaction() as tx:
        return await ingest_rows_for(provider).read_rows(tx.txn, source.world.org, source.world.conn, ids)


async def _in_org(org: str, work: Callable[[], Awaitable[None]]) -> None:
    """``work`` for another org than the one the test itself is bound to."""
    async def run() -> None:
        with for_org(org, job="custom-source-test"):
            await work()

    await asyncio.create_task(run(), context=contextvars.Context())


async def test_another_org_s_token_neither_reads_nor_writes_the_source(source: Source) -> None:
    # The other org exists and is active: one that does not would be refused for that alone.
    other = World(source.world.provider)
    box = {"id": "deals", "version": 1, "name": "Deals", "access": _access(1, "ann")}
    await _in_org(other.org, other.seed)
    try:
        described = await source.send("GET", org=other.org)
        pushed = await source.send("POST", "/containers", {"containers": [box]}, org=other.org)
    finally:
        await _in_org(other.org, other.clean)

    for answer in (described, pushed):
        assert (answer.status_code, answer.json()["detail"]["reasonCode"]) == (404, "not_found"), answer.text
    assert await source.world.readers(rules.internal_id(source.world.org, source.world.conn, "container", "deals")) == set()
