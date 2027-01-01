"""Linear access on real Neo4j, ArangoDB and PostgreSQL: PipesHub must show each user what Linear does.

The Linear connector, its data source and GraphQL documents, the production processor
and the graph run for real; only Linear's servers are faked (``linear_workspace``). After
each sync every user's readable set is compared with Linear's own rules, for every record
the connector wrote (issues, attachments, documents, files), through both the batch access
check and search, which trusts a team declared ``RECORD_GROUP_LEVEL`` without a per-record
check. Each scenario is a way the connector has leaked or lost access before.

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD, and PG_CORE_URL with PG_POOLER=none
(scripts/prepare_pg_test_db.sh); the PostgreSQL cases skip without PG_CORE_URL.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import types
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.sync_runner import (
    _begin_full_sync_run,
    _unlink_what_full_sync_missed,
)
from app.connectors.sources.linear import connector as connector_module
from app.connectors.sources.linear import source_reconciler
from app.connectors.sources.linear.connector import LinearConnector
from app.connectors.sources.linear.cycles import cycle_external_id
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.sources.client.graphql.client import GraphQLClient
from app.sources.external.linear import linear as datasource_module
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.graph_db.linear_workspace import (
    Attachment,
    Comment,
    Cycle,
    Document,
    Issue,
    LinearWorkspace,
    Link,
    Project,
    ProjectUpdate,
    Team,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.core.db import KernelDB
    from app.models.entities import Record
    from app.models.permission import Permission
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.sources.client.graphql.response import GraphQLResponse

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "linear_access_it"
logger = logging.getLogger("linear-access-it")


class _Config:
    def __init__(self, connector_id: str, config: dict[str, Any]) -> None:
        self.path, self.config = f"/services/connectors/{connector_id}/config", config
        self.values: dict[str, object] = {}  # the listed-authenticators marker

    async def get_config(self, path: str, default: object = None, **_: object) -> object:
        return self.config if path == self.path else self.values.get(path, default)

    async def create_config_if_absent(self, path: str, value: object, **_: object) -> bool:
        if path in self.values:
            return False
        self.values[path] = value
        return True

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        return [k for k in self.values if k.startswith(directory)]


@dataclass
class _Env:
    graph: IGraphDBProvider
    ws: LinearWorkspace
    org_id: str
    connector_id: str
    processor: DataSourceEntitiesProcessor
    config: dict[str, Any]
    user_ids: dict[str, str]  # email -> PipesHub userId
    connector: LinearConnector | None = None
    pg: KernelDB | None = None  # set on PostgreSQL
    pg_copied: bool = False

    # ------------------------------------------------------------------ sync

    async def _connector(self) -> LinearConnector:
        if self.connector is None:
            self.connector = LinearConnector(
                logger, self.processor, GraphDataStore(logger, self.graph), _Config(self.connector_id, self.config),
                self.connector_id, "team", "it-admin",
            )
            self.connector.notify = AsyncMock()
            assert await self.connector.init() is True
        return self.connector

    async def sync(self) -> None:
        connector = await self._connector()
        self.ws.tick()
        await connector.run_sync()
        self.ws.tick(5 * 60_000)  # syncs run minutes apart; the connector re-reads a short overlap

    async def full_sync(self, *, complete: bool = True) -> None:
        """A full sync as the platform runs one, which every filter change asks for: the
        checkpoints are forgotten, the connector syncs, then the platform unlinks every
        node that sync did not write. A sync that skipped part of the source
        (``complete=False``) unlinks nothing and owes the platform one more full sync."""
        connector = await self._connector()
        await self.graph.delete_sync_points_by_connector_id(connector_id=self.connector_id)
        processor, seen = _begin_full_sync_run(connector, self.connector_id)
        assert seen is not None
        try:
            await self.sync()
            owes_nothing = await _unlink_what_full_sync_missed(connector, self.connector_id, self.graph, logger, seen)
            assert owes_nothing is complete
        finally:
            processor.end_full_sync_run(self.connector_id, seen)

    def select_teams(self, *teams: Team) -> None:
        self.config["filters"]["sync"]["values"]["team_ids"] = {
            "operator": "in", "type": "list", "value": [t.id for t in teams]}

    def until(self, end: int) -> None:
        """Only what was last edited before this instant."""
        self.config["filters"]["sync"]["values"]["modified"] = {
            "operator": "is_before", "type": "datetime", "value": {"start": None, "end": end}}

    # ------------------------------------------------------------------ reading the graph

    async def records(self) -> list[dict[str, Any]]:
        docs = await self.graph.get_nodes_by_filters(CollectionNames.RECORDS.value, {"connectorId": self.connector_id})
        return [{**d, "id": d.get("id") or d.get("_key")} for d in docs
                if not d.get("isPlaceholder") and not d.get("isDeleted")]

    async def gate(self) -> set[str]:
        """Emails of the users the connector is attached to (the app-user relation)."""
        return {u.email for u in await self.processor.get_all_app_users(self.connector_id, raise_on_error=True)}

    async def ticket_names(self) -> set[str]:
        return {d["recordName"] for d in await self.records() if d["recordType"] == "TICKET"}

    async def record(self, external_id: str) -> dict[str, Any] | None:
        return next((d for d in await self.records() if d.get("externalRecordId") == external_id), None)

    async def stored_id(self, external_id: str) -> str | None:
        """The record's id, stubs included."""
        docs = await self.graph.get_nodes_by_filters(
            CollectionNames.RECORDS.value, {"connectorId": self.connector_id, "externalRecordId": external_id})
        return next((d.get("id") or d.get("_key") for d in docs or [] if not d.get("isDeleted")), None)

    async def readable(self, email: str) -> set[str]:
        """Record ids the user may read by the access check, by search, or by browsing."""
        return set().union(*await self.access(email))

    async def _copy_for_listing(self) -> None:
        """PostgreSQL lists from typed tables its maintenance worker fills from the graph's change log; no worker runs
        here, so its two steps do: the first copy of the connector, then the changes since."""
        if self.pg is None:
            return
        from app.services.graph_db.postgres.kg import backfill
        from app.services.graph_db.postgres.kg.drainer import drain_org

        await drain_org(self.pg, self.org_id)
        if not self.pg_copied:
            assert (await backfill.backfill(self.pg, self.org_id, self.connector_id, enforce=True)).flipped
            self.pg_copied = True

    async def listed(self, email: str) -> set[str]:
        """Record ids the Knowledge Hub lists for the user (All Records, flattened)."""
        await self._copy_for_listing()
        ids: set[str] = set()
        cursor = None
        for _ in range(50):
            page = await KnowledgeHubService(logger, self.graph).get_nodes(
                user_id=self.user_ids[email], org_id=self.org_id, flattened=True, origins=["CONNECTOR"],
                limit=200, cursor=cursor)
            assert page.success and not page.preparing, page.error
            ids |= {item.id for item in page.items}
            cursor = page.pagination.nextCursor if page.pagination else None
            if not cursor:
                return ids
        raise AssertionError("the Knowledge Hub listing did not end")

    async def access(self, email: str) -> tuple[set[str], set[str], set[str]]:
        """Record ids the user may read by the access check, those search finds for them,
        and those the Knowledge Hub lists for them."""
        docs = await self.records()
        ids = [d["id"] for d in docs]
        checked = await self.graph.filter_accessible_record_ids(ids, self.user_ids[email], self.org_id)
        # Search returns indexed records only; stand in for the indexing service.
        for doc in docs:
            await self.graph.update_node(doc["id"], CollectionNames.RECORDS.value, {
                "indexingStatus": "COMPLETED", "virtualRecordId": doc.get("virtualRecordId") or f"vr-{doc['id']}"})
        searched = await self.graph.get_accessible_virtual_record_ids(
            self.user_ids[email], self.org_id, raise_on_error=True)
        return set(checked), set(searched.values()) & set(ids), await self.listed(email) & set(ids)

    async def browse(self, email: str, node_id: str, kind: str) -> list[str]:
        """The names the Knowledge Hub lists directly under a team ("recordGroup") or a record ("record")."""
        await self._copy_for_listing()
        page = await KnowledgeHubService(logger, self.graph).get_nodes(
            user_id=self.user_ids[email], org_id=self.org_id, parent_id=node_id, parent_type=kind, limit=200)
        assert page.success, page.error
        return sorted(item.name for item in page.items)

    async def group_id(self, team: Team) -> str:
        docs = await self.graph.get_nodes_by_filters(
            CollectionNames.RECORD_GROUPS.value, {"connectorId": self.connector_id, "externalGroupId": team.id})
        return docs[0].get("id") or docs[0]["_key"]

    def sent_for_indexing(self) -> list[str]:
        """The ids of the records sent since the last call, one for each time."""
        calls = self.processor.messaging_producer.send_messages.call_args_list
        sent = [m["payload"]["recordId"] for call in calls for _, m in call.args[1] if m["eventType"] == "newRecord"]
        calls.clear()
        return sorted(sent)

    # ------------------------------------------------------------------ the oracle

    def in_scope(self, item: Issue | Project | Cycle) -> bool:
        """Whether the sync filters cover an issue, project or cycle. What they leave out may
        stay stored, but nobody may read it."""
        values = self.config["filters"]["sync"]["values"]
        team_filter = values.get("team_ids") or {}
        team_ids = set(team_filter.get("value") or [])
        if team_ids:
            teams = {t.id for t in item.teams} if isinstance(item, Project) else {item.team.id}
            excluding = team_filter.get("operator") == "not_in"
            if (teams <= team_ids) if excluding else not (teams & team_ids):
                return False
        start = ((values.get("created") or {}).get("value") or {}).get("start")
        end = ((values.get("modified") or {}).get("value") or {}).get("end")
        return not (start and item.created_at < start) and not (end and item.updated_at > end)

    def synced_team_ids(self) -> set[str]:
        """The teams the sync files records under: those the syncing account sees that the
        team filter keeps."""
        team_filter = self.config["filters"]["sync"]["values"].get("team_ids") or {}
        team_ids = set(team_filter.get("value") or [])
        excluding = team_filter.get("operator") == "not_in"
        return {t.id for t in self.ws.teams if self.ws.can_see_team(self.ws.sync_user, t)
                and (not team_ids or ((t.id not in team_ids) if excluding else (t.id in team_ids)))}

    def readers(self, item: Issue | Project | Cycle) -> set[str]:
        """Emails of the users PipesHub shows an issue or project to. Linear shows a project
        in several teams to the readers of any of them; PipesHub does so for the teams it
        syncs, as a team outside the sync adds no readers."""
        if not isinstance(item, Project):
            return self.ws.readers(item)
        synced = self.synced_team_ids()
        teams = [t for t in item.teams if t.id in synced]
        if item.trashed:
            return set()
        return {u.email for u in self.ws.users if any(self.ws.can_see_team(u, t) for t in teams)}

    def owners(self, doc: dict[str, Any]) -> list[Issue | Project | Cycle]:
        """The Linear issues, projects or cycles a record's content comes from."""
        external_id = str(doc.get("externalRecordId") or "")
        for cycle in self.ws.cycles:
            if external_id == cycle_external_id(cycle.id):
                return [] if cycle.archived_at else [cycle]
        for issue in self.ws.issues:
            if external_id == issue.id or any(external_id == c.id for c in [*issue.attachments, *issue.documents]):
                return [issue]
        for project in self.ws.projects:
            if external_id == project.id or any(external_id == c.id for c in [*project.links, *project.documents]):
                return [project]
        # A file is one record per issue or project that links it (``<url>#parent=<id>``).
        url, _, parent = external_id.partition("#parent=")
        if not url:
            return []
        linking = [i for i in self.ws.issues if url in " ".join([i.description, *(c.body for c in i.comments)])] + [
            p for p in self.ws.projects if url in p.content]
        return [o for o in linking if not parent or o.id == parent]

    async def assert_matches_linear(self) -> None:
        """Every user reads exactly what Linear shows them; nothing gone from Linear is kept."""
        docs = await self.records()
        problems: list[str] = []
        expected: dict[str, set[str]] = {}
        for doc in docs:
            owners = self.owners(doc)
            name = f"{doc.get('recordType')} {doc.get('recordName')}"
            if not owners or all(o.trashed for o in owners):
                problems.append(f"{name} is stored but gone from Linear")
            covered = [o for o in owners if self.in_scope(o)]
            if doc.get("recordType") == "FILE":
                # A file is one record per issue that links it, or one record for all of them.
                expected[doc["id"]] = set().union(*(self.readers(o) for o in covered)) if covered else set()
            else:
                expected[doc["id"]] = self.readers(owners[0]) if owners and owners[0] in covered else set()
        for email in self.user_ids:
            checked, searched, listed = await self.access(email)
            for doc in docs:
                name = f"{doc.get('recordType')} {doc.get('recordName')!r}"
                allowed = email in expected[doc["id"]]
                if doc["id"] in checked | searched | listed and not allowed:
                    problems.append(f"{email} can reach {name}, which Linear hides from them")
                elif allowed and doc["id"] not in checked:
                    problems.append(f"{email} cannot read {name}, which Linear shows them")
                elif allowed and doc["id"] not in searched:
                    problems.append(f"{email} cannot find {name} in search, which Linear shows them")
                elif allowed and doc["id"] not in listed:
                    problems.append(f"{email} cannot browse to {name}, which Linear shows them")
        assert not problems, "PipesHub disagrees with Linear:\n  " + "\n  ".join(sorted(problems))


