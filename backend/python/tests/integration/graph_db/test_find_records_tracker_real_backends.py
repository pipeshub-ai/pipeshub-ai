"""The questions people ask of their tickets, answered by ``knowledgegraph__find_records`` as an agent calls it, on Neo4j, ArangoDB and PostgreSQL: the request's policy offers the
tool from the Labs flag, the tool resolves the person named, reads the store and answers with the text the model gets.

One tracker of 250 tickets: five priorities (the source says "Urgent" where we store HIGHEST), due dates before, on and after today and none, "Backlog", "To Do", "In Progress" and
"Done", labels, epics with sub-tickets, and assignees of whom two have nearly the same name and two nearly the same address, or nobody. Mira reads the whole project; Sam reads 80 of its
tickets one by one, and one that he does not read holds a label and an assignee no other ticket has. Every expected answer is counted from the list of tickets in plain Python, over the ones
the asker may read. Nobody has asked anything of the tracker before a test does.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && pytest tests/integration/graph_db/test_find_records_tracker_real_backends.py -m integration

PostgreSQL: ``scripts/pg_graph_it_local.sh`` (``tests/integration/real_graph.py`` says what it needs).
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import random
import re
import uuid
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.agent_loop.knowledge_graph_policy import decide_knowledge_graph_policy
from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.arangodb import Connectors, OriginTypes, ProgressStatus
from app.core.org_context import OrgContext, bind
from app.models.entities import Person, RecordType, TicketRecord
from app.services.featureflag.config.config import CONFIG
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.graph_db.postgres.pg_support import OrgBound, copy_kg_of_org
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    connect_postgres,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
logger = logging.getLogger("find-records-tracker-it")
ARANGO_DB = "find_records_tracker_it"

NOW = dt.datetime(2026, 12, 21, 10, tzinfo=dt.UTC)
TODAY = NOW.date()
URGENT = "HIGHEST"      # what a sync stores for the source's "Urgent"
PRIORITIES = (URGENT, "HIGH", "MEDIUM", "LOW", "LOWEST")
STATUS = {"Backlog": ("NEW", "not_started"), "To Do": ("NEW", "not_started"), "In Progress": ("IN_PROGRESS", "in_progress"), "Done": ("DONE", "done")}
NAMES = {"mira": ("Mira Novak", "mira.novak"), "dan": ("Dan Keller", "dan.keller"), "dann": ("Dan Kellner", "dan.kellner"), "doris": ("Doris Keller", "d.keller"),
         "sam": ("Sam Ode", "sam.ode"), "omar": ("Omar Reyes", "omar.reyes")}
MEMBERS = ("mira", "dan", "doris", "sam", "omar")      # "dann" has no account: a person the tracker names


@dataclass
class Ticket:
    n: int
    priority: str
    source_status: str
    due: dt.date | None
    assignee: str | None
    labels: tuple[str, ...]
    epic: int | None = None
    to_sam: bool = False

    @property
    def done(self) -> bool:
        return self.source_status == "Done"

    @property
    def overdue(self) -> bool:
        return self.due is not None and self.due < TODAY and not self.done


def _tickets() -> list[Ticket]:
    """The same list every time. Mira has exactly three open tickets of high priority that are past due."""
    rng = random.Random(21)
    who = ["mira"] * 90 + ["dan"] * 62 + ["dann"] * 20 + ["doris"] * 25 + [None] * 53
    said = ["Backlog"] * 40 + ["To Do"] * 38 + ["In Progress"] * 62 + ["Done"] * 110
    rng.shuffle(who)
    rng.shuffle(said)
    out = []
    for n in range(250):
        due = rng.choice((None, TODAY - dt.timedelta(days=rng.randint(1, 90)), TODAY - dt.timedelta(days=rng.randint(1, 90)), TODAY + dt.timedelta(days=rng.randint(1, 90))))
        out.append(Ticket(n, rng.choice(PRIORITIES), said[n], due, who[n], tuple(sorted(rng.sample(("api", "payroll", "web"), rng.randint(0, 2)))),
                          epic=n % 8 if n >= 8 and rng.random() < 0.5 else None, to_sam=rng.random() < 0.32))
    for t in rng.sample(out, 9):
        t.due = TODAY
    asked = [t for t in out if t.assignee == "mira" and t.priority == "HIGH" and t.overdue]
    assert len(asked) >= 3
    for t in asked[3:]:
        t.due = TODAY + dt.timedelta(days=30)
    unseen = next(t for t in out if not t.to_sam and t.assignee is None and t.n >= 8)
    unseen.assignee, unseen.labels = "omar", ("embargo",)
    return out


TICKETS = _tickets()


@dataclass
class World:
    graph: IGraphDBProvider
    org: str
    states: dict[str, dict[str, Any]] = field(default_factory=dict)

    def key(self, name: object) -> str:
        return f"{self.org}-{name}"

    def email(self, who: str) -> str:
        return f"{NAMES[who][1]}@{self.org}.test"

    def readable(self, who: str) -> list[Ticket]:
        return [t for t in TICKETS if who == "mira" or t.to_sam]

    async def ask(self, who: str = "mira", **call: Any) -> tuple[int, list[int], str]:  # noqa: ANN401
        """The tool as the agent calls it: (the total it states, the tickets it lists, its text). The total is one it calls exact."""
        ok, text = await self.call(who, **call)
        assert ok, text
        said = re.search(r"^Total: (\d+) matching records you can open \(exact\)", text, re.M)
        assert said, text
        listed = [int(json.loads(line[2:])["record_id"].rsplit("-t", 1)[1]) for line in text.splitlines() if line.startswith("- {")]
        return int(said.group(1)), listed, text

    async def whole(self, who: str, **call: Any) -> str:  # noqa: ANN401
        """An answer to compare with another one. Two calls that failed, or that ran out of their time, are alike as well, and show nothing."""
        ok, text = await self.call(who, **call)
        assert ok and not re.search(r"could not be|not checked|stopped|at least|in the time there was", text), text
        return text

    async def call(self, who: str = "mira", **call: Any) -> tuple[bool, str]:  # noqa: ANN401
        state = {"graph_provider": self.graph, "org_id": self.org, "user_id": self.key(who), "user_email": self.email(who), "config_service": _Labs(), "filters": {},
                 "current_time": NOW.isoformat(), "timezone": "UTC", "logger": logger}
        with bind(OrgContext(self.org, self.key(who), "job", "job:test", "t")):
            policy = await decide_knowledge_graph_policy(state)
            assert policy.record_query, "the store serves the record query, so the Labs flag offers the tool"
            return await KnowledgeGraph(state=state).find_records(**call)


class _Labs:
    """The org's Labs settings with exact record queries on."""

    async def get_config(self, _key: str, default: Any = None, **_: Any) -> Any:  # noqa: ANN401
        return {"featureFlags": {CONFIG.KNOWLEDGE_GRAPH_RECORD_QUERY: True}} if "platform" in _key else default


