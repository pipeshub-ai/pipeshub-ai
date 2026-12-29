"""The typed record query and its result. See ``docs/record-query.md``.

A query is plain JSON an agent can write: ``where`` is a list of conditions
(all must hold), each condition one of the shapes below; ``aggregate``,
``group_by`` and ``describe`` say what to compute. Every field name and value
kind is checked against ``record_fields`` when the query is built, so a
malformed query fails with a message naming what exists, before any database
work.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import math
import unicodedata
from typing import TYPE_CHECKING, Any, Literal, Union

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    field_validator,
    model_serializer,
    model_validator,
)

from app.modules.attributes.keys import KEY_SEPARATOR, is_well_formed
from app.modules.retrieval.record_fields import (
    FIELDS,
    HIERARCHY_WORDS,
    OWN_WORD_FIELDS,
    FieldKind,
    Store,
    canonical_field,
    canonical_record_type,
    canonical_role,
    field,
    stored_word,
)
from app.modules.retrieval.record_query.paging import NEWEST, OLDEST, decode_cursor
from app.modules.retrieval.record_query.relative_time import (
    RelativeDateError,
    TimeAnchor,
    is_relative,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

MAX_ROWS = 50
MAX_GROUPS = 20
MAX_DESCRIBED_VALUES = 20
# Longest attribute name describe looks up; a lookup names one attribute, not a sentence.
MAX_ATTRIBUTE_LOOKUP_CHARS = 100
# ``text``: what the records are about, ranked (as long as one exact-match query); phrases the user typed, tested one by one.
MAX_TEXT_CHARS = 300
MAX_PHRASES = 5
MIN_PHRASE_CHARS, MAX_PHRASE_CHARS = 2, 200
TEXT_NESTED_MSG = "text applies to the whole query, beside where; ask one query per alternative"
_RANGE_KINDS = (FieldKind.DATE, FieldKind.NUMBER)
# The field ``describe`` keeps for a hierarchy word.
HIERARCHY_DESCRIBED = "parent"
_LIST_KINDS = (FieldKind.VALUE, FieldKind.TEXT, FieldKind.RECORD)
_DAY_MS = 86_400_000


def _value_key(value: str) -> str:
    return value.strip().upper().replace(" ", "_").replace("-", "_")


def is_declared_value(name: str, value: str) -> bool:
    """Whether ``value`` is one of the declared values of the field ``name``, not a source's own word."""
    return _value_key(value) in {_value_key(v) for v in field(name).values}


def is_attribute_key(name: object) -> bool:
    """Whether ``name`` is an attribute catalog key (``<scope>/<field id>``, as ``describe`` prints it), not a declared field."""
    return isinstance(name, str) and KEY_SEPARATOR in name and is_well_formed(name)


def _field_name(name: object, role_form: Callable[[str], str] | None = None) -> object:
    """``name`` as the registry names it. A person role named as a field is refused with ``role_form(role)``, the
    form that asks for it, so the caller can repair the query in one step."""
    if not isinstance(name, str):
        return name
    if is_attribute_key(name):
        return name
    try:
        return canonical_field(name)
    except ValueError as exc:
        role = _role_named(name)
        if role is None or role_form is None:
            raise
        raise ValueError(f"{exc}. {role!r} is a person role, not a field: use {role_form(role)}") from exc


def _role_named(name: str) -> str | None:
    try:
        return canonical_role(name)
    except ValueError:
        return None


def _person_condition_form(role: str) -> str:
    return f'{{"person": {{"name": "<name or part of it, email or me>", "role": "{role}"}}}}'


def _group_by_role_form(role: str) -> str:
    return f'{{"person_role": "{role}"}}'


def check_date_bound(bound: object) -> None:
    """Raises ``ValueError`` unless ``bound`` is a date (``YYYY-MM-DD``) or a relative bound (``now``, ``today-7d``)."""
    if is_relative(bound):
        TimeAnchor(0).resolve(str(bound), end=False)
        return
    day_start_ms(str(bound))


