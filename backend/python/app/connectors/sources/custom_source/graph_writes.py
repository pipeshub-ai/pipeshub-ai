"""Nodes and links of a custom source, written inside the caller's open transaction.

Everything goes through ``GraphTransactionStore``. A write that would have to be
skipped raises, so the whole transaction rolls back. A node without an access
write is closed. Each function answers whether access got narrower.

There is one grant edge per principal and entry, carrying one ``pushAddress``.

The caller, inside the same transaction and in this order: claims the entry's
ledger row, raises the source's counter, and only then calls this module; after
the counter it checks that each parent is live and still in the child's container.
Without the claim two writes of one entry overwrite each other; without the
counter a child can keep inheriting from a parent that is moving away.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import NamedTuple

from app.config.constants.arangodb import (
    RECORD_TYPE_COLLECTION_MAPPING,
    UNSEARCHABLE_STATUSES,
    AccessRule,
    CollectionNames,
    EntityOrigin,
    EntityRelations,
    PermissionModel,
    ProgressStatus,
    RecordRelations,
)
from app.connectors.core.base.data_processor.record_links import link_target
from app.connectors.core.base.data_processor.record_people import SINGLE_PERSON_EDGES
from app.connectors.core.base.data_store.graph_data_store import GraphTransactionStore
from app.connectors.sources.custom_source.model import (
    AccessWrite,
    Entity,
    Grant,
    lower_address,
)
from app.connectors.utils.value_mapper import ValueMapper
from app.models.entities import (
    AppUserGroup,
    CodeFileRecord,
    CommentRecord,
    DealRecord,
    DeliveryStatus,
    FileRecord,
    MailRecord,
    MeetingRecord,
    MessageRecord,
    Person,
    Priority,
    ProductRecord,
    ProjectRecord,
    PullRequestRecord,
    Record,
    RecordGroup,
    RecordType,
    SQLTableRecord,
    TicketRecord,
    WebpageRecord,
)
from app.modules.attributes.time_values import to_ms
from app.services.graph_db.common.push_door import is_custom_source
from app.utils.time_conversion import get_epoch_timestamp_in_ms

RECORDS = CollectionNames.RECORDS.value
GROUPS = CollectionNames.GROUPS.value
RECORD_GROUPS = CollectionNames.RECORD_GROUPS.value
APPS = CollectionNames.APPS.value
USERS = CollectionNames.USERS.value
PEOPLE = CollectionNames.PEOPLE.value
ORGS = CollectionNames.ORGS.value
PERMISSION = CollectionNames.PERMISSION.value
BELONGS_TO = CollectionNames.BELONGS_TO.value
INHERIT = CollectionNames.INHERIT_PERMISSIONS.value
HIERARCHY = CollectionNames.NODE_RELATIONS.value
ENTITY_RELATIONS = CollectionNames.ENTITY_RELATIONS.value
_VALUES = ValueMapper()

COLLECTION: dict[Entity, str] = {"item": RECORDS, "container": RECORD_GROUPS, "group": GROUPS}
# Children of a moved item cut in one transaction; more is a job's work.
MAX_CUT_CHILDREN = 1_000


class GraphWriteRefused(RuntimeError):
    """Nothing may be committed."""


@dataclass(frozen=True)
class Node:
    org_id: str
    connector_id: str
    entity: Entity
    id: str

    @property
    def collection(self) -> str:
        return COLLECTION[self.entity]


@dataclass(frozen=True)
class Holder:
    """Whoever a grant goes to. ``grant`` is what was asked for (the address as
    stored); the node is the one that holds it now."""

    grant: Grant
    node_id: str
    collection: str


class AccessChange(NamedTuple):
    narrowed: bool
    # Addresses this write overwrote on the entry's edges: asked for, no longer recorded.
    replaced: tuple[str, ...] = ()


# ---------------------------------------------------------------- reading


async def _stored(tx: GraphTransactionStore, collection: str, ids: Sequence[str]) -> dict[str, dict]:
    found = await tx.get_nodes_by_field_in(collection, "_key", sorted(set(ids)), None, raise_on_error=True)
    return {str(doc.get("_key") or doc.get("id")): doc for doc in found or []}


async def _owned(tx: GraphTransactionStore, node: Node, collection: str, node_id: str) -> dict | None:
    """The stored document, refused when it is not this source's."""
    doc = (await _stored(tx, collection, [node_id])).get(node_id)
    if doc is not None and (doc.get("orgId"), doc.get("connectorId")) != (node.org_id, node.connector_id):
        raise GraphWriteRefused(f"{collection}/{node_id} belongs to another source")
    return doc


