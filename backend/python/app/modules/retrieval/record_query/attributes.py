"""Attribute catalog keys in a record query: binding them to their definitions, and each row's resolved values.

A ``where`` condition, a grouping, an aggregate or a ``describe`` may name an attribute catalog key
(``<scope>/<field id>``, as ``describe`` prints it) instead of a declared field. The tool binds every key the query names
to the asker's view of the catalog (``bind``): a key that is not in the catalog, belongs to a source the asker cannot
read, or is restricted or row-only is one ``UnknownAttribute``, whichever of those it is. The engine then resolves each
admitted row's value for every bound key with the resolver the record index uses (``resolve_row``), so a key never
resolves one way in the graph and another in the index, and drops the claim maps from the row before anything else
reads it.

Which path answers (``route``): the graph, always, until the record index has projected the key for the connector and
a reader of it exists. The graph path is exact: it reads every admitted holder's claims.

A record's value for a key is one of three:

- a value: the source's own (or a correction, or the best automatic extraction), canonical;
- unknown: the key's values are still being read for its connector (its coverage is not ``indexed``), the values chunk
  holding the key was read before the record last changed, a draft extraction, a value the source holds that could not
  be read whole (``claims.unreadable``: a cut list, a group, a failed read), or a claim that is not a value of the key's
  type; neither a match nor a miss, counted apart, and never ``missing``;
- absent: the record's connector carries the key and the record holds no value for it (``missing``).

A record of another connector is outside the key: never a match, never ``missing``, never unknown. So is a record of
the key's connector outside the scope the key names (``attribute_key_scope``: a Notion row of another data source, a Salesforce
task for a case field, an issue of another repository).
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

from app.modules.attributes.canonical import Case, canonical_keyword, keyword_set
from app.modules.attributes.claims import (
    EXTRACTED_ATTRIBUTES,
    SOURCE_ATTRIBUTES,
    ClaimsUnreadable,
    decode_map,
    strip_claims,
)
from app.modules.attributes.definition import (
    ANY_SOURCE,
    Applies,
    AttributeDefinition,
    AttributeType,
    ClaimMethod,
    DefinitionStatus,
)
from app.modules.attributes.resolver import (
    ResolvedState,
    parse_extracted_claims,
    resolve,
)
from app.modules.attributes.source_refs import REF_TYPES
from app.modules.attributes.values_pass import connector_stale
from app.modules.retrieval.attribute_key_scope import (
    applicability_subject,
    in_key_scope,
)
from app.modules.retrieval.record_query.model import (
    FieldCondition,
    check_date_bound,
    is_attribute_key,
    walk_conditions,
)
from app.modules.retrieval.record_query.relative_time import is_relative

if TYPE_CHECKING:
    from collections.abc import Container, Iterable, Mapping, Sequence

    from app.modules.retrieval.record_query.model import RecordQuery

logger = logging.getLogger(__name__)

#: Values ``describe`` shows for one attribute: each counted in the asker's scope.
MAX_ATTRIBUTE_VALUES = 10

#: Row fields the engine adds: a bound key's value (``VALUES``), the keys it could not judge (``UNKNOWN``), the keys the
#: record's connector carries and the record holds no value for (``ABSENT``), and the keys whose value came from
#: extraction (``EXTRACTED``).
VALUES = "attributes"
UNKNOWN = "attributesUnknown"
ABSENT = "attributesAbsent"
EXTRACTED = "attributesExtracted"
#: Keys the record's own stored claims name with a value (the source's map, or an extraction's): the only evidence that a
#: readable record holds the key. Unknown is not: a key not yet ``indexed`` is unknown on every record of its connector.
NAMED = "attributesNamed"
#: Bound keys that do not apply to the record: another connector's key, a type the key's connector writes no values on,
#: a scope the key names that the record is outside, or a stored applicability context that rules it out. Left out of
#: every condition on the key, with or without a negation, and counted as not applicable.
NOT_APPLICABLE = "attributesNotApplicable"
#: Keys in ``UNKNOWN`` only because the record holds no value and the key's contexts cannot say whether it applies (a
#: dimension the row does not carry): the record lacks the key or the key does not apply to it, and either way it holds
#: no value. ``evaluate.settle`` judges a condition under both readings and decides it when they agree.
UNDECIDED = "attributesUndecided"
#: Date keys whose value is a calendar date (the source wrote a bare ``YYYY-MM-DD``), not a time.
CALENDAR = "attributesCalendar"
_BARE_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")

_KEYWORD_TYPES = (AttributeType.KEYWORD, AttributeType.ENUM, AttributeType.BOOL)
_RANGE_TYPES = (AttributeType.NUMBER, AttributeType.DATE)
#: Keys a grouping may name, when the definition is also facetable. A PERSON key groups by account, each group named
#: only through ``attribute_refs``.
_GROUPABLE = (*_KEYWORD_TYPES, AttributeType.PERSON)
#: Keys whose condition words are kept as asked, for the conditions as applied: an enum's option ids and a PERSON or
#: REFERENCE key's resolved ids name nothing the model asked in.
_WORDS_KEPT = (AttributeType.ENUM, *REF_TYPES)


class AttributeQueryError(ValueError):
    """A key the query names cannot be used as asked; the message is shown to the model."""


class UnknownAttribute(AttributeQueryError):
    """One answer for a key that is not in the catalog, of a source the asker cannot read, or restricted: telling them
    apart would say what the asker may not see."""

    def __init__(self, key: str) -> None:
        super().__init__(f'No attribute "{key}" on records you can open. Find an attribute\'s key with '
                         f'describe: ["<its name>"].')
        self.key = key


class Route(str, Enum):
    GRAPH = "graph"


class RouteReason(str, Enum):
    #: The record index has no reader for projected attributes yet.
    NO_INDEX_READER = "no_index_reader"


def needs_coverage(d: AttributeDefinition) -> bool:
    """Whether the key's values come from its connector's values pass, so whether a record holds one is known only once
    the key's coverage is ``indexed``."""
    return d.connector_id != ANY_SOURCE and ClaimMethod.CONNECTOR in d.claim_methods


