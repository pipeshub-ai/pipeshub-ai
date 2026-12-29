"""The generated worlds of ``tests/unit/modules/retrieval/record_query_reference/world.py`` written to PostgreSQL through the provider, one org a world, so that the record query's
answers over the real store and the real access check can be held against the reference. Only the ids of the org differ from the reference's: every org may hold the same ones."""
from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any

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
from tests.unit.modules.retrieval.record_query_reference import world as w
from tests.unit.modules.retrieval.record_query_reference.memory_store import APP_NAMES

if TYPE_CHECKING:
    from tests.integration.graph_db.postgres.pg_support import OrgBound

APPS, USERS, GROUPS, FOLDERS, RECORDS = C.APPS.value, C.USERS.value, C.GROUPS.value, C.RECORD_GROUPS.value, C.RECORDS.value


def _edge(from_id: str, from_col: str, to_id: str, to_col: str, **props: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"from_id": from_id, "from_collection": from_col, "to_id": to_id, "to_collection": to_col, "createdAtTimestamp": 1, **props}


def _grant(principal: str, target: str, collection: str) -> dict[str, Any]:
    group = principal.startswith("g-")
    return _edge(principal, GROUPS if group else USERS, target, collection, type="GROUP" if group else "USER", role="READER")


def _record(r: w.Record, org: str) -> Record:
    base: dict[str, Any] = {
        "id": r.id, "org_id": org, "external_record_id": r.id, "record_name": r.name, "origin": OriginTypes.CONNECTOR, "connector_name": Connectors.JIRA,
        "connector_id": r.app, "version": 1, "source_created_at": r.updated, "source_updated_at": r.updated, "record_group_id": r.container,
        "extraction_status": ProgressStatus.COMPLETED.value, "indexing_status": ProgressStatus.COMPLETED.value,
    }
    if r.kind == "FILE":
        return FileRecord(**base, record_type=RecordType.FILE, is_file=True)
    if r.kind == "MAIL":
        return MailRecord(**base, record_type=RecordType.MAIL, subject=r.name)
    if r.kind == "COMMENT":
        return CommentRecord(**base, record_type=RecordType.COMMENT, author_source_id="someone")
    due = None if r.due is None else int(dt.datetime.combine(r.due, r.due_time or dt.time(), tzinfo=dt.UTC).timestamp() * 1000)
    return TicketRecord(**base, record_type=RecordType.TICKET, status=r.status, source_status=str(r.status).title(), priority=r.priority, labels=list(r.labels),
                        story_points=r.points, state_category=r.category, due_date=due)