async def _require_source(tx: GraphTransactionStore, node: Node) -> None:
    doc = (await _stored(tx, APPS, [node.connector_id])).get(node.connector_id)
    if doc is None or doc.get("orgId") != node.org_id:
        raise GraphWriteRefused(f"{APPS}/{node.connector_id} is not a source of this organization")


async def _require(tx: GraphTransactionStore, node: Node, collection: str, node_id: str) -> None:
    if await _owned(tx, node, collection, node_id) is None:
        raise GraphWriteRefused(f"{collection}/{node_id} is not stored")


def _end(edge: dict, side: str) -> tuple[str, str]:
    """(collection, id) of one end; ArangoDB answers ``_from``, the others ``from_id``."""
    if f"{side}_id" in edge:
        return edge[f"{side}_collection"], edge[f"{side}_id"]
    collection, _, key = edge[f"_{side}"].partition("/")
    return collection, key


async def _incoming(tx: GraphTransactionStore, collection: str, node_id: str, edges: str) -> list[dict]:
    return await tx.get_edges_to_node(f"{collection}/{node_id}", edges, raise_on_error=True)


async def _outgoing(tx: GraphTransactionStore, collection: str, node_id: str, edges: str) -> list[dict]:
    return await tx.get_edges_from_node(f"{collection}/{node_id}", edges, raise_on_error=True)


# ---------------------------------------------------------------- places


def _edge(source: tuple[str, str], target: tuple[str, str], **more: object) -> dict:
    now = get_epoch_timestamp_in_ms()
    return {
        "from_collection": source[0], "from_id": source[1],
        "to_collection": target[0], "to_id": target[1],
        "createdAtTimestamp": now, "updatedAtTimestamp": now, **more,
    }


async def _drop(tx: GraphTransactionStore, source: tuple[str, str], target: tuple[str, str], edges: str) -> None:
    await tx.delete_edge(source[1], source[0], target[1], target[0], edges)


async def _place(
    tx: GraphTransactionStore, node: Node, filed_in: tuple[str, str], parent: tuple[str, str] | None,
) -> bool:
    """File the node and link it below its parent, else below its place. Access is
    read up these links, so a node with a parent keeps the place's link too while
    it inherits from the place. Inheritance from a place that is left goes with
    it: True when there was any."""
    me = (node.collection, node.id)
    lost = False
    for edge in await _outgoing(tx, *me, BELONGS_TO):
        old = _end(edge, "to")
        if old[0] in (RECORD_GROUPS, APPS) and old != filed_in:
            await _drop(tx, me, old, BELONGS_TO)
    await tx.batch_create_edges(
        [_edge(me, filed_in), _edge(me, (ORGS, node.org_id), entityType="ORGANIZATION")], BELONGS_TO
    )
    parent_child = RecordRelations.PARENT_CHILD.value
    inherited = {_end(e, "to") for e in await _outgoing(tx, *me, INHERIT)}
    above = [filed_in] if parent is None else [filed_in, parent]
    keep = above if parent is None or filed_in in inherited else [parent]
    for edge in await _incoming(tx, *me, HIERARCHY):
        old = _end(edge, "from")
        if edge.get("relationshipType") == parent_child and old not in keep:
            await _drop(tx, old, me, HIERARCHY)
    await tx.batch_create_edges([_edge(a, me, relationshipType=parent_child) for a in keep], HIERARCHY)
    for edge in await _outgoing(tx, *me, INHERIT):
        source = _end(edge, "to")
        if source not in above:
            await _drop(tx, me, source, INHERIT)
            lost = True
    return lost


def _closed_or_stored(doc: dict | None) -> AccessRule:
    return AccessRule(doc["accessRule"]) if doc and doc.get("accessRule") else AccessRule.PARENT_AND_GRANT


async def put_item(
    tx: GraphTransactionStore, record: Record, *, container_id: str | None, parent_id: str | None,
) -> bool:
    """Write the record and its place. The stored access rule is kept; a new
    record stays closed until ``replace_access``. The container and the parent
    must be stored (write their stand-ins first)."""
    node = Node(record.org_id, record.connector_id, "item", record.id)
    await _require_source(tx, node)
    stored = await _owned(tx, node, RECORDS, record.id)
    if stored and stored.get("isDeleted"):
        raise GraphWriteRefused(f"{RECORDS}/{record.id} is in the trash")
    if container_id is not None:
        await _require(tx, node, RECORD_GROUPS, container_id)
    if parent_id is not None:
        await _require(tx, node, RECORDS, parent_id)
    record.record_group_id = container_id
    record.access_rule = _closed_or_stored(stored)
    # An item whose type changed leaves the other type's node behind.
    was = stored and RECORD_TYPE_COLLECTION_MAPPING.get(stored.get("recordType"))
    if was and was != RECORD_TYPE_COLLECTION_MAPPING.get(record.record_type.value):
        await tx.delete_nodes_and_edges([record.id], was)
    await tx.batch_upsert_records([record])
    await _require(tx, node, RECORDS, record.id)
    filed_in = (RECORD_GROUPS, container_id) if container_id else (APPS, node.connector_id)
    return await _place(tx, node, filed_in, (RECORDS, parent_id) if parent_id else None)