@dataclass(frozen=True)
class AttributeBinding:
    """The definitions of the keys a query names, as the asker may see them, and which connector keys are ``indexed``
    (``needs_coverage``): every other one is unknown on every record of its connector. ``asked`` holds the words the
    enum conditions of a key were asked in, one entry for each in the order ``walk_conditions`` meets them."""

    definitions: Mapping[str, AttributeDefinition]
    indexed: frozenset[str] = frozenset()
    asked: Mapping[str, Sequence[tuple[str, ...]]] = field(default_factory=dict)

    @property
    def keys(self) -> list[str]:
        return list(self.definitions)

    def answers(self, key: str) -> bool:
        """Whether a record's stored claims decide ``key``: a key read by a values pass only once that pass finished."""
        d = self.definitions.get(key)
        return d is not None and (not needs_coverage(d) or key in self.indexed)

    def chunk(self, key: str) -> int:
        """The values chunk whose stamp says whether a record's value of ``key`` is current: the one stored on the
        definition, else chunk 1, the only chunk a pass marks ``indexed`` without a stored place. Never derived from
        the key's place in a list, which the writer and the reader would each order their own way."""
        d = self.definitions.get(key)
        return (d.values_chunk if d is not None else 0) or 1

    def connectors(self, keys: Iterable[str]) -> set[str]:
        return {self.definitions[k].connector_id for k in keys if k in self.definitions}

    def label(self, key: str) -> str:
        d = self.definitions.get(key)
        return d.label if d is not None else key


def route(binding: AttributeBinding) -> tuple[Route, RouteReason]:
    """Where a query on ``binding``'s keys is answered. The graph answers every key exactly, so it is the path until the
    index has a reader of projected attributes; the reason is logged, never shown."""
    del binding
    return Route.GRAPH, RouteReason.NO_INDEX_READER


