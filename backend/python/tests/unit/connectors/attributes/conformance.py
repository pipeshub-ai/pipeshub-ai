"""The conformance suite every connector attribute adapter passes (``app.connectors.core.attributes``).

A case is an adapter plus a small world of its source: the definitions answer, the list call's records, and the
facts a test author reads off the source (which fields are attributes, which the source hides from whom). Each check
raises ``AssertionError`` naming what the adapter got wrong. ``cases.py`` registers one case per adapter; a guard
test fails when an adapter in ``app/`` has none.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import logging
import random
import socket
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from unittest import mock

from app.connectors.core.attributes.kit import (
    AttributeKit,
    DefinitionsPass,
    DefinitionsUnreadable,
    read_definitions,
    source_field_ref,
    spec_ref,
)
from app.modules.attributes import keys
from app.modules.attributes.catalog_store import (
    CatalogRolledBack,
    GenerationalCatalogStore,
)
from app.modules.attributes.claims import (
    Unreadable,
    encode_map,
    is_unreadable,
    unreadable,
)
from app.modules.attributes.coverage import (
    BUILDING,
    INDEXED,
    NOT_FETCHED,
    CoverageStore,
    chunk_of,
    plan,
)
from app.modules.attributes.definition import (
    ANY_SOURCE,
    ORG_SCOPE,
    AttributeDefinition,
    AttributeType,
    Cardinality,
    ClaimMethod,
    InvalidAttribute,
    Visibility,
)
from app.modules.attributes.values_pass import key_is_unknown, merge_chunk
from app.modules.record_index.catalog import AttributeCatalog, definitions_to_rows
from app.modules.record_index.document import BuildNotes, build_document
from app.modules.record_index.projection import project_record
from app.modules.retrieval.attribute_key_scope import (
    GROUP_ROW_KEY,
    KEY_RECORD_TYPES,
    KEYS_SCOPED_BY_GROUP,
    KEYS_SCOPED_BY_OBJECT,
    KEYS_SCOPED_BY_PARENT,
    KEYS_SCOPED_BY_REPOSITORY,
    PARENT_ROW_KEY,
    in_key_scope,
)
from app.modules.retrieval.record_query import attributes as record_query_attributes
from app.modules.retrieval.record_query.evaluate import (
    evaluate,
    may_be_in_another_group,
)
from app.modules.retrieval.record_query.model import FieldCondition, RecordQuery
from tests.support.catalog_seal_cases import v1_build
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from app.connectors.core.attributes.source import AttributeSource

World = tuple[list[dict[str, Any]], list[dict[str, Any]]]


@dataclass(frozen=True)
class ConformanceCase:
    """``twin(world, field_ids)`` returns the world with those fields' labels, options and values changed and some of
    their values removed; ``renamed(definitions)`` the definitions with every field's label changed."""

    name: str
    source: AttributeSource
    definitions: list[dict[str, Any]]
    records: list[dict[str, Any]]
    attribute_ids: frozenset[str]
    renamed: Callable[[list[dict[str, Any]]], list[dict[str, Any]]]
    twin: Callable[[World, frozenset[str]], World]
    #: audience -> source field ids the source does not show it (a field whose audience is unknown is in every set).
    hidden: Mapping[str, frozenset[str]] = field(default_factory=dict)
    connector_id: str = "conn-adapter-1"
    connector_name: str = "TEST"
    #: The source can hide every field from any reader (Salesforce field-level security), so no field is open: the
    #: twin's control then compares the world with every field opened instead of with an open field changed.
    every_field_restricted: bool = False

    @property
    def kit(self) -> AttributeKit:
        return AttributeKit(self.source, self.connector_id, self.connector_name)

    @property
    def world(self) -> World:
        return self.definitions, self.records

    def hidden_ids(self) -> frozenset[str]:
        return frozenset().union(*self.hidden.values()) if self.hidden else frozenset()


def _rows(found: DefinitionsPass) -> str:
    return json.dumps(definitions_to_rows(found.definitions), sort_keys=True)


# ---------------------------------------------------------------- definitions