async def put_container(tx: GraphTransactionStore, group: RecordGroup, *, parent_id: str | None) -> bool:
    node = Node(group.org_id, group.connector_id, "container", group.id)
    # It would let every reader of the container read everything in it.
    if group.permission_model == PermissionModel.RECORD_GROUP_LEVEL:
        raise GraphWriteRefused("a container never carries its access for what is in it")
    await _require_source(tx, node)
    stored = await _owned(tx, node, RECORD_GROUPS, group.id)
    if parent_id is not None:
        await _require(tx, node, RECORD_GROUPS, parent_id)
    group.parent_record_group_id = parent_id
    group.access_rule = _closed_or_stored(stored)
    await tx.batch_upsert_record_groups([group])
    await _require(tx, node, RECORD_GROUPS, group.id)
    above = (RECORD_GROUPS, parent_id) if parent_id else (APPS, node.connector_id)
    return await _place(tx, node, above, None)


async def put_group_node(tx: GraphTransactionStore, group: AppUserGroup) -> bool:
    """A group of the source; its members are written by ``replace_access``."""
    node = Node(group.org_id, group.connector_id, "group", group.id)
    await _require_source(tx, node)
    await _owned(tx, node, GROUPS, group.id)
    await tx.batch_upsert_user_groups([group])
    await _require(tx, node, GROUPS, group.id)
    await tx.batch_create_edges(
        [_edge((GROUPS, group.id), (APPS, node.connector_id))], BELONGS_TO
    )
    return False


# ---------------------------------------------------------------- what an item is

# A release or iteration pushed without content is fields only, like any connector's (``is_fields_only``).
_CLASSES: dict[str, tuple[type[Record], RecordType]] = {
    "file": (FileRecord, RecordType.FILE), "page": (WebpageRecord, RecordType.WEBPAGE),
    "message": (MessageRecord, RecordType.MESSAGE), "mail": (MailRecord, RecordType.MAIL),
    "ticket": (TicketRecord, RecordType.TICKET), "case": (TicketRecord, RecordType.CASE),
    "comment": (CommentRecord, RecordType.COMMENT), "meeting": (MeetingRecord, RecordType.MEETING),
    "project": (ProjectRecord, RecordType.PROJECT), "release": (ProjectRecord, RecordType.RELEASE),
    "iteration": (ProjectRecord, RecordType.ITERATION), "deal": (DealRecord, RecordType.DEAL),
    "pull_request": (PullRequestRecord, RecordType.PULL_REQUEST), "product": (ProductRecord, RecordType.PRODUCT),
    "code_file": (CodeFileRecord, RecordType.CODE_FILE), "table": (SQLTableRecord, RecordType.SQL_TABLE),
    # The stores keep no document for "other", so it is a file, as an item of no type is; `kind` tells them apart.
    "other": (FileRecord, RecordType.FILE),
}

# The role a client names, as the search filter's edge.
_ROLES = {
    "assignee": EntityRelations.ASSIGNED_TO, "reporter": EntityRelations.REPORTED_BY,
    "creator": EntityRelations.CREATED_BY, "author": EntityRelations.AUTHORED_BY,
    "owner": EntityRelations.OWNED_BY, "editor": EntityRelations.LAST_MODIFIED_BY,
    "reviewer": EntityRelations.REVIEWED_BY, "recipient": EntityRelations.ADDRESSED_TO,
    "involved": EntityRelations.INVOLVED_IN,
}

_LINKS = {
    "related": RecordRelations.RELATED, "blocks": RecordRelations.BLOCKS, "blocked_by": RecordRelations.BLOCKS,
    "duplicates": RecordRelations.DUPLICATES, "depends_on": RecordRelations.DEPENDS_ON,
    "causes": RecordRelations.CAUSES, "caused_by": RecordRelations.CAUSED_BY,
    "implements": RecordRelations.IMPLEMENTS, "modifies": RecordRelations.MODIFIES,
    "foreign_key": RecordRelations.FOREIGN_KEY, "reply_to": RecordRelations.LINKED_TO,
}
_LINK_TYPES = sorted({relation.value for relation in _LINKS.values()})
# Who declares a link edge: the item it starts at, or the item it points to ("blocked_by").
_BY_SOURCE, _BY_TARGET = "declaredBySource", "declaredByTarget"
_ENDS = ("_from", "_to", "from_id", "to_id", "from_collection", "to_collection", "_id", "_key", "_rev", "id")


