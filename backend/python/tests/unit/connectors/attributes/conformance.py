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
import random
import socket
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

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
from app.modules.attributes.coverage import (
    BUILDING,
    INDEXED,
    NOT_FETCHED,
    chunk_of,
    plan,
)
from app.modules.attributes.definition import (
    ANY_SOURCE,
    ORG_SCOPE,
    Cardinality,
    ClaimMethod,
    InvalidAttribute,
    Visibility,
)
from app.modules.record_index.catalog import AttributeCatalog, definitions_to_rows
from app.modules.record_index.document import BuildNotes, build_document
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
    for i, record_values in enumerate(values):
        notes = BuildNotes()
        build_document({"_key": f"r{i}"}, org_id="org", record_version=1, access={}, catalog=catalog,
                       source_attributes=record_values, notes=notes)
        assert notes.unreadable_values == 0 and notes.unknown_attributes == 0, (
            f"record {i}: a value is not readable as its declared type")
        for key, value in record_values.items():
            if catalog.get(key).cardinality is Cardinality.MANY:
                assert isinstance(value, list), f"{key}: a many-valued field holds one value"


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
        await case.kit.register(config, org, case.definitions)  # type: ignore[arg-type]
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
    "fails_closed": check_fails_closed,
    "hidden_twin": check_hidden_twin,
    "source_scoped_only": check_source_scoped_only,
    "mappings_inactive": check_mappings_inactive,
    "declaration_valid": check_declaration_valid,
    "heals_after_a_v1_write": check_heals_after_a_v1_write,
}