def bind(query: RecordQuery, definitions: Mapping[str, AttributeDefinition]) -> AttributeBinding:
    """The binding of every key ``query`` names, with no key ``indexed`` yet: the caller reads coverage only once the
    query is shown to be well formed. ``definitions`` holds only what the asker may see (``visible``).

    Raises:
        UnknownAttribute: a key the asker may not see, or that does not exist.
        AttributeQueryError: a key used in a way its type does not allow.
    """
    bound: dict[str, AttributeDefinition] = {}
    for key in query.attribute_keys:
        definition = definitions.get(key)
        if definition is None:
            raise UnknownAttribute(key)
        bound[key] = definition
    asked: dict[str, list[tuple[str, ...]]] = {}
    for cond in walk_conditions(query.where):
        if isinstance(cond, FieldCondition) and cond.attribute:
            if cond.in_ is not None and bound[cond.field].type in _WORDS_KEPT:
                asked.setdefault(cond.field, []).append(tuple(cond.in_))
            _check_condition(cond, bound[cond.field])
    by = query.group_by
    if by is not None and is_attribute_key(by.field):
        d = bound[str(by.field)]
        if d.type not in _GROUPABLE or not d.effective_capabilities.facetable:
            raise AttributeQueryError(f"{d.label} ({d.type.value}) cannot be grouped by; group by a value attribute")
    if query.aggregate.op != "count" and is_attribute_key(query.aggregate.field):
        d = bound[str(query.aggregate.field)]
        if d.type is not AttributeType.NUMBER:
            raise AttributeQueryError(f"{query.aggregate.op} needs a number; {d.label} is {d.type.value}")
    return AttributeBinding(bound, asked=asked)


#: How an enum value whose option the definition does not list is shown: never its stored id, which names nothing the
#: asker can read. A deprecated definition's missing options were removed at the source.
UNKNOWN_OPTION = "(unknown option)"
REMOVED_OPTION = "(removed option)"
#: How a PERSON value is shown when no person the asker may see is known for its account, and a REFERENCE value whose
#: record the asker cannot open: never the stored id, which is the source's own and names nothing readable.
UNNAMED_PERSON = "(a person not known here)"
UNNAMED_RECORD = "(a record you cannot open)"


class Named(str):
    """A PERSON or REFERENCE value as ``attribute_refs`` named it: shown as it is, never read again as a stored form (a
    readable record may be titled ``x:Launch``)."""

    __slots__ = ()


def shown_value(d: AttributeDefinition, value: Any) -> Any:  # noqa: ANN401 - a stored value, or a list of them
    """A stored value as an answer shows it: an enum option by its label (``AttributeDefinition.enum_label``), an
    option the definition does not list as ``UNKNOWN_OPTION``; any other type as stored. Only the values passed in are
    looked up, so an answer reads the options of the values it shows and no others. A PERSON or REFERENCE value shows
    as the name ``attribute_refs`` put in its place, and one still in its stored form as a fixed label."""
    if d.type in REF_TYPES and value is not None:
        if isinstance(value, (list, tuple, frozenset, set)):
            return list(dict.fromkeys(shown_value(d, v) for v in value))
        if isinstance(value, Named):
            return value
        # Not named (a path that named nothing): never the stored id, whatever it holds.
        return UNNAMED_PERSON if d.type is AttributeType.PERSON else UNNAMED_RECORD
    if d.type is not AttributeType.ENUM or value is None:
        return value
    if isinstance(value, (list, tuple, frozenset, set)):
        return list(dict.fromkeys(shown_value(d, v) for v in value))
    stored = canonical_keyword(value) or str(value)
    label = d.enum_label(stored)
    if label is not None:
        return label
    return REMOVED_OPTION if d.status is DefinitionStatus.DEPRECATED else UNKNOWN_OPTION


def judged_words(d: AttributeDefinition, asked: Iterable[str], held: Container[str]) -> list[str]:
    """An enum condition's words as the judge reads them beside rows that show options by label. An option id is named
    only when one of those rows holds the option (``held``): no other option's name is the asker's to learn of. One
    whose label another option shares stays an id: by label, a row of the other option would read as the one asked."""
    out: list[str] = []
    for word in asked:
        stored = canonical_keyword(word)
        label = d.enum_label(word) if stored in held else None
        if label is not None and len(d.enum_options_named(label)) > 1:
            label = None
        if label is not None:
            out.append(label)
        if label is None or any(option != stored for option in d.enum_options_named(word)):
            out.append(word)
    return list(dict.fromkeys(out))


def options_of(d: AttributeDefinition, asked: str) -> list[str]:
    """The option ids an enum condition value names: its id and every option whose label it is, in any case (so a label
    shown once for two options matches both, and a label that is also another option's id matches both). Anything else
    is kept as asked, to match nothing."""
    return d.enum_options_named(asked) or [canonical_keyword(asked) or asked]


