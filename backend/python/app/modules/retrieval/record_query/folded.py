"""Records counted by what they have in common: for a question that shows no record, a store hands over each combination of
the values the question decides on once, with how many admitted records hold it. ``evaluate`` judges a combination as it
judges a row. See ``docs/record-query.md``.

A value nobody asked for must not read as "no value": that would be a wrong number, said with confidence. So a combination
is an ``AskedRow``, which raises for a name it was not made with, and only a query made of the kinds listed in ``folds`` is
read this way; a kind added later is read record by record until somebody adds it here. A question that meets such a name is
read record by record too, with a line in the log: a field that ``row_fields`` does not know yet costs time and no answer.
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.connectors.core.base.data_processor.commenters import (
    COMMENTER_COUNT_FIELD,
    COMMENTER_EDGES_ROW_KEY,
)
from app.connectors.core.base.data_processor.partial_marks import AUTHORS_PARTIAL_FIELD
from app.models.page_labels import (
    PAGE_LABELS_PROPERTY,
    PAGE_LABELS_READ_AT_PROPERTY,
)
from app.modules.retrieval import carried_fields
from app.modules.retrieval.carried_fields import CORE_FIELD_WRITERS
from app.modules.retrieval.record_fields import (
    FIELDS,
    FILE_FIELDS,
    MAIL_CUT_LISTS,
    MAIL_RECIPIENT_LISTS,
    OLDER_NO_VALUE_FORMS,
    RECIPIENTS_PARTIAL_PROPERTY,
    ROW_NODES,
    ROW_SECTIONS,
    Store,
    recipients_partial_stored,
    role_edges,
)
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query.evaluate import (
    ASSIGNED_TO,
    ASSIGNEE_STATED_ROW_KEY,
    ATTACHED_FILE_ROW_KEY,
    AUTHORED_BY,
    COMMENTER,
    CONTENT_STATE,
    POSTING_APP,
    ROLE_CARRIERS,
    ROLES_HELD,
)
from app.modules.retrieval.record_query.model import (
    BUILTIN_AGGREGATES,
    AllOf,
    AnyOf,
    FieldCondition,
    Not,
    PersonCondition,
    is_attribute_key,
    walk_conditions,
)
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from app.modules.retrieval.record_query.model import RecordQuery

# What a row holds only when the engine read a parent, a role's carriers or an attribute, which no folded query asks for.
_SET_BY_THE_ENGINE = frozenset({"parentIds", "parent", "entities", "organizations", "links", ROLE_CARRIERS, ROLES_HELD, attr.NAMED, attr.EXTRACTED,
                                attr.UNDECIDED})
# Of a person, to tell whether they hold a role, and to say who they are.
_IN_A_ROLE = ("role", "id")
_BY_NAME = (*_IN_A_ROLE, "collection", "name", "email")
# The record's own properties that every answer is made from, whatever was asked: its type decides which fields it can hold.
_ALWAYS = (("recordType", "recordType"), ("indexingStatus", "indexingStatus"), ("hasIndexedCopy", "hasIndexedCopy"))
# Of a type node only the names in the row stand here: which property each is read from, ``ROW_NODES`` says to every read of rows.
# The nodes a state category is read from: a ticket's or a pull request's status stands in for a category never stored.
_WORK = {"ticket": ("status", "sourceStatus", "stateCategory"), "project": ("status", "stateCategory"), "pullRequest": ("status", "stateCategory")}
# What a field that a pull request holds too is read from there: its own value, or what the resolved date is worked out from.
_OF_A_PULL_REQUEST = {"labels": ("labels",), "milestone": ("milestone",), "resolved": ("closedAt", "mergedAt", *_WORK["pullRequest"])}
# What a mail field is read from beside the property it names: the other half of a thread's key, and for a recipient every list
# that may be cut, since one that is leaves it open who else there was.
_OF_A_MAIL = {
    "thread": ("mailboxId", "threadId"),
    "recipient_address": MAIL_RECIPIENT_LISTS, "recipient_domain": MAIL_RECIPIENT_LISTS,
}
# Which source a record is from decides whether a value it lacks is none or not known: of a mail, of a pull request's milestone,
# of a field that not every connector stores, and of who holds a role, and whether several people can. It also decides whether a
# stored value is an older word for none.
_SOURCE = ("connectorName", "connectorName")
_DERIVED = {
    "resolution_days": ("resolved", "created"),
    "deal_outcome": (("deal", "isClosed"), ("deal", "isWon")),
}


class NotAsked(RuntimeError):
    """A combination was asked for a value it was not read with. The answer cannot be counted; it is never "no value".
    ``name``: what the value is called in a row, which code alone says."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