def check_complete_definitions(case: ConformanceCase) -> None:
    kit = case.kit
    found = kit.definitions(case.definitions)
    ids = {source_field_ref(case.source, d) for d in found.definitions}
    assert ids == set(case.attribute_ids), (
        f"definitions are not the world's attributes: missing {sorted(case.attribute_ids - ids)}, "
        f"extra {sorted(ids - case.attribute_ids)}")
    assert found.left_out == 0 and found.refused == 0, "a field was left out with no bound reached"
    again = kit.definitions(case.definitions)
    assert _rows(again) == _rows(found), "a second pass over the same answer gives other definitions"

    paged = read_definitions([[item] for item in case.definitions])
    assert _rows(kit.definitions(paged)) == _rows(found), "one page per field gives other definitions"
    shuffled = list(case.definitions)
    random.Random(7).shuffle(shuffled)
    assert _rows(kit.definitions(list(reversed(case.definitions)))) == _rows(found), "the answer's order decides"
    assert _rows(kit.definitions(shuffled)) == _rows(found), "the answer's order decides the definitions"

    bound = max(1, len(ids) // 2)
    capped = kit.definitions(case.definitions, max_definitions=bound)
    assert len(capped.definitions) == bound and len(capped.definitions) + capped.left_out == len(ids), (
        "past the bound a field is dropped without being counted")

    for bad in ([*case.definitions, None], {"fields": case.definitions}, "fields"):
        try:
            read_definitions([case.definitions, bad])
        except DefinitionsUnreadable:
            continue
        raise AssertionError("a malformed page of the definitions answer was read as a partial catalog")


def check_rename_keeps_key(case: ConformanceCase) -> None:
    before = case.kit.definitions(case.definitions)
    after = case.kit.definitions(case.renamed(case.definitions))
    assert [d.key for d in before.definitions] == [d.key for d in after.definitions], "a rename changed a key"
    assert [d.label for d in before.definitions] != [d.label for d in after.definitions], (
        "the case's rename changed no label")


def check_coverage_for_every_key(case: ConformanceCase) -> None:
    kit = case.kit
    found = kit.definitions(case.definitions)
    chunks = chunk_of(found.definitions)
    first = {k for k, c in chunks.items() if c == 1}
    assert {d.key for d in found.fetched.values()} == first, "the list call does not ask for exactly values chunk 1"
    states = plan(found.definitions, set())
    assert set(states) == {d.key for d in found.definitions}, "a defined key has no coverage state"
    assert set(states.values()) <= {BUILDING, NOT_FETCHED}, "a key reads indexed before any pass"
    done = plan(found.definitions, {1})
    assert all(done[k] == INDEXED for k in first), "chunk 1's keys are not indexed after its pass"
    assert all(done[d.key] in (BUILDING, NOT_FETCHED) for d in found.definitions if d.key not in first), (
        "a key outside the fetched window reads indexed")


# ---------------------------------------------------------------- values

@contextmanager
def _no_network() -> Iterator[None]:
    def refuse(*_: object, **__: object) -> None:
        raise AssertionError("the value mapper made a network call; values come from the list call already made")

    saved = socket.socket.connect, socket.create_connection, socket.getaddrinfo
    socket.socket.connect, socket.create_connection, socket.getaddrinfo = refuse, refuse, refuse  # type: ignore[assignment]
    try:
        yield
    finally:
        socket.socket.connect, socket.create_connection, socket.getaddrinfo = saved  # type: ignore[assignment]


def _all_values(case: ConformanceCase, world: World | None = None) -> tuple[DefinitionsPass, list[dict[str, Any]]]:
    definitions, records = world or case.world
    found = case.kit.definitions(definitions)
    with _no_network():
        values = [case.kit.values(r, found.fetched) for r in records]
    return found, values


def check_values_from_list_call(case: ConformanceCase) -> None:
    for name in ("field_spec", "plain_value", "record_fields", "field_order"):
        method = getattr(case.source, name)
        assert not inspect.iscoroutinefunction(method) and not inspect.isasyncgenfunction(method), (
            f"{name} is async: values must come from the payload the list call already returned")
    found, values = _all_values(case)
    fetched = {d.key for d in found.fetched.values()}
    for record_values in values:
        assert not inspect.isawaitable(record_values)
        assert set(record_values) <= fetched, "a value of a field the list call did not ask for"
        for key, value in record_values.items():
            assert value not in (None, "", []), f"{key}: an empty value is stored instead of left out"
            if isinstance(value, list):
                assert all(v not in (None, "") for v in value), f"{key}: an empty item is stored"
    assert any(values), "the case's records hold no value, so nothing was checked"


def check_values_readable_as_declared(case: ConformanceCase) -> None:
    found, values = _all_values(case)
    catalog = AttributeCatalog(org_id="org")
    catalog.add(dataclasses.replace(d, visibility=Visibility.RECORD, row_only=False) for d in found.definitions)
    for i, all_values in enumerate(values):
        # A value stored as unreadable is no value of any type; ``unreadable_never_reads_empty`` checks it.
        record_values = {k: v for k, v in all_values.items() if not is_unreadable(v)}
        notes = BuildNotes()
        build_document({"_key": f"r{i}"}, org_id="org", record_version=1, access={}, catalog=catalog,
                       source_attributes=record_values, notes=notes)
        # The builder skips a list that is not one of the declared type whole, counting it only as not whole.
        assert notes.unreadable_values == 0 and notes.unknown_attributes == 0 and notes.values_not_whole == 0, (
            f"record {i}: a value is not readable as its declared type")
        for key, value in record_values.items():
            if catalog.get(key).cardinality is Cardinality.MANY:
                assert isinstance(value, list), f"{key}: a many-valued field holds one value"


# ---------------------------------------------------------------- a value that cannot be read whole

class _Refusing:
    """``source`` with one field's value refused on every record (``record_fields``) or one item of every list refused
    (``plain_value``), as a source refuses a cut list, a group or a failed read."""

    def __init__(self, source: AttributeSource, *, field_ref: str | None = None, item: object = None) -> None:
        self._source, self._field_ref, self._item = source, field_ref, item

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._source, name)

    def record_fields(self, record: Mapping[str, Any]) -> Mapping[str, Any]:
        fields = dict(self._source.record_fields(record))
        if self._field_ref is not None and fields.get(self._field_ref) not in (None, "", []):
            fields[self._field_ref] = Unreadable.CUT
        if self._item is not None:
            fields = {k: [*v, self._item] if isinstance(v, list) and v else v for k, v in fields.items()}
        return fields

    def plain_value(self, raw: Any) -> Any:  # noqa: ANN401
        if self._item is not None and raw is self._item:
            return Unreadable.GROUP
        return self._source.plain_value(raw)


