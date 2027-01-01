"""PERSON and REFERENCE attribute values in a record query: what an ``in`` names, and how a shown value is named.

Identity mapping only: no access rule is read or added here. An ``in`` on a PERSON key reaches the engine as person
ids (``me``, or ids the tool resolved a name or an email to, as a person condition's); an ``in`` on a REFERENCE key as
record ids from an earlier result. Before the scan (``resolve``), once per asked value:

- a person becomes the stored values of their accounts on the key's own connector (``source_refs``): a member's by the
  user sync's link (``userAppRelation``), an outsider's by their source key, and an address form for each email.
  ``me`` is the asker's own linked account only, never a person of the same name or address;
- a record becomes ``x:<external record id>`` only when the asker can read it and it belongs to the key's connector,
  so a record they cannot read matches as one that does not exist.

A record holding an account no person is known for is unknown for "is Alice", never a miss: the source may keep no
list of the accounts it could not name (``UNRESOLVED_ACCOUNTS``), and then every other value is unknown.

After the scan (``name_values``), only the values an answer shows are named: a person through ``label_for``, a record
by its title when the asker can read it. Anything else shows as one fixed label; a stored id is never shown.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.interfaces.connector.identity import (
    person_source_keys,
    source_id_of_key,
)
from app.modules.attributes.canonical import Case, keyword_set
from app.modules.attributes.definition import AttributeDefinition, AttributeType
from app.modules.attributes.source_refs import (
    REF_TYPES,
    RefKind,
    account,
    address,
    parse,
    record,
)
from app.modules.retrieval.entity_permissions import (
    EntityAccessError,
    admitted_node_ids,
)
from app.modules.retrieval.person_identity import (
    MAX_PERSON_NODES,
    Person,
    Viewer,
    label_for,
    people_of,
)
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query.model import (
    FieldCondition,
    Group,
    RecordQuery,
    RecordQueryResult,
    RefMatch,
    walk_conditions,
)
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from app.modules.retrieval.entity_permissions import EntityAccessContext
    from app.modules.retrieval.record_query.evaluate import Row
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

#: The id a PERSON condition uses for the asker (as a person condition's ``me``).
SELF_ID = "me"
#: Accounts a source may list as not known to be anyone; past it the list answers as not kept.
MAX_UNRESOLVED_ACCOUNTS = 1_000
#: The answer's note when the asker asked for themselves and holds no linked account on the key's source.
NO_OWN_ACCOUNT = ("{label}: your account on its source is not linked to you here, so no record is counted as naming "
                  "you in it.")


class UnresolvedAccounts(Protocol):
    """The stored values (``u:``) of a connector's accounts that no person is known for (a guest the user listing does
    not return, an account the source could not name): a record holding one is unknown for any person asked about.
    None when the connector keeps no such list."""

    async def __call__(self, graph: IGraphDBProvider, org_id: str, connector_id: str) -> frozenset[str] | None: ...


#: By connector type. A connector that writes PERSON values and keeps the accounts it could not name registers here;
#: one that does not is read as keeping no list.
UNRESOLVED_ACCOUNTS: dict[str, UnresolvedAccounts] = {}


class TooManyPeople(ValueError):
    """The people asked about have too many nodes to resolve every account of each at once."""


@dataclass
class Resolved:
    query: RecordQuery
    #: The answer's notes (``NO_OWN_ACCOUNT``).
    notes: list[str]


def ref_conditions(query: RecordQuery, binding: attr.AttributeBinding | None) -> list[FieldCondition]:
    """The ``in`` conditions of ``query`` on a PERSON or REFERENCE key ``binding`` binds."""
    if binding is None:
        return []
    return [c for c in walk_conditions(query.where)
            if isinstance(c, FieldCondition) and c.attribute and c.in_ is not None
            and (d := binding.definitions.get(c.field)) is not None and d.type in REF_TYPES]


async def resolve(
    graph: IGraphDBProvider, context: EntityAccessContext, query: RecordQuery,
    binding: attr.AttributeBinding | None, *, query_id: str = "",
) -> Resolved:
    """``query`` with each PERSON and REFERENCE ``in`` resolved to the stored values it matches (``FieldCondition.refs``).

    Raises:
        TooManyPeople: the people asked about hold too many nodes to be read whole.
        EntityAccessError: a read failed; read as "nobody", a record naming the person would be a miss.
    """
    if not ref_conditions(query, binding):
        return Resolved(query, [])
    assert binding is not None
    resolved = query.model_copy(deep=True)
    conditions = ref_conditions(resolved, binding)
    people = [c for c in conditions if binding.definitions[c.field].type is AttributeType.PERSON]
    records = [c for c in conditions if binding.definitions[c.field].type is AttributeType.REFERENCE]
    notes: list[str] = []
    try:
        if people:
            notes += await _resolve_people(graph, context, people, binding)
        if records:
            await _resolve_records(graph, context, records, binding)
    except TooManyPeople:
        raise
    except EntityAccessError:
        raise
    except Exception as exc:
        raise EntityAccessError("Record query failed") from exc
    log_event(logger, "record_query.attribute_refs.resolved", level=logging.DEBUG, query_id=query_id,
              person_conditions=len(people), record_conditions=len(records), notes=len(notes))
    return Resolved(resolved, notes)


async def _resolve_people(
    graph: IGraphDBProvider, context: EntityAccessContext, conditions: list[FieldCondition],
    binding: attr.AttributeBinding,
) -> list[str]:
    words = {w for c in conditions for w in c.in_ or () if w.strip()}
    asks_self = any(w.strip().casefold() == SELF_ID for w in words)
    others = sorted(w for w in words if w.strip().casefold() != SELF_ID)
    persons = await people_of(graph, context.org_id, others) if others else []
    if sum(len(p.nodes) for p in persons) >= MAX_PERSON_NODES:
        raise TooManyPeople(len(others))
    by_word: dict[str, Person] = {i: p for p in persons for i in p.ids}
    own = await people_of(graph, context.org_id, [context.user_key]) if asks_self else []
    own_email = next((p.email for p in own if p.email), "")
    notes: list[str] = []
    accounts_of: dict[str, dict[str, set[str]]] = {}
    for connector_id in sorted({binding.definitions[c.field].connector_id for c in conditions}):
        d = next(binding.definitions[c.field] for c in conditions if binding.definitions[c.field].connector_id == connector_id)
        nodes = sorted({i for p in persons for _, i in p.nodes} | ({context.user_key} if asks_self else set()))
        rows = await graph.get_connector_accounts(context.org_id, connector_id, node_ids=nodes)
        accounts_of[connector_id] = _accounts_by_node(d, rows)
    unresolved = {cid: await _unresolved(graph, context.org_id, binding, cid) for cid in accounts_of}
    for cond in conditions:
        d = binding.definitions[cond.field]
        held = accounts_of[d.connector_id]
        matches: set[str] = set()
        for word in cond.in_ or ():
            if word.strip().casefold() == SELF_ID:
                mine = held.get(context.user_key, set())
                if not mine:
                    notes.append(NO_OWN_ACCOUNT.format(label=d.label))
                matches |= mine
                if (own_address := address(own_email)) is not None:
                    matches.add(own_address)
                continue
            person = by_word.get(word)
            if person is None:
                continue
            for _, node in person.nodes:
                matches |= held.get(node, set())
            if (found := address(person.email)) is not None:
                matches.add(found)
        cond.resolve_refs(RefMatch(frozenset(matches), unresolved[d.connector_id]))
    return list(dict.fromkeys(notes))


def _accounts_by_node(d: AttributeDefinition, rows: Iterable[Mapping[str, str]]) -> dict[str, set[str]]:
    out: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        sid = row.get("sourceUserId") or (
            source_id_of_key(d.connector_name, d.connector_id, row.get("sourceKey") or "") if row.get("sourceKey") else None)
        stored = _account_or_none(sid)
        if stored is not None and row.get("id"):
            out[str(row["id"])].add(stored)
    return out


def _account_or_none(source_id: object) -> str | None:
    if not source_id:
        return None
    try:
        return account(source_id)
    except ValueError:
        return None


async def _unresolved(
    graph: IGraphDBProvider, org_id: str, binding: attr.AttributeBinding, connector_id: str,
) -> frozenset[str] | None:
    name = next((d.connector_name for d in binding.definitions.values() if d.connector_id == connector_id), "")
    reader = UNRESOLVED_ACCOUNTS.get(str(name))
    if reader is None:
        return None
    found = await reader(graph, org_id, connector_id)
    if found is None or len(found) > MAX_UNRESOLVED_ACCOUNTS:
        return None
    return frozenset(found)


async def _resolve_records(
    graph: IGraphDBProvider, context: EntityAccessContext, conditions: list[FieldCondition],
    binding: attr.AttributeBinding,
) -> None:
    asked = sorted({w.strip() for c in conditions for w in c.in_ or () if w.strip()})
    readable = await admitted_node_ids(graph, context, asked) if asked else frozenset()
    found = await graph.get_records_by_record_ids(
        sorted(readable), context.org_id, fields=["externalRecordId", "connectorId"], raise_on_error=True,
    ) if readable else []
    by_id = {str(r.get("_key") or r.get("id") or ""): r for r in found}
    for cond in conditions:
        d = binding.definitions[cond.field]
        matches = set()
        for word in cond.in_ or ():
            row = by_id.get(word.strip())
            if row is None or str(row.get("connectorId") or "") != d.connector_id or not row.get("externalRecordId"):
                continue
            try:
                matches.add(record(row["externalRecordId"]))
            except ValueError:
                continue
        # A target's id is exact: another value is another record, never an unknown one.
        cond.resolve_refs(RefMatch(frozenset(matches)))


# ---------------------------------------------------------------- shown values

async def name_values(
    graph: IGraphDBProvider, context: EntityAccessContext, binding: attr.AttributeBinding | None,
    values: Mapping[str, Iterable[str]],
) -> dict[str, dict[str, tuple[str, str]]]:
    """For each PERSON or REFERENCE key, each of ``values`` (stored forms) named: ``{key: {stored: (group key, label)}}``.
    A person is keyed by their person key and named by ``label_for``; a record by its id and title when the asker can
    read it; anything else by one fixed key and label."""
    out: dict[str, dict[str, tuple[str, str]]] = {}
    if binding is None:
        return out
    viewer = Viewer.of_install()
    for key, stored in values.items():
        d = binding.definitions.get(key)
        wanted = sorted({v for v in stored if isinstance(v, str)})
        if d is None or d.type not in REF_TYPES or not wanted:
            continue
        try:
            named = (await _name_people(graph, context, d, wanted, viewer) if d.type is AttributeType.PERSON
                     else await _name_records(graph, context, d, wanted))
        except EntityAccessError:
            raise
        except Exception as exc:
            raise EntityAccessError("Record query failed") from exc
        unnamed = (_UNNAMED_PERSON_KEY, attr.UNNAMED_PERSON) if d.type is AttributeType.PERSON else (
            _UNNAMED_RECORD_KEY, attr.UNNAMED_RECORD)
        out[key] = {v: named.get(v, unnamed) for v in wanted}
    return out


_UNNAMED_PERSON_KEY = "unnamed person"
_UNNAMED_RECORD_KEY = "unnamed record"


async def _name_people(
    graph: IGraphDBProvider, context: EntityAccessContext, d: AttributeDefinition, wanted: Sequence[str], viewer: Viewer,
) -> dict[str, tuple[str, str]]:
    ids = {v: ref.value for v in wanted if (ref := parse(v)) is not None and ref.kind is RefKind.ACCOUNT}
    if not ids:
        return {}
    keys = sorted({k for sid in ids.values() for k in person_source_keys(d.connector_name, d.connector_id, sid)})
    rows = await graph.get_connector_accounts(context.org_id, d.connector_id, source_ids=sorted(set(ids.values())),
                                              source_keys=keys)
    node_of: dict[str, str] = {}
    for row in rows:
        sid = row.get("sourceUserId") or source_id_of_key(d.connector_name, d.connector_id, row.get("sourceKey") or "")
        # A member's account is named by the member before an outsider stored under the same id.
        if sid and row.get("id") and (sid not in node_of or row.get("collection") == CollectionNames.USERS.value):
            node_of[sid] = str(row["id"])
    persons = await people_of(graph, context.org_id, sorted(set(node_of.values()))) if node_of else []
    person_of = {i: p for p in persons for i in p.ids}
    out: dict[str, tuple[str, str]] = {}
    for stored, sid in ids.items():
        person = person_of.get(node_of.get(sid, ""))
        if person is not None:
            out[stored] = (person.ids[0], label_for(person, viewer))
    return out


async def _name_records(
    graph: IGraphDBProvider, context: EntityAccessContext, d: AttributeDefinition, wanted: Sequence[str],
) -> dict[str, tuple[str, str]]:
    ids = {v: ref.value for v in wanted if (ref := parse(v)) is not None and ref.kind is RefKind.RECORD}
    if not ids:
        return {}
    found = await graph.get_records_by_connector_external_ids(d.connector_id, sorted(set(ids.values())))
    key_of = {ext: str(r.id) for ext, r in found.items() if getattr(r, "id", None)}
    readable = await admitted_node_ids(graph, context, sorted(set(key_of.values()))) if key_of else frozenset()
    title_of = {str(r.id): (r.record_name or "") for r in found.values() if getattr(r, "id", None)}
    out: dict[str, tuple[str, str]] = {}
    for stored, ext in ids.items():
        rid = key_of.get(ext)
        if rid in readable:
            out[stored] = (rid, title_of.get(rid) or rid)
    return out


def _ref_keys(binding: attr.AttributeBinding | None) -> dict[str, AttributeDefinition]:
    if binding is None:
        return {}
    return {k: d for k, d in binding.definitions.items() if d.type in REF_TYPES}


def _values_of(value: object) -> list[str]:
    if isinstance(value, (list, tuple, set, frozenset)):
        return [v for v in value if isinstance(v, str)]
    return [value] if isinstance(value, str) else []


def _named_row(row: dict[str, Any], names: Mapping[str, Mapping[str, tuple[str, str]]]) -> dict[str, Any]:
    values = row.get("attributes")
    if not isinstance(values, dict):
        return row
    shown = dict(values)
    for key, value in values.items():
        if key not in names:
            continue
        labels = list(dict.fromkeys(names[key].get(v, ("", v))[1] for v in _values_of(value)))
        shown[key] = labels if isinstance(value, (list, tuple, set, frozenset)) else (labels[0] if labels else value)
    return {**row, "attributes": shown}


async def name_rows(
    graph: IGraphDBProvider, context: EntityAccessContext, binding: attr.AttributeBinding | None,
    rows: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """``rows`` (as ``row_view`` gives them) with each PERSON and REFERENCE value named: one read per key for the rows
    given, never one per row."""
    keys = _ref_keys(binding)
    wanted: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        for key, value in (row.get("attributes") or {}).items():
            if key in keys:
                wanted[key].update(_values_of(value))
    if not wanted:
        return list(rows)
    names = await name_values(graph, context, binding, wanted)
    return [_named_row(r, names) for r in rows]


async def name_result(
    graph: IGraphDBProvider, context: EntityAccessContext, query: RecordQuery, binding: attr.AttributeBinding | None,
    result: RecordQueryResult, matched: Sequence[Row],
) -> None:
    """Name the PERSON and REFERENCE values ``result`` shows: its rows, the groups of a grouping by a PERSON key and the
    summaries ``describe`` reads. Two values named alike (two accounts of one person, two accounts no person is known
    for) are one group and one value, counted again over ``matched`` so a record holding both counts once."""
    keys = _ref_keys(binding)
    if not keys:
        return
    by = query.group_by
    grouped = str(by.field) if by is not None and by.field in keys else None
    wanted: dict[str, set[str]] = defaultdict(set)
    for row in [*result.rows, *result.in_order]:
        for key, value in (row.get("attributes") or {}).items():
            if key in keys:
                wanted[key].update(_values_of(value))
    if grouped is not None:
        wanted[grouped].update(g.key for g in result.groups)
    for key, summary in result.attribute_summaries.items():
        if key in keys:
            wanted[key].update(v for v, _ in summary.values)
    if not wanted:
        return
    names = await name_values(graph, context, binding, wanted)
    result.rows = [_named_row(r, names) for r in result.rows]
    result.in_order = [_named_row(r, names) for r in result.in_order]
    if grouped is not None:
        result.groups = _merged_groups(query, result.groups, names.get(grouped, {}), grouped, matched)
    for key, summary in result.attribute_summaries.items():
        if key in names:
            summary.values = _merged_values(summary.values, names[key], key, matched)


def _holding(matched: Sequence[Row], key: str, stored: set[str]) -> list[Row]:
    return [r for r in matched if keyword_set(attr.value_of(r, key) or [], Case.PRESERVE) & stored]


def _merged_groups(
    query: RecordQuery, groups: list[Group], names: Mapping[str, tuple[str, str]], key: str, matched: Sequence[Row],
) -> list[Group]:
    from app.modules.retrieval.record_query.evaluate import group_of

    by_name: dict[tuple[str, str], list[Group]] = {}
    for g in groups:
        by_name.setdefault(names.get(g.key, (g.key, g.label)), []).append(g)
    out = []
    for (group_key, label), parts in by_name.items():
        if len(parts) == 1:
            out.append(parts[0].model_copy(update={"key": group_key, "label": label}))
            continue
        out.append(group_of(query, group_key, label, _holding(matched, key, {g.key for g in parts})))
    return sorted(out, key=lambda g: (-g.count, g.label))


def _merged_values(
    values: list[tuple[str, int]], names: Mapping[str, tuple[str, str]], key: str, matched: Sequence[Row],
) -> list[tuple[str, int]]:
    by_name: dict[str, list[tuple[str, int]]] = {}
    for value, count in values:
        by_name.setdefault(names.get(value, (value, value))[1], []).append((value, count))
    out = [(label, parts[0][1] if len(parts) == 1 else len(_holding(matched, key, {v for v, _ in parts})))
           for label, parts in by_name.items()]
    return sorted(out, key=lambda kv: (-kv[1], kv[0]))


__all__ = [
    "MAX_UNRESOLVED_ACCOUNTS", "NO_OWN_ACCOUNT", "UNRESOLVED_ACCOUNTS", "Resolved", "TooManyPeople",
    "UnresolvedAccounts", "name_result", "name_rows", "name_values", "ref_conditions", "resolve",
]
