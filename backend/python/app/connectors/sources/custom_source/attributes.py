"""The typed attributes of a custom source: declaring them, checking an item's values, and what filters read.

Two stores, both under the organization and the source. The metadata schema registry holds the versions an item
names; it knows fewer types than a source may declare, so the full definitions live in the attribute catalog. The
catalog is written first and the version last: a request cut off between the two left no version that names an
undefined field, and the same request sent again completes it.
"""

import hashlib
import math
import secrets
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import Connectors
from app.connectors.sources.custom_source import contract
from app.models.record_metadata import (
    MAX_STRING_BYTES,
    PropertyDefinition,
    PropertyType,
)
from app.modules.attributes import keys
from app.modules.attributes.catalog_store import (
    CatalogPagesMissing,
    CatalogWriteConflict,
    GenerationalCatalogStore,
)
from app.modules.attributes.coverage import INDEXED, CoverageStore
from app.modules.attributes.definition import (
    AttributeDefinition,
    AttributeType,
    Capabilities,
    Cardinality,
)
from app.modules.attributes.time_values import to_ms
from app.modules.record_metadata import schemas as record_schemas
from app.modules.record_metadata.schemas import (
    MetadataSchemaRegistry,
    SchemaConflict,
    check_new_schema,
    delete_connector_schemas,
)

_MAX_INT = contract.MAX_SAFE_INTEGER
_MAX_LIST = 64
#: Field names, and options of one field, a source may declare over its whole time: none is ever dropped.
_MAX_NAMES = 1000
_MAX_OPTIONS = 1000
#: A request that holds a source's schema longer than this is taken to be gone.
_LOCK_SECONDS = 60
#: ``<this><org>/<connector>``; erased with the organization.
LOCK_DIRECTORY = "/services/customSource/schemaLocks/"
_TIME_TYPES = ("DATE", "DATETIME", "DURATION")
_LISTS = ("STRING_LIST", "ENUM_LIST")

_REGISTRY_TYPE = {
    "STRING": PropertyType.STRING, "STRING_LIST": PropertyType.STRING_LIST, "ENUM": PropertyType.ENUM,
    "ENUM_LIST": PropertyType.ENUM, "BOOL": PropertyType.BOOL, "INT": PropertyType.INT,
    "FLOAT": PropertyType.FLOAT, "DATE": PropertyType.DATETIME, "DATETIME": PropertyType.DATETIME,
    "DURATION": PropertyType.INT,
}
_CATALOG_TYPE = {
    "STRING": AttributeType.KEYWORD, "STRING_LIST": AttributeType.KEYWORD, "ENUM": AttributeType.ENUM,
    "ENUM_LIST": AttributeType.ENUM, "BOOL": AttributeType.BOOL, "INT": AttributeType.NUMBER,
    "FLOAT": AttributeType.NUMBER, "DATE": AttributeType.DATE, "DATETIME": AttributeType.DATE,
    "DURATION": AttributeType.NUMBER,
}


class SchemaBusy(Exception):
    """Another request is changing this source's attributes; this one may be sent again."""


class SchemaUnreadable(Exception):
    """The stores do not hold what a version needs: nothing may be checked against it, or assumed."""


class Unchangeable(ValueError):
    """A declared set that can never be taken: it changes what is kept for good, or passes a limit."""

    def __init__(self, index: int | None, field: str, message: str) -> None:
        super().__init__(message)
        self.message = message
        self.field = field if index is None else f"properties.{index}.{field}"


class BadValue(ValueError):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.message = message
        self.field = field


def key_of(connector_id: str, name: str) -> str:
    return keys.make_key(connector_id, name)


def _definition(
    connector_id: str, name: str, type_: str, label: str, *, filterable: bool, facetable: bool,
    retrievable: bool = True, description: str = "", aliases: Sequence[str] = (), unit: str = "",
    options: Sequence[tuple[str, str]] = (),
) -> AttributeDefinition:
    return AttributeDefinition(
        key_of(connector_id, name), label, _CATALOG_TYPE[type_], Connectors.CUSTOM_SOURCE.value, connector_id,
        description=description, aliases=tuple(aliases),
        cardinality=Cardinality.MANY if type_ in _LISTS else Cardinality.ONE,
        enum_values=tuple(options), unit="ms" if type_ == "DURATION" else unit,
        semantic_label=type_ if type_ in _TIME_TYPES else "",
        capabilities=Capabilities(filterable=filterable, facetable=facetable, retrievable=retrievable),
    )