_ITEM = object()


def marker_reads_unknown(definition: AttributeDefinition, connector_id: str) -> None:
    """A record holding the unreadable marker for ``definition``'s key is unknown for every reader: ``resolve_row``,
    ``in`` or a range, ``missing`` either way, group by and the index projection. Never a match, a miss or empty."""
    key = definition.key
    claims = {key: unreadable(Unreadable.CUT)}
    row = {**holder_row(definition, connector_id), "sourceAttributes": encode_map(claims)}
    binding = record_query_attributes.AttributeBinding({key: definition}, frozenset({key}))
    resolved = record_query_attributes.resolve_row(dict(row), binding)
    assert key in resolved[record_query_attributes.UNKNOWN], f"{key}: the unreadable marker does not read as unknown"
    assert key not in resolved[record_query_attributes.ABSENT], f"{key}: the unreadable marker reads as empty"
    assert key not in resolved[record_query_attributes.VALUES], f"{key}: the unreadable marker reads as a value"
    asked: list[dict[str, Any]] = [{"field": key, "missing": True}, {"field": key, "missing": False}]
    if definition.type in (AttributeType.NUMBER, AttributeType.DATE):
        asked.append({"field": key, "from": "2000-01-01" if definition.type is AttributeType.DATE else 0})
    else:
        asked.append({"field": key, "in": ["cut", "x"]})
    for cond in asked:
        verdict = evaluate(FieldCondition.model_validate(cond), resolved)
        assert verdict.value is None and key in verdict.unknown_fields, (
            f"{key}: the unreadable marker decided {cond} as {verdict.value}")
    grouped = RecordQuery.model_validate({"group_by": {"field": key}})
    assert may_be_in_another_group(grouped, resolved), f"{key}: group by puts the unreadable marker in a group"
    node = {**row, "sourceAttributes": encode_map(claims)}
    projected = project_record(node, {"recordType": "TICKET"}, org_id="org", connector_id=connector_id, proj_epoch=1,
                               definitions={key: definition})
    part = projected.document.attributes
    assert key in part["attr_unknown"] and key not in part["attr_present"], f"{key}: the index reads the marker as known"
    assert projected.rv is not None and key in projected.rv.values["rv_unknown"], f"{key}: rv reads the marker as known"


