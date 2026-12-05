"""The part of a query a provider applies while it pages candidates.

Only top-level conditions on indexed facts go down: source, record type,
container, created or updated window, a person in a role, an organisation, a
link, an entity, and the records a text mention resolved to. They narrow the scan; the evaluator then decides every
condition again on the returned rows, so pushing one down never changes an
answer, only how many candidates are read. Field conditions such as status
or amount stay in the evaluator, where unknown values are counted.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, TypedDict

from app.modules.retrieval.record_fields import role_edges
from app.modules.retrieval.record_query.model import (
    EntityCondition,
    FieldCondition,
    LinkCondition,
    MentionCondition,
    OrganizationCondition,
    PersonCondition,
    walk_conditions,
)

if TYPE_CHECKING:
    from app.modules.retrieval.record_query.model import RecordQuery


class PushedPeople(TypedDict):
    edges: list[str]
    ids: list[str]


class PushedLinks(TypedDict):
    ids: list[str]
    relation: str | None


class PushedFacts(TypedDict, total=False):
    """The edges a row must carry whole, however many the record has: those
    that decide a condition or a group. Hydration bounds every other list."""

    people: list[str]
    person_edges: list[str]
    organizations: list[str]
    all_organizations: bool
    links: list[str]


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
    facts: PushedFacts


_LIST_FIELDS = {"source": "sources", "record_type": "record_types"}
_WINDOW_FIELDS = ("created", "updated")


def pushdown(query: RecordQuery) -> Pushdown:
    out: dict[str, Any] = {}
    for cond in query.where:
        if isinstance(cond, FieldCondition) and cond.field == "container" and cond.in_:
            # Kept apart, not intersected: a record in a subfolder of one named group is also in the group above it.
            out.setdefault("containers", []).append(list(cond.in_))
        elif isinstance(cond, FieldCondition) and cond.field in _LIST_FIELDS and cond.in_:
            key = _LIST_FIELDS[cond.field]
            values = [v.upper() for v in cond.in_]
            # Two conditions on one field must both hold: keep what they share.
            out[key] = sorted(set(out[key]) & set(values)) if key in out else values
        elif isinstance(cond, FieldCondition) and cond.field in _WINDOW_FIELDS:
            start, end = cond.bounds_ms()
            if cond.field in out:
                # Both windows must hold: the later start and the earlier end.
                starts = [x for x in (start, out[cond.field][0]) if x is not None]
                ends = [x for x in (end, out[cond.field][1]) if x is not None]
                start, end = (max(starts) if starts else None), (min(ends) if ends else None)
            out[cond.field] = [start, end]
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
    facts = _facts(query)
    if facts:
        out["facts"] = facts
    return Pushdown(**out)


def _facts(query: RecordQuery) -> PushedFacts:
    """The edges the evaluator decides on, nested conditions and grouping included."""
    people: list[str] = []
    organizations: list[str] = []
    links: list[str] = []
    for cond in walk_conditions(query.where):
        if isinstance(cond, PersonCondition):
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
        facts["person_edges"] = list(role_edges(by.person_role))
    if by is not None and by.organization:
        facts["all_organizations"] = True
    return facts


def is_selective(pushed: Pushdown) -> bool:
    """Whether the scan is narrowed by something indexed beyond source and type."""
    return any(pushed.get(k) for k in ("containers", "created", "updated", "people", "organizations", "links",
                                        "records", "entities"))


__all__ = ["PushedFacts", "PushedLinks", "PushedPeople", "Pushdown", "is_selective", "pushdown"]