def day_start_ms(value: str) -> int:
    day = dt.date.fromisoformat(value[:10])
    return int(dt.datetime.combine(day, dt.time(), tzinfo=dt.UTC).timestamp() * 1000)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class FieldCondition(_Strict):
    """``{"field": "status", "in": ["OPEN"]}`` or ``{"field": "created", "from": "2026-03-01", "to": ...}``.
    Values of a value field match case-insensitively; date bounds are whole
    UTC days, both inclusive, or relative to now (``relative_time``); number bounds are inclusive.

    A status or a priority also takes the source's own word. A priority word sync stores under a declared value is read as
    that value ("Urgent" as HIGHEST); any other word is matched as the source wrote it, a status by the source's name for it
    ("Todo"). Whether any record holds the word is the tool's to say (``ops/record_words.py``): it is never refused here.

    ``field`` may also be an attribute catalog key (``<scope>/<field id>``); its type is checked against the catalog
    when the query is bound (``attributes.bind``), since the catalog is not read while the query is parsed."""

    field: str
    in_: list[str] | None = Field(default=None, alias="in")
    from_: str | float | None = Field(default=None, alias="from")
    to: str | float | None = None
    # ``{"field": name, "missing": true}``: the record carries no value for it
    # (no property, or an empty list); ``false``: it carries one. Decided by the engine, never pushed.
    missing: bool | None = None
    # Of a container condition: False counts only what lies directly in it, not in the containers inside it.
    nested: bool | None = None
    _anchor: TimeAnchor | None = PrivateAttr(default=None)
    # The asked words that were read as a value they are stored under, for the answer to say.
    _read_as: dict[str, str] = PrivateAttr(default_factory=dict)
    # Of a top-level source condition that names connectors by their own names ("Jira EU"): the ones it means, set by the
    # tool. A record carries the kind of its connector alone, so ``in`` holds the kinds.
    _connectors: frozenset[str] | None = PrivateAttr(default=None)

    @field_validator("field", mode="before")
    @classmethod
    def _canonical(cls, name: object) -> object:
        return _field_name(name, _person_condition_form)

    @property
    def attribute(self) -> bool:
        """Whether ``field`` is an attribute catalog key."""
        return is_attribute_key(self.field)

    @property
    def read_as(self) -> dict[str, str]:
        return self._read_as

    @property
    def connectors(self) -> frozenset[str] | None:
        return self._connectors

    def mean_connectors(self, ids: Iterable[str]) -> None:
        self._connectors = frozenset(ids)

    @property
    def own_words(self) -> list[str]:
        """The words of a status or priority condition that are the source's own, not declared values."""
        if self.attribute or self.field not in OWN_WORD_FIELDS:
            return []
        return [v for v in self.in_ or () if not is_declared_value(self.field, v)]

    def _as_stored(self, value: str) -> list[str]:
        """An asked word as it is stored, noting a reading the answer has to name. An item type keeps the word too: a
        connector may store its own type name."""
        found = stored_word(self.field, value)
        if found is None or _value_key(value) == found:
            return [value]
        self._read_as[value] = found
        return [found] if self.field in OWN_WORD_FIELDS else [value, found]

    @model_validator(mode="after")
    def _matches_kind(self) -> FieldCondition:
        if self.nested is not None and self.field != "container":
            raise ValueError('"nested" goes with a container condition')
        if self.missing is not None:
            if self.in_ is not None or self.from_ is not None or self.to is not None:
                raise ValueError(f"{self.field} takes \"missing\": true or false alone")
            if not self.attribute and field(self.field).store is Store.EDGE:
                raise ValueError(f"{self.field} is matched with its own condition, not \"field\"")
            return self
        if self.attribute:
            if (self.in_ is not None) == (self.from_ is not None or self.to is not None):
                raise ValueError(f"{self.field} takes \"in\": [values], or \"from\" and/or \"to\"")
            if self.in_ is not None and not self.in_:
                raise ValueError(f"{self.field} takes \"in\": [values]")
            for bound in (self.from_, self.to):
                if isinstance(bound, str) and not _finite(bound):
                    # A date or a relative bound; a number written as text is read as a number when the key is bound.
                    try:
                        check_date_bound(bound)
                    except ValueError:
                        raise ValueError(f"{self.field} bounds are numbers, dates (YYYY-MM-DD) or now/today with an "
                                         "offset (today-7d)") from None
                elif bound is not None and not _finite(bound):
                    raise ValueError(f"{self.field} bounds are numbers")
            return self
        spec = field(self.field)
        if spec.kind in _LIST_KINDS:
            if not self.in_ or self.from_ is not None or self.to is not None:
                raise ValueError(f"{self.field} takes \"in\": [values]")
            if spec.values:
                declared = {_value_key(v): v for v in spec.values}
                asked = [declared.get(_value_key(v)) or v for v in self.in_]
                if self.field in OWN_WORD_FIELDS:
                    asked = [" ".join(w.split()) for v in asked for w in self._as_stored(v)]
                elif unknown := {v for v in asked if v not in declared.values()}:
                    raise ValueError(f"{self.field} has no value {sorted(unknown)}; values: {', '.join(spec.values)}")
                # Echoed and evaluated as stored: "Not started" is not_started.
                self.in_ = list(dict.fromkeys(asked))
            elif self.field == "record_type":
                self.in_ = [canonical_record_type(v) for v in self.in_]
            elif self.field == "item_type":
                self.in_ = list(dict.fromkeys(w for v in self.in_ for w in self._as_stored(v)))
        elif spec.kind in _RANGE_KINDS:
            if self.in_ is not None or (self.from_ is None and self.to is None):
                raise ValueError(f"{self.field} takes \"from\" and/or \"to\"")
            for bound in (self.from_, self.to):
                if bound is None:
                    continue
                if spec.kind is FieldKind.DATE:
                    try:
                        check_date_bound(bound)
                    except RelativeDateError as exc:
                        raise ValueError(str(exc)) from None
                elif not _finite(bound):
                    raise ValueError(f"{self.field} bounds are numbers")
        else:
            raise ValueError(f"{self.field} is matched with its own condition, not \"field\"")
        return self

    def anchor(self, anchor: TimeAnchor) -> None:
        """Read this condition's relative bounds at ``anchor``; the first anchor holds."""
        if self._anchor is None:
            self._anchor = anchor

    @property
    def relative(self) -> bool:
        return is_relative(self.from_) or is_relative(self.to)

    def _bound_ms(self, bound: str | float, *, end: bool, calendar: bool) -> int:
        if is_relative(bound):
            if self._anchor is None:
                self._anchor = TimeAnchor.current()
            day = self._anchor.day(str(bound)) if calendar else None
            if day is None:
                return self._anchor.resolve(str(bound), end=end)
            bound = day.isoformat()
        start = day_start_ms(str(bound))
        return start + _DAY_MS - 1 if end else start

    def bounds_ms(self, *, calendar: bool = False) -> tuple[int | None, int | None]:
        """A date range as epoch ms, the end at the last millisecond of its day (or at the instant ``now`` names).

        ``calendar``: the value compared is a calendar date (its UTC midnight), so ``today`` is the asker's date read as
        a written date is, never the asker's local day as instants.
        """
        start = self._bound_ms(self.from_, end=False, calendar=calendar) if self.from_ is not None else None
        end = self._bound_ms(self.to, end=True, calendar=calendar) if self.to is not None else None
        return start, end

    @property
    def is_over(self) -> bool:
        """Whether a range of calendar dates ends before the asker's today."""
        return self.to is not None and self._bound_ms(self.to, end=True, calendar=True) < self._bound_ms("today", end=False, calendar=True)


