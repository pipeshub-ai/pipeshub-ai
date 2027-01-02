"""Tiles of dashboards on real servers (Neo4j 5.26, ArangoDB 3.12 and PostgreSQL 17 and 18): generated worlds are written to the store with
their containers, groups and grants, every asker's tile is answered as the service answers it, and each answer is what the
reference says that person must be shown.

The worlds and the reference are those of ``unit/modules/dashboards/test_tiles_against_reference.py``; here the store
decides who may open what, which records a condition finds and how a container lies in another.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && pytest tests/integration/graph_db/test_dashboard_tiles_real_backends.py -m integration
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import datetime as dt
import json
import logging
import os
import types
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.agents.actions.dashboards import tools as dashboard_tools
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
    decide_knowledge_graph_policy,
)
from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.arangodb import Connectors, OriginTypes, ProgressStatus
from app.models.entities import (
    CommentRecord,
    FileRecord,
    MailRecord,
    Record,
    RecordType,
    TicketRecord,
)
from app.modules.dashboards import availability, evaluator
from app.modules.dashboards.contract import Definition, read_stored
from app.modules.dashboards.describe import NamesUnread
from app.modules.dashboards.evaluator import Asked, answer, answer_description
from app.modules.dashboards.limits import Limits
from app.modules.dashboards.source import RecordsSource
from app.modules.dashboards.viewer import Viewer
from app.modules.demo_data import access as demo
from app.modules.demo_data.chat import EXCLUDED_APP_IDS_STATE_KEY
from app.modules.retrieval import entity_permissions
from app.modules.retrieval.record_query.role_carriers import (
    PAGE_SIZE,
    stop_role_carrier_backfills,
)
from app.utils import clock
from tests.integration.graph_db.postgres.pg_support import (
    OrgBound,
    copy_kg_of_org,
    new_org,
)
from tests.integration.graph_db.test_record_query_real_backends import _cleanup
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    connect_postgres,
)
from tests.support.bound_org import another_request
from tests.support.eventually import until
from tests.unit.modules.dashboards import in_run, run_limits, served
from tests.unit.modules.dashboards.test_tiles_against_reference import (
    said_by_a_dashboard,
)
from tests.unit.modules.dashboards.worlds import tickets
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w
from tests.unit.modules.retrieval.record_query_reference.memory_store import APP_NAMES

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(3000)]

ARANGO_DB = "dashboard_tiles_it"
WORLDS = int(os.environ.get("DASHBOARD_WORLDS", "50"))
SEED = int(os.environ.get("DASHBOARD_SEED", "50100"))
# Of these each is counted again under five limits of a run, by three people.
RUN_WORLDS = min(max(1, WORLDS // 6), 40)
AT_ONCE = 5
PATIENCE = 600.0
logger = logging.getLogger("dashboard-tiles-it")

# No app that is known to store a due date on every ticket, as the reference has it: one without is not known to have none.
CONNECTOR = {w.RECORD_LEVEL_APP: Connectors.ZAMMAD, w.APP_LEVEL_APP: Connectors.ZENDESK, w.DEMO_APP: Connectors.DEMO}
GROUPS = ("g-child", "g-parent", "g-admins")


@dataclasses.dataclass(frozen=True)
class Written:
    """One world in the store. Every id and email of it begins with its organization's id, and an answer without that
    beginning reads as the world does."""

    graph: IGraphDBProvider
    org: str

    def id(self, name: str) -> str:
        return f"{self.org}-{name}"

    def edge(self, source: str, kind: C, target: str, target_kind: C, **facts: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"from_id": self.id(source) if source else self.org, "from_collection": kind.value, "to_id": self.id(target),
                "to_collection": target_kind.value, "createdAtTimestamp": 1, **facts}

    def asked(self, definition: Definition) -> Definition:
        """``definition`` with the keys it names as this store has them."""
        data = json.loads(json.dumps(definition.data))
        for query in data["queries"].values():
            for condition in query["where"]:
                for kind in ("person", "container", "parent"):
                    if ids := condition.get(kind, {}).get("ids"):
                        condition[kind]["ids"] = [self.id(i) for i in ids]
        for condition in _nested(data):
            if ids := condition.get("person", {}).get("ids"):
                condition["person"]["ids"] = [i if i.startswith(self.org) else self.id(i) for i in ids]
        return read_stored(data)

    def said(self, body: dict[str, Any]) -> dict[str, Any]:
        return json.loads(json.dumps(body).replace(f"{self.org}-", ""))

    async def viewer(self, request: t.Request) -> Viewer:
        limit = None if request.apps is None else {
            "apps": [self.id(a) for a in sorted(request.apps)], "recordGroups": [], "records": []}
        user = self.id(request.asker)
        settings = served.config()
        settings.values[demo.preference_key(self.org, user)] = {"include": request.demo_on}
        return await Viewer.of_request(org_id=self.org, user_id=user, connection_limit=limit, graph=self.graph,
                                       config_service=settings, zone=request.zone)


def _nested(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for query in data["queries"].values() for c in t.conditions(query["where"])]


@pytest.fixture(params=["neo4j", "arango", "postgres", "postgres_kg"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[IGraphDBProvider]:
    async with contextlib.AsyncExitStack() as stack:
        if request.param.startswith("postgres"):
            graph, database, _ = await stack.enter_async_context(connect_postgres(logger))
            # What a finished typed copy of the connectors holds, a scan starts from.
            graph.copied_from = database if request.param == "postgres_kg" else None
        else:
            try:
                graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB))
            except Exception as exc:
                backend_unavailable(request.param, exc)
            stack.push_async_callback(graph.disconnect)
        stack.push_async_callback(stop_role_carrier_backfills)
        monkeypatch.setattr(availability, "DASHBOARDS_AVAILABLE", True)
        # When an answer is sent is held to its time on a clock of the test's own (test_hidden_or_missing.py). Here a busy
        # server gets as long as it needs, one that was just started and plans every statement for the first time too, and
        # nothing waits for the time to be up.
        monkeypatch.setattr(evaluator, "KEYED_SECONDS", PATIENCE)
        monkeypatch.setattr(evaluator, "ANSWER_SECONDS", PATIENCE)
        monkeypatch.setattr(entity_permissions, "ACCESS_RESOLVE_CAP_SECONDS", PATIENCE)
        if request.param == "neo4j":
            monkeypatch.setattr(type(graph), "_KH_PLAN_WAIT_S", PATIENCE)
        monkeypatch.setattr(evaluator, "asyncio", types.SimpleNamespace(**{**vars(asyncio), "sleep": _at_once}))
        demo.clear_caches()
        with clock.use_clock(int(w.NOW.timestamp() * 1000)):
            yield graph
        demo.clear_caches()


async def _at_once(_: float) -> None:
    return None


@contextlib.asynccontextmanager
async def written(graph: IGraphDBProvider, records: list[w.Record]) -> AsyncIterator[Written]:
    world = Written(graph, f"org-dt-{uuid.uuid4().hex[:10]}")
    if isinstance(graph, OrgBound):  # each call there is bound to one organization, as a request's is
        org = new_org()
        world = Written(OrgBound(graph._p, org), org)
    try:
        await _write(world, records)
        if isinstance(graph, OrgBound) and graph.copied_from is not None:
            await copy_kg_of_org(graph.copied_from, world.org)
        yield world
    finally:
        await _cleanup(world.graph, world.org)


async def _write(world: Written, records: list[w.Record]) -> None:
    graph, org = world.graph, world.org
    await graph.batch_upsert_nodes(
        [{"id": org, "name": "An organization", "accountType": "enterprise", "isActive": True}], C.ORGS.value)
    await graph.batch_upsert_nodes([
        {"id": world.id(a), "orgId": org, "name": APP_NAMES[a], "appGroup": c.value, "scope": "team",
         "type": demo.DEMO_CONNECTOR_TYPE if a == w.DEMO_APP else c.value,
         "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
         "permissionModel": "APP_LEVEL" if a in w.APP_LEVEL_APPS else "RECORD_LEVEL"} for a, c in CONNECTOR.items()
    ], C.APPS.value)
    await graph.batch_upsert_nodes([
        {"id": world.id(i), "userId": world.id(i), "orgId": org, "email": world.id(email),
         "fullName": w.person_on(w.ASSIGNEE, i)["name"], "isActive": True} for i, email in w.EMAILS.items()
    ], C.USERS.value)
    if outside := {p["id"]: p for r in records for p in r.people if _kind(p) is C.PEOPLE}:
        await graph.batch_upsert_nodes([
            {"id": world.id(i), "orgId": org, "fullName": p["name"], **({"email": p["email"]} if p["email"] else {}),
             "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for i, p in outside.items()], C.PEOPLE.value)
    await graph.batch_upsert_nodes([
        {"id": world.id(g), "orgId": org, "name": g, "groupName": g, "externalGroupId": world.id(g),
         "connectorName": CONNECTOR[w.RECORD_LEVEL_APP].value, "connectorId": world.id(w.RECORD_LEVEL_APP),
         "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for g in GROUPS
    ], C.GROUPS.value)
    in_app = {c: w.CONTAINER_APPS.get(c, w.RECORD_LEVEL_APP) for c in w.CONTAINERS}
    await graph.batch_upsert_nodes([
        {"id": world.id(c), "orgId": org, "groupName": f"Container {c}", "groupType": "PROJECT",
         "connectorName": CONNECTOR[a].value, "connectorId": world.id(a), "externalGroupId": world.id(c),
         "createdAtTimestamp": 1} for c, a in in_app.items()
    ], C.RECORD_GROUPS.value)
    if records:
        await graph.batch_upsert_records([_record(world, r) for r in records])

    R, G = C.RECORDS, C.RECORD_GROUPS
    above = [(c, G, v.parent, G) if v.parent else (c, G, in_app[c], C.APPS) for c, v in w.CONTAINERS.items()]
    above += [(r.id, R, r.container, G) for r in records]
    await graph.batch_create_edges(
        [world.edge(p, pk, c, ck, relationshipType="PARENT_CHILD") for c, ck, p, pk in above]
        + [world.edge(r.parent, R, r.id, R, relationshipType="PARENT_CHILD") for r in records if r.parent], C.NODE_RELATIONS.value)
    await graph.batch_create_edges([world.edge(c, ck, p, pk) for c, ck, p, pk in above], C.BELONGS_TO.value)
    await graph.batch_create_edges(
        [world.edge(c, G, v.parent, G) for c, v in w.CONTAINERS.items() if v.parent and v.inherits]
        + [world.edge(r.id, R, r.container, G) for r in records if r.inherits], C.INHERIT_PERMISSIONS.value)
    await graph.batch_create_edges([world.edge("", C.ORGS, a, C.APPS) for a in CONNECTOR], C.ORG_APP_RELATION.value)
    await graph.batch_create_edges([
        world.edge(user, C.USERS, a, C.APPS, syncState="COMPLETED", lastSyncUpdate=1)
        for user in w.ASKERS for a in (w.RECORD_LEVEL_APP, *sorted(w.APP_GRANTS[user]))], C.USER_APP_RELATION.value)
    # A group in a group is written as sync writes it: each person in every group they are in.
    member = [(user, g) for user in w.ASKERS for g in w.principals(user) - {user}]
    granted = [(p, c, G) for c, v in w.CONTAINERS.items() for p in v.grants] + [(p, r.id, R) for r in records for p in r.direct]
    await graph.batch_create_edges(
        [world.edge(user, C.USERS, g, C.GROUPS, type="USER", role="READER") for user, g in member]
        + [world.edge(p, C.GROUPS if p in GROUPS else C.USERS, target, kind, role="READER", type="GROUP" if p in GROUPS else "USER")
           for p, target, kind in granted], C.PERMISSION.value)
    if held := [(r.id, p) for r in records for p in r.people]:
        await graph.batch_create_entity_relations([
            {"_from": f"{R.value}/{world.id(r)}", "_to": f"{_kind(p).value}/{world.id(p['id'])}", "edgeType": p["role"],
             "createdAtTimestamp": 1} for r, p in held])
    for a in CONNECTOR:
        while not await graph.backfill_role_carriers(org, world.id(a), limit=PAGE_SIZE):
            pass


def _kind(person: dict[str, Any]) -> C:
    return C(person.get("collection", C.USERS.value))


def _record(world: Written, r: w.Record) -> Record:
    said: dict[str, Any] = {
        "id": world.id(r.id), "org_id": world.org, "external_record_id": world.id(r.id), "record_name": r.name,
        "origin": OriginTypes.CONNECTOR, "connector_name": CONNECTOR[r.app], "connector_id": world.id(r.app), "version": 1,
        "source_created_at": r.updated, "source_updated_at": r.updated, "weburl": f"https://example.test/{r.id}",
        "extraction_status": ProgressStatus.COMPLETED.value, "indexing_status": ProgressStatus.COMPLETED.value,
        "record_group_id": world.id(r.container),
    }
    if r.kind == "FILE":
        return FileRecord(**said, record_type=RecordType.FILE, is_file=True)
    if r.kind == "MAIL":
        return MailRecord(**said, record_type=RecordType.MAIL)
    if r.kind == "COMMENT":
        return CommentRecord(**said, record_type=RecordType.COMMENT, author_source_id="someone")
    due = None if r.due is None else int(dt.datetime.combine(r.due, r.due_time or dt.time(), tzinfo=dt.UTC).timestamp() * 1000)
    return TicketRecord(
        **said, record_type=RecordType.TICKET, status=r.status, source_status=str(r.status).title(), priority=r.priority,
        labels=list(r.labels), story_points=r.points, state_category=r.category, due_date=due)


def roles_are_known(case: t.Case) -> bool:
    """That nobody holds a role is known of a ticket only where some ticket of its app holds it. The reference takes it as
    known everywhere, so a world that asks it of an app without such a ticket is left out."""
    if not any("person" in c and "missing" in c["person"] for c in t.conditions(case.tile.where)):
        return True
    held = {(r.app, p["role"]) for r in case.records if r.kind == "TICKET" for p in r.people}
    apps = {r.app for r in case.records if r.kind == "TICKET"}
    return all((a, role) in held for a in apps for role in (w.ASSIGNEE, w.REPORTER))


async def test_every_person_is_shown_what_the_reference_says(store: IGraphDBProvider) -> None:
    cases = [c for c in said_by_a_dashboard(SEED, WORLDS + WORLDS // 5 + 1) if roles_are_known(c[0])][:WORLDS]
    assert len(cases) == WORLDS
    seen: set[tuple[str, str | None]] = set()

    async def wrong(case: t.Case, definition: Definition) -> list[Any]:
        out = []
        async with written(store, case.records) as world:
            asked = Asked(world.asked(definition), ("t1",))

            async def one(request: t.Request) -> None:
                got = await answer(asked, lambda: world.viewer(request), Limits(served.Leases()), org_id=world.org,
                                   user_id=world.id(request.asker), started=clock.monotonic())
                shown = served.shown_in(world.said(got.body), case.tile)
                want = served.as_far_as_said(t.expected(case.records, case.tile, request), shown)
                seen.add((shown.status, shown.reason))
                if found := t.findings(shown, want, case.records, case.tile, request):
                    out.append((case.seed, request, found, shown, want))

            await asyncio.gather(*map(one, case.requests))
        return out

    found = []
    for start in range(0, len(cases), AT_ONCE):
        found += [f for some in await asyncio.gather(*(wrong(*c) for c in cases[start:start + AT_ONCE])) for f in some]
    assert not found, f"{len(found)} wrong; the first, of seed {found[0][0]}: {found[0][1:]}"
    assert WORLDS < 20 or len(seen) >= 4, seen


@pytest.mark.parametrize("kind", ["a collection", "a folder", "a file", "one file alone", "a strict scope with nothing in it"])
async def test_a_run_counts_inside_its_own_limit(store: IGraphDBProvider, kind: str) -> None:
    """What the store finds below the folders and files a chat is limited to, against the reference asked of those alone."""
    cases = [c for c in said_by_a_dashboard(SEED + 5000, 2 * RUN_WORLDS) if roles_are_known(c[0])][:RUN_WORLDS]
    wrong, changed = [], 0
    for n, (case, definition) in enumerate(cases):
        limit = run_limits.limit(kind, case.records, n)
        async with written(store, case.records) as world:
            chosen = {key: [world.id(i) for i in said] if isinstance(said, list) else said for key, said in limit.filters.items()}
            for asker in w.ASKERS:
                user = world.id(asker)
                state = {
                    "org_id": world.org, "user_id": user, "graph_provider": world.graph, "config_service": served.config(), "timezone": "UTC",
                    "current_time": w.NOW.isoformat(), "has_knowledge": True, "filters": chosen, EXCLUDED_APP_IDS_STATE_KEY: [world.id(w.DEMO_APP)],
                    KNOWLEDGE_GRAPH_POLICY_STATE_KEY: KnowledgeGraphPolicy(mode=KnowledgeGraphMode.FULL, record_query=True)}
                with another_request(world.org, user):
                    got = await answer(Asked(world.asked(definition), ("t1",)), lambda state=state: Viewer.of_run(state), Limits(served.Leases()),
                                       org_id=world.org, user_id=user, started=clock.monotonic())
                want = limit.expected(case, asker)
                changed += t.expected(case.records, case.tile, t.Request(asker)).value != want.value
                if run_limits.differs(got.body["tiles"][0], want, case.tile):
                    wrong.append((case.seed, asker, got.body["tiles"][0], want))
    assert not wrong, f"{len(wrong)} wrong; the first: {wrong[0]}"
    assert changed, "worlds the limit changes nothing in prove nothing"


async def test_a_container_that_is_not_shown_adds_nothing_beside_one_that_is(store: IGraphDBProvider) -> None:
    """The person's own records lie below it, by a grant on each and by one on a container inside it."""
    hidden = f"c-{w.SENTINEL}"
    records = [*tickets("team", 2), *tickets("whole", 1, app=w.DEMO_APP, container="c-demo"),
               *tickets("own", 3, container=hidden, direct=frozenset({w.RESTRICTED})),
               *tickets("inside", 4, container="c-shared-sub", direct=frozenset(), inherits=True)]
    async with written(store, records) as world:
        counted = []
        for beside in ("c-team", "c-demo"):
            for more in ([], [hidden], ["c-nothing"]):
                definition = world.asked(served.definition(
                    [{"type": "number", "title": "a", "width": "half", "query": "q"}],
                    {"q": ({"field": "container", "in": [beside, *more]},)}))
                got = await answer(
                    Asked(definition, ("t1",)), lambda: world.viewer(t.Request(w.RESTRICTED, demo_on=True)),
                    Limits(served.Leases()), org_id=world.org, user_id=world.id(w.RESTRICTED), started=clock.monotonic())
                counted.append(got.body["tiles"][0]["value"])
    assert counted == [2, 2, 2, 1, 1, 1]


