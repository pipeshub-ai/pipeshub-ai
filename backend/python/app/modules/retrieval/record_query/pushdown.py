"""The part of a query a provider applies while it pages candidates.

Only top-level conditions on indexed facts go down: source, record type,
container, created or updated window, a person in a role, an organisation, a
link, an entity, and the records a text mention resolved to. They narrow the scan; the evaluator then decides every
condition again on the returned rows, so pushing one down never changes an
answer, only how many candidates are read. Field conditions such as status
or amount stay in the evaluator, where unknown values are counted.

A state category or list-field ``in`` goes down too, as a prune of known misses only:
the scan drops a record whose type node stores a value outside the wanted
ones and keeps every record it cannot judge (no stored state category, no stored
list, no type node), which the evaluator then state categories from the status or
counts unknown. A negated one or one inside ``any_of`` stays up: dropping
known misses is only safe for a condition that must hold.

A condition on a mail field that a store can compare whole goes down the same way (``mail``): the scan drops a mail
whose Mail node stores every property the condition reads with none of the wanted values, and keeps a mail with any of
them not stored, one whose recipient list is at the writers' cut, one of a connector that answers no mail field, and
every record with no Mail node. An ``any_of`` whose every branch is such a condition goes down as their union
(``any_mail``): a mail is dropped only when it is a known miss on every branch, so "mail involving an address" is
pruned too.

A condition an extension added goes down as what it resolved to: its own
conditions, as if written, and its walk as the roots to walk from; one not
resolved, or resolved to nothing, as a condition that names nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Required, TypedDict

from app.modules.attributes.canonical import Case, keyword_set
from app.modules.attributes.claims import UNREADABLE_NEEDLE
from app.modules.attributes.definition import ClaimMethod
from app.modules.retrieval.record_fields import (
    CHAT_FIELDS,
    CHAT_TYPES,
    FILE_FIELDS,
    MAIL_RECIPIENT_PROPERTIES,
    MAIL_TYPES,
    Store,
    field,
    role_edges,
    split_thread_key,
)
from app.modules.retrieval.record_query.model import (
    AnyOf,
    EntityCondition,
    ExtensionCondition,
    FieldCondition,
    LinkCondition,
    MentionCondition,
    OrganizationCondition,
    PersonCondition,
    walk_conditions,
)
from app.modules.retrieval.record_types import FILE_TYPES

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from app.modules.retrieval.record_query.attributes import AttributeBinding
    from app.modules.retrieval.record_query.model import RecordQuery


class PushedPeople(TypedDict):
    edges: list[str]
    ids: list[str]


class PushedLinks(TypedDict):
    ids: list[str]
    relation: str | None


class PushedList(TypedDict):
    property: str  # the Ticket (or pull request) node's list property, from the registry
    values: list[str]  # upper case; any of them


class PushedMail(TypedDict, total=False):
    properties: Required[list[str]]  # Mail node properties (``PUSHED_MAIL_PROPERTIES``); a wanted value in any keeps it
    values: Required[list[str | bool]]  # in stored form, compared exactly
    held: list[str]  # text properties that must be stored too before the entry drops a mail (the other half of a key)


class PushedAttribute(TypedDict):
    needle: str  # the key as a claim map's text holds it: '"<key>":'
    values: list[str]  # lower case; the source claim map's text holds one of them (empty: any value)
    chunk: int | None  # the values chunk whose stamp decides the key's connector value; None: no connector value


class PushedWalk(TypedDict):
    ids: list[str]  # the roots
    link_relations: list[str]  # RECORD_LINK relations a walk follows one hop out of a root
    depth: int  # containment levels below a root that count
    record_types: list[str]  # the record types a walk enters; every other record ends it
    link_direction: str  # "out", "in" or "any": the direction of the link hop
    root_children: bool  # whether the records the roots themselves contain are walked
    max_nodes: int  # records the walk reads at most
    containment: list[str]  # the containment relations followed below a root (both, or ATTACHMENT alone)


class PushedFacts(TypedDict, total=False):
    """The edges a row must carry whole, however many the record has: those
    that decide a condition or a group. Hydration bounds every other list."""

    people: list[str]
    person_edges: list[str]
    organizations: list[str]
    all_organizations: bool
    links: list[str]
    # Each row carries ``parentIds``: the records that contain it and that ``inside`` would reach it from (a
    # child's parent, an attachment's page or mail), which the engine admits.
    parents: bool


class Pushdown(TypedDict, total=False):
    """Every key present must hold (AND); a list inside one key is any of it (OR).
    ``facts`` alone is not a condition: it only tells hydration what to read whole.

    - ``sources``: ``Record.connectorName`` values.
    - ``record_types``: ``Record.recordType`` values.
    - ``containers``: each entry is a list of record group ids, any of which;
      a record in a nested group of one matches it.
    - ``created`` / ``updated``: ``[start_ms | None, end_ms | None]``, inclusive,
      on ``sourceCreatedAtTimestamp`` / ``sourceLastModifiedTimestamp``.
    - ``people``: each entry needs an edge of one of ``edges`` to one of ``ids``.
    - ``organizations``: each entry is a list of organisation ids, any of which;
      a record not classified yet also passes (classification writes MENTIONS).
    - ``links``: each entry needs a record link to one of ``ids`` (of
      ``relation`` when given), in either direction.
    - ``records``: each entry is a list of record ids, any of which (the
      records a text mention resolved to, ``MentionCondition``).
    - ``entities``: each ``{"type", "id"}`` must be connected as for
      ``get_entity_candidate_records``; for a type only classification links
      (``CLASSIFIED_ENTITY_TYPES``), a record not classified yet also passes.
    - ``state_categories``: each entry is a list of state categories; a record whose Ticket or
      Project node stores a ``stateCategory`` outside it is dropped, every
      other record (none stored, no such node) passes.
    - ``lists``: a record whose Ticket or pull request node stores ``property``
      with none of ``values`` (an empty list too) is dropped, every other record
      (property absent, no such node) passes. A stored value is compared trimmed and
      upper case; one outside printable ASCII always passes, as a store cannot
      put it in the evaluator's canonical form (NFC, Unicode case mapping).
    - ``walk``: only the records walked from ``ids`` (``extensions.Walk``)
      are candidates; the provider returns the walk's edges with them.
    - ``attributes``: a record is dropped only when the evaluator's verdict
      for it is provably false: its ``sourceAttributes`` text does not hold
      ``needle`` with one of ``values`` (lower case), its
      ``extractedAttributes`` text does not name the key (drafts and
      rejections are the evaluator's to judge), and, when ``chunk`` is set,
      the stored text shows its stamp of that chunk equals its
      ``sourceVersion`` (``stamp_current``). Every other record stays, for
      the evaluator to decide or count unknown.
    - ``role_missing``: each entry is a list of person-role edge types; a
      record with an edge of one of them to a person of the org is dropped
      (a known miss for "nobody holds the role"), every other record stays.
    - ``partial_mark``: a record property of ``PARTIAL_MARK_OF``; only
      records where it is not false, true or absent (the record query's probe
      of a role's lower bound, never a question's own condition). Absent reads
      as true: a record an older build wrote, or a path that missed the mark,
      may lack an edge. A filter on the question's own scan, never its start:
      an index of the marked records cannot find the absent ones.
    - ``mail``: a record is dropped only when it has a Mail node that stores every one of ``properties`` (a value or
      a list), none of them holding one of ``values``, no list among them at ``MAIL_RECIPIENTS_STORED_MAX`` entries,
      and its connector answers mail fields (``record_fields.answers_mail_fields``). Every other record stays.
    - ``any_mail``: each entry is a list of ``PushedMail``; a record is dropped only when every one of them would
      drop it.
    - ``any_attributes``: each entry is a list of key-only
      ``PushedAttribute``, any of which must keep the record by the same rule
      (an ``any_of`` of attribute conditions that each need their key).
    """

    sources: list[str]
    record_types: list[str]
    containers: list[list[str]]
    created: list[int | None]
    updated: list[int | None]
    people: list[PushedPeople]
    organizations: list[list[str]]
    links: list[PushedLinks]
    records: list[list[str]]
    entities: list[dict[str, str]]
    state_categories: list[list[str]]
    lists: list[PushedList]
    walk: PushedWalk
    role_missing: list[list[str]]
    attributes: list[PushedAttribute]
    any_attributes: list[list[PushedAttribute]]
    partial_mark: str
    mail: list[PushedMail]
    any_mail: list[list[PushedMail]]
    facts: PushedFacts


_LIST_FIELDS = {"source": "sources", "record_type": "record_types"}


def _keywords(values: Sequence[str]) -> list[str]:
    """The evaluator's canonical keywords of the asked values, upper case: a store comparing anything looser would drop
    a record the evaluator counts (a padded or decomposed value). Every field pushed this way is a ``VALUE`` field."""
    return sorted({k.upper() for k in keyword_set(list(values), Case.UPPER)})
_WINDOW_FIELDS = ("created", "updated")


def pushdown(query: RecordQuery, attributes: AttributeBinding | None = None, *, holders_only: bool = False) -> Pushdown:
    """``attributes`` binds the query's attribute keys; a key it does not bind, binds without the stored claims
    deciding it (``AttributeBinding.answers``), or binds after a change of its type (``type_gen``), prunes nothing:
    every record could be unknown for it.

    ``holders_only``: the caller counts a record only as a holder of a key, by a value or by its claims naming the key
    (``attributes.NAMED``), never by an unknown value. Both need the key in the record's stored claim text, so every
    attribute condition keeps just the records whose text holds the key, whatever the key's coverage and stamps."""
    out: dict[str, Any] = {}
    for cond in query.where:
        _push(cond, out, attributes, holders_only=holders_only)
    if "record_types" not in out and _about_files(query):
        # No other record can match, lack or be grouped by a file's own facts; without this, mail would use up the scan.
        out["record_types"] = sorted(FILE_TYPES)
    elif "record_types" not in out and _about_chat(query):
        # No other record can match, lack or be grouped by a chat record's own fields; without this, files and mail
        # would use up the scan.
        out["record_types"] = sorted(CHAT_TYPES)
    elif "record_types" not in out and _about_mail(query):
        # Likewise for a mail's own fields: without this, tickets and files would use up the scan.
        out["record_types"] = sorted(MAIL_TYPES)
    _hold_to_turn(out, query.turn_window)
    facts = _facts(query)
    if facts:
        out["facts"] = facts
    return Pushdown(**out)


def _fields_that_narrow(query: RecordQuery) -> set[str]:
    """The fields a condition every match must hold, the grouping or the aggregate reads; none when a record type is
    named anywhere (an any_of branch too), which is the asker's choice of types."""
    if any(isinstance(c, FieldCondition) and c.field == "record_type" for c in walk_conditions(query.where)):
        return set()
    named = {c.field for c in query.where if isinstance(c, FieldCondition) and not c.attribute}
    if query.group_by is not None:
        named.add(query.group_by.field)
    named.add(query.aggregate.field)
    return named


def _about_files(query: RecordQuery) -> bool:
    """Whether the fields that narrow ``query`` read a file's own facts."""
    return bool(_fields_that_narrow(query) & FILE_FIELDS)


def _about_chat(query: RecordQuery) -> bool:
    """Whether the fields that narrow ``query`` read a chat record's own field."""
    return bool(_fields_that_narrow(query) & CHAT_FIELDS)


def _about_mail(query: RecordQuery) -> bool:
    """Whether a condition every match must hold (an ``any_of`` all of whose branches are mail fields too), the
    grouping or the aggregate reads a mail's own fields."""
    if any(isinstance(c, FieldCondition) and c.field == "record_type" for c in walk_conditions(query.where)):
        return False
    named = {c.field for c in query.where if isinstance(c, FieldCondition) and not c.attribute}
    if query.group_by is not None and query.group_by.field is not None:
        named.add(query.group_by.field)
    named.add(query.aggregate.field)
    if any(isinstance(c, AnyOf) and all(_mail_condition(b) for b in c.any_of) for c in query.where):
        return True
    return any(_is_mail_field(n) for n in named if n)


def _is_mail_field(name: str) -> bool:
    try:
        return field(name).store is Store.MAIL
    except ValueError:
        return False


def _mail_condition(cond: object) -> bool:
    return isinstance(cond, FieldCondition) and not cond.attribute and _is_mail_field(cond.field)


# A mail field a store compares whole, and the Mail node properties it reads. ``subject`` is not one: it is matched
# case-folded, with the connectors' placeholders for none read as none. ``thread`` is two properties, below.
_MAIL_PUSHED: dict[str, tuple[str, ...]] = {
    "sender_address": ("fromAddress",), "sender_domain": ("fromDomain",),
    "recipient_address": MAIL_RECIPIENT_PROPERTIES, "recipient_domain": ("recipientDomains",),
    "has_attachment": ("hasAttachments",),
}


def _mail_entries(cond: FieldCondition) -> list[PushedMail]:
    """The ``mail`` entries that prune known misses of ``cond``, every one of which must keep a match."""
    values = list(cond.in_ or ())
    if cond.field == "thread":
        # Each half of the key on its own: a superset of the keys asked, so only known misses go.
        keys = [split_thread_key(v) for v in values]
        # A half drops a mail only beside the other: a mail with either half blank composes no thread, so is unknown.
        return [PushedMail(properties=["mailboxId"], values=sorted({m for m, _ in keys}), held=["threadId"]),
                PushedMail(properties=["threadId"], values=sorted({t for _, t in keys}), held=["mailboxId"])]
    if cond.field == "has_attachment":
        return [PushedMail(properties=["hasAttachments"], values=sorted({v == "TRUE" for v in values}))]
    return [PushedMail(properties=list(_MAIL_PUSHED[cond.field]), values=sorted(set(values)))]


def _pushable_mail(cond: object) -> bool:
    return (isinstance(cond, FieldCondition) and not cond.attribute and cond.missing is None and bool(cond.in_)
            and (cond.field in _MAIL_PUSHED or cond.field == "thread"))


def _push_any_mail(cond: AnyOf, out: dict[str, Any]) -> bool:
    """An ``any_of`` of mail conditions as their union; False (nothing pushed) when a branch is not one a single
    entry decides."""
    branches = [_mail_entries(b) for b in cond.any_of if _pushable_mail(b)]  # type: ignore[arg-type]
    if len(branches) != len(cond.any_of) or any(len(b) != 1 for b in branches):
        return False
    out.setdefault("any_mail", []).append([b[0] for b in branches])
    return True


_TURN_WINDOWS = (
    ("created", "source_created_after_ms", "source_created_before_ms"),
    ("updated", "source_updated_after_ms", "source_updated_before_ms"),
)


def _hold_to_turn(out: dict[str, Any], window: Mapping[str, int] | None) -> None:
    """The turn's date bounds are one more window each date must hold: the later start and the earlier end."""
    for key, after_key, before_key in _TURN_WINDOWS if window else ():
        start, end = window.get(after_key), window.get(before_key)
        if start is None and end is None:
            continue
        own = out.get(key) or [None, None]
        starts = [x for x in (start, own[0]) if x is not None]
        ends = [x for x in (end, own[1]) if x is not None]
        out[key] = [max(starts) if starts else None, min(ends) if ends else None]


def _value_needles(values: list[str]) -> list[str]:
    """The values as a claim map's text holds them, lower case; empty (prune by the key alone) when one of them may be
    stored escaped or in another normal form: non-ASCII text, a quote or a backslash. A record holding an unreadable
    marker is kept too: its value is unknown, never a known miss."""
    needles = [v.strip().lower() for v in values]
    if any(not n or not n.isascii() or not n.isprintable() or '"' in n or "\\" in n for n in needles):
        return []
    return sorted({*needles, UNREADABLE_NEEDLE})


def _pushed_values(cond: FieldCondition) -> list[str]:
    """The values a record must hold to stay: a PERSON or REFERENCE key's are its resolved stored values, with the
    accounts no person is known for (the evaluator counts those unknown); none (the key alone) when any other value may
    be unknown."""
    if cond.in_ is None:
        return []
    refs = cond.refs
    if refs is None:
        return _value_needles(cond.in_)
    if refs.unknown is None:
        return []
    return _value_needles(sorted(refs.matches | refs.unknown))


def _push_attribute(
    cond: FieldCondition, out: dict[str, Any], attributes: AttributeBinding | None, *, holders_only: bool = False,
) -> None:
    if cond.missing is True:
        # A record without the key is what is asked for; nothing can be dropped.
        return
    if holders_only:
        out.setdefault("attributes", []).append(PushedAttribute(needle=f'"{cond.field}":', values=[], chunk=None))
        return
    if attributes is None or not attributes.answers(cond.field):
        return
    d = attributes.definitions[cond.field]
    if d.type_gen > 0:
        # Retyped: a record read under the old type may hold, or lack, any value of the new one until it is read again,
        # which only the evaluator can tell (``values_pass.connector_stale``). Its stored text proves no miss.
        return
    out.setdefault("attributes", []).append(PushedAttribute(
        needle=f'"{cond.field}":', values=_pushed_values(cond),
        chunk=attributes.chunk(cond.field) if ClaimMethod.CONNECTOR in d.claim_methods else None,
    ))


def _push_any_attribute(
    cond: AnyOf, out: dict[str, Any], attributes: AttributeBinding | None, *, holders_only: bool = False,
) -> None:
    """An ``any_of`` whose every branch needs its key: a record holding none of the keys matches no branch."""
    branches: dict[str, PushedAttribute] = {}
    for part in cond.any_of:
        own: dict[str, Any] = {}
        if isinstance(part, FieldCondition) and part.attribute:
            _push_attribute(part, own, attributes, holders_only=holders_only)
        if not own.get("attributes"):
            return
        pushed: PushedAttribute = own["attributes"][0]
        branches[pushed["needle"]] = PushedAttribute(needle=pushed["needle"], values=[], chunk=pushed["chunk"])
    out.setdefault("any_attributes", []).append([branches[n] for n in sorted(branches)])


def _push(
    cond: object, out: dict[str, Any], attributes: AttributeBinding | None, *, holders_only: bool = False,
) -> None:
    if isinstance(cond, FieldCondition) and cond.attribute:
        _push_attribute(cond, out, attributes, holders_only=holders_only)
        return
    if isinstance(cond, AnyOf):
        if not _push_any_mail(cond, out):
            _push_any_attribute(cond, out, attributes, holders_only=holders_only)
        return
    if isinstance(cond, FieldCondition) and cond.missing is not None:
        # Decided in the engine: a store cannot tell an absent property from one it was not asked to read.
        return
    if isinstance(cond, FieldCondition) and cond.field == "container" and cond.in_:
        # Kept apart, not intersected: a record in a subfolder of one named group is also in the group above it.
        out.setdefault("containers", []).append(list(cond.in_))
    elif isinstance(cond, FieldCondition) and cond.field in _LIST_FIELDS and cond.in_:
        key = _LIST_FIELDS[cond.field]
        values = _keywords(cond.in_)
        # Two conditions on one field must both hold: keep what they share.
        out[key] = sorted(set(out[key]) & set(values)) if key in out else values
    elif isinstance(cond, FieldCondition) and cond.field == "state_category" and cond.in_:
        out.setdefault("state_categories", []).append(list(dict.fromkeys(cond.in_)))
    elif _pushable_mail(cond):
        out.setdefault("mail", []).extend(_mail_entries(cond))  # type: ignore[arg-type]
    elif isinstance(cond, FieldCondition) and field(cond.field).store is Store.MAIL:
        # Decided in the evaluator (``subject``): a store cannot read it as the evaluator does.
        return
    elif isinstance(cond, FieldCondition) and field(cond.field).store is Store.PULL_REQUEST:
        # Decided in the evaluator (``draft``, ``requested_team``): no store's prune reads the pull request node's own
        # fields, and a node written before them holds none, which a prune would read as a miss.
        return
    elif isinstance(cond, FieldCondition) and field(cond.field).store is Store.MESSAGE and field(cond.field).multi:
        # Decided in the evaluator (``posting_app``): a group value matches a key, any other value a name, and the
        # ticket-list pushdown below reads neither (every store refuses a property outside its ticket lists).
        return
    elif isinstance(cond, FieldCondition) and field(cond.field).multi and cond.in_:
        out.setdefault("lists", []).append(PushedList(
            property=str(field(cond.field).property), values=_keywords(cond.in_),
        ))
    elif isinstance(cond, FieldCondition) and cond.field in _WINDOW_FIELDS:
        start, end = cond.bounds_ms()
        if cond.field in out:
            # Both windows must hold: the later start and the earlier end.
            starts = [x for x in (start, out[cond.field][0]) if x is not None]
            ends = [x for x in (end, out[cond.field][1]) if x is not None]
            start, end = (max(starts) if starts else None), (min(ends) if ends else None)
        out[cond.field] = [start, end]
    elif isinstance(cond, PersonCondition) and cond.asks_missing:
        if cond.person.missing:
            # A record with an edge of the role is a known miss; every other record stays for the evaluator.
            out.setdefault("role_missing", []).append(list(role_edges(cond.person.role)))
    elif isinstance(cond, PersonCondition):
        out.setdefault("people", []).append(
            PushedPeople(edges=list(role_edges(cond.person.role)), ids=list(cond.person.ids or ())),
        )
    elif isinstance(cond, OrganizationCondition):
        out.setdefault("organizations", []).append(list(cond.organization.ids))
    elif isinstance(cond, LinkCondition):
        out.setdefault("links", []).append(PushedLinks(ids=list(cond.linked_to.ids), relation=cond.linked_to.relation))
    elif isinstance(cond, EntityCondition):
        out.setdefault("entities", []).append({"type": cond.entity.type, "id": cond.entity.id})
    elif isinstance(cond, MentionCondition) and cond.record_ids is not None:
        out.setdefault("records", []).append(sorted(cond.record_ids))
    elif isinstance(cond, ExtensionCondition):
        resolved = cond.resolution
        if resolved is None or resolved.matches_nothing:
            out.setdefault("records", []).append([])
            return
        for part in resolved.conditions:
            _push(part, out, attributes, holders_only=holders_only)
        if resolved.walk is not None:
            walk = resolved.walk
            out["walk"] = PushedWalk(ids=list(walk.root_ids), link_relations=list(walk.link_relations),
                                     depth=walk.depth, record_types=sorted(walk.record_types),
                                     link_direction=walk.link_direction, root_children=walk.root_children,
                                     max_nodes=walk.max_nodes, containment=list(walk.relations))


def _facts(query: RecordQuery) -> PushedFacts:
    """The edges the evaluator decides on, nested conditions and grouping included."""
    people: list[str] = []
    organizations: list[str] = []
    links: list[str] = []
    role_wide: list[str] = []
    for cond in _decided(query):
        if isinstance(cond, PersonCondition) and cond.asks_missing:
            role_wide += role_edges(cond.person.role)
        elif isinstance(cond, PersonCondition):
            people += cond.person.ids or ()
        elif isinstance(cond, OrganizationCondition):
            organizations += cond.organization.ids
        elif isinstance(cond, LinkCondition):
            links += cond.linked_to.ids
        elif isinstance(cond, EntityCondition) and cond.entity.type == "person":
            people.append(cond.entity.id)
        elif isinstance(cond, EntityCondition) and cond.entity.type == "organization":
            organizations.append(cond.entity.id)
    facts = PushedFacts()
    if people:
        facts["people"] = list(dict.fromkeys(people))
    if organizations:
        facts["organizations"] = list(dict.fromkeys(organizations))
    if links:
        facts["links"] = list(dict.fromkeys(links))
    by = query.group_by
    if by is not None and (by.by_person or by.person_role is not None):
        role_wide += role_edges(by.person_role)
    if role_wide:
        facts["person_edges"] = list(dict.fromkeys(role_wide))
    if by is not None and by.organization:
        facts["all_organizations"] = True
    if query.reads_parents:
        facts["parents"] = True
    return facts


def _decided(query: RecordQuery) -> list[object]:
    """Every condition, nested ones and those an extension resolved to included."""
    out: list[object] = []
    for cond in walk_conditions(query.where):
        out.append(cond)
        resolved = cond.resolution if isinstance(cond, ExtensionCondition) else None
        if resolved is not None:
            out += walk_conditions(list(resolved.conditions))
    return out


def is_selective(pushed: Pushdown) -> bool:
    """Whether the scan is narrowed by something indexed beyond source and type."""
    return any(pushed.get(k) for k in ("containers", "created", "updated", "people", "organizations", "links",
                                        "records", "entities", "walk"))


def pruned_keys(pushed: Pushdown) -> list[str]:
    """The attribute keys whose condition lets a store drop every record whose stored claims lack the key: no such
    record is read, so the evaluator can tell of none of them (neither a miss nor one the key does not apply to)."""
    needles = [a["needle"] for a in pushed.get("attributes", [])]
    needles += [a["needle"] for branch in pushed.get("any_attributes", []) for a in branch]
    return sorted({n[1:-2] for n in needles if n.startswith('"') and n.endswith('":')})


__all__ = ["pruned_keys", "PushedAttribute", "PushedFacts", "PushedLinks", "PushedList", "PushedMail", "PushedPeople", "PushedWalk", "Pushdown", "is_selective", "pushdown"]