class _People(_Strict):
    role: str | None = None
    ids: list[str] | None = Field(default=None, min_length=1)
    # A full name, an email or "me"; the tool resolves it to ids before the engine runs.
    name: str | None = None
    # True: nobody holds ``role``; False: somebody does. Decided only on records whose connector writes the role.
    missing: bool | None = None

    @field_validator("role")
    @classmethod
    def _known_role(cls, role: str | None) -> str | None:
        return None if role is None else canonical_role(role)

    @field_validator("name")
    @classmethod
    def _named(cls, name: str | None) -> str | None:
        if name is None:
            return None
        name = " ".join(name.split())
        if not name:
            raise ValueError("person name must not be blank")
        return name

    @model_validator(mode="after")
    def _who(self) -> _People:
        if self.missing is not None:
            if self.role is None:
                raise ValueError('person "missing" needs a "role" (for example assignee)')
            if self.ids or self.name is not None:
                raise ValueError('person takes "missing" or a "name"/"ids", not both')
            return self
        if not self.ids and self.name is None:
            raise ValueError('person takes "name" (a full name, an email or "me") or "ids"')
        return self


class PersonCondition(_Strict):
    """A person, by name, email, ``me`` or ids ``search_entities`` returned, in a role; no role means any. With
    ``missing`` instead, whether anyone holds the role."""

    person: _People

    @property
    def asks_missing(self) -> bool:
        return self.person.missing is not None


class _Range(_Strict):
    from_: float | None = Field(default=None, alias="from")
    to: float | None = None


class _Amount(_Range):
    currency: str | None = None


class _Quantity(_Range):
    dimension: str | None = None


class _Dates(_Strict):
    """Whole UTC days, both inclusive, as YYYY-MM-DD; or epoch ms, where a UTC
    midnight ``to`` covers that whole day."""

    from_: str | int | None = Field(default=None, alias="from")
    to: str | int | None = None


class _Mention(_Strict):
    kind: str | list[str] | None = None  # several kinds: any of them
    name: str | None = None
    amount: _Amount | None = None
    quantity: _Quantity | None = None
    date: _Dates | None = None
    percent: _Range | None = None


def _finite(value: str | float) -> bool:
    """Whether a number bound is a finite number; the evaluator compares it as a float."""
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def _date_ms(value: str | int) -> int:
    return value if isinstance(value, int) else day_start_ms(value)


def _exclusive_end_ms(value: str | int) -> int:
    """The graph's exclusive end for an inclusive ``to``: the next day for a
    date or a UTC midnight, else the next millisecond."""
    end = _date_ms(value)
    return end + (_DAY_MS if isinstance(value, str) or end % _DAY_MS == 0 else 1)