async def test_a_container_of_an_app_that_opens_as_a_whole_is_shown(store: IGraphDBProvider) -> None:
    async with written(store, []) as world:
        names = []
        for asker, container in ((w.ADMIN, "c-app"), (w.RESTRICTED, "c-app"), (w.ADMIN, "c-demo")):
            definition = world.asked(served.definition(
                [{"type": "number", "title": "a", "width": "half", "query": "q"}],
                {"q": ({"field": "container", "in": [container]},)}))
            got = await answer_description(
                definition, lambda asker=asker: world.viewer(t.Request(asker)), Limits(served.Leases()), org_id=world.org,
                user_id=world.id(asker), started=clock.monotonic())
            names.append(world.said(got.body)["names"][0]["name"])
    # The last is of the sample data, which is off.
    assert names == ["Container c-app", None, None]


async def test_a_source_named_as_a_whole_is_counted(store: IGraphDBProvider) -> None:
    """As a collection is: by whoever can open it, and of one whose records open one by one only those."""
    records = [*tickets("whole", 3, app=w.APP_LEVEL_APP, container="c-app"), *tickets("team", 2),
               *tickets("closed", 4, container="c-break", direct=frozenset(), inherits=True)]
    async with written(store, records) as world:
        said = []
        for asker in (w.ADMIN, w.RESTRICTED):
            for ids in ([w.APP_LEVEL_APP], [w.RECORD_LEVEL_APP], [w.APP_LEVEL_APP, w.RECORD_LEVEL_APP], [w.APP_LEVEL_APP, "c-team"]):
                definition = world.asked(served.definition(
                    [{"type": "number", "title": "a", "width": "half", "query": "q"}], {"q": ({"field": "container", "in": ids},)}))
                got = await answer(
                    Asked(definition, ("t1",)), lambda asker=asker: world.viewer(t.Request(asker)), Limits(served.Leases()),
                    org_id=world.org, user_id=world.id(asker), started=clock.monotonic())
                (tile,) = got.body["tiles"]
                said.append(tile["reason"] or tile["value"])
    # The other one cannot open the first source: it is left out, alone and beside what they can.
    assert said == [3, 6, 9, "collection_and_folder", "nothing_visible", 2, 2, 2]