def with_shown_values(rows: Iterable[Mapping[str, Any]], key: str, d: AttributeDefinition) -> list[dict[str, Any]]:
    """``rows`` with ``key``'s value as ``shown_value`` gives it, for counting by what is shown: two stored values shown
    alike (two unlisted options, two options sharing a label) count a record once."""
    out = []
    for row in rows:
        values = row.get(VALUES) or {}
        if key not in values:
            out.append(dict(row))
            continue
        out.append({**row, VALUES: {**values, key: shown_value(d, values[key])}})
    return out


def with_identities(rows: Iterable[Mapping[str, Any]], key: str, identity: Mapping[str, str]) -> list[dict[str, Any]]:
    """``rows`` with each of ``key``'s values replaced by who or what it names (``attribute_refs.identities``), for
    counting by them: two values naming one person count a record once."""
    out = []
    for row in rows:
        values = row.get(VALUES) or {}
        value = values.get(key)
        if value is None:
            out.append(dict(row))
            continue
        items = value if isinstance(value, (list, tuple, set, frozenset)) else [value]
        mapped = list(dict.fromkeys(identity.get(v, v) if isinstance(v, str) else v for v in items))
        out.append({**row, VALUES: {**values, key: mapped if isinstance(value, (list, tuple, set, frozenset))
                                    else mapped[0]}})
    return out


def _check_condition(cond: FieldCondition, d: AttributeDefinition) -> None:
    if not d.effective_capabilities.filterable:
        raise AttributeQueryError(f"{d.label} ({d.type.value}) is not a filter; pass its words in text.about")
    if cond.missing is not None:
        return
    if cond.in_ is not None and d.type in REF_TYPES:
        # People or records, resolved to their stored forms at planning (``attribute_refs``), never compared as asked.
        return
    if cond.in_ is not None:
        if d.type not in _KEYWORD_TYPES:
            raise AttributeQueryError(f'{d.label} is a {d.type.value}: filter it with "from" and/or "to"'
                                      if d.type in _RANGE_TYPES else f"{d.label} ({d.type.value}) takes no \"in\"")
        if d.type is AttributeType.ENUM:
            # The stored value is the option id; the model names an option as it was shown (``shown_value``).
            cond.in_ = [o for v in cond.in_ for o in options_of(d, v)]
        return
    if d.type is AttributeType.NUMBER:
        for name in ("from_", "to"):
            bound = getattr(cond, name)
            if isinstance(bound, str):
                try:
                    setattr(cond, name, float(bound))
                except ValueError:
                    raise AttributeQueryError(f"{d.label} is a number: its bounds are numbers") from None
        return
    if d.type is AttributeType.DATE:
        try:
            # Text a number bound passes ("3") is no date; left to the evaluator, it fails only once a holder is read.
            for b in (cond.from_, cond.to):
                if b is not None:
                    if not isinstance(b, str):
                        raise ValueError(b)
                    check_date_bound(b)
        except ValueError:
            raise AttributeQueryError(f"{d.label} is a date: its bounds are YYYY-MM-DD or now/today with an offset "
                                      "(today-7d)") from None
        return
    raise AttributeQueryError(f'{d.label} ({d.type.value}) takes "in" or "missing", not "from"/"to"')


def visible(definitions: Iterable[AttributeDefinition], readable_connectors: Iterable[str]) -> dict[str, AttributeDefinition]:
    """The definitions an asker may name: of a connector they can read (or of every source), never restricted or
    row-only. Whether they read a record holding a value is decided lazily, after the query (``holders``)."""
    readable = set(readable_connectors)
    return {d.key: d for d in definitions
            if d.askable and (d.connector_id in readable or d.connector_id == ANY_SOURCE)}


def _of_connector(d: AttributeDefinition, row: Mapping[str, Any]) -> bool:
    return d.connector_id == ANY_SOURCE or str(row.get("connectorId") or "") == d.connector_id


def _in_scope(d: AttributeDefinition, row: Mapping[str, Any]) -> bool:
    """Whether ``row``, a record of ``d``'s connector, is of a type the connector writes values on and inside the
    narrower scope the key may name (a Notion key's data source, a Salesforce key's object, a repository;
    ``attribute_key_scope``)."""
    return d.connector_id == ANY_SOURCE or in_key_scope(d.connector_name, d.key, row)


