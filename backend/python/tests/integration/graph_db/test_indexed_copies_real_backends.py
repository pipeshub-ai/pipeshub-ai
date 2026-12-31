"""On Neo4j, ArangoDB and PostgreSQL: the indexed copies of an item a tool read live from its source (``get_records_by_external_ids``), and what the
reader check of a shared chat makes of them (``TieredRecordAuthorizer.decide``).

An answer can cite a file that a tool read straight from Google Drive, OneDrive or SharePoint. A person the chat is shared with may open that source only if
they may read an indexed copy of the file. All sources of a page are asked about in one request, so a live one must not fail the check of the others: every
answer of the page would be hidden.

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD, PG_CORE_URL (a backend the job names that is unreachable fails the test).
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.core.org_context import OrgContext, bind
from app.harness.contracts.generated.pipeshub.citation_source import (
    PipeshubLiveSource,
    PipeshubRecordSource,
)
from app.models.entities import FileRecord, RecordType
from app.services.artifact_registry.models import Actor
from app.services.record_content import TieredRecordAuthorizer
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

logger = logging.getLogger("indexed-copies-it")
C = CollectionNames
DRIVE, DRIVE_WS, BOX = Connectors.GOOGLE_DRIVE.value, Connectors.GOOGLE_DRIVE_WORKSPACE.value, Connectors.BOX.value


@dataclass
class World:
    graph: IGraphDBProvider
    org: str
    run: str
    apps: dict[str, str] = field(default_factory=dict)      # connector kind -> app id
    made: dict[str, set[str]] = field(default_factory=dict)      # collection -> ids to take away

    def id(self, name: str) -> str:
        return f"{self.run}-{name}"

    async def write(self, collection: str, docs: list[dict[str, Any]]) -> None:
        await self.graph.batch_upsert_nodes(docs, collection=collection)
        self.made.setdefault(collection, set()).update(d["id"] for d in docs)

    async def copy(self, name: str, external_id: str, kind: str = DRIVE, *, readers: tuple[str, ...] = (), deleted: bool = False) -> str:
        """An indexed record of the item ``external_id`` in the connector of ``kind``, granted to each of ``readers``."""
        record = FileRecord(id=self.id(name), org_id=self.org, record_name=name, record_type=RecordType.FILE, external_record_id=external_id, version=1,
                            origin=OriginTypes.CONNECTOR, connector_name=Connectors(kind), connector_id=self.apps[kind], is_file=True,
                            indexing_status=ProgressStatus.COMPLETED.value, is_deleted=deleted)
        await self.graph.batch_upsert_records([record])
        self.made.setdefault(C.RECORDS.value, set()).add(record.id)
        if readers:
            await self.graph.batch_create_edges([self.edge(self.id(who), record.id, C.RECORDS.value, type="USER", role="READER") for who in readers], C.PERMISSION.value)
        return record.id

    @staticmethod
    def edge(user: str, to: str, collection: str, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"from_id": user, "from_collection": C.USERS.value, "to_id": to, "to_collection": collection, "createdAtTimestamp": 1, "updatedAtTimestamp": 1, **extra}

    async def statuses(self, who: str, *sources: PipeshubRecordSource | PipeshubLiveSource) -> list[str]:
        with bind(OrgContext(self.org, self.id(who), "user", "jwt", "req-copies")):
            return await TieredRecordAuthorizer(self.graph).decide(Actor(org_id=self.org, user_id=self.id(who)), list(sources))


def live(external_id: str, kind: str = DRIVE) -> PipeshubLiveSource:
    return PipeshubLiveSource(kind="live", connector=kind, external_record_id=external_id)


def indexed(record_id: str) -> PipeshubRecordSource:
    return PipeshubRecordSource(kind="indexed", record_id=record_id)


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    async with contextlib.AsyncExitStack() as cleanup:
        run = f"cp-{uuid.uuid4().hex[:10]}"
        org = f"org-{run}"
        if request.param == "postgres":
            graph, _db, org = await cleanup.enter_async_context(connect_postgres(logger))
        else:
            try:
                graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, "indexed_copies_it"))
            except Exception as exc:  # reported as a skip or a failure by backend_unavailable
                backend_unavailable(request.param, exc)
            if (disconnect := getattr(graph, "disconnect", None)) is not None:
                cleanup.push_async_callback(disconnect)
        w = World(graph, org, run)

        async def remove() -> None:
            for collection, ids in w.made.items():
                await graph.delete_nodes_and_edges(sorted(ids), collection)
        cleanup.push_async_callback(remove)
        w.apps = {kind: w.id(f"app-{i}") for i, kind in enumerate((DRIVE, DRIVE_WS, BOX))}
        await w.write(C.APPS.value, [{"id": app, "orgId": org, "name": kind, "type": kind, "appGroup": kind, "scope": "team", "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
                                     for kind, app in w.apps.items()])
        people = [w.id(n) for n in ("ann", "ben")]
        await w.write(C.USERS.value, [{"id": p, "userId": p, "orgId": org, "email": f"{p}@example.test", "fullName": p, "isActive": True} for p in people])
        await graph.batch_create_edges([w.edge(p, app, C.APPS.value, syncState="COMPLETED", lastSyncUpdate=1) for p in people for app in w.apps.values()], C.USER_APP_RELATION.value)
        yield w


async def _copies(w: World, ids: list[str], kinds: list[str], org: str | None = None) -> set[tuple[str, str, str]]:
    rows = await w.graph.get_records_by_external_ids(org or w.org, ids, kinds)
    assert len({r["id"] for r in rows}) == len(rows), rows
    return {(r["id"], r["externalRecordId"], r["connectorName"]) for r in rows}


async def test_the_live_copies_of_the_asked_items_in_the_asked_connectors_are_found(world: World) -> None:
    w = world
    a = await w.copy("a", "item-1")
    b = await w.copy("b", "item-1", DRIVE_WS)
    c = await w.copy("c", "item-2")
    await w.copy("other-kind", "item-1", BOX)
    await w.copy("trashed", "item-1", deleted=True)
    await w.copy("not-asked", "item-3")
    both = [DRIVE, DRIVE_WS]
    assert await _copies(w, ["item-1", "item-2", "item-1", "nowhere"], both) == {(a, "item-1", DRIVE), (b, "item-1", DRIVE_WS), (c, "item-2", DRIVE)}
    assert await _copies(w, ["item-1"], [DRIVE_WS]) == {(b, "item-1", DRIVE_WS)}
    assert await _copies(w, [], both) == await _copies(w, ["item-1"], []) == await _copies(w, ["nowhere"], both) == set()


async def test_an_item_is_found_by_its_exact_id_however_long_or_written(world: World) -> None:
    """Two forms of one accented name are two ids, and an id can be as long as the reader check lets it be."""
    w, long = world, "x" * 1000
    ids = {name: await w.copy(f"n{i}", name) for i, name in enumerate(("caf\u00e9", "cafe\u0301", long, "ITEM-9"))}
    for name, record_id in ids.items():
        assert await _copies(w, [name], [DRIVE]) == {(record_id, name, DRIVE)}
    assert await _copies(w, [*ids, long + "x", "item-9"], [DRIVE]) == {(record_id, name, DRIVE) for name, record_id in ids.items()}


async def test_a_file_read_live_opens_to_those_who_may_read_a_copy_of_it(world: World) -> None:
    """The chat cites an indexed file only Ann may read, one both may, and three files read live: Ann may read a copy of the first, both one of the second,
    and the third is indexed nowhere. Each source is decided on its own, in one request."""
    w = world
    only_ann = await w.copy("only-ann", "stored-1", readers=("ann",))
    both = await w.copy("both", "stored-2", readers=("ann", "ben"))
    await w.copy("live-ann", "live-1", readers=("ann",))
    await w.copy("live-1-elsewhere", "live-1", BOX, readers=("ben",))      # another kind's copy is no copy of the Drive file
    await w.copy("live-both", "live-2", DRIVE_WS, readers=("ann", "ben"))      # Google Drive's two connectors index the same files
    cited = [indexed(only_ann), indexed(both), live("live-1"), live("live-2"), live("live-3")]
    assert await w.statuses("ann", *cited) == ["readable", "readable", "readable", "readable", "unresolved"]
    assert await w.statuses("ben", *cited) == ["denied", "readable", "denied", "readable", "unresolved"]


async def test_a_copy_in_the_trash_opens_nothing(world: World) -> None:
    w = world
    await w.copy("gone", "live-9", readers=("ann",), deleted=True)
    assert await w.statuses("ann", live("live-9")) == ["unresolved"]