def _at(value: str | int | None) -> int | None:
    return None if value is None else to_ms("DATETIME", value)


def _day(value: str | None) -> int | None:
    """Midnight UTC of the date, as connectors store a due date."""
    at = _at(value)
    return None if at is None else at - at % 86_400_000


def _day_text(value: str | int | None) -> str | None:
    """The same day as ``2026-12-25``, as connectors store a close date."""
    at = _day(value)
    return None if at is None else str(date(1970, 1, 1) + timedelta(milliseconds=at))


def _work_fields(cls: type[Record], fields: Mapping) -> dict:
    state = fields.get("state")
    if cls is TicketRecord:
        priority = fields.get("priority")
        return {
            "status": _VALUES.map_status(fields.get("status")), "source_status": fields.get("status"),
            "priority": Priority(priority.upper()) if priority else None,
            "type": _VALUES.map_type(fields.get("itemType")), "state_category": state,
            "labels": fields.get("labels") or [], "components": fields.get("components") or [],
            "fix_versions": fields.get("releases") or [], "iterations": fields.get("iterations") or [],
            "milestone": fields.get("milestone"), "story_points": fields.get("points"),
            "due_date": _day(fields.get("dueAt")), "resolved_at": _at(fields.get("resolvedAt")),
        }
    if cls is ProjectRecord:
        health, priority = fields.get("health"), fields.get("priority")
        return {
            "status": fields.get("status"), "priority": priority.upper() if priority else None,
            "health": DeliveryStatus(health.upper()) if health else None, "progress": fields.get("progress"),
            "start_date": _day(fields.get("startAt")), "target_date": _day(fields.get("dueAt")),
            "completed_at": _at(fields.get("resolvedAt")), "state_category": state,
        }
    if cls is DealRecord:
        outcome = fields.get("outcome")
        return {
            "amount": fields.get("amount"), "close_date": _day_text(fields.get("closeAt")),
            "is_won": None if outcome is None else outcome == "won",
            "is_closed": None if outcome is None else outcome != "open",
        }
    return {}


def typed_record(record: Record, facts: Mapping) -> Record:
    """``record`` as what ``facts`` (the item's stored type and fields) says it is; a file when it says nothing."""
    cls, record_type = _CLASSES[facts.get("type") or "file"]
    extra = _work_fields(cls, facts.get("fields") or {})
    if cls is CommentRecord:
        extra["author_source_id"] = ""
    # Names only: an assignee without an address gets no edge, and the item is not unassigned for it. One with an address
    # is linked, and the address stays off the record, which every reader of the item is told as it is.
    assignees = [p["name"] for p in facts.get("people") or () if p["role"] == "assignee" and p.get("name")]
    if cls is TicketRecord:
        extra["assignee"] = ", ".join(assignees) or None
    elif cls is PullRequestRecord:
        extra["assignee"] = assignees
    if cls is type(record) and record_type == record.record_type:
        return record
    base = {name: getattr(record, name) for name in record.model_fields_set if name in Record.model_fields}
    if cls is FileRecord:
        base["is_file"] = True
    typed = cls(**base | {"record_type": record_type}, **extra)
    typed._promotes_stub = record._promotes_stub
    return typed


async def _holder(tx: GraphTransactionStore, org_id: str, address: str, name: str | None,
                  member: object | None) -> tuple[str, str] | None:
    if member is not None and lower_address(member.email) == address and member.org_id in (None, org_id):
        return USERS, member.id
    # A person is stored fully lowered: an address that changes under that is someone else's.
    if address != address.lower() or "@" not in address:
        return None
    person = await tx.get_person_by_email(address, org_id, raise_on_error=True)
    if person is not None:
        return PEOPLE, person.id
    key = await tx.upsert_person_by_email(
        Person(email=address, org_id=org_id, full_name=name), raise_on_error=True
    )
    return (PEOPLE, key) if key else None