def log_not_asked(logger: logging.Logger, name: str, **fields: object) -> None:
    """Says that a question was read record by record because ``row_fields`` does not ask for ``name``: add it there."""
    log_event(logger, "record_query.counted_one_by_one", level=logging.WARNING, field=name, **fields)


class AskedRow:
    """What ``times`` records have in common, read like a row. It is no dict and cannot be copied into one, so no step can
    lose the difference between "holds none" and "was not asked for"."""

    __slots__ = ("_absent", "_held", "times")
    __iter__ = None

    def __init__(self, held: Mapping[str, Any], *, absent: frozenset[str] = frozenset(), times: int = 1) -> None:
        self._held, self._absent, self.times = held, absent, times

    def __contains__(self, name: str) -> bool:
        if name in self._held:
            return True
        if name in self._absent:
            return False
        raise NotAsked(name)

    def __getitem__(self, name: str) -> Any:  # noqa: ANN401 - as the store returned it
        if name in self:
            return self._held[name]
        raise KeyError(name)

    def get(self, name: str, default: Any = None) -> Any:  # noqa: ANN401 - as the store returned it
        return self._held[name] if name in self else default


@dataclass(frozen=True)
class RowFields:
    """The values a query decides on, as (name in the row, property on the node), in one fixed order so that equal
    questions are one text to a store. A section with no name asks only whether the record has that node.
    ``commenter_edges``: also how many of its commenter edges reach a person of the organization, which no property holds.
    ``assignee_stated``: also whether its own node names an assignee, linked or not (``assigneeStated`` of a row): never whom.
    ``attached_file``: also whether a file of its own is stored with a chat record (``attachedFile`` of a row): never which."""

    record: tuple[tuple[str, str], ...]
    sections: dict[str, tuple[tuple[str, str], ...]] = field(default_factory=dict)
    person: tuple[str, ...] = ()
    #: Whether the request may see people: without it a row holds none, as one read in full.
    people_known: bool = True
    commenter_edges: bool = False
    assignee_stated: bool = False
    attached_file: bool = False

    @property
    def record_properties(self) -> list[str]:
        return [prop for _, prop in self.record]

    def section_properties(self, section: str) -> list[str]:
        return [prop for _, prop in self.sections[section]]

    def named(self, held: Sequence[Any]) -> dict[str, Any]:
        """The row of one combination as a store sends it: the values alone, the record's own first, then a list for each section
        (None: the record has no such node), then the number of commenter edges, whether an assignee is named, whether a file is attached, and the people."""
        own, *rest = held
        row: dict[str, Any] = dict(zip((name for name, _ in self.record), own, strict=True))
        for section, names in self.sections.items():
            node = rest.pop(0)
            row[section] = None if node is None else dict(zip((name for name, _ in names), node, strict=True))
        if self.commenter_edges:
            row[COMMENTER_EDGES_ROW_KEY] = rest.pop(0)
        if self.assignee_stated:
            row[ASSIGNEE_STATED_ROW_KEY] = rest.pop(0)
        if self.attached_file:
            row[ATTACHED_FILE_ROW_KEY] = rest.pop(0)
        if self.person:
            row["people"] = [dict(zip(self.person, person, strict=True)) for person in rest.pop(0)]
        return row

    def asked_row(self, row: Mapping[str, Any], times: int) -> AskedRow:
        """``row`` as a store returned it, guarded. A KeyError when the store left a name out."""
        held: dict[str, Any] = {name: row[name] for name, _ in self.record}
        for section, names in self.sections.items():
            node = row[section]
            held[section] = None if node is None else AskedRow({name: node[name] for name, _ in names})
        if self.commenter_edges:
            held[COMMENTER_EDGES_ROW_KEY] = row[COMMENTER_EDGES_ROW_KEY]
        if self.assignee_stated:
            held[ASSIGNEE_STATED_ROW_KEY] = row[ASSIGNEE_STATED_ROW_KEY]
        if self.attached_file:
            held[ATTACHED_FILE_ROW_KEY] = row[ATTACHED_FILE_ROW_KEY]
        absent = _SET_BY_THE_ENGINE
        if self.person:
            held["people"] = [AskedRow({name: p[name] for name in self.person}) for p in row["people"]]
        elif not self.people_known:
            absent |= {"people"}
        return AskedRow(held, absent=absent, times=times)

    def of(self, row: Mapping[str, Any]) -> dict[str, Any]:
        """The part of a whole row that this names, for a store that reads whole rows."""
        out: dict[str, Any] = {name: row.get(name) for name, _ in self.record}
        for section, names in self.sections.items():
            node = row.get(section)
            out[section] = {name: node.get(name) for name, _ in names} if node else None
        if self.commenter_edges:
            out[COMMENTER_EDGES_ROW_KEY] = row.get(COMMENTER_EDGES_ROW_KEY)
        if self.assignee_stated:
            out[ASSIGNEE_STATED_ROW_KEY] = row.get(ASSIGNEE_STATED_ROW_KEY)
        if self.attached_file:
            out[ATTACHED_FILE_ROW_KEY] = row.get(ATTACHED_FILE_ROW_KEY)
        if self.person:
            people = [{name: p.get(name) for name in self.person} for p in row.get("people") or []]
            out["people"] = sorted(people, key=lambda p: [str(p[name]) for name in self.person])
        return out


