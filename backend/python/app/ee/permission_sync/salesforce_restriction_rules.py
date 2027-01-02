# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""Which tasks Salesforce's restriction rules leave a person.

``UserRecordAccess`` does not know these rules: it still answers Read for a task a rule hides. Of the objects the
connector syncs, only tasks can have them (https://developer.salesforce.com/docs/platform/restriction-rules/guide/restriction-rules-about.html).
A rule says whom it concerns (``UserCriteria``) and which records it leaves them (``RecordFilter``), each as one
comparison. Who holds View All Data sees all tasks whatever the rules say.

What is not certain is hidden. A rule does not concern somebody only when its user part is certainly no, and it leaves
them a task only when its record part is certainly yes. So a user part that cannot be worked out concerns everybody, each
of whom keeps what the record part leaves them, and a record part that cannot be worked out leaves them nothing.
``unclear`` names the rule for the admin.

What counts as certain is how a live org answered. One of its answers stays a doubt, as it sets people free and need not
hold for other fields: a person's department had to have the capitals of the user part. Whether a rule can name an entry
of a picklist by its label could not be tried.
"""

from __future__ import annotations

import operator
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from functools import cache, lru_cache, reduce
from typing import TYPE_CHECKING, Any, NamedTuple

from app.connectors.sources.salesforce.eligibility import VIEW_ALL_DATA_SOQL
from app.connectors.sources.salesforce.field_security import refused_for_good
from app.connectors.sources.salesforce.soql_fields import id_batches, query_bytes
from app.connectors.sources.salesforce.sync_window import soql_datetime
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterable

    from app.connectors.sources.salesforce.eligibility import RowPages

# On the Tooling API.
RULES_SOQL = (
    "SELECT Id, DeveloperName, IsActive, TargetEntity, EnforcementType, UserCriteria, RecordFilter FROM RestrictionRule"
)
# Only Enterprise, Performance, Unlimited and Developer Edition have such rules. Those named here have none for certain
# ("Team" is Group Edition); any other name may be of one that has.
EDITION_SOQL = "SELECT OrganizationType FROM Organization"
EDITIONS_WITHOUT_RULES = frozenset({
    "Professional Edition", "Team Edition", "Personal Edition", "Contact Manager Edition", "Base Edition",
})
TASK_ID_PREFIX = "00T"      # every task's id begins so

# A custom permission, the sets that give it, and whom such a set is assigned to now. A permission set group has a set of
# its own, which is among them exactly when the group gives the permission: not when it mutes it.
_PERMISSION_SOQL = "SELECT Id, NamespacePrefix FROM CustomPermission WHERE DeveloperName = '{name}'"
_GIVEN_BY_SOQL = "SELECT ParentId FROM SetupEntityAccess WHERE SetupEntityId = '{permission}'"
_ANY_GIVEN_SOQL = "SELECT ParentId FROM SetupEntityAccess LIMIT 1"
_ASSIGNED_SOQL = (
    "SELECT AssigneeId, PermissionSet.HasActivationRequired FROM PermissionSetAssignment "
    "WHERE (ExpirationDate = null OR ExpirationDate > {now}) AND PermissionSetId IN "
)

_IDS_PER_QUERY = 500
_PATH = r"[a-z]\w*(?:\.[a-z]\w*)*"
_SIDE = re.compile(
    rf"\$User\.(?P<user>{_PATH})|\$Permission\.(?P<permission>[a-z]\w*)|Owner:User\.(?P<owner>{_PATH})"
    rf"|(?P<flag>true|false)\b|(?P<number>-?\d+(?:\.\d+)?)"
    rf"|'(?P<quoted>[^'\\]*)'|(?P<task>{_PATH})",
    re.ASCII | re.IGNORECASE,
)
# How values compare, by the field's type in describe. Of any other type (currency, percent, date, multi-select, encrypted)
# the value the API answers with need not be the one a rule compares.
_KINDS = {
    "id": "id", "reference": "id", "boolean": "flag", "int": "number", "double": "number",
    **dict.fromkeys(("string", "picklist", "combobox", "email", "phone", "url"), "text"),
}
_ID = re.compile(r"[A-Za-z0-9]{15}(?:[A-Za-z0-9]{3})?")
_ID_TAIL = "ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"
# What a person's field holds when the connected user may not see it, or it is not certain.
_UNKNOWN = object()
# What a task's field holds behind an empty lookup, or of an owner that is a queue: like an empty one, not surely the same.
_NOTHING = ""


class _Field(NamedTuple):
    of: str      # "Task", or of the person who looks: "User", and "Permission" for a custom permission they may hold
    path: str
    owned: bool = False      # a field of the user who owns the task (``Owner:User.path``)


class _Fixed(NamedTuple):
    kind: str      # "flag", "number" or "quoted"
    text: str


@dataclass(frozen=True)
class TaskRule:
    name: str
    # A field and what it has to equal: a field of the User, or a fixed value (a custom permission: only that). None, in
    # both: cannot be worked out.
    concerns: tuple[_Field, _Field | _Fixed] | None
    leaves: tuple[_Field, _Field | _Fixed] | None


def task_rules(rows: Iterable[dict[str, Any]]) -> list[TaskRule]:
    """The active rules that hide tasks. A scoping rule hides nothing: it only presets what lists show."""
    rules = []
    for row in rows:
        kind = str(row.get("EnforcementType")).lower()
        if row.get("IsActive") is False or kind == "scoping" or str(row.get("TargetEntity") or "Task").lower() != "task":
            continue
        rules.append(TaskRule(
            name=str(row.get("DeveloperName") or row.get("Id")),
            concerns=_comparison(row.get("UserCriteria"), "User"),
            leaves=_comparison(row.get("RecordFilter"), "Task") if kind == "restrict" else None,
        ))
    return rules


def _comparison(criteria: object, of: str) -> tuple[_Field, _Field | _Fixed] | None:
    """The sides of ``a = b``, the field of ``of`` first. None for anything else: another operator, AND, OR, a function."""
    text = criteria.strip() if isinstance(criteria, str) else ""
    left = _SIDE.match(text)
    rest = text[left.end():].lstrip() if left else ""
    right = _SIDE.fullmatch(rest[1:].strip()) if rest.startswith("=") else None
    if left is None or right is None:
        return None
    one, other = _side(left), _side(right)
    if isinstance(other, _Field) and other.of != "User":
        one, other = other, one
    if isinstance(one, _Field) and one.of == of and (isinstance(other, _Fixed) or other.of == "User"):
        return one, other
    if of == "User" and isinstance(one, _Field) and one.of == "Permission" and isinstance(other, _Fixed):
        return one, other
    return None


def _side(found: re.Match[str]) -> _Field | _Fixed:
    kind, text = str(found.lastgroup), found[str(found.lastgroup)]
    if kind in ("user", "permission", "task", "owner"):
        return _Field(kind.title() if kind != "owner" else "Task", text, owned=kind == "owner")
    return _Fixed(kind, text)


@lru_cache(maxsize=10_000)      # asked for each task, of few owners
def _full_id(text: str) -> str | None:
    """A Salesforce id in its 18 characters, None for other text: the last three say which of the first 15 are capitals."""
    if not _ID.fullmatch(text):
        return None
    tail = "".join(
        _ID_TAIL[sum(1 << bit for bit, char in enumerate(text[start:start + 5]) if char.isupper())] for start in (0, 5, 10)
    )
    full = text[:15] + tail
    return full if text in (text[:15], full) else None


def _exact(kind: str, value: object) -> object:
    """Two values that have this in common are certainly equal to Salesforce (two empty ones apart)."""
    if kind == "id" and isinstance(value, str):
        return _full_id(value) or value
    return value.lower() if kind == "caseless" and isinstance(value, str) and value.isascii() else value


def _loose(kind: str, value: object) -> object:
    """Two values that do not have this in common are certainly different to Salesforce. Capitals, accents and blanks in a
    text may not count, nor a blank before an id, and an empty field can count as an empty text, zero or unchecked."""
    if not isinstance(value, str):
        return value or None
    if kind == "id":
        return _exact(kind, value.strip()) or None
    if not value.isascii():
        value = "".join(char for char in unicodedata.normalize("NFKD", value) if not unicodedata.combining(char))
    return " ".join(value.casefold().split()) or None


def same(kind: str, one: object, other: object, *, of_task: bool = False) -> bool | None:
    """Whether Salesforce takes the two values for equal, None when that is not certain. ``of_task``: in the record part,
    where two empty lookups are equal."""
    if one is _UNKNOWN or other is _UNKNOWN:
        return None
    if _exact(kind, one) == _exact(kind, other) and (one is not None or (of_task and kind == "id")):
        return True
    return None if _loose(kind, one) == _loose(kind, other) else False


def _given(kind: str, fixed: _Fixed, of: str) -> str | float | bool | None:
    """The value a rule gives for a field of ``of``, None when it is not certain what it stands for. Ids with commas between
    them are one text to Salesforce, which no id equals. So is a text with a comma in the user part; of one in the record
    part that is not known."""
    if fixed.kind != "quoted":
        return None if fixed.kind != kind else float(fixed.text) if kind == "number" else fixed.text.lower() == "true"
    if kind == "id":
        return fixed.text if all(_full_id(one.strip()) for one in fixed.text.split(",")) else None
    separators = ";" if of == "User" else ",;"
    return fixed.text if kind == "text" and not any(char in fixed.text for char in separators) else None


class TaskAccess:
    """What the rules leave each person: ``read`` asks for the values once, then ``left_to`` answers from memory."""

    def __init__(
        self, rules: list[TaskRule] | None, rows: RowPages, describe: Callable[[str], Awaitable[dict[str, Any] | None]],
    ) -> None:
        """``rules`` None: not known, so only who holds View All Data sees a task. ``rows``: the pages of a query.
        ``describe``: an object's describe answer, None when the connected user may not see the object."""
        self.rules = rules
        self._rows = rows
        self._describe = describe
        # The ids asked about, and by field what each holds.
        self._ids: dict[str, Collection[str]] = {}
        self._values: dict[_Field, dict[str, object]] = {}
        # Whom certainly no rule concerns: everybody else sees only what is in ``_left``.
        self._free: set[str] = set()
        # Per rule the people it may concern, each with the tasks it leaves them: one set for all with the same value.
        self._left: list[dict[str, Collection[str]]] = []
        self.unclear: set[str] = set()
        # The connected user does not see every person asked about. A task it does not see is open to nobody anyway: of such
        # a one, as of one that was deleted, Salesforce does not say who can read it.
        self.unseen = False

    async def read(self, people: Collection[str], tasks: Collection[str]) -> None:
        """``people`` and ``tasks``: Salesforce ids. Raises an answer that may pass (an outage, the spent allowance):
        without the values nobody can be told from anybody."""
        if self.rules == []:
            return
        self._free = await self._see_all()
        bound = sorted(set(people) - self._free)
        self._ids = {"User": bound, "Task": tasks}
        for rule in self.rules or ():
            concerned = await self._concerned(rule)
            if concerned is None:
                self.unclear.add(rule.name)
                concerned = bound
            left = await self._tasks_left(rule, concerned) if concerned else {}
            if left is None:
                self.unclear.add(rule.name)
                left = dict.fromkeys(concerned, frozenset())
            self._left.append(left)
        self._values.clear()      # of 200,000 tasks they are most of what this holds
        if self.rules is not None:
            self._free.update(person for person in bound if not any(person in left for left in self._left))

    def close(self) -> None:
        """After a ``read`` that failed: leave tasks only to who is known to hold View All Data."""
        self._left = []

    def left_to(self, *accounts: str) -> Collection[str] | None:
        """The tasks the rules leave to the holder of these Salesforce accounts, None when no rule concerns them.
        Salesforce applies one rule to a person: with more, this leaves less."""
        if self.rules == [] or not self._free.isdisjoint(accounts):
            return None
        found: Collection[str] = frozenset()
        for account in accounts:
            by_rule = [left[account] for left in self._left if account in left]
            tasks = reduce(operator.and_, by_rule) if by_rule else frozenset()
            found = found | tasks if found else tasks
        return found

    async def _see_all(self) -> set[str]:
        """The holders of View All Data. Nobody, when Salesforce refuses to say who they are."""
        soql = VIEW_ALL_DATA_SOQL.format(now=soql_datetime(get_epoch_timestamp_in_ms()))
        try:
            return {str(row.get("AssigneeId")) async for page in self._rows(soql) for row in page}
        except Exception as e:
            if not refused_for_good(e):
                raise
            return set()

    async def _concerned(self, rule: TaskRule) -> list[str] | None:
        """The people of whom the user part is not certainly no. None when it cannot be worked out."""
        kind = await self._read(rule.concerns)
        if rule.concerns is None or kind is None:
            return None
        field, other = rule.concerns
        given = _given(kind, other, field.of) if isinstance(other, _Fixed) else None
        values, concerned = self._values[field], []
        for person in self._ids["User"]:
            other_value = given if isinstance(other, _Fixed) else self._values[other].get(person, _UNKNOWN)
            answer = same(kind, values.get(person, _UNKNOWN), other_value)
            if answer is False:
                continue
            concerned.append(person)
            if not answer and person in values:
                self.unclear.add(rule.name)
        return concerned

    async def _tasks_left(self, rule: TaskRule, concerned: list[str]) -> dict[str, Collection[str]] | None:
        """Per concerned person the tasks of which the record part is certainly yes. None when it cannot be worked out."""
        kind = await self._read(rule.leaves)
        if rule.leaves is None or kind is None:
            return None
        field, other = rule.leaves
        given = _given(kind, other, field.of) if isinstance(other, _Fixed) else None
        # Of the texts of two fields it is not known whether capitals count.
        if given is not None and kind == "text" and (await self._described(field)).get("caseSensitive") is False:
            kind = "caseless"
        # There can be 200,000 tasks for each of 1,000 people: each value is compared once, not each task with each person.
        alike: dict[Any, dict[Any, set[str]]] = defaultdict(lambda: defaultdict(set))
        for task, value in self._values[field].items():
            alike[_loose(kind, value)][value].add(task)

        @cache      # people with the same value share one set
        def holding(value: object) -> Collection[str]:
            """The tasks whose value is certainly this one."""
            near = alike.get(_loose(kind, value), {})      # any other value is certainly different
            answers = {one: same(kind, one, value, of_task=True) for one in near}
            if value is _UNKNOWN or None in answers.values():
                self.unclear.add(rule.name)
            return frozenset().union(*(near[one] for one, answer in answers.items() if answer))

        if isinstance(other, _Fixed):
            return dict.fromkeys(concerned, holding(given))
        values = self._values[other]
        return {person: holding(values[person]) if person in values else frozenset() for person in concerned}

    async def _read(self, sides: tuple[_Field, _Field | _Fixed] | None) -> str | None:
        """Read the values of the two sides that are not known yet, and say how they compare. None when that is not
        certain, or Salesforce refuses them."""
        if sides is None:
            return None
        field, other = sides
        kind = await self._kind(field)
        if kind is None or not (
            _given(kind, other, field.of) is not None and await self._can_hold(field, other.text)
            if isinstance(other, _Fixed) else await self._kind(other) == kind
        ):
            return None
        try:
            for side in sides:
                if isinstance(side, _Field) and side not in self._values:
                    self._values[side] = await self._values_of(side)
        except Exception as e:
            if not refused_for_good(e):
                raise
            return None
        return kind

    async def _kind(self, field: _Field) -> str | None:
        """How the values of ``field`` compare. None for one the connected user may not see, and for one that can read
        otherwise for them than for the person: a formula, an encrypted text."""
        if field.of == "Permission":
            return "flag"
        found = await self._described(field)
        return None if found.get("calculated") or found.get("encrypted") else _KINDS.get(found.get("type"))

    async def _can_hold(self, field: _Field, text: str) -> bool:
        """Whether ``field`` can hold this text. Of a picklist only what an entry stores is certain: the text may be meant as
        its label."""
        found = {} if field.of == "Permission" else await self._described(field)
        return found.get("type") != "picklist" or _loose("text", text) in {
            _loose("text", entry.get("value")) for entry in found.get("picklistValues") or ()
        }

    async def _described(self, field: _Field) -> dict[str, Any]:
        """``field`` as describe lists it, empty when the connected user may not see it."""
        async def listed(sobject: str, key: str, name: str) -> dict[str, Any]:
            described = await self._describe(sobject) or {"fields": []}
            return next((f for f in described["fields"] if str(f.get(key)).lower() == name), {})

        sobject = "User" if field.owned else field.of
        *lookups, name = field.path.lower().split(".")
        for lookup in lookups:
            leads_to = (await listed(sobject, "relationshipName", lookup)).get("referenceTo") or ()
            if len(leads_to) != 1:
                return {}
            [sobject] = leads_to
        return await listed(sobject, "name", name)

    async def _values_of(self, field: _Field) -> dict[str, object]:
        """By id. Who or what Salesforce does not return is missing."""
        if field.of == "Permission":
            return await self._holders(field.path)
        ids = self._ids[field.of]
        asked = f"TYPEOF Owner WHEN User THEN {field.path} END" if field.owned else field.path
        soql = f"SELECT {'Id' if asked.lower() == 'id' else f'Id, {asked}'} FROM {field.of} WHERE Id IN "
        found = {str(row.get("Id")): _value(row, field) async for row in self._rows_in(soql, ids)}
        self.unseen = self.unseen or (field.of == "User" and len(found) < len(ids))
        return found

    async def _rows_in(self, soql: str, ids: Iterable[str]) -> AsyncIterator[dict[str, Any]]:
        """The rows of a query that ends with IN, for these ids."""
        safe_ids = [value for value in ids if _ID.fullmatch(value)]
        for batch in id_batches(query_bytes(f"{soql}()"), safe_ids, _IDS_PER_QUERY):
            async for page in self._rows(soql + "('" + "','".join(batch) + "')"):
                for row in page:
                    yield row

    async def _holders(self, name: str) -> dict[str, object]:
        """Whether each person holds a custom permission. It is a doubt of who has it only from a set that counts while it is
        activated in a session, and of everybody where the name is not that of one permission, or Salesforce names nothing
        that gives any."""
        people = self._ids["User"]
        namespace, _, own_name = name.rpartition("__")
        found = [
            str(row.get("Id")) async for page in self._rows(_PERMISSION_SOQL.format(name=own_name)) for row in page
            if str(row.get("NamespacePrefix") or "").lower() == namespace.lower()
        ]
        if len(found) != 1:
            return dict.fromkeys(people, _UNKNOWN)
        given_by = _GIVEN_BY_SOQL.format(permission=found[0])
        sets = {str(row.get("ParentId")) async for page in self._rows(given_by) for row in page}
        if not sets and not [row async for page in self._rows(_ANY_GIVEN_SOQL) for row in page]:
            return dict.fromkeys(people, _UNKNOWN)
        doubtful, certain = set(), set()
        async for row in self._rows_in(_ASSIGNED_SOQL.format(now=soql_datetime(get_epoch_timestamp_in_ms())), sorted(sets)):
            always = (row.get("PermissionSet") or {}).get("HasActivationRequired") is False
            (certain if always else doubtful).add(row.get("AssigneeId"))
        return {person: True if person in certain else _UNKNOWN if person in doubtful else False for person in people}


def _value(row: dict[str, Any], field: _Field) -> object:
    """A rule can write a field's name in other capitals than the answer does."""
    *lookups, name = (f"owner.{field.path}" if field.owned else field.path).lower().split(".")
    for lookup in lookups:
        row = next((value for key, value in row.items() if key.lower() == lookup), None) or {}
    # A person's empty lookup can lead to what the connected user may not see.
    nothing = _UNKNOWN if field.of == "User" else _NOTHING
    return next((value for key, value in row.items() if key.lower() == name), nothing)