async def _remove(graph: IGraphDBProvider, org_id: str, connector_id: str, user_keys: list[str]) -> None:
    with contextlib.suppress(Exception):
        await graph.delete_connector_instance(connector_id, org_id)
    if isinstance(graph, Neo4jProvider):
        await graph.client.execute_query(
            "MATCH (n) WHERE n.connectorId = $c OR n.id IN $ids DETACH DELETE n",
            parameters={"c": connector_id, "ids": [connector_id, org_id, *user_keys]},
        )
        return
    for collection in (CollectionNames.RECORDS.value, CollectionNames.TICKETS.value, CollectionNames.FILES.value,
                       CollectionNames.LINKS.value, CollectionNames.WEBPAGES.value,
                       CollectionNames.RECORD_GROUPS.value, CollectionNames.GROUPS.value):
        with contextlib.suppress(Exception):
            await graph.http_client.execute_aql(
                f"FOR d IN {collection} FILTER d.connectorId == @c REMOVE d IN {collection}", {"c": connector_id})
    for collection, keys in ((CollectionNames.USERS.value, user_keys), (CollectionNames.APPS.value, [connector_id]),
                             (CollectionNames.ORGS.value, [org_id])):
        await graph.http_client.execute_aql(
            f"FOR k IN @keys REMOVE k IN {collection} OPTIONS {{ignoreErrors: true}}", {"keys": keys})


@contextlib.asynccontextmanager
async def _postgres(org_id: str) -> AsyncIterator[tuple[IGraphDBProvider, KernelDB]]:
    if not os.environ.get("PG_CORE_URL"):
        pytest.skip("PG_CORE_URL is not set")
    from app.core.db import DbConfig, KernelDB
    from app.core.org_context import OrgContext, bind
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    db = KernelDB(DbConfig.from_env("connectors"))
    await db.start()
    try:
        with bind(OrgContext(org_id, None, "job", "job:test", "t")):
            try:
                yield PostgresGraphProvider(logger, db), db
            finally:
                await db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org_id), write=True)
                await db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org_id), write=True)
    finally:
        await db.close()


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def env(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Env]:
    async with linear_env(request.param, monkeypatch) as environment:
        yield environment


