"""One user node per address on a real Neo4j: a person added while a connector writes its users, and two connectors that write the same person.

No test waits for a time: the first writer goes on as soon as Neo4j says that the second one waits for a lock, or fails when the second one is through
without having waited. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.registry.connector_registry import _org_app_edge
from app.core.org_context import for_org
from app.models.entities import AppUser
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.messaging.kafka.handlers.entity import EntityEventService
from tests.integration.real_graph import NEO4J_PASSWORD, backend_unavailable
from tests.support import it_backends

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Coroutine

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

APPS, ORGS, USERS = CollectionNames.APPS.value, CollectionNames.ORGS.value, CollectionNames.USERS.value
NOW = 1_700_000_000_000
DOM, PERSON = "dom@acme.com", "a" * 24
logger = logging.getLogger(__name__)
_schema_written: set[str] = set()       # once for this module: it takes seconds


class World:
    def __init__(self, graph: Neo4jProvider) -> None:
        self.graph, self.org = graph, uuid.uuid4().hex[:24]
        self.connectors = [f"c1-{self.org}", f"c2-{self.org}"]
        self.tasks: list[asyncio.Task] = []
        container = MagicMock(connectors_map={})
        container.config_service.return_value.get_config = AsyncMock(return_value=None)
        self.events = EntityEventService(logger, graph, container)
        self.events._get_or_create_knowledge_base = AsyncMock(return_value={})

    def start(self, writer: Coroutine) -> asyncio.Task:
        self.tasks.append(asyncio.create_task(writer))
        return self.tasks[-1]

    async def person_added(self) -> bool:
        return await self.events._handle_user_added({"orgId": self.org, "userId": PERSON, "email": DOM, "fullName": "Dom"})

    @contextlib.asynccontextmanager
    async def users_written(self, connector: int, email: str, *, is_guest: bool = False) -> AsyncIterator[None]:
        """A connector's user write, not committed inside the block."""
        user = AppUser(app_name=Connectors.JIRA, connector_id=self.connectors[connector], id=f"stub{connector}-{self.org}", source_user_id=f"src{connector}",
                       email=email, full_name="Dom", is_guest=is_guest)
        transaction = await self.graph.begin_transaction([], [])
        try:
            await self.graph.batch_upsert_app_users([user], transaction, org_id=self.org)
            yield
        except BaseException:
            await self.graph.rollback_transaction(transaction)
            raise
        await self.graph.commit_transaction(transaction)

    async def sync(self, connector: int, email: str, *, is_guest: bool = False) -> None:
        async with self.users_written(connector, email, is_guest=is_guest):
            pass

    async def waits_for_a_lock(self, writer: asyncio.Task) -> None:
        for _ in range(300):
            rows = await self.graph.client.execute_query(      # a writer of this world only: other tests share the server
                "SHOW TRANSACTIONS YIELD status, parameters WHERE status STARTS WITH 'Blocked' AND parameters.org_id = $org RETURN count(*) AS waiting",
                {"org": self.org},
            )
            if rows[0]["waiting"]:
                return
            assert not writer.done(), "it wrote the address without waiting for the other writer of it"
            await asyncio.sleep(0.1)
        raise AssertionError("the second writer neither waited nor ended")

    async def users(self) -> list[tuple[bool, int]]:
        """Every user of the address: active, and linked to so many connectors."""
        rows = await self.graph.client.execute_query(
            "MATCH (u:User {orgId: $org}) RETURN u.isActive AS active, COUNT { (u)-[:USER_APP_RELATION]->(:App) } AS links ORDER BY u.id", {"org": self.org},
        )
        return [(r["active"], r["links"]) for r in rows]


