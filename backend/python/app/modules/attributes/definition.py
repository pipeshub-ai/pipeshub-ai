"""The one attribute definition: every field a subject may carry beyond the core fields, whoever defines it.

It merges the record-index catalog's definition (connector-scoped keys, visibility, aliases, lookup) with the record
metadata schema's (richer types, filter flags, semantic labels; ``app.models.record_metadata``). The 1.0 fields keep
their order and meaning, so every caller and stored row of the record-index catalog reads as before; everything added
is keyword-only with a default (``adapters.py`` maps the record-metadata shapes onto it).

The parts most likely to change while the design settles live elsewhere: the key grammar in ``keys.py``, the core
``*/`` keys in ``core_keys.py``.
"""

from __future__ import annotations

from dataclasses import KW_ONLY, dataclass, field
from enum import Enum

from app.config.constants.arangodb import CONNECTORS_WITH_STORED_ONLY_ATTRIBUTES
from app.modules.attributes import keys
from app.modules.attributes.canonical import canonical_keyword

ANY_SOURCE = keys.ANY_SOURCE
ORG_SCOPE = keys.ORG_SCOPE
KEY_SEPARATOR = keys.KEY_SEPARATOR
#: Options an enum definition may list; a help desk's largest dropdown has about 2,000.
MAX_ENUM_VALUES = 5_000
MAX_LABEL_CHARS = 256


class InvalidAttribute(ValueError):
    pass


class AttributeType(str, Enum):
    KEYWORD = "keyword"
    NUMBER = "number"
    DATE = "date"  # epoch ms
    BOOL = "bool"
    #: One of ``enum_values``; the stored value is the option id, never its label.
    ENUM = "enum"
    #: A source account in its source form (``u:<account id>`` or ``e:<email>``), resolved to a person at plan time.
    PERSON = "person"
    #: Another record in its source form (``x:<external id>``), resolved at plan time.
    REFERENCE = "reference"
    #: Free text: searchable, never a filter.
    TEXT = "text"


class Visibility(str, Enum):
    """Who may see an attribute's values.

    RECORD: whoever may read the record. RESTRICTED: the source restricts the field
    per user (Salesforce field-level security); such values are never indexed and
    the attribute is never shown until field grants are synced."""

    RECORD = "record"
    RESTRICTED = "restricted"


class DefinitionOrigin(str, Enum):
    CONNECTOR = "connector"
    PACK = "pack"
    ORG = "org"
    #: Proposed by discovery over content; never counts until a person or a rule accepts it.
    DISCOVERED = "discovered"


class ClaimMethod(str, Enum):
    """How a value for a key may be claimed; survivorship order is this order."""

    CONNECTOR = "connector"
    #: A verdict that carries a value; only for a key whose values are extracted.
    CORRECTION = "correction"
    EXTRACTED = "extracted"


class Cardinality(str, Enum):
    ONE = "one"
    MANY = "many"


class ValueClass(str, Enum):
    """The value set: CLOSED (a source-listed option set), OPEN (an unlisted but repeating set, such as labels),
    FREE (unbounded: numbers, dates, ids, text)."""

    CLOSED = "closed"
    OPEN = "open"
    FREE = "free"


class Subject(str, Enum):
    RECORD = "record"
    RECORD_GROUP = "record_group"
    CONNECTOR = "connector"


class DefinitionStatus(str, Enum):
    ACTIVE = "active"
    DEPRECATED = "deprecated"


@dataclass(frozen=True)
class Capabilities:
    filterable: bool = True
    facetable: bool = False
    sortable: bool = False
    searchable: bool = False
    retrievable: bool = True

    def __post_init__(self) -> None:
        if self.facetable and not (self.filterable and self.retrievable):
            raise InvalidAttribute("facetable needs filterable and retrievable")