def _foldable_field(name: str | None) -> bool:
    """Whether ``row_fields`` knows where the values that tell the field are kept: on a node it has no entry for, they are read record by record."""
    if name is None or is_attribute_key(name) or name not in FIELDS:
        return False
    if name == POSTING_APP:  # its groups take the name on the newest record, which a combination cannot tell
        return False
    spec = FIELDS[name]
    if spec.pull_requests and name not in _OF_A_PULL_REQUEST:
        return False
    if spec.store is Store.DERIVED:
        return name in _DERIVED
    if spec.store in (Store.RECORD, Store.WORK):
        return True
    return spec.row_name in ROW_NODES.get(ROW_SECTIONS.get(spec.store, ""), {})


def _foldable_condition(cond: object) -> bool:
    if isinstance(cond, FieldCondition):
        return _foldable_field(cond.field)
    if isinstance(cond, PersonCondition):
        return not cond.asks_missing
    return isinstance(cond, AllOf | AnyOf | Not)


def folds(query: RecordQuery) -> bool:
    """Whether ``query``, as the engine runs it, may be counted by combinations."""
    by = query.group_by
    if query.limit or query.text is not None or query.describe:
        return False
    if query.aggregate.op != "count" and (query.aggregate.op not in BUILTIN_AGGREGATES or not _foldable_field(query.aggregate.field)):
        return False
    if by is not None and not (by.by_person or by.person_role is not None or _foldable_field(by.field or by.month)):
        return False
    return all(_foldable_condition(c) for c in walk_conditions(query.where))