def _declared(connector_id: str, prop: contract.SchemaProperty) -> AttributeDefinition:
    return _definition(
        connector_id, prop.name, prop.type, prop.displayLabel, filterable=prop.filterable or prop.facetable,
        facetable=prop.facetable, retrievable=prop.retrievable, description=prop.description or "",
        aliases=prop.aliases, unit=prop.unit or "",
        options=[(option.value, option.label or option.value) for option in prop.enumValues],
    )


def _inner(name: str) -> str:
    """The name in the registry, which refuses the names the search index uses for itself: a source may use those."""
    return "p" + hashlib.sha256(name.encode()).hexdigest()[:48]


def _registered(prop: contract.SchemaProperty) -> PropertyDefinition:
    """What makes a version: the name, the type and an ENUM's values. Labels, descriptions and flags may change
    without one, so only the catalog holds them."""
    kind = _REGISTRY_TYPE[prop.type]
    return PropertyDefinition(
        name=_inner(prop.name), type=kind, display_label=_inner(prop.name),
        enum_values=tuple(sorted(o.value for o in prop.enumValues)) if kind is PropertyType.ENUM else (),
    )


def _named(definition: AttributeDefinition) -> str:
    return keys.parse_key(definition.key).parts[0]


def _type_of(registered: PropertyType, definition: AttributeDefinition) -> str:
    """The type the source declared."""
    if definition.semantic_label:
        return definition.semantic_label
    if registered is PropertyType.ENUM and definition.cardinality is Cardinality.MANY:
        return "ENUM_LIST"
    return registered.value


# ---- standard fields --------------------------------------------------------

_ENUM_FIELDS = {
    name: tuple((value, value.replace("_", " ").capitalize()) for value in values)
    for name, values in (
        ("state", ("not_started", "in_progress", "open", "done", "cancelled")),
        ("priority", ("lowest", "low", "medium", "high", "highest", "critical", "blocker")),
        ("health", ("on_track", "some_risk", "at_risk", "high_risk", "off_track")),
        ("outcome", ("won", "lost", "open")),
    )
}
#: (name, type, label, facetable); ``kind`` is the item's own, the rest are the keys of ``fields``.
_STANDARD = (
    ("kind", "STRING", "Kind", True), ("status", "STRING", "Status", True), ("state", "ENUM", "State", True),
    ("priority", "ENUM", "Priority", True), ("itemType", "STRING", "Item type", True),
    ("labels", "STRING_LIST", "Labels", True), ("components", "STRING_LIST", "Components", True),
    ("releases", "STRING_LIST", "Releases", True), ("iterations", "STRING_LIST", "Iterations", True),
    ("milestone", "STRING", "Milestone", False), ("organization", "STRING", "Organization", False),
    ("path", "STRING", "Path", False), ("points", "FLOAT", "Points", False),
    ("progress", "FLOAT", "Progress", False), ("health", "ENUM", "Health", True),
    ("amount", "FLOAT", "Amount", False), ("outcome", "ENUM", "Outcome", True),
    ("startAt", "DATETIME", "Start", False), ("dueAt", "DATETIME", "Due", False),
    ("resolvedAt", "DATETIME", "Resolved", False), ("closeAt", "DATETIME", "Close", False),
)
_STANDARD_TIMES = tuple(name for name, type_, _, _ in _STANDARD if type_ == "DATETIME")


def standard_definitions(connector_id: str) -> list[AttributeDefinition]:
    return [
        _definition(connector_id, name, type_, label, filterable=True, facetable=facetable,
                    options=_ENUM_FIELDS.get(name, ()))
        for name, type_, label, facetable in _STANDARD
    ]


# ---- declaring --------------------------------------------------------------