async def _put_people(tx: GraphTransactionStore, record: Record, people: Sequence[Mapping]) -> None:
    """Replace the people the item names. A name without an address identifies nobody and is not linked."""
    named = sorted(
        ((lower_address(p["email"]), p["role"], p.get("name")) for p in people if p.get("email")),
        key=lambda p: p[0],
    )
    members = await tx.get_users_by_emails(
        sorted({a for a, _, _ in named}), raise_on_error=True, org_id=record.org_id
    ) if named else {}
    held: set[EntityRelations] = set()
    holders: dict[str, tuple[str, str] | None] = {}
    edges: dict[tuple[tuple[str, str], EntityRelations], dict] = {}
    now = get_epoch_timestamp_in_ms()
    for address, role, name in named:
        relation = _ROLES[role]
        if relation in held:
            continue
        if address not in holders:
            holders[address] = await _holder(tx, record.org_id, address, name, members.get(address))
        holder = holders[address]
        if holder is None:
            continue
        if relation in SINGLE_PERSON_EDGES:
            held.add(relation)
        edges[holder, relation] = {
            "edgeType": relation.value, "origin": EntityOrigin.INFERRED.value, "source": record.connector_id,
            "createdAtTimestamp": now, "updatedAtTimestamp": now,
        }
    me = f"{RECORDS}/{record.id}"
    involved = EntityRelations.INVOLVED_IN
    await tx.replace_record_entity_relations(
        record.id, [USERS, PEOPLE], EntityOrigin.INFERRED.value,
        [{"_from": me, "_to": f"{h[0]}/{h[1]}", **edge} for (h, r), edge in edges.items() if r is not involved],
    )
    # "involved" runs from the person to the item, beside mentions that indexing owns.
    incoming = await _incoming(tx, RECORDS, record.id, ENTITY_RELATIONS)
    gone = {_end(e, "from") for e in incoming
            if e.get("edgeType") == involved.value and e.get("source") == record.connector_id}
    keep = [e for e in incoming if _end(e, "from") in gone and e.get("edgeType") != involved.value]
    if gone:
        await tx.batch_delete_edges([_edge(h, (RECORDS, record.id)) for h in sorted(gone)], ENTITY_RELATIONS)
    back = [
        {**{k: v for k, v in e.items() if k not in _ENDS}, "_from": "/".join(_end(e, "from")), "_to": me}
        for e in keep
    ] + [{"_from": f"{h[0]}/{h[1]}", "_to": me, **edge} for (h, r), edge in edges.items() if r is involved]
    if back:
        await tx.batch_create_entity_relations(back)


async def _stand_in(tx: GraphTransactionStore, record: Record, node_id: str, external_id: str) -> None:
    """A link needs its other end. One not sent yet gets a placeholder nobody can read."""
    if await tx.get_record_by_key(node_id, raise_on_error=True) is not None:
        return
    await put_item(tx, FileRecord(
        id=node_id, org_id=record.org_id, record_name=external_id, record_type=RecordType.FILE,
        external_record_id=external_id, version=0, origin=record.origin, connector_name=record.connector_name,
        connector_id=record.connector_id, is_file=False, is_placeholder=True, inherit_permissions=False,
        push_origin=True, indexing_status=ProgressStatus.AUTO_INDEX_OFF.value,
    ), container_id=None, parent_id=None)


async def _at_address(tx: GraphTransactionStore, org_id: str, url: str) -> str | None:
    """A record of this organization at ``url``, from any source of it that is not a custom one."""
    target = link_target(url)
    if target is None:
        return None
    rows = await tx.get_records_by_weburls(list(target.candidates), org_id)
    # A pushed record's address is whatever its client says, so no link finds a record by it.
    found = sorted((bool(row.get("isDependentNode")), row["id"]) for row in rows or []
                   if row.get("id") and not is_custom_source(row.get("connectorName")))
    return found[0][1] if found else None


async def _link_edges(tx: GraphTransactionStore, source_id: str) -> dict[tuple[str, str], dict]:
    """The link edges from a record, as (target id, type) to the stored properties."""
    edges = await _outgoing(tx, RECORDS, source_id, HIERARCHY)
    return {
        (_end(e, "to")[1], e["relationshipType"]): {k: v for k, v in e.items() if k not in _ENDS}
        for e in edges if e.get("relationshipType") in _LINK_TYPES and _end(e, "to")[0] == RECORDS
    }


