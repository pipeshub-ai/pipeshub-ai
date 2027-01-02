"""Against real servers: ``get_record_query_candidates`` on Neo4j 5.26,
ArangoDB 3.12 and PostgreSQL 18 returns exactly the seeded records a pushdown
selects, in the entity candidate order, hydrated with their ticket, deal,
people, organisations and links (``docs/record-query.md``).

Each case compares a provider's rows, every window concatenated, with a
Python reference: the seeded rows filtered by the pushdown's own semantics.

Seeded per test: Zendesk and Jira tickets (one with no status, one with no
created time), Salesforce deals, a Jira file with no type node; members and
an outside person in several roles, one member linked user -> record as
Slack writes it; accounts linked FOR_ACCOUNT and MENTIONS; a record link;
record groups nested three deep; a topic. Never returned: a deleted record, a
placeholder, another org's record, and another org's member, person and
account linked to this org's records.

The end-to-end case runs ``run_record_query`` with the real access check: a
member who reads some records gets totals, sums, groups and rows over those
only.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && pytest tests/integration/graph_db/test_record_query_real_backends.py -m integration

PostgreSQL: ``scripts/pg_graph_it_local.sh`` (``tests/integration/real_graph.py`` says what it needs).
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import datetime as dt
import json
import logging
import random
import re
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

from app import edition_config
from app.config.constants.arangodb import (
    RECORD_TYPE_COLLECTION_MAPPING,
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.data_processor import commenters as commenters_module
from app.connectors.core.base.data_processor.commenters import (
    COMMENTERS_BACKFILL_VERSION,
)
from app.connectors.core.base.data_processor.record_people import link_record_people
from app.exceptions.graph_db_exceptions import GraphWriteError
from app.models.entities import (
    CommentRecord,
    DealRecord,
    FileRecord,
    MailRecord,
    MessageRecord,
    Person,
    ProjectRecord,
    PullRequestRecord,
    Record,
    RecordType,
    TicketRecord,
    WebpageRecord,
)
from app.models.page_labels import PAGE_LABELS_FRESH_MS
from app.models.work_state import StateCategory, state_category_of
from app.modules.retrieval import carried_fields
from app.modules.retrieval.entity_permissions import AdmittedIds, EntityAccessContext
from app.modules.retrieval.record_fields import (
    MAIL_LIST_CUT_AT,
    PERSON_EDGES,
    ROLE_EDGES,
)
from app.modules.retrieval.record_query import extensions, paging
from app.modules.retrieval.record_query.engine import (
    NO_PERSON_ID,
    _commenters_not_all_read,
    prune_walk,
    run_record_query,
)
from app.modules.retrieval.record_query.evaluate import (
    field_value,
    state_category,
    tally,
)
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.policy import COMMENTERS_NOT_ALL_READ
from app.modules.retrieval.record_query.pushdown import (
    Pushdown,
    PushedFacts,
    PushedLinks,
    PushedPeople,
    pushdown,
)
from app.services.graph_db.common import utils as graph_utils
from app.services.graph_db.common.record_query_rows import (
    CLASSIFICATION_UNDECIDED,
    CLASSIFIED_ENTITY_TYPES,
    LINKED_PER_ROW,
    WALK_PARENTS_PER_RECORD,
    CandidateKey,
    WalkEdge,
)
from app.services.graph_db.conditions import NOT_NULL, Cond
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres import record_query as pg_query
from app.utils import clock
from tests.integration.graph_db.postgres.pg_support import (
    OrgBound,
    copy_kg_of_org,
    new_org,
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

ARANGO_DB = "record_query_it"
logger = logging.getLogger("record-query-it")

C = CollectionNames
ZENDESK, JIRA, SALESFORCE, LINEAR = Connectors.ZENDESK, Connectors.JIRA, Connectors.SALESFORCE, Connectors.LINEAR


@dataclass
class Spec:
    """One seeded record and what the graph holds for it."""

    kind: str  # ticket | deal | file | project
    connector: Connectors
    group: str | None
    created: int | None
    updated: int
    ticket: dict[str, Any] | None = None
    deal: dict[str, Any] | None = None
    project: dict[str, Any] | None = None
    # Synced before state categories were stored: the Ticket node has no stateCategory.
    legacy: bool = False
    readable: bool = True
    deleted: bool = False
    placeholder: bool = False
    other_org: bool = False
    topic: bool = False
    # extractionStatus: NOT_STARTED is a record waiting for classification on first use.
    extraction: str = ProgressStatus.COMPLETED.value


# Groups: root > child > grandchild (Zendesk), jira, account (Salesforce).
GROUP_PARENT = {"root": None, "child": "root", "grandchild": "child", "jira": None, "account": None}
GROUP_APP = {"root": ZENDESK, "child": ZENDESK, "grandchild": ZENDESK, "jira": JIRA, "account": SALESFORCE,
             "linear": LINEAR}


def _ticket(status: str | None, source_status: str | None, priority: str | None,
            resolved: int | None = None, due: int | None = None, *, category: str | None = None,
            item_type: str | None = None, labels: list[str] | None = None, milestone: str | None = None,
            releases: list[str] | None = None, components: list[str] | None = None,
            iterations: list[str] | None = None, iteration_ids: list[str] | None = None,
            points: float | None = None) -> dict[str, Any]:
    """The row's ticket as the graph holds it; the state category as a write stores it."""
    return {"status": status, "sourceStatus": source_status, "priority": priority,
            "resolvedAt": resolved, "dueAt": due, "stateCategory": state_category_of(status, category),
            "type": item_type, "labels": labels or [], "milestone": milestone, "fixVersions": releases or [],
            "components": components or [], "iterations": iterations or [], "iterationIds": iteration_ids or [],
            "storyPoints": points}


SPECS: dict[str, Spec] = {
    "t1": Spec("ticket", ZENDESK, "child", 1_000, 50_000, ticket=_ticket("OPEN", "Open", "HIGH", due=90_000),
               topic=True),
    "t2": Spec("ticket", ZENDESK, "root", 2_000, 60_000,
               ticket=_ticket("RESOLVED", "Solved", "LOW", resolved=70_000), readable=False),
    "t3": Spec("ticket", JIRA, "jira", 3_000, 40_000, ticket=_ticket(None, None, None), topic=True),
    "t4": Spec("ticket", ZENDESK, "grandchild", 4_000, 80_000, ticket=_ticket("IN_PROGRESS", "Doing", "MEDIUM")),
    "t5": Spec("ticket", ZENDESK, None, None, 30_000, ticket=_ticket("NEW", "New", "LOW")),
    "d1": Spec("deal", SALESFORCE, "account", 5_000, 20_000,
               deal={"amount": 1000.0, "closeDate": "2026-01-15", "isWon": True, "isClosed": True}),
    "d2": Spec("deal", SALESFORCE, "account", 6_000, 10_000,
               deal={"amount": 50000.0, "closeDate": None, "isWon": False, "isClosed": False}, readable=False),
    # Same newest time as d1: the id breaks the tie.
    "f1": Spec("file", JIRA, "jira", 7_000, 20_000),
    # Not classified yet: no topic or MENTIONS edge can exist; u2 keeps a topic
    # edge from an earlier classification while it is classified again.
    "u1": Spec("file", JIRA, "jira", 3_500, 35_000, extraction=ProgressStatus.NOT_STARTED.value),
    "u2": Spec("file", JIRA, "jira", 3_600, 36_000, extraction=ProgressStatus.QUEUED.value, topic=True),
    # Classification ran and failed: no edges, and not known either.
    "u3": Spec("file", JIRA, "jira", 3_700, 37_000, extraction=ProgressStatus.FAILED.value),
    "deleted": Spec("ticket", ZENDESK, "child", 1_500, 99_000, ticket=_ticket("OPEN", "Open", "HIGH"), deleted=True),
    "placeholder": Spec("ticket", ZENDESK, "child", 1_600, 98_000, ticket=_ticket("OPEN", "Open", "HIGH"),
                        placeholder=True),
    "foreign": Spec("ticket", ZENDESK, "child", 1_700, 97_000, ticket=_ticket("OPEN", "Open", "HIGH"),
                    other_org=True),
}
LIVE = [name for name, s in SPECS.items() if not (s.deleted or s.placeholder or s.other_org)]

# Tickets and a project of their own connector, outside every other
# test's scope (``Graph.connector_ids``): w3 was synced before state categories were
# stored, w4's status maps to no state category.
WORK_SPECS: dict[str, Spec] = {
    "w1": Spec("ticket", LINEAR, "linear", 3_100, 41_000, ticket=_ticket(
        "DONE", "Won't do", "HIGH", category="cancelled", item_type="FEATURE", labels=["Checkout", "web"],
        milestone="M1", releases=["2.0", "2.1"], components=["Payments"], iterations=["S2", "S1"],
        iteration_ids=["cycle-s2", "cycle-s1"], points=5)),
    "w2": Spec("ticket", LINEAR, "linear", 3_200, 42_000, ticket=_ticket(
        "IN_PROGRESS", "In Progress", "MEDIUM", item_type="STORY", releases=["2.0"], points=3)),
    "w3": Spec("ticket", LINEAR, "linear", 3_300, 43_000, ticket=_ticket("CLOSED", "Closed", "LOW",
                                                                        item_type="BUG"), legacy=True),
    "w4": Spec("ticket", LINEAR, "linear", 3_400, 44_000, ticket=_ticket("UNKNOWN", "Ready for triage", None,
                                                                        item_type="TASK")),
    "p1": Spec("project", LINEAR, "linear", 3_500, 45_000, project={
        "status": "Started", "priority": "HIGH", "leadName": "Lee", "health": "AT_RISK", "progress": 0.4,
        "startAt": 86_400_000, "targetAt": 172_800_000, "completedAt": None, "stateCategory": "in_progress"}),
}

# (record, person, edge type); "ann" and "bob" are members, "pete" a Person
# node, "zed" another org's member and "xena" another org's Person. Ann is
# three nodes of one email: "ann", a second account "ann2" and an outsider
# node "annx"; "annz" has her email in another org.
PEOPLE = {"ann": "user", "bob": "user", "pete": "person", "zed": "user", "xena": "person",
          "ann2": "user", "annx": "person", "annz": "user"}
COLLECTION = {name: "users" if kind == "user" else "person" for name, kind in PEOPLE.items()}
FOREIGN_PEOPLE = {"zed", "xena", "annz"}
ANN_NODES = ("ann", "ann2", "annx")
RECORD_PEOPLE = [
    ("t1", "ann", "ASSIGNED_TO"), ("t1", "pete", "REPORTED_BY"), ("t1", "zed", "ASSIGNED_TO"),
    ("t2", "ann", "REPORTED_BY"), ("t2", "bob", "ASSIGNED_TO"),
    ("t3", "bob", "ASSIGNED_TO"), ("t3", "xena", "REPORTED_BY"),
    ("t4", "ann", "ASSIGNED_TO"), ("t4", "ann", "REPORTED_BY"),
    ("d1", "ann", "OWNED_BY"), ("d1", "ann2", "LAST_MODIFIED_BY"), ("d2", "pete", "INVOLVED_IN"),
    ("t5", "annx", "REPORTED_BY"), ("t5", "annz", "ASSIGNED_TO"),
    ("deleted", "ann", "ASSIGNED_TO"), ("placeholder", "ann", "ASSIGNED_TO"), ("foreign", "ann", "ASSIGNED_TO"),
]
# Written user -> record, as Slack mentions are.
PEOPLE_TO_RECORD = [("f1", "bob", "MENTIONED_IN")]
ACCOUNTS = {"acme": True, "globex": True, "foreignco": False}  # whether this org's
RECORD_ORGS = [
    ("t1", "acme", "FOR_ACCOUNT"), ("t2", "globex", "MENTIONS"), ("t2", "foreignco", "FOR_ACCOUNT"),
    ("d1", "acme", "FOR_ACCOUNT"), ("d2", "acme", "MENTIONS"), ("d2", "globex", "FOR_ACCOUNT"),
    ("deleted", "acme", "FOR_ACCOUNT"),
]
RECORD_LINKS = [("t3", "t1", "BLOCKS"), ("f1", "t4", "RELATED")]
NAMES = {"ann": "Ann", "bob": "Bob", "pete": "Pete", "zed": "Zed", "xena": "Xena", "ann2": "", "annx": "Ann X",
         "annz": "Ann",
         "acme": "Acme", "globex": "Globex", "foreignco": "Foreign Co"}


@dataclass
class Graph:
    graph: IGraphDBProvider
    org: str
    other: str
    connectors: dict[Connectors, str] = field(default_factory=dict)
    work_app: str = ""
    store: str = ""  # neo4j | arango | postgres

    def of(self, org: str) -> IGraphDBProvider:
        """The provider as a request of ``org`` calls it: on PostgreSQL every call runs bound to one org."""
        return OrgBound(self.graph._p, org) if self.store == "postgres" else self.graph

    async def sql(self, statement: str, *args: Any) -> list[Any]:  # noqa: ANN401
        """A statement on PostgreSQL, in the org (``$1``)."""
        return await self.graph._q(lambda tx: tx.fetch(statement, self.org, *args), None, write=True)

    def app(self, connector: Connectors) -> str:
        return self.work_app if connector is LINEAR else self.connectors[connector]

    def rid(self, name: str) -> str:
        return f"{self.org}-{name}"

    def nid(self, name: str) -> str:
        return f"{self.org}-n-{name}"

    def gid(self, name: str) -> str:
        return f"{self.org}-g-{name}"

    def email(self, person: str) -> str:
        """Ann's nodes share one email, in two spellings of its case."""
        if person in ("ann", "annx", "annz"):
            return f"ann@{self.org}.test"
        if person == "ann2":
            return f"ANN@{self.org}.test"
        return f"{person}@{self.org}.test" if PEOPLE[person] == "user" else f"{person}@outside.test"

    @property
    def connector_ids(self) -> list[str]:
        return sorted(self.connectors.values())

    @property
    def topic(self) -> str:
        return f"{self.org}-topic"


def _record(g: Graph, name: str, spec: Spec) -> Record:
    org = g.other if spec.other_org else g.org
    base: dict[str, Any] = {
        "id": g.rid(name), "org_id": org, "external_record_id": g.rid(name), "record_name": f"{name} title",
        "origin": OriginTypes.CONNECTOR, "connector_name": spec.connector, "connector_id": g.app(spec.connector),
        "version": 1, "source_created_at": spec.created, "source_updated_at": spec.updated,
        "weburl": f"https://example.test/{name}", "is_deleted": spec.deleted, "is_placeholder": spec.placeholder,
        "extraction_status": spec.extraction,
        "indexing_status": ProgressStatus.QUEUED.value if spec.placeholder else ProgressStatus.COMPLETED.value,
        "record_group_id": g.gid(spec.group) if spec.group else None,
    }
    if spec.kind == "ticket":
        t = spec.ticket or {}
        return TicketRecord(**base, record_type=RecordType.TICKET, status=t["status"], source_status=t["sourceStatus"],
                            priority=t["priority"], resolved_at=t["resolvedAt"], due_date=t["dueAt"],
                            state_category=t["stateCategory"], type=t["type"], labels=t["labels"],
                            milestone=t["milestone"], fix_versions=t["fixVersions"], components=t["components"],
                            iterations=t["iterations"], iteration_ids=t["iterationIds"], story_points=t["storyPoints"])
    if spec.kind == "project":
        pj = spec.project or {}
        return ProjectRecord(**base, record_type=RecordType.PROJECT, status=pj["status"], priority=pj["priority"],
                             lead_name=pj["leadName"], health=pj["health"], progress=pj["progress"],
                             start_date=pj["startAt"], target_date=pj["targetAt"], completed_at=pj["completedAt"],
                             state_category=pj["stateCategory"])
    if spec.kind == "deal":
        d = spec.deal or {}
        return DealRecord(**base, record_type=RecordType.DEAL, amount=d["amount"], close_date=d["closeDate"],
                          is_won=d["isWon"], is_closed=d["isClosed"])
    if name == "f1":
        return FileRecord(**base, record_type=RecordType.FILE, is_file=True, extension="pdf", size_in_bytes=2048,
                          mime_type="application/pdf")
    return FileRecord(**base, record_type=RecordType.FILE, is_file=True)