@pytest.mark.neo4j_only
async def test_a_dashboard_opens_again_after_the_store_dropped_its_plans(
    store: IGraphDBProvider, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its answer has less time than the store needs to plan what it reads. The plans are then made behind it, so it opens
    after a few looks, not never."""
    held = [w.person_on(w.ASSIGNEE, w.COLLEAGUE)]
    records = tickets("team", 3, people=held)
    async with written(store, records) as world:
        definition = world.asked(served.definition(
            [{"type": "number", "title": "a", "width": "half", "query": "q"}],
            {"q": ({"person": {"role": "assignee", "ids": [w.COLLEAGUE]}}, {"field": "container", "in": ["c-team"]},
                   {"field": "parent", "in": [records[0].id]})}))

        async def opens() -> bool:
            demo.clear_caches()
            try:
                got = await answer_description(
                    definition, lambda: world.viewer(t.Request(w.ADMIN)), Limits(served.Leases()), org_id=world.org,
                    user_id=world.id(w.ADMIN), started=clock.monotonic())
            except NamesUnread:
                return False
            return all(name["name"] for name in got.body["names"])

        assert await opens()
        monkeypatch.setattr(evaluator, "KEYED_SECONDS", 1.5)
        monkeypatch.setattr(type(store), "_KH_BEHIND_EVERY_S", 1.0)
        await store.client.execute_query("CALL db.clearQueryCaches()")
        assert await until(opens, timeout=240), "the dashboard stayed shut"


async def test_names_are_those_the_person_may_see(store: IGraphDBProvider) -> None:
    """Of each kind one key that is open to the person, one that is hidden from them and one that names nothing."""
    held = [w.person_on(w.ASSIGNEE, w.COLLEAGUE)]
    base = {"app": w.RECORD_LEVEL_APP, "status": "OPEN", "category": "open", "priority": "LOW", "labels": (), "points": None}
    records = [
        w.Record(id="r-open", container="c-team", name="An open one", updated=2_000_000, people=held, **base),
        w.Record(id="r-closed", container="c-break", name="A closed one", updated=1_000_000,
                 people=[w.person_on(w.ASSIGNEE, w.ADMIN)], **base),
    ]
    async with written(store, records) as world:
        names: dict[str, Any] = {}
        for n, (person, container, parent) in enumerate([
            (w.COLLEAGUE, "c-team-sub", "r-open"), (w.ADMIN, "c-break", "r-closed"), ("u-nobody", "c-nothing", "r-nothing"),
        ]):
            definition = world.asked(served.definition(
                [{"type": "number", "title": "a", "width": "half", "query": "q"}],
                {"q": ({"person": {"role": "assignee", "ids": [person]}}, {"field": "container", "in": [container]},
                       {"field": "parent", "in": [parent]})}))
            got = await answer_description(
                definition, lambda: world.viewer(t.Request(w.RESTRICTED)), Limits(served.Leases()), org_id=world.org,
                user_id=world.id(w.RESTRICTED), started=clock.monotonic())
            names[("open", "hidden", "nothing")[n]] = {x["kind"]: x["name"] for x in world.said(got.body)["names"]}
    nothing = {"person": None, "container": None, "parent": None}
    assert names == {"open": {"person": "Colleague", "container": "Container c-team-sub", "parent": "An open one"},
                     "hidden": nothing, "nothing": nothing}


@pytest.fixture
def names_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tile is sent without its sentence when its number is there before the names are, which depends on the store and on how
    busy it is. Here a run begins once the names of its request are read."""
    with_people, run, begun = evaluator.with_people, RecordsSource.run, list[asyncio.Event]()

    def naming(*asked: Any, **how: Any) -> Any:  # noqa: ANN401
        begun.append(read := asyncio.Event())

        async def named() -> Any:  # noqa: ANN401
            try:
                return await with_people(*asked, **how)
            finally:
                read.set()
        return named()

    async def later(*asked: Any) -> Any:  # noqa: ANN401
        for read in begun:
            await read.wait()
        return await run(*asked)

    monkeypatch.setattr(evaluator, "with_people", naming)
    monkeypatch.setattr(RecordsSource, "run", later)


@pytest.mark.usefixtures("names_first")
@pytest.mark.parametrize(("spelled", "known"), [
    ("{}@customer.example", ("p-one",)), ("{} @\u200acustomer. example", ("p-one",)), ("{}\uff20customer\u3002example", ("p-one",)),
    ("{}@customer", ("p-one",)), ("{} at customer.example", ("p-one", "p-other")),
], ids=["as it is", "with spaces", "in other signs", "without a dot", "in words"])
async def test_an_address_sent_as_a_name_is_shown_nowhere(store: IGraphDBProvider, spelled: str, known: tuple[str, ...]) -> None:
    """Of two people outside the organisation, one with the address in both fields and one with it as the name alone. In words it is
    one only for whoever's own it is."""
    one, other = ({"role": w.ASSIGNEE, "collection": C.PEOPLE.value, "id": i, "name": spelled.format(i),
                   "email": f"{i}@customer.example" if i in known else None} for i in ("p-one", "p-other"))
    records = [*tickets("one", 2, people=[one]), *tickets("other", 1, people=[other])]
    bar = {"type": "bar", "title": "b", "width": "half", "query": "all", "group_by": {"person_role": "assignee"}}
    async with written(store, records) as world:
        definition = world.asked(served.definition(
            [{"type": "number", "title": "a", "width": "half", "query": "q"}, bar],
            {"q": ({"person": {"role": "assignee", "ids": ["p-one", "p-other"]}},), "all": ({"field": "record_type", "in": ["TICKET"]},)}))
        more = {"org_id": world.org, "user_id": world.id(w.RESTRICTED)}
        bodies = [world.said((await asked).body) for asked in (
            answer_description(definition, lambda: world.viewer(t.Request(w.RESTRICTED)), Limits(served.Leases()), started=clock.monotonic(), **more),
            *(answer(Asked(definition, (ref,)), lambda: world.viewer(t.Request(w.RESTRICTED)), Limits(served.Leases()),
                     started=clock.monotonic(), **more) for ref in ("t1", "t2")))]
    told = json.dumps(bodies, ensure_ascii=False)
    assert "customer" not in told and "@" not in told
    described, number, bars = bodies
    assert {n["id"]: n["name"] for n in described["names"]} == {"p-one": "", "p-other": ""}
    for tile in (described["tiles"][0], number["tiles"][0]):
        assert "".join(word["text"] for word in tile["sentence"]).endswith("assignee is one of a person, a person")
    assert number["tiles"][0]["value"] == 3
    shown = [(g["label"], g["count"]) for g in bars["tiles"][0]["groups"]]
    assert [count for _, count in shown] == [2, 1] and len({label for label, _ in shown}) == 2
    assert all(label.startswith("unnamed (not a member") for label, _ in shown)


@pytest.mark.usefixtures("names_first")
async def test_a_members_address_is_no_name_where_emails_are_hidden(store: IGraphDBProvider, monkeypatch: pytest.MonkeyPatch) -> None:
    """A member whose stored name is their address, as an account made by an invitation has it."""
    monkeypatch.setenv("HIDE_EMAIL", "true")
    person_on = w.person_on
    monkeypatch.setattr(w, "person_on", lambda role, who: {**person_on(role, who), "name": w.EMAILS[who]})
    bar = {"type": "bar", "title": "b", "width": "half", "query": "q", "group_by": {"person_role": "assignee"}}
    async with written(store, tickets("one", 2, people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)])) as world:
        definition = world.asked(served.definition(
            [{"type": "number", "title": "a", "width": "half", "query": "q"}, bar], {"q": ({"person": {"role": "assignee", "ids": [w.COLLEAGUE]}},)}))
        more = {"org_id": world.org, "user_id": world.id(w.RESTRICTED)}
        bodies = [(await answer(Asked(definition, (ref,)), lambda: world.viewer(t.Request(w.RESTRICTED)), Limits(served.Leases()),
                                started=clock.monotonic(), **more)).body for ref in ("t1", "t2")]
    told = json.dumps(bodies, ensure_ascii=False)
    assert "@" not in told
    number, bars = bodies
    assert number["tiles"][0]["value"] == 2
    assert "".join(word["text"] for word in number["tiles"][0]["sentence"]).endswith("assignee is a person")
    assert [(g["label"], g["count"]) for g in bars["tiles"][0]["groups"]] == [("unnamed", 2)]