@contextlib.asynccontextmanager
async def linear_env(store: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Env]:
    """The Linear connector over a fake workspace and a real ``store`` (neo4j, arango or postgres), for a suite's own
    ``env`` fixture: the store a file names in its fixture's params is what selects its cases in CI."""
    # A full sync owed by one that skipped part of the source is remembered per process.
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())
    run = uuid.uuid4().hex[:10]
    org_id, connector_id = uuid.uuid4().hex[:24], f"linear-{run}"  # PostgreSQL takes only this shape of org id
    async with contextlib.AsyncExitStack() as cleanup:
        user_keys: list[str] = []
        db: KernelDB | None = None
        if store == "postgres":
            graph, db = await cleanup.enter_async_context(_postgres(org_id))
        else:
            try:
                graph = await (connect_neo4j(logger, monkeypatch) if store == "neo4j"
                               else connect_arango(logger, ARANGO_DB))
            except Exception as exc:
                backend_unavailable(store, exc)
            disconnect = getattr(graph, "disconnect", None)
            if disconnect is not None:
                cleanup.push_async_callback(disconnect)
            cleanup.push_async_callback(_remove, graph, org_id, connector_id, user_keys)

        ws = LinearWorkspace(url_key=f"acme{uuid.uuid4().hex[:6]}")

        async def execute(
            client: GraphQLClient, query: str, variables: dict[str, Any] | None = None, operation_name: str | None = None,
        ) -> GraphQLResponse:
            assert client.endpoint == "https://api.linear.app/graphql", client.endpoint
            if ws.token not in str(client.headers.get("Authorization")):
                return ws.unauthenticated()
            return await ws.execute(query, variables)

        monkeypatch.setattr(GraphQLClient, "execute", execute)
        transport = ws.http()
        shim = types.SimpleNamespace(**{n: getattr(httpx, n) for n in dir(httpx) if not n.startswith("__")})
        shim.AsyncClient = lambda *a, **kw: httpx.AsyncClient(*a, **{**kw, "transport": transport})
        monkeypatch.setattr(datasource_module, "httpx", shim)
        # Retries wait seconds between attempts; the fake answers at once.
        aio = types.SimpleNamespace(**{n: getattr(asyncio, n) for n in dir(asyncio) if not n.startswith("__")})
        aio.sleep = AsyncMock()
        monkeypatch.setattr(connector_module, "asyncio", aio)
        monkeypatch.setattr(connector_module, "get_epoch_timestamp_in_ms", lambda: ws.now)

        now = get_epoch_timestamp_in_ms()
        assert await graph.batch_upsert_nodes(
            [{"id": org_id, "name": "Acme", "accountType": "enterprise", "isActive": True,
              "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.ORGS.value)
        assert await graph.batch_upsert_nodes(
            [{"id": connector_id, "orgId": org_id, "name": "Linear", "type": "Linear", "appGroup": "Linear",
              "scope": "team", "isActive": True, "isConfigured": True, "isAuthenticated": True,
              "authType": "API_TOKEN", "createdBy": "it-admin", "createdAtTimestamp": now, "updatedAtTimestamp": now}],
            collection=CollectionNames.APPS.value)

        processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), InMemoryConfigService())
        processor.org_id = org_id
        processor.messaging_producer = AsyncMock()
        processor.messaging_producer.send_messages.side_effect = lambda _topic, messages, **_: [True] * len(messages)
        config = {"auth": {"authType": "API_TOKEN", "apiToken": ws.token}, "credentials": {},
                  "filters": {"sync": {"values": {}}, "indexing": {"values": {}}}}
        environment = _Env(graph, ws, org_id, connector_id, processor, config, {}, pg=db)

        async def add_user(email: str, *, in_org: bool = True) -> None:
            key, user_id = f"{run}-{uuid.uuid4().hex[:8]}", f"user-{uuid.uuid4().hex[:10]}"
            user_keys.append(key)
            assert await graph.batch_upsert_nodes(
                [{"id": key, "userId": user_id, "orgId": org_id, "email": email, "fullName": email, "isActive": True,
                  "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.USERS.value)
            if in_org:
                assert await graph.batch_create_edges(
                    [{"from_id": key, "from_collection": CollectionNames.USERS.value, "to_id": org_id,
                      "to_collection": CollectionNames.ORGS.value, "entityType": "ORGANIZATION",
                      "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.BELONGS_TO.value)
            environment.user_ids[email] = user_id

        environment.add_user = add_user  # type: ignore[attr-defined]
        yield environment
        assert not ws.gaps, f"the connector asked for what the fake Linear does not model: {sorted(set(ws.gaps))}"


def _name(issue: Issue) -> str:
    """The record name the connector gives an issue."""
    return f"[{issue.identifier}] {issue.title}"


async def _people(env: _Env, *names: str, guests: tuple[str, ...] = (), suspended: tuple[str, ...] = ()) -> dict[str, Any]:
    """Linear users, each with a PipesHub account of the same email, plus a PipesHub user
    with no Linear account. The sync account is an admin member of every team it syncs."""
    people = {n: env.ws.user(n.title(), guest=n in guests, active=n not in suspended) for n in ("sync", *names)}
    env.ws.sync_user = people["sync"]
    for person in people.values():
        await env.add_user(person.email)  # type: ignore[attr-defined]
    await env.add_user(f"outsider@{env.ws.url_key}.example")  # type: ignore[attr-defined]
    return people


# ---------------------------------------------------------------------- the permission model

async def test_team_visibility_hierarchy_matches_linear(env: _Env) -> None:
    """Public, private and restricted teams, sub-teams, guests and suspended accounts."""
    p = await _people(env, "alice", "bob", "carol", "gail", "sam", "rita", guests=("gail",), suspended=("sam",))
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"], p["bob"], p["sam"]])
    portal = ws.team("PORTAL", members=[p["sync"], p["gail"]])
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"]])
    secops = ws.team("SECOPS", visibility="restricted", parent=sec, members=[p["sync"], p["rita"]])
    eng_web = ws.team("ENGWEB", parent=eng, members=[p["sync"], p["carol"]])
    eng_hr = ws.team("ENGHR", visibility="private", parent=eng, members=[p["sync"], p["carol"]])
    for team in (eng, portal, sec, secops, eng_web, eng_hr):
        ws.issue(team, f"{team.key} roadmap")

    await env.sync()

    await env.assert_matches_linear()
    # Spot checks of the rules the oracle encodes, so a fake change cannot weaken them unseen.
    assert ws.readers(ws.issues[0]) >= {p["alice"].email, p["bob"].email, p["carol"].email}
    assert p["gail"].email not in ws.readers(ws.issues[0]), "guests see only their own teams"
    assert p["sam"].email not in ws.readers(ws.issues[0]), "suspended accounts see nothing"
    assert p["alice"].email in ws.readers(ws.issues[3]), "a restricted team is open to its parent's members"
    assert p["bob"].email not in ws.readers(ws.issues[5]), "a private sub-team is closed to its parent's members"


async def test_a_team_filter_keeps_the_hierarchy(env: _Env) -> None:
    """Syncing only a restricted sub-team still grants its private parent's members."""
    p = await _people(env, "alice", "rita", "bob")
    ws = env.ws
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"]])
    secops = ws.team("SECOPS", visibility="restricted", parent=sec, members=[p["sync"], p["rita"]])
    ws.team("ENG", members=[p["sync"], p["bob"]])
    ws.issue(sec, "Pen test scope")
    rotate = ws.issue(secops, "Rotate the on-call keys")
    env.select_teams(secops)

    await env.sync()

    assert await env.ticket_names() == {_name(rotate)}
    await env.assert_matches_linear()


async def test_a_sub_team_synced_without_its_parent_stays_readable(env: _Env) -> None:
    """The filter selects sub-teams only. Their groups hang under parents the sync does
    not cover, which must not be cleaned away as deselected on a later sync."""
    p = await _people(env, "alice", "bob", "carol")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"]])
    web = ws.team("WEB", visibility="private", parent=eng, members=[p["sync"], p["bob"]])
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"]])
    ops = ws.team("OPS", visibility="restricted", parent=sec, members=[p["sync"], p["carol"]])
    ws.issue(eng, "Not synced")
    ws.issue(web, "Landing page")
    ws.issue(ops, "Rotate keys")
    env.select_teams(web, ops)

    for _ in range(3):
        await env.sync()
        assert await env.ticket_names() == {_name(ws.issues[1]), _name(ws.issues[2])}
        await env.assert_matches_linear()


async def test_a_parent_team_pass_leaves_its_sub_teams_out(env: _Env) -> None:
    """Linear's team filter also returns the sub-teams' issues. Syncing the parent alone
    must not pull in a private sub-team the filter left out."""
    p = await _people(env, "alice", "bob")
    ws = env.ws
    sal = ws.team("SAL", visibility="private", members=[p["sync"], p["alice"], p["bob"]])
    mar = ws.team("MAR", visibility="private", parent=sal, members=[p["sync"], p["alice"]])
    deal = ws.issue(sal, "Renewal pricing")
    ws.issue(mar, "Campaign budget", attachments=[Attachment("Plan", "https://docs.example/plan")])
    env.select_teams(sal)

    for _ in range(2):
        await env.sync()
        assert await env.ticket_names() == {_name(deal)}
        assert {d["recordType"] for d in await env.records()} == {"TICKET"}, "the sub-team's attachment was synced"
        await env.assert_matches_linear()


async def test_narrowing_and_widening_the_team_filter(env: _Env) -> None:
    """A filter change runs a full sync. What the narrower filter leaves out stays stored
    and readable by nobody; once the filter widens it is readable again, as the same record."""
    p = await _people(env, "alice", "bob")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"], p["bob"]])
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"]])
    build = ws.issue(eng, "Build pipeline", attachments=[Attachment("CI", "https://ci.example/1")])
    audit = ws.issue(sec, "Access review")
    await env.sync()
    assert await env.ticket_names() == {_name(build), _name(audit)}
    kept = {x.id: (await env.record(x.id))["id"] for x in (build, build.attachments[0])}

    env.select_teams(sec)
    await env.full_sync()
    assert {x: (await env.record(x) or {}).get("id") for x in kept} == kept, "a deselected team's record was deleted"
    for email in env.user_ids:
        assert not set(kept.values()) & await env.readable(email), f"{email} still reads the deselected team"
    await env.assert_matches_linear()

    env.config["filters"]["sync"]["values"] = {}
    await env.full_sync()
    assert {x: (await env.record(x) or {}).get("id") for x in kept} == kept, "the records were created again"
    assert set(kept.values()) <= await env.readable(p["bob"].email)
    await env.assert_matches_linear()


async def test_narrowing_the_created_date_filter_keeps_older_issues_unreadable(env: _Env) -> None:
    """Issues created before a newly set date stay stored, and nobody can read them. An old
    parent of a newer sub-issue stays as a stub, so the sub-issue keeps its place and readers."""
    p = await _people(env, "alice")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"]])
    old = ws.issue(eng, "Old task", attachments=[Attachment("Spec", "https://docs.example/spec")])
    await env.sync()
    cut = ws.tick()
    # Written while its parent is stored, so it hangs under the parent, which falls outside the new range
    new = ws.issue(eng, "New task", parent=old)
    await env.sync()
    old_ids = {await env.stored_id(x.id) for x in (old, old.attachments[0])}

    env.config["filters"]["sync"]["values"]["created"] = {
        "operator": "is_after", "type": "datetime", "value": {"start": cut, "end": None}}
    await env.full_sync()

    assert {await env.stored_id(x.id) for x in (old, old.attachments[0])} == old_ids, (
        "an issue the date filter leaves out was deleted")
    assert await env.record(old.id) is None, "the old parent is not a stub"
    assert not old_ids & await env.readable(p["alice"].email)
    assert (await env.record(new.id))["id"] in await env.readable(p["alice"].email)
    await env.assert_matches_linear()

    # A new comment brings an issue back for re-reading; one the filter leaves out stays out.
    now = ws.tick()
    old.comments.append(Comment("Still relevant?", p["alice"], created_at=now, updated_at=now))
    await env.sync()
    assert not old_ids & await env.readable(p["alice"].email)
    await env.assert_matches_linear()


async def test_a_full_sync_that_fails_partway_takes_no_access_away(env: _Env) -> None:
    """A team whose issues could not be read is not counted as read: the platform must
    not unlink what that sync did not get to write."""
    p = await _people(env, "alice")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"]])
    for n in range(120):
        ws.issue(eng, f"Issue {n:03d}")
    await env.sync()
    await env.assert_matches_linear()

    ws.failing["issues"] = lambda variables: bool(variables.get("after"))  # every later page, every retry
    await env.full_sync(complete=False)
    del ws.failing["issues"]

    await env.assert_matches_linear()


async def test_a_created_date_filter_keeps_access_exact(env: _Env) -> None:
    """Sub-issues created after the cut-off are synced; their older parents are not."""
    p = await _people(env, "alice", "bob")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"], p["bob"]])
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"]])
    old_epic = ws.issue(sec, "Old epic")
    ws.issue(eng, "Old task")
    cut = ws.tick()
    new_child = ws.issue(sec, "New sub-task", parent=old_epic)
    new_task = ws.issue(eng, "New task")
    env.config["filters"]["sync"]["values"]["created"] = {
        "operator": "is_after", "type": "datetime", "value": {"start": cut, "end": None}}

    for _ in range(2):
        await env.sync()
        assert await env.ticket_names() == {_name(new_child), _name(new_task)}
        await env.assert_matches_linear()


async def test_turning_off_issue_indexing_keeps_the_records_readable(env: _Env) -> None:
    p = await _people(env, "alice")
    ws = env.ws
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"]])
    ws.issue(sec, "Pen test", attachments=[Attachment("Scope", "https://docs.example/scope")])
    env.config["filters"]["indexing"]["values"]["issues"] = {"operator": "is", "type": "boolean", "value": False}

    await env.sync()

    statuses = {d["recordType"]: d.get("indexingStatus") for d in await env.records()}
    assert statuses["TICKET"] == "AUTO_INDEX_OFF", statuses
    assert statuses["LINK"] != "AUTO_INDEX_OFF", "turning issues off also turned off their attachments"
    await env.assert_matches_linear()


async def test_membership_and_visibility_changes_reach_access(env: _Env) -> None:
    p = await _people(env, "alice", "bob")
    ws = env.ws
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"], p["bob"]])
    ws.issue(sec, "Incident review")
    await env.sync()
    await env.assert_matches_linear()

    sec.members.remove(p["bob"])
    await env.sync()
    await env.assert_matches_linear()

    sec.visibility = "public"
    await env.sync()
    await env.assert_matches_linear()

    p["alice"].active = False  # suspended in Linear
    await env.sync()
    await env.assert_matches_linear()


async def test_a_deactivated_person_loses_the_connector_and_gets_it_back(env: _Env) -> None:
    """A suspended Linear account is gone from Linear's user list. Its connector access goes
    with it on the next sync; reactivating the account brings the access back."""
    p = await _people(env, "alice", "bob")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"], p["bob"]])
    ws.issue(eng, "Roadmap")
    await env.sync()
    assert {p["alice"].email, p["bob"].email} <= await env.gate()
    await env.assert_matches_linear()

    p["alice"].active = False
    await env.sync()
    assert p["alice"].email not in await env.gate()
    assert p["bob"].email in await env.gate()
    assert not await env.readable(p["alice"].email)
    await env.assert_matches_linear()

    p["alice"].active = True
    await env.sync()
    assert p["alice"].email in await env.gate()
    await env.assert_matches_linear()


async def test_a_changed_email_moves_the_connector_to_the_new_account(env: _Env) -> None:
    """Linear keeps the account (same id) when its email changes; PipesHub finds users by email."""
    p = await _people(env, "alice")
    ws = env.ws
    ws.issue(ws.team("ENG", members=[p["sync"], p["alice"]]), "Roadmap")
    await env.sync()
    old = p["alice"].email
    assert old in await env.gate()

    new = f"alice.new@{ws.url_key}.example"
    await env.add_user(new)  # type: ignore[attr-defined]
    p["alice"].email = new
    await env.sync()

    gate = await env.gate()
    assert old not in gate
    assert new in gate
    assert not await env.readable(old)
    await env.assert_matches_linear()


async def test_a_deactivated_person_outside_the_organization_reads_nothing(env: _Env) -> None:
    """A user node with no organization edge (kept so grants to it resolve) is not listed as an
    app user, so it is never withdrawn; its access still ends with its group memberships."""
    p = await _people(env, "alice")
    ws = env.ws
    ws.issue(ws.team("ENG", members=[p["sync"], p["alice"]]), "Roadmap")
    dora = ws.user("Dora")
    ws.teams[0].members.append(dora)
    await env.add_user(dora.email, in_org=False)  # type: ignore[attr-defined]
    await env.sync()
    assert await env.readable(dora.email), "an active member reads the team"

    dora.active = False
    await env.sync()

    assert not await env.readable(dora.email)
    await env.assert_matches_linear()


# ---------------------------------------------------------------------- projects in several teams

async def test_a_cycle_is_an_iteration_its_team_reads_and_its_issues_name(env: _Env) -> None:
    """A team's cycle is an ITERATION record its team's readers read, named in its issues'
    iterations; one archived on Linear is withdrawn by the next listing."""
    p = await _people(env, "alice", "bob")
    ws = env.ws
    eng = ws.team("ENG", visibility="private", members=[p["sync"], p["alice"]])
    ws.team("OPS", members=[p["sync"], p["bob"]])
    sprint = ws.cycle(eng, name="Sprint 7")
    unnamed = ws.cycle(eng)
    issue = ws.issue(eng, "Ship the importer", cycle=sprint)

    await env.sync()

    iterations = {d["recordName"] for d in await env.records() if d["recordType"] == "ITERATION"}
    assert iterations == {"Sprint 7", f"Cycle {unnamed.number}"}
    ticket = await env.graph.get_document((await env.record(issue.id))["id"], CollectionNames.TICKETS.value)
    assert ticket["iterations"] == ["Sprint 7"]
    await env.assert_matches_linear()

    sprint.archived_at = ws.tick()
    await env.sync()

    assert {d["recordName"] for d in await env.records() if d["recordType"] == "ITERATION"} == {
        f"Cycle {unnamed.number}"}
    await env.assert_matches_linear()


async def test_a_project_is_readable_through_every_team_it_belongs_to(env: _Env) -> None:
    """A project in several teams, with its documents, links and files, is readable by the
    readers of each of them, whatever order the teams are listed in and whichever leads."""
    p = await _people(env, "alice", "bob", "carol", "gail", guests=("gail",))
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["carol"], p["gail"]])
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"]])
    legal = ws.team("LEGAL", visibility="private", members=[p["sync"], p["bob"]])
    plan = ws.upload("plan.pdf", b"%PDF plan")
    # Audit and Review are in two private teams, which Linear's docs do not spell out: the
    # union of both teams' readers is expected, by our reading of linear.app/docs/private-teams.
    for name, teams, lead in (("Launch", [sec, eng], None), ("Launch again", [eng, sec], None),
                              ("Audit", [legal, sec], None), ("Review", [sec, legal], legal)):
        ws.project(name, teams, lead=lead, content=f"[plan.pdf]({plan})",
                   documents=[Document(f"{name} doc", "text")], links=[Link(f"{name} deck", "https://deck.example/x")])

    await env.sync()

    assert {d["recordType"] for d in await env.records()} >= {"PROJECT", "WEBPAGE", "LINK", "FILE"}
    await env.assert_matches_linear()


async def test_a_project_that_leaves_a_team_is_withdrawn_from_it(env: _Env) -> None:
    p = await _people(env, "alice", "bob")
    ws = env.ws
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"]])
    legal = ws.team("LEGAL", visibility="private", members=[p["sync"], p["bob"]])
    audit = ws.project("Audit", [sec, legal], content=f"[a.pdf]({ws.upload('a.pdf', b'%PDF')})",
                       documents=[Document("Audit doc", "text")], links=[Link("Audit deck", "https://deck.example/a")])
    await env.sync()
    await env.assert_matches_linear()

    audit.teams, audit.updated_at = [sec], ws.tick()
    await env.sync()
    await env.assert_matches_linear()

    audit.teams, audit.updated_at = [legal], ws.tick()
    await env.sync()
    await env.assert_matches_linear()


async def test_a_team_taken_off_a_project_loses_it_even_when_the_project_is_not_marked_updated(env: _Env) -> None:
    """A team change need not move the project's updatedAt; the next sync still withdraws it."""
    p = await _people(env, "alice", "bob")
    ws = env.ws
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"]])
    legal = ws.team("LEGAL", visibility="private", members=[p["sync"], p["bob"]])
    audit = ws.project("Audit", [sec, legal], lead=sec, documents=[Document("Audit doc", "text")],
                       links=[Link("Audit deck", "https://deck.example/a")])
    await env.sync()
    await env.assert_matches_linear()

    audit.teams = [sec]
    await env.sync()
    await env.assert_matches_linear()



async def test_a_project_follows_what_its_other_team_grants_without_being_edited(env: _Env) -> None:
    """The other team made private, then taken out of the sync: neither touches the project,
    and the next incremental sync still withdraws what that team gave."""
    p = await _people(env, "alice", "bob", "carol")
    ws = env.ws
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"]])
    eng = ws.team("ENG", members=[p["sync"], p["bob"]])
    ws.project("Audit", [sec, eng], lead=sec, documents=[Document("Audit doc", "text")],
               links=[Link("Audit deck", "https://deck.example/a")])
    await env.sync()
    await env.assert_matches_linear()

    eng.visibility = "private"
    await env.sync()
    await env.assert_matches_linear()

    env.select_teams(sec)
    await env.sync()
    await env.assert_matches_linear()


async def test_an_archived_project_keeps_its_readers_until_it_is_trashed(env: _Env) -> None:
    """Archive, unarchive, trash, each synced incrementally. An archived project is still shown
    to every team it belongs to (linear.app/docs/delete-archive-issues); a trashed one is not."""
    p = await _people(env, "alice", "bob", "carol")
    ws = env.ws
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"]])
    eng = ws.team("ENG", members=[p["sync"], p["bob"]])
    launch = ws.project("Launch", [sec, eng], lead=sec, documents=[Document("Launch doc", "text")],
                        links=[Link("Launch deck", "https://deck.example/l")])
    # Archived before the first sync: only a listing with includeArchived finds it.
    old = ws.project("Old", [sec, eng], lead=sec, documents=[Document("Old doc", "text")],
                     links=[Link("Old deck", "https://deck.example/o")])
    old.archived_at = old.updated_at = ws.tick()
    await env.sync()
    assert await env.record(old.id) is not None, "a project archived before the first sync is missing"
    await env.assert_matches_linear()

    launch.archived_at = launch.updated_at = ws.tick()
    await env.sync()
    assert await env.record(launch.id) is not None, "archiving removed the project"
    await env.assert_matches_linear()

    launch.archived_at, launch.updated_at = None, ws.tick()
    await env.sync()
    await env.assert_matches_linear()

    launch.trashed = True
    launch.archived_at = launch.updated_at = ws.tick()
    await env.sync()
    assert await env.record(launch.id) is None, "the trashed project is still stored"
    assert await env.record(launch.documents[0].id) is None, "the trashed project's document is still stored"
    await env.assert_matches_linear()


# ---------------------------------------------------------------------- moves and deletes

async def test_an_issue_moved_into_a_private_team_takes_everything_with_it(env: _Env) -> None:
    p = await _people(env, "alice", "bob")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"], p["bob"]])
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"]])
    report = ws.upload("findings.pdf", b"%PDF-1.4 findings")
    issue = ws.issue(
        eng, "Auth bypass in the login flow", description=f"Details in [findings.pdf]({report})",
        comments=[Comment(f"Also see [findings.pdf]({report})", p["alice"])],
        attachments=[Attachment("PR #42", "https://github.com/acme/app/pull/42")],
        documents=[Document("Timeline", "09:00 detected")],
    )
    await env.sync()
    assert {d["recordType"] for d in await env.records()} >= {"TICKET", "LINK", "WEBPAGE", "FILE"}
    await env.assert_matches_linear()

    ws.move(issue, sec)
    await env.sync()

    await env.assert_matches_linear()


async def test_moving_a_parent_issue_takes_its_sub_issues_along(env: _Env) -> None:
    """Linear moves the sub-issues with their parent; their access follows."""
    p = await _people(env, "alice", "bob")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"], p["bob"]])
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"]])
    epic = ws.issue(eng, "Incident follow-ups")
    child = ws.issue(eng, "Rotate leaked key", parent=epic, documents=[Document("Steps", "1. revoke")])
    grandchild = ws.issue(eng, "Audit key usage", parent=child)
    await env.sync()
    await env.assert_matches_linear()

    ws.move(epic, sec)
    await env.sync()

    assert {i.team.key for i in (epic, child, grandchild)} == {"SEC"}
    assert await env.ticket_names() == {_name(epic), _name(child), _name(grandchild)}
    await env.assert_matches_linear()


async def test_an_issue_moved_out_of_the_synced_teams_is_removed(env: _Env) -> None:
    p = await _people(env, "alice", "bob")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"], p["bob"]])
    hr = ws.team("HR", visibility="private", members=[p["alice"]])  # the sync account is not in HR
    issue = ws.issue(eng, "Salary bands", attachments=[Attachment("Sheet", "https://docs.example/sheet")])
    await env.sync()
    assert await env.record(issue.id) is not None

    ws.move(issue, hr)
    await env.sync()

    assert await env.record(issue.id) is None, "the moved issue is still stored"
    assert await env.record(issue.attachments[0].id) is None, "the moved issue's attachment is still stored"
    await env.assert_matches_linear()


@pytest.mark.parametrize("how", ["deleted", "sync account removed"])
async def test_a_team_gone_from_linear_takes_its_records_along(env: _Env, how: str) -> None:
    """The team is deleted, or the API key's account leaves the private team: its records
    go, the other teams' stay."""
    p = await _people(env, "alice", "bob")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"], p["bob"]])
    hr = ws.team("HR", visibility="private", members=[p["sync"], p["alice"]])
    keep = ws.issue(eng, "Roadmap")
    gone = ws.issue(hr, "Salary review", attachments=[Attachment("Sheet", "https://docs.example/s")])
    await env.sync()
    assert await env.record(gone.id) is not None

    if how == "deleted":
        ws.teams.remove(hr)
        ws.issues.remove(gone)
    else:
        hr.members.remove(p["sync"])
    await env.sync()

    assert await env.record(gone.id) is None, "the team's issue is still stored"
    assert await env.record(gone.attachments[0].id) is None, "the team's attachment is still stored"
    assert await env.record(keep.id) is not None
    await env.assert_matches_linear()


async def test_trashing_a_parent_keeps_its_live_sub_issues(env: _Env) -> None:
    p = await _people(env, "alice")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"]])
    epic = ws.issue(eng, "Search revamp")
    child = ws.issue(eng, "Invoice PDFs", parent=epic, attachments=[Attachment("Spec", "https://docs.example/spec")])
    await env.sync()

    ws.trash(epic)
    await env.sync()

    assert await env.record(epic.id) is None, "the trashed epic is still stored"
    assert await env.record(child.id) is not None, "trashing the epic deleted its live sub-issue"
    assert await env.record(child.attachments[0].id) is not None, "trashing the epic deleted its sub-issue's attachment"
    await env.assert_matches_linear()


async def test_a_sub_issue_that_moves_with_its_parent_stands_only_under_it(env: _Env) -> None:
    """Linear lists the newer sub-issue first, so it is stored in the new team before its parent follows it there."""
    p = await _people(env, "alice")
    ws = env.ws
    eng, ops = ws.team("ENG", members=[p["sync"]]), ws.team("OPS", members=[p["sync"]])
    epic = ws.issue(eng, "Epic")
    child = ws.issue(eng, "Part", parent=epic)
    ws.tick(10 * 60_000)
    await env.sync()

    ws.move(epic, ops)
    ws.tick(10 * 60_000)
    for _ in range(2):
        await env.sync()

        reader, epic_id = p["alice"].email, await env.stored_id(epic.id)
        assert await env.browse(reader, await env.group_id(ops), "recordGroup") == [_name(epic)]
        assert await env.browse(reader, epic_id, "record") == [_name(child)]
        assert await env.browse(reader, await env.group_id(eng), "recordGroup") == []
        await env.assert_matches_linear()


# ---------------------------------------------------------------------- what leaves the sync

@pytest.mark.parametrize("ends", [False, True], ids=["no end date", "past the end date"])
@pytest.mark.parametrize("to", ["private sub-team outside the filter", "private sub-team", "private team"])
async def test_what_moves_to_a_private_team_leaves_its_old_readers(env: _Env, to: str, ends: bool) -> None:
    """An issue with a sub-issue, and a project, each with what hangs on it. Linear's team filter also returns what is
    in the sub-teams, and a search that stops at the end date returns nothing edited after it."""
    p = await _people(env, "alice", "bob")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"], p["bob"]])
    sec = ws.team("SEC", visibility="private", parent=eng if "sub-team" in to else None, members=[p["sync"], p["alice"]])
    if "outside" in to:
        env.select_teams(eng)
    bands = ws.upload("bands.pdf", b"%PDF bands")
    issue = ws.issue(eng, "Salary bands", description=f"[bands.pdf]({bands})", documents=[Document("Bands", "draft")],
                     attachments=[Attachment("Sheet", "https://docs.example/sheet")])
    part = ws.issue(eng, "Collect the numbers", parent=issue, documents=[Document("Numbers", "1, 2, 3")])
    project = ws.project("Pay review", [eng], content=f"[bands.pdf]({bands})", documents=[Document("Plan", "p")],
                         links=[Link("Board", "https://b.example")])
    ws.issue(eng, "Kept", documents=[Document("Notes", "n")])
    ws.cycle(sec, name="Reorganisation")
    if ends:
        env.until(ws.now + 60_000)
    ws.tick(10 * 60_000)
    await env.sync()
    assert len(await env.readable(p["bob"].email)) == 12
    await env.assert_matches_linear()

    ws.move(issue, sec)
    ws.change(project, teams=[sec])
    ws.tick(10 * 60_000)
    for sync in (env.sync, env.sync, env.full_sync):
        await sync()
        stored = {d["externalRecordId"] for d in await env.records()}
        moved = {issue.id, part.id, project.id, *(d.id for x in (issue, part, project) for d in x.documents)}
        assert stored & moved == (set() if ends or "outside" in to else moved)
        assert len(await env.readable(p["bob"].email)) == 2
        await env.assert_matches_linear()


@pytest.mark.parametrize("ends", [False, True], ids=["not marked as changed", "past the end date"])
async def test_a_team_taken_off_a_project_loses_it(env: _Env, ends: bool) -> None:
    """The private team it stays with is a sub-team outside the filter, and Linear's team filter returns it still; or
    both teams are synced, and it was changed after the end date."""
    p = await _people(env, "alice", "bob")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"], p["bob"]])
    sec = ws.team("SEC", visibility="private", parent=eng, members=[p["sync"], p["alice"]])
    budget = ws.upload("budget.pdf", b"%PDF budget")
    project = ws.project("Pay review", [eng, sec], lead=sec, content=f"[budget.pdf]({budget})",
                         documents=[Document("Plan", "p")], links=[Link("Board", "https://b.example")])
    ws.project("Kept", [eng, sec], lead=sec)
    if ends:
        env.until(ws.now + 60_000)
    else:
        env.select_teams(eng)
    ws.tick(10 * 60_000)
    await env.sync()
    assert len(await env.readable(p["bob"].email)) == 5

    if ends:
        ws.change(project, teams=[sec])
    else:
        project.teams = [sec]
    ws.tick(10 * 60_000)
    for _ in range(2):
        await env.sync()
        assert {d["recordName"] for d in await env.records()} == {"Kept"}
        assert len(await env.readable(p["bob"].email)) == 1
        await env.assert_matches_linear()


@pytest.mark.parametrize("leaving", ["top", "middle", "top and middle"])
@pytest.mark.parametrize("how", ["edited after the end date", "moved out"])
async def test_a_sub_issue_inside_the_sync_keeps_its_readers(env: _Env, how: str, leaving: str) -> None:
    """An issue takes its access from its parent. Three levels; the parent leaves, in a normal and in a full sync."""
    p = await _people(env, "alice", "bob")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"], p["bob"]])
    sec = ws.team("SEC", visibility="private", parent=eng, members=[p["sync"], p["alice"]])
    env.select_teams(eng)
    levels: dict[str, Issue] = {}
    for name in ("top", "middle", "low"):
        levels[name] = ws.issue(eng, name, parent=next(reversed(levels.values()), None), documents=[Document(f"Of {name}", "d")])
    if how != "moved out":
        env.until(ws.now + 60_000)
    ws.tick(10 * 60_000)
    await env.sync()
    assert len(await env.readable(p["bob"].email)) == 6

    for name in leaving.split(" and "):
        ws.change(levels[name], **({"team": sec} if how == "moved out" else {"title": f"{name}, edited"}))
    ws.tick(10 * 60_000)
    staying = {_name(i) for n, i in levels.items() if n not in leaving}
    for sync in (env.sync, env.full_sync, env.full_sync, env.sync):
        await sync()
        assert await env.ticket_names() == staying
        assert len(await env.readable(p["bob"].email)) == 2 * len(staying)
        await env.assert_matches_linear()


@pytest.mark.parametrize("late", ["the parent", "the parent and the one above"])
async def test_a_full_sync_alone_keeps_the_readers_of_a_sub_issue(env: _Env, late: str) -> None:
    """They were edited after the end date, and the next sync is a full one: it lists neither."""
    p = await _people(env, "alice")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"]])
    above = ws.issue(eng, "Above", documents=[Document("Of the one above", "d")])
    parent = ws.issue(eng, "Parent", parent=above, documents=[Document("Of the parent", "d")])
    child = ws.issue(eng, "Child", parent=parent, documents=[Document("Of the child", "d")])
    env.until(ws.now + 60_000)
    ws.tick(10 * 60_000)
    await env.sync()

    ws.change(parent, title="Edited too late")
    if "above" in late:
        ws.change(above, title="Edited too late as well")
    ws.tick(10 * 60_000)
    left = {_name(child), "Of the child"} | (set() if "above" in late else {_name(above), "Of the one above"})
    for _ in range(2):
        await env.full_sync()
        readable = await env.readable(p["alice"].email)
        assert {d["recordName"] for d in await env.records() if d["id"] in readable} == left


@pytest.mark.parametrize("first", ["private", "public"])
@pytest.mark.parametrize("away", ["in a team outside the sync", "outside the date window"])
@pytest.mark.parametrize("second", ["from the start", "later", "moved under it"])
async def test_a_parent_outside_the_sync_lends_no_access_to_another_team(
    env: _Env, second: str, away: str, first: str,
) -> None:
    """It stands here as a stub, filed under the team of the sub-issue stored first. The sub-issue of another team is
    read by its own team, not by that one."""
    p = await _people(env, "alice", "bob")
    ws = env.ws
    one = ws.team("ONE", visibility=first, members=[p["sync"], p["alice"]])
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["bob"]])
    out = ws.team("OUT", members=[p["sync"]])
    env.select_teams(one, sec)
    inside = away != "in a team outside the sync"
    above = ws.issue(sec if inside else out, "Above")
    parent = ws.issue(one if inside else out, "Parent", parent=above)
    if inside:
        env.config["filters"]["sync"]["values"]["created"] = {
            "operator": "is_after", "type": "datetime", "value": {"start": ws.tick(10 * 60_000), "end": None}}
    ws.issue(one, "First", parent=parent, documents=[Document("Of the first", "d")])
    if second != "later":
        other = ws.issue(sec, "Second", parent=parent if second == "from the start" else None, documents=[Document("Of the second", "d")])
    ws.tick(10 * 60_000)
    await env.sync()
    if second == "later":
        other = ws.issue(sec, "Second", parent=parent, documents=[Document("Of the second", "d")])
    if second == "moved under it":
        ws.change(other, parent=parent)
    ws.tick(10 * 60_000)

    for sync in (env.sync, env.full_sync, env.sync):
        await sync()
        names = {d["id"]: d["recordName"] for d in await env.records()}
        assert {names[i] for i in await env.readable(p["bob"].email)} >= {_name(other), "Of the second"}
        assert not {names[i] for i in await env.readable(p["alice"].email)} & {_name(other), "Of the second"}
        await env.assert_matches_linear()


async def test_a_stub_between_two_teams_keeps_the_access_of_its_own(env: _Env) -> None:
    """The top issue is stored in full, its sub-issue is in a team outside the filter, the lowest in another synced
    team. A comment on the lowest one writes the stub above it too."""
    p = await _people(env, "alice", "bob")
    ws = env.ws
    ops = ws.team("OPS", visibility="private", members=[p["sync"], p["alice"]])
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["bob"]])
    out = ws.team("OUT", members=[p["sync"]])
    env.select_teams(ops, sec)
    top = ws.issue(ops, "Top")
    low = ws.issue(sec, "Low", parent=ws.issue(out, "Middle", parent=top), documents=[Document("Of the lowest", "d")])
    ws.tick(10 * 60_000)
    for sync in (env.sync, env.sync, env.full_sync, env.sync):
        await sync()
        names = {d["id"]: d["recordName"] for d in await env.records()}
        assert {names[i] for i in await env.readable(p["bob"].email)} == {_name(low), "Of the lowest"}
        assert {names[i] for i in await env.readable(p["alice"].email)} == {_name(top)}
        await env.assert_matches_linear()
        now = ws.tick()
        low.comments.append(Comment("news", p["bob"], created_at=now, updated_at=now))
        ws.tick(10 * 60_000)


# ---------------------------------------------------------------------- back from the trash

async def test_what_linear_restores_comes_back_for_its_readers_of_now(env: _Env) -> None:
    """A restore moves no ``updatedAt``. While it all was in the trash, alice left the private team and carol joined."""
    p = await _people(env, "alice", "carol")
    ws = env.ws
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"]])
    findings = ws.upload("findings.pdf", b"%PDF findings")
    epic = ws.issue(sec, "Incident", description=f"[findings.pdf]({findings})", documents=[Document("Timeline", "09:00")],
                    attachments=[Attachment("PR", "https://git.example/1")])
    part = ws.issue(sec, "Rotate the key", parent=epic)
    project = ws.project("Hardening", [sec], documents=[Document("Plan", "p")], links=[Link("Board", "https://b.example")])
    kept = ws.issue(sec, "Kept", documents=[Document("Notes", "n")])
    ws.tick(10 * 60_000)
    await env.sync()
    stored = {d["externalRecordId"]: d["id"] for d in await env.records()}
    assert len(stored) == 10, sorted(d["recordName"] for d in await env.records())
    await env.assert_matches_linear()

    gone = [part, epic, project, kept.documents[0]]
    for item in gone:
        ws.trash(item)
    ws.tick(10 * 60_000)
    await env.sync()
    assert {d["externalRecordId"] for d in await env.records()} == {kept.id}

    sec.members = [p["sync"], p["carol"]]
    for item in gone:
        ws.restore(item)
    ws.tick(10 * 60_000)
    env.sent_for_indexing()
    await env.sync()

    assert {d["externalRecordId"]: d["id"] for d in await env.records()} == stored
    assert env.sent_for_indexing() == sorted(set(stored.values()) - {stored[kept.id]})
    assert await env.readable(p["carol"].email) == set(stored.values())
    assert await env.readable(p["alice"].email) == set()
    assert await env.browse(p["carol"].email, stored[epic.id], "record") == sorted(
        [_name(part), "findings.pdf", "PR", "Timeline"])
    await env.assert_matches_linear()

    await env.sync()
    assert env.sent_for_indexing() == []


async def test_a_restored_parent_comes_with_its_new_sub_issue(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """In a large workspace the check that finds restored issues runs once a day. The new sub-issue is stored under its
    parent at once, and is readable only with it."""
    p = await _people(env, "alice")
    ws = env.ws
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"]])
    top = ws.issue(sec, "Top", documents=[Document("Of the top", "d")])
    middle = ws.issue(sec, "Middle", parent=top)
    ws.tick(10 * 60_000)
    await env.sync()
    for item in (middle, top):
        ws.trash(item)
    ws.tick(10 * 60_000)
    await env.sync()
    assert await env.records() == []

    monkeypatch.setattr(source_reconciler, "CHEAP_PASS_CALLS", 0)
    for item in (middle, top):
        ws.restore(item)
    child = ws.issue(sec, "New", parent=middle)
    ws.tick(10 * 60_000)
    await env.sync()

    names = {d["id"]: d["recordName"] for d in await env.records()}
    assert set(names.values()) == {_name(top), _name(middle), _name(child), "Of the top"}
    assert await env.readable(p["alice"].email) == set(names)
    await env.assert_matches_linear()


async def test_a_person_suspended_during_the_restore_reads_it_when_active_again(env: _Env) -> None:
    p = await _people(env, "alice", "bob")
    ws = env.ws
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"], p["bob"]])
    issue = ws.issue(sec, "Incident", documents=[Document("Timeline", "09:00")])
    project = ws.project("Hardening", [sec], documents=[Document("Plan", "p")])
    ws.tick(10 * 60_000)
    await env.sync()
    stored = {d["id"] for d in await env.records()}
    for item in (issue, project):
        ws.trash(item)
    ws.tick(10 * 60_000)
    await env.sync()
    assert await env.records() == []

    p["alice"].active = False
    for item in (issue, project):
        ws.restore(item)
    ws.tick(10 * 60_000)
    await env.sync()
    assert await env.readable(p["bob"].email) == stored
    assert await env.readable(p["alice"].email) == set()
    await env.assert_matches_linear()

    p["alice"].active = True
    ws.tick(10 * 60_000)
    await env.sync()
    assert await env.readable(p["alice"].email) == stored
    await env.assert_matches_linear()


async def test_what_changes_on_an_issue_that_left_the_sync_stays_away(env: _Env) -> None:
    """The issue is in a private team the filter leaves out. What is written on it there is for that team alone."""
    p = await _people(env, "alice", "bob")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"], p["bob"]])
    hr = ws.team("HR", visibility="private", members=[p["sync"], p["alice"]])
    env.select_teams(eng)
    issue = ws.issue(eng, "Salary bands", documents=[Document("Bands", "draft")],
                     attachments=[Attachment("Sheet", "https://docs.example/sheet")])
    ws.issue(eng, "Kept")
    ws.tick(10 * 60_000)
    await env.sync()
    ws.move(issue, hr)
    ws.tick(10 * 60_000)
    await env.sync()
    assert await env.ticket_names() == {"[ENG-" + str(ws.issues[1].number) + "] Kept"}

    now = ws.tick()
    issue.documents[0].content, issue.documents[0].updated_at = "the final bands", now
    issue.attachments[0].updated_at = now
    issue.documents.append(Document("Names", "who earns what", created_at=now, updated_at=now))
    ws.tick(10 * 60_000)
    for _ in range(2):
        await env.sync()
        assert {d["recordName"] for d in await env.records()} == {_name(ws.issues[1])}
        await env.assert_matches_linear()


@pytest.mark.parametrize("how", ["deleted", "sync account removed"])
async def test_a_shared_project_outlives_its_home_team(env: _Env, how: str) -> None:
    """Everything filed under a team goes with it. A project another synced team still has is filed there instead."""
    p = await _people(env, "alice", "bob")
    ws = env.ws
    home = ws.team("HOME", visibility="private", members=[p["sync"], p["alice"]])
    ops = ws.team("OPS", visibility="private", members=[p["sync"], p["bob"]])
    budget = ws.upload("budget.pdf", b"%PDF budget")
    project = ws.project("Launch", [home, ops], lead=home, content=f"[budget.pdf]({budget})",
                         documents=[Document("Plan", "p")], links=[Link("Board", "https://b.example")])
    ws.tick(10 * 60_000)
    await env.sync()
    stored = {d["id"] for d in await env.records()}
    assert len(stored) == 4
    await env.assert_matches_linear()

    if how == "deleted":
        ws.teams.remove(home)
        project.teams, project.lead = [ops], None
    else:
        home.members.remove(p["sync"])
    ws.tick(10 * 60_000)
    await env.sync()

    assert {d["id"] for d in await env.records()} == stored
    assert await env.readable(p["bob"].email) == stored
    assert await env.readable(p["alice"].email) == set()
    await env.assert_matches_linear()


# ---------------------------------------------------------------------- the API key stays with Linear

async def test_links_to_other_hosts_are_never_fetched(env: _Env) -> None:
    p = await _people(env, "alice")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"]])
    real = ws.upload("diagram.png", b"\x89PNG diagram")
    bracketed = ws.upload("spec.pdf", b"%PDF spec")  # Linear writes API-created links as [a](<url>)
    hostile = [
        "https://evil.example/uploads.linear.app/report.pdf",
        "http://169.254.169.254/latest/meta-data/?x=uploads.linear.app",
        "https://uploads.linear.app.evil.example/a/b/c.pdf",
        "https://user@uploads.linear.app@evil.example/a.pdf",
        "http://uploads.linear.app/plain-http.pdf",
        "https://uploads.linear.app:8443/other-port.pdf",
    ]
    links = " ".join(f"[f{n}.pdf]({url})" for n, url in enumerate(hostile))
    ws.issue(eng, "Quarterly report", description=f"{links} and the real ones: [diagram.png]({real}) "
             f"[spec.pdf](<{bracketed}>) [x.pdf](<{hostile[0]}>)",
             comments=[Comment(f"![img]({hostile[0]})", p["alice"])])

    await env.sync()
    assert env.connector is not None
    for doc in await env.records():
        record = await env.processor.get_record_by_external_id(env.connector_id, doc["externalRecordId"])
        with contextlib.suppress(Exception):
            response = await env.connector.stream_record(record)
            async for _ in response.body_iterator:
                pass

    files = {d["externalRecordId"].split("#", 1)[0] for d in await env.records() if d["recordType"] == "FILE"}
    assert files == {real, bracketed}, f"file records: {files} (expected the two Linear uploads only)"
    elsewhere = [url for url, _ in ws.requests if httpx.URL(url).host != "uploads.linear.app"]
    assert not elsewhere, f"the connector fetched other hosts: {elsewhere}"
    assert all(carried for url, carried in ws.requests if url in (real, bracketed)), "an upload was fetched without the key"


# ---------------------------------------------------------------------- sync robustness

async def test_large_teams_and_long_lists_are_read_in_full(env: _Env) -> None:
    """Linear pages every list at 50; the connector must ask for the rest."""
    p = await _people(env, "alice")
    ws = env.ws
    crowd = [ws.user(f"Member{n:02d}") for n in range(60)]
    for person in crowd[-3:]:
        await env.add_user(person.email)  # type: ignore[attr-defined]
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"], *crowd])
    busy = ws.issue(sec, "Busy issue", comments=[Comment(f"comment {n}", p["alice"]) for n in range(70)])
    for n in range(120):
        ws.issue(sec, f"Issue {n:03d}")

    await env.sync()

    missing = {_name(i) for i in ws.issues} - await env.ticket_names()
    assert not missing, f"{len(missing)} of 121 issues were not synced"
    await env.assert_matches_linear()
    assert env.connector is not None
    record = await env.processor.get_record_by_external_id(env.connector_id, busy.id)
    response = await env.connector.stream_record(record)
    body = b"".join([c if isinstance(c, bytes) else c.encode() async for c in response.body_iterator]).decode()
    missing = [n for n in range(70) if f"comment {n}" not in body]
    assert not missing, f"{len(missing)} of 70 comments are not in the indexed content"


async def test_a_comment_from_an_integration_can_be_indexed(env: _Env) -> None:
    p = await _people(env, "alice")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"]])
    issue = ws.issue(eng, "Crash on save", comments=[Comment("Linked PR #7 (from GitHub)", None)])
    await env.sync()
    assert env.connector is not None

    record = await env.processor.get_record_by_external_id(env.connector_id, issue.id)
    response = await env.connector.stream_record(record)
    body = b"".join([c if isinstance(c, bytes) else c.encode() async for c in response.body_iterator]).decode()

    assert "Linked PR #7" in body


async def test_a_comment_written_later_reaches_the_content(env: _Env) -> None:
    """A new comment does not change its issue's updatedAt in Linear."""
    p = await _people(env, "alice")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"]])
    issue = ws.issue(eng, "Flaky upload test")
    other = ws.issue(eng, "Untouched issue")
    await env.sync()
    assert env.connector is not None
    edited_at = issue.updated_at

    refreshed: list[str] = []  # what the sync queued for re-indexing; streaming reads Linear live
    content_update = env.processor.on_record_content_update

    async def spy(record: Record, permissions: list[Permission] | None = None) -> None:
        refreshed.append(record.external_record_id)
        await content_update(record, permissions)

    env.processor.on_record_content_update = spy  # type: ignore[method-assign]
    now = ws.tick()
    issue.comments.append(Comment("Root cause: clock skew on the runner", p["alice"], created_at=now, updated_at=now))
    await env.sync()

    assert issue.updated_at == edited_at
    assert refreshed == [issue.id], f"queued for re-indexing: {refreshed} (expected the commented issue only)"
    record = await env.processor.get_record_by_external_id(env.connector_id, issue.id)
    response = await env.connector.stream_record(record)
    body = b"".join([c if isinstance(c, bytes) else c.encode() async for c in response.body_iterator]).decode()
    assert "clock skew" in body, "the later comment is not in the indexed content"
    assert await env.record(other.id) is not None
    await env.assert_matches_linear()


async def test_a_deleted_comment_and_project_update_leave_the_content(env: _Env) -> None:
    """Linear changes nothing on the issue or project and lists neither again: the stored revision shows that they are
    gone, also on records stored before it did."""
    p = await _people(env, "alice", "bob")
    ws = env.ws
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"]])
    issue = ws.issue(sec, "Locker", comments=[Comment("the code is 5519", p["alice"]), Comment("noted", p["alice"])])
    project = ws.project("Move", [sec], updates=[ProjectUpdate("the code is 5519")])
    ws.issue(sec, "Untouched", comments=[Comment("stays", p["alice"])])
    await env.sync()
    stored = {d["externalRecordId"]: d for d in await env.records()}
    assert await env.processor.batch_update_nodes([
        {"id": d["id"], "externalRevisionId": re.sub(r":c=[0-9a-f]{16}", "", d["externalRevisionId"])}
        for d in stored.values()], CollectionNames.RECORDS.value) is not False

    refreshed: list[str] = []
    content_update = env.processor.on_record_content_update

    async def spy(record: Record, permissions: list[Permission] | None = None) -> None:
        refreshed.append(record.external_record_id)
        await content_update(record, permissions)

    env.processor.on_record_content_update = spy  # type: ignore[method-assign]
    await env.sync()
    assert refreshed == [], "an update of PipesHub alone indexes nothing again"

    issue.comments.pop(0)
    project.updates.clear()
    await env.sync()

    assert sorted(refreshed) == sorted([issue.id, project.id])
    now = {d["externalRecordId"]: d for d in await env.records()}
    assert {i for i in now if now[i]["id"] != stored[i]["id"]} == set()
    assert now[issue.id]["externalRevisionId"] != stored[issue.id]["externalRevisionId"]
    await env.sync()
    assert len(refreshed) == 2, f"indexed again without a change: {refreshed[2:]}"
    await env.assert_matches_linear()


async def test_a_revoked_key_keeps_records_and_access(env: _Env) -> None:
    """The key is revoked in Linear: the sync stops and says so, nothing is removed; a new
    key resumes it."""
    p = await _people(env, "alice", "bob")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"], p["bob"]])
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"]])
    ws.issue(eng, "Release notes", attachments=[Attachment("Draft", "https://docs.example/draft")])
    ws.issue(sec, "Key rotation", documents=[Document("Runbook", "steps")])
    await env.sync()
    stored = sorted(d["id"] for d in await env.records())
    assert env.connector is not None

    ws.token = f"lin_api_{uuid.uuid4().hex}"  # the old key no longer works
    with pytest.raises(Exception, match="(?i)authenticat"):
        await env.sync()

    assert sorted(d["id"] for d in await env.records()) == stored, "a rejected key removed records"
    await env.assert_matches_linear()
    assert "credentials" in str(env.connector.notify.call_args_list), "the admin was not told the key was rejected"

    env.config["auth"]["apiToken"], env.connector = ws.token, None  # the admin pastes a new key
    ws.issue(eng, "After the new key")
    await env.sync()
    assert _name(ws.issues[-1]) in await env.ticket_names()
    await env.assert_matches_linear()


@pytest.mark.parametrize("operation", ["teams", "teammembers", "users"])
async def test_failing_to_read_teams_or_people_keeps_access(env: _Env, operation: str) -> None:
    """Linear fails every read of the teams, their members or the users for a whole sync
    (after the retries). Access stays as it was; the next sync catches up."""
    p = await _people(env, "alice", "bob")
    ws = env.ws
    crowd = [ws.user(f"Member{n:03d}") for n in range(120)]  # past the 10 members a team lists inline
    eng = ws.team("ENG", members=[p["sync"], p["alice"], p["bob"]])
    sec = ws.team("SEC", visibility="private", members=[p["sync"], p["alice"], *crowd])
    ws.issue(eng, "Roadmap", attachments=[Attachment("Deck", "https://deck.example/r")])
    ws.issue(sec, "Threat model")
    await env.sync()
    stored = sorted(d["id"] for d in await env.records())

    ws.failing[operation] = lambda _variables: True
    ws.operations.clear()
    with contextlib.suppress(Exception):
        await env.sync()
    assert operation in ws.operations, f"the sync never read {operation}"
    assert sorted(d["id"] for d in await env.records()) == stored, f"failing {operation} removed records"
    await env.assert_matches_linear()

    del ws.failing[operation]
    sec.members.append(p["bob"])
    await env.sync()
    await env.assert_matches_linear()


async def test_a_failed_page_loses_nothing(env: _Env) -> None:
    """A page that fails after the retries holds the checkpoint; the next sync reads it."""
    p = await _people(env, "alice")
    ws = env.ws
    eng = ws.team("ENG", members=[p["sync"], p["alice"]])
    for n in range(120):
        ws.issue(eng, f"Issue {n:03d}")
    await env.sync()
    for issue in ws.issues[:110]:
        ws.change(issue, title=issue.title + " (edited)")

    ws.failing["issues"] = lambda variables: bool(variables.get("after"))  # every later page, every retry
    with contextlib.suppress(Exception):
        await env.sync()
    del ws.failing["issues"]
    await env.sync()

    stale = sorted({_name(i) for i in ws.issues} - await env.ticket_names())
    assert not stale, f"{len(stale)} edits never reached PipesHub, e.g. {stale[:3]}"