async def _put_links(
    tx: GraphTransactionStore, record: Record, links: Sequence[Mapping], node_id: Callable[[str], str],
) -> None:
    """Replace the links the item declares. ``node_id`` answers the record id of an item of this source.

    A link runs from the item that declares it, except "blocked_by" an item of this source, stored as that item
    blocking this one. Either side may declare the same edge; it goes when neither does.
    """
    me = record.id
    out: set[tuple[str, str]] = set()     # (target, type) declared here
    back: set[tuple[str, str]] = set()    # (source, type) declared here, running towards this item
    for link in links:
        relation = _LINKS[link["type"]].value
        inverse = link["type"] == "blocked_by"
        if link.get("id"):
            other = node_id(link["id"])
            if other == me:
                continue
            await _stand_in(tx, record, other, link["id"])
            (back if inverse else out).add((other, relation))
        else:
            other = await _at_address(tx, record.org_id, link["url"])
            if other is None or other == me:
                continue
            # Another source's edges are not ours to rewrite.
            out.add((other, RecordRelations.DEPENDS_ON.value if inverse else relation))

    stored_in = [
        _end(e, "from")[1] for e in await _incoming(tx, RECORDS, me, HIERARCHY)
        if e.get("relationshipType") in _LINK_TYPES and e.get(_BY_TARGET) and _end(e, "from")[0] == RECORDS
    ]
    now = get_epoch_timestamp_in_ms()
    for source in sorted({me, *stored_in, *(s for s, _ in back)}):
        stored = await _link_edges(tx, source)
        if source == me:
            mine, wanted = _BY_SOURCE, out
        else:
            mine, wanted = _BY_TARGET, {(me, r) for s, r in back if s == source}
        result = {}
        for key in stored.keys() | wanted:
            old = stored.get(key)
            if source != me and key[0] != me:
                result[key] = old
                continue
            props = dict(old) if old else {"createdAtTimestamp": now, "constraintName": ""}
            # An edge written by nobody we marked belongs to the item it starts at.
            by_source = props.get(_BY_SOURCE, old is not None)
            by_target = props.get(_BY_TARGET, False)
            if mine == _BY_SOURCE:
                by_source = key in wanted
            else:
                by_target = key in wanted
            if by_source or by_target:
                result[key] = {**props, _BY_SOURCE: by_source, _BY_TARGET: by_target, "updatedAtTimestamp": now}
        if stored:
            await tx.delete_edges_by_relationship_types(source, RECORDS, HIERARCHY, _LINK_TYPES)
        if result:
            await tx.batch_upsert_node_relations([
                {**props, "_from": f"{RECORDS}/{source}", "_to": f"{RECORDS}/{target}", "relationshipType": relation}
                for (target, relation), props in sorted(result.items())
            ])


async def put_facts(
    tx: GraphTransactionStore, record: Record, facts: Mapping, *, node_id: Callable[[str], str],
) -> None:
    """The people and links of an item already written with ``put_item``. None of it is read by the permission check.

    ``facts`` is the item's stored ``type``, ``people``, ``links`` and ``fields``, each the whole value.
    """
    await _require(tx, Node(record.org_id, record.connector_id, "item", record.id), RECORDS, record.id)
    # A part never sent left no edge behind, and costs no query.
    if "people" in facts:
        await _put_people(tx, record, facts["people"] or ())
    if "links" in facts:
        await _put_links(tx, record, facts["links"] or (), node_id)


# ---------------------------------------------------------------- access


async def _grant_edges(tx: GraphTransactionStore, node: Node, holders: Sequence[Holder]) -> list[dict]:
    by_holder: dict[tuple[str, str], dict] = {}
    for collection in (CollectionNames.USERS.value, CollectionNames.PEOPLE.value):
        ids = [h.node_id for h in holders if h.collection == collection]
        if ids:
            found = await _stored(tx, collection, ids)
            if any(found.get(key, {}).get("orgId") != node.org_id for key in ids):
                raise GraphWriteRefused(f"a grant in {collection} is not for someone of this organization")
    for holder in holders:
        kind = holder.grant.type
        source = (holder.collection, holder.node_id)
        allowed = {
            "user": holder.collection in (CollectionNames.USERS.value, CollectionNames.PEOPLE.value),
            "group": holder.collection == GROUPS and node.entity != "group",
            "org": source == (ORGS, node.org_id) and node.entity != "group",
        }[kind]
        if not allowed:
            raise GraphWriteRefused(f"a {kind} grant cannot come from {holder.collection}")
        if kind == "group":
            await _require(tx, node, GROUPS, holder.node_id)
        by_holder[source] = _edge(
            source, (node.collection, node.id), type=kind.upper(), role="READER",
            **({"pushAddress": lower_address(holder.grant.email)} if kind == "user" else {}),
        )
    return list(by_holder.values())


async def stored_grants(tx: GraphTransactionStore, node: Node) -> dict[tuple[str, str], str | None]:
    """What counts as granted on the entry: each holder (collection, id) with the
    address it was given for (None for a group or the organization)."""
    await _require(tx, node, node.collection, node.id)
    edges = await _incoming(tx, node.collection, node.id, PERMISSION)
    return {_end(e, "from"): e.get("pushAddress") for e in edges}


async def _locked_grants(tx: GraphTransactionStore, node: Node) -> dict[tuple[str, str], str | None]:
    """``stored_grants`` with every user and person holding one locked until the
    commit. A join moves a person's grants to the new account; one that runs
    between an unlocked read and the removal leaves the moved grant behind."""
    locked: set[tuple[str, str]] = set()
    while True:
        grants = await stored_grants(tx, node)
        new = {holder for holder in grants if holder[0] in (PEOPLE, USERS)} - locked
        if not new:
            return grants
        # Persons first, then users: the order a join and ``people.recheck`` use.
        for collection in (PEOPLE, USERS):
            ids = sorted(i for c, i in new if c == collection)
            if ids:
                await tx.lock_nodes(collection, ids)
        locked |= new