def check_unreadable_never_reads_empty(case: ConformanceCase) -> None:
    """A value the source holds only in part is stored as the unreadable marker, never as the part, and reads as
    unknown everywhere."""
    found, values = _all_values(case)
    checked_list = False
    for ref, definition in found.fetched.items():
        marker_reads_unknown(definition, case.connector_id)
        refused = dataclasses.replace(case, source=_Refusing(case.source, field_ref=ref))
        for record, plain in zip(case.records, values, strict=True):
            after = refused.kit.values(record, found.fetched)
            if definition.key in plain:
                assert definition.key in after, f"{definition.key}: a refused value was left out, so it reads as empty"
            if definition.key in after:
                assert is_unreadable(after[definition.key]), f"{definition.key}: a refused value was stored"
    with_item = dataclasses.replace(case, source=_Refusing(case.source, item=_ITEM))
    for record, plain in zip(case.records, values, strict=True):
        refused = with_item.kit.values(record, found.fetched)
        for key, value in plain.items():
            if isinstance(value, list):
                checked_list = True
                assert is_unreadable(refused.get(key)), f"{key}: a list with an unreadable item was stored in part"
    many = any(d.cardinality is Cardinality.MANY for d in found.fetched.values())
    assert checked_list or not many, "the case's records hold no list, so the item refusal was not checked"


# ---------------------------------------------------------------- permissions and field visibility

def check_fails_closed(case: ConformanceCase) -> None:
    found = case.kit.definitions(case.definitions)
    hidden = case.hidden_ids()
    for d in found.definitions:
        fid = source_field_ref(case.source, d)
        if fid in hidden:
            assert d.fails_closed, f"{fid} is hidden from some readers of its record yet open to all of them"
    if case.every_field_restricted:
        assert all(d.fails_closed for d in found.definitions), "a field of a source that hides any field is open"
        return
    assert any(not d.fails_closed for d in found.definitions), "the case has no open field, so nothing was compared"


def reader_view(case: ConformanceCase, world: World, labels: set[str]) -> str:
    """What any reader gets on this base: the catalog's visible definitions, a catalog search for each label, and
    each record's index document."""
    found, values = _all_values(case, world)
    catalog = AttributeCatalog(org_id="org")
    catalog.add(found.definitions)
    readable = [case.connector_id]
    view = {
        "visible": definitions_to_rows(catalog.visible(readable)),
        "search": {label: [(m.definition.key, m.definition.label, round(m.score, 6))
                           for m in catalog.search(label, readable)] for label in sorted(labels)},
        "closest": {label: [m.definition.key for m in catalog.closest(label, readable)] for label in sorted(labels)},
        "documents": [dataclasses.asdict(build_document(
            {"_key": f"r{i}"}, org_id="org", record_version=1, access={}, catalog=catalog,
            source_attributes=record_values)) for i, record_values in enumerate(values)],
    }
    return json.dumps(view, sort_keys=True, default=str)


def _labels(case: ConformanceCase, *worlds: World) -> set[str]:
    out: set[str] = set()
    for definitions, _ in worlds:
        for raw in definitions:
            spec = case.source.field_spec(raw)
            if spec is not None:
                out.add(spec.label)
                out.update(spec.aliases)
    return out


class _Opened:
    """``source`` with every field shown to every reader of its record: the control a fully restricted case compares
    against."""

    def __init__(self, source: AttributeSource) -> None:
        self._source = source

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._source, name)

    def field_spec(self, raw: Mapping[str, Any]) -> Any:  # noqa: ANN401
        spec = self._source.field_spec(raw)
        return None if spec is None else dataclasses.replace(spec, audiences=self._source.record_audiences)


