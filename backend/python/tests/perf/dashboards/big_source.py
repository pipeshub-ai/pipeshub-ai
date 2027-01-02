"""One large ticket source, written to a real graph store for the dashboard bench.

The store is named by the variable its integration tests use (NEO4J_IT_URI, ARANGO_IT_URL or PG_CORE_URL with PG_POOLER=none); without
it the bench stops. On PostgreSQL the source is also copied into the typed tables, verified and served, as a while after a first sync.
Use a store that can be thrown away: each run writes an organization of its own and leaves it there. Once it is whole its
id is printed, so that ``--reuse ID`` measures it again without writing it again. The id holds the size it was written
with, and one written with another size than the one asked for is refused.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import logging
import os
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.arangodb import Connectors, OriginTypes, ProgressStatus
from app.core.db import DbConfig, KernelDB
from app.models.entities import RecordType, TicketRecord
from app.models.work_state import state_category_of
from app.modules.retrieval.record_query.relative_time import TimeAnchor
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from tests.integration.graph_db.postgres.pg_support import OrgBound
from tests.integration.graph_db.postgres.test_kg_read import flip
from tests.integration.real_graph import (
    REQUIRED_WHEN_SET,
    connect_arango,
    connect_neo4j,
)
from tests.perf.parse_bench.report import percentile
from tests.support import it_backends

if TYPE_CHECKING:
    import argparse
    from collections.abc import AsyncIterator, Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger("dashboard-bench")
ARANGO_DB = "dashboard_bench"
BATCH = 500
DAY_MS = 86_400_000
# A UTC midnight, so that a due date some days from it is a calendar date, as most trackers store one.
START_MS = int(dt.datetime(2026, 6, 1, tzinfo=dt.UTC).timestamp() * 1000)
# "Today" for every query: noon of that day in UTC, whenever and wherever the bench runs.
CLOCK = TimeAnchor(START_MS + DAY_MS // 2)
STATUSES = ("OPEN", "IN_PROGRESS", "DONE", "BLOCKED")
PRIORITIES = ("LOW", "MEDIUM", "HIGH")
JIRA = Connectors.JIRA


class Facts(NamedTuple):
    """What ticket n of a container says: all that a query's right answer is worked out from."""

    status: str
    priority: str
    label: str
    points: float
    due_in: int  # days from the clock's date


def facts(n: int) -> Facts:
    return Facts(STATUSES[n % len(STATUSES)], PRIORITIES[n % len(PRIORITIES)], f"label-{n % 40}", float(n % 8), n % 180 - 90)


def add_store_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--store", choices=sorted((*REQUIRED_WHEN_SET, "postgres")), required=True)
    parser.add_argument("--reuse", metavar="ID", help="an organization an earlier run of this bench wrote, of the same size")
    parser.add_argument("--json", metavar="FILE", help="also write the numbers here")


def require_store(store: str) -> None:
    if store == "postgres":
        if not os.environ.get("PG_CORE_URL", "").strip():
            raise SystemExit("no store to measure: set PG_CORE_URL and PG_POOLER=none (scripts/prepare_pg_test_db.sh) to a database that can be thrown away")
        return
    variable = REQUIRED_WHEN_SET[store]
    if it_backends.configured(variable) is None:
        raise SystemExit(f"no store to measure: set {variable} to a {it_backends.BACKENDS[variable]} that can be thrown away")


@contextlib.asynccontextmanager
async def open_store(store: str) -> AsyncIterator[IGraphDBProvider]:
    require_store(store)
    if store == "postgres":
        db = KernelDB(DbConfig.from_env("connectors"))
        await db.start()
        try:
            yield PostgresGraphProvider(logger, db)
        finally:
            await db.close()
        return
    with pytest.MonkeyPatch.context() as env:
        graph = await (connect_neo4j(logger, env) if store == "neo4j" else connect_arango(logger, ARANGO_DB))
        try:
            yield graph
        finally:
            await graph.disconnect()