_TYPE_CAPABILITIES = {
    AttributeType.KEYWORD: Capabilities(facetable=True, sortable=True),
    AttributeType.ENUM: Capabilities(facetable=True, sortable=True),
    AttributeType.BOOL: Capabilities(facetable=True),
    AttributeType.PERSON: Capabilities(facetable=True),
    AttributeType.REFERENCE: Capabilities(),
    AttributeType.NUMBER: Capabilities(sortable=True),
    AttributeType.DATE: Capabilities(sortable=True),
    AttributeType.TEXT: Capabilities(filterable=False, searchable=True),
}
_VALUE_CLASS = {AttributeType.ENUM: ValueClass.CLOSED, AttributeType.BOOL: ValueClass.CLOSED,
                AttributeType.KEYWORD: ValueClass.OPEN}


class Applies(str, Enum):
    """Whether a definition applies to a subject: three-valued, since a subject may not carry what a context names."""

    IN = "in"
    OUT = "out"
    #: A dimension a context names that the subject does not carry: neither in nor out.
    UNKNOWN = "unknown"


#: Contexts one definition may hold. Judging a key reads its definition's contexts for every record, so the cost of a
#: question stays bounded by its bound keys; a writer with more contexts than this stores none and leaves the key
#: unanswered.
MAX_APPLICABILITY_CONTEXTS = 256
#: The stored row form of each dimension (``ApplicabilityContext.to_row``).
_ROW_KEYS = {"connector": "connector", "record_group": "recordGroup", "record_type": "recordType", "form": "form",
             "object_type": "objectType"}
_FROM_ROW_KEYS = {row_key: name for name, row_key in _ROW_KEYS.items()}


@dataclass(frozen=True)
class ApplicabilityContext:
    """Where a definition applies: a conjunction over these dimensions; None means any."""

    connector: str | None = None
    record_group: str | None = None
    record_type: str | None = None
    form: str | None = None
    object_type: str | None = None

    def __post_init__(self) -> None:
        for name in _ROW_KEYS:
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value):
                raise InvalidAttribute(f"applicability {name} must be a non-empty id")

    def matches(self, subject: ApplicabilityContext) -> Applies:
        """Whether a subject in ``subject``'s context lies inside this one: out when a dimension this context names
        differs from the subject's, else unknown when the subject does not carry one it names (the field can be shown
        neither to apply nor not to), else in."""
        verdict = Applies.IN
        for name in _ROW_KEYS:
            mine = getattr(self, name)
            if mine is None:
                continue
            theirs = getattr(subject, name)
            if theirs is None:
                verdict = Applies.UNKNOWN
            elif theirs != mine:
                return Applies.OUT
        return verdict

    def to_row(self) -> dict[str, str]:
        return {_ROW_KEYS[name]: value for name in _ROW_KEYS if (value := getattr(self, name)) is not None}

    @classmethod
    def from_row(cls, row: object) -> ApplicabilityContext:
        """The context ``to_row`` stored. A row that is not an object, or names a dimension this release does not know,
        is refused: read as "any", it would widen where the definition applies."""
        if not isinstance(row, dict):
            raise InvalidAttribute("an applicability context is not an object")
        unknown = set(row) - set(_FROM_ROW_KEYS)
        if unknown:
            raise InvalidAttribute("an applicability context names a dimension this release does not know")
        return cls(**{_FROM_ROW_KEYS[k]: v for k, v in row.items()})


def _parse_origin(origin: str) -> tuple[DefinitionOrigin, str]:
    kind, _, name = origin.partition(":")
    try:
        parsed = DefinitionOrigin(kind)
    except ValueError:
        raise InvalidAttribute(f"origin {origin!r} is not connector, pack:<name>, org or discovered[:<by>]") from None
    if parsed is DefinitionOrigin.PACK and not name:
        raise InvalidAttribute(f"origin {origin!r} names no pack")
    if parsed in (DefinitionOrigin.CONNECTOR, DefinitionOrigin.ORG) and name:
        raise InvalidAttribute(f"origin {origin!r} takes no name")
    return parsed, name


