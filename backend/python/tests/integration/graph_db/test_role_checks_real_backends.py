"""The check which person roles a connector's records carry starts before anyone asks (``app/connectors/core/sync/role_checks.py``), on Neo4j, ArangoDB and PostgreSQL:
the first question about tickets nobody is assigned to is answered in full, after a new connector's sync, for a connector no sync ran on since an update, and for a
collection, which has no sync at all.

The world is the tracker of ``test_find_records_tracker_real_backends.py``, written as a sync leaves it: with the roles not checked.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && pytest tests/integration/graph_db/test_role_checks_real_backends.py -m integration

PostgreSQL: ``scripts/pg_graph_it_local.sh`` (``tests/integration/real_graph.py`` says what it needs).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.arangodb import Connectors, OriginTypes, ProgressStatus
from app.connectors.core.sync import role_checks
from app.connectors.core.sync.role_checks import check_unchecked_connectors
from app.connectors.core.sync.sync_runner import run_sync_task
from app.core.org_context import for_org
from app.models.entities import FileRecord, RecordType
from app.modules.retrieval.record_query import role_carriers
from app.services.graph_db.common.utils import superseded_role_carriers_version
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.graph_db.postgres.pg_support import OrgBound
from tests.integration.graph_db.test_find_records_tracker_real_backends import (
    TICKETS,
    World,
    _cleanup,
    _seed,
    numbers,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    connect_postgres,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
logger = logging.getLogger("role-checks-it")
ARANGO_DB = "role_checks_it"
NOBODY = [{"person": {"role": "assignee", "missing": True}}]
_Work = role_carriers._Backfills  # pyright: ignore[reportPrivateUsage]


@pytest.fixture(autouse=True)
async def work(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Work]:
    """This process's checks, none begun."""
    monkeypatch.setattr(role_carriers, "_backfills", role_carriers._Backfills())  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(role_carriers, "PAGE_PAUSE_SECONDS", 0.0)
    yield role_carriers._backfills  # pyright: ignore[reportPrivateUsage]
    await role_carriers.stop_role_carrier_backfills()


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    async with world_on(request.param, monkeypatch) as w:
        yield w