@pytest.fixture
async def w(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    monkeypatch.setenv("NEO4J_URI", it_backends.endpoint("NEO4J_IT_URI"))
    monkeypatch.setenv("NEO4J_USERNAME", "neo4j")
    monkeypatch.setenv("NEO4J_PASSWORD", NEO4J_PASSWORD)
    monkeypatch.setenv("NEO4J_DATABASE", "neo4j")
    graph = Neo4jProvider(logger=logger, config_service=MagicMock())
    try:
        assert await graph.connect()
        if (uri := it_backends.endpoint("NEO4J_IT_URI")) not in _schema_written:
            await graph.ensure_schema()
            _schema_written.add(uri)
    except Exception as exc:
        backend_unavailable("neo4j", exc)
    world = World(graph)
    try:
        with for_org(world.org, job="it"):
            await graph.batch_upsert_nodes([{"id": world.org, "accountType": "enterprise", "name": "Acme", "isActive": True, "createdAtTimestamp": NOW, "updatedAtTimestamp": NOW}], ORGS)
            await graph.batch_upsert_nodes([{"id": c, "orgId": world.org, "name": "Jira", "type": Connectors.JIRA.value, "appGroup": "Atlassian", "scope": "team", "isActive": True,
                                             "createdAtTimestamp": NOW, "updatedAtTimestamp": NOW} for c in world.connectors], APPS)
            await graph.batch_create_edges([_org_app_edge(world.org, c, NOW) for c in world.connectors], CollectionNames.ORG_APP_RELATION.value)
            yield world
    finally:
        await asyncio.gather(*world.tasks, return_exceptions=True)
        await graph.client.execute_query("MATCH (n) WHERE n.orgId = $org OR n.id = $org DETACH DELETE n", {"org": world.org})
        await graph.disconnect()


async def test_a_person_added_during_a_connectors_user_write_adopts_its_user(w: World) -> None:
    async with w.users_written(0, "Dom@Acme.com"):
        added = w.start(w.person_added())
        await w.waits_for_a_lock(added)

    assert await added
    assert await w.users() == [(True, 1)]


async def test_a_connectors_user_write_during_a_person_added_links_that_person(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    look, looked, go_on = w.graph.get_user_by_email, asyncio.Event(), asyncio.Event()

    async def looks_and_stops(*args: object, **kwargs: object) -> object:
        found = await look(*args, **kwargs)
        if not looked.is_set():
            looked.set()
            await go_on.wait()
        return found

    monkeypatch.setattr(w.graph, "get_user_by_email", looks_and_stops)
    added = w.start(w.person_added())
    await looked.wait()                 # nobody has the address yet, and the person is not written either
    sync = w.start(w.sync(0, "DOM@acme.com"))
    try:
        await w.waits_for_a_lock(sync)
    finally:
        go_on.set()
    await asyncio.gather(added, sync)

    assert await w.users() == [(True, 1)]


@pytest.mark.parametrize("is_guest", [False, True])
async def test_two_connectors_writing_users_of_one_address_write_one_user(w: World, is_guest: bool) -> None:
    async with w.users_written(0, "Dom@Acme.com", is_guest=is_guest):
        other = w.start(w.sync(1, "dom@ACME.com", is_guest=is_guest))
        await w.waits_for_a_lock(other)
    await other

    assert await w.users() == [(False, 2)]


@pytest.mark.parametrize("bootstrap", [True, False], ids=["a first request", "the event"])
async def test_a_user_is_written_on_the_one_connection_its_writer_holds(w: World, monkeypatch: pytest.MonkeyPatch, bootstrap: bool) -> None:
    """A pool of one: the check of the unique id, asked once per process, must not wait for a second connection."""
    monkeypatch.setenv("NEO4J_MAX_CONNECTION_POOL_SIZE", "1")
    alone = Neo4jProvider(logger=logger, config_service=MagicMock())
    assert await alone.connect()
    try:
        monkeypatch.setattr(w.events, "graph_provider", alone)
        assert await w.events._handle_user_added({"orgId": w.org, "userId": PERSON, "email": DOM, "fullName": "Dom"}, bootstrap=bootstrap)
    finally:
        await alone.disconnect()
    assert await w.users() == [(True, 0)]