def _applicability(d: AttributeDefinition, row: Mapping[str, Any]) -> Applies:
    """What ``d``'s stored contexts say of ``row``, judged from the definition and the row alone."""
    return d.applies_to(applicability_subject(row)) if d.applicability else Applies.IN


def _row_value(value: object) -> object:
    if isinstance(value, frozenset):
        return sorted(value, key=str)
    return value


def _decoded(row: Mapping[str, Any], field_name: str) -> dict[str, Any] | None:
    """The claim map ``field_name`` of ``row``; None when it cannot be read."""
    try:
        return decode_map(row, field_name)
    except ClaimsUnreadable:
        return None


def resolve_row(row: dict[str, Any], binding: AttributeBinding | None) -> dict[str, Any]:
    """``row`` without its claim maps, with the resolved value of every bound key that applies to it."""
    out = strip_claims(row)
    if binding is None or not binding.definitions:
        return out
    values: dict[str, Any] = {}
    unknown: list[str] = []
    absent: list[str] = []
    extracted: list[str] = []
    calendar: list[str] = []
    stored, found_extracted = _decoded(row, SOURCE_ATTRIBUTES), _decoded(row, EXTRACTED_ATTRIBUTES)
    # Either map unreadable leaves every value unknown: which claim would win cannot be read. Each readable map still
    # names its own keys, so a corrupt extracted map hides no key the source map names.
    source = stored if stored is not None and found_extracted is not None else None
    found_extracted = found_extracted or {}
    content_rev = str(row.get("contentRev") or "")
    named: list[str] = []
    outside: list[str] = []
    undecided: list[str] = []
    for key, d in binding.definitions.items():
        if not _of_connector(d, row) or not _in_scope(d, row):
            outside.append(key)
            continue
        claims = parse_extracted_claims(found_extracted, key)
        holds = (stored or {}).get(key) is not None or bool(claims)
        if holds:
            named.append(key)
        if source is None or not binding.answers(key):
            # A claim map that is not readable says nothing, and neither does one whose key's values are still being
            # read for the connector (its contexts among them): unknown, never absent.
            unknown.append(key)
            continue
        # A stored value decides; without one, the key's contexts may only narrow where it applies.
        verdict = Applies.IN if holds else _applicability(d, row)
        if verdict is Applies.OUT:
            outside.append(key)
            continue
        resolution = resolve(
            d, connector_value=source.get(key), connector_stale=connector_stale(row, d),
            extracted=claims, content_rev=content_rev,
        )
        if verdict is Applies.UNKNOWN:
            unknown.append(key)
            # Undecided only where the record is known to hold no value: a stale chunk may hold one now, so it stays
            # unknown for every condition, as on any record.
            if resolution.state is ResolvedState.ABSENT:
                undecided.append(key)
            continue
        if resolution.state is ResolvedState.VALUE:
            values[key] = _row_value(resolution.value)
            if resolution.method is ClaimMethod.EXTRACTED:
                extracted.append(key)
            elif d.type is AttributeType.DATE and is_bare_date(source.get(key)):
                calendar.append(key)
        elif resolution.state is ResolvedState.UNKNOWN:
            unknown.append(key)
        else:
            absent.append(key)
    out[VALUES], out[UNKNOWN], out[ABSENT], out[EXTRACTED] = values, unknown, absent, extracted
    out[CALENDAR], out[NAMED], out[NOT_APPLICABLE], out[UNDECIDED] = calendar, named, outside, undecided
    return out


def undecided(row: Mapping[str, Any]) -> tuple[str, ...]:
    """The keys ``row`` holds no value of whose contexts cannot say whether they apply to it (``UNDECIDED``)."""
    return tuple(row.get(UNDECIDED) or ())


def read_as(row: Mapping[str, Any], applying: Iterable[str], not_applying: Iterable[str]) -> dict[str, Any]:
    """``row`` with undecided keys read one way: those in ``applying`` held by it with no value, those in
    ``not_applying`` not applying to it."""
    on, off = set(applying), set(not_applying)
    out = dict(row)
    out[UNKNOWN] = [k for k in row.get(UNKNOWN) or () if k not in on | off]
    out[UNDECIDED] = [k for k in row.get(UNDECIDED) or () if k not in on | off]
    out[ABSENT] = [*(row.get(ABSENT) or ()), *sorted(on)]
    out[NOT_APPLICABLE] = [*(row.get(NOT_APPLICABLE) or ()), *sorted(off)]
    return out