async def _seed(w: World) -> None:
    graph, org, app, project = w.graph, w.org, w.key("tracker"), w.key("project")
    records, users, people = C.RECORDS.value, C.USERS.value, C.PEOPLE.value

    def edge(from_id: str, from_col: str, to_id: str, to_col: str, **props: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"from_id": from_id, "from_collection": from_col, "to_id": to_id, "to_collection": to_col, "createdAtTimestamp": 1, **props}

    def day(date: dt.date) -> int:
        return int(dt.datetime.combine(date, dt.time(), tzinfo=dt.UTC).timestamp() * 1000)
    await graph.batch_upsert_nodes([{"id": app, "orgId": org, "name": "Tracker", "type": Connectors.JIRA.value, "appGroup": "Atlassian", "scope": "team", "isActive": True,
                                     "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], C.APPS.value)
    await graph.batch_upsert_nodes([{"id": w.key(m), "userId": w.key(m), "orgId": org, "email": w.email(m), "fullName": NAMES[m][0], "isActive": True} for m in MEMBERS], users)
    await graph.batch_upsert_nodes([Person(id=w.key("dann"), org_id=org, email=w.email("dann"), full_name=NAMES["dann"][0]).to_arango_person()], people)
    await graph.batch_upsert_nodes([{"id": project, "orgId": org, "groupName": "Project", "groupType": "PROJECT", "connectorName": Connectors.JIRA.value, "connectorId": app,
                                     "externalGroupId": project, "createdAtTimestamp": 1}], C.RECORD_GROUPS.value)
    tid = {t.n: w.key(f"t{t.n}") for t in TICKETS}
    await graph.batch_upsert_records([
        TicketRecord(id=tid[t.n], org_id=org, external_record_id=tid[t.n], record_name=f"Ticket {t.n}", origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA, connector_id=app, version=1,
                     source_created_at=1_000 + t.n, source_updated_at=2_000 + t.n, weburl=f"https://example.test/{t.n}", extraction_status=ProgressStatus.COMPLETED.value,
                     indexing_status=ProgressStatus.COMPLETED.value, record_group_id=project, record_type=RecordType.TICKET, status=STATUS[t.source_status][0], source_status=t.source_status,
                     state_category=STATUS[t.source_status][1], priority=t.priority, due_date=None if t.due is None else day(t.due), labels=list(t.labels), type="EPIC" if t.n < 8 else "TASK")
        for t in TICKETS])
    groups, belongs = C.RECORD_GROUPS.value, [edge(tid[t.n], records, project, C.RECORD_GROUPS.value) for t in TICKETS]
    await graph.batch_create_edges([edge(app, C.APPS.value, project, groups, relationshipType="PARENT_CHILD"), *(edge(project, groups, tid[t.n], records, relationshipType="PARENT_CHILD") for t in TICKETS),
                                    *(edge(tid[t.epic], records, tid[t.n], records, relationshipType="PARENT_CHILD") for t in TICKETS if t.epic is not None)], C.NODE_RELATIONS.value)
    await graph.batch_create_edges([edge(project, groups, app, C.APPS.value), *belongs], C.BELONGS_TO.value)
    await graph.batch_create_edges(belongs, C.INHERIT_PERMISSIONS.value)
    await graph.batch_create_edges([edge(w.key(m), users, app, C.APPS.value, syncState="COMPLETED", lastSyncUpdate=1) for m in ("mira", "sam")], C.USER_APP_RELATION.value)
    await graph.batch_create_edges([edge(w.key("mira"), users, project, groups, type="USER", role="READER"),
                                    *(edge(w.key("sam"), users, tid[t.n], records, type="USER", role="READER") for t in TICKETS if t.to_sam)], C.PERMISSION.value)
    await graph.batch_create_entity_relations([
        {"_from": f"{records}/{tid[t.n]}", "_to": f"{users if t.assignee in MEMBERS else people}/{w.key(t.assignee)}", "edgeType": "ASSIGNED_TO", "createdAtTimestamp": 1}
        for t in TICKETS if t.assignee])


async def _cleanup(graph: IGraphDBProvider, org: str) -> None:
    if isinstance(graph, Neo4jProvider):
        await graph.client.execute_query("MATCH (n) WHERE n.id STARTS WITH $org OR n.orgId = $org DETACH DELETE n", parameters={"org": org})
        return
    aql = graph.http_client.execute_aql
    for edges in (C.ENTITY_RELATIONS, C.IS_OF_TYPE, C.NODE_RELATIONS, C.BELONGS_TO, C.INHERIT_PERMISSIONS, C.PERMISSION, C.USER_APP_RELATION):
        await aql(f"FOR e IN {edges.value} FILTER CONTAINS(e._from, @org) OR CONTAINS(e._to, @org) REMOVE e IN {edges.value}", {"org": org})
    for docs in (C.RECORDS, C.TICKETS, C.USERS, C.PEOPLE, C.RECORD_GROUPS, C.APPS):
        await aql(f"FOR d IN {docs.value} FILTER STARTS_WITH(d._key, @org) REMOVE d IN {docs.value}", {"org": org})


@pytest.fixture(params=["neo4j", "arango", "postgres", "postgres_kg"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    """``postgres_kg``: with the typed copy of the connector finished, as it is a while after its first sync."""
    async with contextlib.AsyncExitStack() as stack:
        if request.param.startswith("postgres"):
            graph, db, org = await stack.enter_async_context(connect_postgres(logger))
            w = World(OrgBound(graph._p, org), org)
            await _seed(w)
            if request.param == "postgres_kg":
                await copy_kg_of_org(db, org)
            yield w
            return
        try:
            graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        if (disconnect := getattr(graph, "disconnect", None)) is not None:
            stack.push_async_callback(disconnect)
        w = World(graph, f"org-fr-{uuid.uuid4().hex[:10]}")
        stack.push_async_callback(_cleanup, graph, w.org)
        await _seed(w)
        yield w


# ---- what a caller writes ----------------------------------------------------------------------------------------------------------------------------------
HIGH, NOT_DONE = {"field": "priority", "in": ["HIGH"]}, {"not": {"field": "state_category", "in": ["done"]}}
PAST_DUE, DUE_TODAY = {"field": "due", "to": "today-1d"}, {"field": "due", "from": "today", "to": "today"}


def assigned(name: str) -> dict[str, Any]:
    return {"person": {"role": "assignee", "name": name}}


QUESTIONS: dict[str, tuple[list[dict[str, Any]], Callable[[Ticket], bool]]] = {
    "high priority, past due, assigned to Mira": ([HIGH, PAST_DUE, NOT_DONE, assigned("Mira Novak")], lambda t: t.priority == "HIGH" and t.overdue and t.assignee == "mira"),
    "due today": ([DUE_TODAY], lambda t: t.due == TODAY),
    "overdue and not done": ([PAST_DUE, NOT_DONE], lambda t: t.overdue),
    "in progress": ([{"field": "state_category", "in": ["in_progress"]}], lambda t: t.source_status == "In Progress"),
    "backlog": ([{"field": "source_status", "in": ["Backlog"]}], lambda t: t.source_status == "Backlog"),
    "not started": ([{"field": "state_category", "in": ["not_started"]}], lambda t: t.source_status in ("Backlog", "To Do")),
    "open and urgent": ([{"field": "priority", "in": ["Urgent"]}, NOT_DONE], lambda t: t.priority == URGENT and not t.done),
    "in the state To Do or the backlog": ([{"field": "status", "in": ["to do", "Backlog"]}], lambda t: t.source_status in ("Backlog", "To Do")),
    "not in the backlog": ([{"not": {"field": "status", "in": ["Backlog"]}}], lambda t: t.source_status != "Backlog"),
    "urgent or about payroll": ([{"any_of": [{"field": "priority", "in": ["highest"]}, {"field": "labels", "in": ["payroll"]}]}], lambda t: t.priority == URGENT or "payroll" in t.labels),
    "neither done nor about the web": ([{"not": {"any_of": [{"field": "state_category", "in": ["done"]}, {"field": "labels", "in": ["web"]}]}}], lambda t: not t.done and "web" not in t.labels),
    "nobody has it": ([{"person": {"role": "assignee", "missing": True}}], lambda t: t.assignee is None),
    "no due date": ([{"field": "due", "missing": True}], lambda t: t.due is None),
    "not Dan Keller's, open": ([{"not": assigned("Dan Keller")}, NOT_DONE], lambda t: t.assignee != "dan" and not t.done),
    "Dan's, one or the other": ([assigned("Dan")], lambda t: t.assignee in ("dan", "dann")),
    "Doris's": ([assigned("doris")], lambda t: t.assignee == "doris"),
    "mine": ([assigned("me")], lambda t: t.assignee == "mira"),
    "Dan Keller's": ([assigned("Dan Keller")], lambda t: t.assignee == "dan"),
    "Dan Kellner's": ([assigned("Dan Kellner")], lambda t: t.assignee == "dann"),
    "Doris Keller's": ([assigned("Doris Keller")], lambda t: t.assignee == "doris"),
}


def numbers(tickets: Iterable[Ticket]) -> list[int]:
    """In the order they are listed: the last updated first."""
    return sorted((t.n for t in tickets), reverse=True)


async def test_each_question_gets_exactly_the_right_tickets(world: World) -> None:
    said = {}
    for name, (where, holds) in QUESTIONS.items():
        right = numbers(t for t in TICKETS if holds(t))
        total, listed, _ = await world.ask(where=where, limit=50)
        assert (total, listed) == (len(right), right[:50]), name
        said[name] = total
    assert said["high priority, past due, assigned to Mira"] == 3 and said["due today"] == 9
    assert (said["in progress"], said["backlog"], said["not started"], said["mine"], said["Dan Keller's"], said["Dan Kellner's"], said["Doris Keller's"]) == (62, 40, 78, 90, 62, 20, 25)
    assert said["open and urgent"] > 20 and said["overdue and not done"] > 50      # more than one page of titles would show


async def test_a_person_who_reads_a_part_is_told_of_that_part_alone_in_rows_and_numbers(world: World) -> None:
    mine = world.readable("sam")
    assert 60 < len(mine) < 100
    for name, (where, holds) in QUESTIONS.items():
        if name == "mine":
            continue
        right = numbers(t for t in mine if holds(t))
        ok, text = await world.call("sam", where=where, limit=50)
        if not right and any("person" in c for c in where):      # nobody he shares a ticket with, or none that match: never how many there are
            assert ok and not re.search(r"Total: [1-9]", text), (name, text)
            continue
        total, listed, _ = await world.ask("sam", where=where, limit=50)
        assert (total, listed) == (len(right), right[:50]), name
    for group_by, of in (({"person_role": "assignee"}, lambda t: t.assignee), ({"field": "priority"}, lambda t: t.priority)):
        total, _, text = await world.ask("sam", where=[PAST_DUE, NOT_DONE], group_by=group_by, limit=0, top=20)
        right = Counter(of(t) for t in mine if t.overdue)
        assert total == sum(right.values())
        assert _groups(text) == {(NAMES[k][0] if k in NAMES else k): n for k, n in right.items() if k is not None}, text


def _groups(text: str) -> dict[str, int]:
    """The groups the text lists, a person by their name alone."""
    found = {}
    for label, n in re.findall(r"^- ([^{(\n][^\n]*?): (\d+) \(exact\)", text, re.M):
        found[re.sub(r" \([^)]*\)$", "", label)] = int(n)
    return found


async def test_the_most_overdue_come_first_and_overdue_is_counted_for_each_person(world: World) -> None:
    late = sorted((t for t in TICKETS if t.overdue), key=lambda t: (t.due, -t.n))
    total, listed, text = await world.ask(where=[PAST_DUE, NOT_DONE], sort="due asc", limit=5)
    assert total == len(late) and {t.due for t in TICKETS if t.n in listed} <= {t.due for t in late[:5]} and listed == [t.n for t in late[:5]], text
    _, _, text = await world.ask(where=[PAST_DUE, NOT_DONE], group_by={"person_role": "assignee"}, limit=0)
    assert _groups(text) == {NAMES[k][0]: n for k, n in Counter(t.assignee for t in late if t.assignee).items()}, text
    _, _, text = await world.ask(where=[], group_by={"field": "source_status"}, limit=0)
    assert _groups(text) == dict(Counter(t.source_status for t in TICKETS)), text


async def test_more_hits_than_a_page_are_counted_whole_and_paged_without_a_gap(world: World) -> None:
    done = numbers(t for t in TICKETS if t.done)
    seen, cursor = [], None
    for page in range(1, 4):
        total, listed, text = await world.ask(where=[{"field": "state_category", "in": ["done"]}], limit=50, **({"cursor": cursor} if cursor else {}))
        assert total == 110 and len(listed) == (50 if page < 3 else 10)
        seen += listed
        more = re.search(r"cursor[^\n]*?[\"'=: ]([A-Za-z0-9+/_=-]{8,})", text)
        cursor = more.group(1) if more else None
    assert seen == done and cursor is None


async def test_the_first_question_for_nobody_assigned_is_as_right_as_the_next(world: World) -> None:
    """Which record types a connector writes an assignee for is read once, for the first question that needs it."""
    right = numbers(t for t in TICKETS if t.assignee is None)
    for _ in range(2):
        total, listed, text = await world.ask(where=QUESTIONS["nobody has it"][0], limit=50)
        assert (total, listed) == (len(right), right[:50]) and "Not counted" not in text, text


async def test_people_of_nearly_one_name_are_counted_apart(world: World) -> None:
    total, _, text = await world.ask(where=[assigned("Dan")], limit=0)
    assert total == 82
    [line] = [line for line in text.splitlines() if line.startswith('The name "Dan" fits several people and the total counts all of them: ')]
    assert sorted(re.findall(r"(Dan Kell?n?er) \([^)]*\) (\d+)", line)) == [("Dan Keller", "62"), ("Dan Kellner", "20")], text
    # An address is one person, however like another's it is.
    for who, held in (("dan", 62), ("doris", 25)):
        total, listed, _ = await world.ask(where=[assigned(world.email(who))], limit=50)
        assert total == held and {t.assignee for t in TICKETS if t.n in listed} == {who}


UNKNOWN = {
    "a status": {"field": "status", "in": ["Parked"]}, "open, as a status": {"field": "status", "in": ["OPEN"]}, "a priority": {"field": "priority", "in": ["Severe"]},
    "a label": {"field": "labels", "in": ["embargx"]}, "a person": assigned("Omar Reyex"), "a project": {"field": "container", "in": ["Projecx"]},
    "a ticket": {"field": "parent", "in": ["TICKET-1"]}, "a person's id": {"person": {"role": "assignee", "ids": ["no-one"]}},
}


async def test_a_word_no_ticket_has_is_said_and_never_counted(world: World) -> None:
    for name, where in UNKNOWN.items():
        ok, text = await world.call(where=[where])
        assert ok and text.startswith("I do not know ") and "Total:" not in text, (name, text)
    _, text = await world.call(where=[UNKNOWN["a status"]])
    for word, n in Counter(t.source_status for t in TICKETS).items():
        assert f"{word} ({n})" in text
    _, text = await world.call(where=[UNKNOWN["a person"]])
    assert "Mira Novak" in text and "Omar Reyes" in text
    _, text = await world.call(where=[UNKNOWN["a project"]])
    assert "Containers here: Project (Tracker)." in text


async def test_what_only_an_unread_ticket_holds_reads_as_found_nowhere(world: World) -> None:
    """Sam does not read the one ticket with the label and the assignee, and reaches the project through single tickets alone."""
    pairs = ((lambda word: {"field": "labels", "in": [word]}, "embargo", "embargx"), (assigned, "Omar Reyes", "Omar Reyex"), (assigned, "Omar", "Omax"),
             (lambda word: {"person": {"role": "assignee", "ids": [word]}}, world.key("omar"), world.key("omax")),
             (lambda word: {"field": "container", "in": [word]}, "Project", "Projecx"), (lambda word: {"field": "container", "in": [word]}, world.key("project"), world.key("projecx")))
    for where, there, nowhere in pairs:
        for around in (lambda c: c, lambda c: {"not": c}):
            if "container" in str(where(there)) and around(1) != 1:
                continue        # a container condition stands at the top level alone
            one = await world.whole("sam", where=[around(where(there))])
            other = await world.whole("sam", where=[around(where(nowhere))])
            assert one.replace(there, "?") == other.replace(nowhere, "?") and "Total:" not in one, one
            assert "embargo" not in one.replace(there, "?") and "Omar" not in one.replace(there, "?")
    total, listed, _ = await world.ask(where=[{"field": "labels", "in": ["embargo"]}])        # Mira reads it
    assert total == 1 and [t.assignee for t in TICKETS if t.n in listed] == ["omar"]


async def test_who_has_the_very_name_and_is_not_shown_changes_no_answer(world: World) -> None:
    """The one ticket Sam does not read is handed to three more members, each nearer to a name he asks for than the person he does read tickets of. Whom a name means is
    chosen among the people he may be told of: chosen before that, "I do not know" about one of them told that another has that very name."""
    asked = [w(assigned(name)) for name in ("Keller Dan", "Dan Kelle", "Ode") for w in (lambda c: c, lambda c: {"not": c})]
    await world.call("sam", where=[asked[0]])        # the first question of a store that was just started can run out of the time for finding a person
    before = [await world.whole("sam", where=[c], limit=50) for c in asked]
    assert re.search(r"Total: \d+ .*\(exact\)", before[0]) and "Dan Keller" in before[0]
    nearer = {"n1": "Keller Dan", "n2": "Dan Kelle", "n3": "Ode"}
    await world.graph.batch_upsert_nodes([{"id": world.key(i), "userId": world.key(i), "orgId": world.org, "email": f"{i}@{world.org}.test", "fullName": name, "isActive": True}
                                          for i, name in nearer.items()], C.USERS.value)
    unread = next(t for t in TICKETS if t.assignee == "omar")
    await world.graph.batch_create_entity_relations([{"_from": f"{C.RECORDS.value}/{world.key(f't{unread.n}')}", "_to": f"{C.USERS.value}/{world.key(i)}", "edgeType": "ASSIGNED_TO",
                                                      "createdAtTimestamp": 1} for i in nearer])
    assert [await world.whole("sam", where=[c], limit=50) for c in asked] == before
    for name in nearer.values():        # Mira reads that ticket: to her it is theirs
        total, listed, _ = await world.ask(where=[assigned(name)])
        assert (total, listed) == (1, [unread.n]), name


def _crowd(tag: str, names: list[str], *, outside: bool = False) -> dict[str, tuple[str, str, bool]]:
    return {f"{tag}{i:04}": (name, f"{tag}{i:04}", outside) for i, name in enumerate(names)}


# Who is on a ticket Sam reads, who is on the one he does not, and what he asks. More people have each name than are asked about at once.
CROWDS = {
    "an outsider past the end of the list": ({**_crowd("aa", [f"Bavok A{i:03}" for i in range(22)]), **_crowd("az", ["Bavok Zoe"], outside=True)}, _crowd("am", [f"Bavok M{i:03}" for i in range(300)]),
                                             ["bavok"]),
    "a member without a name shares an address": ({**_crowd("ba", [f"Cemil A{i:03}" for i in range(19)]), "bn": ("", "bnemo", False), "bp": ("Cemil Nemo", "bnemo", True)},
                                                  _crowd("bb", [f"Cemil B{i:03}" for i in range(180)]), ["cemil"]),
    "one of a very common name": ({"cl": ("Dovid Lee", "clee", True), "cs": ("Dovid Leeson", "cleeson", False)}, {**_crowd("cm", ["Dovid Lee"] * 280), **_crowd("co", ["Dovid Lee"] * 280, outside=True)},
                                  ["dovid lee", "dovid le", "dovid", "lee dovid"]),
    "a name that only begins with it": ({"dl": ("Elvar Lee", "dlee", True)}, {**_crowd("dm", ["Elvar Le"] * 80 + [f"Elvar L{i:04}" for i in range(200)]),
                                                                               **_crowd("do", ["Elvar Le"] * 80 + [f"Elvar M{i:04}" for i in range(200)], outside=True)}, ["elvar le", "elvar", "elvar l"]),
    "nobody Sam may be told of": ({}, _crowd("em", ["Fjora Lee"] * 1_300, outside=True), ["fjora"]),
    "two letters": ({"fq": ("Qz", "fqz", True)}, {**_crowd("fm", ["Qz"] * 200), **_crowd("fo", ["Qz"] * 100 + ["Qzz"] * 5, outside=True)}, ["qz"]),
}


async def test_a_crowd_on_an_unread_ticket_changes_no_answer(world: World) -> None:
    unread, read = next(t for t in TICKETS if t.assignee == "omar"), next(t for t in world.readable("sam") if t.priority == "HIGH")

    async def put(ticket: Ticket, crowd: dict[str, tuple[str, str, bool]]) -> None:
        members = [{"id": world.key(i), "userId": world.key(i), "orgId": world.org, "email": f"{address}@{world.org}.test", "fullName": name, "isActive": True}
                   for i, (name, address, outside) in crowd.items() if not outside]
        others = [Person(id=world.key(i), org_id=world.org, email=f"{address}@{world.org}.test", full_name=name).to_arango_person() for i, (name, address, outside) in crowd.items() if outside]
        for nodes, collection in ((members, C.USERS.value), (others, C.PEOPLE.value)):
            if nodes:
                await world.graph.batch_upsert_nodes(nodes, collection)
                await world.graph.batch_create_entity_relations([{"_from": f"{C.RECORDS.value}/{world.key(f't{ticket.n}')}", "_to": f"{collection}/{n.get('id') or n['_key']}", "edgeType": "ASSIGNED_TO",
                                                                  "createdAtTimestamp": 1} for n in nodes])

    asked = {(crowd, name, wanted): [assigned(name) if wanted else {"not": assigned(name)}, HIGH] for crowd, (_, _, names) in CROWDS.items() for name in names
             for wanted in (True, False)[:1 if name != names[0] else 2]}
    for seen, _, _ in CROWDS.values():
        await put(read, seen)
    await world.call("sam", where=[assigned("bavok")])        # the first question of a store that was just started can run out of the time for finding a person
    before = {k: await world.whole("sam", where=where) for k, where in asked.items()}
    text = before["an outsider past the end of the list", "bavok", True]
    assert text.count("\n- Bavok A") == 20 and "(not a member)" not in text and "The name fits more people" in text, text
    for _, unseen, _ in CROWDS.values():
        await put(unread, unseen)
    for k, where in asked.items():
        assert await world.whole("sam", where=where) == before[k], k


async def test_what_an_unread_ticket_calls_an_address_is_not_told_and_finds_nobody(world: World) -> None:
    """Sam reads tickets of Dan Keller. The one ticket he does not read has Dan's address too, under another name: a person outside the organisation, to the tracker."""
    people = [*(assigned(name) for name in (world.email("dan"), "Dan Keller", "Night Heron", "Heron")), {"person": {"role": "assignee", "ids": [world.key("heron")]}}]
    asked = [w(person) for person in people for w in (lambda c: c, lambda c: {"not": c})]
    await world.call("sam", where=[asked[0]])        # the first question of a store that was just started can run out of the time for finding a person
    before = [await world.whole("sam", where=[c], limit=50) for c in asked]
    assert re.search(r"Total: \d+ .*\(exact\)", before[0]) and before[4].startswith('I do not know a person "Night Heron"')
    await world.graph.batch_upsert_nodes([Person(id=world.key("heron"), org_id=world.org, email=world.email("dan"), full_name="Night Heron").to_arango_person()], C.PEOPLE.value)
    unread = next(t for t in TICKETS if t.assignee == "omar")
    await world.graph.batch_create_entity_relations([{"_from": f"{C.RECORDS.value}/{world.key(f't{unread.n}')}", "_to": f"{C.PEOPLE.value}/{world.key('heron')}", "edgeType": "ASSIGNED_TO",
                                                      "createdAtTimestamp": 1}])
    assert [await world.whole("sam", where=[c], limit=50) for c in asked] == before
    for person in (people[2], people[4]):        # Mira reads that ticket: to her it is another name of Dan's
        total, _, text = await world.ask(where=[person], limit=0)
        assert total == 1 + sum(t.assignee == "dan" for t in TICKETS), text


async def test_a_role_only_an_unread_ticket_names_reads_as_one_nobody_has(world: World) -> None:
    """A store notes for each connector which roles its records carry, those Sam does not read included. The one ticket he does not read gets a reviewer: no answer lists that role
    for him, and none is worded in another way than before."""
    asked = [{"person": {"role": role, **who}} for role in ("reviewer", "reporter") for who in ({"name": "Dan Keller"}, {"name": "Zoe Nobody"}, {"ids": [world.key("dan")]})]
    await world.call("sam", where=[asked[0]])        # the first question of a store that was just started can run out of the time for finding a person
    before = [await world.whole("sam", where=[c]) for c in asked]
    for text in before:
        assert re.match(r"No record you can open names anybody as (reviewer|reporter), which says nothing about the person asked\. Roles people have on them: assignee\.\n", text), text
    unread = next(t for t in TICKETS if t.assignee == "omar")
    await world.graph.batch_create_entity_relations([{"_from": f"{C.RECORDS.value}/{world.key(f't{unread.n}')}", "_to": f"{C.USERS.value}/{world.key('dan')}", "edgeType": "REVIEWED_BY",
                                                      "createdAtTimestamp": 1}])
    while not await world.graph.backfill_role_carriers(world.org, world.key("tracker"), limit=500):
        pass
    kept = (await world.graph.get_role_carriers(world.org, [world.key("tracker")]))[world.key("tracker")]
    assert kept == {"TICKET:ASSIGNED_TO", "TICKET:REVIEWED_BY"}
    assert [await world.whole("sam", where=[c]) for c in asked] == before
    total, listed, _ = await world.ask(where=[{"person": {"role": "reviewer", "name": "Dan Keller"}}])        # Mira reads that ticket
    assert (total, listed) == (1, [unread.n])
    assert "Roles people have on them: assignee, reviewer." in (await world.call(where=[{"person": {"role": "reporter", "name": "Dan Keller"}}]))[1]


async def test_a_person_is_known_before_their_tickets_are_indexed(world: World) -> None:
    """A record counts from the moment a sync has written it, so whoever is on it is somebody from that moment too: search waits for the text, a count does not."""
    right = numbers(t for t in TICKETS if t.assignee == "doris")
    for n in right:
        await world.graph.update_node(world.key(f"t{n}"), C.RECORDS.value, {"indexingStatus": ProgressStatus.NOT_STARTED.value})
    for name in ("Doris Keller", "doris", world.email("doris")):
        total, listed, _ = await world.ask(where=[assigned(name)], limit=50)
        assert (total, listed) == (len(right), right), name


async def test_a_word_is_not_called_unknown_while_a_ticket_that_may_hold_it_cannot_be_judged(world: World) -> None:
    """The labels of one ticket are not stored, as in a record synced before they were kept."""
    word = {"field": "labels", "in": ["embargx"]}
    assert (await world.call(where=[word]))[1].startswith('I do not know labels "embargx"')
    await world.graph.update_node(world.key("t9"), C.TICKETS.value, {"labels": None})
    _, text = await world.call(where=[word])
    assert text.startswith('Total: 0 matching records you can open (not a confirmed zero: whether any record has labels "embargx" was not checked to the end; '), text
    assert "1 with labels unknown" in text
    _, text = await world.call(where=[{"not": word}], limit=0)
    assert text.startswith('Total: 249 matching records you can open (not confirmed: whether any record has labels "embargx" was not checked to the end; '), text


async def test_a_project_is_counted_by_its_name_and_named_only_to_who_reaches_it(world: World) -> None:
    total, _, text = await world.ask(where=[{"field": "container", "in": ["project"]}, NOT_DONE], limit=0)
    assert total == 140 and "Counted by container: Project (Tracker) 140." in text
    total, _, text = await world.ask(group_by={"field": "container"}, limit=0)
    assert total == 250 and "Counted by container: Project (Tracker) 250." in text
    total, _, text = await world.ask("sam", group_by={"field": "container"}, limit=0)
    assert total == len(world.readable("sam")) and f"Counted by container: others {total}." in text and "Project" not in text


async def test_the_tickets_of_an_epic_are_the_ones_the_asker_may_read(world: World) -> None:
    for who in ("mira", "sam"):
        epics = [t for t in world.readable(who) if t.n < 8]
        assert epics
        for epic in epics[:3]:
            right = numbers(t for t in world.readable(who) if t.epic == epic.n)
            ok, text = await world.call(who, where=[{"field": "parent", "in": [world.key(f"t{epic.n}")]}], limit=50)
            listed = [int(json.loads(line[2:])["record_id"].rsplit("-t", 1)[1]) for line in text.splitlines() if line.startswith("- {")]
            assert ok and listed == right and f"Total: {len(right)} " in text, text