async def load(graph: OrgBound, records: list[w.Record]) -> None:
    """The askers and their groups, the apps, the containers with their grants and breaks, and ``records`` with theirs. A nested group is written as a connector writes it: its members
    are members of the group above too."""
    org = graph.org
    await graph.batch_upsert_nodes([
        {"id": app, "orgId": org, "name": name, "type": Connectors.JIRA.value, "appGroup": Connectors.JIRA.value, "scope": "team", "isActive": True,
         "permissionModel": "APP_LEVEL" if app in w.APP_LEVEL_APPS else "RECORD_LEVEL", "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for app, name in APP_NAMES.items()], APPS)
    await graph.batch_upsert_nodes([
        {"id": u, "userId": u, "orgId": org, "email": email, "fullName": u.removeprefix("u-").title(), "isActive": True} for u, email in w.EMAILS.items()], USERS)
    groups = sorted({g for u in w.EMAILS for g in w.principals(u) - {u}} | {g for c in w.CONTAINERS.values() for g in c.grants if g.startswith("g-")})
    await graph.batch_upsert_nodes([{"id": g, "orgId": org, "name": g, "externalGroupId": g, "connectorId": w.RECORD_LEVEL_APP} for g in groups], GROUPS)
    await graph.batch_create_edges([_edge(u, USERS, g, GROUPS, type="USER", role="READER") for u in w.EMAILS for g in sorted(w.principals(u) - {u})], C.PERMISSION.value)
    await graph.batch_create_edges([_edge(u, USERS, app, APPS, syncState="COMPLETED", lastSyncUpdate=1)
                                    for u in w.ASKERS for app in sorted({w.RECORD_LEVEL_APP, *w.APP_GRANTS[u]})], C.USER_APP_RELATION.value)
    await graph.batch_upsert_nodes([
        {"id": c, "orgId": org, "groupName": c, "groupType": "PROJECT", "connectorName": Connectors.JIRA.value, "connectorId": w.CONTAINER_APPS.get(c, w.RECORD_LEVEL_APP),
         "externalGroupId": c, "createdAtTimestamp": 1} for c in w.CONTAINERS], FOLDERS)
    await graph.batch_upsert_records([_record(r, org) for r in records])
    above = [(c.id, FOLDERS, c.parent or w.CONTAINER_APPS.get(c.id, w.RECORD_LEVEL_APP), FOLDERS if c.parent else APPS) for c in w.CONTAINERS.values()]
    above += [(r.id, RECORDS, r.container, FOLDERS) for r in records]
    await graph.batch_create_edges([_edge(p, pc, i, ic, relationshipType="PARENT_CHILD") for i, ic, p, pc in above]
                                   + [_edge(r.parent, RECORDS, r.id, RECORDS, relationshipType="PARENT_CHILD") for r in records if r.parent], C.NODE_RELATIONS.value)
    await graph.batch_create_edges([_edge(i, ic, p, pc) for i, ic, p, pc in above], C.BELONGS_TO.value)
    await graph.batch_create_edges([_edge(c.id, FOLDERS, c.parent, FOLDERS) for c in w.CONTAINERS.values() if c.parent and c.inherits]
                                   + [_edge(r.id, RECORDS, r.container, FOLDERS) for r in records if r.inherits], C.INHERIT_PERMISSIONS.value)
    await graph.batch_create_edges([_grant(p, c.id, FOLDERS) for c in w.CONTAINERS.values() for p in sorted(c.grants)]
                                   + [_grant(p, r.id, RECORDS) for r in records for p in sorted(r.direct)], C.PERMISSION.value)
    strangers = sorted({p["id"] for r in records for p in r.people} - set(w.EMAILS))
    if strangers:
        await graph.batch_upsert_nodes([{"id": p, "orgId": org, "fullName": p, "email": f"{p}@outside.test"} for p in strangers], C.PEOPLE.value)
    await graph.batch_create_entity_relations([
        {"_from": f"{RECORDS}/{r.id}", "_to": f"{C.PEOPLE.value if p['id'] in strangers else USERS}/{p['id']}", "edgeType": p["role"], "createdAtTimestamp": 1}
        for r in records for p in r.people])


def carried(records: list[w.Record]) -> dict[str, frozenset[str]]:
    """The record types and roles each app's records hold."""
    return {app: frozenset(f"{r.kind}:{p['role']}" for r in records if r.app == app for p in r.people) for app in APP_NAMES}


async def backfill_carriers(graph: OrgBound) -> dict[str, frozenset[str] | None]:
    """Every app's set after a backfill of a few records at a time."""
    for app in APP_NAMES:
        while not await graph.backfill_role_carriers(graph.org, app, limit=7):
            pass
    return await graph.get_role_carriers(graph.org, sorted(APP_NAMES))


async def every_role_is_kept(graph: OrgBound) -> None:
    """As the reference reads a source: any ticket of any app can have an assignee and a reporter, so one without has none, also where no ticket of the world has one."""
    await graph._q(lambda tx: tx.execute("UPDATE graph.nodes SET doc = jsonb_set(doc, '{roleCarriers}', $2::jsonb) WHERE org_id = $1 AND coll = 'apps'", graph.org,
                                         f'["TICKET:{w.ASSIGNEE}", "TICKET:{w.REPORTER}"]'), None, write=True)