class MentionCondition(_Strict):
    """Records whose text mentions a value named-entity extraction found: a
    kind, a name, an amount (with currency), a quantity, a date, a percent.
    A text mention, not a field of the record: it filters, never totals or
    groups. The engine resolves it to record ids before the scan."""

    mentions: _Mention
    _record_ids: frozenset[str] | None = PrivateAttr(default=None)

    @model_validator(mode="after")
    def _valid(self) -> MentionCondition:
        from app.modules.retrieval.entity_filters import entity_query_from

        if not any(v is not None for v in self.mentions.model_dump().values()):
            raise ValueError("mentions takes kind, name, amount, quantity, date or percent")
        date = self.mentions.date
        for bound in (date.from_, date.to) if date else ():
            if isinstance(bound, str):
                day_start_ms(bound)
        if date and date.from_ is not None and date.to is not None and _date_ms(date.from_) >= _exclusive_end_ms(date.to):
            raise ValueError("mentions date from must be on or before to")
        # A condition that filters on nothing would resolve to no record and read as an exact zero.
        if entity_query_from(self.entity_filter()) is None:
            raise ValueError("mentions takes a kind, a name, or a bound of amount, quantity, date or percent")
        return self

    def entity_filter(self) -> dict[str, Any]:
        """The condition as ``EntityFilterResolver`` reads it (the date end exclusive)."""
        m, raw = self.mentions, {}
        if m.kind:
            raw["kinds"] = [m.kind] if isinstance(m.kind, str) else list(m.kind)
        if m.name:
            raw["name"] = m.name
        if m.date and (m.date.from_ is not None or m.date.to is not None):
            raw["mentionedDate"] = {
                "from": None if m.date.from_ is None else _date_ms(m.date.from_),
                "to": None if m.date.to is None else _exclusive_end_ms(m.date.to),
            }
        if m.amount:
            raw["amount"] = {"min": m.amount.from_, "max": m.amount.to, "currency": m.amount.currency or ""}
        if m.quantity:
            raw["quantity"] = {"min": m.quantity.from_, "max": m.quantity.to, "dimension": m.quantity.dimension or ""}
        if m.percent:
            raw["percent"] = {"min": m.percent.from_, "max": m.percent.to}
        return raw

    @property
    def record_ids(self) -> frozenset[str] | None:
        """The records the mention resolved to; None before the engine resolves it."""
        return self._record_ids

    def resolve(self, record_ids: frozenset[str]) -> None:
        self._record_ids = record_ids


class _Ids(_Strict):
    ids: list[str] = Field(min_length=1)


class OrganizationCondition(_Strict):
    organization: _Ids


class _Links(_Strict):
    ids: list[str] = Field(min_length=1)
    relation: str | None = None


class LinkCondition(_Strict):
    linked_to: _Links


class _Entity(_Strict):
    type: str
    id: str


class EntityCondition(_Strict):
    """Any entity ``find_records_by_entity`` takes: a topic, a record group, ..."""

    entity: _Entity


class ExtensionCondition(_Strict):
    """A condition a module added (``record_query.extensions``), written
    ``{"<name>": value}``. The engine resolves it before the scan to the
    record query's own conditions and/or a walk; until then it matches nothing."""

    name: str
    value: Any
    _resolution: Any = PrivateAttr(default=None)
    # The records its walk reached through records the user can open; None until the scan ran.
    _walk_members: frozenset[str] | None = PrivateAttr(default=None)

    @model_validator(mode="before")
    @classmethod
    def _keyed(cls, data: object) -> object:
        if isinstance(data, dict) and len(data) == 1:
            ((name, value),) = data.items()
            if name in _extension_conditions():
                return {"name": name, "value": value}
        return data

    @model_validator(mode="after")
    def _parsed(self) -> ExtensionCondition:
        ext = _extension_conditions().get(self.name)
        if ext is None:
            raise ValueError(f"unknown condition {self.name!r}")
        if not isinstance(self.value, ext.model):
            self.value = ext.model.model_validate(self.value)
        return self

    @model_serializer
    def _as_written(self) -> dict[str, Any]:
        value = self.value.model_dump(by_alias=True) if isinstance(self.value, BaseModel) else self.value
        return {self.name: value}

    @property
    def resolution(self) -> Any:  # noqa: ANN401 - extensions.Resolution; imported late
        return self._resolution

    def resolve(self, resolution: Any) -> None:  # noqa: ANN401
        self._resolution = resolution

    @property
    def walk_members(self) -> frozenset[str] | None:
        return self._walk_members

    def set_walk_members(self, members: frozenset[str]) -> None:
        self._walk_members = members


def _extension_conditions() -> dict[str, Any]:
    from app.modules.retrieval.record_query.extensions import registry

    return registry().conditions


def _extension_aggregates() -> dict[str, Any]:
    from app.modules.retrieval.record_query.extensions import registry

    return registry().aggregates


class AllOf(_Strict):
    all_of: list[Condition] = Field(min_length=1)


class AnyOf(_Strict):
    any_of: list[Condition] = Field(min_length=1)


class Not(_Strict):
    not_: Condition = Field(alias="not")


Condition = Union[  # noqa: UP007 - pydantic resolves the recursive union by name
    FieldCondition, PersonCondition, OrganizationCondition, LinkCondition, EntityCondition, MentionCondition,
    ExtensionCondition, AllOf, AnyOf, Not,
]
# The where-item keys the record query's own conditions use; no extension may take one.
BUILTIN_CONDITION_KEYS = frozenset({
    "field", "person", "organization", "linked_to", "entity", "mentions", "all_of", "any_of", "not",
})
BUILTIN_AGGREGATES = ("count", "sum", "min", "max", "avg")


class Aggregate(_Strict):
    """One of ``BUILTIN_AGGREGATES``, or an aggregate an extension added."""

    op: str = "count"
    field: str | None = None

    @field_validator("field", mode="before")
    @classmethod
    def _canonical(cls, name: object) -> object:
        return _field_name(name)

    @model_validator(mode="after")
    def _numeric(self) -> Aggregate:
        added = _extension_aggregates().get(self.op)
        if added is not None:
            added.check_field(self.field)
            return self
        if self.op not in BUILTIN_AGGREGATES:
            ops = [*BUILTIN_AGGREGATES, *_extension_aggregates()]
            raise ValueError(f"unknown aggregate {self.op!r}; aggregates: {', '.join(ops)}")
        if self.op == "count":
            if self.field is not None:
                raise ValueError("count takes no field")
        elif is_attribute_key(self.field):
            # A number attribute's type is checked when the query is bound to the catalog.
            return self
        elif self.field is None or field(self.field).kind not in _RANGE_KINDS:
            numeric = sorted(n for n, f in FIELDS.items() if f.kind is FieldKind.NUMBER)
            raise ValueError(f"{self.op} needs a number field: {', '.join(numeric)}")
        return self


