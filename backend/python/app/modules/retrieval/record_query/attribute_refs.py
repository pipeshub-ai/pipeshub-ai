"""PERSON and REFERENCE attribute values in a record query: what an ``in`` names, and how a shown value is named.

Identity mapping only: no access rule is read or added here. An ``in`` on a PERSON key reaches the engine as person
ids (``me``, or ids the tool resolved a name or an email to, as a person condition's); an ``in`` on a REFERENCE key as
record ids from an earlier result. Before the scan (``resolve``), once per asked value:

- a person becomes the stored values of their accounts on the key's own connector (``source_refs``): a member's by the
  user sync's link (``userAppRelation``), an outsider's by their source key, and an address form for each email.
  ``me`` is the asker's own accounts (every node of theirs) and address, never a person of the same name;
- a record becomes ``x:<external record id>`` only when the asker can read it and it belongs to the key's connector,
  so a record they cannot read matches as one that does not exist.

A record holding an account no person is known for is unknown for "is Alice", never a miss: the source may keep no
list of the accounts it could not name (``UNRESOLVED_ACCOUNTS``), and then every other value is unknown.

A grouping or a summary counts who or what a value names (``identities``, read before either is bounded), so two
accounts of one person are one group. After the scan (``name_result``), only the values an answer shows are named: a
person through ``labels_for``, a record by its title when the asker can read it, anything else by one fixed label, each
as ``attributes.Named`` so no formatter reads a title as a stored form. A stored id is never shown.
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
    group_people,
    labels_for,
    people_of,
)
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query.model import (
    FieldCondition,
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
NO_OWN_ACCOUNT = ("{label}: no account on its source is linked to you here and you have no email, so no record is "
                  "counted as naming you in it.")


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
    # A read cut at the limit drops nodes of the asker, and the accounts those hold would not count as ``me``.
    if sum(len(p.nodes) for p in own) >= MAX_PERSON_NODES:
        raise TooManyPeople(1)
    # The asker is every node of theirs, as a person condition's ``me`` is: an account linked to another node of the
    # same person names them too.
    own_nodes = {i for p in own for _, i in p.nodes} | ({context.user_key} if asks_self else set())
    own_email = next((p.email for p in own if p.email), "")
    notes: list[str] = []
    accounts_of: dict[str, dict[str, set[str]]] = {}
    for connector_id in sorted({binding.definitions[c.field].connector_id for c in conditions}):
        d = next(binding.definitions[c.field] for c in conditions if binding.definitions[c.field].connector_id == connector_id)
        nodes = sorted({i for p in persons for _, i in p.nodes} | own_nodes)
        rows = await graph.get_connector_accounts(context.org_id, connector_id, node_ids=nodes)
        accounts_of[connector_id] = _accounts_by_node(d, rows)
    unresolved = {cid: await _unresolved(graph, context.org_id, binding, cid) for cid in accounts_of}
    for cond in conditions:
        d = binding.definitions[cond.field]
        held = accounts_of[d.connector_id]
        matches: set[str] = set()
        for word in cond.in_ or ():
            if word.strip().casefold() == SELF_ID:
                mine = {a for node in own_nodes for a in held.get(node, set())}
                if (own_address := address(own_email)) is not None:
                    mine.add(own_address)
                if not mine:
                    notes.append(NO_OWN_ACCOUNT.format(label=d.label))
                matches |= mine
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


# ---------------------------------------------------------------- identities and shown values

#: Distinct stored values of one key read into identities for a grouping or a summary; past it a value is its own
#: identity (named later, one of the shown values), so the read stays bounded on any number of matches.
MAX_IDENTITY_VALUES = 5_000
#: Ids per identity read: a batch of the accounts read, and of ``people_of``, which reads at most ``MAX_PERSON_NODES``.
_ACCOUNT_BATCH = 1_000
_PEOPLE_BATCH = 100
_EMAIL_PAGE = 1_000
#: The identity of every PERSON value no person the asker may see is known for, and of every REFERENCE value whose
#: record they cannot open: one group, one summary value, a record counted once.
UNNAMED_PERSON_KEY = "unnamed person"
UNNAMED_RECORD_KEY = "unnamed record"


def _chunks(items: Sequence[str], size: int) -> list[Sequence[str]]:
    return [items[i:i + size] for i in range(0, len(items), size)]


def identity_keys(query: RecordQuery, binding: attr.AttributeBinding | None) -> dict[str, AttributeDefinition]:
    """The PERSON and REFERENCE keys whose values a grouping or a summary counts: by who or what they name."""
    refs = _ref_keys(binding)
    by = query.group_by
    wanted = {str(by.field)} if by is not None and by.field else set()
    wanted |= set(query.describe)
    return {k: d for k, d in refs.items() if k in wanted}


async def identities(
    graph: IGraphDBProvider, context: EntityAccessContext, query: RecordQuery, binding: attr.AttributeBinding | None,
    rows: Sequence[Row],
) -> Identities:
    """For each key ``identity_keys`` names, each stored value ``rows`` hold mapped to who or what it names, before any
    grouping or summary is bounded: a person's key (``Person.ids[0]``, every account, address and node of theirs
    alike), a readable record's id, or the key of the unnamed ones. So two accounts of one person are one group however
    their counts rank. Reads are batched by value, never per row. Past ``MAX_IDENTITY_VALUES`` a value is its own
    identity and the key is ``cut``: its counts may split a person.

    Raises:
        EntityAccessError: a read failed.
        TooManyPeople: one person holds too many nodes to be read whole.
    """
    out: dict[str, dict[str, str]] = {}
    cut: set[str] = set()
    for key, d in identity_keys(query, binding).items():
        stored = sorted({v for r in rows for v in _values_of(attr.value_of(r, key))})
        kept, beyond = stored[:MAX_IDENTITY_VALUES], stored[MAX_IDENTITY_VALUES:]
        try:
            found = (await _person_identities(graph, context, d, kept) if d.type is AttributeType.PERSON
                     else await _record_identities(graph, context, d, kept))
        except (EntityAccessError, TooManyPeople):
            raise
        except Exception as exc:
            raise EntityAccessError("Record query failed") from exc
        unnamed = UNNAMED_PERSON_KEY if d.type is AttributeType.PERSON else UNNAMED_RECORD_KEY
        out[key] = {**{v: found.get(v, unnamed) for v in kept}, **{v: v for v in beyond}}
        if beyond:
            cut.add(key)
    return Identities(out, frozenset(cut))


@dataclass(frozen=True)
class Identities:
    #: By key: each stored value's identity.
    values: dict[str, dict[str, str]]
    #: Keys with more distinct values than were read into identities: their counts are not exact.
    cut: frozenset[str] = frozenset()


async def _nodes_of_values(
    graph: IGraphDBProvider, context: EntityAccessContext, d: AttributeDefinition, wanted: Sequence[str],
) -> dict[str, str]:
    """Each stored PERSON value of ``wanted`` mapped to a node of who it names: an account to the node holding it, an
    address to a node with that email (as a condition matches an address), a member's before an outsider's."""
    return {**await _nodes_of_addresses(graph, context, wanted), **await _nodes_of_accounts(graph, context, d, wanted)}


async def _nodes_of_addresses(
    graph: IGraphDBProvider, context: EntityAccessContext, wanted: Sequence[str],
) -> dict[str, str]:
    emails = {v: ref.value for v in wanted if (ref := parse(v)) is not None and ref.kind is RefKind.ADDRESS}
    node_of: dict[str, str] = {}
    for batch in _chunks(sorted(set(emails.values())), _ACCOUNT_BATCH):
        after: tuple[str, str] | None = None
        while True:
            page = await graph.find_nodes_by_emails(context.org_id, list(batch), limit=_EMAIL_PAGE, after=after)
            for node in page:
                email = str(node.get("email") or "").strip().casefold()
                if email and node.get("id") and (email not in node_of or node.get("collection") == CollectionNames.USERS.value):
                    node_of[email] = str(node["id"])
            if len(page) < _EMAIL_PAGE:
                break
            after = (str(page[-1].get("collection") or ""), str(page[-1]["id"]))
    return {stored: node_of[email] for stored, email in emails.items() if email in node_of}


async def _nodes_of_accounts(
    graph: IGraphDBProvider, context: EntityAccessContext, d: AttributeDefinition, wanted: Sequence[str],
) -> dict[str, str]:
    """Each stored account of ``wanted`` mapped to the node holding it: a member's before an outsider's."""
    ids = {v: ref.value for v in wanted if (ref := parse(v)) is not None and ref.kind is RefKind.ACCOUNT}
    sids = sorted(set(ids.values()))
    node_of: dict[str, str] = {}
    for batch in _chunks(sids, _ACCOUNT_BATCH):
        keys = sorted({k for sid in batch for k in person_source_keys(d.connector_name, d.connector_id, sid)})
        for row in await graph.get_connector_accounts(context.org_id, d.connector_id, source_ids=list(batch),
                                                      source_keys=keys):
            sid = row.get("sourceUserId") or source_id_of_key(d.connector_name, d.connector_id, row.get("sourceKey") or "")
            if sid and row.get("id") and (sid not in node_of or row.get("collection") == CollectionNames.USERS.value):
                node_of[sid] = str(row["id"])
    return {stored: node_of[sid] for stored, sid in ids.items() if sid in node_of}


async def _people_by_node(graph: IGraphDBProvider, org_id: str, nodes: Iterable[str]) -> dict[str, Person]:
    """The person of each of ``nodes``, every node of theirs read. A read reaches at most ``MAX_PERSON_NODES`` nodes
    (the asked and their email mates), so a batch that reaches it is read again in halves: a person read short would
    be split across groups. One node whose person alone reaches it is too many to count whole.

    Raises:
        TooManyPeople: one person holds ``MAX_PERSON_NODES`` nodes or more.
    """
    out: dict[str, Person] = {}
    pending = _chunks(sorted(set(nodes)), _PEOPLE_BATCH)
    while pending:
        batch = pending.pop()
        found = await graph.get_person_nodes(org_id, list(batch), limit=MAX_PERSON_NODES)
        if len(found) >= MAX_PERSON_NODES:
            if len(batch) == 1:
                raise TooManyPeople(1)
            half = len(batch) // 2
            pending += [batch[:half], batch[half:]]
            continue
        for person in group_people(found):
            out.update(dict.fromkeys(person.ids, person))
    return out


async def _person_identities(
    graph: IGraphDBProvider, context: EntityAccessContext, d: AttributeDefinition, wanted: Sequence[str],
) -> dict[str, str]:
    node_of = await _nodes_of_values(graph, context, d, wanted)
    people = await _people_by_node(graph, context.org_id, node_of.values())
    return {stored: people[node].ids[0] for stored, node in node_of.items() if node in people}


async def _readable_targets(
    graph: IGraphDBProvider, context: EntityAccessContext, d: AttributeDefinition, wanted: Sequence[str],
) -> dict[str, Any]:
    """Each stored reference of ``wanted`` mapped to its record, when the asker can read it."""
    ids = {v: ref.value for v in wanted if (ref := parse(v)) is not None and ref.kind is RefKind.RECORD}
    found: dict[str, Any] = {}
    for batch in _chunks(sorted(set(ids.values())), _ACCOUNT_BATCH):
        found.update(await graph.get_records_by_connector_external_ids(d.connector_id, list(batch)))
    key_of = {ext: str(r.id) for ext, r in found.items() if getattr(r, "id", None)}
    readable = await admitted_node_ids(graph, context, sorted(set(key_of.values()))) if key_of else frozenset()
    return {stored: found[ext] for stored, ext in ids.items() if key_of.get(ext) in readable}


async def readable_titles(
    graph: IGraphDBProvider, context: EntityAccessContext, record_ids: Iterable[str],
) -> dict[str, str]:
    """``{record id: title}`` of each of ``record_ids`` the asker can open; any other is left out, so its title is never
    told."""
    wanted = sorted({i for i in record_ids if i})
    readable = await admitted_node_ids(graph, context, wanted) if wanted else frozenset()
    if not readable:
        return {}
    found = await graph.get_records_by_record_ids(sorted(readable), context.org_id, fields=["recordName"],
                                                 raise_on_error=True)
    out = {str(r.get("_key") or r.get("id") or ""): str(r.get("recordName") or "") for r in found}
    return {i: title for i, title in out.items() if i in readable and title}


async def _record_identities(
    graph: IGraphDBProvider, context: EntityAccessContext, d: AttributeDefinition, wanted: Sequence[str],
) -> dict[str, str]:
    return {stored: str(r.id) for stored, r in (await _readable_targets(graph, context, d, wanted)).items()}


async def name_values(
    graph: IGraphDBProvider, context: EntityAccessContext, binding: attr.AttributeBinding | None,
    values: Mapping[str, Iterable[str]],
) -> dict[str, dict[str, attr.Named]]:
    """For each PERSON or REFERENCE key, each of ``values`` named: ``{key: {value: label}}``. A value is a stored form
    or an identity (``identities``). A person is named by ``label_for``, a readable record by its title, anything else
    by one fixed label."""
    out: dict[str, dict[str, attr.Named]] = {}
    if binding is None:
        return out
    viewer = Viewer.of_install()
    for key, given in values.items():
        d = binding.definitions.get(key)
        wanted = sorted({v for v in given if isinstance(v, str)})
        if d is None or d.type not in REF_TYPES or not wanted:
            continue
        try:
            named = (await _name_people(graph, context, d, wanted, viewer) if d.type is AttributeType.PERSON
                     else await _name_records(graph, context, d, wanted))
        except (EntityAccessError, TooManyPeople):
            raise
        except Exception as exc:
            raise EntityAccessError("Record query failed") from exc
        unnamed = attr.UNNAMED_PERSON if d.type is AttributeType.PERSON else attr.UNNAMED_RECORD
        out[key] = {v: attr.Named(named.get(v, unnamed)) for v in wanted}
    return out


async def _name_people(
    graph: IGraphDBProvider, context: EntityAccessContext, d: AttributeDefinition, wanted: Sequence[str], viewer: Viewer,
) -> dict[str, str]:
    stored = [v for v in wanted if parse(v) is not None]
    node_of = await _nodes_of_values(graph, context, d, stored) if stored else {}
    # An identity is a person's key already; the unnamed key names nobody.
    node_of.update({v: v for v in wanted if parse(v) is None and v != UNNAMED_PERSON_KEY})
    people = await _people_by_node(graph, context.org_id, node_of.values())
    shown = {v: people[n] for v, n in node_of.items() if n in people}
    # Namesakes among the people shown are told apart as a grouping by person tells them apart.
    distinct = list({p.ids[0]: p for p in shown.values()}.values())
    label_of = dict(zip((p.ids[0] for p in distinct), labels_for(distinct, viewer), strict=True))
    return {v: label_of[p.ids[0]] for v, p in shown.items()}


async def _name_records(
    graph: IGraphDBProvider, context: EntityAccessContext, d: AttributeDefinition, wanted: Sequence[str],
) -> dict[str, str]:
    stored = [v for v in wanted if parse(v) is not None]
    out = {v: (r.record_name or str(r.id)) for v, r in (await _readable_targets(graph, context, d, stored)).items()}
    ids = [v for v in wanted if parse(v) is None and v != UNNAMED_RECORD_KEY]
    # An identity is a record the asker can read: ``identities`` kept no other.
    if ids:
        found = await graph.get_records_by_record_ids(ids, context.org_id, fields=["recordName"], raise_on_error=True)
        out.update({str(r.get("_key") or r.get("id")): str(r.get("recordName") or r.get("_key") or r.get("id"))
                    for r in found})
    return out


def _ref_keys(binding: attr.AttributeBinding | None) -> dict[str, AttributeDefinition]:
    if binding is None:
        return {}
    return {k: d for k, d in binding.definitions.items() if d.type in REF_TYPES}


def _values_of(value: object) -> list[str]:
    if isinstance(value, (list, tuple, set, frozenset)):
        return [v for v in value if isinstance(v, str)]
    return [value] if isinstance(value, str) else []


def _named_row(row: dict[str, Any], names: Mapping[str, Mapping[str, attr.Named]]) -> dict[str, Any]:
    values = row.get("attributes")
    if not isinstance(values, dict):
        return row
    shown = dict(values)
    for key, value in values.items():
        if key not in names:
            continue
        labels = list(dict.fromkeys(names[key][v] for v in _values_of(value) if v in names[key]))
        shown[key] = labels if isinstance(value, (list, tuple, set, frozenset)) else (labels[0] if labels else value)
    return {**row, "attributes": shown}


async def name_result(
    graph: IGraphDBProvider, context: EntityAccessContext, query: RecordQuery, binding: attr.AttributeBinding | None,
    result: RecordQueryResult,
) -> None:
    """Name the PERSON and REFERENCE values ``result`` shows: its rows (stored forms), and the groups of a grouping and
    the summaries ``describe`` reads (identities, counted before they were bounded). One read per key for what is
    shown."""
    keys = _ref_keys(binding)
    if not keys:
        return
    by = query.group_by
    grouped = str(by.field) if by is not None and by.field in keys else None
    wanted = _shown_in([*result.rows, *result.in_order], keys)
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
        named = names.get(grouped, {})
        result.groups = [g.model_copy(update={"label": named.get(g.key, g.label)}) for g in result.groups]
    for key, summary in result.attribute_summaries.items():
        if key in names:
            summary.values = [(names[key].get(v, attr.Named(v)), n) for v, n in summary.values]


def _shown_in(rows: Sequence[Mapping[str, Any]], keys: Mapping[str, AttributeDefinition]) -> dict[str, set[str]]:
    wanted: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        for key, value in (row.get("attributes") or {}).items():
            if key in keys:
                wanted[key].update(_values_of(value))
    return wanted


async def name_views(
    graph: IGraphDBProvider, context: EntityAccessContext, binding: attr.AttributeBinding | None,
    views: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """``views`` (``row_view`` rows listed beside the page: a ranking, possible matches) with their PERSON and
    REFERENCE values named as the page's are. One read per key for every view.

    Raises:
        EntityAccessError: a read failed.
        TooManyPeople: one person holds too many nodes to be read whole.
    """
    keys = _ref_keys(binding)
    wanted = _shown_in(views, keys) if keys else {}
    if not wanted:
        return list(views)
    names = await name_values(graph, context, binding, wanted)
    return [_named_row(v, names) for v in views]


__all__ = [
    "MAX_IDENTITY_VALUES", "MAX_UNRESOLVED_ACCOUNTS", "NO_OWN_ACCOUNT", "UNNAMED_PERSON_KEY", "UNNAMED_RECORD_KEY",
    "UNRESOLVED_ACCOUNTS", "Identities", "Resolved", "TooManyPeople", "UnresolvedAccounts", "identities", "identity_keys",
    "name_result", "name_values", "name_views", "ref_conditions", "resolve",
]