def _replaced(
    before: dict[tuple[str, str], str | None], holders: Sequence[Holder], edges: Iterable[dict],
) -> tuple[str, ...]:
    """Addresses of a written holder that its one edge does not record any more."""
    asked: dict[tuple[str, str], set[str]] = {}
    for holder in holders:
        if holder.grant.type == "user":
            asked.setdefault((holder.collection, holder.node_id), set()).add(lower_address(holder.grant.email))
    lost: set[str] = set()
    for edge in edges:
        source = (edge["from_collection"], edge["from_id"])
        lost |= (asked.get(source, set()) | {before.get(source)}) - {edge.get("pushAddress"), None}
    return tuple(sorted(lost))


async def _check_written(tx: GraphTransactionStore, node: Node, edges: Iterable[dict]) -> None:
    """A store may drop an edge whose end is missing, without saying so."""
    missing = {(e["from_collection"], e["from_id"]) for e in edges} - set(await stored_grants(tx, node))
    if missing:
        raise GraphWriteRefused(f"no grant was written from {sorted(missing)[0]}")


async def _set_rule(tx: GraphTransactionStore, node: Node, doc: dict, combine: str) -> bool:
    rule = AccessRule.PARENT_AND_GRANT if combine == "all" else AccessRule.OPEN
    if doc.get("accessRule") == rule.value:
        return False
    await tx.batch_update_nodes([{"_key": node.id, "id": node.id, "accessRule": rule.value}], node.collection)
    return rule is AccessRule.PARENT_AND_GRANT


async def _link_container(tx: GraphTransactionStore, node: Node, doc: dict, inherit_from: str) -> None:
    """An item with a parent is linked below its container only while it inherits from it."""
    if node.entity != "item" or not doc.get("recordGroupId"):
        return
    me, box = (node.collection, node.id), (RECORD_GROUPS, doc["recordGroupId"])
    parent_child = RecordRelations.PARENT_CHILD.value
    above = {
        _end(e, "from") for e in await _incoming(tx, *me, HIERARCHY)
        if e.get("relationshipType") == parent_child
    }
    if not above:      # Its parent is gone: the container's is the only link it can be read by.
        await tx.batch_create_edges([_edge(box, me, relationshipType=parent_child)], HIERARCHY)
        return
    if not any(collection == RECORDS for collection, _ in above):
        return
    if inherit_from == "container":
        await tx.batch_create_edges([_edge(box, me, relationshipType=parent_child)], HIERARCHY)
    elif box in above:
        await _drop(tx, box, me, HIERARCHY)


async def _set_inherit(
    tx: GraphTransactionStore, node: Node, inherit_from: str, above_id: str | None,
) -> bool:
    me = (node.collection, node.id)
    wanted = None
    if inherit_from != "none":
        if above_id is None or node.entity == "group":
            raise GraphWriteRefused(f"nothing to inherit from as {inherit_from}")
        wanted = (RECORD_GROUPS if inherit_from == "container" else node.collection, above_id)
        await _require(tx, node, *wanted)
    lost = False
    for edge in await _outgoing(tx, *me, INHERIT):
        above = _end(edge, "to")
        if above != wanted:
            await _drop(tx, me, above, INHERIT)
            lost = True
    if wanted:
        await tx.batch_create_edges([_edge(me, wanted)], INHERIT)
    return lost


async def replace_access(
    tx: GraphTransactionStore, node: Node, write: AccessWrite, *,
    holders: Sequence[Holder] | None, above_id: str | None,
) -> AccessChange:
    """``write`` with its grants looked up: ``holders`` is the complete list, or
    None to keep the stored grants. ``above_id`` is the parent or container to
    inherit from. ``combine`` "all" with nothing to inherit means nobody."""
    if write.combine not in ("any", "all") or write.inherit_from not in (None, "none", "parent", "container"):
        raise GraphWriteRefused(f"unknown access: {write.inherit_from!r}, {write.combine!r}")
    doc = await _owned(tx, node, node.collection, node.id)
    if doc is None:
        raise GraphWriteRefused(f"{node.collection}/{node.id} is not stored")
    # Locked before this write touches anything a join would wait for.
    before = {} if holders is None else await _locked_grants(tx, node)
    narrowed = False
    if node.entity != "group":
        narrowed = await _set_rule(tx, node, doc, write.combine)
        if write.inherit_from is not None:
            narrowed |= await _set_inherit(tx, node, write.inherit_from, above_id)
            await _link_container(tx, node, doc, write.inherit_from)
    if holders is None:
        return AccessChange(narrowed)
    edges = await _grant_edges(tx, node, holders)
    await tx.replace_edges_to(node.id, node.collection, edges, PERMISSION)
    await _check_written(tx, node, edges)
    narrowed |= bool(set(before) - {(e["from_collection"], e["from_id"]) for e in edges})
    return AccessChange(narrowed, _replaced(before, holders, edges))