class Schemas:
    """The attributes of one organization's sources."""

    def __init__(self, config: ConfigurationService) -> None:
        self._config = config
        self._registry = MetadataSchemaRegistry(config)
        self._catalog = GenerationalCatalogStore(config)
        self._coverage = CoverageStore(config)

    async def declare(self, org_id: str, connector_id: str, properties: Sequence[contract.SchemaProperty]) -> dict:
        """The version that holds ``properties``. ``Unchangeable``, ``SchemaRuleError`` and ``SchemaBusy`` refuse."""
        registered = [_registered(prop) for prop in properties]
        async with self._locked(org_id, connector_id):
            versions = await self._registry.versions(org_id, connector_id)
            try:
                stored, lost = await self._catalog.load_scope(org_id, connector_id), False
            except CatalogPagesMissing:
                stored, lost = (), True
            definitions = {d.key: d for d in stored}
            # Only a name some version holds binds.
            held = {p.name: p.type for schema in versions for p in schema.properties}
            # What a cut-off request left of a name no version holds is dropped, so nothing of it binds this one.
            standard = {d.key for d in standard_definitions(connector_id)}
            definitions = {k: d for k, d in definitions.items() if k in standard or _inner(_named(d)) in held}
            names = {_named(d): d for d in definitions.values()}
            used = {name.casefold(): name for name in names if _inner(name) in held}
            for index, prop in enumerate(properties):
                if used.get(prop.name.casefold(), prop.name) != prop.name:
                    raise Unchangeable(index, "name", "differs only in case from an attribute declared before")
                if (type_ := held.get(_inner(prop.name))) is None:
                    continue
                before = names.get(prop.name)
                if before is None and type_ is _REGISTRY_TYPE[prop.type]:
                    continue
                if before is None or _type_of(type_, before) != prop.type:
                    raise Unchangeable(index, "type", "was declared with another type, and a type cannot change")
                if before.unit != _declared(connector_id, prop).unit:
                    raise Unchangeable(index, "unit", "was declared with another unit, and a unit cannot change")
            check_new_schema(versions, registered)
            if len(versions) >= record_schemas.MAX_SCHEMA_VERSIONS and not any(
                sorted(v.properties, key=lambda p: p.name) == sorted(registered, key=lambda p: p.name) for v in versions
            ):
                raise Unchangeable(None, "properties", "The source has as many schema versions as it may. Declare a "
                                                       "set that was declared before.")
            definitions = _merged(connector_id, definitions, properties)
            try:
                await self._save(org_id, connector_id, definitions, expected=stored, rebuild=lost)
                schema = await self._registry.register(org_id, connector_id, registered, after=len(versions))
            except (CatalogWriteConflict, SchemaConflict):
                raise SchemaBusy from None
        version = int(schema.schema_id.rsplit(":", 1)[1])
        out = await self._answer(org_id, connector_id, version, schema.properties)
        out["created"] = version > len(versions)
        out["warnings"] = _warnings(properties)
        return out

    async def get(self, org_id: str, connector_id: str, version: int | None = None) -> dict | None:
        """``schemaVersion`` 0 when nothing is declared; None when ``version`` is not one of this source."""
        schema = await self._registry.get(org_id, connector_id, version)
        if schema is None:
            return None if version is not None else {"schemaVersion": 0, "properties": []}
        return await self._answer(org_id, connector_id, int(schema.schema_id.rsplit(":", 1)[1]), schema.properties)

    async def fields(self, org_id: str, connector_id: str, version: int) -> dict[str, tuple[str, frozenset[str]]] | None:
        """For checking values: name to (declared type, allowed values) of ``version``; None when there is none."""
        schema = await self._registry.get(org_id, connector_id, version)
        if schema is None:
            return None
        definitions = await self._definitions(org_id, connector_id, schema.properties)
        return {
            _named(d): (_type_of(p.type, d), frozenset(p.enum_values))
            for p, d in zip(schema.properties, definitions, strict=True)
        }

    async def ensure_standard(self, org_id: str, connector_id: str) -> None:
        """Filters on ``fields`` and ``kind`` need their definitions, also of a source that declared nothing."""
        wanted = standard_definitions(connector_id)
        if {d.key for d in wanted} <= (await self._coverage.load(org_id, connector_id)).keys():
            return
        async with self._locked(org_id, connector_id):
            stored = await self._catalog.load_scope(org_id, connector_id)
            definitions = {d.key: d for d in stored} | {d.key: d for d in wanted}
            try:
                await self._save(org_id, connector_id, definitions, expected=stored)
            except CatalogWriteConflict:
                raise SchemaBusy from None

    async def forget(self, org_id: str, connector_id: str) -> bool:
        """Remove what a removed source declared; False when part of it could not be removed."""
        await self._catalog.save_scope(org_id, connector_id, [], rebuild=True)
        await self._coverage.update(org_id, connector_id, lambda _: {})
        return await delete_connector_schemas(self._config, connector_id)

    async def _save(
        self, org_id: str, connector_id: str, definitions: Mapping[str, AttributeDefinition], *,
        expected: Sequence[AttributeDefinition], rebuild: bool = False,
    ) -> None:
        await self._catalog.save_scope(org_id, connector_id, list(definitions.values()), expected=expected,
                                       rebuild=rebuild)
        # Values are written with the item itself, so every key is complete. Without this a search takes each
        # value as unknown. Last: its presence says the definitions are stored.
        indexed = dict.fromkeys(definitions, INDEXED)
        await self._coverage.update(org_id, connector_id, lambda held: held | indexed)

    async def _definitions(
        self, org_id: str, connector_id: str, properties: Sequence[PropertyDefinition],
    ) -> list[AttributeDefinition]:
        held = {_inner(_named(d)): d for d in await self._catalog.load_scope(org_id, connector_id)}
        try:
            return [held[p.name] for p in properties]
        except KeyError:
            raise SchemaUnreadable("a declared field has no definition") from None

    async def _answer(
        self, org_id: str, connector_id: str, version: int, properties: Sequence[PropertyDefinition],
    ) -> dict:
        out = []
        for prop, d in zip(properties, await self._definitions(org_id, connector_id, properties), strict=True):
            can = d.effective_capabilities
            one: dict[str, Any] = {
                "name": _named(d), "type": _type_of(prop.type, d), "displayLabel": d.label,
                "filterable": can.filterable, "facetable": can.facetable, "searchable": False,
                "retrievable": can.retrievable,
                "enumValues": [{"value": value, "label": label} for value, label in d.enum_values
                               if value in prop.enum_values],
            }
            if d.description:
                one["description"] = d.description
            if d.aliases:
                one["aliases"] = list(d.aliases)
            if d.unit and one["type"] in ("INT", "FLOAT"):
                one["unit"] = d.unit
            out.append(one)
        return {"schemaVersion": version, "properties": out}

    @asynccontextmanager
    async def _locked(self, org_id: str, connector_id: str) -> AsyncIterator[None]:
        """One writer of a source's definitions at a time: each saves the whole set it read."""
        key = f"{LOCK_DIRECTORY}{org_id}/{connector_id}"
        token = secrets.token_hex(8)
        if not await self._config.create_config_if_absent(key, token, ttl_seconds=_LOCK_SECONDS, keep_in_cache=False):
            raise SchemaBusy
        try:
            yield
        finally:
            # Only this request's lock: one that outlived its time may belong to another by now.
            held = await self._config.read_config_for_update(key)
            if held.value == token:
                await self._config.delete_config_if_unchanged(key, held)


