"""Thirty tickets for the dashboards journeys, written to the stack's graph in two places: a collection that both people
can open, and a project of a company-wide source that only the member reaches.

    python /e2e/pyrun.py /e2e/seed_dashboards.py seed  <orgId> <adminUserId> <memberUserId>
    python /e2e/pyrun.py /e2e/seed_dashboards.py check <orgId> <adminUserId> <memberUserId>

Runs in the app container after ``seed.py dashboards`` made the second person. ``seed`` writes and prints one JSON object:
a dashboard definition and what each of the two must read on it. ``check`` reads the graph back, asks the product's own
access check what each may open, and fails the lane when the tickets are not what this file says: a broken seed then fails
as a seed, not as a dashboard.

**How an account is a person of a source.** A user node holds the id of the Node account in ``userId`` and an id of its own.
A connector that knows a ticket's assignee by the email of an account draws the person edge (``ASSIGNED_TO``) from the
ticket to that user node, not to a node of its own. "Me" on a dashboard is that user node, found by the session's account
id. So the edges here go to the nodes the platform made for the two accounts, which are waited for: they are written from
Node's event a moment after an account is made.

**Why these two.** On this stack the connector service sets ``accessLimit: CREATOR`` on a company-wide source within minutes,
so whatever such a source holds can be opened by the person who added it alone. The source here is therefore the member's
and carries that setting from the start, and what both can open lies in a collection, which its owner shares in the product
itself.

The expected numbers are counted here from the table below in plain Python. No query of the product takes part in them.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import json
import logging
import sys
import time
import uuid
from collections import Counter
from typing import Any, Final

from app.agents.actions.knowledge_graph.ops.entity_filters import (
    load_entity_access_context,
)
from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.arangodb import (
    AccessLimit,
    AppGroups,
    Connectors,
    ConnectorScopes,
    OriginTypes,
    PermissionModel,
    ProgressStatus,
)
from app.core import org_context
from app.harness.assembly.services import HarnessServices
from app.models.entities import RecordType, TicketRecord
from app.models.work_state import state_category_of
from app.modules.retrieval.entity_permissions import admitted_node_ids

TICKETS: Final = 30
# The last eight lie in a project that only the member can open.
OPEN_TO_BOTH: Final = 22
PRIORITIES: Final = ("HIGHEST", "HIGH", "MEDIUM", "LOW")
STATUSES: Final = ("OPEN", "IN_PROGRESS", "OPEN", "DONE")
UNFINISHED: Final = ("not_started", "in_progress", "open")
USER_SYNC_WAIT_S: Final = 90
HIDDEN: Final = "Quasar relaunch"


@dataclasses.dataclass(frozen=True)
class Ticket:
    number: int
    today: dt.date

    @property
    def hidden(self) -> bool:
        return self.number >= OPEN_TO_BOTH

    @property
    def title(self) -> str:
        return f"{HIDDEN if self.hidden else 'Payments'} ticket {self.number:02d}"

    @property
    def assignee(self) -> str | None:
        """Some tickets of the hidden project are the admin's own, who cannot open them: those count for nobody but the
        member."""
        return ("member", "admin", None)[self.number % 3]

    @property
    def priority(self) -> str:
        return PRIORITIES[self.number % 4]

    @property
    def status(self) -> str:
        return STATUSES[self.number % 4]

    @property
    def points(self) -> int | None:
        return None if self.number % 5 == 0 else self.number % 5

    @property
    def due(self) -> dt.date | None:
        """None only in the project, whose source says so by storing none. What was uploaded stores no due date of its own, so
        a missing one there is not known, and a count over it is rightly "at least"."""
        if self.hidden and self.number % 7 == 0:
            return None
        return self.today + dt.timedelta(days=(self.number % 7 or 7) * 3 - 10)

    @property
    def created(self) -> dt.datetime:
        """The 15th of one of the last five months, so that no zone moves it into another."""
        months = self.today.year * 12 + self.today.month - 1 - self.number % 5 - 1
        return dt.datetime(months // 12, months % 12 + 1, 15, 12, tzinfo=dt.UTC)

    @property
    def overdue(self) -> bool:
        return self.due is not None and self.due < self.today and state_category_of(self.status, None) in UNFINISHED


def table() -> list[Ticket]:
    today = dt.datetime.now(dt.UTC).date()
    return [Ticket(n, today) for n in range(TICKETS)]


def ms(at: dt.datetime) -> int:
    return int(at.timestamp() * 1000)


@dataclasses.dataclass(frozen=True)
class Names:
    org: str

    def source(self, *, hidden: bool) -> str:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{self.org}/dashboards/{'hidden' if hidden else 'payments'}"))

    @property
    def project(self) -> str:
        """The container of the tickets only the member can open."""
        return f"{self.org}-dash-project"

    def record(self, ticket: Ticket) -> str:
        return self._ticket(ticket.number)

    @property
    def epic(self) -> str:
        """The first of the tickets only the member can open; the others of that project are its children."""
        return self._ticket(OPEN_TO_BOTH)

    def _ticket(self, number: int) -> str:
        return f"{self.org}-dash-t{number:02d}"


def definition(names: Names) -> dict[str, Any]:
    tickets = {"field": "record_type", "in": ["TICKET"]}
    return {
        "schemaVersion": 1, "title": "Our tickets", "layout": "grid", "timezone": "viewer", "weekStartsOn": "monday",
        "refreshSeconds": 300,
        "queries": {
            "all": {"where": [tickets]},
            "mine": {"where": [
                tickets, {"person": {"role": "assignee", "is": "me"}}, {"field": "due", "to": "today-1d"},
                {"field": "state_category", "in": list(UNFINISHED)}]},
            "project": {"where": [tickets, {"container": {"ids": [names.project]}}]},
            "missing": {"where": [tickets, {"container": {"ids": [f"{names.org}-dash-never-made"]}}]},
            "quasar": {"where": [tickets, {"parent": {"ids": [names.epic]}}]},
        },
        "tiles": [
            {"type": "number", "title": "All tickets", "width": "third", "query": "all"},
            {"type": "number", "title": "My overdue tickets", "width": "third", "query": "mine"},
            {"type": "number", "title": "Points", "width": "third", "query": "all", "measure": {"op": "sum", "field": "points"}},
            {"type": "bar", "title": "By priority", "width": "half", "query": "all", "group_by": {"field": "priority"}},
            {"type": "line", "title": "Created", "width": "half", "query": "all", "group_by": {"month": "created"}},
            {"type": "table", "title": "What I have to do", "width": "full", "query": "mine",
             "columns": ["title", "priority", "due"], "sort": "due asc", "rows": 25},
            {"type": "number", "title": "Under one ticket", "width": "third", "query": "quasar"},
            {"type": "number", "title": "In one project", "width": "third", "query": "project"},
            {"type": "number", "title": "In a project that never was", "width": "third", "query": "missing"},
        ],
    }


def expected(tickets: list[Ticket], person: str) -> dict[str, Any]:
    seen = [t for t in tickets if person == "member" or not t.hidden]
    mine = [t for t in seen if t.assignee == person and t.overdue]
    return {
        "all": len(seen),
        "mine": len(mine),
        "points": sum(t.points or 0 for t in seen),
        "byPriority": dict(Counter(t.priority for t in seen)),
        "byMonth": dict(Counter(f"{t.created:%Y-%m}" for t in seen)),
        "myTitles": sorted(t.title for t in mine),
        # None: the page must say that there is nothing the person can open, and no number.
        "inOneProject": sum(t.hidden for t in tickets) if person == "member" else None,
        "underOneTicket": sum(t.hidden for t in tickets) - 1 if person == "member" else None,
    }


async def user_key(graph: Any, user_id: str) -> str:  # noqa: ANN401
    deadline = time.monotonic() + USER_SYNC_WAIT_S
    while True:
        user = await graph.get_user_by_user_id(user_id)
        if key := (user or {}).get("id") or (user or {}).get("_key"):
            return str(key)
        if time.monotonic() > deadline:
            raise SystemExit("an account has no user node in the graph")
        await asyncio.sleep(2)


async def write(  # noqa: PLR0913 - what is written, for whom
    graph: Any, names: Names, people: dict[str, str], accounts: dict[str, str], tickets: list[Ticket],  # noqa: ANN401
) -> None:
    org, now, kb, jira = names.org, ms(dt.datetime.now(dt.UTC)), Connectors.KNOWLEDGE_BASE, Connectors.JIRA
    shared, limited = names.source(hidden=False), names.source(hidden=True)
    done = ProgressStatus.COMPLETED.value

    def edge(source: str, kind: C, target: str, target_kind: C, **facts: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"from_id": source, "from_collection": kind.value, "to_id": target, "to_collection": target_kind.value,
                "createdAtTimestamp": now, **facts}

    both = {"orgId": org, "isActive": True, "isConfigured": True, "createdAtTimestamp": now, "updatedAtTimestamp": now}
    await graph.batch_upsert_nodes([
        # As KnowledgeBaseService.create_knowledge_base writes one.
        {**both, "id": shared, "name": "Payments", "createdBy": accounts["admin"], "type": kb.value,
         "appGroup": AppGroups.LOCAL_STORAGE.value,
         "authType": "NONE", "scope": ConnectorScopes.PERSONAL.value, "isAgentActive": True, "isAuthenticated": True,
         "vectorMembershipBackfilled": True, "hideConnector": True, "isHidden": False},
        # As a sync leaves a source, with the setting the header speaks of.
        {**both, "id": limited, "name": "Jira", "type": jira.value, "appGroup": jira.value, "scope": ConnectorScopes.TEAM.value,
         "createdBy": accounts["member"], "accessLimit": AccessLimit.CREATOR.value,
         "permissionModel": PermissionModel.RECORD_LEVEL.value, "lastSyncFinishedAtTimestamp": now},
    ], C.APPS.value)
    await graph.batch_upsert_nodes([
        {"id": names.project, "orgId": org, "groupName": HIDDEN, "groupType": "PROJECT", "connectorName": jira.value,
         "connectorId": limited, "externalGroupId": names.project, "createdAtTimestamp": now, "updatedAtTimestamp": now},
    ], C.RECORD_GROUPS.value)
    await graph.batch_upsert_records([TicketRecord(
        id=names.record(t), org_id=org, external_record_id=names.record(t), record_name=t.title, record_type=RecordType.TICKET,
        connector_id=names.source(hidden=t.hidden), version=1,
        origin=OriginTypes.CONNECTOR if t.hidden else OriginTypes.UPLOAD, connector_name=jira if t.hidden else kb,
        record_group_id=names.project if t.hidden else None,
        source_created_at=ms(t.created), source_updated_at=ms(t.created), weburl=f"https://tracker.example.test/{t.number}",
        extraction_status=done, indexing_status=done, status=t.status, source_status=t.status.replace("_", " ").title(),
        state_category=state_category_of(t.status, None), priority=t.priority, story_points=t.points,
        due_date=None if t.due is None else ms(dt.datetime.combine(t.due, dt.time(12), tzinfo=dt.UTC)),
    ) for t in tickets])

    R, A, G = C.RECORDS, C.APPS, C.RECORD_GROUPS
    # What each lies in: the collection itself, or the project; there the epic holds the others.
    homes = {True: (names.project, G), False: (shared, A)}
    inside = [(names.project, G, limited, A), *((names.record(t), R, *homes[t.hidden]) for t in tickets)]
    above = [(names.epic, R, key) if home == names.project and key != names.epic else (home, home_kind, key)
             for key, kind, home, home_kind in inside if kind is R]
    await graph.batch_create_edges(
        [edge(limited, A, names.project, G, relationshipType="PARENT_CHILD"),
         *(edge(up, kind, key, R, relationshipType="PARENT_CHILD") for up, kind, key in above)], C.NODE_RELATIONS.value)
    await graph.batch_create_edges([edge(*pair) for pair in inside], C.BELONGS_TO.value)
    # A record inherits from what is directly above it.
    await graph.batch_create_edges([edge(key, R, up, kind) for up, kind, key in above], C.INHERIT_PERMISSIONS.value)
    await graph.batch_create_edges([edge(org, C.ORGS, app, A) for app in (shared, limited)], C.ORG_APP_RELATION.value)
    await graph.batch_create_edges(
        [edge(person, C.USERS, app, A, syncState="COMPLETED", lastSyncUpdate=now) for person in people.values()
         for app in (shared, limited)], C.USER_APP_RELATION.value)
    may_read = [(people["admin"], "OWNER", shared, A), (people["member"], "READER", shared, A),
                (people["member"], "READER", names.project, G)]
    await graph.batch_create_edges(
        [edge(person, C.USERS, what, kind, role=role, type="USER") for person, role, what, kind in may_read], C.PERMISSION.value)
    await graph.batch_create_entity_relations([
        {"_from": f"{R.value}/{names.record(t)}", "_to": f"{C.USERS.value}/{people[t.assignee]}", "edgeType": "ASSIGNED_TO",
         "createdAtTimestamp": now} for t in tickets if t.assignee])
    for app in (shared, limited):
        while not await graph.backfill_role_carriers(org, app):
            pass


async def check(services: HarnessServices, graph: Any, names: Names, accounts: dict[str, str],  # noqa: ANN401
                tickets: list[Ticket]) -> list[str]:
    """What is wrong with the tickets as they are stored; empty when nothing is."""
    ids = {names.record(t): t for t in tickets}
    stored = await graph.get_nodes_by_field_in(
        C.RECORDS.value, "connectorId", [names.source(hidden=h) for h in (False, True)],
        return_fields=["id", "recordName"], raise_on_error=True)
    wrong = [] if {r["id"] for r in stored} == set(ids) else [f"{len(stored)} tickets are stored, not {len(ids)}"]
    for person, user_id in accounts.items():
        context = await load_entity_access_context({
            "org_id": names.org, "user_id": user_id, "graph_provider": graph, "config_service": services.config_service(),
            "filters": {}})
        may = await admitted_node_ids(graph, context, ids)
        should = {key for key, t in ids.items() if person == "member" or not t.hidden}
        if may != should:
            wrong.append(f"the {person} can open {len(may)} tickets, not {len(should)}")
    return wrong


async def run(act: str, services: HarnessServices, graph: Any, org: str, accounts: dict[str, str]) -> str:  # noqa: ANN401
    """What to print. Every graph call says which organization it is for, as a service's own calls do."""
    names, tickets = Names(org), table()
    with org_context.for_org(org, job="dashboards_seed"):
        if act == "seed":
            people = {person: await user_key(graph, user_id) for person, user_id in accounts.items()}
            await write(graph, names, people, accounts, tickets)
            return json.dumps({"definition": definition(names), "hidden": HIDDEN, "shared": names.source(hidden=False),
                               "expected": {person: expected(tickets, person) for person in accounts}})
        if wrong := await check(services, graph, names, accounts, tickets):
            raise SystemExit("the dashboards seed is broken: " + "; ".join(wrong))
        return f"dashboards seed: {TICKETS} tickets, {OPEN_TO_BOTH} open to both, the project {HIDDEN!r} to one person"


async def main(act: str, org: str, admin: str, member: str) -> None:
    logging.disable(logging.INFO)
    services = HarnessServices()
    graph = await services.graph_provider()
    try:
        said = await run(act, services, graph, org, {"admin": admin, "member": member})
    finally:
        await graph.disconnect()
    # On a line of its own: the services may write to the same stream.
    print("\n" + said)


if __name__ == "__main__":
    if len(sys.argv) != 5 or sys.argv[1] not in ("seed", "check"):
        raise SystemExit("usage: seed_dashboards.py seed|check <orgId> <adminUserId> <memberUserId>")
    asyncio.run(main(*sys.argv[1:]))