def check_hidden_twin(case: ConformanceCase) -> None:
    for audience in sorted(case.source.record_audiences):
        ids = case.hidden.get(audience, frozenset())
        if not ids:
            continue
        twin = case.twin(case.world, ids)
        labels = _labels(case, case.world, twin)
        assert reader_view(case, case.world, labels) == reader_view(case, twin, labels), (
            f"audience {audience}: a field hidden from it changes what a reader sees")
    if case.every_field_restricted:
        opened = dataclasses.replace(case, source=_Opened(case.source))
        control = case.twin(case.world, case.attribute_ids)
        labels = _labels(case, case.world, control)
        assert reader_view(opened, case.world, labels) != reader_view(opened, control, labels), (
            "the reader view does not change when an opened field changes, so the twin compared nothing")
        return
    found = case.kit.definitions(case.definitions)
    open_ids = frozenset(source_field_ref(case.source, d) for d in found.definitions if not d.fails_closed) - case.hidden_ids()
    control = case.twin(case.world, open_ids)
    labels = _labels(case, case.world, control)
    assert reader_view(case, case.world, labels) != reader_view(case, control, labels), (
        "the reader view does not change when an open field changes, so the twin compared nothing")


# ---------------------------------------------------------------- source-scoped keys only

def check_source_scoped_only(case: ConformanceCase) -> None:
    found, values = _all_values(case)
    specs = {spec_ref(case.source, s): s for raw in case.definitions if (s := case.source.field_spec(raw)) is not None}
    for d in found.definitions:
        parsed = keys.parse_key(d.key)
        assert parsed.scope == case.connector_id, f"{d.key} is not scoped to the connector"
        spec = specs[source_field_ref(case.source, d)]
        parts = (spec.kind, spec.field_id) if spec.kind else (spec.field_id,)
        assert d.key == keys.make_key(case.connector_id, *parts), f"{d.key} is not the source field's key"
        assert d.origin == "connector" and d.claim_methods == (ClaimMethod.CONNECTOR,), f"{d.key}: not a connector fact"
    defined = {d.key for d in found.definitions}
    assert all(set(v) <= defined for v in values), "a value under a key with no definition"
    for scope in (ANY_SOURCE, ORG_SCOPE):
        try:
            AttributeKit(case.source, scope, case.connector_name)
        except InvalidAttribute:
            continue
        raise AssertionError(f"an adapter could write under scope {scope!r}")


def check_mappings_inactive(case: ConformanceCase) -> None:
    mappings = type(case.source).proposed_mappings
    world_ids = {str(m.field_id) for m in mappings}
    assert world_ids <= set(case.attribute_ids), "a proposed mapping names a field the source does not have"
    base_rows, base_values = _all_values(case)
    for table in ((), tuple(dataclasses.replace(m, shared_name=f"{m.shared_name}_other") for m in mappings)):
        case.source.proposed_mappings = table  # type: ignore[misc]
        try:
            rows, values = _all_values(case)
        finally:
            del case.source.proposed_mappings
        assert _rows(rows) == _rows(base_rows) and values == base_values, (
            "a proposed mapping changed what the adapter stores: mappings stay inactive until the ontology is signed")


# ---------------------------------------------------------------- a v1-only build's write after the adapter's save

def check_heals_after_a_v1_write(case: ConformanceCase) -> None:
    """The oldest v1-only build saves the scope after the adapter did: the catalog reads as rolled back (never as the
    stale definitions), and the adapter's next definitions pass heals it."""
    config, org = InMemoryConfigService(), "org-conformance"

    async def run() -> None:
        first = await case.kit.register(config, org, case.definitions)  # type: ignore[arg-type]
        assert await case.kit.record_coverage(config, org, first.definitions, first.fetched.values(), complete=True,
                                              log=logging.getLogger(__name__))
        indexed = {k for k, v in (await CoverageStore(config).load(org, case.connector_id)).items()  # type: ignore[arg-type]
                   if v == INDEXED}
        assert indexed, "a complete pass made no key indexed"
        await v1_build(config).save_scope(org, case.connector_id, [])
        try:
            await GenerationalCatalogStore(config).load(org)  # type: ignore[arg-type]
        except CatalogRolledBack:
            pass
        else:
            raise AssertionError("a v1 write after the adapter's save was read as the stale catalog")
        found = await case.kit.register(config, org, case.definitions)  # type: ignore[arg-type]
        loaded = await GenerationalCatalogStore(config).load(org)  # type: ignore[arg-type]
        assert sorted(d.key for d in loaded) == sorted(d.key for d in found.definitions), (
            "the adapter's next definitions pass did not heal the catalog")
        # The heal gives every key a new type generation, so every record's values read unknown: none stays indexed.
        coverage = await CoverageStore(config).load(org, case.connector_id)  # type: ignore[arg-type]
        assert {k: coverage.get(k) for k in indexed} == dict.fromkeys(indexed, BUILDING), (
            "a key kept indexed after the heal made its records' values unknown")

    asyncio.run(run())