class GroupBy(_Strict):
    """Exactly one of: a value field, people in a role, organisations, or the month of a date field."""

    field: str | None = None
    person_role: str | None = None
    by_person: bool = False
    organization: bool = False
    month: str | None = None

    @field_validator("person_role")
    @classmethod
    def _known_role(cls, role: str | None) -> str | None:
        return None if role is None else canonical_role(role)

    @field_validator("field", mode="before")
    @classmethod
    def _canonical(cls, name: object) -> object:
        return _field_name(name, _group_by_role_form)

    @field_validator("month", mode="before")
    @classmethod
    def _canonical_month(cls, name: object) -> object:
        return _field_name(name)

    @model_validator(mode="after")
    def _one(self) -> GroupBy:
        chosen = [self.field is not None, self.by_person or self.person_role is not None, self.organization,
                  self.month is not None]
        if sum(chosen) != 1:
            raise ValueError("group_by takes exactly one of field, person_role/by_person, organization, month")
        if self.field is not None and not is_attribute_key(self.field) and field(self.field).kind not in (
                FieldKind.VALUE, FieldKind.TEXT) and field(self.field).store is not Store.PARENT:
            raise ValueError(f"group by {self.field} is not possible; group by a value field or use month")
        if self.month is not None and field(self.month).kind is not FieldKind.DATE:
            raise ValueError(f"month needs a date field, not {self.month}")
        return self


def walk_conditions(conditions: list[Condition]) -> list[Condition]:
    """Every condition, nested ones included, parents first."""
    out: list[Condition] = []
    for cond in conditions:
        out.append(cond)
        if isinstance(cond, AllOf):
            out += walk_conditions(cond.all_of)
        elif isinstance(cond, AnyOf):
            out += walk_conditions(cond.any_of)
        elif isinstance(cond, Not):
            out += walk_conditions([cond.not_])
    return out


def _is_container(cond: object) -> bool:
    return isinstance(cond, FieldCondition) and cond.field == "container"


def walks_to_parent(cond: object) -> bool:
    """A ``parent in [ids]`` condition: the engine runs it as the hierarchy walk at depth 1."""
    return (isinstance(cond, FieldCondition) and not cond.attribute and cond.in_ is not None
            and field(cond.field).store is Store.PARENT)


def _top_level_only(cond: object) -> bool:
    """Conditions the provider applies to the scan and the evaluator cannot decide nested."""
    return (isinstance(cond, (EntityCondition, MentionCondition, ExtensionCondition)) or _is_container(cond)
            or walks_to_parent(cond))


class TextPart(_Strict):
    """The words no field covers: ``about`` ranks the matches by relevance; each of ``phrases`` (exact text the user typed) is
    tested on the matches' own text. Neither changes which records match, the total, the groups or an aggregate."""

    about: str | None = Field(default=None, max_length=MAX_TEXT_CHARS)
    phrases: list[str] = Field(default_factory=list, max_length=MAX_PHRASES)

    @field_validator("about")
    @classmethod
    def _about(cls, about: str | None) -> str | None:
        if about is None:
            return None
        return " ".join(unicodedata.normalize("NFC", about).split()) or None

    @field_validator("phrases")
    @classmethod
    def _phrases(cls, phrases: list[str]) -> list[str]:
        kept: list[str] = []
        for raw in phrases:
            phrase = " ".join(unicodedata.normalize("NFC", str(raw)).split())
            if not MIN_PHRASE_CHARS <= len(phrase) <= MAX_PHRASE_CHARS:
                raise ValueError(f"a phrase is {MIN_PHRASE_CHARS}-{MAX_PHRASE_CHARS} characters")
            if phrase.casefold() not in (p.casefold() for p in kept):
                kept.append(phrase)
        return kept

    @model_validator(mode="after")
    def _something(self) -> TextPart:
        if self.about is None and not self.phrases:
            raise ValueError('text takes "about" and/or "phrases"')
        return self


def _holds_text(item: object) -> bool:
    """Whether a raw where item, or one nested in it, is a ``text`` part."""
    if not isinstance(item, dict):
        return False
    if "text" in item:
        return True
    nested = [c for key in ("all_of", "any_of") if isinstance(item.get(key), list) for c in item[key]]
    return any(_holds_text(c) for c in [*nested, item.get("not")])


