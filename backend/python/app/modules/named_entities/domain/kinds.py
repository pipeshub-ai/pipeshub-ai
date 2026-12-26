"""The entity kinds extraction knows about.

A new kind is added here and nowhere else. Recognizers, normalizers and the
graph writer all read ``ENTITY_TYPE_REGISTRY``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class EntityCategory(str, Enum):
    PERSON = "Person"
    LOCATION = "Location"
    ORGANIZATION = "Organization"
    EVENT = "Event"
    PRODUCT = "Product"
    SKILL = "Skill"
    DATETIME = "DateTime"
    QUANTITY = "Quantity"
    EMAIL = "Email"
    URL = "URL"
    PHONE = "PhoneNumber"
    IP = "IpAddress"


class EntitySource(str, Enum):
    PATTERN = "pattern"
    VALUE = "value"
    SEMANTIC = "semantic"


class EntityKind(str, Enum):
    PERSON = "person"
    PERSON_TYPE = "person_type"
    ORGANIZATION = "organization"
    EVENT = "event"
    PRODUCT = "product"
    SKILL = "skill"
    LOCATION = "location"
    CITY = "city"
    STATE = "state"
    COUNTRY_REGION = "country_region"
    ADDRESS = "address"
    DATE = "date"
    DATE_RANGE = "date_range"
    DATE_TIME = "date_time"
    DURATION = "duration"
    CURRENCY = "currency"
    PERCENTAGE = "percentage"
    AGE = "age"
    DIMENSION = "dimension"
    EMAIL = "email"
    URL = "url"
    PHONE = "phone"
    IP = "ip"


@dataclass(frozen=True)
class EntityTypeSpec:
    kind: EntityKind
    category: EntityCategory
    tags: tuple[str, ...]
    source: EntitySource
    is_pii: bool
    embeddable: bool
    resolvable: bool
    default_enabled: bool = True
    # The value types a mention of this kind may carry; any other is not this kind.
    value_types: tuple[str, ...] = ()


def _spec(
    kind: EntityKind,
    category: EntityCategory,
    source: EntitySource,
    *,
    tags: tuple[str, ...] = (),
    is_pii: bool = False,
    embeddable: bool = False,
    resolvable: bool = False,
    default_enabled: bool = True,
    value_types: tuple[str, ...] = (),
) -> EntityTypeSpec:
    return EntityTypeSpec(
        kind=kind,
        category=category,
        tags=tags or (category.value,),
        source=source,
        is_pii=is_pii,
        embeddable=embeddable,
        resolvable=resolvable,
        default_enabled=default_enabled,
        value_types=value_types or _DEFAULT_VALUE_TYPES[source],
    )


_DEFAULT_VALUE_TYPES = {
    EntitySource.SEMANTIC: ("name",),
    EntitySource.PATTERN: ("contact",),
    EntitySource.VALUE: (),
}
_SEMANTIC = EntitySource.SEMANTIC
_VALUE = EntitySource.VALUE
_PATTERN = EntitySource.PATTERN

ENTITY_TYPE_REGISTRY: dict[EntityKind, EntityTypeSpec] = {
    EntityKind.PERSON: _spec(EntityKind.PERSON, EntityCategory.PERSON, _SEMANTIC, is_pii=True, embeddable=True, resolvable=True),
    EntityKind.PERSON_TYPE: _spec(EntityKind.PERSON_TYPE, EntityCategory.PERSON, _SEMANTIC, embeddable=True, resolvable=True),
    EntityKind.ORGANIZATION: _spec(EntityKind.ORGANIZATION, EntityCategory.ORGANIZATION, _SEMANTIC, embeddable=True, resolvable=True),
    EntityKind.EVENT: _spec(EntityKind.EVENT, EntityCategory.EVENT, _SEMANTIC, embeddable=True, resolvable=True),
    EntityKind.PRODUCT: _spec(EntityKind.PRODUCT, EntityCategory.PRODUCT, _SEMANTIC, embeddable=True, resolvable=True),
    EntityKind.SKILL: _spec(EntityKind.SKILL, EntityCategory.SKILL, _SEMANTIC, embeddable=True, resolvable=True),
    EntityKind.LOCATION: _spec(EntityKind.LOCATION, EntityCategory.LOCATION, _SEMANTIC, tags=("Location",), embeddable=True, resolvable=True),
    EntityKind.CITY: _spec(EntityKind.CITY, EntityCategory.LOCATION, _SEMANTIC, tags=("Location", "City"), embeddable=True, resolvable=True),
    EntityKind.STATE: _spec(EntityKind.STATE, EntityCategory.LOCATION, _SEMANTIC, tags=("Location", "State"), embeddable=True, resolvable=True),
    EntityKind.COUNTRY_REGION: _spec(EntityKind.COUNTRY_REGION, EntityCategory.LOCATION, _SEMANTIC, tags=("Location", "CountryRegion"), embeddable=True, resolvable=True),
    EntityKind.ADDRESS: _spec(EntityKind.ADDRESS, EntityCategory.LOCATION, _SEMANTIC, tags=("Location", "Address"), is_pii=True, embeddable=True, resolvable=True),
    EntityKind.DATE: _spec(EntityKind.DATE, EntityCategory.DATETIME, _VALUE, value_types=("date_range",)),
    EntityKind.DATE_RANGE: _spec(EntityKind.DATE_RANGE, EntityCategory.DATETIME, _VALUE, value_types=("date_range",)),
    EntityKind.DATE_TIME: _spec(EntityKind.DATE_TIME, EntityCategory.DATETIME, _VALUE, value_types=("date_range",)),
    EntityKind.DURATION: _spec(EntityKind.DURATION, EntityCategory.DATETIME, _VALUE, value_types=("duration",)),
    EntityKind.CURRENCY: _spec(EntityKind.CURRENCY, EntityCategory.QUANTITY, _VALUE, value_types=("money",)),
    EntityKind.PERCENTAGE: _spec(EntityKind.PERCENTAGE, EntityCategory.QUANTITY, _VALUE, value_types=("percent",)),
    EntityKind.AGE: _spec(EntityKind.AGE, EntityCategory.QUANTITY, _VALUE, value_types=("quantity",)),
    EntityKind.DIMENSION: _spec(EntityKind.DIMENSION, EntityCategory.QUANTITY, _VALUE, value_types=("quantity",)),
    EntityKind.EMAIL: _spec(EntityKind.EMAIL, EntityCategory.EMAIL, _PATTERN, is_pii=True),
    EntityKind.URL: _spec(EntityKind.URL, EntityCategory.URL, _PATTERN),
    EntityKind.PHONE: _spec(EntityKind.PHONE, EntityCategory.PHONE, _PATTERN, is_pii=True, default_enabled=False),
    EntityKind.IP: _spec(EntityKind.IP, EntityCategory.IP, _PATTERN, is_pii=True, default_enabled=False),
}

# Typed values (dates, amounts, quantities…) are stored per record, not as shared
# nodes: a value such as "2026" or "USD" would be a hub every record write locks.
VALUE_KINDS: frozenset[EntityKind] = frozenset(
    kind for kind, spec in ENTITY_TYPE_REGISTRY.items() if spec.source is EntitySource.VALUE
)

# Kinds whose entities get a vector point; PII is never embedded.
VECTOR_KINDS: frozenset[EntityKind] = frozenset(
    kind for kind, spec in ENTITY_TYPE_REGISTRY.items() if spec.embeddable and not spec.is_pii
)


# What each semantic kind means, for the extractor. Proper-name kinds take one
# specific named thing; a generic noun, a role, a team or a document type is not
# one, which is most of what over-extraction produced.
KIND_GUIDE: dict[EntityKind, str] = {
    EntityKind.PERSON: "a named individual (\"Priya Shah\"). Not a role or a team.",
    EntityKind.PERSON_TYPE: "a role or job title (\"account lead\", \"CFO\"). Not a named person, team or department.",
    EntityKind.ORGANIZATION: (
        "a named company, institution or agency (\"Acme Corp\", \"WHO\"). "
        "Not \"the company\", a team, a department or a channel."
    ),
    EntityKind.PRODUCT: (
        "a named product, service, model or software (\"Edge Pro 2\", \"Kubernetes\"). "
        "Not a generic thing (\"invoice\", \"dashboard\", \"sandbox\") or a document type."
    ),
    EntityKind.EVENT: (
        "a named occurrence (\"Lumora Summit 2025\", \"Q3 board meeting\"). "
        "Not a generic activity (\"renewal\", \"site review\", \"incident report\")."
    ),
    EntityKind.SKILL: "a named competency or technology a person has (\"Python\", \"contract negotiation\").",
    EntityKind.LOCATION: "a named place that is not a city, state, country or address (\"Lake Tahoe\"). Not a room or \"the site\".",
    EntityKind.CITY: "a city or town (\"Portland\").",
    EntityKind.STATE: "a state, province or region inside a country (\"Oregon\").",
    EntityKind.COUNTRY_REGION: "a country or multi-country region (\"Japan\", \"EMEA\").",
    EntityKind.ADDRESS: "a postal or street address.",
}
# Never a name of any semantic kind; the extraction guard rejects these too.
KIND_GUIDE_EXCLUDES = (
    "identifiers (ticket keys, PO or contract numbers, UUIDs), file paths, URLs and email addresses"
)


def spec_for(kind: EntityKind | str) -> EntityTypeSpec | None:
    try:
        parsed = kind if isinstance(kind, EntityKind) else EntityKind(str(kind).casefold())
    except ValueError:
        return None
    return ENTITY_TYPE_REGISTRY.get(parsed)


def gets_vector_point(kind: EntityKind | str, merged_into: object = None) -> bool:
    """Whether a named-entity node gets a vector point: one of ``VECTOR_KINDS``
    and not merged into another node (the survivor's point stands for it)."""
    spec = spec_for(kind)
    return spec is not None and spec.kind in VECTOR_KINDS and not merged_into


# The extractor files one place under any of these, so a hint of one means all.
INTERCHANGEABLE_KINDS: tuple[EntityKind, ...] = (
    EntityKind.LOCATION, EntityKind.CITY, EntityKind.STATE, EntityKind.COUNTRY_REGION,
)
# One name is often both a company and its product, and the extractor files it
# under either; a lookup by one kind must also reach the other.
RELATED_KINDS: tuple[EntityKind, ...] = (EntityKind.PRODUCT, EntityKind.ORGANIZATION)


def kind_family(kind: EntityKind) -> tuple[EntityKind, ...]:
    """The kinds a lookup of ``kind`` reaches: itself and the kinds the
    extractor files the same thing under."""
    for family in (INTERCHANGEABLE_KINDS, RELATED_KINDS):
        if kind in family:
            return family
    return (kind,)


def interchangeable_kinds(kind: EntityKind) -> tuple[EntityKind, ...]:
    """The kinds an exact name match under ``kind`` may be taken from without a check."""
    return INTERCHANGEABLE_KINDS if kind in INTERCHANGEABLE_KINDS else (kind,)


def default_enabled_kinds() -> frozenset[EntityKind]:
    return frozenset(kind for kind, spec in ENTITY_TYPE_REGISTRY.items() if spec.default_enabled)


# Kinds whose short forms name one thing across records ("Pinecrest" for "Pinecrest
# Hospitality"). A person's first name is shared by every person with it, so it is not one.
ALIAS_KINDS = frozenset({EntityKind.ORGANIZATION, EntityKind.PRODUCT})


def semantic_kinds(enabled: frozenset[EntityKind]) -> frozenset[EntityKind]:
    return frozenset(
        kind for kind in enabled if ENTITY_TYPE_REGISTRY[kind].source is EntitySource.SEMANTIC
    )