@contextlib.asynccontextmanager
async def world_on(store: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    async with contextlib.AsyncExitStack() as stack:
        if store == "postgres":
            graph, _, org = await stack.enter_async_context(connect_postgres(logger))
        else:
            try:
                graph = await (connect_neo4j(logger, monkeypatch) if store == "neo4j" else connect_arango(logger, ARANGO_DB))
            except Exception as exc:
                backend_unavailable(store, exc)
            if (disconnect := getattr(graph, "disconnect", None)) is not None:
                stack.push_async_callback(disconnect)
            org = f"org-rc-{uuid.uuid4().hex[:10]}"
            stack.push_async_callback(_remove_org, graph, org)
            stack.push_async_callback(_cleanup, graph, org)
        w = World(graph, org)
        await graph.batch_upsert_nodes([{"id": org, "name": "Org", "accountType": "enterprise", "isActive": True}], C.ORGS.value)
        yield w


async def _remove_org(graph: IGraphDBProvider, org: str) -> None:
    if not isinstance(graph, Neo4jProvider):
        aql = graph.http_client.execute_aql
        await aql(f"FOR e IN {C.ORG_APP_RELATION.value} FILTER CONTAINS(e._from, @org) REMOVE e IN {C.ORG_APP_RELATION.value}", {"org": org})
        for docs in (C.ORGS, C.FILES):
            await aql(f"FOR d IN {docs.value} FILTER STARTS_WITH(d._key, @org) REMOVE d IN {docs.value}", {"org": org})


def _service(w: World) -> Any:  # noqa: ANN401
    """The provider as the connectors service has it: on PostgreSQL it reads the organization its caller bound, or refuses."""
    return w.graph._p if isinstance(w.graph, OrgBound) else w.graph


async def _tracker(w: World) -> str:
    """The tracker and its 250 tickets as a sync leaves them: the assignee edges are written, the roles not checked."""
    unchecked = AsyncMock(return_value=True)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(w.graph, "backfill_role_carriers", unchecked, raising=False)
        await _seed(w)
    assert unchecked.await_count == 1
    await _of_org(w, w.key("tracker"))
    return w.key("tracker")


async def _of_org(w: World, app: str) -> None:
    await w.graph.batch_create_edges([{"from_id": w.org, "from_collection": C.ORGS.value, "to_id": app, "to_collection": C.APPS.value,
                                       "createdAtTimestamp": 1}], C.ORG_APP_RELATION.value)


async def _pass(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """One pass of the connectors service over this test's organization: another test's stay as they are."""
    service = _service(w)
    monkeypatch.setattr(service, "get_all_orgs", AsyncMock(return_value=[{"_key": w.org}]))
    assert await check_unchecked_connectors(service, logger) == {}


async def _settled(work: _Work) -> None:
    async with asyncio.timeout(60):
        while role_checks._started or (work.worker is not None and not work.worker.done()):  # noqa: ASYNC110  # pyright: ignore[reportPrivateUsage]
            await asyncio.sleep(0.01)


async def _carried(w: World, app: str) -> frozenset[str] | None:
    return (await w.graph.get_role_carriers(w.org, [app]))[app]


async def _the_first_question_is_answered(w: World) -> None:
    for who in ("mira", "sam"):  # Sam reads a part of the tickets, and is told of that part alone
        right = numbers(t for t in w.readable(who) if t.assignee is None)
        total, listed, text = await w.ask(who, where=NOBODY, limit=50)
        assert (total, listed) == (len(right), right[:50]), text
    assert len([t for t in TICKETS if t.assignee is None]) == 53


async def test_after_a_new_connectors_sync_the_first_question_gets_the_full_number(world: World, work: _Work) -> None:
    app = world.key("tracker")
    connector = MagicMock()
    connector.data_entities_processor.org_id = world.org
    connector.last_sync_summary = connector.last_action_items = None

    async def run_sync() -> None:
        await _tracker(world)

    connector.run_sync = run_sync
    await world.graph.batch_upsert_nodes([{"id": app, "orgId": world.org, "name": "Tracker", "type": Connectors.JIRA.value, "appGroup": "Atlassian", "scope": "team",
                                           "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], C.APPS.value)
    with for_org(world.org, job="test"):
        await run_sync_task(connector, app, _service(world), logger)
    await _settled(work)
    await _the_first_question_is_answered(world)


@pytest.mark.parametrize("last_checked", ["never", "by an older version", "completely, before the update that added a role"])
async def test_a_connector_from_before_this_version_is_checked_without_a_sync(
    world: World, work: _Work, monkeypatch: pytest.MonkeyPatch, last_checked: str,
) -> None:
    app = await _tracker(world)
    if last_checked.startswith("completely"):
        # Every connector is in this state after such an update: its set was exact, and is not known until it is looked at again.
        while not await world.graph.backfill_role_carriers(world.org, app):
            pass
        assert await _carried(world, app) == {"TICKET:ASSIGNED_TO"}
        await world.graph.update_node(app, C.APPS.value, {"roleCarriersVersion": superseded_role_carriers_version()})
    elif last_checked != "never":
        await world.graph.update_node(app, C.APPS.value, {"roleCarriersVersion": "older", "isActive": False})  # and paused since
    assert await _carried(world, app) is None
    await _pass(world, monkeypatch)
    await _settled(work)
    await _the_first_question_is_answered(world)
    # Checked for good: the next pass finds it so in the listing, and starts nothing.
    checked = work.worker
    await _pass(world, monkeypatch)
    assert work.worker is checked and not work.queue


async def test_a_collection_without_a_sync_is_checked(world: World, work: _Work, monkeypatch: pytest.MonkeyPatch) -> None:
    app, records, users = world.key("collection"), C.RECORDS.value, C.USERS.value
    files = [world.key(f"file{n}") for n in range(5)]
    await world.graph.batch_upsert_nodes([{"id": app, "orgId": world.org, "name": "Handbook", "type": Connectors.KNOWLEDGE_BASE.value, "appGroup": "Local Storage", "scope": "team",
                                           "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], C.APPS.value)
    await _of_org(world, app)
    await world.graph.batch_upsert_nodes([{"id": world.key("mira"), "userId": world.key("mira"), "orgId": world.org, "email": world.email("mira"), "fullName": "Mira Novak", "isActive": True}],
                                         users)
    await world.graph.batch_upsert_records([
        FileRecord(id=f, org_id=world.org, external_record_id=f, record_name=f"File {f}", origin=OriginTypes.UPLOAD, connector_name=Connectors.KNOWLEDGE_BASE, connector_id=app, version=1,
                   indexing_status=ProgressStatus.COMPLETED.value, extraction_status=ProgressStatus.COMPLETED.value, record_type=RecordType.FILE, is_file=True, mime_type="text/plain")
        for f in files])
    edge = {"from_id": world.key("mira"), "from_collection": users, "createdAtTimestamp": 1}
    await world.graph.batch_create_edges([{**edge, "to_id": app, "to_collection": C.APPS.value, "syncState": "COMPLETED", "lastSyncUpdate": 1}], C.USER_APP_RELATION.value)
    await world.graph.batch_create_edges([{**edge, "to_id": f, "to_collection": records, "type": "USER", "role": "READER"} for f in files], C.PERMISSION.value)
    await world.graph.batch_create_entity_relations([{"_from": f"{records}/{f}", "_to": f"{users}/{world.key('mira')}", "edgeType": "CREATED_BY", "createdAtTimestamp": 1} for f in files[:3]])
    assert await _carried(world, app) is None
    await _pass(world, monkeypatch)
    await _settled(work)
    assert await _carried(world, app) == {"FILE:CREATED_BY"}
    ok, text = await world.call(where=[{"person": {"role": "creator", "missing": True}}])
    assert ok and "Total: 2 matching records you can open (exact)" in text, text


async def test_two_services_at_once_read_each_page_once(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    app = await _tracker(world)
    monkeypatch.setattr(role_carriers, "PAGE_SIZE", 25)
    first = _service(world)
    second = _twin(first)
    read: list[bool] = []

    def counted(provider: Any) -> Any:  # noqa: ANN401
        page = provider.backfill_role_carriers

        async def one(org: str, app_id: str, *, limit: int = 500) -> bool | None:
            done = await page(org, app_id, limit=limit)
            if done is not None:
                read.append(done)
            return done

        return MagicMock(backfill_role_carriers=one)

    works = [role_carriers._Backfills() for _ in range(2)]  # pyright: ignore[reportPrivateUsage]
    for service, provider in zip(works, (first, second), strict=True):
        service.queue[(world.org, app)] = counted(provider)
    await asyncio.gather(*(role_carriers._drain(w) for w in works))  # pyright: ignore[reportPrivateUsage]
    # 250 tickets: ten full pages and the one that finds the end, by the service that came first. The other finds the connector
    # held, or, asking late, done.
    assert read[:11] == [False] * 10 + [True] and read[11:] in ([], [True])
    assert await _carried(world, app) == {"TICKET:ASSIGNED_TO"}


def _twin(provider: Any) -> Any:  # noqa: ANN401
    """The same store as another process sees it: with a name of its own on what it claims."""
    twin = object.__new__(type(provider))
    twin.__dict__.update(provider.__dict__)
    twin._role_carrier_owner = f"other-{uuid.uuid4().hex}"
    return twin


@pytest.mark.parametrize("happens", ["deleted", "switched off"])
async def test_a_connector_that_goes_while_it_is_checked_ends_its_check(
    world: World, work: _Work, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, happens: str,
) -> None:
    app = await _tracker(world)
    monkeypatch.setattr(role_carriers, "PAGE_SIZE", 25)
    service, pages = _service(world), 0
    page = service.backfill_role_carriers

    async def then(org: str, app_id: str, *, limit: int = 500) -> bool | None:
        nonlocal pages
        pages += 1
        done = await page(org, app_id, limit=limit)
        if pages == 2:
            await (world.graph.delete_nodes([app], C.APPS.value) if happens == "deleted" else world.graph.update_node(app, C.APPS.value, {"isActive": False}))
        return done

    monkeypatch.setattr(service, "backfill_role_carriers", then)
    with caplog.at_level(logging.WARNING, logger=role_carriers.logger.name):
        await _pass(world, monkeypatch)
        await _settled(work)
    assert not work.queue and not work.failures
    assert not [r for r in caplog.records if r.name == role_carriers.logger.name]  # the Neo4j driver has notices of its own
    if happens == "deleted":
        assert pages == 3 and await world.graph.get_role_carriers(world.org, [app]) == {}  # and the check did not bring it back
    else:
        assert pages == 11 and await _carried(world, app) == {"TICKET:ASSIGNED_TO"}  # its records are still found