class RecordQuery(_Strict):
    where: list[Condition] = Field(default_factory=list)
    aggregate: Aggregate = Field(default_factory=Aggregate)
    group_by: GroupBy | None = None
    top: int = Field(default=10, ge=1, le=MAX_GROUPS)
    limit: int = Field(default=20, ge=0, le=MAX_ROWS)
    sort: str = NEWEST
    cursor: str | None = None
    describe: list[str] = Field(default_factory=list)
    text: TextPart | None = None
    # The chat turn's date bounds (``source_*_ms`` keys), set by the tool and never read from a caller's arguments:
    # a private attribute is neither accepted by ``model_validate`` nor part of the tool's schema.
    _turn_window: dict[str, int] | None = PrivateAttr(default=None)
    # Set by code that calls the engine (``keep_latest_months``), private for the same reason. So it is in no JSON, dump
    # or repr of the query: set it again after reading one back, and put it in any key made from the JSON.
    _latest_months: bool = PrivateAttr(default=False)
    # Set by the tool: the result says how many matches lie in each container (``by_container``). A grouping names its
    # groups, and which containers may be named only the tool knows, so ``group_by`` takes none.
    _per_container: bool = PrivateAttr(default=False)

    @property
    def turn_window(self) -> dict[str, int] | None:
        return self._turn_window

    def anchor_time(self, anchor: TimeAnchor) -> None:
        """Read every relative date bound of the query at one ``now``; a bound already anchored keeps its anchor."""
        for cond in walk_conditions(self.where):
            if isinstance(cond, FieldCondition):
                cond.anchor(anchor)

    @property
    def deciding_attribute_keys(self) -> list[str]:
        """The attribute catalog keys that decide the result: in conditions, the grouping and the aggregate."""
        keys = [c.field for c in walk_conditions(self.where) if isinstance(c, FieldCondition) and c.attribute]
        if self.group_by is not None and is_attribute_key(self.group_by.field):
            keys.append(str(self.group_by.field))
        if is_attribute_key(self.aggregate.field):
            keys.append(str(self.aggregate.field))
        return list(dict.fromkeys(keys))

    @property
    def attribute_keys(self) -> list[str]:
        """Every attribute catalog key the query names: those that decide the result, then ``describe``'s."""
        return list(dict.fromkeys([*self.deciding_attribute_keys, *(n for n in self.describe if is_attribute_key(n))]))

    def hold_to_turn_window(self, window: Mapping[str, int] | None) -> None:
        """Hold every date this query pushes down inside the turn's bounds."""
        self._turn_window = dict(window) if window else None

    @property
    def per_container(self) -> bool:
        return self._per_container or any(isinstance(c, FieldCondition) and c.field == "container" for c in self.where)

    def count_per_container(self) -> None:
        self._per_container = True

    @property
    def latest_months(self) -> bool:
        # Off while the grouping is not by month, and on again when it is.
        return self._latest_months and self.group_by is not None and self.group_by.month is not None

    def keep_latest_months(self) -> None:
        """Keep the ``top`` latest months that hold a match, in order of time, instead of those with the most matches.
        When the count stopped (``approximate``) they are the latest of the records counted, not the latest there are:
        later months may be in no group and not in ``other`` either."""
        if self.group_by is None or self.group_by.month is None:
            raise ValueError("only a grouping by month keeps its latest months")
        self._latest_months = True

    @model_validator(mode="before")
    @classmethod
    def _text_on_top(cls, data: object) -> object:
        if isinstance(data, dict) and any(_holds_text(c) for c in data.get("where") or ()):
            raise ValueError(TEXT_NESTED_MSG)
        return data

    @model_validator(mode="after")
    def _text_alone_ranks(self) -> RecordQuery:
        if self.text is not None and not self.where and (
            self.group_by is not None or self.aggregate.op != "count" or self.describe or self.cursor
        ):
            raise ValueError("text alone ranks records by relevance; name a condition (source, type, project, date) to count, "
                             "total, group or describe them")
        return self

    @field_validator("sort")
    @classmethod
    def _sortable(cls, sort: str) -> str:
        """``newest``, ``oldest`` or ``"<date or number field> asc|desc"``; one key only."""
        sort = " ".join(sort.lower().split())
        if sort in (NEWEST, OLDEST):
            return sort
        name, _, direction = sort.partition(" ")
        with contextlib.suppress(ValueError):
            name = canonical_field(name)
        sort = f"{name} {direction}"
        if direction not in ("asc", "desc") or name not in FIELDS or FIELDS[name].kind not in _RANGE_KINDS:
            sortable = sorted(n for n, f in FIELDS.items() if f.kind in _RANGE_KINDS)
            raise ValueError(f"sort is newest, oldest, or \"<field> asc\" / \"<field> desc\" with one of "
                             f"{', '.join(sortable)}")
        return sort

    @model_validator(mode="after")
    def _entities_on_top(self) -> RecordQuery:
        def nested(cond: Condition) -> bool:
            if _top_level_only(cond):
                return True
            if isinstance(cond, (AllOf, AnyOf)):
                return any(nested(c) for c in (cond.all_of if isinstance(cond, AllOf) else cond.any_of))
            return isinstance(cond, Not) and nested(cond.not_)

        if any(nested(c) for c in self.where if not _top_level_only(c)):
            raise ValueError(
                "an entity, container, mentions, parent in or "
                + "".join(f"{n}, " for n in _extension_conditions())
                + "condition goes in the top-level where list, not inside all_of, any_of or not"
            )
        added = [c.name for c in self.where if isinstance(c, ExtensionCondition)]
        if twice := sorted({n for n in added if added.count(n) > 1}):
            raise ValueError(f"one {twice[0]} condition per query")
        return self

    @model_validator(mode="after")
    def _cursor_fits(self) -> RecordQuery:
        if self.cursor:
            decode_cursor(self.sort, self.cursor)
        return self

    @field_validator("describe")
    @classmethod
    def _describable(cls, names: list[str]) -> list[str]:
        """A declared value field (or another name of one) lists its values; any other name is looked up in the
        attribute catalog."""
        kept: list[str] = []
        for raw in names:
            name = " ".join(str(raw).split())
            if name.lower() in HIERARCHY_WORDS:
                # Answered with how to ask for the hierarchy, never looked up as an attribute.
                name = HIERARCHY_DESCRIBED
            try:
                name = canonical_field(name)
            except ValueError:
                if not is_attribute_key(name) and (not name or len(name) > MAX_ATTRIBUTE_LOOKUP_CHARS):
                    raise ValueError(f"describe takes a field name or an attribute name of at most "
                                     f"{MAX_ATTRIBUTE_LOOKUP_CHARS} characters") from None
            else:
                if FIELDS[name].kind not in (FieldKind.VALUE, FieldKind.TEXT) and FIELDS[name].store is not Store.PARENT:
                    raise ValueError(f"describe lists values of value fields; {name} is {FIELDS[name].kind.value}")
            if name not in kept:
                kept.append(name)
        return kept

    @property
    def asks_for_hierarchy(self) -> bool:
        """Whether ``describe`` names the hierarchy: its answer says how to ask for it."""
        return HIERARCHY_DESCRIBED in self.describe

    @property
    def reads_parents(self) -> bool:
        """Whether a condition or the grouping reads each record's parent, which the rows then carry."""
        named = [c.field for c in walk_conditions(self.where) if isinstance(c, FieldCondition) and not c.attribute]
        if self.group_by is not None and self.group_by.field is not None:
            named.append(self.group_by.field)
        return any(not is_attribute_key(n) and field(n).store is Store.PARENT for n in named)

    @property
    def attribute_lookups(self) -> list[str]:
        """``describe`` names that are not declared fields: attributes to find in the catalog."""
        return [n for n in self.describe if n not in FIELDS and not is_attribute_key(n)]