def is_bare_date(raw: object) -> bool:
    """A value written as a date alone: compared as a calendar date, whatever time its epoch ms lands on."""
    return isinstance(raw, str) and _BARE_DATE.fullmatch(raw.strip()) is not None


def is_calendar(row: Mapping[str, Any], key: str) -> bool:
    return key in (row.get(CALENDAR) or ())


def is_unknown(row: Mapping[str, Any], key: str) -> bool:
    return key in (row.get(UNKNOWN) or ())


def value_of(row: Mapping[str, Any], key: str) -> Any:  # noqa: ANN401 - a keyword, a number, epoch ms or a list
    return (row.get(VALUES) or {}).get(key)


def applies(row: Mapping[str, Any], key: str) -> bool:
    return key in (row.get(VALUES) or {}) or key in (row.get(ABSENT) or ()) or is_unknown(row, key)


def not_applicable(row: Mapping[str, Any], key: str) -> bool:
    """A record the key does not apply to (``NOT_APPLICABLE``): never a value, never missing, never unknown."""
    return key in (row.get(NOT_APPLICABLE) or ())


@dataclass
class AttributeSummary:
    """One key over the matched records: how many hold a value, how many are unknown, the top values (keywords) or the
    range (numbers, dates). Every number is counted over records the asker can read."""

    key: str
    holders: int = 0
    unknown: int = 0
    values: list[tuple[str, int]] = field(default_factory=list)
    low: float | None = None
    high: float | None = None


def summarize(
    key: str, rows: Iterable[Mapping[str, Any]], *, top: int = MAX_ATTRIBUTE_VALUES,
    definition: AttributeDefinition | None = None, identity: Mapping[str, str] | None = None,
) -> AttributeSummary:
    """``definition``: the key's, so its values are counted as shown (``shown_value``). ``identity``: a PERSON or
    REFERENCE key's values by who or what they name (``with_identities``)."""
    if definition is not None and definition.type is AttributeType.ENUM:
        rows = with_shown_values(rows, key, definition)
    if identity is not None:
        rows = with_identities(rows, key, identity)
    out = AttributeSummary(key)
    counts: Counter[str] = Counter()
    numbers: list[float] = []
    for row in rows:
        if is_unknown(row, key):
            out.unknown += 1
            continue
        value = value_of(row, key)
        if value is None:
            continue
        out.holders += 1
        if definition is not None and definition.type is AttributeType.ENUM:
            # Labels as a row and a group show them: two that differ only in outer spaces stay two.
            counts.update(set(value) if isinstance(value, list) else [value])
            continue
        # Shown in the form ``in`` compares (``true``, not ``True``), so a value copied from the summary matches.
        if isinstance(value, list):
            counts.update(keyword_set(value, Case.PRESERVE))
        elif isinstance(value, bool) or not isinstance(value, (int, float)):
            if (shown := canonical_keyword(value, Case.PRESERVE)) is not None:
                counts[shown] += 1
        else:
            numbers.append(float(value))
    out.values = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:top]
    if numbers:
        out.low, out.high = min(numbers), max(numbers)
    return out


def relative_bounds(query: RecordQuery) -> bool:
    """Whether a condition of the query reads a bound relative to now."""
    return any(isinstance(c, FieldCondition) and (is_relative(c.from_) or is_relative(c.to))
               for c in walk_conditions(query.where))


__all__ = [
    "CALENDAR", "is_bare_date", "is_calendar",
    "ABSENT", "EXTRACTED", "MAX_ATTRIBUTE_VALUES", "NAMED", "NOT_APPLICABLE", "UNKNOWN", "VALUES", "AttributeBinding", "AttributeQueryError",
    "AttributeSummary", "Route", "RouteReason", "UnknownAttribute", "applies", "bind", "is_unknown", "judged_words", "relative_bounds",
    "needs_coverage", "not_applicable", "resolve_row", "route", "summarize", "value_of", "visible",
    "REMOVED_OPTION", "UNKNOWN_OPTION", "Named", "UNNAMED_PERSON", "UNNAMED_RECORD", "options_of", "shown_value",
    "with_identities", "with_shown_values",
]