def attribute_key(scope: str, field_id: str) -> str:
    """The 1.0 key check: a scope and a field id with no ``=`` or whitespace. Kept for 1.0 callers; new code builds
    keys with ``keys.make_key``."""
    key = f"{scope}{KEY_SEPARATOR}{field_id}"
    if not scope or not field_id or "=" in key or key.split() != [key]:
        raise InvalidAttribute(f"not an attribute key: {key!r}")
    return key


@dataclass(frozen=True)
class AttributeDefinition:
    """One attribute. ``origin`` is ``connector``, ``pack:<name>``, ``org`` or ``discovered[:<by>]``."""

    key: str
    label: str
    type: AttributeType
    connector_name: str
    connector_id: str
    origin: str = "connector"
    description: str = ""
    visibility: Visibility = Visibility.RECORD
    aliases: tuple[str, ...] = ()
    _: KW_ONLY
    #: Names lookup matches but never shows (old labels, source clause names).
    hidden_aliases: tuple[str, ...] = ()
    subject: Subject = Subject.RECORD
    cardinality: Cardinality = Cardinality.ONE
    #: None: the type's usual class (``value_class_of``).
    value_class: ValueClass | None = None
    #: (option id, label) pairs of an ENUM, in the source's order.
    enum_values: tuple[tuple[str, str], ...] = ()
    unit: str = ""
    semantic_label: str = ""
    #: None: the type's defaults (``capabilities_of``).
    capabilities: Capabilities | None = None
    claim_methods: tuple[ClaimMethod, ...] = (ClaimMethod.CONNECTOR,)
    #: The source decides per row who sees the value; it is never indexed or shown until a live row check exists.
    row_only: bool = False
    #: Computed by the source (formulas, roll-ups): never counted in an exact total unless re-read.
    volatile: bool = False
    #: The source keeps a changelog of this field.
    history: bool = False
    #: Empty: applies wherever its connector does.
    applicability: tuple[ApplicabilityContext, ...] = ()
    #: The values-pass chunk this key is read in; frozen once assigned (0: not assigned).
    values_chunk: int = 0
    status: DefinitionStatus = DefinitionStatus.ACTIVE
    #: Reserved: set by nothing. A type change retypes the key in place (``type_gen``), never under a new key.
    supersedes: str = ""
    #: Bumped by the catalog when a projection-shaping field changes; never set by a writer.
    key_epoch: int = field(default=0, compare=False)
    #: The scope's type generation at this key's last change of type or cardinality (0: never retyped). A record's
    #: values of the key read under an older generation are unknown (``values_pass.connector_stale``). Set by the
    #: catalog only.
    type_gen: int = field(default=0, compare=False)

    def __post_init__(self) -> None:
        scope, sep, field_id = self.key.partition(KEY_SEPARATOR)
        if not sep:
            raise InvalidAttribute(f"{self.key!r} has no scope")
        attribute_key(scope, field_id)
        if scope != self.connector_id:
            raise InvalidAttribute(f"{self.key!r} is not scoped to its connector {self.connector_id!r}")
        if not self.label.strip():
            raise InvalidAttribute(f"{self.key!r} has no label")
        origin, _ = _parse_origin(self.origin)
        if origin is DefinitionOrigin.ORG and scope != ORG_SCOPE:
            raise InvalidAttribute(f"{self.key!r}: an org's definition is scoped {ORG_SCOPE!r}")
        if self.enum_values and self.type is not AttributeType.ENUM:
            raise InvalidAttribute(f"{self.key!r}: enum_values are for enum attributes only")
        if len(self.enum_values) > MAX_ENUM_VALUES:
            raise InvalidAttribute(f"{self.key!r}: more than {MAX_ENUM_VALUES} enum values")
        ids = [option for option, _ in self.enum_values]
        if len(set(ids)) != len(ids) or any(not option for option in ids):
            raise InvalidAttribute(f"{self.key!r}: an enum option id is empty or repeats")
        if not self.claim_methods or len(set(self.claim_methods)) != len(self.claim_methods):
            raise InvalidAttribute(f"{self.key!r}: claim methods are empty or repeat")
        if ClaimMethod.CORRECTION in self.claim_methods and ClaimMethod.EXTRACTED not in self.claim_methods:
            # A verdict may correct a model's value, never the source's own (no user value overrides a source value).
            raise InvalidAttribute(f"{self.key!r}: a correction applies only to an extracted key")
        if self.values_chunk < 0:
            raise InvalidAttribute(f"{self.key!r}: values_chunk is not negative")
        if len(self.applicability) > MAX_APPLICABILITY_CONTEXTS:
            raise InvalidAttribute(f"{self.key!r}: more than {MAX_APPLICABILITY_CONTEXTS} applicability contexts")

    @property
    def field_id(self) -> str:
        return self.key.partition(KEY_SEPARATOR)[2]

    @property
    def origin_kind(self) -> DefinitionOrigin:
        return _parse_origin(self.origin)[0]

    @property
    def origin_name(self) -> str:
        """The pack, or who discovered it; empty otherwise."""
        return _parse_origin(self.origin)[1]

    @property
    def effective_capabilities(self) -> Capabilities:
        return self.capabilities if self.capabilities is not None else _TYPE_CAPABILITIES[self.type]

    @property
    def effective_value_class(self) -> ValueClass:
        return self.value_class if self.value_class is not None else _VALUE_CLASS.get(self.type, ValueClass.FREE)

    @property
    def fails_closed(self) -> bool:
        """Values only a per-user grant or a per-row check may show: invisible to everyone until that exists."""
        return self.visibility is Visibility.RESTRICTED or self.row_only

    @property
    def askable(self) -> bool:
        """Whether a person's question, list or suggestion may name the attribute. The attributes a custom source declares
        are stored, but no question can be asked about them yet: they answer as attributes that do not exist."""
        return not self.fails_closed and not self.stored_only

    @property
    def stored_only(self) -> bool:
        """Kept on the record and given back to the source, and copied nowhere else: into no index and no shared content."""
        return self.connector_name in CONNECTORS_WITH_STORED_ONLY_ATTRIBUTES

    def applies_to(self, context: ApplicabilityContext) -> Applies:
        """In when no context is stored or one holds ``context``; else unknown when one may; else out."""
        if not self.applicability:
            return Applies.IN
        verdicts = {c.matches(context) for c in self.applicability}
        return Applies.IN if Applies.IN in verdicts else Applies.UNKNOWN if Applies.UNKNOWN in verdicts else Applies.OUT

    def enum_label(self, option_id: str) -> str | None:
        """The label of the option ``option_id`` names, compared in the canonical form the resolver stores a value in:
        a source may list an option as " Bug " or in decomposed Unicode, and its stored value is "Bug" in NFC."""
        wanted = canonical_keyword(option_id)
        if wanted is None:
            return None
        return next((label for option, label in self.enum_values if canonical_keyword(option) == wanted), None)

    def enum_options_named(self, text: str) -> list[str]:
        """The options ``text`` names, in their stored (canonical) form: the option whose id it is and every option whose
        label it is, both sides compared canonically. A label shared by two options names both. A label is matched in
        any case only when no label is ``text`` exactly: labels that differ only in case are shown as separate values,
        so asking for one of them selects that one, as its count said."""
        wanted = canonical_keyword(text)
        if wanted is None:
            return []
        listed = [(stored, canonical_keyword(label) or "") for option, label in self.enum_values
                  if (stored := canonical_keyword(option)) is not None]
        exact = [stored for stored, label in listed if label == wanted]
        folded = wanted.casefold()
        by_label = exact or [stored for stored, label in listed if label.casefold() == folded]
        return list(dict.fromkeys([*(stored for stored, _ in listed if stored == wanted), *by_label]))

    def projection_shape(self) -> tuple[object, ...]:
        """The fields that shape an index document: a change to any of them bumps ``key_epoch``. ``claim_methods`` is one:
        the resolver takes a value only from a method the key allows, so dropping one changes what is projected."""
        return (self.type, self.visibility, self.row_only, self.effective_capabilities, self.volatile, self.status,
                self.supersedes, self.values_chunk, self.cardinality, frozenset(self.claim_methods))