def _merged(
    connector_id: str, held: Mapping[str, AttributeDefinition], properties: Sequence[contract.SchemaProperty],
) -> dict[str, AttributeDefinition]:
    """``held`` with ``properties`` over it. A name, and an option of one, stays for good, so both are limited."""
    standard = {d.key: d for d in standard_definitions(connector_id)}
    merged = dict(held) | standard
    names = len(merged.keys() - standard.keys())
    for index, prop in enumerate(properties):
        new = _declared(connector_id, prop)
        if before := held.get(new.key):
            now = {value for value, _ in new.enum_values}
            # An item may still hold a removed option: its version takes it, and a search names it.
            new = replace(new, enum_values=new.enum_values + tuple(o for o in before.enum_values if o[0] not in now))
            if len(new.enum_values) > max(_MAX_OPTIONS, len(before.enum_values)):
                raise Unchangeable(index, "enumValues",
                                   f"A field takes at most {_MAX_OPTIONS} values over time, removed ones included.")
        else:
            names += 1
            if names > _MAX_NAMES:
                raise Unchangeable(index, "name",
                                   f"A source takes at most {_MAX_NAMES} field names over time, removed ones included.")
        merged[new.key] = new
    return merged


def _warnings(properties: Sequence[contract.SchemaProperty]) -> list[dict[str, str]]:
    out = []
    for index, prop in enumerate(properties):
        if (prop.filterable or prop.facetable) and not prop.description:
            out.append({"field": f"properties.{index}.description",
                        "message": "A description says what the attribute is for. It is stored with the attribute."})
        if prop.type in contract.ENUM_TYPES and len(prop.enumValues) == 1:
            out.append({"field": f"properties.{index}.enumValues", "message": "A list with one value tells no two items apart."})
    return out