async def change_access(
    tx: GraphTransactionStore, node: Node, *, add: Sequence[Holder], remove: Iterable[Grant],
) -> AccessChange:
    """A removed address takes every grant given for it, whichever node holds it."""
    await _require(tx, node, node.collection, node.id)
    remove = list(remove)
    # An address has one place on an entry: added again, it leaves the one it had.
    addresses = {lower_address(g.email) for g in (*remove, *(h.grant for h in add)) if g.type == "user"}
    others = {
        (GROUPS, g.id) if g.type == "group" else (ORGS, node.org_id) for g in remove if g.type != "user"
    }
    gone = [
        _edge(source, (node.collection, node.id))
        for source, address in (await _locked_grants(tx, node) if addresses or others else {}).items()
        if address in addresses or source in others
    ]
    if gone:
        await tx.batch_delete_edges(gone, PERMISSION)
    edges = await _grant_edges(tx, node, add)
    narrowed = bool({(e["from_collection"], e["from_id"]) for e in gone} - {(e["from_collection"], e["from_id"]) for e in edges})
    if not edges:
        return AccessChange(narrowed)
    before = await stored_grants(tx, node)
    await tx.batch_create_edges(edges, PERMISSION)
    await _check_written(tx, node, edges)
    return AccessChange(narrowed, _replaced(before, add, edges))


async def cut_children(tx: GraphTransactionStore, item: Node, container_id: str | None) -> list[str]:
    """Items of this source that inherit from ``item`` and sit in another
    container stop inheriting. Answers their ids, for the ledger to mark them
    unresolved."""
    await _require(tx, item, RECORDS, item.id)
    heirs = [_end(e, "from") for e in await _incoming(tx, RECORDS, item.id, INHERIT)]
    stored = await _stored(tx, RECORDS, [key for collection, key in heirs if collection == RECORDS])
    elsewhere = sorted(
        key for key, doc in stored.items()
        if (doc.get("orgId"), doc.get("connectorId")) == (item.org_id, item.connector_id)
        and doc.get("recordGroupId") != container_id
    )
    if len(elsewhere) > MAX_CUT_CHILDREN:
        raise GraphWriteRefused(f"more than {MAX_CUT_CHILDREN} children to cut")
    if elsewhere:
        await tx.batch_delete_edges([_edge((RECORDS, key), (RECORDS, item.id)) for key in elsewhere], INHERIT)
    return elsewhere


async def remove_nodes(tx: GraphTransactionStore, nodes: Sequence[Node]) -> bool:
    """Delete the nodes with every link. A node that is already gone is fine."""
    by_collection: dict[str, list[str]] = {}
    for node in nodes:
        if await _owned(tx, node, node.collection, node.id) is not None:
            by_collection.setdefault(node.collection, []).append(node.id)
    if RECORDS in by_collection:
        # Blocks name their record by a field, not by an edge.
        await tx.delete_blocks_for_records(by_collection[RECORDS])
    for collection, ids in by_collection.items():
        # Takes a record's type document with it, inside this transaction.
        await tx.delete_nodes_and_edges(ids, collection)
    return bool(by_collection)


# ---------------------------------------------------------------- reads for the problems list


async def unsearchable_records(graph: object, org_id: str, connector_id: str, after: str | None, limit: int) -> dict[str, dict]:
    """The source's records that cannot be found in search: the first ``limit`` after ``after``, by id, in id order."""
    found: dict[str, dict] = {}
    # One keyset page of each status, so that each is a seek of the (connector, status, id) index.
    for status in UNSEARCHABLE_STATUSES:
        for record in await graph.get_documents_paginated(
            RECORDS, limit=limit, filters={"connectorId": connector_id, "indexingStatus": status, "orgId": org_id},
            sort_field="_key", after_key=after or "", return_fields=["_key", "indexingStatus", "reason"],
            raise_on_error=True,
        ):
            found[str(record.get("_key") or record.get("id"))] = record
    return {record_id: found[record_id] for record_id in sorted(found)[:limit]}


async def rows_by_id(graph: object, store: object, org_id: str, connector_id: str, ids: Sequence[str]) -> dict:
    """The source's ledger rows with these ids, in a transaction that only reads."""
    from app.services.graph_db.ingest_rows import INGEST_COLLECTIONS

    tx = await graph.begin_transaction(read=list(INGEST_COLLECTIONS), write=[], explicit=True)
    try:
        return await store.read_rows(tx, org_id, connector_id, list(ids))
    finally:
        await graph.rollback_transaction(tx)