def row_fields(query: RecordQuery, *, people_known: bool = True) -> RowFields:
    """What ``evaluate`` reads of a record to answer ``query``, which ``folds`` has let through."""
    by = query.group_by
    conditions = list(walk_conditions(query.where))
    # The store has decided which containers count, nested ones with them: a record's own is read only to tell it has none.
    names = [c.field for c in conditions if isinstance(c, FieldCondition) and (c.field != "container" or c.missing is not None)]
    names += [n for n in (query.aggregate.field, by and by.field, by and by.month) if n]
    record: set[tuple[str, str]] = {*_ALWAYS}
    sections: dict[str, set[tuple[str, str]]] = {}

    def on_its(section: str, *parts: str) -> None:
        sections.setdefault(section, set()).update((part, ROW_NODES[section][part]) for part in parts)

    def stored(name: str) -> None:
        """Where the field itself is kept."""
        spec = FIELDS[name]
        if spec.store is Store.DERIVED:
            for part in _DERIVED[name]:
                if isinstance(part, str):
                    stored(part)
                else:
                    on_its(*part)
        elif spec.store is Store.WORK:
            for section, held in _WORK.items():
                on_its(section, *held)
        elif spec.store is Store.RECORD:
            record.add((str(spec.row_name), str(spec.property)))
        else:
            on_its(ROW_SECTIONS[spec.store], str(spec.row_name))

    for name in dict.fromkeys((CONTENT_STATE, *names)):
        stored(name)
        spec = FIELDS[name]
        # ... and what else tells its value, or that a value it lacks is not known.
        if spec.pull_requests:
            on_its("pullRequest", *_OF_A_PULL_REQUEST[name])
        if name in FILE_FIELDS or spec.missing_is_unknown:
            on_its(ROW_SECTIONS[Store.FILE], "isFile")
        if name == "size_bytes":
            on_its(ROW_SECTIONS[Store.FILE], "sizeInBytes")
        if name == CONTENT_STATE and name in names:
            # A mail that stores no state is a draft or not, by its own flag.
            on_its(ROW_SECTIONS[Store.MAIL], "isDraft")
            record.add(_SOURCE)
        if name in _OF_A_MAIL:
            on_its(ROW_SECTIONS[Store.MAIL], *_OF_A_MAIL[name])
        if name in MAIL_CUT_LISTS and recipients_partial_stored():
            on_its(ROW_SECTIONS[Store.MAIL], RECIPIENTS_PARTIAL_PROPERTY)
        if name == "labels":
            # A page's are on its own node, with the time they were read, where its source stores them.
            record.add(_SOURCE)
            if carried_fields.PAGE_LABEL_CONNECTORS:
                on_its("webpage", PAGE_LABELS_PROPERTY, PAGE_LABELS_READ_AT_PROPERTY)
        if spec.store is Store.MAIL or name == "milestone" or name in CORE_FIELD_WRITERS or name in OLDER_NO_VALUE_FORMS:
            record.add(_SOURCE)
    grouped_by_person = by is not None and (by.by_person or by.person_role is not None)
    commenters = COMMENTER in {by and by.person_role, *(c.person.role for c in conditions if isinstance(c, PersonCondition))}
    if commenters:
        record.add((COMMENTER_COUNT_FIELD, COMMENTER_COUNT_FIELD))
    in_a_role = any(isinstance(c, PersonCondition) for c in conditions)
    if in_a_role or commenters or (people_known and grouped_by_person):
        record.add(_SOURCE)
    # Grouped by who holds a role that an assignee is in: one the record names and nothing links is told apart from nobody.
    named = grouped_by_person and ASSIGNED_TO in role_edges(by.person_role)
    # Grouped by who wrote it: a chat record says itself whether one of its authors may have no edge.
    if grouped_by_person and AUTHORED_BY in role_edges(by.person_role):
        record.add((AUTHORS_PARTIAL_FIELD, AUTHORS_PARTIAL_FIELD))
    # A chat record saved before its flag was has a file all the same when one is stored with it.
    attached = "has_file" in names
    person: tuple[str, ...] = ()
    if people_known and grouped_by_person:
        person = _BY_NAME
        record.add(("connectorId", "connectorId"))  # the apps that tell namesakes apart
    elif people_known and in_a_role:
        person = _IN_A_ROLE
    return RowFields(tuple(sorted(record)), {s: tuple(sorted(sections[s])) for s in sorted(sections)}, person, people_known, commenters, named, attached)


def _typed(value: Any) -> Any:  # noqa: ANN401 - as the store returned it
    """``value`` as a key that keeps 1, 1.0 and True apart, which Python calls equal."""
    if isinstance(value, dict):
        return tuple((name, _typed(v)) for name, v in sorted(value.items()))
    if isinstance(value, list):
        return "list", tuple(_typed(v) for v in value)
    return type(value).__name__, value


def fold_rows(rows: Iterable[Mapping[str, Any]], fields: RowFields) -> list[tuple[dict[str, Any], int]]:
    """Whole rows, folded here: for a store without a statement for it."""
    counts: Counter[Any] = Counter()
    first: dict[Any, dict[str, Any]] = {}
    for row in rows:
        asked = fields.of(row)
        key = _typed(asked)
        counts[key] += 1
        first.setdefault(key, asked)
    return [(first[key], n) for key, n in counts.items()]


__all__ = ["AskedRow", "NotAsked", "RowFields", "fold_rows", "folds", "log_not_asked", "row_fields"]