class Group(BaseModel):
    key: str
    label: str
    count: int
    value: float | None = None
    # An added aggregate's value for the group (``extensions.AggregateExtension``).
    extension_value: Any = None


class PhraseCount(BaseModel):
    """How many matches hold one phrase in their own text: a text test, never a filter. ``complete`` False makes ``count`` a lower
    bound (``reason`` says why)."""

    phrase: str
    count: int
    complete: bool
    reason: str | None = None


class RecordQueryResult(BaseModel):
    total: int
    approximate: bool = False
    # Why ``approximate``: "limit" (the scan cap of admitted records was reached) or "incomplete" (the deadline or
    # the candidate ceiling stopped the count; it says nothing of how many more records match).
    stopped: Literal["limit", "incomplete"] | None = None
    value: float | None = None
    # An added aggregate's value over every match.
    extension_value: Any = None
    # Lines the added conditions say about what they counted (a walk's reach, a bound that stopped it).
    notes: list[str] = Field(default_factory=list)
    # Matched records that do not carry the aggregate's field, so are not in ``value``.
    value_missing: int = 0
    groups: list[Group] = Field(default_factory=list)
    # More distinct keys than one query holds: the groups are the top among the keys held.
    groups_capped: bool = False
    # How many groups hold a match and are not in ``groups``, for every grouping. A lower bound when ``other_groups_at_least``:
    # more keys were met than one query holds, the count stopped early or is ``not_exact``, a condition could not judge a
    # record, or a match may be in a group not known (``evaluate.may_be_in_another_group``). For code that calls the
    # engine; never rendered. A number of groups, where ``other.count`` is a number of records.
    other_groups: int = 0
    other_groups_at_least: bool = False
    # Matched rows in a group not shown, so a single-valued breakdown adds up to the total; set where the
    # grouping reconciles.
    other: Group | None = None
    # Lines that withhold "exact" from the total (a zero the source has not confirmed, a re-sync in progress).
    not_exact: list[str] = Field(default_factory=list)
    # The count stopped (deadline, ceiling, a walk's bound) before it admitted any record: it says nothing about how
    # many match, so the answer states no number.
    stopped_before_any: bool = False
    # Matched rows the grouping puts in no group, by reason; never in ``groups``.
    unassigned: list[Group] = Field(default_factory=list)
    # Admitted records the conditions could not judge, by reason: one that two conditions could not judge is in two.
    unknown: dict[str, int] = Field(default_factory=dict)
    # How many records those are in all, each counted once. For code that calls the engine; never rendered.
    unjudged: int = 0
    # Records ruled out only because they hold no value for a field the query asks about, by field: misses.
    lacking: dict[str, int] = Field(default_factory=dict)
    # Records ruled out, with or without a negation, because we keep no such field for records of their type, whatever
    # the source has, by field: labels of a file (``carried_fields``). Not in ``unknown`` and not in ``lacking``.
    never_carried: dict[str, int] = Field(default_factory=dict)
    # Matches counted only because a negated condition met a record with no value for the field, by field.
    included_without_value: dict[str, int] = Field(default_factory=dict)
    described: dict[str, list[Group]] = Field(default_factory=dict)
    # Records whose status maps to no state category, by raw status, when the query
    # filters on state category or describes it; a grouping by state category lists them itself.
    no_state_category: dict[str, int] = Field(default_factory=dict)
    # How many of those a state category condition could not judge (counted in ``unknown`` too).
    no_state_category_unjudged: int = 0
    # Archived records the asker can open that matched and were left out (``policy.ARCHIVED_NOT_COUNTED``); a lower
    # bound when the answer is approximate.
    archived_not_counted: int = 0
    # For a query on containers, or one counted per container: how many matches lie directly in each, by its id. Never
    # rendered as they are: a container is named only to someone who can open it (``ops/record_words.py``).
    by_container: dict[str, int] = Field(default_factory=dict, exclude=True)
    # Of the matches of a question on due dates that are over, those already done or cancelled; 0 for a question that says
    # which states of the work it means.
    finished: int = 0
    # Words asked beside others in one condition that no match holds, by field: no match read, when the count is approximate.
    words_without_match: dict[str, list[str]] = Field(default_factory=dict)
    # For a grouping by person in any role: the roles people have on the matches. For code that calls the engine; never rendered.
    roles: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    # Where ``rows`` starts among the matches, for "records 21-40 of 57".
    offset: int = 0
    next_cursor: str | None = None
    # The page stopped (deadline, cap, or candidates left unread) before every match after its start was decided:
    # the rows end early, so the answer says so, and continues from ``next_cursor`` when there is one.
    page_stopped: bool = False
    # Records shown or left unknown that wait for classification on first use:
    # the fields ``app.modules.pipeline.first_use`` needs to ask for it. Never rendered.
    not_classified: list[dict[str, Any]] = Field(default_factory=list)
    # The text step (``text_step.py``): matches ranked by relevance to ``text.about`` (record ids, best first), where that ranking
    # ran (``filter``: inside every match; ``top_passages``: among the passages most relevant in the user's scope; ``scope``: no
    # filter), one count per phrase, the matches with no searchable text, and what the step did.
    ranked: list[dict[str, Any]] = Field(default_factory=list)
    ranked_within: str | None = None
    contains: list[PhraseCount] = Field(default_factory=list)
    no_searchable_text: int = 0
    # Matched records search cannot read yet, of the ones counted: still indexing, and ones indexing will not make
    # searchable (failed, unsupported, empty, off). Indexing never changes the total, groups or aggregates.
    text_pending: int = 0
    text_never: int = 0
    # Of those, records whose indexing status is not stored: neither still indexing nor not being indexed.
    text_unstated: int = 0
    text_step: str | None = None
    text_step_reason: str | None = None
    # Every match as the text step reads it, in the engine's order; only for a query with text. Never rendered.
    matched_rows: list[dict[str, Any]] = Field(default_factory=list, exclude=True)
    # What the recall check reconciles search against (``recall.py``); never rendered.
    matched_ids: frozenset[str] = Field(default_factory=frozenset, exclude=True)
    matched_virtual_ids: frozenset[str] = Field(default_factory=frozenset, exclude=True)
    connector_ids: list[str] = Field(default_factory=list, exclude=True)
    resolved_query: Any = Field(default=None, exclude=True)  # the RecordQuery as the engine ran it
    # ``describe``d attribute keys over the matches (``attributes.AttributeSummary``), and whether a value extraction found
    # decided a match; rendered by the tool, which knows the attributes' labels.
    attribute_summaries: dict[str, Any] = Field(default_factory=dict, exclude=True)
    includes_extracted: bool = Field(default=False, exclude=True)
    # Every candidate was decided: a zero is "none", not "none among the candidates read".
    checked_all: bool = Field(default=False, exclude=True)
    # Admitted records whose stored claims name each bound key with a value (``attributes.NAMED``), matched or not: the
    # holder check's evidence that a readable record holds the key.
    named: dict[str, int] = Field(default_factory=dict, exclude=True)

    @property
    def complete(self) -> bool:
        """The count came to its end. Else what it did not find is not known to be nowhere, and a number is "at least"."""
        return not self.approximate and not self.stopped_before_any


for _model in (AllOf, AnyOf, Not, RecordQuery):
    _model.model_rebuild()


__all__ = [
    "MAX_DESCRIBED_VALUES",
    "MAX_GROUPS",
    "MAX_ROWS",
    "Aggregate",
    "AllOf",
    "AnyOf",
    "Condition",
    "BUILTIN_AGGREGATES",
    "BUILTIN_CONDITION_KEYS",
    "EntityCondition",
    "ExtensionCondition",
    "FieldCondition",
    "Group",
    "GroupBy",
    "LinkCondition",
    "MentionCondition",
    "Not",
    "OrganizationCondition",
    "PersonCondition",
    "PhraseCount",
    "RecordQuery",
    "RecordQueryResult",
    "TextPart",
    "day_start_ms",
    "is_attribute_key",
    "is_declared_value",
    "walk_conditions",
    "walks_to_parent",
]