# ---------------------------------------------------------------- a field the source retypes

class _Retyped:
    """The adapter, with the cardinality of one field flipped: the source changed the field's type in place."""

    def __init__(self, source: AttributeSource, ref: str) -> None:
        self._source, self._ref = source, ref

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._source, name)

    def field_spec(self, raw: Mapping[str, Any]) -> Any:  # noqa: ANN401
        spec = self._source.field_spec(raw)
        if spec is None or spec_ref(self._source, spec) != self._ref:
            return spec
        flipped = Cardinality.ONE if spec.cardinality is Cardinality.MANY else Cardinality.MANY
        return dataclasses.replace(spec, cardinality=flipped)


def holder_row(definition: AttributeDefinition, connector_id: str) -> dict[str, Any]:
    """A record query row of a record that can hold ``definition``'s key: of its connector and inside the scope the key
    names (``attribute_key_scope``: a Notion key's data source as the row's parent, a Salesforce key's object as its type,
    a GitHub key's repository as its group, a SharePoint key's library as its group)."""
    types = KEY_RECORD_TYPES.get(definition.connector_name)
    record_type = next(iter(types)).value if types else "TICKET"
    row: dict[str, Any] = {"_key": "r1", "connectorId": connector_id, "recordType": record_type}
    first = keys.parse_key(definition.key).parts[0]
    if definition.connector_name in KEYS_SCOPED_BY_PARENT:
        row[PARENT_ROW_KEY] = first
    if (objects := KEYS_SCOPED_BY_OBJECT.get(definition.connector_name)) is not None:
        row["recordType"] = objects[first.partition(".")[0]]
    if definition.connector_name in KEYS_SCOPED_BY_REPOSITORY:
        row[GROUP_ROW_KEY] = f"{keys.parse_key(definition.key).parts[-1]}-work-items"
    if definition.connector_name in KEYS_SCOPED_BY_GROUP:
        row[GROUP_ROW_KEY] = first
    assert in_key_scope(definition.connector_name, definition.key, row)
    return row


def _state(node: Mapping[str, Any], definition: AttributeDefinition, connector_id: str) -> tuple[str, bool]:
    """The key's state on the record in the record query, and whether the index lists it unknown."""
    key = definition.key
    binding = record_query_attributes.AttributeBinding({key: definition}, frozenset({key}))
    resolved = record_query_attributes.resolve_row(dict(node), binding)
    state = ("unknown" if key in resolved[record_query_attributes.UNKNOWN]
             else "value" if key in resolved[record_query_attributes.VALUES] else "absent")
    projected = project_record(dict(node), {"recordType": "TICKET"}, org_id="org", connector_id=connector_id,
                               proj_epoch=1, definitions={key: definition})
    part = projected.document.attributes
    return state, key_is_unknown(part["attr_unknown"], definition, present=part["attr_present"])