@dataclass
class Source:
    """One organization with one ticket app. A container is readable to the people it is shared with, and its tickets
    take their access from it."""

    graph: IGraphDBProvider
    org: str

    @classmethod
    def new(cls, graph: IGraphDBProvider, reuse: str | None, size: int) -> Source:
        postgres = isinstance(graph, PostgresGraphProvider)
        prefix = f"{size:08x}" if postgres else f"org-bench-{size}-"  # PostgreSQL takes 24 hexadecimal digits and nothing else
        if reuse and (not reuse.startswith(prefix) or "-" in reuse.removeprefix(prefix)):
            raise SystemExit(f"--reuse {reuse}: not written with the size asked for; such an id starts with {prefix}")
        org = reuse or prefix + uuid.uuid4().hex[:16 if postgres else 10]
        return cls(OrgBound(graph, org) if postgres else graph, org)

    @property
    def app(self) -> str:
        return f"{self.org}-app"

    def person(self, name: str) -> str:
        return f"{self.org}-u-{name}"

    def container(self, name: str) -> str:
        return f"{self.org}-g-{name}"

    async def written(self) -> None:
        """Called once the whole source is in the store."""
        if isinstance(self.graph, OrgBound):
            promoted, connectors = await flip(self.graph._db, self.org)
            if not promoted == connectors > 0:
                raise SystemExit(f"{self.org}: the typed copy differs from the graph and is not served")

    async def how_many(self) -> int:
        """The tickets the store holds of this organization, counted there: a scan would stop at its cap."""
        return await self.graph.count_nodes_by_filters(C.RECORDS.value, {"orgId": self.org})

    async def add_people(self, *names: str) -> None:
        await self.graph.batch_upsert_nodes([
            {"id": self.app, "orgId": self.org, "name": "Tracker", "type": JIRA.value, "appGroup": JIRA.value,
             "scope": "team", "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1},
        ], C.APPS.value)
        await self.graph.batch_upsert_nodes([
            {"id": self.person(n), "userId": self.person(n), "orgId": self.org, "email": f"{n}@{self.org}.test",
             "fullName": n.title(), "isActive": True} for n in names
        ], C.USERS.value)
        await self.graph.batch_create_edges([
            _edge(self.person(n), C.USERS, self.app, C.APPS, syncState="COMPLETED", lastSyncUpdate=1) for n in names
        ], C.USER_APP_RELATION.value)

    async def add_container(self, name: str, *, shared_with: tuple[str, ...]) -> None:
        group = self.container(name)
        await self.graph.batch_upsert_nodes([
            {"id": group, "orgId": self.org, "groupName": name, "groupType": "PROJECT", "connectorName": JIRA.value,
             "connectorId": self.app, "externalGroupId": group, "createdAtTimestamp": 1},
        ], C.RECORD_GROUPS.value)
        await self._place(group, C.RECORD_GROUPS, self.app, C.APPS)
        await self.graph.batch_create_edges([
            _edge(self.person(n), C.USERS, group, C.RECORD_GROUPS, type="USER", role="READER") for n in shared_with
        ], C.PERMISSION.value)

    async def add_tickets(
        self, container: str, how_many: int, *, assignee: Callable[[int], str | None] = lambda _: None,
    ) -> None:
        """Tickets a minute apart, the first the newest."""
        group = self.container(container)
        for start in range(0, how_many, BATCH):
            numbers = range(start, min(start + BATCH, how_many))
            tickets = [self._ticket(container, n, START_MS - n * 60_000) for n in numbers]
            await self.graph.batch_upsert_records(tickets)
            ids = [r.id for r in tickets]
            await self._place(ids, C.RECORDS, group, C.RECORD_GROUPS)
            await self.graph.batch_create_edges(
                [_edge(i, C.RECORDS, group, C.RECORD_GROUPS) for i in ids], C.INHERIT_PERMISSIONS.value)
            held = [(i, name) for i, n in zip(ids, numbers, strict=True) if (name := assignee(n))]
            if held:
                await self.graph.batch_create_entity_relations([
                    {"_from": f"{C.RECORDS.value}/{i}", "_to": f"{C.USERS.value}/{self.person(name)}",
                     "edgeType": "ASSIGNED_TO", "createdAtTimestamp": 1} for i, name in held])
            print(f"\r{container}: {numbers.stop} of {how_many} tickets", end="", flush=True)
        print()

    async def _place(self, children: str | list[str], kind: C, parent: str, parent_kind: C) -> None:
        ids = [children] if isinstance(children, str) else children
        await self.graph.batch_create_edges(
            [_edge(parent, parent_kind, i, kind, relationshipType="PARENT_CHILD") for i in ids], C.NODE_RELATIONS.value)
        await self.graph.batch_create_edges([_edge(i, kind, parent, parent_kind) for i in ids], C.BELONGS_TO.value)

    def _ticket(self, container: str, n: int, updated: int) -> TicketRecord:
        key = f"{self.org}-{container}-{n}"
        says = facts(n)
        return TicketRecord(
            id=key, org_id=self.org, external_record_id=key, record_name=f"{container} {n}", record_type=RecordType.TICKET,
            origin=OriginTypes.CONNECTOR, connector_name=JIRA, connector_id=self.app, version=1,
            source_created_at=updated, source_updated_at=updated, weburl=f"https://example.test/{key}",
            extraction_status=ProgressStatus.COMPLETED.value, indexing_status=ProgressStatus.COMPLETED.value,
            record_group_id=self.container(container), status=says.status, source_status=says.status.title(),
            state_category=state_category_of(says.status, None), priority=says.priority,
            labels=[says.label], story_points=says.points, due_date=START_MS + says.due_in * DAY_MS,
        )


def _edge(source: str, source_kind: C, target: str, target_kind: C, **facts: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"from_id": source, "from_collection": source_kind.value, "to_id": target, "to_collection": target_kind.value,
            "createdAtTimestamp": 1, **facts}


def spread(ms: list[float]) -> dict[str, float]:
    return {"runs": len(ms), **{f"p{q}": round(percentile(ms, q), 1) for q in (50, 95, 99)}, "max": round(max(ms), 1)}