async def test_a_chat_is_offered_the_tools_and_counts_with_them(store: IGraphDBProvider, monkeypatch: pytest.MonkeyPatch) -> None:
    """On every graph store: the turn decides its own policy from the store and the settings, both tools are offered, the preview
    counts what the person can open and the proposal reaches their page."""
    leases = served.Leases()
    monkeypatch.setattr(dashboard_tools, "TOOLS_OFFERED", True)
    monkeypatch.setattr(dashboard_tools.MessagingFactory, "create_lease_manager", lambda *_: leases)
    monkeypatch.setattr(dashboard_tools.MessagingUtils, "_get_redis_config", AsyncMock())
    everybody, one = tickets("open", 5), tickets("theirs", 2, direct=frozenset({w.RESTRICTED}), container="c-break")
    async with written(store, [*everybody, *one]) as world:
        for asker, opens in ((w.ADMIN, 5), (w.RESTRICTED, 7)):
            user = world.id(asker)
            context = in_run.chat(world.graph, user, org_id=world.org, policy=None)
            context.tool_state[EXCLUDED_APP_IDS_STATE_KEY] = [world.id(w.DEMO_APP)]
            del context.tool_state[KNOWLEDGE_GRAPH_POLICY_STATE_KEY]
            with another_request(world.org, user):
                await decide_knowledge_graph_policy(context.tool_state)
                seen, shown = await in_run.preview(context, in_run.dashboard()), await in_run.propose(context, in_run.dashboard())
            assert (seen.success, [tile["value"] for tile in seen.data["tiles"]]) == (True, [opens]), seen
            assert shown.success and len(context.event_sink.proposed) == 1, shown
    assert leases.places("answers") == 0