def check_retype_reads_unknown_until_read_again(case: ConformanceCase) -> None:
    """The source changes a field's type in place: the key stays, the kit marks it retyped and ``building``, the values
    each record holds from before read as unknown in the record query and the index, and a record read again with the
    sync's ``read_gen`` reads as it would had the key never been retyped."""
    config, org = InMemoryConfigService(), "org-conformance"

    async def run() -> None:
        first = await case.kit.register(config, org, case.definitions)  # type: ignore[arg-type]
        values = [case.kit.values(r, first.fetched) for r in case.records]
        held = next(((ref, d, plain) for ref, d in first.fetched.items() for plain in values
                     if d.key in plain and not d.row_only and not d.stored_only and d.type is not AttributeType.TEXT),
                    None)
        assert held is not None, "the case's records hold no value of a field the index reads, so nothing was retyped"
        ref, before, plain = held
        # A pass that read every record: without it the key never was indexed, and a register that left a retyped key
        # indexed would pass unseen.
        assert await case.kit.record_coverage(config, org, first.definitions, first.fetched.values(), complete=True,
                                              log=logging.getLogger(__name__))
        coverage = await CoverageStore(config).load(org, case.connector_id)  # type: ignore[arg-type]
        assert coverage.get(before.key) == INDEXED, f"{before.key}: a complete pass did not make the key indexed"
        retyped = dataclasses.replace(case, source=_Retyped(case.source, ref))
        # Saved after a failed demotion, the new type would be what the next pass compares with: it would see no change
        # and leave the key indexed. The pass fails instead, and the next one demotes and saves.
        with mock.patch.object(CoverageStore, "update", side_effect=RuntimeError("coverage store down")):
            try:
                await retyped.kit.register(config, org, case.definitions)  # type: ignore[arg-type]
            except RuntimeError:
                pass
            else:
                raise AssertionError(f"{before.key}: a pass whose retype demotion failed did not fail")
        kept = next(d for d in await GenerationalCatalogStore(config).load_scope(org, case.connector_id)  # type: ignore[arg-type]
                    if d.key == before.key)
        assert (kept.type, kept.cardinality, kept.type_gen) == (before.type, before.cardinality, before.type_gen), (
            f"{before.key}: the new type was saved although its demotion failed")
        second = await retyped.kit.register(config, org, case.definitions)  # type: ignore[arg-type]
        # As every reader sees it: from the catalog, which numbers the change.
        stored = await GenerationalCatalogStore(config).load_scope(org, case.connector_id)  # type: ignore[arg-type]
        after = next(d for d in stored if d.key == before.key)
        assert before.key in second.retyped, f"{before.key}: a change of cardinality was not seen as a retype"
        assert after.type_gen > 0 and second.read_gen >= after.type_gen > first.read_gen, (
            f"{before.key}: the retype did not raise the type generation the sync stamps")
        coverage = await CoverageStore(config).load(org, case.connector_id)  # type: ignore[arg-type]
        assert coverage.get(before.key) == BUILDING, f"{before.key}: a retyped key kept indexed"
        keys_of_chunk = [d.key for d in first.fetched.values()]
        node = {**holder_row(after, case.connector_id), "sourceVersion": 100,
                **merge_chunk({}, 1, keys_of_chunk, plain, 100, first.read_gen)}
        assert _state(node, after, case.connector_id) == ("unknown", True), (
            f"{before.key}: a value read under the old type is not unknown after the retype")
        again = {**node, **merge_chunk(node, 1, keys_of_chunk, plain, 100, second.read_gen)}
        assert _state(again, after, case.connector_id) == _state(again, dataclasses.replace(after, type_gen=0),
                                                                 case.connector_id), (
            f"{before.key}: a record read again after the retype does not read as its new value")

    asyncio.run(run())


# ---------------------------------------------------------------- declaration

def check_declaration_valid(case: ConformanceCase) -> None:
    declaration = case.source.declaration()
    if declaration is None:
        return
    assert isinstance(declaration.version, int) and declaration.version >= 1, "a declaration has no version"
    try:
        declaration.validate()
    except ValueError as exc:
        raise AssertionError(f"the declaration does not validate: {exc}") from None


CHECKS: dict[str, Callable[[ConformanceCase], None]] = {
    "complete_definitions": check_complete_definitions,
    "rename_keeps_key": check_rename_keeps_key,
    "coverage_for_every_key": check_coverage_for_every_key,
    "values_from_list_call": check_values_from_list_call,
    "values_readable_as_declared": check_values_readable_as_declared,
    "unreadable_never_reads_empty": check_unreadable_never_reads_empty,
    "fails_closed": check_fails_closed,
    "hidden_twin": check_hidden_twin,
    "source_scoped_only": check_source_scoped_only,
    "mappings_inactive": check_mappings_inactive,
    "declaration_valid": check_declaration_valid,
    "heals_after_a_v1_write": check_heals_after_a_v1_write,
    "retype_reads_unknown_until_read_again": check_retype_reads_unknown_until_read_again,
}