async def _seed(g: Graph) -> None:
    graph = g.graph
    await graph.batch_upsert_nodes([
        {"id": key, "orgId": g.org, "name": connector.value, "type": connector.value, "appGroup": connector.value,
         "scope": "team", "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
        for connector, key in [*g.connectors.items(), (LINEAR, g.work_app)]
    ], C.APPS.value)
    await graph.batch_upsert_nodes([
        {"id": g.nid(n), "userId": g.nid(n), "orgId": g.other if n in FOREIGN_PEOPLE else g.org,
         "email": g.email(n), "fullName": NAMES[n], "isActive": True}
        for n, kind in PEOPLE.items() if kind == "user"
    ], C.USERS.value)
    await graph.batch_upsert_nodes([
        Person(id=g.nid(n), org_id=g.other if n in FOREIGN_PEOPLE else g.org, email=g.email(n),
               full_name=NAMES[n]).to_arango_person()
        for n, kind in PEOPLE.items() if kind == "person"
    ], C.PEOPLE.value)
    await graph.batch_upsert_nodes([
        {"id": g.nid(n), "name": NAMES[n], "accountType": "individual", "isActive": True, "isExternal": True,
         "parentOrgId": g.org if ours else g.other}
        for n, ours in ACCOUNTS.items()
    ], C.ORGS.value)
    await graph.batch_upsert_nodes([
        {"id": g.gid(name), "orgId": g.org, "groupName": name, "groupType": "PROJECT",
         "connectorName": GROUP_APP[name].value, "connectorId": g.app(GROUP_APP[name]),
         "externalGroupId": g.gid(name), "createdAtTimestamp": 1}
        for name in GROUP_APP
    ], C.RECORD_GROUPS.value)
    await graph.create_taxonomy_node_if_absent(C.TOPICS.value, {
        "id": g.topic, "name": "Payments", "normalizedName": "payments", "orgId": g.org,
    })
    await graph.batch_upsert_records([_record(g, name, spec) for name, spec in {**SPECS, **WORK_SPECS}.items()])
    if g.store == "postgres":  # an org's rows are apart: the other org holds its record as rows of its own too
        await g.of(g.other).batch_upsert_records([_record(g, "foreign", SPECS["foreign"])])
    for name in (n for n, spec in WORK_SPECS.items() if spec.legacy):
        await _drop_state_category(g, g.rid(name))
        await _drop_iteration_ids(g, g.rid(name))

    def edge(from_id: str, from_col: str, to_id: str, to_col: str, **attrs: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"from_id": from_id, "from_collection": from_col, "to_id": to_id, "to_collection": to_col,
                "createdAtTimestamp": 1, **attrs}

    # The hierarchy the access check walks: app > group > nested group > record.
    hierarchy: list[tuple[str, str, str, str]] = []  # (child, child collection, parent, parent collection)
    for name in GROUP_APP:
        parent = GROUP_PARENT.get(name)
        if parent is None:
            hierarchy.append((g.gid(name), C.RECORD_GROUPS.value, g.app(GROUP_APP[name]), C.APPS.value))
        else:
            hierarchy.append((g.gid(name), C.RECORD_GROUPS.value, g.gid(parent), C.RECORD_GROUPS.value))
    for name, spec in {**SPECS, **WORK_SPECS}.items():
        if spec.other_org:
            continue
        if spec.group:
            hierarchy.append((g.rid(name), C.RECORDS.value, g.gid(spec.group), C.RECORD_GROUPS.value))
        else:
            hierarchy.append((g.rid(name), C.RECORDS.value, g.app(spec.connector), C.APPS.value))
    await graph.batch_create_edges([
        edge(parent, pcol, child, ccol, relationshipType="PARENT_CHILD") for child, ccol, parent, pcol in hierarchy
    ], C.NODE_RELATIONS.value)
    await graph.batch_create_edges([
        edge(child, ccol, parent, pcol) for child, ccol, parent, pcol in hierarchy
    ], C.BELONGS_TO.value)
    await graph.batch_create_edges([
        edge(child, ccol, parent, pcol) for child, ccol, parent, pcol in hierarchy if ccol == C.RECORDS.value
    ], C.INHERIT_PERMISSIONS.value)

    ann = g.nid("ann")
    await graph.batch_create_edges([
        edge(ann, C.USERS.value, key, C.APPS.value, syncState="COMPLETED", lastSyncUpdate=1)
        for key in [*g.connectors.values(), g.work_app]
    ], C.USER_APP_RELATION.value)
    await graph.batch_create_edges([
        edge(ann, C.USERS.value, g.rid(name), C.RECORDS.value, type="USER", role="READER")
        for name in [*LIVE, *WORK_SPECS] if {**SPECS, **WORK_SPECS}[name].readable
    ], C.PERMISSION.value)

    collection = {"user": C.USERS.value, "person": C.PEOPLE.value}
    await graph.batch_create_entity_relations([
        {"_from": f"{C.RECORDS.value}/{g.rid(r)}", "_to": f"{collection[PEOPLE[p]]}/{g.nid(p)}",
         "edgeType": t, "createdAtTimestamp": 1}
        for r, p, t in RECORD_PEOPLE
    ] + [
        {"_from": f"{C.RECORDS.value}/{g.rid(r)}", "_to": f"{C.ORGS.value}/{g.nid(o)}",
         "edgeType": t, "createdAtTimestamp": 1}
        for r, o, t in RECORD_ORGS
    ])
    await graph.batch_create_entity_relations([
        {"_from": f"{collection[PEOPLE[p]]}/{g.nid(p)}", "_to": f"{C.RECORDS.value}/{g.rid(r)}",
         "edgeType": t, "createdAtTimestamp": 1}
        for r, p, t in PEOPLE_TO_RECORD
    ])
    await graph.batch_create_edges([
        edge(g.rid(a), C.RECORDS.value, g.rid(b), C.RECORDS.value, relationshipType=rel)
        for a, b, rel in RECORD_LINKS
    ], C.RECORD_LINKS.value)
    await graph.batch_create_edges([
        edge(g.rid(name), C.RECORDS.value, g.topic, C.TOPICS.value)
        for name, spec in SPECS.items() if spec.topic
    ], C.BELONGS_TO_TOPIC.value)


async def _drop_typed(g: Graph, collection: str, record_id: str, prop: str) -> None:
    """Take a property off a record's type node on PostgreSQL."""
    left = await g.sql("""UPDATE graph.nodes n SET doc = n.doc - $4::text FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'isOfType' AND e.from_id = $2
        AND e.to_coll = $3 AND n.org_id = $1 AND n.coll = $3 AND n.id = e.to_id RETURNING n.doc ? $4::text AS held""", record_id, collection, prop)
    assert [r["held"] for r in left] == [False]


async def _drop_state_category(g: Graph, record_id: str) -> None:
    """Take the state category off a stored ticket, as a ticket synced before state categories were holds none."""
    if isinstance(g.graph, Neo4jProvider):
        await g.graph.client.execute_query(
            "MATCH (:Record {id: $id})-[:IS_OF_TYPE]->(t:Ticket) REMOVE t.stateCategory", parameters={"id": record_id},
        )
        return
    if g.store == "postgres":
        await _drop_typed(g, C.TICKETS.value, record_id, "stateCategory")
        return
    await g.graph.http_client.execute_aql(
        f"UPDATE {{_key: @id}} WITH {{stateCategory: null}} IN {C.TICKETS.value} OPTIONS {{keepNull: false}}",
        {"id": record_id},
    )


async def _drop_iteration_ids(g: Graph, record_id: str) -> None:
    """Take the iteration ids off a stored ticket, as a ticket synced before they were stored holds none."""
    if isinstance(g.graph, Neo4jProvider):
        await g.graph.client.execute_query(
            "MATCH (:Record {id: $id})-[:IS_OF_TYPE]->(t:Ticket) REMOVE t.iterationIds", parameters={"id": record_id},
        )
        return
    if g.store == "postgres":
        await _drop_typed(g, C.TICKETS.value, record_id, "iterationIds")
        return
    await g.graph.http_client.execute_aql(
        f"UPDATE {{_key: @id}} WITH {{iterationIds: null}} IN {C.TICKETS.value} OPTIONS {{keepNull: false}}",
        {"id": record_id},
    )


async def _cleanup(graph: IGraphDBProvider, org: str) -> None:
    if isinstance(graph, Neo4jProvider):
        await graph.client.execute_query(
            "MATCH (n) WHERE n.id STARTS WITH $org OR n.orgId STARTS WITH $org DETACH DELETE n",
            parameters={"org": org},
        )
        return
    if isinstance(graph, OrgBound):
        for table in ("edges", "nodes"):
            await graph._q(lambda tx, table=table: tx.execute(f"DELETE FROM graph.{table} WHERE org_id = $1", graph.org), None, write=True)
        return
    aql = graph.http_client.execute_aql
    for edges in (
        C.ENTITY_RELATIONS.value, C.IS_OF_TYPE.value, C.RECORD_LINKS.value, C.NODE_RELATIONS.value,
        C.BELONGS_TO.value, C.INHERIT_PERMISSIONS.value, C.PERMISSION.value, C.USER_APP_RELATION.value,
        C.BELONGS_TO_TOPIC.value, C.ORG_APP_RELATION.value,
    ):
        await aql(f"FOR e IN {edges} FILTER CONTAINS(e._from, @org) OR CONTAINS(e._to, @org) REMOVE e IN {edges}",
                  {"org": org})
    # Every typed record collection, not a hand-kept list: a test that seeds a new record type would leave its
    # typed documents behind.
    typed = sorted(set(RECORD_TYPE_COLLECTION_MAPPING.values()))
    for docs in (
        C.RECORDS.value, *typed, C.USERS.value, C.PEOPLE.value, C.ORGS.value,
        C.RECORD_GROUPS.value, C.APPS.value, C.TOPICS.value,
    ):
        await aql(f"FOR d IN {docs} FILTER STARTS_WITH(d._key, @org) REMOVE d IN {docs}", {"org": org})


@contextlib.asynccontextmanager
async def seeded_graph(backend: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Graph]:
    """The seeded world on ``backend``. ``postgres_kg``: PostgreSQL whose typed copy of the connectors is finished, so that the
    scan starts from it; what a test writes afterwards waits in the change log, as it does until the worker takes it."""
    async with contextlib.AsyncExitStack() as stack:
        if backend.startswith("postgres"):
            graph, db, org = await stack.enter_async_context(connect_postgres(logger))
            store, other = "postgres", new_org()
            stack.push_async_callback(_cleanup, OrgBound(graph._p, other), other)
        else:
            try:
                graph = await (
                    connect_neo4j(logger, monkeypatch) if backend == "neo4j" else connect_arango(logger, ARANGO_DB)
                )
            except Exception as exc:
                backend_unavailable(backend, exc)
            disconnect = getattr(graph, "disconnect", None)
            if disconnect is not None:
                stack.push_async_callback(disconnect)
            store, org = backend, f"org-rq-{uuid.uuid4().hex[:10]}"
            other = f"{org}-x"
        g = Graph(graph, org, other, {c: f"{org}-app-{c.value.lower()}" for c in (ZENDESK, JIRA, SALESFORCE)},
                  work_app=f"{org}-app-linear", store=store)
        stack.push_async_callback(_cleanup, graph, org)
        await _seed(g)
        if backend == "postgres_kg":
            await copy_kg_of_org(db, org)
        yield g


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def seeded(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Graph]:
    async with seeded_graph(request.param, monkeypatch) as g:
        yield g


# For what a scan finds: PostgreSQL also where the scan starts from the typed copy of the connectors.
every_start = pytest.mark.parametrize("seeded", ["neo4j", "arango", "postgres", "postgres_kg"], indirect=True)


# ---------------------------------------------------------------- reference


def _expected_row(g: Graph, name: str, pushed: Pushdown | None = None) -> dict[str, Any]:
    spec = SPECS[name]
    people = [
        {"role": t, "id": g.nid(p), "collection": COLLECTION[p], "name": NAMES[p], "email": g.email(p)}
        for r, p, t in RECORD_PEOPLE + PEOPLE_TO_RECORD if r == name and p not in FOREIGN_PEOPLE
    ]
    orgs = [{"id": g.nid(o), "name": NAMES[o]} for r, o, _ in RECORD_ORGS if r == name and ACCOUNTS[o]]
    links = [{"id": g.rid(b if a == name else a), "relation": rel}
             for a, b, rel in RECORD_LINKS if name in (a, b)]
    return {
        "_key": g.rid(name), "externalRecordId": g.rid(name), "recordName": f"{name} title",
        "recordType": {"ticket": "TICKET", "deal": "DEAL", "file": "FILE"}[spec.kind],
        "connectorName": spec.connector.value, "connectorId": g.app(spec.connector),
        "recordGroupId": g.gid(spec.group) if spec.group else None, "externalParentId": None, "externalGroupId": None,
        "webUrl": f"https://example.test/{name}",
        "createdAt": spec.created, "updatedAt": spec.updated,
        "ticket": dict(spec.ticket) if spec.ticket else None, "deal": dict(spec.deal) if spec.deal else None,
        "project": None, "pullRequest": None, "mail": None, "webpage": None,
        "people": people, "organizations": orgs, "links": links,
        "extractionStatus": spec.extraction,
        # Every seeded record is written at version 1, without a source's own fields or claims read from its text.
        "version": 1, "sourceAttributes": None, "extractedAttributes": None, "valuesAsOf": None, "sourceVersion": None,
        "contentState": None,
        # No seeded record has commenters read, nor an author mark.
        "commenterCount": None, "commenterEdges": 0, "authorsPartial": None, "assigneeStated": False if spec.kind == "ticket" else None,
        "entities": [e for e in (pushed or {}).get("entities", [])
                     if e["type"] in CLASSIFIED_ENTITY_TYPES and _entity_holds(g, name, e)],
    }


def _descendants(groups: list[str]) -> set[str]:
    out = set(groups)
    changed = True
    while changed:
        more = {child for child, parent in GROUP_PARENT.items() if parent in out}
        changed = not more <= out
        out |= more
    return out


def _entity_holds(g: Graph, name: str, entity: dict[str, str]) -> bool:
    kind, eid = entity["type"], entity["id"]
    if kind == "record":
        return eid == g.rid(name)
    if kind == "record_group":
        return SPECS[name].group is not None and eid == g.gid(SPECS[name].group)
    if kind == "topic":
        return SPECS[name].topic and eid == g.topic
    if kind == "person":
        return any(r == name and p not in FOREIGN_PEOPLE and g.nid(p) == eid
                   for r, p, _ in RECORD_PEOPLE + PEOPLE_TO_RECORD)
    raise AssertionError(kind)


def _holds(g: Graph, name: str, pushed: Pushdown, within: list[dict[str, list[str]]] | None) -> bool:
    row, spec = _expected_row(g, name), SPECS[name]
    if "sources" in pushed and row["connectorName"] not in pushed["sources"]:
        return False
    if "record_types" in pushed and row["recordType"] not in pushed["record_types"]:
        return False
    for clause in pushed.get("containers", []):
        groups = {g.gid(x) for x in _descendants([n for n in GROUP_PARENT if g.gid(n) in clause])} | set(clause)
        if spec.group is None or g.gid(spec.group) not in groups:
            return False
    for key, value in (("created", row["createdAt"]), ("updated", row["updatedAt"])):
        start, end = pushed.get(key, [None, None])
        # A record without the date stays a candidate: the evaluator counts it unknown.
        if value is not None and ((start is not None and value < start) or (end is not None and value > end)):
            return False
    for person in pushed.get("people", []):
        if not any(p["id"] in person["ids"] and p["role"] in person["edges"] for p in row["people"]):
            return False
    for edges in pushed.get("role_missing", []):
        if any(p["role"] in edges for p in row["people"]):
            return False
    waiting = spec.extraction in CLASSIFICATION_UNDECIDED
    for org_ids in pushed.get("organizations", []):
        if not (any(o["id"] in org_ids for o in row["organizations"]) or waiting):
            return False
    for link in pushed.get("links", []):
        if not any(lk["id"] in link["ids"] and link["relation"] in (None, lk["relation"]) for lk in row["links"]):
            return False
    if not all(row["_key"] in ids for ids in pushed.get("records", [])):
        return False
    # Known misses only: no stored state category or list, or no Ticket node, passes.
    ticket = spec.ticket or {}
    if any(ticket.get("stateCategory") is not None and ticket["stateCategory"] not in categories
           for categories in pushed.get("state_categories", [])):
        return False
    for entry in pushed.get("lists", []):
        stored = ticket.get(entry["property"])
        # Trimmed and upper case; a value outside printable ASCII is one the store cannot judge, so it passes.
        if stored is not None and not any(not re.fullmatch(r"[ -~]*", v) or v.strip(" ").upper() in entry["values"]
                                          for v in stored):
            return False
    if not all(_entity_holds(g, name, e) or (waiting and e["type"] in CLASSIFIED_ENTITY_TYPES)
               for e in pushed.get("entities", [])):
        return False
    # An empty limit is a limit that admits nothing, as ``within_param`` reads it.
    for scope in ([] if within is None else within or [{}]):
        if not (row["connectorId"] in scope.get("apps", []) or row["_key"] in scope.get("records", [])
                or (spec.group is not None and g.gid(spec.group) in scope.get("groups", []))):
            return False
    return True


def _reference(g: Graph, pushed: Pushdown, within: list[dict[str, list[str]]] | None = None) -> list[dict[str, Any]]:
    rows = [_expected_row(g, n, pushed) for n in LIVE if _holds(g, n, pushed, within)]
    return sorted(rows, key=lambda r: (-r["updatedAt"], r["_key"]))


def _normal(row: dict[str, Any]) -> dict[str, Any]:
    """A row with its edge lists in a fixed order: the contract orders records, not edges."""
    def key(item: dict[str, Any]) -> tuple[str, ...]:
        return tuple(f"{k}={item[k]}" for k in sorted(item))

    # What first use needs to queue classification, what tells whether search can read the record, a file's own
    # facts, and a chat record's channel, message part and attached-file mark: checked in tests of their own.
    kept = {k: v for k, v in row.items()
            if k not in ("indexingStatus", "hasIndexedCopy", "virtualRecordId", "contentRev", "mimeType", "file", "sizeInBytes",
                         "channel", "message", "attachedFile")}
    return {**kept, **{k: sorted(row[k], key=key) for k in ("people", "organizations", "links", "entities")}}


async def _scan(g: Graph, pushed: Pushdown, *, scan_cap: int = 1_000,
                within: list[dict[str, list[str]]] | None = None) -> tuple[list[CandidateKey], bool]:
    found = await g.graph.get_record_query_candidates(
        g.org, connector_ids=g.connector_ids, pushdown=pushed, scan_cap=scan_cap, timeout_seconds=30, within=within,
    )
    return found.keys, found.capped


async def _all_windows(g: Graph, pushed: Pushdown, *, window: int = 2, scan_cap: int = 1_000,
                       within: list[dict[str, list[str]]] | None = None) -> tuple[list[dict[str, Any]], bool]:
    """The scan's candidates read back as rows, ``window`` ids at a time, in scan order."""
    keys, capped = await _scan(g, pushed, scan_cap=scan_cap, within=within)
    rows: list[dict[str, Any]] = []
    for start in range(0, len(keys), window):
        ids = [k.id for k in keys[start:start + window]]
        found = await g.graph.get_record_query_rows(g.org, admitted=AdmittedIds.for_system_job(g.org, ids), pushdown=pushed, timeout_seconds=30)
        by_id = {r["_key"]: r for r in found}
        assert len(found) == len(ids) and set(by_id) == set(ids)
        rows += [by_id[i] for i in ids]
    return rows, capped


async def _assert_matches(g: Graph, pushed: Pushdown, within: list[dict[str, list[str]]] | None = None) -> None:
    expected = _reference(g, pushed, within)
    rows, capped = await _all_windows(g, pushed, within=within)
    assert capped is False
    assert [r["_key"] for r in rows] == [r["_key"] for r in expected]
    assert [_normal(r) for r in rows] == [_normal(r) for r in expected]


# --------------------------------------------------------------------- cases


def _cases(g: Graph) -> dict[str, Pushdown]:
    ann, bob, pete, zed = (g.nid(n) for n in ("ann", "bob", "pete", "zed"))
    return {
        "nothing": Pushdown(),
        "sources": Pushdown(sources=["ZENDESK", "SALESFORCE"]),
        "record_types": Pushdown(record_types=["DEAL", "FILE"]),
        "containers_root_nested": Pushdown(containers=[[g.gid("root")]]),
        "containers_child": Pushdown(containers=[[g.gid("child"), g.gid("jira")]]),
        "containers_a_group_and_its_subgroup": Pushdown(containers=[[g.gid("root")], [g.gid("child")]]),
        "containers_apart": Pushdown(containers=[[g.gid("child")], [g.gid("jira")]]),
        "created_window": Pushdown(created=[2_000, 5_000]),
        "created_open_end": Pushdown(created=[None, 3_000]),
        "created_open_start": Pushdown(created=[3_000, None]),
        "updated_open_start": Pushdown(updated=[45_000, None]),
        "people_assignee": Pushdown(people=[PushedPeople(edges=list(ROLE_EDGES["assignee"]), ids=[ann])]),
        "people_any_role_person_node": Pushdown(people=[PushedPeople(edges=list(PERSON_EDGES), ids=[pete])]),
        "people_mentioned_user_to_record": Pushdown(
            people=[PushedPeople(edges=list(ROLE_EDGES["mentioned"]), ids=[bob])]),
        "people_two_conditions": Pushdown(people=[
            PushedPeople(edges=list(ROLE_EDGES["assignee"]), ids=[ann, bob]),
            PushedPeople(edges=list(ROLE_EDGES["reporter"]), ids=[ann]),
        ]),
        "people_foreign_member": Pushdown(people=[PushedPeople(edges=list(PERSON_EDGES), ids=[zed])]),
        "organizations": Pushdown(organizations=[[g.nid("acme")]]),
        "organizations_any_and_all": Pushdown(organizations=[[g.nid("acme"), g.nid("globex")], [g.nid("globex")]]),
        "organizations_foreign": Pushdown(organizations=[[g.nid("foreignco")]]),
        "links_either_direction": Pushdown(links=[PushedLinks(ids=[g.rid("t1")], relation=None)]),
        "links_incoming": Pushdown(links=[PushedLinks(ids=[g.rid("t3")], relation=None)]),
        "links_relation": Pushdown(links=[PushedLinks(ids=[g.rid("t4"), g.rid("t1")], relation="RELATED")]),
        "entity_topic": Pushdown(entities=[{"type": "topic", "id": g.topic}]),
        "entity_topic_from_a_source": Pushdown(entities=[{"type": "topic", "id": g.topic}], sources=["JIRA"]),
        "entity_topic_in_container": Pushdown(entities=[{"type": "topic", "id": g.topic}],
                                              containers=[[g.gid("jira")]]),
        "organizations_in_container": Pushdown(organizations=[[g.nid("acme")]], containers=[[g.gid("jira")]]),
        "entity_record": Pushdown(entities=[{"type": "record", "id": g.rid("t4")}]),
        "entity_record_group": Pushdown(entities=[{"type": "record_group", "id": g.gid("child")}]),
        "entity_person": Pushdown(entities=[{"type": "person", "id": bob}]),
        "entity_person_outsider": Pushdown(entities=[{"type": "person", "id": pete}]),
        "combined": Pushdown(
            sources=["ZENDESK", "JIRA"], record_types=["TICKET"], containers=[[g.gid("root"), g.gid("jira")]],
            created=[1_000, None], updated=[None, 85_000],
            people=[PushedPeople(edges=list(PERSON_EDGES), ids=[ann, bob])],
        ),
        "combined_edges": Pushdown(
            organizations=[[g.nid("acme")]], people=[PushedPeople(edges=list(ROLE_EDGES["owner"]), ids=[ann])],
            record_types=["DEAL"],
        ),
        "combined_entities": Pushdown(
            entities=[{"type": "topic", "id": g.topic}, {"type": "person", "id": ann}],
            links=[PushedLinks(ids=[g.rid("t3")], relation="BLOCKS")],
        ),
        "records": Pushdown(records=[[g.rid("t1"), g.rid("t4"), g.rid("d1")]]),
        "records_two_mentions": Pushdown(records=[[g.rid("t1"), g.rid("t4")], [g.rid("t4"), g.rid("d1")]]),
        "records_and_people": Pushdown(
            records=[[g.rid("t1"), g.rid("t2"), g.rid("t4")]],
            people=[PushedPeople(edges=list(PERSON_EDGES), ids=[ann, bob])],
        ),
        "records_foreign": Pushdown(records=[["no-such-record"]]),
        "state_categories": Pushdown(state_categories=[["open", "not_started"]]),
        "state_categories_and_record_type": Pushdown(state_categories=[["in_progress"]], record_types=["TICKET"]),
        "lists": Pushdown(lists=[{"property": "labels", "values": ["NONE-SUCH"]}]),
        "nothing_matches": Pushdown(sources=["ZENDESK"], record_types=["DEAL"]),
        "empty_choice": Pushdown(sources=[]),
    }


CASE_NAMES = list(_cases(Graph(None, "o", "x")).keys())  # type: ignore[arg-type]


@every_start
@pytest.mark.parametrize("case", CASE_NAMES)
async def test_each_pushdown_equals_the_reference(seeded: Graph, case: str) -> None:
    pushed = _cases(seeded)[case]
    expected = _reference(seeded, pushed)
    if case not in ("nothing_matches", "empty_choice", "people_foreign_member", "organizations_foreign",
                    "records_foreign", "containers_apart"):
        assert expected, f"case {case} selects nothing; it would not test the key"
    await _assert_matches(seeded, pushed)


async def test_the_reference_cases_select_what_they_say(seeded: Graph) -> None:
    """Guards the reference itself on a few hand-checked answers."""
    g = seeded
    cases = _cases(g)

    def keys(case: str) -> list[str]:
        return [r["_key"].removeprefix(f"{g.org}-") for r in _reference(g, cases[case])]

    assert keys("nothing") == ["t4", "t2", "t1", "t3", "u3", "u2", "u1", "t5", "d1", "f1", "d2"]
    # Records not classified yet stay candidates for what classification links.
    assert keys("entity_topic") == ["t1", "t3", "u3", "u2", "u1"]
    assert keys("organizations") == ["t1", "u3", "u2", "u1", "d1", "d2"]
    assert keys("organizations_in_container") == ["u3", "u2", "u1"]
    assert keys("containers_root_nested") == ["t4", "t2", "t1"]
    assert keys("containers_a_group_and_its_subgroup") == ["t4", "t1"]
    assert keys("containers_apart") == []
    assert keys("people_assignee") == ["t4", "t1"]
    assert keys("people_any_role_person_node") == ["t1", "d2"]
    assert keys("links_either_direction") == ["t3"]
    # t5 has no created time: a candidate either way, counted unknown by the evaluator.
    assert keys("created_open_end") == ["t2", "t1", "t3", "t5"]
    assert keys("created_open_start") == ["t4", "t3", "u3", "u2", "u1", "t5", "d1", "f1", "d2"]
    # t3 stores no state category and stays; t2 (done) and t4 (in progress) are known misses.
    assert keys("state_categories_and_record_type") == ["t4", "t3"]
    assert "t1" in keys("state_categories") and "t4" not in keys("state_categories") and "f1" in keys("state_categories")
    assert not {"t1", "t3", "t4", "t5"} & set(keys("lists")) and "f1" in keys("lists")


async def test_hydration_shapes_and_missing_values(seeded: Graph) -> None:
    g = seeded
    rows, _ = await _all_windows(g, Pushdown(), window=100)
    by_key = {r["_key"].removeprefix(f"{g.org}-"): r for r in rows}
    assert set(by_key) == set(LIVE)
    for row in rows:
        assert set(row) == {"_key", "externalRecordId", "recordName", "recordType", "connectorName", "connectorId", "recordGroupId",
                            "externalParentId", "externalGroupId", "webUrl", "createdAt", "updatedAt", "ticket", "deal", "project", "pullRequest", "mail", "people", "organizations", "links",
                            "extractionStatus", "indexingStatus", "hasIndexedCopy", "virtualRecordId", "contentRev", "mimeType", "version",
                            "sourceAttributes", "extractedAttributes", "valuesAsOf", "sourceVersion", "contentState", "entities",
                            "commenterCount", "commenterEdges", "authorsPartial", "assigneeStated", "file", "sizeInBytes", "channel", "message", "webpage",
                            "attachedFile"}
    assert by_key["u3"]["extractionStatus"] == "FAILED"
    # A file's own facts come from the record and its file node, and read as the fields name them.
    assert by_key["f1"]["file"] == {"extension": "pdf", "isFile": True, "sizeInBytes": None}
    assert (field_value(by_key["f1"], "extension"), field_value(by_key["f1"], "size_bytes"),
            field_value(by_key["f1"], "mime_type")) == ("pdf", 2048, "application/pdf")
    assert field_value(by_key["u1"], "mime_type") is None  # stored as application/unknown
    assert by_key["t1"]["file"] is None and by_key["d1"]["file"] is None
    assert by_key["u1"]["extractionStatus"] == "NOT_STARTED" and by_key["t1"]["extractionStatus"] == "COMPLETED"
    assert by_key["u1"]["indexingStatus"] == "COMPLETED" and by_key["u1"]["entities"] == []
    assert by_key["t3"]["ticket"] == {"status": None, "sourceStatus": None, "priority": None,
                                      "resolvedAt": None, "dueAt": None, "stateCategory": None, "type": None,
                                      "labels": [], "milestone": None, "fixVersions": [], "components": [],
                                      "iterations": [], "iterationIds": [], "storyPoints": None}
    assert by_key["t1"]["ticket"]["stateCategory"] == "open" and by_key["t1"]["project"] is None
    assert by_key["t2"]["ticket"]["resolvedAt"] == 70_000
    assert by_key["t1"]["ticket"]["dueAt"] == 90_000
    assert by_key["t5"]["createdAt"] is None and by_key["t5"]["recordGroupId"] is None
    assert by_key["f1"]["ticket"] is None and by_key["f1"]["deal"] is None
    assert by_key["d1"]["deal"] == {"amount": 1000.0, "closeDate": "2026-01-15", "isWon": True, "isClosed": True}
    assert by_key["d2"]["deal"]["closeDate"] is None and by_key["d2"]["deal"]["isWon"] is False
    assert by_key["d1"]["ticket"] is None and by_key["t1"]["deal"] is None
    # Another org's member and Person are never hydrated; one member in two roles is two entries.
    assert sorted((p["role"], p["name"]) for p in by_key["t1"]["people"]) == [("ASSIGNED_TO", "Ann"),
                                                                              ("REPORTED_BY", "Pete")]
    assert sorted(p["role"] for p in by_key["t4"]["people"]) == ["ASSIGNED_TO", "REPORTED_BY"]
    assert by_key["t3"]["people"] == [{"role": "ASSIGNED_TO", "id": g.nid("bob"), "collection": "users", "name": "Bob",
                                       "email": g.email("bob")}]
    assert by_key["f1"]["people"] == [{"role": "MENTIONED_IN", "id": g.nid("bob"), "collection": "users", "name": "Bob",
                                       "email": g.email("bob")}]
    assert by_key["t2"]["organizations"] == [{"id": g.nid("globex"), "name": "Globex"}]
    assert by_key["t1"]["links"] == [{"id": g.rid("t3"), "relation": "BLOCKS"}]
    assert by_key["t5"]["people"] == [{"role": "REPORTED_BY", "id": g.nid("annx"), "collection": "person", "name": "Ann X",
                                       "email": g.email("annx")}]
    assert by_key["t5"]["organizations"] == [] and by_key["t5"]["links"] == []


@every_start
async def test_the_scan_orders_keys_newest_first_with_the_time_it_orders_by(seeded: Graph) -> None:
    g = seeded
    keys, capped = await _scan(g, Pushdown())
    assert capped is False
    expected = _reference(g, Pushdown())
    assert keys == [CandidateKey(r["_key"], r["updatedAt"]) for r in expected]


async def test_rows_are_read_only_for_this_orgs_live_records(seeded: Graph) -> None:
    g = seeded
    ids = [g.rid(n) for n in ("t1", "deleted", "foreign", "placeholder")] + ["no-such-record"]
    rows = await g.graph.get_record_query_rows(g.org, admitted=AdmittedIds.for_system_job(g.org, ids), pushdown=Pushdown())
    # The placeholder is a live record of the org: the scan, not the read, leaves it out.
    assert sorted(r["_key"] for r in rows) == sorted([g.rid("t1"), g.rid("placeholder")])
    assert await g.of(g.other).get_record_query_rows(g.other, admitted=AdmittedIds.for_system_job(g.other, [g.rid("foreign")]), pushdown=Pushdown()) != []
    assert await g.graph.get_record_query_rows(g.org, admitted=AdmittedIds.for_system_job(g.org, []), pushdown=Pushdown()) == []


@every_start
async def test_the_scan_cap_bounds_the_candidates_and_says_so(seeded: Graph) -> None:
    g = seeded
    total = len(LIVE)
    keys, capped = await _scan(g, Pushdown(), scan_cap=3)
    assert capped is True
    assert len(keys) == 3
    assert len({k.id for k in keys}) == 3
    stamps = [(-k.sort_ts, k.id) for k in keys]
    assert stamps == sorted(stamps)
    _, capped = await _all_windows(g, Pushdown(), window=100, scan_cap=total + 1)
    assert capped is False
    # A seeded scan over edges counts records, not edges: ann is on t4 twice.
    people = Pushdown(people=[PushedPeople(edges=list(PERSON_EDGES), ids=[g.nid("ann")])])
    expected = _reference(g, people)
    rows, capped = await _all_windows(g, people, window=100, scan_cap=len(expected) + 1)
    assert capped is False
    assert [r["_key"] for r in rows] == [r["_key"] for r in expected]


@every_start
async def test_within_narrows_as_the_access_check_does(seeded: Graph) -> None:
    g = seeded
    for within in (
        [{"apps": [g.connectors[ZENDESK]], "groups": [], "records": []}],
        [{"apps": [], "groups": [g.gid("jira")], "records": [g.rid("t4")]}],
        [{"apps": [g.connectors[ZENDESK], g.connectors[JIRA]], "groups": [], "records": []},
         {"apps": [], "groups": [g.gid("child"), g.gid("jira")], "records": []}],
        [],
    ):
        await _assert_matches(g, Pushdown(), within=within)
        await _assert_matches(g, Pushdown(record_types=["TICKET"]), within=within)


@every_start
async def test_empty_scope_reads_nothing(seeded: Graph) -> None:
    g = seeded
    assert (await g.graph.get_record_query_candidates("", connector_ids=g.connector_ids, pushdown=Pushdown())).keys == []
    assert (await g.graph.get_record_query_candidates(g.org, connector_ids=[], pushdown=Pushdown())).keys == []
    only_jira = await g.graph.get_record_query_candidates(
        g.org, connector_ids=[g.connectors[JIRA]], pushdown=Pushdown(),
    )
    assert sorted(k.id for k in only_jira.keys) == sorted(g.rid(n) for n in ("f1", "t3", "u1", "u2", "u3"))
    unknown = await g.graph.get_record_query_candidates(
        g.org, connector_ids=g.connector_ids, pushdown=Pushdown(entities=[{"type": "nonsense", "id": "x"}]),
    )
    assert unknown.keys == []


# ---------------------------------------------------------------- end to end


def _context(g: Graph) -> EntityAccessContext:
    return EntityAccessContext(
        org_id=g.org, user_key=g.nid("ann"), app_level_app_ids=frozenset(),
        record_level_app_ids=frozenset(g.connectors.values()), record_group_ids=frozenset(),
        app_names={key: c.value for c, key in g.connectors.items()},
    )


@every_start
async def test_a_member_counts_sums_and_groups_only_what_they_can_read(seeded: Graph) -> None:
    g = seeded
    readable = {g.rid(n) for n in LIVE if SPECS[n].readable}
    admitted = await g.graph.check_access(g.nid("ann"), g.org, node_ids=sorted(g.rid(n) for n in LIVE))
    assert set(admitted.node_ids) == readable

    tickets = await run_record_query(g.graph, _context(g), RecordQuery.model_validate({
        "where": [{"field": "record_type", "in": ["ticket"]}],
        "group_by": {"person_role": "assignee"}, "limit": 50,
    }), window=2, people_and_companies=True)
    assert tickets.total == 4  # t1, t3, t4, t5; t2 is not readable
    assert tickets.approximate is False
    assert {r["record_id"] for r in tickets.rows} == {g.rid(n) for n in ("t1", "t3", "t4", "t5")}
    # Bob is assignee of t2 (unreadable) and t3; Ann of t1 and t4.
    assert {(grp.label, grp.count) for grp in tickets.groups} == {
        (f"Ann ({g.email('ann')})", 2), (f"Bob ({g.email('bob')})", 1),
    }

    deals = await run_record_query(g.graph, _context(g), RecordQuery.model_validate({
        "where": [{"field": "record_type", "in": ["deal"]}, {"organization": {"ids": [g.nid("acme")]}}],
        "aggregate": {"op": "sum", "field": "amount"},
    }), people_and_companies=True)
    assert (deals.total, deals.value) == (1, 1000.0)
    assert [r["record_id"] for r in deals.rows] == [g.rid("d1")]

    linked = await run_record_query(g.graph, _context(g), RecordQuery.model_validate({
        "where": [{"person": {"role": "reporter", "ids": [g.nid("ann")]}}],
    }), people_and_companies=True)
    # Ann reports t4 as herself and t5 as her outsider node.
    assert [r["record_id"] for r in linked.rows] == [g.rid("t4"), g.rid("t5")]
    assert linked.total == 2


# ---------------------------------------------------------------- one person


async def test_person_nodes_are_every_node_of_one_email_in_the_org(seeded: Graph) -> None:
    g = seeded

    async def ids(*names: str) -> list[str]:
        return [n["id"] for n in await g.graph.get_person_nodes(g.org, [g.nid(x) for x in names])]

    ann = sorted(g.nid(n) for n in ANN_NODES)
    assert await ids("ann") == ann
    assert await ids("ann2") == ann and await ids("annx") == ann
    assert await ids("bob") == [g.nid("bob")]
    assert await ids("pete") == [g.nid("pete")]
    # Another org's node, even one with Ann's email, names no one here.
    assert await ids("annz") == [] and await ids("zed") == []
    assert await g.graph.get_person_nodes(g.org, ["no-such-node"]) == []
    one = await g.graph.get_person_nodes(g.org, [g.nid("ann")])
    assert {n["id"]: (n["name"], n["email"]) for n in one}[g.nid("annx")] == ("Ann X", g.email("annx"))
    assert len(await g.graph.get_person_nodes(g.org, [g.nid("ann")], limit=2)) == 2


async def test_a_person_condition_and_me_match_every_node_of_the_person(seeded: Graph) -> None:
    g = seeded
    for ids in ([g.nid("ann")], [g.nid("annx")], ["me"]):
        found = await run_record_query(g.graph, _context(g), RecordQuery.model_validate({
            "where": [{"person": {"ids": ids}}], "group_by": {"by_person": True},
        }), people_and_companies=True)
        # t2 is unreadable; t5 is Ann's as the outsider node, d1 as ann and ann2.
        assert {r["record_id"] for r in found.rows} == {g.rid(n) for n in ("t1", "t4", "d1", "t5")}, ids
    editor = await run_record_query(g.graph, _context(g), RecordQuery.model_validate({
        "where": [{"person": {"role": "editor", "ids": ["me"]}}],
    }), people_and_companies=True)
    assert [r["record_id"] for r in editor.rows] == [g.rid("d1")]
    by_person = await run_record_query(g.graph, _context(g), RecordQuery.model_validate({
        "where": [{"field": "record_type", "in": ["deal", "ticket"]}], "group_by": {"by_person": True},
    }), people_and_companies=True)
    ann_groups = [grp for grp in by_person.groups if grp.label.startswith("Ann")]
    assert [(grp.key, grp.label) for grp in ann_groups] == [(g.nid("ann"), f"Ann ({g.email('ann')})")]
    # t1, t4, t5 and d1 are Ann's and readable; t2 is not readable.
    assert ann_groups[0].count == 4
    # Rows say who is a member: an outsider (Pete, a Person node with an email) is named, never given the email.
    assert {grp.key: grp.label for grp in by_person.groups}[g.nid("pete")] == "Pete (not a member)"
    assert not any("@outside.test" in grp.label for grp in by_person.groups)


async def test_a_person_who_is_no_one_matches_nothing_and_leaves_the_rest_to_decide(seeded: Graph) -> None:
    g = seeded
    assert await g.graph.get_person_nodes(g.org, [NO_PERSON_ID]) == []
    tickets = {g.rid(n) for n in ("t1", "t3", "t4", "t5")}  # the readable tickets; t2 is not readable
    either = await run_record_query(g.graph, _context(g), RecordQuery.model_validate({"where": [{"any_of": [
        {"person": {"ids": [NO_PERSON_ID]}}, {"field": "record_type", "in": ["ticket"]},
    ]}], "limit": 50}), people_and_companies=True)
    assert {r["record_id"] for r in either.rows} == tickets
    neither = await run_record_query(g.graph, _context(g), RecordQuery.model_validate({"where": [
        {"field": "record_type", "in": ["ticket"]}, {"not": {"person": {"ids": [NO_PERSON_ID]}}},
    ], "limit": 50}), people_and_companies=True)
    assert {r["record_id"] for r in neither.rows} == tickets


# ---------------------------------------------------------------- outsiders


async def test_an_outsider_is_a_person_entity_as_a_member_is(seeded: Graph) -> None:
    """record_people's person nodes are reached through their records by
    every path a member is: indexing, membership, listing and the access-checked walk."""
    g = seeded
    pete = g.nid("pete")
    from app.config.constants.arangodb import CollectionNames as Names

    people = await g.graph.get_record_people(g.rid("t1"), g.org)
    assert {p["id"] for p in people} == {g.nid("ann"), pete}
    assert {p["id"]: p["email"] for p in people}[pete] == g.email("pete")

    membership = await g.graph.get_taxonomy_entity_membership([{"id": pete, "type": "person"}], g.org)
    assert sorted(membership[("person", pete)]["connectorIds"]) == sorted(
        [g.connectors[ZENDESK], g.connectors[SALESFORCE]])

    ref = {"id": pete, "type": "person", "connectorIds": g.connector_ids}
    candidates = await g.graph.get_entity_candidate_records([ref], g.org)
    # The listing matches a role whichever way it is stored, as record query does:
    # d2's INVOLVED_IN is seeded record -> person, the other way from how Slack stores it.
    assert sorted(r["_key"] for r in candidates[("person", pete)]) == sorted([g.rid("t1"), g.rid("d2")])
    permitted = await g.graph.get_permitted_entity_records(
        [ref], g.org, g.nid("ann"), app_level_connector_ids=[],
    )
    # d2 is not readable to Ann.
    assert [r["_key"] for r in permitted[("person", pete)]] == [g.rid("t1")]

    page = await g.graph.page_entity_index_source(Names.PEOPLE.value, g.org, None, 50)
    assert {(r["_key"], r["name"]) for r in page} == {(pete, "Pete"), (g.nid("annx"), "Ann X")}
    # Another org's outsider is in no page and links to nothing here.
    foreign = await g.graph.get_taxonomy_entity_membership([{"id": g.nid("xena"), "type": "person"}], g.org)
    assert foreign[("person", g.nid("xena"))]["connectorIds"] == []


@every_start
async def test_pages_follow_the_cursor_without_repeats_when_a_record_changes(seeded: Graph) -> None:
    g = seeded
    readable = [g.rid(n) for n in _reference_names(g) if SPECS[n].readable]
    seen: list[str] = []
    cursor = None
    for _ in range(10):
        page = await run_record_query(g.graph, _context(g), RecordQuery.model_validate(
            {"limit": 2, **({"cursor": cursor} if cursor else {})}), window=2)
        seen += [r["record_id"] for r in page.rows]
        if len(seen) == 2:
            # The oldest becomes the newest between pages: it moves to before the
            # cursor, and a position cursor would show the second record again.
            await _touch(g, readable[-1], 500_000)
        cursor = page.next_cursor
        if not cursor:
            break
    assert len(seen) == len(set(seen))
    assert seen == readable[:-1]


class _Loaded:
    """The provider on a loaded host: each row read costs ``step`` seconds of ``now``, so a page stops at its deadline."""

    def __init__(self, graph: IGraphDBProvider, now: list[float], step: float) -> None:
        self._graph, self._now, self._step = graph, now, step

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 - every other call goes to the provider as it is
        return getattr(self._graph, name)

    async def get_record_query_rows(self, *args: Any, **kw: Any) -> Any:  # noqa: ANN401
        self._now[0] += self._step
        return await self._graph.get_record_query_rows(*args, **kw)


@pytest.mark.parametrize("sort", ["newest", "oldest"])
async def test_a_continuation_stopped_by_its_deadline_keeps_a_cursor_to_every_readable_record(
    seeded: Graph, sort: str,
) -> None:
    # C19: page one ran whole; a later page stopped at its deadline and ended the list with no cursor, rows short.
    g = seeded
    readable = {g.rid(n) for n in _reference_names(g) if SPECS[n].readable}
    now = [0.0]
    seen: list[str] = []
    with clock.use_monotonic(lambda: now[0]):
        whole = await run_record_query(g.graph, _context(g), RecordQuery.model_validate({"limit": 50, "sort": sort}),
                                       window=1, deadline_seconds=20)
        assert {r["record_id"] for r in whole.rows} == readable and whole.next_cursor is None
        first = await run_record_query(g.graph, _context(g), RecordQuery.model_validate({"limit": 2, "sort": sort}),
                                       window=1, deadline_seconds=20)
        assert first.approximate is False
        seen += [r["record_id"] for r in first.rows]
        cursor = first.next_cursor
        for _ in range(4 * len(readable)):
            if not cursor:
                break
            # Three windows of one record fit in a deadline, far fewer than the candidates.
            page = await run_record_query(_Loaded(g.graph, now, 8.0), _context(g), RecordQuery.model_validate(
                {"limit": 2, "sort": sort, "cursor": cursor}), window=1, deadline_seconds=20)
            seen += [r["record_id"] for r in page.rows]
            if page.next_cursor:
                # A cursor names a record the access check admitted, never one it refused.
                assert paging.decode_cursor(sort, page.next_cursor)[-1] in readable
            else:
                assert not getattr(page, "page_stopped", False)
            cursor = page.next_cursor
    assert seen == [r["record_id"] for r in whole.rows]


def _reference_names(g: Graph) -> list[str]:
    return [r["_key"].removeprefix(f"{g.org}-") for r in _reference(g, Pushdown())]


async def _touch(g: Graph, record_id: str, updated: int) -> None:
    if isinstance(g.graph, Neo4jProvider):
        await g.graph.client.execute_query(
            "MATCH (r:Record {id: $id}) SET r.sourceLastModifiedTimestamp = $ts",
            parameters={"id": record_id, "ts": updated},
        )
        return
    if g.store == "postgres":
        await g.sql("UPDATE graph.nodes SET doc = doc || jsonb_build_object('sourceLastModifiedTimestamp', $3::bigint) "
                    "WHERE org_id = $1 AND coll = 'records' AND id = $2", record_id, updated)
        return
    await g.graph.http_client.execute_aql(
        f"UPDATE @key WITH {{sourceLastModifiedTimestamp: @ts}} IN {C.RECORDS.value}", {"key": record_id, "ts": updated},
    )


async def test_sort_by_a_date_field_pages_in_order_with_unknowns_last(seeded: Graph) -> None:
    g = seeded
    seen: list[str] = []
    cursor = None
    for _ in range(10):
        page = await run_record_query(g.graph, _context(g), RecordQuery.model_validate(
            {"sort": "created desc", "limit": 4, **({"cursor": cursor} if cursor else {})}))
        seen += [r["record_id"].removeprefix(f"{g.org}-") for r in page.rows]
        cursor = page.next_cursor
        if not cursor:
            break
    # t5 has no created time: last, never placed as if it were oldest or newest.
    assert seen == ["f1", "d1", "t4", "u3", "u2", "u1", "t3", "t1", "t5"]


@every_start
async def test_records_not_classified_yet_are_unknown_never_a_miss(seeded: Graph) -> None:
    g = seeded
    topic = await run_record_query(g.graph, _context(g), RecordQuery.model_validate({
        "where": [{"entity": {"type": "topic", "id": g.topic}}], "limit": 50,
    }), people_and_companies=True)
    # u2 keeps its topic edge while it is classified again; u1 has none yet.
    assert sorted(r["record_id"] for r in topic.rows) == sorted(g.rid(n) for n in ("t1", "t3", "u2"))
    assert (topic.total, topic.unknown) == (3, {"classification": 1, "classification_failed": 1})
    assert sorted(d["_key"] for d in topic.not_classified) == sorted([g.rid("u1"), g.rid("u2")])

    acme = await run_record_query(g.graph, _context(g), RecordQuery.model_validate({
        "where": [{"organization": {"ids": [g.nid("acme")]}}],
    }), people_and_companies=True)
    assert sorted(r["record_id"] for r in acme.rows) == sorted(g.rid(n) for n in ("t1", "d1"))
    assert acme.unknown == {"classification": 2, "classification_failed": 1}

    not_acme = await run_record_query(g.graph, _context(g), RecordQuery.model_validate({
        "where": [{"field": "source", "in": ["JIRA"]},
                  {"not": {"organization": {"ids": [g.nid("acme")]}}}],
    }), people_and_companies=True)
    assert sorted(r["record_id"] for r in not_acme.rows) == sorted(g.rid(n) for n in ("t3", "f1"))
    assert not_acme.unknown == {"classification": 2, "classification_failed": 1}


async def test_grouping_by_organisation_lists_unplaced_records_apart(seeded: Graph) -> None:
    g = seeded
    result = await run_record_query(g.graph, _context(g), RecordQuery.model_validate({
        "group_by": {"organization": True}, "limit": 0,
    }), people_and_companies=True)
    assert [(grp.label, grp.count) for grp in result.groups] == [("Acme", 2)]  # t1, d1
    assert [(grp.key, grp.count) for grp in result.unassigned] == [
        ("no_organization", 4), ("classification", 2), ("classification_failed", 1),
    ]
    assert sum(grp.count for grp in [*result.groups, *result.unassigned]) == result.total == 9


def _operators(plan: dict[str, Any]) -> list[dict[str, Any]]:
    return [plan, *(op for child in plan.get("children", []) for op in _operators(child))]


async def test_the_seed_of_records_not_classified_yet_reads_the_org_status_index(seeded: Graph) -> None:
    """A topic seed also reads every record of the org not classified yet;
    with classify on first use that is most of the org, so it must seek the
    (orgId, extractionStatus) index instead of scanning the org's records."""
    g = seeded
    pushed = Pushdown(entities=[{"type": "topic", "id": g.topic}])
    params = {"org_id": g.org, "connector_ids": g.connector_ids, "within": None, "completed": "COMPLETED",
              "scan_cap": 1_000}
    if isinstance(g.graph, Neo4jProvider):
        for statement in g.graph._generate_performance_indexes():
            if "extractionStatus" in statement:
                await g.graph.client.execute_query(statement)
        await g.graph.client.execute_query("CALL db.awaitIndexes(300)")
        query, built = g.graph._record_query_cypher(pushed)
        async with g.graph.client.driver.session(database=g.graph.client.database) as session:
            summary = await (await session.run(f"EXPLAIN {query}", {**built, **params})).consume()
        seeks = [op for op in _operators(summary.plan) if "IndexSeek" in op["operatorType"]]
        assert any("extractionStatus" in op["args"].get("Details", "") for op in seeks), summary.plan
    elif g.store == "postgres":
        plan = await g.graph._q(lambda tx: tx.fetch("EXPLAIN " + pg_query._UNDECIDED_SEED, g.org, 1_000), None,
                                custom_plan=True, settings=pg_query._BY_KEY)
        assert any("unclassified" in r[0] for r in plan), [r[0] for r in plan]
    else:
        client = g.graph.http_client
        session = await client._get_session()
        db = f"{client.base_url}/_db/{client.database}/_api/index"
        async with session.get(db, params={"collection": C.RECORDS.value}) as resp:
            existing = (await resp.json())["indexes"]
        for index in existing:
            # The hint names the index: one left on the same fields under another name would not serve it.
            if index.get("fields") == ["orgId", "extractionStatus"] and index["name"] != "records_org_extraction_status":
                async with session.delete(f"{db}/{index['id']}") as resp:
                    assert resp.status == 200
        assert await client.ensure_persistent_index(C.RECORDS.value, ["orgId", "extractionStatus"],
                                                    name="records_org_extraction_status")
        query, built = g.graph._record_query_aql(pushed)
        used = {k: v for k, v in {**built, **params}.items() if f"@{k}" in query}
        async with session.post(f"{client.base_url}/_db/{client.database}/_api/explain",
                                json={"query": query, "bindVars": used}) as resp:
            nodes = (await resp.json())["plan"]["nodes"]

        def flat(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [n for node in nodes for n in [node, *flat(node.get("subquery", {}).get("nodes", []))]]

        fields = [i["fields"] for n in flat(nodes) if n["type"] == "IndexNode" for i in n["indexes"]]
        assert ["orgId", "extractionStatus"] in fields, fields
    keys, _ = await _scan(g, pushed)
    assert [k.id for k in keys] == [r["_key"] for r in _reference(g, pushed)]


# ---------------------------------------------------------------- role carriers


def _carried(g: Graph) -> dict[str, frozenset[str]]:
    """Each connector's ``RECORD_TYPE:EDGE_TYPE`` pairs from the seeded person edges."""
    out: dict[str, set[str]] = {key: set() for key in g.connectors.values()}
    for record, _person, edge_type in [*RECORD_PEOPLE, *PEOPLE_TO_RECORD]:
        spec = SPECS[record]
        if spec.other_org:
            continue
        record_type = {"ticket": "TICKET", "deal": "DEAL", "file": "FILE"}[spec.kind]
        out[g.app(spec.connector)].add(f"{record_type}:{edge_type}")
    return {k: frozenset(v) for k, v in out.items()}


async def _forget_role_carriers(g: Graph, app_ids: list[str]) -> None:
    """Drops the pairs the seeding writes noted, and the backfill's state, so only the backfill can bring them back."""
    if isinstance(g.graph, Neo4jProvider):
        rows = await g.graph.client.execute_query(
            "MATCH (a:App) WHERE a.id IN $ids RETURN a.id AS id, [k IN keys(a) WHERE k STARTS WITH 'roleCarrier'] AS keys",
            parameters={"ids": app_ids})
        for row in rows:
            if row["keys"]:
                await g.graph.client.execute_query(
                    "MATCH (a:App {id: $id}) SET " + ", ".join(f"a.`{k}` = null" for k in row["keys"]),
                    parameters={"id": row["id"]})
        return
    if g.store == "postgres":
        await g.sql("UPDATE graph.nodes SET doc = doc - ARRAY(SELECT k FROM jsonb_object_keys(doc) k WHERE k LIKE 'roleCarrier%') "
                    "WHERE org_id = $1 AND coll = 'apps' AND id = ANY($2::text[])", app_ids)
        return
    await g.graph.http_client.execute_aql(
        f"FOR a IN {C.APPS.value} FILTER a._key IN @ids UPDATE a WITH {{roleCarriers: null, roleCarriersVersion: null, "
        "roleCarriersScan: null, roleCarriersAfter: null, roleCarriersClaim: null, roleCarriersClaimUntil: null} "
        f"IN {C.APPS.value} OPTIONS {{keepNull: false}}", {"ids": app_ids},
    )


async def _node_state(g: Graph, app: str, *fields: str) -> dict[str, Any]:
    """The backfill's own fields of a connector node, as stored."""
    if isinstance(g.graph, Neo4jProvider):
        rows = await g.graph.client.execute_query(
            "MATCH (a:App {id: $id}) RETURN properties(a) AS props", parameters={"id": app})
        return {f: rows[0]["props"].get(f) for f in fields}
    if g.store == "postgres":
        rows = await g.sql("SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'apps' AND id = $2", app)
        return {f: json.loads(rows[0]["doc"]).get(f) for f in fields}
    rows = await g.graph.http_client.execute_aql(f"RETURN DOCUMENT('{C.APPS.value}/{app}')", {})
    return {f: rows[0].get(f) for f in fields}


async def _set_node_state(g: Graph, app: str, **fields: Any) -> None:  # noqa: ANN401
    if isinstance(g.graph, Neo4jProvider):
        await g.graph.client.execute_query("MATCH (a:App {id: $id}) SET a += $f", parameters={"id": app, "f": fields})
        return
    if g.store == "postgres":
        await g.sql("UPDATE graph.nodes SET doc = doc || $3::jsonb WHERE org_id = $1 AND coll = 'apps' AND id = $2", app, json.dumps(fields))
        return
    await g.graph.http_client.execute_aql(
        f"UPDATE @key WITH @f IN {C.APPS.value}", {"key": app, "f": fields})


async def _pages(g: Graph, app: str, *, limit: int = 500, provider: Any = None) -> int:  # noqa: ANN401
    """Pages of the backfill until the connector is exact; None (another process holds it) fails the test."""
    pages = 0
    while True:
        done = await (provider or g.graph).backfill_role_carriers(g.org, app, limit=limit)
        assert done is not None, "the connector is held by another process"
        pages += 1
        if done:
            return pages


async def test_role_carriers_are_unknown_until_backfilled_then_exact(seeded: Graph) -> None:
    g = seeded
    apps = g.connector_ids
    assert await g.graph.get_role_carriers(g.org, apps) == dict.fromkeys(apps)
    await _forget_role_carriers(g, apps)
    for app in apps:
        # A page of one record at a time: the set is exact only once the last page is read, never after the first.
        pages = 0
        while True:
            done = await g.graph.backfill_role_carriers(g.org, app, limit=1)
            assert done is not None
            pages += 1
            if done:
                break
            assert (await g.graph.get_role_carriers(g.org, [app]))[app] is None
        assert pages > 1 or app == g.connectors[SALESFORCE], app
    stored = await g.graph.get_role_carriers(g.org, apps)
    # Every pair here was found by the backfill, which reads this org's records only.
    assert stored == _carried(g)
    assert "TICKET:ASSIGNED_TO" in stored[g.connectors[ZENDESK]]
    assert not any(p.startswith("TICKET:") for p in stored[g.connectors[SALESFORCE]])


@contextlib.asynccontextmanager
async def _closed_on_failure(g: Graph, txn: str) -> AsyncIterator[None]:
    """Rolls ``txn`` back when a write in it fails, so the cleanup does not wait on its locks."""
    try:
        yield
    except BaseException:
        with contextlib.suppress(Exception):
            await g.graph.rollback_transaction(txn)
        raise


async def _backfilled(g: Graph, app: str) -> frozenset[str]:
    await _pages(g, app)
    return (await g.graph.get_role_carriers(g.org, [app]))[app]


async def test_a_new_pair_a_replace_writes_after_the_backfill_is_noted(seeded: Graph) -> None:
    # record_people writes ticket, PR, mail and share roles through replace, not batch_create_entity_relations.
    g = seeded
    app = g.connectors[SALESFORCE]
    before = await _backfilled(g, app)
    assert "DEAL:REVIEWED_BY" not in before
    spec = Spec("deal", SALESFORCE, None, 5_000, 5_000, deal={"amount": 1, "closeDate": None,
                                                               "isWon": False, "isClosed": False})
    await g.graph.batch_upsert_records([_record(g, "d-replaced", spec)])
    await g.graph.replace_record_entity_relations(g.rid("d-replaced"), [C.USERS.value], "INFERRED", [
        {"_from": f"{C.RECORDS.value}/{g.rid('d-replaced')}", "_to": f"{C.USERS.value}/{g.nid('ann')}",
         "edgeType": "REVIEWED_BY", "origin": "INFERRED", "createdAtTimestamp": 1, "updatedAtTimestamp": 1},
    ])
    assert (await g.graph.get_role_carriers(g.org, [app]))[app] == before | {"DEAL:REVIEWED_BY"}


async def test_a_new_pair_written_in_a_transaction_is_noted_with_it(seeded: Graph) -> None:
    g = seeded
    app = g.connectors[SALESFORCE]
    before = await _backfilled(g, app)
    assert "DEAL:REVIEWED_BY" not in before

    async def write(name: str, *, commit: bool) -> None:
        txn = await g.graph.begin_transaction(
            read=[c.value for c in C], write=[c.value for c in C], explicit=True,
        )
        spec = Spec("deal", SALESFORCE, None, 5_000, 5_000, deal={"amount": 1, "closeDate": None,
                                                                   "isWon": False, "isClosed": False})
        async with _closed_on_failure(g, txn):
            await g.graph.batch_upsert_records([_record(g, name, spec)], transaction=txn)
            await g.graph.batch_create_entity_relations([
                {"_from": f"{C.RECORDS.value}/{g.rid(name)}", "_to": f"{C.USERS.value}/{g.nid('ann')}",
                 "edgeType": "REVIEWED_BY", "createdAtTimestamp": 1},
            ], transaction=txn)
        await (g.graph.commit_transaction(txn) if commit else g.graph.rollback_transaction(txn))

    await write("d-rolled-back", commit=False)
    assert (await g.graph.get_role_carriers(g.org, [app]))[app] == before
    await write("d-new", commit=True)
    assert (await g.graph.get_role_carriers(g.org, [app]))[app] == before | {"DEAL:REVIEWED_BY"}


async def test_a_new_pair_written_in_a_transaction_that_writes_only_the_record_and_edges_is_noted(seeded: Graph) -> None:
    # A caller registers what it writes (a deal is a record, its deals row and the edge between); on ArangoDB the note must not
    # need the connector's collection too.
    g = seeded
    app = g.connectors[SALESFORCE]
    before = await _backfilled(g, app)
    assert "DEAL:REVIEWED_BY" not in before
    txn = await g.graph.begin_transaction(read=[], write=[C.RECORDS.value, C.DEALS.value, C.IS_OF_TYPE.value, C.ENTITY_RELATIONS.value])
    spec = Spec("deal", SALESFORCE, None, 5_000, 5_000, deal={"amount": 1, "closeDate": None,
                                                               "isWon": False, "isClosed": False})
    async with _closed_on_failure(g, txn):
        await g.graph.batch_upsert_records([_record(g, "d-narrow", spec)], transaction=txn)
        await g.graph.batch_create_entity_relations([
            {"_from": f"{C.RECORDS.value}/{g.rid('d-narrow')}", "_to": f"{C.USERS.value}/{g.nid('ann')}",
             "edgeType": "REVIEWED_BY", "createdAtTimestamp": 1},
        ], transaction=txn)
    await g.graph.commit_transaction(txn)
    assert (await g.graph.get_role_carriers(g.org, [app]))[app] == before | {"DEAL:REVIEWED_BY"}


# ---------------------------------------------------------------- tickets and projects


def _work_context(g: Graph) -> EntityAccessContext:
    return EntityAccessContext(
        org_id=g.org, user_key=g.nid("ann"), app_level_app_ids=frozenset(),
        record_level_app_ids=frozenset({g.work_app}), record_group_ids=frozenset(),
        app_names={g.work_app: "Product Linear"},
    )


async def test_work_item_and_project_rows_carry_their_state_category_lists_and_project(seeded: Graph) -> None:
    g = seeded
    rows = await g.graph.get_record_query_rows(g.org, admitted=AdmittedIds.for_system_job(g.org, [g.rid(n) for n in WORK_SPECS]), pushdown=Pushdown())
    by_key = {r["_key"].removeprefix(f"{g.org}-"): r for r in rows}
    assert set(by_key) == set(WORK_SPECS)
    for name in ("w1", "w2", "w4"):
        assert by_key[name]["ticket"] == WORK_SPECS[name].ticket, name
        assert by_key[name]["project"] is None
    assert by_key["w1"]["ticket"]["stateCategory"] == "cancelled"
    assert by_key["w4"]["ticket"]["stateCategory"] is None
    # Synced before state categories were stored: none on the node, the status is still there.
    assert by_key["w3"]["ticket"]["stateCategory"] is None and by_key["w3"]["ticket"]["status"] == "CLOSED"
    assert by_key["p1"]["ticket"] is None and by_key["p1"]["deal"] is None
    assert by_key["p1"]["project"] == WORK_SPECS["p1"].project


@every_start
async def test_state_categories_lists_points_and_project_fields_query_alike_on_every_backend(seeded: Graph) -> None:
    g = seeded

    async def run(**query: Any) -> Any:  # noqa: ANN401
        return await run_record_query(g.graph, _work_context(g), RecordQuery.model_validate(query), window=2)

    def keys(result: Any) -> list[str]:  # noqa: ANN401
        return [r["record_id"].removeprefix(f"{g.org}-") for r in result.rows]

    done = await run(where=[{"field": "record_type", "in": ["issue"]}, {"field": "state_category", "in": ["done"]}])
    # w3 has no stored state category and takes its state category from its CLOSED status; w4's status maps to none.
    assert keys(done) == ["w3"] and done.total == 1
    assert done.no_state_category == {"Ready for triage": 1} and done.unknown == {"state_category": 1}

    by_category = await run(where=[{"field": "record_type", "in": ["issue"]}], group_by={"field": "state_category"})
    assert [(grp.key, grp.count) for grp in by_category.groups] == [("cancelled", 1), ("done", 1), ("in_progress", 1)]
    assert [(grp.label, grp.count) for grp in by_category.unassigned] == [("no state category: status 'Ready for triage'", 1)]

    release = await run(where=[{"field": "release", "in": ["2.0"]}], aggregate={"op": "sum", "field": "points"},
                        group_by={"field": "release"})
    assert keys(release) == ["w2", "w1"] and release.value == 8.0
    assert [(grp.key, grp.count) for grp in release.groups] == [("2.0", 2), ("2.1", 1)]

    sprint = await run(where=[{"field": "sprint", "in": ["s1"]}, {"field": "labels", "in": ["WEB"]},
                              {"field": "component", "in": ["payments"]}, {"field": "item_type", "in": ["feature"]},
                              {"field": "milestone", "in": ["m1"]}])
    assert keys(sprint) == ["w1"]

    projects = await run(where=[{"field": "health", "in": ["AT_RISK"]}, {"field": "progress", "to": 0.5},
                                {"field": "target_date", "from": "1970-01-03", "to": "1970-01-03"},
                                {"field": "state_category", "in": ["in_progress"]}])
    assert keys(projects) == ["p1"] and projects.rows[0]["state_category"] == "in_progress (Product Linear: Started)"
    # A ticket holds no project field, which is a miss, not unknown. w1 and w3 are misses on their state category too, so
    # only w2 (in progress) and w4 (its category is unknown) are ruled out by the missing fields alone.
    assert projects.unknown == {}
    assert projects.lacking == {"health": 2, "progress": 2, "target_date": 2}


async def test_iteration_ids_and_a_missing_value_query_alike_on_every_backend(seeded: Graph) -> None:
    """``iteration_id`` (internal) is pushed as ``iterations`` is; ``missing`` is
    decided in the engine: no property (w3, synced before ids were stored) and
    an empty list (w2, w4) both carry none."""
    g = seeded

    async def keys(*where: dict[str, Any], unknown: dict[str, int] | None = None) -> list[str]:
        result = await run_record_query(g.graph, _work_context(g), RecordQuery.model_validate(
            {"where": list(where), "limit": 50}), window=2)
        assert result.unknown == (unknown or {})
        return [r["record_id"].removeprefix(f"{g.org}-") for r in result.rows]

    rows = await g.graph.get_record_query_rows(g.org, admitted=AdmittedIds.for_system_job(g.org, [g.rid("w1"), g.rid("w3")]), pushdown=Pushdown())
    by_key = {r["_key"].removeprefix(f"{g.org}-"): r for r in rows}
    assert by_key["w1"]["ticket"]["iterationIds"] == ["cycle-s2", "cycle-s1"]
    assert by_key["w3"]["ticket"]["iterationIds"] is None
    assert by_key["w1"]["externalRecordId"] == g.rid("w1")
    # w3 stores no ids: unknown, as for every list field, never a miss. p1 is a project, for which none are kept.
    assert await keys({"field": "iteration_id", "in": ["CYCLE-S1"]}, unknown={"iteration_id": 1}) == ["w1"]
    assert await keys({"field": "iteration_id", "in": ["cycle-none"]}, unknown={"iteration_id": 1}) == []
    assert await keys({"field": "record_type", "in": ["issue"]}, {"field": "iteration_id", "missing": True}) == [
        "w4", "w3", "w2"]
    assert await keys({"field": "record_type", "in": ["issue"]},
                      {"not": {"field": "iteration_id", "missing": True}}) == ["w1"]


@every_start
async def test_a_state_category_or_release_filter_stays_exact_under_a_cap_its_misses_would_exceed(seeded: Graph) -> None:
    """Four Linear tickets, cap three: the scan prunes the misses on a stored state category
    and keeps w3 (no stored state category, done by its status) and w4 (unmapped)."""
    g = seeded

    async def run(where: list[dict[str, Any]]) -> Any:  # noqa: ANN401
        return await run_record_query(g.graph, _work_context(g), RecordQuery.model_validate(
            {"where": [{"field": "record_type", "in": ["issue"]}, *where]}), scan_cap=3, window=2)

    done = await run([{"field": "state_category", "in": ["done"]}])
    assert done.approximate is False and done.total == 1
    assert [r["record_id"] for r in done.rows] == [g.rid("w3")]
    assert done.no_state_category == {"Ready for triage": 1}

    release = await run([{"field": "release", "in": ["2.0"]}])
    assert release.approximate is False and release.total == 2

    # Negated, nothing is pruned: the cap is hit and the total says so.
    not_done = await run([{"not": {"field": "state_category", "in": ["done"]}}])
    assert not_done.approximate is True


@every_start
async def test_pull_requests_carry_a_state_category_the_scan_prunes_and_the_evaluator_reads(seeded: Graph) -> None:
    """A merged pull request stores done; one stored before state categories were is
    read from its normalised status; a state category filter's scan drops the known
    miss and keeps the one with no stored state category for the evaluator."""
    g = seeded
    app = f"{g.org}-app-code"
    base = {"org_id": g.org, "origin": OriginTypes.CONNECTOR, "connector_name": Connectors.GITHUB,
            "connector_id": app, "version": 1, "source_created_at": 1, "source_updated_at": 1,
            "indexing_status": ProgressStatus.COMPLETED.value}
    merged = PullRequestRecord(**base, id=f"{g.org}-pr-merged", external_record_id="pr-1",
                               record_name="Merged PR", record_type=RecordType.PULL_REQUEST, status="DONE")
    dropped = PullRequestRecord(**base, id=f"{g.org}-pr-dropped", external_record_id="pr-2",
                                record_name="Dropped PR", record_type=RecordType.PULL_REQUEST, status="CANCELLED")
    old = PullRequestRecord(**base, id=f"{g.org}-pr-old", external_record_id="pr-3",
                            record_name="Old PR", record_type=RecordType.PULL_REQUEST, status="DONE")
    await g.graph.batch_upsert_records([merged, dropped, old])
    if isinstance(g.graph, Neo4jProvider):
        await g.graph.client.execute_query(
            "MATCH (:Record {id: $id})-[:IS_OF_TYPE]->(p:Prs) REMOVE p.stateCategory", parameters={"id": old.id},
        )
    elif g.store == "postgres":
        await _drop_typed(g, C.PULLREQUESTS.value, old.id, "stateCategory")
    else:
        await g.graph.http_client.execute_aql(
            f"UPDATE {{_key: @id}} WITH {{stateCategory: null}} IN {C.PULLREQUESTS.value} OPTIONS {{keepNull: false}}",
            {"id": old.id},
        )
    ids = [merged.id, dropped.id, old.id]
    rows = {r["_key"]: r for r in await g.graph.get_record_query_rows(g.org, admitted=AdmittedIds.for_system_job(g.org, ids), pushdown=Pushdown())}
    def state(row: dict[str, Any]) -> dict[str, Any]:
        return {k: row["pullRequest"][k] for k in ("status", "stateCategory")}

    assert state(rows[merged.id]) == {"status": "DONE", "stateCategory": "done"}
    assert rows[dropped.id]["pullRequest"]["stateCategory"] == "cancelled"
    assert state(rows[old.id]) == {"status": "DONE", "stateCategory": None}
    assert all(rows[i]["ticket"] is None and rows[i]["project"] is None for i in ids)
    assert state_category(rows[old.id]) == "done"

    found = await g.graph.get_record_query_candidates(
        g.org, connector_ids=[app], pushdown=pushdown(RecordQuery.model_validate(
            {"where": [{"field": "state_category", "in": ["done"]}]})),
    )
    assert sorted(k.id for k in found.keys) == sorted([merged.id, old.id])


@every_start
async def test_pull_requests_carry_labels_a_milestone_and_a_resolved_date_on_every_backend(seeded: Graph) -> None:
    """``labels``, ``milestone`` and ``resolved`` read the pull request node: the row carries them, the scan prunes a
    labels miss its node proves, and the evaluator reads a GitLab merge request's milestone (never stored) as unknown.
    ``status`` is not widened: no status, a GitLab word included, matches a pull request."""
    g = seeded
    app, day = f"{g.org}-app-pulls", 86_400_000
    base = {"org_id": g.org, "origin": OriginTypes.CONNECTOR, "connector_id": app, "version": 1, "source_created_at": 1,
            "source_updated_at": 1, "indexing_status": ProgressStatus.COMPLETED.value, "record_type": RecordType.PULL_REQUEST}
    github, gitlab = {**base, "connector_name": Connectors.GITHUB_TEAMS}, {**base, "connector_name": Connectors.GITLAB}
    pulls = [
        PullRequestRecord(**github, id=f"{g.org}-pr-bug", external_record_id="gh-1", record_name="Fix", status="DONE",
                          labels=["Bug"], milestone="v2.0", closed_at=3 * day, merged_at=3 * day),
        PullRequestRecord(**github, id=f"{g.org}-pr-open", external_record_id="gh-2", record_name="Draft", status="OPEN",
                          labels=[], milestone=None),
        PullRequestRecord(**gitlab, id=f"{g.org}-mr-merged", external_record_id="gl-1", record_name="Merge", status="merged",
                          state_category=StateCategory.DONE, labels=["bug"], merged_at=2 * day),
        PullRequestRecord(**gitlab, id=f"{g.org}-mr-closed", external_record_id="gl-2", record_name="Drop", status="closed",
                          state_category=StateCategory.CANCELLED, labels=[], closed_at=4 * day),
    ]
    await g.graph.batch_upsert_records(pulls)
    ids = [p.id for p in pulls]
    rows = {r["_key"]: r for r in await g.graph.get_record_query_rows(
        g.org, admitted=AdmittedIds.for_system_job(g.org, ids), pushdown=Pushdown())}
    assert rows[f"{g.org}-pr-bug"]["pullRequest"] == {"status": "DONE", "stateCategory": "done", "labels": ["Bug"],
                                                      "milestone": "v2.0", "closedAt": 3 * day, "mergedAt": 3 * day,
                                                      "isDraft": None, "requestedTeams": None,
                                                      "reviewDecision": None, "reviewReadAt": None}
    assert rows[f"{g.org}-pr-open"]["pullRequest"]["labels"] == []
    assert rows[f"{g.org}-mr-merged"]["pullRequest"]["mergedAt"] == 2 * day
    assert rows[f"{g.org}-mr-merged"]["pullRequest"]["closedAt"] is None

    def found(*where: dict[str, Any]) -> tuple[list[str], dict[str, int]]:
        t = tally(RecordQuery.model_validate({"where": list(where)}), [rows[i] for i in ids])
        return sorted(r["_key"].removeprefix(f"{g.org}-") for r in t.matched), dict(t.unknown)

    assert found({"field": "labels", "in": ["bug"]}) == (["mr-merged", "pr-bug"], {})
    assert found({"field": "labels", "missing": True}) == (["mr-closed", "pr-open"], {})
    # GitLab keeps no milestone on a merge request: not known, never "none".
    assert found({"field": "milestone", "in": ["V2.0"]}) == (["pr-bug"], {"milestone": 2})
    assert found({"field": "milestone", "missing": True}) == (["pr-open"], {"milestone": 2})
    # Closed, else merged; an open pull request has none.
    assert found({"field": "resolved", "from": "1970-01-03", "to": "1970-01-04"}) == (["mr-merged", "pr-bug"], {})
    assert found({"field": "resolved", "missing": True}) == (["pr-open"], {})
    for status in ("DONE", "CLOSED", "closed", "OPEN"):
        assert found({"field": "status", "in": [status]}) == ([], {}), status
    assert found({"field": "state_category", "in": ["done"]}) == (["mr-merged", "pr-bug"], {})

    kept = await g.graph.get_record_query_candidates(
        g.org, connector_ids=[app], pushdown=pushdown(RecordQuery.model_validate({"where": [{"field": "labels", "in": ["BUG"]}]})),
    )
    assert sorted(k.id for k in kept.keys) == sorted([f"{g.org}-pr-bug", f"{g.org}-mr-merged"])


@every_start
async def test_pull_requests_carry_draft_and_requested_teams_on_every_backend(seeded: Graph) -> None:
    """``draft`` and ``requested_team`` read the pull request node on every store. A GitHub pull request written with
    them is judged; one stored before they were written, and a GitLab merge request (which writes neither), are
    unknown, never FALSE or "no team". The scan keeps every pull request: neither field is pushed."""
    g = seeded
    app = f"{g.org}-app-drafts"
    base = {"org_id": g.org, "origin": OriginTypes.CONNECTOR, "connector_id": app, "version": 1, "source_created_at": 1,
            "source_updated_at": 1, "indexing_status": ProgressStatus.COMPLETED.value, "record_type": RecordType.PULL_REQUEST,
            "status": "OPEN"}
    github, gitlab = {**base, "connector_name": Connectors.GITHUB_TEAMS}, {**base, "connector_name": Connectors.GITLAB}
    pulls = [
        PullRequestRecord(**github, id=f"{g.org}-pr-draft", external_record_id="gh-1", record_name="Draft",
                          is_draft=True, requested_teams=["Web Platform", "security"]),
        PullRequestRecord(**github, id=f"{g.org}-pr-ready", external_record_id="gh-2", record_name="Ready",
                          is_draft=False, requested_teams=[]),
        PullRequestRecord(**github, id=f"{g.org}-pr-older", external_record_id="gh-3", record_name="Older"),
        PullRequestRecord(**gitlab, id=f"{g.org}-mr", external_record_id="gl-1", record_name="Merge"),
    ]
    await g.graph.batch_upsert_records(pulls)
    ids = [p.id for p in pulls]
    rows = {r["_key"]: r for r in await g.graph.get_record_query_rows(
        g.org, admitted=AdmittedIds.for_system_job(g.org, ids), pushdown=Pushdown())}
    part = {k.removeprefix(f"{g.org}-"): (r["pullRequest"]["isDraft"], r["pullRequest"]["requestedTeams"])
            for k, r in rows.items()}
    assert part == {"pr-draft": (True, ["Web Platform", "security"]), "pr-ready": (False, []), "pr-older": (None, None),
                    "mr": (None, None)}

    def found(*where: dict[str, Any]) -> tuple[list[str], dict[str, int]]:
        t = tally(RecordQuery.model_validate({"where": list(where)}), [rows[i] for i in ids])
        return sorted(r["_key"].removeprefix(f"{g.org}-") for r in t.matched), dict(t.unknown)

    assert found({"field": "draft", "in": ["TRUE"]}) == (["pr-draft"], {"draft": 2})
    assert found({"field": "draft", "in": ["FALSE"]}) == (["pr-ready"], {"draft": 2})
    assert found({"field": "requested_team", "in": ["web platform"]}) == (["pr-draft"], {"requested_team": 2})
    assert found({"field": "requested_team", "missing": True}) == (["pr-ready"], {"requested_team": 2})

    query = RecordQuery.model_validate({"where": [{"field": "draft", "in": ["TRUE"]},
                                                  {"field": "requested_team", "in": ["web platform"]}]})
    kept = await g.graph.get_record_query_candidates(g.org, connector_ids=[app], pushdown=pushdown(query))
    assert sorted(k.id for k in kept.keys) == sorted(ids)


@every_start
async def test_pull_requests_carry_a_review_decision_and_the_issues_they_close_on_every_backend(seeded: Graph) -> None:
    """``review_decision`` reads the pull request node on every store: a decision read is judged, one read with none
    (``reviewReadAt`` set) is known none, and one not read is unknown. A ``CLOSES`` link from a pull request to an
    issue is a record link like any other: ``linked_to`` with that relation finds the pull request, and the scan
    prunes on it."""
    g = seeded
    app = f"{g.org}-app-reviews"
    base = {"org_id": g.org, "origin": OriginTypes.CONNECTOR, "connector_id": app, "version": 1, "source_created_at": 1,
            "source_updated_at": 1, "indexing_status": ProgressStatus.COMPLETED.value,
            "connector_name": Connectors.GITHUB_TEAMS}
    pulls = [
        PullRequestRecord(**base, id=f"{g.org}-pr-approved", external_record_id="1/pull/1", record_name="Approved",
                          record_type=RecordType.PULL_REQUEST, status="OPEN", review_decision="APPROVED",
                          review_read_at=5),
        PullRequestRecord(**base, id=f"{g.org}-pr-none", external_record_id="1/pull/2", record_name="None",
                          record_type=RecordType.PULL_REQUEST, status="OPEN", review_decision=None, review_read_at=5),
        PullRequestRecord(**base, id=f"{g.org}-pr-older", external_record_id="1/pull/3", record_name="Older",
                          record_type=RecordType.PULL_REQUEST, status="OPEN"),
    ]
    issue = TicketRecord(**base, id=f"{g.org}-issue-7", external_record_id="1/issues/7", record_name="Issue",
                         record_type=RecordType.TICKET)
    await g.graph.batch_upsert_records([*pulls, issue])
    await g.graph.batch_create_edges([
        {"from_id": pulls[0].id, "from_collection": C.RECORDS.value, "to_id": issue.id, "to_collection": C.RECORDS.value,
         "relationshipType": "CLOSES", "createdAtTimestamp": 1},
        {"from_id": pulls[1].id, "from_collection": C.RECORDS.value, "to_id": issue.id, "to_collection": C.RECORDS.value,
         "relationshipType": "RELATED", "createdAtTimestamp": 1},
    ], C.RECORD_LINKS.value)
    ids = [p.id for p in pulls]
    rows = {r["_key"]: r for r in await g.graph.get_record_query_rows(
        g.org, admitted=AdmittedIds.for_system_job(g.org, ids), pushdown=Pushdown())}
    part = {k.removeprefix(f"{g.org}-"): (r["pullRequest"]["reviewDecision"], r["pullRequest"]["reviewReadAt"])
            for k, r in rows.items()}
    assert part == {"pr-approved": ("APPROVED", 5), "pr-none": (None, 5), "pr-older": (None, None)}

    def found(*where: dict[str, Any]) -> tuple[list[str], dict[str, int]]:
        t = tally(RecordQuery.model_validate({"where": list(where)}), [rows[i] for i in ids])
        return sorted(r["_key"].removeprefix(f"{g.org}-") for r in t.matched), dict(t.unknown)

    assert found({"field": "review_decision", "in": ["APPROVED"]}) == (["pr-approved"], {"review_decision": 1})
    assert found({"field": "review_decision", "missing": True}) == (["pr-none"], {"review_decision": 1})
    assert found({"linked_to": {"ids": [issue.id], "relation": "CLOSES"}}) == (["pr-approved"], {})

    query = RecordQuery.model_validate({"where": [{"linked_to": {"ids": [issue.id], "relation": "CLOSES"}}]})
    kept = await g.graph.get_record_query_candidates(g.org, connector_ids=[app], pushdown=pushdown(query))
    assert [k.id for k in kept.keys] == [pulls[0].id]


@every_start
async def test_confluence_page_labels_are_read_only_for_a_connector_that_stores_them(
        seeded: Graph, monkeypatch: pytest.MonkeyPatch) -> None:
    """A page's labels are on its Webpage node. Every store reads them into the row, and while no connector is in
    ``PAGE_LABEL_CONNECTORS`` every answer is the one it was before: a page's labels are never carried, and the scan keeps
    every page. In the set, a page's stored labels match, ``[]`` is known none, and one with no labels stored, or stored
    with a read time older than ``PAGE_LABELS_FRESH_MS``, is unknown, which the scan keeps."""
    g = seeded
    app = f"{g.org}-app-wiki"
    base = {"org_id": g.org, "origin": OriginTypes.CONNECTOR, "connector_id": app, "connector_name": Connectors.CONFLUENCE,
            "version": 1, "source_created_at": 1, "source_updated_at": 1, "indexing_status": ProgressStatus.COMPLETED.value}
    labelled = {"p-ops": ["ops", "Release-Notes"], "p-none": [], "b-ops": ["ops"], "p-stale": ["ops"]}
    day, now = 24 * 60 * 60 * 1000, clock.now_ms()
    read_at = {name: now - (PAGE_LABELS_FRESH_MS + day if name == "p-stale" else day) for name in labelled}
    pages = [WebpageRecord(**base, id=f"{g.org}-{name}", external_record_id=name, record_name=name,
                           record_type=RecordType.CONFLUENCE_BLOGPOST if name.startswith("b-") else RecordType.CONFLUENCE_PAGE)
             for name in (*labelled, "p-unread")]
    await g.graph.batch_upsert_records(pages)
    await g.graph.batch_upsert_nodes([{"id": f"{g.org}-{name}", "orgId": g.org, "labels": labels, "labelsReadAt": read_at[name]}
                                      for name, labels in labelled.items()], C.WEBPAGES.value)
    ids = [p.id for p in pages]
    rows = {r["_key"].removeprefix(f"{g.org}-"): r for r in await g.graph.get_record_query_rows(
        g.org, admitted=AdmittedIds.for_system_job(g.org, ids), pushdown=Pushdown())}
    assert {name: (row["webpage"] or {}).get("labels") for name, row in rows.items()} == {**labelled, "p-unread": None}
    assert {name: (row["webpage"] or {}).get("labelsReadAt") for name, row in rows.items()} == {**read_at, "p-unread": None}

    def found(*where: dict[str, Any], read: dict[str, dict[str, Any]] = rows) -> tuple[list[str], dict[str, int]]:
        t = tally(RecordQuery.model_validate({"where": list(where)}), list(read.values()))
        return sorted(r["_key"].removeprefix(f"{g.org}-") for r in t.matched), dict(t.unknown)

    async def kept(*where: dict[str, Any]) -> list[str]:
        got = await g.graph.get_record_query_candidates(
            g.org, connector_ids=[app], pushdown=pushdown(RecordQuery.model_validate({"where": list(where)})))
        return sorted(k.id.removeprefix(f"{g.org}-") for k in got.keys)

    ops, missing, held = {"field": "labels", "in": ["OPS"]}, {"field": "labels", "missing": True}, {"field": "labels", "missing": False}
    unread = {name: {**row, "webpage": None} for name, row in rows.items()}
    for where in (ops, missing, held, {"field": "labels", "in": ["release-notes"]}):
        # As on a build that does not read the Webpage node.
        assert found(where) == found(where, read=unread), where
    assert found(ops)[0] == []
    assert await kept(ops) == ["b-ops", "p-none", "p-ops", "p-stale", "p-unread"]

    monkeypatch.setattr(carried_fields, "PAGE_LABEL_CONNECTORS", frozenset({Connectors.CONFLUENCE.value}))
    assert found(ops) == (["b-ops", "p-ops"], {"labels": 2})
    assert found({"field": "labels", "in": [" release-notes "]}) == (["p-ops"], {"labels": 2})
    assert found(missing) == (["p-none"], {"labels": 2})
    assert found(held) == (["b-ops", "p-ops"], {"labels": 2})
    # A fresh [] is a known miss; a page with no labels stored, or read too long ago, is the evaluator's: unknown.
    assert await kept(ops) == ["b-ops", "p-ops", "p-stale", "p-unread"]
    assert found({"not": ops}) == (["p-none"], {"labels": 2})


@every_start
async def test_a_record_with_a_ticket_and_a_pull_request_node_is_pruned_by_its_tickets_labels(seeded: Graph) -> None:
    """The evaluator reads a ticket's labels before a pull request's, so the scan does too: a record whose ticket holds the
    wanted label stays though its pull request node holds none."""
    g = seeded
    app = f"{g.org}-app-both"
    both = PullRequestRecord(org_id=g.org, origin=OriginTypes.CONNECTOR, connector_id=app, connector_name=Connectors.GITLAB,
                             version=1, source_created_at=1, source_updated_at=1, record_type=RecordType.PULL_REQUEST,
                             indexing_status=ProgressStatus.COMPLETED.value, id=f"{g.org}-both", external_record_id="both-1",
                             record_name="Both", status="merged", state_category=StateCategory.DONE, labels=[])
    await g.graph.batch_upsert_records([both])
    await g.graph.batch_upsert_nodes([{"id": both.id, "orgId": g.org, "status": "DONE", "stateCategory": "done", "labels": ["bug"]}],
                                     C.TICKETS.value)
    await g.graph.batch_create_edges([{"from_id": both.id, "from_collection": C.RECORDS.value, "to_id": both.id,
                                       "to_collection": C.TICKETS.value, "createdAtTimestamp": 1}], C.IS_OF_TYPE.value)
    (row,) = await g.graph.get_record_query_rows(g.org, admitted=AdmittedIds.for_system_job(g.org, [both.id]), pushdown=Pushdown())
    assert row["ticket"]["labels"] == ["bug"] and row["pullRequest"]["labels"] == []
    query = RecordQuery.model_validate({"where": [{"field": "labels", "in": ["BUG"]}]})
    assert [r["_key"] for r in tally(query, [row]).matched] == [both.id]
    kept = await g.graph.get_record_query_candidates(g.org, connector_ids=[app], pushdown=pushdown(query))
    assert [k.id for k in kept.keys] == [both.id]


# ---------------------------------------------------------------- walk


@dataclass
class NodeSpec:
    kind: str  # ticket | page | comment | file
    desk: bool = False
    readable: bool = True


# Tracker tickets nested under R (A3 restricted with B2 readable below it, M
# under both A1 and A3), comments and files hanging off them, an attachment and
# a ten-record chain; and a help-desk article H linking two desk tickets (one
# with a child ticket) and a tracker ticket, besides a BLOCKS link the walk
# does not follow.
NODES: dict[str, NodeSpec] = {
    "R": NodeSpec("ticket"), "A1": NodeSpec("ticket"), "A2": NodeSpec("ticket"),
    "A3": NodeSpec("ticket", readable=False), "B1": NodeSpec("ticket"), "B2": NodeSpec("ticket"),
    "M": NodeSpec("ticket"),
    "C1": NodeSpec("comment"), "C2": NodeSpec("comment"),
    "F1": NodeSpec("file"), "FX": NodeSpec("file"),
    **{f"K{i}": NodeSpec("ticket") for i in range(10)},
    "H": NodeSpec("page", desk=True),
    "L1": NodeSpec("ticket", desk=True), "L2": NodeSpec("ticket", desk=True),
    "L1a": NodeSpec("ticket", desk=True),
    "J1": NodeSpec("ticket"), "X": NodeSpec("ticket", desk=True),
}
CHILDREN = [("R", "A1"), ("R", "A2"), ("R", "A3"), ("A1", "B1"), ("A3", "B2"), ("A1", "M"), ("A3", "M"),
            ("R", "C1"), ("A1", "C2"), ("A2", "FX"), ("L1", "L1a"),
            *((f"K{i}", f"K{i + 1}") for i in range(9))]
ATTACHMENTS = [("A2", "F1")]
LINKS = [("H", "L1", "LINKED_TO"), ("H", "L2", "LINKED_TO"), ("H", "J1", "LINKED_TO"), ("H", "X", "BLOCKS"),
         ("R", "J1", "LINKED_TO")]
# The record types a walk here enters: comments and files end it.
WALKED_TYPES = frozenset({"TICKET", "WEBPAGE"})
WALKED_KINDS = frozenset({"ticket", "page"})
WALK_DEPTH = extensions.MAX_WALK_DEPTH


def _walk_apps(g: Graph) -> tuple[str, str]:
    return f"{g.org}-app-walk-tracker", f"{g.org}-app-walk-desk"


def _walk_id(g: Graph, name: str) -> str:
    return f"{g.org}-walk-{name}"


def _group_of(g: Graph, spec: NodeSpec) -> str:
    return g.gid("walk-desk" if spec.desk else "walk-tracker")


def _walk_record(g: Graph, name: str, spec: NodeSpec) -> Record:
    tracker, desk = _walk_apps(g)
    base: dict[str, Any] = {
        "id": _walk_id(g, name), "org_id": g.org, "external_record_id": _walk_id(g, name),
        "record_name": f"{name} title", "origin": OriginTypes.CONNECTOR,
        "connector_name": ZENDESK if spec.desk else JIRA, "connector_id": desk if spec.desk else tracker,
        "version": 1, "source_created_at": 1_000, "source_updated_at": 1_000 + len(name) * 10 + sum(map(ord, name)),
        "extraction_status": ProgressStatus.COMPLETED.value, "indexing_status": ProgressStatus.COMPLETED.value,
        "record_group_id": _group_of(g, spec),
    }
    if spec.kind == "ticket":
        return TicketRecord(**base, record_type=RecordType.TICKET, status="OPEN", type="TASK",
                            state_category=state_category_of("OPEN", None))
    if spec.kind == "page":
        return WebpageRecord(**base, record_type=RecordType.WEBPAGE)
    if spec.kind == "comment":
        return CommentRecord(**base, record_type=RecordType.COMMENT, author_source_id="someone")
    if name == "f1":
        return FileRecord(**base, record_type=RecordType.FILE, is_file=True, extension="pdf", size_in_bytes=2048,
                          mime_type="application/pdf")
    return FileRecord(**base, record_type=RecordType.FILE, is_file=True)


async def _seed_walk(g: Graph) -> None:
    graph = g.graph
    tracker, desk = _walk_apps(g)
    await graph.batch_upsert_nodes([
        {"id": key, "orgId": g.org, "name": c.value, "type": c.value, "appGroup": c.value, "scope": "team",
         "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
        for c, key in ((JIRA, tracker), (ZENDESK, desk))
    ], C.APPS.value)
    groups = {"walk-tracker": (JIRA, tracker, "PROJECT"), "walk-desk": (ZENDESK, desk, "KB")}
    await graph.batch_upsert_nodes([
        {"id": g.gid(name), "orgId": g.org, "groupName": name, "groupType": group_type, "connectorName": c.value,
         "connectorId": key, "externalGroupId": g.gid(name), "createdAtTimestamp": 1}
        for name, (c, key, group_type) in groups.items()
    ], C.RECORD_GROUPS.value)
    await graph.batch_upsert_records([_walk_record(g, name, spec) for name, spec in NODES.items()])

    def edge(from_id: str, from_col: str, to_id: str, to_col: str, **attrs: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"from_id": from_id, "from_collection": from_col, "to_id": to_id, "to_collection": to_col,
                "createdAtTimestamp": 1, **attrs}

    R, G = C.RECORDS.value, C.RECORD_GROUPS.value
    hierarchy = [(g.gid(name), G, key, C.APPS.value) for name, (_, key, _) in groups.items()]
    hierarchy += [(_walk_id(g, n), R, _group_of(g, s), G) for n, s in NODES.items()]
    await graph.batch_create_edges(
        [edge(p, pc, c, cc, relationshipType="PARENT_CHILD") for c, cc, p, pc in hierarchy]
        + [edge(_walk_id(g, p), R, _walk_id(g, c), R, relationshipType="PARENT_CHILD") for p, c in CHILDREN]
        + [edge(_walk_id(g, p), R, _walk_id(g, c), R, relationshipType="ATTACHMENT") for p, c in ATTACHMENTS],
        C.NODE_RELATIONS.value,
    )
    await graph.batch_create_edges([edge(c, cc, p, pc) for c, cc, p, pc in hierarchy], C.BELONGS_TO.value)
    await graph.batch_create_edges([edge(c, cc, p, pc) for c, cc, p, pc in hierarchy if cc == R],
                                   C.INHERIT_PERMISSIONS.value)
    ann = g.nid("ann")
    await graph.batch_create_edges([
        edge(ann, C.USERS.value, key, C.APPS.value, syncState="COMPLETED", lastSyncUpdate=1) for key in (tracker, desk)
    ], C.USER_APP_RELATION.value)
    await graph.batch_create_edges([
        edge(ann, C.USERS.value, _walk_id(g, n), R, type="USER", role="READER") for n, s in NODES.items() if s.readable
    ], C.PERMISSION.value)
    await graph.batch_create_edges([
        edge(_walk_id(g, a), R, _walk_id(g, b), R, relationshipType=rel) for a, b, rel in LINKS
    ], C.RECORD_LINKS.value)


def _walk_context(g: Graph) -> EntityAccessContext:
    tracker, desk = _walk_apps(g)
    return EntityAccessContext(
        org_id=g.org, user_key=g.nid("ann"), app_level_app_ids=frozenset(),
        record_level_app_ids=frozenset({tracker, desk}), record_group_ids=frozenset(),
        app_names={tracker: "Tracker", desk: "Help desk"},
    )


def _links_from(root: str) -> tuple[str, ...]:
    """The link relations a walk from ``root`` follows: an article walks its links, a ticket does not."""
    return ("LINKED_TO",) if NODES[root].kind == "page" else ()


def _expected_edges(root: str, levels: int) -> set[tuple[str, str]]:
    """Every (child, parent) edge a walk from ``root`` should return, access
    aside: its links one hop, then PARENT_CHILD into walked kinds, ``levels``
    levels down."""
    out: set[tuple[str, str]] = set()
    seen, frontier = {root}, [root]
    for level in range(levels):
        pairs = [(p, c) for p, c in CHILDREN if p in frontier]
        if level == 0:
            pairs += [(a, b) for a, b, rel in LINKS if a == root and rel in _links_from(root)]
        reached = []
        for parent, child in pairs:
            if NODES[child].kind in WALKED_KINDS:
                out.add((child, parent))
                if child not in seen:
                    seen.add(child)
                    reached.append(child)
        frontier = reached
    return out


def _expected_levels(root: str, depth: int = WALK_DEPTH) -> dict[str, int]:
    """Each record reachable from ``root`` through readable records, by its level."""
    edges = _expected_edges(root, depth + 1)
    seen, frontier, levels = {root}, [root], {}
    for level in range(1, depth + 1):
        reached = []
        for child, parent in sorted(edges):
            if parent in frontier and child not in seen and NODES[child].readable:
                seen.add(child)
                levels[child] = level
                reached.append(child)
        frontier = reached
    return levels


@pytest.mark.parametrize("root", ["R", "A1", "A3", "K0", "H", "L1", "B1"])
async def test_the_walk_equals_the_reference_on_every_backend(seeded: Graph, root: str) -> None:
    g = seeded
    await _seed_walk(g)
    pushed = Pushdown(walk={"ids": [_walk_id(g, root)], "link_relations": list(_links_from(root)), "depth": WALK_DEPTH,
                            "record_types": sorted(WALKED_TYPES)})
    found = await g.graph.get_record_query_candidates(
        g.org, connector_ids=list(_walk_apps(g)), pushdown=pushed, scan_cap=1_000, timeout_seconds=30,
    )
    prefix = f"{g.org}-walk-"
    walked = {(e.id.removeprefix(prefix), e.parent_id.removeprefix(prefix)) for e in found.walk}
    assert walked == _expected_edges(root, WALK_DEPTH + 1)
    assert found.walk_capped is False
    # Candidates are the walked records, comments and files never among them.
    assert {k.id.removeprefix(prefix) for k in found.keys} == {c for c, _ in walked}
    tracker, desk = _walk_apps(g)
    assert all(isinstance(e, WalkEdge) and e.connector_id in (tracker, desk) for e in found.walk)


# A1 lies below R, B1 below A1, and K1 below K0: each also a root of its own here.
NESTED_ROOTS = [("R", "A1"), ("A1", "R"), ("R", "A1", "B1"), ("A3", "R", "M"), ("K0", "K1", "K3")]


@pytest.mark.parametrize("roots", NESTED_ROOTS, ids="-".join)
async def test_a_walk_from_several_roots_holds_the_edges_of_each_alone_on_every_backend(
    seeded: Graph, roots: tuple[str, ...],
) -> None:
    g = seeded
    await _seed_walk(g)
    prefix = f"{g.org}-walk-"
    for depth in (1, WALK_DEPTH):
        expected = set().union(*(_expected_edges(root, depth + 1) for root in roots))
        assert {child for child, _ in expected} & set(roots), "a root lies below another"
        # Every cap from the smallest: a walk that lacks an edge says it was cut.
        for cap in (*range(1, 12), 1_000):
            pushed = Pushdown(walk={"ids": [_walk_id(g, r) for r in roots], "link_relations": [], "depth": depth,
                                    "record_types": sorted(WALKED_TYPES), "max_nodes": cap})
            found = await g.graph.get_record_query_candidates(
                g.org, connector_ids=list(_walk_apps(g)), pushdown=pushed, scan_cap=1_000, timeout_seconds=30,
            )
            walked = {(e.id.removeprefix(prefix), e.parent_id.removeprefix(prefix)) for e in found.walk}
            assert walked <= expected, (depth, cap)
            assert found.walk_capped or walked == expected, (depth, cap)
            # One level down, what two roots both reach does not make a walk that fits its cap a cut one.
            if depth == 1 and cap >= len({child for child, _ in expected} - set(roots)):
                assert found.walk_capped is False, cap
        assert found.walk_capped is False, depth


# Fewer than the 15 records below R and K0, and enough that reading each once is within the walk's other bound.
@pytest.mark.parametrize("cap", range(7, 13))
async def test_a_walk_over_its_cap_keeps_the_records_nearest_to_its_roots_on_every_backend(seeded: Graph, cap: int) -> None:
    g = seeded
    await _seed_walk(g)
    prefix = f"{g.org}-walk-"
    level = {"A1": 1, "A2": 1, "A3": 1, "B1": 2, "B2": 2, "M": 2, **{f"K{n}": n for n in range(1, WALK_DEPTH + 2)}}
    pushed = Pushdown(walk={"ids": [_walk_id(g, "R"), _walk_id(g, "K0")], "link_relations": [], "depth": WALK_DEPTH,
                            "record_types": sorted(WALKED_TYPES), "max_nodes": cap})
    found = await g.graph.get_record_query_candidates(
        g.org, connector_ids=list(_walk_apps(g)), pushdown=pushed, scan_cap=1_000, timeout_seconds=30,
    )
    kept = {e.id.removeprefix(prefix) for e in found.walk}
    assert found.walk_capped and sorted(level[name] for name in kept) == sorted(level.values())[:cap]


class _Reachable:
    """A test condition: the records a walk from a record reaches, an article's links included."""

    name = "reachable_from"
    description = ""

    def __init__(self) -> None:
        from pydantic import BaseModel

        class Value(BaseModel):
            id: str

        self.model = Value

    async def resolve(self, value: Any, ctx: extensions.ResolveContext) -> extensions.Resolution:  # noqa: ANN401
        rows = await ctx.read_rows([value.id])
        if not rows:
            return extensions.Resolution()
        links = ("LINKED_TO",) if rows[0]["recordType"] == "WEBPAGE" else ()
        return extensions.Resolution(walk=extensions.Walk((value.id,), WALKED_TYPES, WALK_DEPTH, links))

    def record_ids(self, value: Any) -> list[str]:  # noqa: ANN401
        return [value.id]

    def with_record_ids(self, value: Any, ids: list[str]) -> Any:  # noqa: ANN401
        return value

    def summary(self, value: Any, resolution: Any, walk: Any) -> str | None:  # noqa: ANN401
        return None


@pytest.fixture
def reachable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edition_config, "record_query_extensions", ("test:REACHABLE",), raising=False)
    monkeypatch.setattr(extensions, "_load", lambda path: extensions.RecordQueryExtension(conditions=(_Reachable(),)))
    extensions.registry.cache_clear()
    yield
    extensions.registry.cache_clear()


@pytest.mark.usefixtures("reachable")
@pytest.mark.parametrize("root", ["R", "A1", "K0", "H", "L1"])
async def test_a_walk_counts_what_the_reference_counts_through_readable_records(seeded: Graph, root: str) -> None:
    g = seeded
    await _seed_walk(g)
    readable = {_walk_id(g, n) for n, s in NODES.items() if s.readable}
    admitted = await g.graph.check_access(g.nid("ann"), g.org, node_ids=sorted(_walk_id(g, n) for n in NODES))
    assert set(admitted.node_ids) == readable
    result = await run_record_query(g.graph, _walk_context(g), RecordQuery.model_validate(
        {"where": [{"reachable_from": {"id": _walk_id(g, root)}}], "limit": 50}), window=3)
    expected = _expected_levels(root)
    assert {r["record_id"].removeprefix(f"{g.org}-walk-") for r in result.rows} == set(expected)
    assert result.total == len(expected) and result.approximate is False


@pytest.mark.usefixtures("reachable")
async def test_a_root_the_user_cannot_open_counts_nothing_on_every_backend(seeded: Graph) -> None:
    g = seeded
    await _seed_walk(g)
    result = await run_record_query(g.graph, _walk_context(g), RecordQuery.model_validate(
        {"where": [{"reachable_from": {"id": _walk_id(g, "A3")}}]}))
    assert result.total == 0 and not result.rows


# ---------------------------------------------------------------- inside


# A shared drive (DRIVE_TREE: name -> (parent, kind, readable)): folder D holds
# a file, a sub-folder two deep, a folder ann cannot open with a file she can,
# a page with a comment and a sub-page, and a ticket with a file of its own.
# Folder H, which she cannot open, holds a file she can.
DRIVE_TREE: dict[str, tuple[str | None, str, bool]] = {
    "D": (None, "folder", True), "Da": ("D", "file", True),
    "Dsub": ("D", "folder", True), "Dsub-b": ("Dsub", "file", True),
    "Dsub-deep": ("Dsub", "folder", True), "Dsub-deep-c": ("Dsub-deep", "file", True),
    "Dhidden": ("D", "folder", False), "Dhidden-h": ("Dhidden", "file", True),
    "Dpage": ("D", "page", True), "Dpage-comment": ("Dpage", "comment", True), "Dpage-child": ("Dpage", "page", True),
    "Dticket": ("D", "ticket", True), "Dticket-t": ("Dticket", "file", True),
    "H": (None, "folder", False), "Hx": ("H", "file", True),
}


def _drive_app(g: Graph) -> str:
    return f"{g.org}-app-inside-drive"


def _drive_id(g: Graph, name: str) -> str:
    return f"{g.org}-inside-{name}"


def _drive_record(g: Graph, name: str, kind: str) -> Record:
    base: dict[str, Any] = {
        "id": _drive_id(g, name), "org_id": g.org, "external_record_id": _drive_id(g, name),
        "record_name": f"{name} title", "origin": OriginTypes.CONNECTOR, "connector_name": Connectors.GOOGLE_DRIVE,
        "connector_id": _drive_app(g), "version": 1, "source_created_at": 1_000,
        "source_updated_at": 2_000 + sum(map(ord, name)),
        "extraction_status": ProgressStatus.COMPLETED.value, "indexing_status": ProgressStatus.COMPLETED.value,
        "record_group_id": g.gid("inside-drive"),
    }
    if kind == "page":
        return WebpageRecord(**base, record_type=RecordType.WEBPAGE)
    if kind == "comment":
        return CommentRecord(**base, record_type=RecordType.COMMENT, author_source_id="someone")
    if kind == "ticket":
        return TicketRecord(**base, record_type=RecordType.TICKET, status="OPEN", type="TASK",
                            state_category=state_category_of("OPEN", None))
    if kind == "mail":
        return MailRecord(**base, record_type=RecordType.MAIL, subject=f"{name} subject")
    return FileRecord(**base, record_type=RecordType.FILE, is_file=kind == "file")


async def _seed_drive(g: Graph) -> None:
    graph, app, group = g.graph, _drive_app(g), g.gid("inside-drive")
    await graph.batch_upsert_nodes([
        {"id": app, "orgId": g.org, "name": "DRIVE", "type": Connectors.GOOGLE_DRIVE.value, "appGroup": "Google",
         "scope": "team", "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1},
    ], C.APPS.value)
    await graph.batch_upsert_nodes([
        {"id": group, "orgId": g.org, "groupName": "inside-drive", "groupType": "DRIVE",
         "connectorName": Connectors.GOOGLE_DRIVE.value, "connectorId": app, "externalGroupId": group,
         "createdAtTimestamp": 1},
    ], C.RECORD_GROUPS.value)
    await graph.batch_upsert_records([_drive_record(g, n, kind) for n, (_, kind, _) in DRIVE_TREE.items()])

    def edge(from_id: str, from_col: str, to_id: str, to_col: str, **attrs: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"from_id": from_id, "from_collection": from_col, "to_id": to_id, "to_collection": to_col,
                "createdAtTimestamp": 1, **attrs}

    R, G = C.RECORDS.value, C.RECORD_GROUPS.value
    belongs = [(group, G, app, C.APPS.value)] + [(_drive_id(g, n), R, group, G) for n in DRIVE_TREE]
    await graph.batch_create_edges(
        [edge(p, pc, c, cc, relationshipType="PARENT_CHILD") for c, cc, p, pc in belongs]
        + [edge(_drive_id(g, parent), R, _drive_id(g, n), R, relationshipType="PARENT_CHILD")
           for n, (parent, _, _) in DRIVE_TREE.items() if parent],
        C.NODE_RELATIONS.value,
    )
    await graph.batch_create_edges([edge(c, cc, p, pc) for c, cc, p, pc in belongs], C.BELONGS_TO.value)
    await graph.batch_create_edges([edge(c, cc, p, pc) for c, cc, p, pc in belongs if cc == R],
                                   C.INHERIT_PERMISSIONS.value)
    ann = g.nid("ann")
    await graph.batch_create_edges([
        edge(ann, C.USERS.value, app, C.APPS.value, syncState="COMPLETED", lastSyncUpdate=1),
    ], C.USER_APP_RELATION.value)
    await graph.batch_create_edges([
        edge(ann, C.USERS.value, _drive_id(g, n), R, type="USER", role="READER")
        for n, (_, _, readable) in DRIVE_TREE.items() if readable
    ], C.PERMISSION.value)


def _drive_context(g: Graph) -> EntityAccessContext:
    return EntityAccessContext(
        org_id=g.org, user_key=g.nid("ann"), app_level_app_ids=frozenset(),
        record_level_app_ids=frozenset({_drive_app(g)}), record_group_ids=frozenset(),
        app_names={_drive_app(g): "Drive"},
    )


@pytest.fixture
def default_extensions() -> None:
    extensions.registry.cache_clear()
    yield
    extensions.registry.cache_clear()


async def _inside(g: Graph, root: str, *more: dict[str, Any], **value: Any) -> Any:  # noqa: ANN401
    query = RecordQuery.model_validate({"where": [{"inside": {"id": _drive_id(g, root), **value}}, *more], "limit": 50})
    result = await run_record_query(g.graph, _drive_context(g), query, window=4)
    return {r["record_id"].removeprefix(f"{g.org}-inside-") for r in result.rows}, result


async def test_the_inside_walk_enters_content_only_on_every_backend(seeded: Graph) -> None:
    from app.modules.retrieval.record_query.inside import CONTENT_RECORD_TYPES

    g = seeded
    await _seed_drive(g)
    pushed = Pushdown(walk={"ids": [_drive_id(g, "D")], "link_relations": [], "depth": WALK_DEPTH,
                            "record_types": sorted(CONTENT_RECORD_TYPES)})
    found = await g.graph.get_record_query_candidates(
        g.org, connector_ids=[_drive_app(g)], pushdown=pushed, scan_cap=1_000, timeout_seconds=30,
    )
    prefix = f"{g.org}-inside-"
    walked = {(e.id.removeprefix(prefix), e.parent_id.removeprefix(prefix)) for e in found.walk}
    # Access aside: every folder, file and page below D, never the comment, the ticket or the file below it.
    assert walked == {(n, parent) for n, (parent, kind, _) in DRIVE_TREE.items()
                      if parent and parent.startswith("D") and kind in ("folder", "file", "page")
                      and not n.startswith("Dticket")}
    assert found.walk_capped is False


@pytest.mark.usefixtures("default_extensions")
async def test_inside_counts_what_ann_can_open_through_folders_she_can_open(seeded: Graph) -> None:
    g = seeded
    await _seed_drive(g)
    ids, result = await _inside(g, "D")
    assert ids == {"Da", "Dsub", "Dsub-b", "Dsub-deep", "Dsub-deep-c", "Dpage", "Dpage-child"}
    assert result.total == 7 and result.approximate is False
    assert result.notes[0].startswith("Inside D title: 7 records found, 3 levels down")


@pytest.mark.usefixtures("default_extensions")
async def test_inside_honours_depth_and_other_conditions_on_every_backend(seeded: Graph) -> None:
    g = seeded
    await _seed_drive(g)
    ids, result = await _inside(g, "D", depth=1)
    assert ids == {"Da", "Dsub", "Dpage"} and "more than 1 level down is not counted" in result.notes[0]
    pages, _ = await _inside(g, "D", {"field": "record_type", "in": ["WEBPAGE"]})
    assert pages == {"Dpage", "Dpage-child"}


@pytest.mark.usefixtures("default_extensions")
async def test_inside_a_folder_ann_cannot_open_counts_nothing_on_every_backend(seeded: Graph) -> None:
    g = seeded
    await _seed_drive(g)
    admitted = await g.graph.check_access(g.nid("ann"), g.org, node_ids=[_drive_id(g, "Hx"), _drive_id(g, "H")])
    assert set(admitted.node_ids) == {_drive_id(g, "Hx")}
    for root in ("H", "Dhidden"):
        ids, result = await _inside(g, root)
        assert (ids, result.total, result.notes) == (set(), 0, [])


@pytest.mark.usefixtures("default_extensions")
async def test_files_in_a_folder_leave_its_subfolders_out_with_is_folder_on_every_backend(seeded: Graph) -> None:
    g = seeded
    await _seed_drive(g)
    # Da as Drive stores a file whose size it was not told: 0 on the record and on the file node.
    da = _drive_record(g, "Da", "file")
    da.size_in_bytes = 0
    await g.graph.batch_upsert_records([da])
    files = {"field": "is_folder", "in": ["FALSE"]}
    typed = {"field": "record_type", "in": ["FILE"]}
    direct, result = await _inside(g, "D", typed, depth=1)
    assert direct == {"Da", "Dsub"}, "record type alone counts the subfolder as a file"
    direct, result = await _inside(g, "D", typed, files, depth=1)
    assert (direct, result.total, dict(result.unknown)) == ({"Da"}, 1, {})
    sized, _ = await _inside(g, "D", typed, {"field": "size_bytes", "missing": False}, depth=1)
    assert sized == set(), "the size workaround drops the file stored with size 0"
    deep, _ = await _inside(g, "D", files)
    assert deep == {"Da", "Dsub-b", "Dsub-deep-c"}
    folders, _ = await _inside(g, "D", {"field": "is_folder", "in": ["TRUE"]})
    assert folders == {"Dsub", "Dsub-deep"}
    # Negated, the pages inside (not FILE records) do not carry the field, so they are kept.
    not_folders, _ = await _inside(g, "D", {"not": {"field": "is_folder", "in": ["TRUE"]}})
    assert not_folders == {"Da", "Dsub-b", "Dsub-deep-c", "Dpage", "Dpage-child"}
    query = RecordQuery.model_validate({"where": [{"inside": {"id": _drive_id(g, "D")}}], "group_by": {"field": "is_folder"}})
    grouped = await run_record_query(g.graph, _drive_context(g), query, window=4)
    assert sorted((grp.label, grp.count) for grp in grouped.groups) == [("FALSE", 3), ("TRUE", 2)]


# A page in the same drive (PAGE_TREE: name -> (carrier, relations, kind, readable)): two attachments, one of
# them written under both containment relations, an attachment ann cannot open, and a sub-page with an
# attachment of its own.
PAGE_TREE: dict[str, tuple[str | None, tuple[str, ...], str, bool]] = {
    "P": (None, (), "page", True),
    "Pa1": ("P", ("ATTACHMENT", "PARENT_CHILD"), "file", True),
    "Pa2": ("P", ("ATTACHMENT",), "file", True),
    "Ph": ("P", ("ATTACHMENT",), "file", False),
    "Pc": ("P", ("PARENT_CHILD",), "page", True),
    "Pca": ("Pc", ("ATTACHMENT",), "file", True),
}


async def _seed_page_tree(g: Graph) -> None:
    await _seed_contained(g, {n: (kind, readable) for n, (_, _, kind, readable) in PAGE_TREE.items()},
                          [(carrier, n, rel) for n, (carrier, rels, _, _) in PAGE_TREE.items() if carrier
                           for rel in rels])


async def _seed_contained(g: Graph, records: dict[str, tuple[str, bool]],
                          contains: list[tuple[str, str, str]]) -> None:
    """The drive, then ``records`` (name -> (kind, readable)) in its group and the (carrier, record, relation)
    edges ``contains``."""
    await _seed_drive(g)
    graph, group = g.graph, g.gid("inside-drive")
    await graph.batch_upsert_records([_drive_record(g, n, kind) for n, (kind, _) in records.items()])
    R, G = C.RECORDS.value, C.RECORD_GROUPS.value

    def edge(from_id: str, from_col: str, to_id: str, to_col: str, **attrs: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"from_id": from_id, "from_collection": from_col, "to_id": to_id, "to_collection": to_col,
                "createdAtTimestamp": 1, **attrs}

    belongs = [(_drive_id(g, n), R, group, G) for n in records]
    await graph.batch_create_edges(
        [edge(p, pc, c, cc, relationshipType="PARENT_CHILD") for c, cc, p, pc in belongs], C.NODE_RELATIONS.value,
    )
    # This writer keys an edge on its relation too, so a record under both relations keeps two edges; Neo4j's
    # batch_create_edges would fold them into one by their ends.
    await graph.batch_upsert_node_relations(
        [edge(_drive_id(g, carrier), R, _drive_id(g, n), R, relationshipType=rel) for carrier, n, rel in contains],
    )
    await graph.batch_create_edges([edge(c, cc, p, pc) for c, cc, p, pc in belongs], C.BELONGS_TO.value)
    await graph.batch_create_edges([edge(c, cc, p, pc) for c, cc, p, pc in belongs], C.INHERIT_PERMISSIONS.value)
    await graph.batch_create_edges([
        edge(g.nid("ann"), C.USERS.value, _drive_id(g, n), R, type="USER", role="READER")
        for n, (_, readable) in records.items() if readable
    ], C.PERMISSION.value)


@pytest.mark.usefixtures("default_extensions")
async def test_inside_a_page_counts_its_attachments_and_sub_pages_once_on_every_backend(seeded: Graph) -> None:
    g = seeded
    await _seed_page_tree(g)
    ids, result = await _inside(g, "P", depth=1)
    # Two attachments (one under both relations, counted once) and the sub-page; ann cannot open Ph.
    assert (ids, result.total, result.approximate) == ({"Pa1", "Pa2", "Pc"}, 3, False)
    deep, result = await _inside(g, "P")
    # An attachment of the sub-page is one level below it.
    assert (deep, result.total) == ({"Pa1", "Pa2", "Pc", "Pca"}, 4)
    assert result.notes[0].startswith("Inside P title: 4 records found, 2 levels down")
    files, result = await _inside(g, "P", {"field": "record_type", "in": ["FILE"]})
    assert (files, result.total) == ({"Pa1", "Pa2", "Pca"}, 3)


async def test_the_walk_reaches_attachments_and_the_engine_drops_what_ann_cannot_open_on_every_backend(
    seeded: Graph,
) -> None:
    from app.modules.retrieval.record_query.inside import CONTENT_RECORD_TYPES

    g = seeded
    await _seed_page_tree(g)
    pushed = Pushdown(walk={"ids": [_drive_id(g, "P")], "link_relations": [], "depth": WALK_DEPTH,
                            "record_types": sorted(CONTENT_RECORD_TYPES)})
    found = await g.graph.get_record_query_candidates(
        g.org, connector_ids=[_drive_app(g)], pushdown=pushed, scan_cap=1_000, timeout_seconds=30,
    )
    prefix = f"{g.org}-inside-"
    walked = sorted((e.id.removeprefix(prefix), e.parent_id.removeprefix(prefix)) for e in found.walk)
    # Access aside the walk holds every contained record, the one ann cannot open too: the engine prunes it.
    # Pa1 sits under P over both relations and is one edge.
    assert walked == sorted([("Pa1", "P"), ("Pa2", "P"), ("Ph", "P"), ("Pc", "P"), ("Pca", "Pc")])


async def test_a_walk_that_pushes_the_attachment_relation_alone_skips_children_on_every_backend(seeded: Graph) -> None:
    from app.modules.retrieval.record_query.inside import CONTENT_RECORD_TYPES

    g = seeded
    await _seed_page_tree(g)
    pushed = Pushdown(walk={"ids": [_drive_id(g, "P")], "link_relations": [], "depth": WALK_DEPTH,
                            "record_types": sorted(CONTENT_RECORD_TYPES), "containment": ["ATTACHMENT"]})
    found = await g.graph.get_record_query_candidates(
        g.org, connector_ids=[_drive_app(g)], pushdown=pushed, scan_cap=1_000, timeout_seconds=30,
    )
    prefix = f"{g.org}-inside-"
    walked = sorted((e.id.removeprefix(prefix), e.parent_id.removeprefix(prefix)) for e in found.walk)
    # The child page Pc, and the file attached below it, are reached only over PARENT_CHILD.
    held = await _relations_between(g, "P", "Pa1")
    assert held == _both(g)
    assert walked == sorted([("Pa2", "P"), ("Ph", "P"), *([("Pa1", "P")] if "ATTACHMENT" in held else [])])


async def _walk_rows(g: Graph, root: str) -> list[tuple[str, str]]:
    """The store's own walk statement from ``root``, one level, as the (child, parent) rows it returns."""
    from app.modules.retrieval.record_query.inside import CONTENT_RECORD_TYPES
    from app.services.graph_db.common.containment import containment_param

    prefix = f"{g.org}-inside-"
    params = {"org_id": g.org, "record_types": sorted(CONTENT_RECORD_TYPES), "containment": containment_param(),
              "links": [], "limit": 100}
    if isinstance(g.graph, Neo4jProvider):
        rows = await g.graph.client.execute_query(Neo4jProvider._WALK_LEVEL,
                                                  parameters={**params, "frontier": [_drive_id(g, root)]})
        return sorted((r["id"].removeprefix(prefix), r["parent"].removeprefix(prefix)) for r in rows)
    if g.store == "postgres":
        spec = {"ids": [_drive_id(g, root)], "record_types": params["record_types"], "link_relations": [], "depth": 1}
        sql, args = pg_query._walk_level(spec, spec["ids"], params["limit"], first=True)
        rows = await g.sql(sql, *args)
        return sorted((r["id"].removeprefix(prefix), r["parent"].removeprefix(prefix)) for r in rows)
    rows = await g.graph.execute_query(g.graph._walk_query("any"), bind_vars={
        **params, "roots": [_drive_id(g, root)], "levels": 1, "root_children": True, "visits": 100, "parents_read": 21})
    return sorted((r["id"].removeprefix(prefix), p.removeprefix(prefix)) for r in rows for p in r["parents"])


async def _relations_between(g: Graph, carrier: str, record: str) -> list[str]:
    a, b = _drive_id(g, carrier), _drive_id(g, record)
    if isinstance(g.graph, Neo4jProvider):
        rows = await g.graph.client.execute_query(
            "MATCH (:Record {id: $a})-[r:NODE_RELATION]->(:Record {id: $b}) RETURN r.relationshipType AS t",
            parameters={"a": a, "b": b})
    elif g.store == "postgres":
        rows = await g.sql("SELECT doc->>'relationshipType' AS t FROM graph.edges WHERE org_id = $1 AND coll = 'nodeRelations' "
                           "AND from_coll = 'records' AND from_id = $2 AND to_coll = 'records' AND to_id = $3", a, b)
    else:
        rows = await g.graph.execute_query(
            f"FOR e IN {C.NODE_RELATIONS.value} FILTER e._from == @a AND e._to == @b RETURN {{t: e.relationshipType}}",
            bind_vars={"a": f"{C.RECORDS.value}/{a}", "b": f"{C.RECORDS.value}/{b}"})
    return sorted(r["t"] for r in rows)


def _both(g: Graph) -> list[str]:
    """What a pair written under both containment relations holds: PostgreSQL keeps one hierarchy edge a pair, the last one written."""
    return ["PARENT_CHILD"] if g.store == "postgres" else ["ATTACHMENT", "PARENT_CHILD"]


async def test_a_record_under_both_relations_is_one_walk_row_on_every_backend(seeded: Graph) -> None:
    g = seeded
    await _seed_page_tree(g)
    assert await _relations_between(g, "P", "Pa1") == _both(g)
    # Neo4j's and PostgreSQL's level read and ArangoDB's parents read each return Pa1 once, not once per relation.
    assert await _walk_rows(g, "P") == sorted([("Pa1", "P"), ("Pa2", "P"), ("Ph", "P"), ("Pc", "P")])


def _held_alone(below: dict[str, set[str]], roots: tuple[str, ...], levels: int) -> dict[str, int]:
    """The reference: what each of ``roots`` alone contains, ``levels`` down, together, each record at its lowest level."""
    out: dict[str, int] = {}
    for root in roots:
        seen, frontier = {root}, {root}
        for level in range(1, levels + 1):
            frontier = set().union(*(below[r] for r in frontier)) - seen
            seen |= frontier
            out |= {r: min(level, out.get(r, level)) for r in frontier}
    return out


async def _walk_of(g: Graph, roots: tuple[str, ...], depth: int, cap: int) -> tuple[set[tuple[str, str]], bool]:
    from app.modules.retrieval.record_query.inside import CONTENT_RECORD_TYPES

    pushed = Pushdown(walk={"ids": [_drive_id(g, r) for r in roots], "link_relations": [], "depth": depth,
                            "record_types": sorted(CONTENT_RECORD_TYPES), "max_nodes": cap})
    found = await g.graph.get_record_query_candidates(
        g.org, connector_ids=[_drive_app(g)], pushdown=pushed, scan_cap=1_000, timeout_seconds=30,
    )
    prefix = f"{g.org}-inside-"
    return {(e.id.removeprefix(prefix), e.parent_id.removeprefix(prefix)) for e in found.walk}, found.walk_capped


@pytest.mark.parametrize("seed", range(6))
async def test_a_walk_from_several_roots_over_both_relations_is_whole_or_says_it_was_cut_on_every_backend(
    seeded: Graph, seed: int,
) -> None:
    """Generated trees (even seeds) and graphs with several parents and cycles (odd): each record a child, an attachment
    or both. A record met twice, by two roots or over two relations, never costs another one its place unsaid."""
    g, rng = seeded, random.Random(seed)
    names = [f"G{i}" for i in range(12)]
    pairs = {(names[rng.randrange(max(0, i - 4), i)], name) for i, name in enumerate(names) if i}
    if seed % 2:
        pairs |= {tuple(rng.sample(names, 2)) for _ in range(6)}
    contains = [(p, c, rel) for p, c in sorted(pairs)
                for rel in rng.choice([("PARENT_CHILD",), ("ATTACHMENT",), ("PARENT_CHILD", "ATTACHMENT")])]
    below = {n: {c for p, c in pairs if p == n} for n in names}
    await _seed_contained(g, dict.fromkeys(names, ("page", True)), contains)
    for size in (2, 4):
        roots = tuple(rng.sample(names, size))
        for depth in (1, 3):
            want = _held_alone(below, roots, depth)
            holds = len(_held_alone(below, roots, depth + 1).keys() - set(roots))
            for cap in {1, 2, 4, 7, max(size, holds), 100}:
                walked, capped = await _walk_of(g, roots, depth, cap)
                got = prune_walk(roots, [WalkEdge(c, p, "") for c, p in walked], frozenset(names), depth).levels
                why = (roots, depth, cap, contains)
                assert all(c in below[p] for c, p in walked) and len({c for c, _ in walked} - set(roots)) <= cap, why
                assert got.keys() <= want.keys() and (capped or got == want), why
                # A cap that just holds a tree one level down is not called cut for the records met twice.
                assert not capped or cap < holds or (cap < 100 and (seed % 2 or depth > 1)), why


@pytest.mark.usefixtures("default_extensions")
async def test_named_pages_count_their_attachments_as_each_does_alone_and_archived_ones_never_on_every_backend(
    seeded: Graph,
) -> None:
    from app.modules.retrieval.record_query import policy

    g = seeded
    await _seed_page_tree(g)
    R = C.RECORDS.value
    link = {"from_collection": R, "to_collection": R, "createdAtTimestamp": 1, "relationshipType": "LINKED_TO"}
    await g.graph.batch_create_edges([{**link, "from_id": _drive_id(g, "Pca"), "to_id": _drive_id(g, n)}
                                      for n in ("Pa1", "Pa2", "Ph")], C.RECORD_LINKS.value)
    archived = [_drive_id(g, n) for n in ("Pc", "Pa1")]
    assert len(await g.graph.update_nodes_if(
        R, {i: {"contentState": "archived"} for i in archived}, [Cond("recordName", NOT_NULL)])) == 2

    async def below(*parents: str, **query: Any) -> Any:  # noqa: ANN401
        return await _inside_where(g, [{"field": "parent", "in": [_drive_id(g, p) for p in parents]}], query=query)

    counted = {"describe": ["content_state"]}
    # Ph is closed to ann: as a parent it names nothing, and below P it is not counted.
    for parents, want in ((("P",), {"Pa1", "Pa2", "Pc"}), (("Pc",), {"Pca"}),
                          (("Pc", "Ph", "P"), {"Pa1", "Pa2", "Pc", "Pca"})):
        every, result = await below(*parents, **counted)
        assert (every, result.total, result.approximate) == (want, len(want), False), parents
        shown, result = await below(*parents)
        left_out = want & {"Pc", "Pa1"}
        # Pc is archived: it is not counted, and what it holds still is.
        assert (shown, result.total, result.archived_not_counted) == (want - left_out, len(want - left_out), len(left_out))

    # Each pointer counts what the question it gives answers with: Pa2 alone, and with content_state named the others too.
    for query, sub_items, linked in (({}, 1, 1), (counted, 3, 2)):
        ids, result = await _inside_where(g, [{"linked_to": {"ids": [_drive_id(g, "P")]}}], query=query)
        assert ids == set()
        assert policy.LINKED_ZERO_GUARD.format(record_id=_drive_id(g, "P"), n=sub_items) in result.notes
        _, result = await _inside_where(g, [{"inside": {"id": _drive_id(g, "Pca")}}], query=query)
        assert policy.INSIDE_ZERO_GUARD.format(record_id=_drive_id(g, "Pca"), n=linked) in result.notes
        ids, _ = await _inside_where(g, [{"linked_to": {"ids": [_drive_id(g, "Pca")]}}], query=query)
        assert len(ids) == linked


@pytest.mark.parametrize("others", [WALK_PARENTS_PER_RECORD - 1, WALK_PARENTS_PER_RECORD])
async def test_a_record_with_more_parents_than_a_store_reads_is_found_or_the_walk_says_it_was_cut_on_every_backend(
    seeded: Graph, others: int,
) -> None:
    """Each parent over both relations, which is one parent. Neo4j and PostgreSQL walk down and read no parents."""
    g = seeded
    outside = [f"N{i}" for i in range(others)]
    root = "Z"
    await _seed_contained(g, dict.fromkeys([*outside, root, "X"], ("page", True)),
                          [(p, "X", relation) for p in (*outside, root) for relation in ("PARENT_CHILD", "ATTACHMENT")])
    walked, capped = await _walk_of(g, (root,), 1, 100)
    assert capped is (others == WALK_PARENTS_PER_RECORD and g.store == "arango")
    assert walked == {("X", root)} or (capped and not walked)


# Every file under its carrier over both relations, and Qd under Q and under Qc: a diamond.
DIAMOND = {"Q": "page", "Qc": "page", "Qf1": "file", "Qf2": "file", "Qd": "file"}
DIAMOND_EDGES = [("Q", "Qc", "PARENT_CHILD"),
                 *((carrier, f, rel) for carrier, f in (("Q", "Qf1"), ("Q", "Qf2"), ("Q", "Qd"), ("Qc", "Qd"))
                   for rel in ("PARENT_CHILD", "ATTACHMENT"))]


async def test_a_tree_under_both_relations_with_a_diamond_is_not_capped_on_every_backend(seeded: Graph) -> None:
    from app.modules.retrieval.record_query.inside import CONTENT_RECORD_TYPES

    g = seeded
    await _seed_contained(g, {n: (kind, True) for n, kind in DIAMOND.items()}, DIAMOND_EDGES)
    assert await _relations_between(g, "Qc", "Qd") == (["ATTACHMENT"] if g.store == "postgres" else ["ATTACHMENT", "PARENT_CHILD"])
    # Four records below Q, so a bound of four holds them all, Qd's two parents included.
    pushed = Pushdown(walk={"ids": [_drive_id(g, "Q")], "link_relations": [], "depth": WALK_DEPTH, "max_nodes": 4,
                            "record_types": sorted(CONTENT_RECORD_TYPES)})
    found = await g.graph.get_record_query_candidates(
        g.org, connector_ids=[_drive_app(g)], pushdown=pushed, scan_cap=1_000, timeout_seconds=30,
    )
    prefix = f"{g.org}-inside-"
    walked = sorted((e.id.removeprefix(prefix), e.parent_id.removeprefix(prefix)) for e in found.walk)
    assert walked == sorted([("Qc", "Q"), ("Qf1", "Q"), ("Qf2", "Q"), ("Qd", "Q"), ("Qd", "Qc")])
    assert found.walk_capped is False


@pytest.mark.usefixtures("default_extensions")
async def test_an_attachments_parent_is_its_page_on_every_backend(seeded: Graph) -> None:
    from app.modules.retrieval.record_query import policy

    g = seeded
    await _seed_page_tree(g)
    admitted = AdmittedIds.for_system_job(g.org, [_drive_id(g, n) for n in ("Pa1", "Pa2", "Pca", "Pc", "P")])
    rows = await g.graph.get_record_query_rows(g.org, admitted=admitted,
                                               pushdown=Pushdown(facts=PushedFacts(parents=True)), timeout_seconds=30)
    prefix = f"{g.org}-inside-"
    parents = {r["_key"].removeprefix(prefix): [p.removeprefix(prefix) for p in r["parentIds"]] for r in rows}
    # Pa1 sits under P over both relations: one parent entry.
    assert parents == {"Pa1": ["P"], "Pa2": ["P"], "Pca": ["Pc"], "Pc": ["P"], "P": []}

    by_parent, result = await _inside_where(g, [{"field": "parent", "in": [_drive_id(g, "P")]}])
    assert (by_parent, result.total) == ({"Pa1", "Pa2", "Pc"}, 3)
    in_tree = {"field": "record_type", "in": ["FILE", "WEBPAGE"]}
    orphans, _ = await _inside_where(g, [in_tree, {"field": "parent", "missing": True}])
    assert not orphans & {"Pa1", "Pa2", "Pc", "Pca"}
    _, grouped = await _inside_where(g, [in_tree], query={"group_by": {"field": "parent"}, "top": 20})
    groups = {grp.key.removeprefix(prefix): (grp.label, grp.count) for grp in grouped.groups}
    assert groups["P"] == ("P title", 3) and groups["Pc"] == ("Pc title", 1)
    assert all(u.label == policy.NO_READABLE_PARENT for u in grouped.unassigned)


@pytest.mark.usefixtures("default_extensions")
async def test_a_mails_attachment_has_the_mail_for_parent_and_a_tickets_file_none_on_every_backend(
    seeded: Graph,
) -> None:
    g = seeded
    # A mail is in no record family; a ticket is work, so its file is not content inside it.
    await _seed_contained(g, {"M": ("mail", True), "Ma": ("file", True), "T": ("ticket", True), "Tf": ("file", True)},
                          [("M", "Ma", "ATTACHMENT"), ("T", "Tf", "ATTACHMENT")])
    admitted = AdmittedIds.for_system_job(g.org, [_drive_id(g, n) for n in ("Ma", "Tf")])
    rows = await g.graph.get_record_query_rows(g.org, admitted=admitted,
                                               pushdown=Pushdown(facts=PushedFacts(parents=True)), timeout_seconds=30)
    prefix = f"{g.org}-inside-"
    assert {r["_key"].removeprefix(prefix): [p.removeprefix(prefix) for p in r["parentIds"]] for r in rows} == {
        "Ma": ["M"], "Tf": []}
    # The parent read and the walk agree: Ma is in the mail and has a parent, Tf is in neither.
    by_parent, _ = await _inside_where(g, [{"field": "parent", "in": [_drive_id(g, "M")]}])
    assert by_parent == {"Ma"}
    files = {"field": "record_type", "in": ["FILE"]}
    orphans, _ = await _inside_where(g, [files, {"field": "parent", "missing": True}])
    assert "Ma" not in orphans and "Tf" in orphans


async def test_cleanup_leaves_no_typed_record_document_on_every_backend(seeded: Graph) -> None:
    g = seeded
    await _seed_contained(g, {"M": ("mail", True), "Ma": ("file", True), "T": ("ticket", True)}, [])
    await _cleanup(g.graph, g.org)
    if isinstance(g.graph, Neo4jProvider):
        rows = await g.graph.client.execute_query("MATCH (n) WHERE n.id STARTS WITH $org RETURN count(n) AS n",
                                                  parameters={"org": g.org})
        assert rows[0]["n"] == 0
        return
    if g.store == "postgres":
        rows = await g.sql("SELECT (SELECT count(*) FROM graph.nodes WHERE org_id = $1) AS nodes, (SELECT count(*) FROM graph.edges WHERE org_id = $1) AS edges")
        assert dict(rows[0]) == {"nodes": 0, "edges": 0}
        return
    for docs in sorted(set(RECORD_TYPE_COLLECTION_MAPPING.values())):
        left = await g.graph.http_client.execute_aql(
            f"FOR d IN {docs} FILTER STARTS_WITH(d._key, @org) RETURN 1", {"org": g.org})
        assert not left, docs


async def _inside_where(g: Graph, where: list[dict[str, Any]], **kw: Any) -> Any:  # noqa: ANN401
    query = RecordQuery.model_validate({"where": where, "limit": 50, **kw.pop("query", {})})
    result = await run_record_query(g.graph, _drive_context(g), query, window=4, deadline_seconds=60)
    return {r["record_id"].removeprefix(f"{g.org}-inside-") for r in result.rows}, result


async def test_role_carriers_are_read_and_backfilled_only_for_the_orgs_own_apps(seeded: Graph) -> None:
    g = seeded
    foreign, legacy = f"{g.other}-app-zendesk", f"{g.org}-app-legacy"
    theirs = {"id": foreign, "orgId": g.other, "name": "Zendesk", "type": "Zendesk", "appGroup": "Zendesk", "scope": "team",
              "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
    if g.store == "postgres":  # their own row, and below the same document among this org's rows
        await g.of(g.other).batch_upsert_nodes([dict(theirs)], C.APPS.value)
    await g.graph.batch_upsert_nodes([
        theirs,
        # Written before apps carried their org: only the org's edge says whose it is.
        {"id": legacy, "name": "Jira", "type": "Jira", "appGroup": "Jira", "scope": "team",
         "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1},
    ], C.APPS.value)
    await g.graph.batch_upsert_nodes([{"id": g.org, "name": "Org", "accountType": "individual", "isActive": True}],
                                     C.ORGS.value)
    await g.graph.batch_create_edges([{"from_id": g.org, "from_collection": C.ORGS.value, "to_id": legacy,
                                       "to_collection": C.APPS.value, "createdAtTimestamp": 1}],
                                     C.ORG_APP_RELATION.value)
    assert await g.graph.get_role_carriers(g.org, [foreign, legacy]) == {legacy: None}
    # Another org's app is neither read nor marked complete by this org's backfill.
    assert await g.graph.backfill_role_carriers(g.org, foreign) is True
    assert await g.of(g.other).get_role_carriers(g.other, [foreign]) == {foreign: None}
    assert await g.graph.backfill_role_carriers(g.org, legacy) is True
    assert await g.graph.get_role_carriers(g.org, [legacy]) == {legacy: frozenset()}


def _another_process(g: Graph) -> Any:  # noqa: ANN401
    """A second provider on the same store that is a different claimant of a connector's backfill."""
    other = copy.copy(g.graph._p if g.store == "postgres" else g.graph)
    other._role_carrier_owner = f"other-{uuid.uuid4().hex[:8]}"  # type: ignore[attr-defined]
    return OrgBound(other, g.org) if g.store == "postgres" else other


async def test_concurrent_writers_of_one_connector_keep_every_pair(seeded: Graph) -> None:
    # Each writer notes a pair of its own on the same connector node at the same time. A set read, extended and written
    # back loses the pairs of the writers that read before the last one wrote.
    g = seeded
    app = g.connectors[SALESFORCE]
    before = await _backfilled(g, app)
    edge_types = [e for e in sorted(graph_utils.PERSON_ROLE_EDGE_TYPES) if f"DEAL:{e}" not in before]
    assert len(edge_types) >= 8, edge_types
    for round_ in range(3):
        await _forget_role_carriers(g, [app])
        await _pages(g, app)
        wanted = edge_types[round_ * 2:] if round_ else edge_types
        await asyncio.gather(*[
            g.graph.batch_create_entity_relations([
                {"_from": f"{C.RECORDS.value}/{g.rid('d1')}", "_to": f"{C.USERS.value}/{g.nid('ann')}",
                 "edgeType": edge, "createdAtTimestamp": 1},
            ]) for edge in wanted
        ])
        stored = (await g.graph.get_role_carriers(g.org, [app]))[app]
        missing = {f"DEAL:{e}" for e in wanted} - set(stored)
        assert not missing, f"round {round_}: pairs lost to a concurrent writer: {sorted(missing)}"
        assert stored >= _carried(g)[app]


async def test_a_writer_that_waits_for_the_connector_keeps_what_the_holder_commits(seeded: Graph) -> None:
    # A transaction holds the connector node with a pair it has not committed; the writer reads the connector's pairs
    # meanwhile and has to write its own after the holder's commit, without dropping the holder's.
    g = seeded
    app = g.connectors[SALESFORCE]
    before = await _backfilled(g, app)
    assert "DEAL:REVIEWED_BY" not in before and "DEAL:LEAD_BY" not in before
    if isinstance(g.graph, Neo4jProvider):
        txn = await g.graph.begin_transaction(read=[], write=[], explicit=True)
        await g.graph.client.execute_query(
            "MATCH (a:App {id: $id}) SET a += $p", parameters={"id": app, "p": {"roleCarrier:DEAL:LEAD_BY": True}},
            txn_id=txn)
    elif g.store == "postgres":
        txn = await g.graph.begin_transaction(read=[], write=[C.APPS.value])
        await g.graph.run_in_transaction(txn, lambda tx: tx.execute(
            "UPDATE graph.nodes SET doc = jsonb_set(doc, '{roleCarriers}', doc->'roleCarriers' || '[\"DEAL:LEAD_BY\"]') "
            "WHERE org_id = $1 AND coll = 'apps' AND id = $2", g.org, app))
    else:
        txn = await g.graph.begin_transaction(read=[], write=[C.APPS.value])
        await g.graph.http_client.execute_aql(
            "UPDATE @key WITH {roleCarriers: APPEND(DOCUMENT(@@apps, @key).roleCarriers || [], ['DEAL:LEAD_BY'])} IN @@apps",
            {"key": app, "@apps": C.APPS.value}, txn_id=txn)
    writer = asyncio.ensure_future(g.graph.batch_create_entity_relations([
        {"_from": f"{C.RECORDS.value}/{g.rid('d1')}", "_to": f"{C.USERS.value}/{g.nid('ann')}",
         "edgeType": "REVIEWED_BY", "createdAtTimestamp": 1},
    ]))
    await asyncio.sleep(0.1)
    await g.graph.commit_transaction(txn)
    await asyncio.wait_for(writer, 30)
    assert (await g.graph.get_role_carriers(g.org, [app]))[app] == before | {"DEAL:REVIEWED_BY", "DEAL:LEAD_BY"}


async def test_a_connector_completed_under_other_edge_types_is_pending_until_it_is_backfilled_again(
    seeded: Graph, monkeypatch: pytest.MonkeyPatch,
) -> None:
    g = seeded
    app = g.connectors[ZENDESK]
    current = graph_utils.PERSON_ROLE_EDGE_TYPES
    # What an earlier build, that did not yet count REPORTED_BY as a person role, left behind: exact for its set.
    with monkeypatch.context() as earlier:
        earlier.setattr(graph_utils, "PERSON_ROLE_EDGE_TYPES", current - {"REPORTED_BY"})
        await _forget_role_carriers(g, [app])
        narrow = await _backfilled(g, app)
        assert "TICKET:ASSIGNED_TO" in narrow and "TICKET:REPORTED_BY" not in narrow
    # Under the current set that completion proves nothing: every hit of the connector stays possible, and it is paged again.
    assert await g.graph.get_role_carriers(g.org, [app]) == {app: None}
    # The cursor of the completed scan is not resumed: the new scan starts from the first record.
    assert await _pages(g, app, limit=2) > 1
    assert (await g.graph.get_role_carriers(g.org, [app]))[app] == _carried(g)[app]
    assert "TICKET:REPORTED_BY" in _carried(g)[app]


async def test_one_process_pages_a_connector_and_the_other_leaves_it_alone(seeded: Graph) -> None:
    g = seeded
    app = g.connectors[ZENDESK]
    await _forget_role_carriers(g, [app])
    mine, theirs = g.graph, _another_process(g)
    assert await mine.backfill_role_carriers(g.org, app, limit=1) is False
    assert await theirs.backfill_role_carriers(g.org, app, limit=1) is None, "a second process paged a held connector"
    assert (await g.graph.get_role_carriers(g.org, [app]))[app] is None
    await _pages(g, app, limit=1)
    assert await theirs.backfill_role_carriers(g.org, app) is True  # exact: nothing left for it, and the claim is released
    state = await _node_state(g, app, "roleCarriersClaim", "roleCarriersClaimUntil", "roleCarriersAfter")
    assert state == {"roleCarriersClaim": None, "roleCarriersClaimUntil": None, "roleCarriersAfter": None}


async def test_processes_claiming_a_connector_at_once_are_not_both_given_it(seeded: Graph) -> None:
    g = seeded
    app = g.connectors[ZENDESK]
    claimants = [g.graph, *[_another_process(g) for _ in range(5)]]
    for round_ in range(10):
        await _forget_role_carriers(g, [app])
        results = await asyncio.gather(*[c.backfill_role_carriers(g.org, app, limit=1) for c in claimants])
        assert sum(r is not None for r in results) == 1, f"round {round_}: {results}"


async def test_a_claim_that_ran_out_is_taken_over_and_its_owner_stops(seeded: Graph) -> None:
    g = seeded
    app = g.connectors[ZENDESK]
    await _forget_role_carriers(g, [app])
    stopped, taker = g.graph, _another_process(g)
    assert await stopped.backfill_role_carriers(g.org, app, limit=1) is False
    await _set_node_state(g, app, roleCarriersClaimUntil=1)  # its hold ran out (a process that died)
    assert await taker.backfill_role_carriers(g.org, app, limit=1) is False
    # The stopped process comes back: the connector is the taker's now, and its page is not written.
    after = (await _node_state(g, app, "roleCarriersAfter"))["roleCarriersAfter"]
    assert await stopped.backfill_role_carriers(g.org, app, limit=1) is None
    assert (await _node_state(g, app, "roleCarriersAfter"))["roleCarriersAfter"] == after
    await _pages(g, app, provider=taker)
    assert (await g.graph.get_role_carriers(g.org, [app]))[app] == _carried(g)[app]


async def test_the_cursor_never_moves_back(seeded: Graph, monkeypatch: pytest.MonkeyPatch) -> None:
    # A page that read from an old cursor finishes after another run has moved it on: its pairs are added, the cursor stays.
    g = seeded
    app = g.connectors[ZENDESK]
    await _forget_role_carriers(g, [app])
    version = graph_utils.role_carriers_version()
    target, runs, claim_marker = {
        "neo4j": lambda: (g.graph.client, "execute_query", "a.roleCarriersClaimUntil = now + $ttl"),
        "arango": lambda: (g.graph.http_client, "execute_aql", "OLD.roleCarriersScan"),
        "postgres": lambda: (g.graph._p, "_claim_role_carriers", ""),
    }[g.store]()
    runner = getattr(target, runs)

    async def moved_on_after_the_claim(query: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        rows = await runner(query, *args, **kwargs)
        if claim_marker in query:
            await _set_node_state(g, app, roleCarriersAfter="zzzz-ahead", roleCarriersScan=version)
        return rows

    with monkeypatch.context() as moved_on:
        moved_on.setattr(target, runs, moved_on_after_the_claim)
        assert await g.graph.backfill_role_carriers(g.org, app, limit=1) is False
    assert (await _node_state(g, app, "roleCarriersAfter"))["roleCarriersAfter"] == "zzzz-ahead"


async def test_an_edge_for_a_record_the_store_cannot_read_is_never_written_without_its_pair(seeded: Graph) -> None:
    g = seeded
    app = g.connectors[SALESFORCE]
    before = await _backfilled(g, app)
    edge = {"_from": f"{C.RECORDS.value}/{g.rid('not-there')}", "_to": f"{C.USERS.value}/{g.nid('ann')}",
            "edgeType": "REVIEWED_BY", "createdAtTimestamp": 1}
    if g.store != "arango":
        # An edge needs both of its nodes there: nothing is written, and nothing is noted.
        await g.graph.batch_create_entity_relations([edge])
        if g.store == "postgres":
            assert await g.sql("SELECT 1 FROM graph.edges WHERE org_id = $1 AND coll = 'entityRelations' AND from_id = $2", g.rid("not-there")) == []
    else:
        with pytest.raises(GraphWriteError):
            await g.graph.batch_create_entity_relations([edge])
        rows = await g.graph.http_client.execute_aql(
            f"FOR e IN {C.ENTITY_RELATIONS.value} FILTER e._from == @f RETURN 1", {"f": edge["_from"]})
        assert rows == []
    assert (await g.graph.get_role_carriers(g.org, [app]))[app] == before


@pytest.mark.arango_only  # a Neo4j transaction is not registered per collection
async def test_a_transaction_the_client_no_longer_tracks_still_notes_the_pair(seeded: Graph) -> None:
    # ArangoDB's client forgets a transaction it began once too many are open; a write to apps in it would be refused.
    g = seeded
    app = g.connectors[SALESFORCE]
    before = await _backfilled(g, app)
    txn = await g.graph.begin_transaction(read=[], write=[C.RECORDS.value, C.DEALS.value, C.IS_OF_TYPE.value, C.ENTITY_RELATIONS.value])
    g.graph.http_client._transaction_writes.pop(txn)  # type: ignore[union-attr]
    spec = Spec("deal", SALESFORCE, None, 5_000, 5_000, deal={"amount": 1, "closeDate": None, "isWon": False, "isClosed": False})
    async with _closed_on_failure(g, txn):
        await g.graph.batch_upsert_records([_record(g, "d-evicted", spec)], transaction=txn)
        await g.graph.batch_create_entity_relations([
            {"_from": f"{C.RECORDS.value}/{g.rid('d-evicted')}", "_to": f"{C.USERS.value}/{g.nid('ann')}",
             "edgeType": "REVIEWED_BY", "createdAtTimestamp": 1},
        ], transaction=txn)
    await g.graph.commit_transaction(txn)
    assert (await g.graph.get_role_carriers(g.org, [app]))[app] == before | {"DEAL:REVIEWED_BY"}


@pytest.mark.neo4j_only  # on ArangoDB the page is served by the records collection's own indexes
async def test_the_page_query_of_the_backfill_seeks_the_connector_id_index(seeded: Graph) -> None:
    g = seeded
    rows = await g.graph.client.execute_query(
        "SHOW INDEXES YIELD name, properties WHERE name = 'record_connector_id_key' RETURN properties")
    assert rows == [{"properties": ["connectorId", "id"]}]
    await _forget_role_carriers(g, g.connector_ids)
    await _pages(g, g.connectors[ZENDESK], limit=2)
    # The hinted statement was accepted: the page did not fall back to the unhinted one.
    assert "record_connector_id_key" not in g.graph._hint_indexes_missing


@every_start
async def test_a_shortcut_to_a_nested_group_does_not_hide_it(seeded: Graph) -> None:
    # A non-hierarchy edge from root straight to grandchild: the walk must still reach grandchild through child.
    g = seeded
    await g.graph.batch_create_edges([{"from_id": g.gid("root"), "from_collection": C.RECORD_GROUPS.value,
                                       "to_id": g.gid("grandchild"), "to_collection": C.RECORD_GROUPS.value,
                                       "relationshipType": "RELATED", "createdAtTimestamp": 1}],
                                     C.NODE_RELATIONS.value)
    pushed = Pushdown(containers=[[g.gid("root")]])
    assert [r["_key"].removeprefix(f"{g.org}-") for r in _reference(g, pushed)] == ["t4", "t2", "t1"]
    await _assert_matches(g, pushed)


WIDE = LINKED_PER_ROW + 20


async def test_the_edges_a_query_decides_on_are_read_whole(seeded: Graph) -> None:
    """A record with more people, accounts and links than a row lists: the ones the query names are always read."""
    g = seeded
    wide, people, accounts, others = g.rid("wide"), [g.nid(f"w{i}") for i in range(WIDE)], \
        [g.nid(f"wa{i}") for i in range(WIDE)], [f"wide-{i}" for i in range(WIDE)]
    await g.graph.batch_upsert_nodes([
        Person(id=pid, org_id=g.org, email=f"w{i}@outside.test", full_name=f"W {i}").to_arango_person()
        for i, pid in enumerate(people)
    ], C.PEOPLE.value)
    await g.graph.batch_upsert_nodes([
        {"id": oid, "name": f"WA {i}", "accountType": "individual", "isActive": True, "isExternal": True,
         "parentOrgId": g.org} for i, oid in enumerate(accounts)
    ], C.ORGS.value)
    await g.graph.batch_upsert_records([
        _record(g, name, Spec("file", JIRA, "jira", 9_000, 9_000)) for name in ["wide", *others]
    ])
    await g.graph.batch_create_entity_relations([
        {"_from": f"{C.RECORDS.value}/{wide}", "_to": f"{C.PEOPLE.value}/{pid}", "edgeType": "INVOLVED_IN",
         "createdAtTimestamp": 1} for pid in people
    ] + [
        {"_from": f"{C.RECORDS.value}/{wide}", "_to": f"{C.ORGS.value}/{oid}", "edgeType": "MENTIONS",
         "createdAtTimestamp": 1} for oid in accounts
    ])
    await g.graph.batch_create_edges([
        {"from_id": wide, "from_collection": C.RECORDS.value, "to_id": g.rid(o), "to_collection": C.RECORDS.value,
         "relationshipType": "RELATED", "createdAtTimestamp": 1} for o in others
    ], C.RECORD_LINKS.value)

    async def row(pushed: Pushdown) -> dict[str, Any]:
        rows = await g.graph.get_record_query_rows(g.org, admitted=AdmittedIds.for_system_job(g.org, [wide]), pushdown=pushed, timeout_seconds=30)
        assert len(rows) == 1
        return rows[0]

    plain = await row(Pushdown())
    assert (len(plain["people"]), len(plain["organizations"]), len(plain["links"])) == (LINKED_PER_ROW,) * 3
    unseen_people = sorted(set(people) - {p["id"] for p in plain["people"]})[:3]
    unseen_accounts = sorted(set(accounts) - {o["id"] for o in plain["organizations"]})[:3]
    unseen_links = sorted({g.rid(o) for o in others} - {lk["id"] for lk in plain["links"]})[:3]
    decided = await row(Pushdown(facts=PushedFacts(people=unseen_people, organizations=unseen_accounts,
                                                   links=unseen_links)))
    assert set(unseen_people) <= {p["id"] for p in decided["people"]}
    assert set(unseen_accounts) <= {o["id"] for o in decided["organizations"]}
    assert set(unseen_links) <= {lk["id"] for lk in decided["links"]}
    assert len(decided["people"]) == LINKED_PER_ROW + 3
    # Grouping reads its edges whole too.
    grouped = await row(Pushdown(facts=PushedFacts(person_edges=["INVOLVED_IN"], all_organizations=True)))
    assert (len(grouped["people"]), len(grouped["organizations"]), len(grouped["links"])) == (WIDE, WIDE, LINKED_PER_ROW)


# ---------------------------------------------------------------- hierarchy of work records


def _short(g: Graph, result: Any) -> set[str]:  # noqa: ANN401
    return {r["record_id"].removeprefix(f"{g.org}-walk-") for r in result.rows}


async def _ask_walk_world(g: Graph, where: list[dict[str, Any]], **kw: Any) -> Any:  # noqa: ANN401
    query = RecordQuery.model_validate({"where": where, "limit": 50, **kw.pop("query", {})})
    # A loaded CI host can take seconds a statement; the answer, not the speed, is what these cases check.
    return await run_record_query(g.graph, _walk_context(g), query, window=3, deadline_seconds=60, **kw)


def _declaring(g: Graph, record_type: str, membership: Any) -> Any:  # noqa: ANN401
    from app.modules.retrieval.record_query.membership import (
        ConnectorDeclaration,
        DeclaredMembership,
    )

    tracker, _ = _walk_apps(g)

    async def reader(ctx: Any, connector_ids: Any) -> dict[str, Any]:  # noqa: ANN401
        return {tracker: ConnectorDeclaration(tracker, {record_type: DeclaredMembership(membership)})}

    return reader


@pytest.mark.usefixtures("default_extensions")
async def test_inside_a_work_record_counts_its_open_sub_items_on_every_backend(seeded: Graph) -> None:
    from app.modules.retrieval.record_query import policy

    g = seeded
    await _seed_walk(g)
    direct = await _ask_walk_world(g, [{"inside": {"id": _walk_id(g, "R"), "depth": 1}}])
    # A3 is hidden; the comment below R is not a sub-item.
    assert (_short(g, direct), direct.total, direct.not_exact) == ({"A1", "A2"}, 2, [])
    deep = await _ask_walk_world(g, [{"inside": {"id": _walk_id(g, "R")}}])
    # B2 lies only below the hidden A3; M is reached through A1.
    assert _short(g, deep) == {"A1", "A2", "B1", "M"}
    assert any(policy.DEPTH_SENTENCE in n for n in deep.notes)
    by_parent = await _ask_walk_world(g, [{"field": "parent", "in": [_walk_id(g, "R")]}])
    assert (_short(g, by_parent), by_parent.total) == ({"A1", "A2"}, 2)


@pytest.mark.usefixtures("default_extensions")
async def test_parents_named_beside_their_own_children_count_as_each_does_alone_on_every_backend(seeded: Graph) -> None:
    g = seeded
    await _seed_walk(g)

    async def below(*parents: str) -> Any:  # noqa: ANN401
        return await _ask_walk_world(g, [{"field": "parent", "in": [_walk_id(g, p) for p in parents]}])

    both = await below("R", "A1")
    assert _short(g, both) == _short(g, await below("R")) | _short(g, await below("A1")) == {"A1", "A2", "B1", "M"}
    assert (both.total, both.approximate) == (4, False)
    # A3 is hidden: it is not counted, and B2 below it only counts for a parent ann can open.
    assert _short(g, await below("R", "A3", "B2")) == {"A1", "A2"}


@pytest.mark.usefixtures("default_extensions")
async def test_a_work_root_neither_counts_nor_walks_through_its_attached_file_on_every_backend(seeded: Graph) -> None:
    from app.modules.retrieval.record_types import Family, types_in

    g = seeded
    await _seed_walk(g)
    # W carries a file Wf (attached) that has a ticket Wt of its own, and has a sub-item Wc.
    extra = {"W": NodeSpec("ticket"), "Wf": NodeSpec("file"), "Wt": NodeSpec("ticket"), "Wc": NodeSpec("ticket")}
    await g.graph.batch_upsert_records([_walk_record(g, n, spec) for n, spec in extra.items()])
    R = C.RECORDS.value

    def edge(a: str, b: str, **attrs: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"from_id": _walk_id(g, a), "from_collection": R, "to_id": _walk_id(g, b), "to_collection": R,
                "createdAtTimestamp": 1, **attrs}

    group = g.gid("walk-tracker")
    await g.graph.batch_create_edges(
        [edge("W", "Wf", relationshipType="ATTACHMENT"), edge("Wf", "Wt", relationshipType="PARENT_CHILD"),
         edge("W", "Wc", relationshipType="PARENT_CHILD")]
        + [{"from_id": group, "from_collection": C.RECORD_GROUPS.value, "to_id": _walk_id(g, n), "to_collection": R,
            "createdAtTimestamp": 1, "relationshipType": "PARENT_CHILD"} for n in extra],
        C.NODE_RELATIONS.value,
    )
    belongs = [{"from_id": _walk_id(g, n), "from_collection": R, "to_id": group,
                "to_collection": C.RECORD_GROUPS.value, "createdAtTimestamp": 1} for n in extra]
    await g.graph.batch_create_edges(belongs, C.BELONGS_TO.value)
    await g.graph.batch_create_edges(belongs, C.INHERIT_PERMISSIONS.value)
    await g.graph.batch_create_edges([
        {"from_id": g.nid("ann"), "from_collection": C.USERS.value, "to_id": _walk_id(g, n), "to_collection": R,
         "createdAtTimestamp": 1, "type": "USER", "role": "READER"} for n in extra
    ], C.PERMISSION.value)

    pushed = Pushdown(walk={"ids": [_walk_id(g, "W")], "link_relations": [], "depth": WALK_DEPTH,
                            "record_types": sorted(types_in(Family.WORK))})
    found = await g.graph.get_record_query_candidates(
        g.org, connector_ids=list(_walk_apps(g)), pushdown=pushed, scan_cap=1_000, timeout_seconds=30,
    )
    prefix = f"{g.org}-walk-"
    assert [(e.id.removeprefix(prefix), e.parent_id.removeprefix(prefix)) for e in found.walk] == [("Wc", "W")]
    result = await _ask_walk_world(g, [{"inside": {"id": _walk_id(g, "W")}}])
    assert (_short(g, result), result.total) == ({"Wc"}, 1)


@pytest.mark.usefixtures("default_extensions")
async def test_an_undeclared_leaf_is_a_labelled_zero_and_a_declared_one_exact_on_every_backend(seeded: Graph) -> None:
    from app.modules.retrieval.record_query import policy
    from app.modules.retrieval.record_query.membership import Membership
    from app.modules.retrieval.record_types import MembershipKind

    g = seeded
    await _seed_walk(g)
    leaf = [{"inside": {"id": _walk_id(g, "B1")}}]
    undeclared = await _ask_walk_world(g, leaf)
    assert (undeclared.total, undeclared.not_exact) == (0, [policy.UNDECLARED_ZERO])
    declared = await _ask_walk_world(g, leaf, declarations=_declaring(g, "TICKET", Membership(MembershipKind.PARENT_CHILD)))
    assert (declared.total, declared.not_exact) == (0, [])


@pytest.mark.usefixtures("default_extensions")
@pytest.mark.parametrize(("root", "direction", "members"), [("R", "out", {"J1"}), ("J1", "in", {"R"}),
                                                            ("J1", "out", set())])
async def test_a_declared_link_membership_follows_its_direction_on_every_backend(
    seeded: Graph, root: str, direction: str, members: set[str],
) -> None:
    from app.modules.retrieval.record_query.membership import LinkDirection, Membership
    from app.modules.retrieval.record_types import MembershipKind

    g = seeded
    await _seed_walk(g)
    link = Membership(MembershipKind.LINK, relation="LINKED_TO", direction=LinkDirection(direction))
    result = await _ask_walk_world(g, [{"inside": {"id": _walk_id(g, root), "depth": 1}}],
                                   declarations=_declaring(g, "TICKET", link))
    # Only the hop: neither root's PARENT_CHILD children nor the article that also links J1.
    assert _short(g, result) == members


@pytest.mark.usefixtures("default_extensions")
async def test_parent_missing_and_group_by_parent_read_only_parents_ann_can_open_on_every_backend(
    seeded: Graph,
) -> None:
    from app.modules.retrieval.record_query import policy

    g = seeded
    await _seed_walk(g)
    tickets = {"field": "record_type", "in": ["TICKET"]}
    missing = await _ask_walk_world(g, [tickets, {"field": "parent", "missing": True}])
    # B2's only parent is hidden, so it reads as having none; M keeps A1.
    assert _short(g, missing) == {"R", "K0", "J1", "B2", "L1", "L2", "X"}
    grouped = await _ask_walk_world(g, [tickets], query={"group_by": {"field": "parent"}, "top": 20})
    prefix = f"{g.org}-walk-"
    groups = {grp.key.removeprefix(prefix): (grp.label, grp.count) for grp in grouped.groups}
    assert groups["R"] == ("R title", 2) and groups["A1"] == ("A1 title", 2) and "A3" not in groups
    assert [(u.label, u.count) for u in grouped.unassigned] == [(policy.NO_READABLE_PARENT, 7)]
    assert sum(c for _, c in groups.values()) + 7 + (grouped.other.count if grouped.other else 0) == grouped.total


@pytest.mark.usefixtures("default_extensions")
async def test_the_zero_guard_counts_sub_items_ann_can_open_on_every_backend(seeded: Graph) -> None:
    from app.modules.retrieval.record_query import policy

    g = seeded
    await _seed_walk(g)
    result = await _ask_walk_world(g, [{"linked_to": {"ids": [_walk_id(g, "A1")]}}])
    assert result.total == 0
    assert policy.LINKED_ZERO_GUARD.format(record_id=_walk_id(g, "A1"), n="2") in result.notes


async def test_the_row_read_carries_each_records_parents_of_its_own_family_on_every_backend(seeded: Graph) -> None:
    g = seeded
    await _seed_walk(g)
    names = ["M", "B2", "R", "F1", "FX", "C2"]
    admitted = AdmittedIds.for_system_job(g.org, [_walk_id(g, n) for n in names])
    rows = await g.graph.get_record_query_rows(g.org, admitted=admitted, pushdown=Pushdown(facts=PushedFacts(parents=True)),
                                               timeout_seconds=30)
    prefix = f"{g.org}-walk-"
    parents = {r["_key"].removeprefix(prefix): sorted(p.removeprefix(prefix) for p in r["parentIds"]) for r in rows}
    # Ids only, not yet admitted: the hidden A3 is here, and the engine drops it. A ticket's parent is never a
    # comment or file's parent, and a record group is never a parent.
    assert parents == {"M": ["A1", "A3"], "B2": ["A3"], "R": [], "F1": [], "FX": [], "C2": []}


# ---------------------------------------------------------------- nobody in a role


@every_start
@pytest.mark.parametrize("role", ["assignee", "reporter"])
async def test_the_role_prune_keeps_exactly_the_records_nobody_of_the_org_holds_it_on(seeded: Graph, role: str) -> None:
    pushed = Pushdown(role_missing=[list(ROLE_EDGES[role])])
    expected = [r["_key"] for r in _reference(seeded, pushed)]
    keys, capped = await _scan(seeded, pushed)
    assert [k.id for k in keys] == expected and capped is False
    # t5's assignee is another org's member: to this org nobody holds it.
    assert (seeded.rid("t5") in expected) is (role == "assignee")
    assert seeded.rid("t1") not in expected


# ---------------------------------------------------------------- the latest months, and groups not shown


async def _seed_line(g: Graph) -> None:
    """Tickets labelled "line", each with a status of its own: one in each of the 24 months from January 2024, two more
    in the first, one without a date, and one that ann cannot open in the month before and in the month after."""
    def created(month: int) -> int:
        # The last second of a month in UTC: another month in most zones east of it.
        first_of_next = dt.datetime(2024 + (month + 1) // 12, (month + 1) % 12 + 1, 1, tzinfo=dt.UTC)
        return int(first_of_next.timestamp() * 1000) - 1

    months: list[int | None] = [*range(24), 0, 0, None, -1, 24]
    specs = {
        f"line{i:02d}": Spec("ticket", JIRA, "jira", None if m is None else created(m), 100_000 + i, readable=i < 27,
                             ticket=_ticket("OPEN", f"Status {i}", "HIGH", labels=["line"]))
        for i, m in enumerate(months)
    }
    await _add_to_jira(g, [_record(g, name, spec) for name, spec in specs.items()], {n for n, spec in specs.items() if spec.readable})


async def _add_to_jira(g: Graph, added: list[Record], readable: set[str]) -> None:
    """Records in the "jira" group, those named in ``readable`` open to ann."""
    await g.graph.batch_upsert_records(added)

    def edge(from_id: str, from_col: str, to_id: str, to_col: str, **attrs: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"from_id": from_id, "from_collection": from_col, "to_id": to_id, "to_collection": to_col,
                "createdAtTimestamp": 1, **attrs}

    records, groups, group = C.RECORDS.value, C.RECORD_GROUPS.value, g.gid("jira")
    held = [edge(r.id, records, group, groups) for r in added]
    await g.graph.batch_create_edges(
        [edge(group, groups, r.id, records, relationshipType="PARENT_CHILD") for r in added], C.NODE_RELATIONS.value)
    await g.graph.batch_create_edges(held, C.BELONGS_TO.value)
    await g.graph.batch_create_edges(held, C.INHERIT_PERMISSIONS.value)
    await g.graph.batch_create_edges([
        edge(g.nid("ann"), C.USERS.value, g.rid(name), records, type="USER", role="READER") for name in sorted(readable)
    ], C.PERMISSION.value)


@every_start
async def test_the_latest_months_and_the_groups_not_shown_on_every_backend(seeded: Graph) -> None:
    g = seeded
    await _seed_line(g)

    async def run(group_by: dict[str, Any], *, latest: bool = False) -> Any:  # noqa: ANN401
        query = RecordQuery.model_validate({"where": where, "group_by": group_by, "top": 20, "limit": 0})
        if latest:
            query.keep_latest_months()
        # The product's deadline can stop the count on a server that has just started.
        return await run_record_query(g.graph, _context(g), query, window=7, deadline_seconds=120)

    months = [f"{2024 + n // 12}-{n % 12 + 1:02d}" for n in range(24)]
    where = [{"field": "labels", "in": ["line"]}]
    line = await run({"month": "created"}, latest=True)
    # We keep no labels of files and deals, so nothing about them is open and the number of groups is exact.
    assert (line.unknown, line.never_carried) == ({}, {"labels": 5})
    assert [(grp.key, grp.count) for grp in line.groups] == [(m, 1) for m in months[4:]]
    assert (line.total, line.other.count, line.other_groups, line.other_groups_at_least) == (27, 6, 4, False)
    assert [(grp.label, grp.count) for grp in line.unassigned] == [("(no created)", 1)]

    ranked = await run({"month": "created"})
    assert [(grp.key, grp.count) for grp in ranked.groups] == [(months[0], 3)] + [(m, 1) for m in months[1:20]]
    assert (ranked.other, ranked.other_groups, ranked.other_groups_at_least) == (None, 4, False)

    by_status = await run({"field": "source_status"})
    assert (len(by_status.groups), by_status.other_groups, by_status.other_groups_at_least) == (20, 7, False)

    # Among the other records are files that classification has not finished: each may yet name an organisation.
    by_organisation = await run_record_query(g.graph, _context(g), RecordQuery.model_validate({
        "group_by": {"organization": True}, "limit": 0,
    }), people_and_companies=True)
    assert (by_organisation.other_groups, by_organisation.other_groups_at_least) == (0, True)


# ---------------------------------------------------------------- every match is told, and those not judged are counted once


async def test_a_grouping_tells_the_matches_that_are_no_tickets_on_every_backend(seeded: Graph) -> None:
    g = seeded

    async def run(context: EntityAccessContext, **query: Any) -> Any:  # noqa: ANN401
        return await run_record_query(
            g.graph, context, RecordQuery.model_validate({"limit": 0, **query}), window=2, deadline_seconds=120)

    def told(result: Any) -> dict[str, int]:  # noqa: ANN401
        assert sum(grp.count for grp in [*result.groups, *result.unassigned]) == result.total
        return {grp.label: grp.count for grp in result.unassigned}

    # We keep no state category of the four files, the deal's outcome is not read as one; t3 is a ticket without a status.
    by_category = await run(_context(g), group_by={"field": "state_category"})
    assert (by_category.total, told(by_category)) == (9, {
        "no state category: status '(no status)'": 1, "(no state_category kept)": 4,
        "unknown (state_category not stored or not read)": 1})
    # Four tickets and a project: w1 alone is filed under a component, and we keep none of the project.
    by_component = await run(_work_context(g), group_by={"field": "component"})
    assert (by_component.total, told(by_component)) == (5, {"(no component)": 3, "(no component kept)": 1})

    # We keep neither list for a project: outside the condition, and nothing about it is open.
    neither = [{"any_of": [{"field": "component", "in": ["none-such"]}, {"field": "release", "in": ["none-such"]}]}]
    result = await run(_work_context(g), where=neither)
    assert (result.total, result.unknown, result.unjudged) == (0, {}, 0)
    assert result.never_carried == {"component": 1, "release": 1}


@every_start
async def test_a_condition_leaves_out_the_types_that_never_have_the_field_on_every_backend(seeded: Graph) -> None:
    g = seeded

    def of(name: str) -> dict[str, Any]:
        return {"id": g.rid(name), "org_id": g.org, "external_record_id": g.rid(name), "record_name": name, "origin": OriginTypes.CONNECTOR,
                "connector_name": JIRA, "connector_id": g.app(JIRA), "version": 1, "source_created_at": 1, "source_updated_at": 1,
                "extraction_status": ProgressStatus.COMPLETED.value, "indexing_status": ProgressStatus.COMPLETED.value,
                "record_group_id": g.gid("jira")}

    await _add_to_jira(g, [
        TicketRecord(**of("task"), record_type=RecordType.TASK, status="DONE", labels=["line"], state_category="done"),
        TicketRecord(**of("other"), record_type=RecordType.TICKET, status="OPEN", labels=["else"], state_category="open"),
        MailRecord(**of("mail"), record_type=RecordType.MAIL, label_ids=["line"]),
        PullRequestRecord(**of("pull"), record_type=RecordType.PULL_REQUEST, status="OPEN", labels=["line"], state_category="open"),
        CommentRecord(**of("comment"), record_type=RecordType.COMMENT, author_source_id="a", resolution_status="resolved"),
        WebpageRecord(**of("page"), record_type=RecordType.CONFLUENCE_PAGE),
        MessageRecord(**of("message"), record_type=RecordType.MESSAGE),
    ], {"task", "other", "mail", "pull", "comment", "page", "message"})

    async def told(*where: dict[str, Any]) -> tuple[Any, ...]:
        r = await run_record_query(g.graph, _context(g), RecordQuery.model_validate({"where": list(where), "limit": 0}),
                                   window=4, deadline_seconds=120)
        return r.total, r.unknown, r.unjudged, r.never_carried

    labelled, done = {"field": "labels", "in": ["line"]}, {"field": "state_category", "in": ["done"]}
    # We keep no labels of the files, the page, the message, the comment and the deal; those of the mail are not read.
    # The pull request's are, as a ticket's. The negation takes in the tickets alone, four of which have an empty list.
    assert await told(labelled) == (2, {"labels": 1}, 1, {"labels": 8})
    assert await told({"not": labelled}) == (5, {"labels": 1}, 1, {"labels": 8})
    # The deal, the comment and a ticket without a status may have a state that is not known.
    assert await told(done) == (1, {"state_category": 3}, 3, {"state_category": 7})
    # The store prunes by a condition at the top and by none inside an any_of: it drops no record told in these counts.
    for cond in (labelled, done):
        assert await told(cond) == await told({"any_of": [cond, cond]})
    files = {"field": "record_type", "in": ["FILE", "CONFLUENCE_PAGE"]}
    assert await told(labelled, files) == (0, {}, 0, {"labels": 5})


@every_start
async def test_a_zendesk_ticket_with_no_due_date_is_unknown_and_one_with_a_due_date_is_decided_on_every_backend(
        seeded: Graph) -> None:
    """Zendesk is not in ``CORE_FIELD_WRITERS["due"]``: t4 and t5 hold no due date and are unknown, never "no due date";
    t1's stored one decides. Jira is a writer: t3 holds none and has none."""
    g = seeded
    tickets = {"field": "record_type", "in": ["TICKET"]}

    async def told(*where: dict[str, Any], **asked: Any) -> tuple[list[str], dict[str, int]]:  # noqa: ANN401
        r = await _told(g, tickets, *where, **asked)
        return _names(g, r), r.unknown

    assert await told({"field": "due", "missing": True}) == (["t3"], {"due": 2})
    assert await told({"field": "due", "missing": False}) == (["t1"], {"due": 2})
    assert await told({"field": "due", "from": "1970-01-01", "to": "1970-01-01"}) == (["t1"], {"due": 2})
    grouped = await _told(g, tickets, group_by={"month": "due"})
    assert [(grp.key, grp.count) for grp in grouped.groups] == [("1970-01", 1)]
    assert sorted((grp.label, grp.count) for grp in grouped.unassigned) == [
        ("(no due)", 1), ("unknown (due not stored)", 2)]


# ---------------------------------------------------------------- commenters


async def _write_commenter_edge_unnoted(g: Graph, record: str, person: str) -> None:
    """A COMMENTED_BY edge written beside the providers' writers, so no role-carrier pair is noted with it: what only the
    carry-forward's probe of the store can find."""
    if isinstance(g.graph, Neo4jProvider):
        await g.graph.client.execute_query(
            "MATCH (r:Record {id: $rid}) MATCH (p) WHERE (p:User OR p:Person) AND p.id = $pid "
            "CREATE (r)-[:ENTITYRELATIONS {edgeType: 'COMMENTED_BY', origin: 'INFERRED', createdAtTimestamp: 1}]->(p)",
            parameters={"rid": g.rid(record), "pid": g.nid(person)})
        return
    collection = C.USERS.value if PEOPLE[person] == "user" else C.PEOPLE.value
    if g.store == "postgres":
        await g.sql("INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc) VALUES ($1, $2, $3, $4, $5, $6, 'COMMENTED_BY', "
                    "jsonb_build_object('edgeType', 'COMMENTED_BY', 'origin', 'INFERRED', 'createdAtTimestamp', 1))",
                    C.ENTITY_RELATIONS.value, C.RECORDS.value, g.rid(record), collection, g.nid(person))
        return
    await g.graph.http_client.execute_aql(
        f"INSERT {{_from: @f, _to: @t, edgeType: 'COMMENTED_BY', origin: 'INFERRED', createdAtTimestamp: 1}} "
        f"INTO {C.ENTITY_RELATIONS.value}",
        {"f": f"{C.RECORDS.value}/{g.rid(record)}", "t": f"{collection}/{g.nid(person)}"})


def _commenter_edges(g: Graph, record: str, *people: str) -> list[dict[str, Any]]:
    return [{"_from": f"{C.RECORDS.value}/{g.rid(record)}",
             "_to": f"{C.USERS.value if PEOPLE[p] == 'user' else C.PEOPLE.value}/{g.nid(p)}",
             "edgeType": "COMMENTED_BY", "origin": "INFERRED", "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
            for p in people]


async def _row_of(g: Graph, name: str) -> dict[str, Any]:
    rows = await g.graph.get_record_query_rows(
        g.org, admitted=AdmittedIds.for_system_job(g.org, [g.rid(name)]), pushdown=Pushdown(), timeout_seconds=30)
    assert len(rows) == 1
    return rows[0]


@pytest.mark.parametrize("named", [{"assignee": "Lee"}, {"assignee_email": "lee@example.test"}, {"assignee_source_id": ["src-1"]}])
async def test_a_row_says_whether_the_ticket_names_an_assignee_with_or_without_an_edge(seeded: Graph, named: dict[str, Any]) -> None:
    g = seeded
    record = _record(g, "t4", SPECS["t4"])
    for name, value in named.items():
        setattr(record, name, value)
    # Saved without linking its people, as when the assignee could not be written.
    await g.graph.batch_upsert_records([record])
    row = await _row_of(g, "t4")
    assert row["assigneeStated"] is True and "Lee" not in str(row) and "lee@example.test" not in str(row)
    # Nobody assigned any more: the stored name goes with the next sync.
    await g.graph.batch_upsert_records([_record(g, "t4", SPECS["t4"])])
    assert (await _row_of(g, "t4"))["assigneeStated"] is False


async def test_a_row_says_whether_a_pull_request_names_an_assignee_and_nothing_for_a_record_that_cannot(seeded: Graph) -> None:
    g = seeded
    base = {"org_id": g.org, "origin": OriginTypes.CONNECTOR, "connector_name": JIRA, "connector_id": g.app(JIRA), "version": 1,
            "record_type": RecordType.PULL_REQUEST, "status": "OPEN"}
    named = {"login": {"assignee": ["lee"]}, "mail": {"assignee_email": ["lee@example.test"]}, "none": {}}
    pulls = {key: PullRequestRecord(**base, id=f"{g.org}-pr-{key}", external_record_id=f"pr-{key}", record_name=key, **who)
             for key, who in named.items()}
    await g.graph.batch_upsert_records(list(pulls.values()))
    ids = [p.id for p in pulls.values()]
    rows = await g.graph.get_record_query_rows(
        g.org, admitted=AdmittedIds.for_system_job(g.org, ids), pushdown=Pushdown())
    assert {r["recordName"]: r["assigneeStated"] for r in rows} == {"login": True, "mail": True, "none": False}
    deal = next(name for name in LIVE if SPECS[name].kind == "deal")
    assert (await _row_of(g, deal))["assigneeStated"] is None


async def test_a_row_carries_the_commenter_count_and_the_stores_own_count_of_commenter_edges(seeded: Graph) -> None:
    g = seeded
    others = [e for e in PERSON_EDGES if e != "COMMENTED_BY"]
    # Ann, an outsider and another org's member: only this org's people are counted.
    await g.graph.replace_record_entity_relations(
        g.rid("t4"), [C.USERS.value, C.PEOPLE.value], "INFERRED", _commenter_edges(g, "t4", "ann", "pete", "zed"),
        keep_edge_types=others)
    await g.graph.batch_update_nodes([{"id": g.rid("t4"), "commenterCount": 3}], C.RECORDS.value)
    row = await _row_of(g, "t4")
    assert (row["commenterCount"], row["commenterEdges"]) == (3, 2)
    assert sorted(p["name"] for p in row["people"] if p["role"] == "COMMENTED_BY") == ["Ann", "Pete"]
    untouched = await _row_of(g, "t1")
    assert (untouched["commenterCount"], untouched["commenterEdges"]) == (None, 0)


async def test_a_sync_that_does_not_write_commenters_keeps_their_edges_and_count(seeded: Graph) -> None:
    # A build that does not write commenters (or a sync that did not read them) after one that did: nothing is lost.
    g = seeded
    others = [e for e in PERSON_EDGES if e != "COMMENTED_BY"]
    await g.graph.replace_record_entity_relations(
        g.rid("t4"), [C.USERS.value, C.PEOPLE.value], "INFERRED", _commenter_edges(g, "t4", "ann"),
        keep_edge_types=others)
    await g.graph.batch_update_nodes([{"id": g.rid("t4"), "commenterCount": 2}], C.RECORDS.value)
    record = _record(g, "t4", SPECS["t4"])
    assert record.commenters is None
    await g.graph.batch_upsert_records([record])
    await link_record_people(record, g.graph, logger)
    row = await _row_of(g, "t4")
    assert (row["commenterCount"], row["commenterEdges"]) == (2, 1)


async def test_the_carry_forward_adds_what_a_writer_wrote_in_between_in_one_call(seeded: Graph) -> None:
    g = seeded
    app = g.connectors[ZENDESK]
    before = await _backfilled(g, app)
    assert "TICKET:COMMENTED_BY" not in before
    # Exact under the set before commenters, and an edge of the new type written since, with no pair noted.
    await _write_commenter_edge_unnoted(g, "t4", "ann")
    await _set_node_state(g, app, roleCarriersVersion=graph_utils.superseded_role_carriers_version())
    assert (await g.graph.get_role_carriers(g.org, [app]))[app] is None
    # One call, though a page of one record would need several: the probe, not the pages, made it exact.
    assert await g.graph.backfill_role_carriers(g.org, app, limit=1) is True
    assert (await g.graph.get_role_carriers(g.org, [app]))[app] == before | {"TICKET:COMMENTED_BY"}
    assert await _node_state(g, app, "roleCarriersClaim", "roleCarriersAfter") == {
        "roleCarriersClaim": None, "roleCarriersAfter": None}


async def test_a_carry_forward_with_nothing_of_the_new_type_keeps_the_set(seeded: Graph) -> None:
    g = seeded
    app = g.connectors[JIRA]
    before = await _backfilled(g, app)
    await _set_node_state(g, app, roleCarriersVersion=graph_utils.superseded_role_carriers_version())
    assert await g.graph.backfill_role_carriers(g.org, app, limit=1) is True
    assert (await g.graph.get_role_carriers(g.org, [app]))[app] == before


async def test_a_set_exact_under_any_other_version_is_paged_again(seeded: Graph) -> None:
    g = seeded
    app = g.connectors[ZENDESK]
    await _backfilled(g, app)
    await _set_node_state(g, app, roleCarriersVersion="0000000000000000")
    assert await g.graph.backfill_role_carriers(g.org, app, limit=1) is False
    assert await _pages(g, app, limit=1) > 1


async def test_the_commenter_backfill_stamps_are_read_per_connector_of_the_org(seeded: Graph) -> None:
    g = seeded
    zendesk, jira = g.connectors[ZENDESK], g.connectors[JIRA]
    await _set_node_state(g, zendesk, commentersBackfilled=1)
    stamps = await g.graph.get_commenter_backfill_stamps(g.org, [zendesk, jira, "no-such-app"])
    assert stamps == {zendesk: 1, jira: None}
    assert await g.of(g.other).get_commenter_backfill_stamps(g.other, [zendesk]) == {}
    assert await g.graph.get_commenter_backfill_stamps(g.org, []) == {}


async def _mark_commenters_partial(g: Graph, marked: dict[str, bool]) -> None:
    await g.graph.batch_update_nodes([{"id": g.rid(n), "commentersPartial": v} for n, v in marked.items()], C.RECORDS.value)


async def test_a_scan_of_marked_records_returns_those_of_the_org_whose_mark_is_true_or_absent(seeded: Graph) -> None:
    g = seeded
    # t3 keeps no mark, as a record an older build wrote: absent reads as true.
    await _mark_commenters_partial(g, {"t2": True, "t4": True, "t1": False, "t5": False, "f1": True})
    if g.store != "postgres":      # another org's record, written by this org's provider; PostgreSQL keeps orgs apart by partition
        await g.graph.batch_update_nodes([{"id": g.rid("foreign"), "commentersPartial": True}], C.RECORDS.value)
    found = await g.graph.get_record_query_candidates(
        g.org, connector_ids=sorted(g.connectors.values()), pushdown=Pushdown(partial_mark="commentersPartial", record_types=["TICKET"]),
        scan_cap=10, timeout_seconds=30)
    assert {k.id for k in found.keys} == {g.rid("t2"), g.rid("t3"), g.rid("t4")} and not found.capped

    async def jira() -> list[str]:
        return [k.id for k in (await g.graph.get_record_query_candidates(
            g.org, connector_ids=[g.connectors[JIRA]], pushdown=Pushdown(partial_mark="commentersPartial", record_types=["TICKET"]),
            scan_cap=10, timeout_seconds=30)).keys]

    assert await jira() == [g.rid("t3")]
    await _mark_commenters_partial(g, {"t3": False})
    assert await jira() == []


def _writer_context(g: Graph) -> EntityAccessContext:
    return EntityAccessContext(
        org_id=g.org, user_key=g.nid("ann"), app_level_app_ids=frozenset(),
        record_level_app_ids=frozenset(g.connectors.values()), record_group_ids=frozenset(),
        app_names={key: c.value for c, key in g.connectors.items()},
        app_types={key: c.value for c, key in g.connectors.items()},
    )


async def test_a_named_person_is_at_least_only_while_a_marked_record_they_could_count_is_readable(
    seeded: Graph, monkeypatch: pytest.MonkeyPatch,
) -> None:
    g = seeded
    monkeypatch.setattr(commenters_module, "COMMENTER_WRITERS", frozenset({ZENDESK, JIRA}))
    for app in (g.connectors[ZENDESK], g.connectors[JIRA]):
        await _set_node_state(g, app, commentersBackfilled=COMMENTERS_BACKFILL_VERSION)
    context = _writer_context(g)
    named = RecordQuery.model_validate({"where": [{"person": {"ids": [g.nid("bob")]}}]})
    in_jira = RecordQuery.model_validate({"where": [{"person": {"role": "commenter", "ids": [g.nid("bob")]}},
                                                    {"field": "source", "in": ["jira"]}]})
    # The writers alone: a source in scope that does not write commenters keeps the line in the commenter role.
    apps = sorted([g.connectors[ZENDESK], g.connectors[JIRA]])

    async def note(query: RecordQuery) -> list[str]:
        return await _commenters_not_all_read(g.graph, context, query, apps, deadline=clock.monotonic() + 30)

    # Stamped, but no record holds a mark yet (an older build wrote them, or a path missed it): absent reads as true.
    assert await note(named) == [COMMENTERS_NOT_ALL_READ]
    assert await note(in_jira) == [COMMENTERS_NOT_ALL_READ]
    # Every readable record whole: exact.
    await _mark_commenters_partial(g, {"t1": False, "t3": False, "t4": False, "t5": False})
    assert await note(named) == []
    # Marked, but the asker cannot open it: nothing about it is said.
    await _mark_commenters_partial(g, {"t2": True})
    assert await note(named) == []
    # A marked record the asker can open, in scope: at least.
    await _mark_commenters_partial(g, {"t4": True})
    assert await note(named) == [COMMENTERS_NOT_ALL_READ]
    # Out of scope (another source): exact.
    assert await note(in_jira) == []
    # Before a writer's stamp is at this version: at least, with nothing marked.
    await _mark_commenters_partial(g, {"t4": False})
    await _set_node_state(g, g.connectors[JIRA], commentersBackfilled=COMMENTERS_BACKFILL_VERSION - 1)
    assert await note(in_jira) == [COMMENTERS_NOT_ALL_READ]
    # Another role never carries the line.
    assignee = RecordQuery.model_validate({"where": [{"person": {"role": "assignee", "ids": [g.nid("bob")]}}]})
    assert await note(assignee) == []


@every_start
async def test_a_mail_subject_is_read_from_the_mail_node_and_matched_whole_on_every_backend(seeded: Graph) -> None:
    g = seeded
    subject = "Quarterly Budget Review"

    def mail(name: str, said: str | None, kind: RecordType = RecordType.MAIL) -> MailRecord:
        return MailRecord(id=g.rid(name), org_id=g.org, external_record_id=g.rid(name), record_name=name,
                          origin=OriginTypes.CONNECTOR, connector_name=JIRA, connector_id=g.app(JIRA), version=1,
                          source_created_at=1, source_updated_at=1, extraction_status=ProgressStatus.COMPLETED.value,
                          indexing_status=ProgressStatus.COMPLETED.value, record_group_id=g.gid("jira"),
                          record_type=kind, subject=said)

    names = {"mail-a": subject, "mail-b": subject.lower(), "mail-re": f"Re: {subject}", "mail-none": None}
    await _add_to_jira(g, [mail("mail-a", subject), mail("mail-b", subject.lower(), RecordType.GROUP_MAIL),
                           mail("mail-re", f"Re: {subject}"), mail("mail-none", None)], set(names))

    rows = await g.graph.get_record_query_rows(g.org, admitted=AdmittedIds.for_system_job(
        g.org, [*(g.rid(n) for n in names), g.rid("t1")]), pushdown=Pushdown())
    by_key = {r["_key"].removeprefix(f"{g.org}-"): r for r in rows}
    # A mail written with no subject stores an empty one.
    assert {n: by_key[n]["mail"]["subject"] for n in names} == {n: s or "" for n, s in names.items()}
    assert by_key["t1"]["mail"] is None

    async def told(*where: dict[str, Any]) -> tuple[Any, ...]:
        r = await run_record_query(g.graph, _context(g), RecordQuery.model_validate({"where": list(where), "limit": 10}),
                                   window=2, deadline_seconds=120)
        return r.total, sorted(row["record_id"].removeprefix(f"{g.org}-") for row in r.rows), r.unknown

    assert await told({"field": "subject", "in": [subject.upper()]}) == (2, ["mail-a", "mail-b"], {})
    assert await told({"field": "subject", "in": ["budget"]}) == (0, [], {})
    mails = {"field": "record_type", "in": ["MAIL", "GROUP_MAIL"]}
    assert await told(mails, {"field": "subject", "missing": True}) == (1, ["mail-none"], {})


_ANN_MAIL, _BOB_MAIL = "ann@acme.com", "bob@partner.example"
_CUT_LIST = [f"p{i}@many.example" for i in range(MAIL_LIST_CUT_AT)]
# The shared mail fields each seeded mail stores, set on its Mail node as a listed writer would write them.
_MAIL_FIELDS: dict[str, dict[str, Any]] = {
    "m-ann": {"fromAddress": _ANN_MAIL, "fromDomain": "acme.com", "toAddresses": [_BOB_MAIL], "ccAddresses": [],
              "recipientDomains": ["partner.example"], "hasAttachments": True, "isDraft": False, "mailboxId": "mbx-1",
              "threadId": "T1"},
    "m-bob": {"fromAddress": _BOB_MAIL, "fromDomain": "partner.example", "toAddresses": [_ANN_MAIL], "ccAddresses": [],
              "recipientDomains": ["acme.com"], "hasAttachments": False, "isDraft": True, "mailboxId": "mbx-2",
              "threadId": "T1"},
    "m-other": {"fromAddress": "zed@else.example", "fromDomain": "else.example", "toAddresses": [_ANN_MAIL],
                "ccAddresses": [], "recipientDomains": ["acme.com"], "hasAttachments": False, "isDraft": False,
                "mailboxId": "mbx-1", "threadId": "T3"},
    "m-cut": {"fromAddress": "zed@else.example", "fromDomain": "else.example", "toAddresses": _CUT_LIST,
              "ccAddresses": [], "recipientDomains": ["many.example"], "hasAttachments": False, "isDraft": False,
              "mailboxId": "mbx-1", "threadId": "T2"},
    "m-bare": {},  # stored before its connector wrote the fields
    # Another mailbox, and no thread id: no thread, so unknown for any thread asked, not a miss of the mailbox.
    "m-other-box": {"fromAddress": "zed@else.example", "fromDomain": "else.example", "toAddresses": [],
                    "ccAddresses": [], "recipientDomains": [], "hasAttachments": False, "isDraft": False,
                    "mailboxId": "mbx-9"},
    # Its source gave no thread id: the writer stores an empty one, which is no thread.
    "m-no-thread": {"fromAddress": "zed@else.example", "fromDomain": "else.example", "toAddresses": [],
                    "ccAddresses": [], "recipientDomains": [], "hasAttachments": False, "isDraft": False,
                    "mailboxId": "mbx-1"},
    "m-gmail": {"fromAddress": _ANN_MAIL, "fromDomain": "acme.com", "toAddresses": [_BOB_MAIL], "ccAddresses": [],
                "recipientDomains": ["partner.example"], "hasAttachments": True, "isDraft": False, "mailboxId": "mbx-3",
                "threadId": "T1"},
    # Matches every question below about bob, and ann cannot open it: never counted, never unknown.
    "m-hidden": {"fromAddress": _BOB_MAIL, "fromDomain": "partner.example", "toAddresses": [_ANN_MAIL],
                 "ccAddresses": [], "recipientDomains": ["acme.com"], "hasAttachments": True, "isDraft": True,
                 "mailboxId": "mbx-1", "threadId": "T1"},
}
# A writer of the lists writes the partial mark beside them; m-bare, stored before its connector wrote any field, has none.
_MAIL_FIELDS = {name: {**fields, "recipientsPartial": False} if fields else fields for name, fields in _MAIL_FIELDS.items()}


async def _seed_mail_fields(g: Graph, fields_by_name: dict[str, dict[str, Any]] = _MAIL_FIELDS) -> None:
    def mail(name: str) -> MailRecord:
        connector = Connectors.GOOGLE_MAIL if name == "m-gmail" else JIRA
        return MailRecord(id=g.rid(name), org_id=g.org, external_record_id=g.rid(name), record_name=name,
                          origin=OriginTypes.CONNECTOR, connector_name=connector, connector_id=g.app(JIRA), version=1,
                          source_created_at=1, source_updated_at=1, extraction_status=ProgressStatus.COMPLETED.value,
                          indexing_status=ProgressStatus.COMPLETED.value, record_group_id=g.gid("jira"),
                          record_type=RecordType.MAIL, subject=f"About {name}")

    await _add_to_jira(g, [mail(n) for n in fields_by_name], {n for n in fields_by_name if n != "m-hidden"})
    for name, fields in fields_by_name.items():
        if fields:
            assert await g.graph.update_node(g.rid(name), C.MAILS.value, dict(fields)) is not False


async def _told(g: Graph, *where: dict[str, Any], **asked: Any) -> Any:  # noqa: ANN401 - the engine's result
    return await run_record_query(g.graph, _context(g), RecordQuery.model_validate({"where": list(where), "limit": 20, **asked}),
                                  window=2, deadline_seconds=120)


def _names(g: Graph, result: Any) -> list[str]:  # noqa: ANN401
    return sorted(row["record_id"].removeprefix(f"{g.org}-") for row in result.rows)


@every_start
async def test_the_mail_fields_are_read_from_the_mail_node_and_pruned_as_the_evaluator_decides(seeded: Graph) -> None:
    g = seeded
    await _seed_mail_fields(g)
    rows = await g.graph.get_record_query_rows(g.org, admitted=AdmittedIds.for_system_job(
        g.org, [g.rid(n) for n in _MAIL_FIELDS]), pushdown=Pushdown())
    by_key = {r["_key"].removeprefix(f"{g.org}-"): r for r in rows}
    for name, fields in _MAIL_FIELDS.items():
        # A mail written with no thread id stores an empty one, which composes no thread.
        part = {k: v for k, v in by_key[name]["mail"].items() if k != "subject" and v not in (None, "")}
        assert part == fields, name
    assert by_key["m-bare"]["mail"]["threadId"] in (None, "")

    # A known miss leaves the scan; an unknown (nothing stored, a Gmail record, a list at the cut) stays.
    keys, _ = await _scan(g, pushdown(RecordQuery.model_validate({"where": [{"field": "sender_domain", "in": ["Acme.com"]}]})))
    kept = {k.id.removeprefix(f"{g.org}-") for k in keys}
    assert {"m-ann", "m-bare", "m-gmail"} <= kept and not kept & {"m-bob", "m-other", "m-cut", "m-hidden"}
    involving = {"any_of": [{"field": "sender_address", "in": [_BOB_MAIL]}, {"field": "recipient_address", "in": [_BOB_MAIL]}]}
    keys, _ = await _scan(g, pushdown(RecordQuery.model_validate({"where": [involving]})))
    kept = {k.id.removeprefix(f"{g.org}-") for k in keys}
    assert {"m-ann", "m-bob", "m-cut", "m-bare", "m-gmail", "m-hidden"} <= kept and "m-other" not in kept
    assert not kept & {"t1", "t3"}

    told = await _told(g, {"field": "sender_domain", "in": ["ACME.com"]})
    assert (told.total, _names(g, told), told.unknown) == (1, ["m-ann"], {"sender_domain": 2})
    told = await _told(g, involving)
    assert (told.total, _names(g, told)) == (2, ["m-ann", "m-bob"])
    assert sum(told.unknown.values()) >= 3 and set(told.unknown) <= {"sender_address", "recipient_address"}
    told = await _told(g, {"field": "recipient_address", "in": ["zed@unlisted.example"]})
    assert told.total == 0 and told.unknown == {"recipient_address": 3}  # the cut list, the bare mail, Gmail
    # A cut To list may hide a domain too, though recipientDomains is short: one reader says so for every store.
    keys, _ = await _scan(g, pushdown(RecordQuery.model_validate({"where": [
        {"field": "recipient_domain", "in": ["nowhere.example"]}]})))
    kept = {k.id.removeprefix(f"{g.org}-") for k in keys}
    assert {"m-cut", "m-bare", "m-gmail"} <= kept and not kept & {"m-ann", "m-bob", "m-other", "m-no-thread"}
    told = await _told(g, {"field": "recipient_domain", "in": ["nowhere.example"]})
    assert told.total == 0 and told.unknown == {"recipient_domain": 3}  # the cut list, the bare mail, Gmail
    told = await _told(g, {"field": "has_attachment", "in": ["true"]})
    assert (told.total, _names(g, told), told.unknown) == (1, ["m-ann"], {"has_attachment": 2})
    keys, _ = await _scan(g, pushdown(RecordQuery.model_validate({"where": [{"field": "thread", "in": ["mbx-1:T1"]}]})))
    kept = {k.id.removeprefix(f"{g.org}-") for k in keys}
    assert {"m-ann", "m-no-thread", "m-other-box", "m-bare", "m-gmail"} <= kept and not kept & {"m-bob", "m-other", "m-cut"}
    told = await _told(g, {"field": "thread", "in": ["mbx-1:T1"]})
    assert (told.total, _names(g, told), told.unknown) == (1, ["m-ann"], {"thread": 4})
    told = await _told(g, {"field": "record_type", "in": ["MAIL"]}, {"field": "content_state", "in": ["draft"]})
    assert _names(g, told) == ["m-bob"]


_LISTED = {"fromAddress": _ANN_MAIL, "fromDomain": "acme.com", "toAddresses": [_BOB_MAIL], "ccAddresses": [],
           "recipientDomains": ["partner.example"], "hasAttachments": False, "isDraft": False, "mailboxId": "mbx-1",
           "threadId": "T7"}
# To or Cc named an entry that is not an address (marked), every entry parsed (clean), or the lists with no mark.
_PARTIAL_MAILS: dict[str, dict[str, Any]] = {
    "p-marked": {**_LISTED, "recipientsPartial": True},
    "p-clean": {**_LISTED, "recipientsPartial": False},
    "p-unmarked": dict(_LISTED),
}


@every_start
async def test_a_mail_whose_recipients_were_partly_parsed_is_unknown_for_a_recipient_it_lacks_on_every_backend(
        seeded: Graph) -> None:
    g = seeded
    await _seed_mail_fields(g, _PARTIAL_MAILS)
    rows = await g.graph.get_record_query_rows(g.org, admitted=AdmittedIds.for_system_job(
        g.org, [g.rid(n) for n in _PARTIAL_MAILS]), pushdown=Pushdown())
    marks = {r["_key"].removeprefix(f"{g.org}-"): r["mail"].get("recipientsPartial") for r in rows}
    assert marks == {"p-marked": True, "p-clean": False, "p-unmarked": None}

    for asked in ({"field": "recipient_address", "in": ["zed@unlisted.example"]},
                  {"field": "recipient_domain", "in": ["nowhere.example"]}):
        keys, _ = await _scan(g, pushdown(RecordQuery.model_validate({"where": [asked]})))
        kept = {k.id.removeprefix(f"{g.org}-") for k in keys}
        # Only the clean mail is a known miss; an unmarked list is read as partial, as a writer always writes the mark.
        assert {"p-marked", "p-unmarked"} <= kept and "p-clean" not in kept, asked
        told = await _told(g, asked)
        assert told.total == 0 and told.unknown == {asked["field"]: 2}, asked
    told = await _told(g, {"field": "recipient_address", "in": [_BOB_MAIL]})
    assert (told.total, _names(g, told), told.unknown) == (3, sorted(_PARTIAL_MAILS), {})


@every_start
async def test_a_reader_of_a_recipients_copy_never_reaches_the_senders_bcc(seeded: Graph) -> None:
    g = seeded
    secret = "secret.person@hidden.example"

    def mail(name: str, bcc: list[str]) -> MailRecord:
        return MailRecord(id=g.rid(name), org_id=g.org, external_record_id=g.rid(name), record_name=name,
                          origin=OriginTypes.CONNECTOR, connector_name=JIRA, connector_id=g.app(JIRA), version=1,
                          source_created_at=1, source_updated_at=1, extraction_status=ProgressStatus.COMPLETED.value,
                          indexing_status=ProgressStatus.COMPLETED.value, record_group_id=g.gid("jira"),
                          record_type=RecordType.MAIL, subject="Offer", to_emails=[_BOB_MAIL], bcc_emails=bcc)

    # The sender's copy holds Bcc and only its mailbox reads it; ann reads only the recipient's copy.
    await _add_to_jira(g, [mail("m-sent", [secret]), mail("m-received", [])], {"m-received"})
    fields = {"fromAddress": _ANN_MAIL, "fromDomain": "acme.com", "toAddresses": [_BOB_MAIL], "ccAddresses": [],
              "recipientDomains": ["partner.example"], "hasAttachments": False, "isDraft": False, "mailboxId": "mbx-1",
              "threadId": "T9", "recipientsPartial": False}
    for name in ("m-sent", "m-received"):
        await g.graph.update_node(g.rid(name), C.MAILS.value, dict(fields))

    mails = {"field": "record_type", "in": ["MAIL"]}
    answers = [
        await _told(g, mails, {"field": "recipient_address", "in": [secret]}),
        await _told(g, mails, {"field": "recipient_domain", "in": ["hidden.example"]}),
        await _told(g, mails, group_by={"field": "recipient_domain"}),
        await _told(g, mails, describe=["recipient_address", "recipient_domain", "MAIL"]),
        await _told(g, mails),
    ]
    assert [a.total for a in answers[:2]] == [0, 0] and not answers[0].unknown and not answers[1].unknown
    for answer in answers:
        text = json.dumps(answer.model_dump(mode="json"), default=str).lower()
        assert "secret.person" not in text and "hidden.example" not in text
    assert _names(g, answers[4]) == ["m-received"]


# What the Outlook connectors read of a mail, set on the record as they set it; the store gets it through the record's
# own write, as a sync writes it.
_OUTLOOK_READ: dict[str, Any] = {
    "from_address": _ANN_MAIL, "from_domain": "acme.com", "to_addresses": [_BOB_MAIL], "cc_addresses": [],
    "recipient_domains": ["partner.example"], "has_attachments": True, "is_draft": False, "received_at_timestamp": 1,
    "mailbox_id": "mbx-1", "recipients_partial": False,
}
_OUTLOOK_ASKED = [
    ("sender_address", "Ann <ANN@acme.com>", "zed@else.example"), ("sender_domain", "ACME.com", "else.example"),
    ("recipient_address", _BOB_MAIL, "zed@else.example"), ("recipient_domain", "partner.example", "else.example"),
    ("has_attachment", "true", "false"), ("thread", "mbx-1:T1", "mbx-1:T2"),
]


@every_start
async def test_an_outlook_mail_answers_each_mail_field_from_its_own_write_and_an_older_one_is_unknown_on_every_backend(
        seeded: Graph) -> None:
    g = seeded

    def mail(name: str, connector: Connectors, read: dict[str, Any]) -> MailRecord:
        return MailRecord(id=g.rid(name), org_id=g.org, external_record_id=g.rid(name), record_name=name,
                          origin=OriginTypes.CONNECTOR, connector_name=connector, connector_id=g.app(JIRA), version=1,
                          source_created_at=1, source_updated_at=1, extraction_status=ProgressStatus.COMPLETED.value,
                          indexing_status=ProgressStatus.COMPLETED.value, record_group_id=g.gid("jira"),
                          record_type=RecordType.MAIL, subject="Offer", thread_id="T1", **read)

    # o-old is the same mail as an earlier build stored it: no shared field. Gmail reads them but is no writer. The
    # personal connector reads no mailbox id, so its mail has no thread key.
    personal = {**_OUTLOOK_READ, "mailbox_id": None}
    names = {"o-new": (Connectors.OUTLOOK, _OUTLOOK_READ), "o-personal": (Connectors.OUTLOOK_INDIVIDUAL, personal),
             "o-old": (Connectors.OUTLOOK, {}), "o-gmail": (Connectors.GOOGLE_MAIL, _OUTLOOK_READ)}
    await _add_to_jira(g, [mail(n, c, r) for n, (c, r) in names.items()], set(names))

    rows = await g.graph.get_record_query_rows(g.org, admitted=AdmittedIds.for_system_job(
        g.org, [g.rid(n) for n in names]), pushdown=Pushdown())
    stored = {r["_key"].removeprefix(f"{g.org}-"): {k for k, v in r["mail"].items() if v not in (None, "")} for r in rows}
    written = {"fromAddress", "fromDomain", "toAddresses", "ccAddresses", "recipientDomains", "hasAttachments", "isDraft",
               "mailboxId", "recipientsPartial"}
    assert written <= stored["o-new"] and written - {"mailboxId"} == stored["o-personal"] & written
    assert not written & stored["o-old"] and not written & stored["o-gmail"]

    for name, asked, missed in _OUTLOOK_ASKED:
        hits = ["o-new"] if name == "thread" else ["o-new", "o-personal"]
        unknown = {name: 4 - len(hits)}
        told = await _told(g, {"field": name, "in": [asked]})
        assert (told.total, _names(g, told), told.unknown) == (len(hits), hits, unknown), name
        told = await _told(g, {"field": name, "in": [missed]})
        assert (told.total, told.unknown) == (0, unknown), name
        told = await _told(g, {"field": name, "missing": True})
        assert (told.total, told.unknown) == (0, unknown), name
    mails = {"field": "record_type", "in": ["MAIL"]}
    told = await _told(g, mails, {"field": "content_state", "in": ["current"]})
    assert _names(g, told) == ["o-new", "o-personal"]
    told = await _told(g, mails, {"field": "content_state", "in": ["draft"]})
    assert told.total == 0
    # The older mail and Gmail's hold no draft flag the query reads: their state is not known, so neither lacks it.
    told = await _told(g, mails, {"field": "content_state", "missing": True})
    assert (told.total, told.unknown) == (0, {"content_state": 2})
    told = await _told(g, mails, {"field": "content_state", "missing": False})
    assert (told.total, _names(g, told), told.unknown) == (2, ["o-new", "o-personal"], {"content_state": 2})


# ------------------------------------------------- Linear "No priority" rewrite

# Linear tickets as the connector stored them before "No priority" became no value: n0 holds UNKNOWN for priority 0,
# n1 a mapped priority, n2 none at all; nph is a stub holding UNKNOWN. zu is a Zendesk ticket holding UNKNOWN, which the
# rewrite must leave alone.
NO_PRIORITY_SPECS: dict[str, Spec] = {
    "n0": Spec("ticket", LINEAR, "linear", 3_600, 46_000, ticket=_ticket("OPEN", "Todo", "UNKNOWN")),
    "n1": Spec("ticket", LINEAR, "linear", 3_700, 47_000, ticket=_ticket("OPEN", "Todo", "HIGH")),
    "n2": Spec("ticket", LINEAR, "linear", 3_800, 48_000, ticket=_ticket("OPEN", "Todo", None)),
    "nph": Spec("ticket", LINEAR, "linear", 3_900, 49_000, ticket=_ticket("OPEN", "Todo", "UNKNOWN"), placeholder=True),
    "zu": Spec("ticket", ZENDESK, "child", 4_100, 51_000, ticket=_ticket("OPEN", "Open", "UNKNOWN")),
    # A Zendesk ticket without a priority as the connector stores it now: no value.
    "zn": Spec("ticket", ZENDESK, "child", 4_200, 52_000, ticket=_ticket("OPEN", "Open", None)),
}


class _FlagStore:
    """The config keys the rewrite reads and writes, in memory."""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    async def get_config(self, key: str, default: Any = None, use_cache: bool = False, **_: Any) -> Any:  # noqa: ANN401
        return self.values.get(key, default)

    async def set_config(self, key: str, value: Any, **_: Any) -> bool:  # noqa: ANN401
        self.values[key] = value
        return True


async def _seed_no_priority(g: Graph) -> None:
    await g.graph.batch_upsert_records([_record(g, name, spec) for name, spec in NO_PRIORITY_SPECS.items()])

    def edge(from_id: str, from_col: str, to_id: str, to_col: str, **attrs: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"from_id": from_id, "from_collection": from_col, "to_id": to_id, "to_collection": to_col,
                "createdAtTimestamp": 1, **attrs}

    links = [(g.rid(n), g.gid(s.group or "")) for n, s in NO_PRIORITY_SPECS.items()]
    await g.graph.batch_create_edges([edge(grp, C.RECORD_GROUPS.value, rec, C.RECORDS.value, relationshipType="PARENT_CHILD")
                                      for rec, grp in links], C.NODE_RELATIONS.value)
    await g.graph.batch_create_edges([edge(rec, C.RECORDS.value, grp, C.RECORD_GROUPS.value) for rec, grp in links],
                                     C.BELONGS_TO.value)
    await g.graph.batch_create_edges([edge(rec, C.RECORDS.value, grp, C.RECORD_GROUPS.value) for rec, grp in links],
                                     C.INHERIT_PERMISSIONS.value)
    await g.graph.batch_create_edges([
        edge(g.nid("ann"), C.USERS.value, g.rid(n), C.RECORDS.value, type="USER", role="READER") for n in NO_PRIORITY_SPECS
    ], C.PERMISSION.value)


async def _priorities(g: Graph, *names: str) -> dict[str, Any]:
    rows = await g.graph.get_record_query_rows(
        g.org, admitted=AdmittedIds.for_system_job(g.org, [g.rid(n) for n in names]), pushdown=Pushdown())
    return {r["_key"].removeprefix(f"{g.org}-"): (r["ticket"] or {}).get("priority") for r in rows}


async def _linear_issues(g: Graph, condition: dict[str, Any]) -> list[str]:
    result = await run_record_query(g.graph, _work_context(g), RecordQuery.model_validate(
        {"where": [{"field": "record_type", "in": ["issue"]}, condition], "limit": 50}), window=50)
    return sorted(r["record_id"].removeprefix(f"{g.org}-") for r in result.rows)


async def test_linear_no_priority_is_missing_after_the_rewrite_on_every_backend(seeded: Graph) -> None:
    from app.migrations.linear_no_priority_migration import (
        MIGRATION_FLAG_KEY,
        run_linear_no_priority_rewrite,
    )

    g = seeded
    await _seed_no_priority(g)
    assert await _linear_issues(g, {"field": "priority", "in": ["UNKNOWN"]}) == ["n0"]

    flags = _FlagStore()
    result = await run_linear_no_priority_rewrite(g.graph, flags, logger)
    assert result["success"] is True and result["cleared"] >= 2  # n0 and the stub; other orgs' Linear tickets may be cleared too
    assert flags.values[MIGRATION_FLAG_KEY]["done"] is True

    assert await _priorities(g, "n0", "n1", "n2", "nph", "zu") == {
        "n0": None, "n1": "HIGH", "n2": None, "nph": None, "zu": "UNKNOWN"}
    # w4 is a Linear ticket stored with no priority; the stub is never a result.
    assert await _linear_issues(g, {"field": "priority", "missing": True}) == ["n0", "n2", "w4"]
    assert await _linear_issues(g, {"field": "priority", "in": ["UNKNOWN"]}) == []

    # Done once: a second start reads the mark and writes nothing.
    assert await run_linear_no_priority_rewrite(g.graph, flags, logger) == {"success": True, "cleared": 0, "skipped": True}
    # Idempotent without the mark too: nothing is left holding UNKNOWN.
    again = await run_linear_no_priority_rewrite(g.graph, _FlagStore(), logger)
    assert again["success"] is True
    assert await _priorities(g, "n0", "zu") == {"n0": None, "zu": "UNKNOWN"}


async def test_a_linear_priority_set_back_to_no_priority_is_cleared_on_every_backend(seeded: Graph) -> None:
    g = seeded
    await _seed_no_priority(g)
    # What the connector writes when an issue's priority goes from High (2) to No priority (0).
    spec = NO_PRIORITY_SPECS["n1"]
    cleared = Spec(spec.kind, spec.connector, spec.group, spec.created, spec.updated + 1,
                   ticket={**(spec.ticket or {}), "priority": None})
    await g.graph.batch_upsert_records([_record(g, "n1", cleared)])
    assert await _priorities(g, "n1") == {"n1": None}
    assert "n1" in await _linear_issues(g, {"field": "priority", "missing": True})


async def test_a_zendesk_ticket_stored_with_unknown_priority_is_not_known_on_every_backend(seeded: Graph) -> None:
    """Zendesk stored UNKNOWN for a ticket without a priority and now stores none: zn is missing a priority, zu (the
    older form) is unknown for every priority condition, never a match, a miss or "none"."""
    g = seeded
    await _seed_no_priority(g)

    async def run(*conditions: dict[str, Any], **query: Any) -> Any:  # noqa: ANN401
        return await run_record_query(g.graph, _context(g), RecordQuery.model_validate(
            {"where": [{"field": "source", "in": ["ZENDESK"]}, *conditions], "limit": 50, **query}), window=50)

    def keys(result: Any) -> set[str]:  # noqa: ANN401
        return {r["record_id"].removeprefix(f"{g.org}-") for r in result.rows}

    missing = await run({"field": "priority", "missing": True})
    assert keys(missing) == {"zn"} and missing.unknown == {"priority": 1}
    present = await run({"field": "priority", "missing": False})
    assert not keys(present) & {"zn", "zu"} and present.unknown == {"priority": 1}
    for wanted in (["UNKNOWN"], ["LOW"]):
        told = await run({"field": "priority", "in": wanted})
        assert not keys(told) & {"zn", "zu"} and told.unknown == {"priority": 1}

    grouped = await run(group_by={"field": "priority"})
    assert "UNKNOWN" not in {grp.key for grp in grouped.groups}
    assert [(grp.label, grp.count) for grp in grouped.unassigned] == [
        ("(no priority)", 1), ("unknown (priority not stored)", 1)]