# ---- an item's values -------------------------------------------------------

def _text(field: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BadValue(field, "Takes a text that is not empty; send null for no value.")
    if len(value.strip().encode("utf-8", "surrogatepass")) > MAX_STRING_BYTES:
        raise BadValue(field, f"A text is at most {MAX_STRING_BYTES} bytes.")
    return value.strip()


def _value(field: str, type_: str, allowed: frozenset[str], value: object) -> object:
    """``value`` as it is stored; ``BadValue`` when it is not one of ``type_``. Nothing is converted silently."""
    if type_ in _LISTS:
        if not isinstance(value, list) or len(value) > _MAX_LIST:
            raise BadValue(field, f"Takes a list of at most {_MAX_LIST} values.")
        items = [_value(field, type_.removesuffix("_LIST"), allowed, item) for item in value]
        if type_ == "ENUM_LIST" and len(set(items)) != len(items):
            raise BadValue(field, "A value is repeated.")
        return items
    if type_ == "STRING":
        return _text(field, value)
    if type_ == "ENUM":
        if not isinstance(value, str) or value not in allowed:
            raise BadValue(field, "Is not one of the declared values.")
        return value
    if type_ == "BOOL":
        if not isinstance(value, bool):
            raise BadValue(field, "Takes true or false.")
        return value
    if type_ in ("INT", "FLOAT"):
        number = isinstance(value, int if type_ == "INT" else (int, float)) and not isinstance(value, bool)
        if not number or not math.isfinite(value) or (type_ == "INT" and abs(value) > _MAX_INT):
            raise BadValue(field, "Takes a whole number." if type_ == "INT" else "Takes a number.")
        return value
    converted = to_ms(type_, value)
    if converted is None:
        raise BadValue(field, {
            "DATE": "Takes a day such as 2026-12-25.",
            "DATETIME": "Takes a time with an offset, such as 2026-12-25T10:00:00Z, or epoch milliseconds.",
            "DURATION": "Takes a length of time such as P2W or PT1H30M, or whole milliseconds.",
        }[type_])
    return converted


def normalise_values(fields: Mapping[str, tuple[str, frozenset[str]]], values: Mapping[str, object]) -> tuple[dict, dict]:
    """(values as stored, the texts of dates and times as sent). ``BadValue`` names the first that does not fit."""
    stored: dict[str, object] = {}
    sent: dict[str, str] = {}
    for name, value in values.items():
        field = f"attributes.values.{name}"
        if name not in fields:
            raise BadValue(field, "Is not a declared attribute of this version.")
        if value is None:
            continue
        type_, allowed = fields[name]
        stored[name] = _value(field, type_, allowed, value)
        if type_ in _TIME_TYPES and isinstance(value, str):
            sent[name] = value
    return stored, sent


def normalise_standard(fields: Mapping[str, object]) -> dict:
    """``fields`` with its times as numbers, and what was sent under ``sent``."""
    out = dict(fields)
    sent = {name: out[name] for name in _STANDARD_TIMES if isinstance(out.get(name), str)}
    if sent:
        out |= {name: to_ms("DATETIME", text) for name, text in sent.items()}
        out["sent"] = sent
    return out


def as_sent(stored: Mapping[str, object], sent: Mapping[str, object] | None) -> dict:
    return {**stored, **(sent or {})}


def with_values(content: object, values: dict, sent: dict) -> object:
    """``content`` (a ``model.Content``) with its attribute values replaced by the checked ones."""
    attributes = {**content.attributes, "values": values, **({"sent": sent} if sent else {})}
    return replace(content, attributes=attributes)


def source_attributes(
    connector_id: str, kind: str | None, attributes: Mapping | None, fields: Mapping | None,
) -> dict[str, object]:
    """What filters read, from an item's stored details: the standard fields, ``kind``, and its own values."""
    flat: dict[str, object] = {"kind": kind or "item"}
    flat |= {name: value for name, value in (fields or {}).items() if name != "sent"}
    flat |= (attributes or {}).get("values") or {}
    # A missing key is "no value": null and an empty list are never written.
    return {key_of(connector_id, name): value for name, value in flat.items() if value is not None and value != []}
