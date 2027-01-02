"""Notion data source properties as catalog attributes: the map, keys, visibility, values from the walk's own page
objects, the complete paged definitions pass, claims and coverage, the declaration, and a guard that the engine
names no Notion."""

from __future__ import annotations

import ast
import copy
import re
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.sources.notion import connector as connector_module
from app.connectors.sources.notion import property_attributes
from app.connectors.sources.notion.connector import NotionConnector, _is_unread
from app.connectors.sources.notion.declaration import NOTION_DECLARATION
from app.connectors.sources.notion.property_attributes import (
    FULL_ACCESS,
    ROW_READER,
    SOURCE,
)
from app.models import entities
from app.models.entities import RecordType, WebpageRecord
from app.modules.attributes import keys
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.claims import (
    ATTR_REV,
    SOURCE_ATTRIBUTES,
    SOURCE_VERSION,
    VALUES_AS_OF,
    Unreadable,
    decode_map,
    encode_map,
    unreadable,
)
from app.modules.attributes.coverage import CoverageStore
from app.modules.attributes.definition import AttributeType, Cardinality, Visibility
from app.modules.attributes.values_pass import chunk_is_current, gen_entry, write_chunk
from app.modules.record_index.catalog import AttributeCatalog
from app.modules.retrieval.record_query.attributes import UnknownAttribute, bind
from app.modules.retrieval.record_query.model import RecordQuery
from tests.support.in_memory_config import InMemoryConfigService
from tests.unit.connectors.attributes import notion_world as world
from tests.unit.connectors.attributes.cases import NOTION
from tests.unit.connectors.attributes.conformance import reader_view
from tests.unit.connectors.attributes.test_adapter_conformance import (
    SHARED,
    _modules,
    connector_branches,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.connectors.core.attributes.kit import AttributeKit

CONNECTOR_ID = "notion-workspace-1"


def _kit() -> AttributeKit:
    return property_attributes.attribute_kit_for(CONNECTOR_ID, "NOTION")


def _by_key() -> dict[str, Any]:
    return {d.key: d for d in _kit().definitions(world.DEFINITIONS).definitions}


def _key(ds: str, raw_id: str) -> str:
    return keys.make_key(CONNECTOR_ID, ds, property_attributes.property_id(raw_id))


# ---------------------------------------------------------------- the map

def test_types_map_to_value_kinds_and_the_rest_is_left_out() -> None:
    defs = _by_key()
    stage = defs[_key(world.DS_TASKS, "St%3Ag")]
    assert (stage.type, stage.cardinality, stage.enum_values) == (
        AttributeType.ENUM, Cardinality.ONE, (("o-plan", "Plan"), ("o-build", "Build")))
    assert defs[_key(world.DS_TASKS, "tg")].cardinality is Cardinality.MANY
    assert defs[_key(world.DS_TASKS, "s%5Ct")].type is AttributeType.ENUM
    assert defs[_key(world.DS_TASKS, "es")].type is AttributeType.NUMBER
    assert defs[_key(world.DS_TASKS, "dn")].type is AttributeType.BOOL
    assert defs[_key(world.DS_TASKS, "du")].type is AttributeType.DATE
    assert defs[_key(world.DS_TASKS, "id")].type is AttributeType.KEYWORD
    labels = {d.label for d in defs.values()}
    assert (defs[_key(world.DS_TASKS, "ow")].type, defs[_key(world.DS_TASKS, "ow")].cardinality) == (
        AttributeType.PERSON, Cardinality.MANY)
    assert (defs[_key(world.DS_TASKS, "rl")].type, defs[_key(world.DS_TASKS, "rl")].cardinality) == (
        AttributeType.REFERENCE, Cardinality.MANY)
    verified = defs[_key(world.DS_TASKS, "vf")]
    assert (verified.type, verified.enum_values) == (
        AttributeType.ENUM, (("verified", "Verified"), ("unverified", "Unverified"), ("expired", "Expired")))
    for left_out in ("Name", "Notes", "Vendor", "Deal count", "Score", "Created", "Files", "Gone"):
        assert left_out not in labels


def test_one_name_on_two_data_sources_is_two_keys_with_their_own_types() -> None:
    defs = _by_key()
    tasks, deals = defs[_key(world.DS_TASKS, "St%3Ag")], defs[_key(world.DS_DEALS, "St%3Ag")]
    assert tasks.label == deals.label == "Stage"
    assert (tasks.type, deals.type) == (AttributeType.ENUM, AttributeType.NUMBER)
    assert tasks.key == f"{CONNECTOR_ID}/{world.DS_TASKS}:St%3Ag"
    found = _kit().definitions(world.DEFINITIONS)
    assert {tasks.key, deals.key} <= {d.key for d in found.fetched.values()}


def test_a_rename_keeps_the_key_and_changes_the_label() -> None:
    before = _kit().definitions(world.DEFINITIONS).definitions
    after = _kit().definitions(world.renamed(world.DEFINITIONS)).definitions
    assert [d.key for d in before] == [d.key for d in after]
    assert all(a.label == f"{b.label} (renamed)" for a, b in zip(after, before))


def test_a_trashed_data_source_adds_no_property() -> None:
    assert not any(world.DS_TRASHED in d.key for d in _kit().definitions(world.DEFINITIONS).definitions)


def test_a_data_source_with_an_empty_schema_adds_no_property() -> None:
    assert property_attributes.property_definitions([{"object": "data_source", "id": "ds-empty", "properties": {}}]) == []


@pytest.mark.parametrize("malformed", [
    {"object": "data_source", "id": "ds-x"},
    {"object": "data_source", "id": "ds-x", "properties": None},
    {"object": "data_source", "id": "ds-x", "properties": ["title"]},
    {"object": "data_source", "id": "ds-x", "properties": {"Name": "title"}},
    {"object": "data_source", "properties": {}},
], ids=["no_schema", "null_schema", "list_schema", "property_not_an_object", "no_id"])
def test_a_live_data_source_whose_schema_is_unreadable_refuses_the_pass(malformed: dict[str, Any]) -> None:
    """Notion's data source object always holds its schema: one without it is an unreadable answer. Read as an empty
    schema, the save would drop that data source's attributes from the catalog."""
    with pytest.raises(property_attributes.MalformedSchema):
        property_attributes.property_definitions([*world.DATA_SOURCES, malformed])


async def test_a_walk_with_an_unreadable_schema_leaves_the_catalog_as_stored(writing: None) -> None:
    deals = {k: v for k, v in world.DATA_SOURCES[1].items() if k != "properties"}
    connector, config = _connector([_search_answer([world.DATA_SOURCES[0], deals])])
    await GenerationalCatalogStore(config).save_scope(
        "org-1", CONNECTOR_ID, _kit().definitions(world.DEFINITIONS).definitions)
    await connector._load_property_definitions()
    assert not connector._property_read.read
    stored = await GenerationalCatalogStore(config).load_scope("org-1", CONNECTOR_ID)
    assert len(stored) == len(world.ATTRIBUTE_IDS) and _deals_keys(stored)


# ---------------------------------------------------------------- visibility

def test_every_property_is_restricted_to_readers_with_full_access() -> None:
    """The ID too, though Notion's help lists it among the types no rule can hide: every key stays restricted until a
    confirmed grant opens it to another audience."""
    found = _kit().definitions(world.DEFINITIONS).definitions
    assert found and all(d.visibility is Visibility.RESTRICTED for d in found)
    ids = [SOURCE.field_spec(d) for d in world.DEFINITIONS if d["type"] == "unique_id"]
    assert ids and all(spec is not None and spec.audiences == frozenset({FULL_ACCESS}) for spec in ids)
    assert SOURCE.record_audiences == {FULL_ACCESS, ROW_READER}


# ---------------------------------------------------------------- values

def _values(record: dict[str, Any]) -> dict[str, Any]:
    found = _kit().definitions(world.DEFINITIONS)
    return _kit().values(record, found.fetched)


def test_values_come_from_the_page_object() -> None:
    values = _values(world.ROWS[0])
    assert values == {
        _key(world.DS_TASKS, "St%3Ag"): "o-build", _key(world.DS_TASKS, "s%5Ct"): "st-done",
        _key(world.DS_TASKS, "tg"): ["t-web", "t-api"], _key(world.DS_TASKS, "es"): 5,
        _key(world.DS_TASKS, "dn"): True, _key(world.DS_TASKS, "du"): "2026-03-01",
        _key(world.DS_TASKS, "ln"): "https://example.com/a", _key(world.DS_TASKS, "ct"): "someone@example.com",
        _key(world.DS_TASKS, "ph"): "+1 555 0100", _key(world.DS_TASKS, "id"): "TSK-7",
        _key(world.DS_TASKS, "ow"): ["u:u-1"], _key(world.DS_TASKS, "rl"): ["x:row-deal"],
        _key(world.DS_TASKS, "vf"): "verified",
    }


def test_a_row_keeps_an_option_removed_from_the_schema_by_its_id() -> None:
    assert _values(world.ROWS[1])[_key(world.DS_TASKS, "St%3Ag")] == "o-removed"


def test_empty_values_are_left_out_and_an_unchecked_box_is_a_value() -> None:
    assert _values(world.ROWS[2]) == {_key(world.DS_TASKS, "dn"): False}


def test_a_row_of_another_data_source_answers_under_its_own_keys() -> None:
    assert _values(world.ROWS[3]) == {
        _key(world.DS_DEALS, "St%3Ag"): 0.4, _key(world.DS_DEALS, "id"): "3", _key(world.DS_DEALS, "cl"): "2026-02-01"}


def test_a_page_that_is_not_a_row_has_no_values() -> None:
    assert _values(world.ROWS[4]) == {}


def _row_with(**changes: dict[str, Any] | None) -> dict[str, Any]:
    """The first Tasks row with properties replaced by name (None removes one)."""
    row = copy.deepcopy(world.ROWS[0])
    for name, prop in changes.items():
        if prop is None:
            del row["properties"][name]
        else:
            row["properties"][name] = prop
    return row


_READ_FAILED = unreadable(Unreadable.READ_FAILED)


def test_a_property_of_the_rows_data_source_the_page_does_not_list_is_unreadable_not_empty() -> None:
    """A row page lists every property of its data source, empty ones too; one missing was not read (an API version
    that returns only the title, a property added after the page was read). Left out it would count as empty."""
    values = _values(_row_with(Estimate=None))
    assert values[_key(world.DS_TASKS, "es")] == _READ_FAILED
    assert values[_key(world.DS_TASKS, "dn")] is True
    deals = f"{CONNECTOR_ID}/{keys.encode_part(world.DS_DEALS)}:"
    assert not any(k.startswith(deals) for k in values), "a row holds no key of another data source"


def test_a_property_without_its_value_field_is_unreadable() -> None:
    values = _values(_row_with(Estimate={"id": "es", "type": "number"}))
    assert values[_key(world.DS_TASKS, "es")] == _READ_FAILED


def test_a_property_whose_type_is_no_longer_an_attribute_is_unreadable_under_its_old_key() -> None:
    values = _values(_row_with(Estimate={"id": "es", "type": "rich_text", "rich_text": []}))
    assert values[_key(world.DS_TASKS, "es")] == _READ_FAILED


@pytest.mark.parametrize(("name", "prop"), [
    ("Stage", {"id": "St%3Ag", "type": "select", "select": {"name": "Build", "color": "default"}}),
    ("Tags", {"id": "tg", "type": "multi_select", "multi_select": [{"id": "t-web", "name": "Web"}, {"name": "API"}]}),
    ("Due", {"id": "du", "type": "date", "date": {"start": None, "end": None, "time_zone": None}}),
    ("Estimate", {"id": "es", "type": "number", "number": {"value": 5}}),
])
def test_a_value_in_a_shape_notion_does_not_document_is_unreadable_never_empty_or_partial(
        name: str, prop: dict[str, Any]) -> None:
    key = next(_key(world.DS_TASKS, p["id"]) for n, p in world.ROWS[0]["properties"].items() if n == name)
    assert _values(_row_with(**{name: prop}))[key] == _READ_FAILED


_CUT = unreadable(Unreadable.CUT)


def _people(count: int) -> dict[str, Any]:
    return {"id": "ow", "type": "people", "people": [{"object": "user", "id": f"u-{i}"} for i in range(count)]}


def test_people_are_stored_as_accounts_and_a_bot_as_given() -> None:
    values = _values(_row_with(Owner={"id": "ow", "type": "people", "people": [
        {"object": "user", "id": "u-1", "type": "person"}, {"object": "user", "id": "b-1", "type": "bot"}]}))
    assert values[_key(world.DS_TASKS, "ow")] == ["u:u-1", "u:b-1"]


def test_people_at_the_page_response_cap_read_as_cut_never_as_the_part_listed() -> None:
    """A page response "can omit people when there are more than 25" and does not say when it did
    (https://developers.notion.com/reference/page-property-values)."""
    assert _values(_row_with(Owner=_people(24)))[_key(world.DS_TASKS, "ow")] == [f"u:u-{i}" for i in range(24)]
    assert _values(_row_with(Owner=_people(25)))[_key(world.DS_TASKS, "ow")] == _CUT


def test_a_group_in_people_reads_as_a_group_never_as_the_users_beside_it() -> None:
    values = _values(_row_with(Owner={"id": "ow", "type": "people", "people": [
        {"object": "user", "id": "u-1"}, {"object": "group", "id": "g-1", "name": None}]}))
    assert values[_key(world.DS_TASKS, "ow")] == unreadable(Unreadable.GROUP)


@pytest.mark.parametrize("people", [
    [{"object": "user"}], [{"id": "u-1"}], [{"object": "user", "id": " u-1"}], ["u-1"], {"object": "user", "id": "u-1"},
    [{"object": "user", "id": ["u-1"]}], [{"object": "user", "id": 7}],
])
def test_people_in_a_shape_notion_does_not_document_are_unreadable(people: Any) -> None:  # noqa: ANN401
    values = _values(_row_with(Owner={"id": "ow", "type": "people", "people": people}))
    assert values[_key(world.DS_TASKS, "ow")] == _READ_FAILED


def test_empty_people_and_relation_are_left_out() -> None:
    values = _values(_row_with(Owner=_people(0), Deal={"id": "rl", "type": "relation", "relation": [],
                                                        "has_more": False}))
    assert _key(world.DS_TASKS, "ow") not in values and _key(world.DS_TASKS, "rl") not in values


def test_a_relation_with_more_pages_than_the_response_holds_reads_as_cut() -> None:
    """A page response "returns up to 25 references. ``has_more: true`` means more exist"."""
    pages = [{"id": f"p-{i}"} for i in range(25)]
    more = _values(_row_with(Deal={"id": "rl", "type": "relation", "relation": pages, "has_more": True}))
    assert more[_key(world.DS_TASKS, "rl")] == _CUT
    whole = _values(_row_with(Deal={"id": "rl", "type": "relation", "relation": pages, "has_more": False}))
    assert whole[_key(world.DS_TASKS, "rl")] == [f"x:p-{i}" for i in range(25)]
    unsaid = _values(_row_with(Deal={"id": "rl", "type": "relation", "relation": pages}))
    assert unsaid[_key(world.DS_TASKS, "rl")] == _CUT


@pytest.mark.parametrize("item", [{}, {"id": ["p-2"]}, {"id": 7}, "p-2"])
def test_a_relation_item_without_its_page_id_is_unreadable(item: Any) -> None:  # noqa: ANN401
    values = _values(_row_with(Deal={"id": "rl", "type": "relation", "relation": [{"id": "p-1"}, item],
                                     "has_more": False}))
    assert values[_key(world.DS_TASKS, "rl")] == _READ_FAILED


def test_a_relation_to_a_data_source_the_walk_did_not_list_is_no_attribute() -> None:
    """"The connection needs access to the related database, or values may come back empty or incomplete": an empty
    list from it proves nothing, so it is never a key."""
    defs = _by_key()
    assert _key(world.DS_TASKS, "vn") not in defs
    only_tasks = property_attributes.property_definitions([world.DATA_SOURCES[0]])
    assert _key(world.DS_TASKS, "rl") not in {d.key for d in _kit().definitions(only_tasks).definitions}


@pytest.mark.parametrize(("verification", "stored"), [
    ({"state": "unverified", "date": None, "verified_by": None}, "unverified"),
    ({"state": "expired", "date": {"start": "2026-01-01T00:00:00.000Z", "end": None}, "verified_by": None}, "expired"),
    (None, None),
])
def test_a_verification_stores_its_state(verification: Any, stored: str | None) -> None:  # noqa: ANN401
    values = _values(_row_with(Verified={"id": "vf", "type": "verification", "verification": verification}))
    assert values.get(_key(world.DS_TASKS, "vf")) == stored


@pytest.mark.parametrize("verification", [{"state": "pending"}, {"date": None}, "verified", {"state": ["verified"]},
                                          {"state": {"name": "verified"}}])
def test_a_verification_in_a_shape_notion_does_not_document_is_unreadable(verification: Any) -> None:  # noqa: ANN401
    values = _values(_row_with(Verified={"id": "vf", "type": "verification", "verification": verification}))
    assert values[_key(world.DS_TASKS, "vf")] == _READ_FAILED


def test_an_id_property_with_no_number_yet_holds_nothing() -> None:
    values = _values(_row_with(**{"Task ID": {"id": "id", "type": "unique_id",
                                             "unique_id": {"prefix": "TSK", "number": None}}}))
    assert _key(world.DS_TASKS, "id") not in values


def _without(ids: frozenset[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The world with the ``ids`` properties gone from every schema and row, as if nobody had made them."""
    definitions, records = copy.deepcopy(NOTION.world)
    definitions = [d for d in definitions if world.ref(d["data_source_id"], d["id"]) not in ids]
    for record in records:
        ds = (record.get("parent") or {}).get("data_source_id")
        props = record.get("properties") or {}
        for name in [n for n, p in props.items() if ds and world.ref(ds, p["id"]) in ids]:
            del props[name]
    return definitions, records


def _unknown(world_: tuple[list[dict[str, Any]], list[dict[str, Any]]], key: str) -> str:
    """What a record query naming ``key`` answers a reader with no grant to the full-access audience."""
    catalog = AttributeCatalog(org_id="org")
    catalog.add(_kit().definitions(world_[0]).definitions)
    visible = {d.key: d for d in catalog.visible([CONNECTOR_ID])}
    with pytest.raises(UnknownAttribute) as raised:
        bind(RecordQuery.model_validate({"where": [{"field": key, "missing": False}]}), visible)
    return str(raised.value)


def test_a_reader_without_full_access_cannot_tell_whether_restricted_properties_exist() -> None:
    hidden = NOTION.hidden[ROW_READER]
    absent = _without(hidden)
    labels = {str(d["name"]) for d in world.DEFINITIONS}
    assert reader_view(NOTION, NOTION.world, labels) == reader_view(NOTION, absent, labels)
    restricted = [d.key for d in _kit().definitions(world.DEFINITIONS).definitions if d.fails_closed]
    assert restricted
    for key in restricted:
        assert _unknown(NOTION.world, key) == _unknown(absent, key)


# ---------------------------------------------------------------- the connector

def _search_answer(results: list[dict[str, Any]], *, more: str | None = None, incomplete: bool = False) -> SimpleNamespace:
    body: dict[str, Any] = {"object": "list", "results": results, "has_more": more is not None, "next_cursor": more}
    if incomplete:
        body["request_status"] = {"type": "incomplete"}
    return SimpleNamespace(success=True, status_code=200, error=None, data=SimpleNamespace(json=lambda: body))


class _SyncPoints:
    """Sync points whose writes merge, as the graph's do: a retype's owed re-read is stored here before the save."""

    def __init__(self) -> None:
        self.data: dict[str, dict[str, Any]] = {}

    async def read_sync_point(self, key: str) -> dict[str, Any]:
        return dict(self.data.get(key, {}))

    async def update_sync_point(self, key: str, data: dict[str, Any]) -> None:
        self.data.setdefault(key, {}).update(data)


def _connector(answers: list[Any]) -> tuple[NotionConnector, InMemoryConfigService]:
    processor = MagicMock()
    processor.org_id = "org-1"
    processor.data_store_provider = MagicMock()
    processor.data_store_provider.write_claim_chunk = AsyncMock()
    config = InMemoryConfigService()
    connector = NotionConnector(
        logger=MagicMock(), data_entities_processor=processor, data_store_provider=MagicMock(),
        config_service=config, connector_id=CONNECTOR_ID, scope="team", created_by="admin",
    )
    datasource = MagicMock()
    datasource.search = AsyncMock(side_effect=answers)
    connector._get_fresh_datasource = AsyncMock(return_value=datasource)
    connector._per_user = False
    connector.pages_sync_point = _SyncPoints()  # type: ignore[assignment]
    # A reindex also reads each unchanged page's comments again: test_notion_comment_cost covers that.
    connector._read_comments_again = AsyncMock()  # type: ignore[method-assign]
    return connector, config


@pytest.fixture
def writing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.NOTION}))
    monkeypatch.setattr(entities.attr_rev, "ATTR_REV_WRITE", True)


async def test_the_definitions_pass_reads_every_page_and_saves_the_catalog(writing: None) -> None:
    first, second = world.DATA_SOURCES[:1], world.DATA_SOURCES[1:]
    connector, config = _connector([_search_answer(first, more="c1"), _search_answer(second)])
    await connector._load_property_definitions()
    assert connector._property_read.read
    stored = await GenerationalCatalogStore(config).load_scope("org-1", CONNECTOR_ID)
    assert {d.key for d in stored} == {d.key for d in _kit().definitions(world.DEFINITIONS).definitions}
    bodies = [c.kwargs["request_body"] for c in connector._get_fresh_datasource.return_value.search.await_args_list]
    assert bodies[0]["filter"] == {"property": "object", "value": "data_source"} and "start_cursor" not in bodies[0]
    assert bodies[1]["start_cursor"] == "c1"


async def test_a_data_source_a_walk_returns_twice_is_registered_once(writing: None) -> None:
    """Search "results can change as you paginate", so one data source can come back on two pages."""
    connector, config = _connector([_search_answer(world.DATA_SOURCES, more="c1"),
                                    _search_answer(world.DATA_SOURCES[:1])])
    await connector._load_property_definitions()
    assert connector._property_read.read
    stored = await GenerationalCatalogStore(config).load_scope("org-1", CONNECTOR_ID)
    assert sorted(d.key for d in stored) == sorted(d.key for d in _kit().definitions(world.DEFINITIONS).definitions)


@pytest.mark.parametrize("answers", [
    [_search_answer(world.DATA_SOURCES[:1], incomplete=True)],
    [_search_answer(world.DATA_SOURCES[:1], more="c1"),
     SimpleNamespace(success=False, status_code=500, error="boom", data=None)],
    [SimpleNamespace(success=True, status_code=200, error=None,
                     data=SimpleNamespace(json=lambda: {"results": "nope"}))],
    [SimpleNamespace(success=True, status_code=200, error=None,
                     data=SimpleNamespace(json=lambda: {"results": [None], "has_more": False}))],
    [_search_answer(world.DATA_SOURCES[:1], more="c1"), _search_answer([], more="c1")],
], ids=["incomplete", "failed_page", "not_a_list", "not_objects", "cursor_stuck"])
async def test_a_pass_that_stops_short_saves_nothing(writing: None, answers: list[Any]) -> None:
    connector, config = _connector(answers)
    await GenerationalCatalogStore(config).save_scope(
        "org-1", CONNECTOR_ID, _kit().definitions(world.DEFINITIONS).definitions)
    await connector._load_property_definitions()
    assert not connector._property_read.read
    stored = await GenerationalCatalogStore(config).load_scope("org-1", CONNECTOR_ID)
    assert len(stored) == len(world.ATTRIBUTE_IDS)


async def test_an_unauthorized_walk_raises_for_the_token_refresh(writing: None) -> None:
    connector, _ = _connector([SimpleNamespace(success=False, status_code=401, error="unauthorized", data=None)])
    with pytest.raises(Exception, match="401"):
        await connector._load_property_definitions()


async def test_nothing_is_read_while_values_are_not_written() -> None:
    connector, _ = _connector([])
    await connector._load_property_definitions()
    connector._get_fresh_datasource.assert_not_awaited()


async def test_every_other_connector_on_the_writers_list_leaves_notion_rows_unread_and_unwritten(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset(Connectors) - {Connectors.NOTION})
    monkeypatch.setattr(entities.attr_rev, "ATTR_REV_WRITE", True)
    connector, _ = _connector([_search_answer(world.DATA_SOURCES)])
    await connector._load_property_definitions()
    connector._get_fresh_datasource.assert_not_awaited()
    record = _row_record(world.ROWS[0])
    connector._set_row_values(record, world.ROWS[0])
    assert record.source_attributes is None and record.source_version is None


#: A row's last_edited_time: Notion rounds it down to the minute.
EDITED = 1_699_999_980_000
#: The version of a read made a minute or more after the edit: the edit minute's last millisecond.
CAPPED = EDITED + 59_999


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[int], None]:
    """Sets the connector's clock to an epoch ms."""
    def at(now_ms: int) -> None:
        monkeypatch.setattr(connector_module, "get_epoch_timestamp_in_ms", lambda: now_ms)
    return at


def _row_record(page: dict[str, Any], *, revision: str | None = None) -> WebpageRecord:
    """The record the connector's transform makes of ``page``: a row's parent is its data source."""
    ds_id = property_attributes.row_data_source(page)
    return WebpageRecord(
        id=f"rec-{page['id']}", org_id="org-1", record_name="r", record_type=RecordType.WEBPAGE,
        external_record_id=page["id"], version=0, origin="CONNECTOR", connector_name="NOTION",
        connector_id=CONNECTOR_ID, mime_type="text/blocks", source_updated_at=EDITED,
        external_revision_id=revision,
        parent_external_record_id=ds_id or None, parent_record_type=RecordType.DATASOURCE if ds_id else None,
    )


async def test_rows_get_values_claims_and_coverage(writing: None) -> None:
    connector, config = _connector([_search_answer(world.DATA_SOURCES)])
    await connector._load_property_definitions()
    records = []
    for page in world.ROWS:
        record = _row_record(page)
        connector._set_row_values(record, page)
        records.append(record)
    assert records[0].source_attributes == _values(world.ROWS[0])
    assert records[4].source_attributes == {}, "a page that is not a row carries no values"
    await connector._write_row_values(records)
    write = connector.data_entities_processor.data_store_provider.write_claim_chunk
    reads = write.await_args.args[3]
    assert [(r.record_id, r.clears) for r in reads] == [(r.id, False) for r in records[:4]] + [(records[4].id, True)]
    await connector._record_property_coverage()
    coverage = await CoverageStore(config).load_stored("org-1", CONNECTOR_ID)
    # Rows come from the search walk, which Notion says is no inventory: a clean walk never proves values complete.
    assert set(coverage) == {d.key for d in connector._property_read.defs.definitions}
    assert set(coverage.values()) == {"building"}


async def test_rows_any_save_path_writes_carry_their_claims(writing: None) -> None:
    """The reconcile pass saves rows the watermark walk never returns (a page shared later, unedited). Their claims
    are written by the same save, or their values would stay unknown until the row is edited."""
    connector, _ = _connector([_search_answer(world.DATA_SOURCES)])
    await connector._load_property_definitions()
    processor = connector.data_entities_processor
    processor.get_record_by_external_id = AsyncMock(return_value=None)
    processor.on_new_records = AsyncMock()
    record = _row_record(world.ROWS[0])
    connector._set_row_values(record, world.ROWS[0])
    await connector._save_content_records([(record, [])])
    processor.on_new_records.assert_awaited_once()
    write = processor.data_store_provider.write_claim_chunk
    assert [r.record_id for r in write.await_args.args[3]] == [record.id]


@pytest.mark.parametrize("claims", [True, False], ids=["claims", "map"])
async def test_a_row_moved_out_of_its_data_source_does_not_keep_its_values_as_current(
        writing: None, monkeypatch: pytest.MonkeyPatch, claims: bool) -> None:
    """A row moved to a page or the workspace is read as a plain page. Its save must record the version read, so the
    claims it holds from its data source go stale (claims), or clear the map (map); left alone, they stay current."""
    monkeypatch.setattr(entities.attr_rev, "ATTR_REV_WRITE", claims)
    connector, _ = _connector([_search_answer(world.DATA_SOURCES)])
    await connector._load_property_definitions()
    moved = world.ROWS[4]
    record = _row_record(moved)
    connector._set_row_values(record, moved)
    assert record.source_version == CAPPED and record.source_attributes == {}
    stored = record.to_arango_base_record()
    if claims:
        assert stored["sourceVersion"] == CAPPED and "sourceAttributes" not in stored
    else:
        assert "sourceAttributes" in stored and stored["sourceAttributes"] is None, "an empty map removes the field"
    await connector._write_row_values([record])
    write = connector.data_entities_processor.data_store_provider.write_claim_chunk
    if claims:
        # A move may leave last_edited_time as it was, so the upsert's version alone need not make them stale.
        assert [(r.record_id, r.clears) for r in write.await_args.args[3]] == [(record.id, True)]
    else:
        write.assert_not_awaited()


class _ClaimGraph:
    """Record nodes in memory, CAS on attrRev as the providers do."""

    def __init__(self, nodes: dict[str, dict[str, Any]]) -> None:
        self.nodes = nodes

    async def get_nodes_to_compare_and_set(self, collection: str, values: list[str]) -> list[dict]:
        return [dict(self.nodes[k]) for k in values if k in self.nodes]

    async def compare_and_set_nodes(self, collection: str, field: str, rows: list[tuple[str, dict, object]]) -> list[str]:
        done = []
        for key, updates, expected in rows:
            node = self.nodes.get(key)
            if node is None or node.get(field) != expected:
                continue
            for k, v in updates.items():
                if v is None:
                    node.pop(k, None)
                else:
                    node[k] = v
            node[ATTR_REV] = node.get(ATTR_REV, 0) + 1
            done.append(key)
        return done


def _claimed_node(record: WebpageRecord, values: dict[str, Any], version: int = CAPPED) -> dict[str, Any]:
    """The node of ``record`` as an earlier read left it: claims stamped at the version its upsert wrote."""
    return {"_key": record.id, ATTR_REV: 3, SOURCE_VERSION: version,
            SOURCE_ATTRIBUTES: encode_map(values), VALUES_AS_OF: encode_map({"1": version})}


def _route_claims_to(connector: NotionConnector, graph: _ClaimGraph) -> None:
    async def write(connector_id: str, chunk: int, chunk_keys: Any, reads: Any) -> Any:  # noqa: ANN401
        return await write_chunk(graph, "records", chunk, chunk_keys, reads, connector_id=connector_id)
    connector.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock(side_effect=write)


async def test_a_move_out_of_a_data_source_that_keeps_the_timestamp_clears_the_former_claims(writing: None) -> None:
    """Notion rounds last_edited_time down to the minute and a move need not change it, so the upsert writes the very
    version the row's claims were stamped at when both reads came a minute or more after the edit. Without a clear,
    its old values stay current on a plain page."""
    connector, _ = _connector([_search_answer(world.DATA_SOURCES)])
    await connector._load_property_definitions()
    row = world.ROWS[0]
    graph = _ClaimGraph({})
    as_row = _row_record(row)
    graph.nodes[as_row.id] = _claimed_node(as_row, _values(row))
    moved_page = {**row, "parent": {"type": "workspace", "workspace": True}}
    moved = _row_record(moved_page)
    moved.id = as_row.id
    connector._set_row_values(moved, moved_page)
    _route_claims_to(connector, graph)
    assert moved.source_version == CAPPED
    await connector._write_row_values([moved])
    node = graph.nodes[as_row.id]
    assert SOURCE_ATTRIBUTES not in node, "the former row's values are gone"
    assert chunk_is_current(node, 1), "its keys read as absent, not unknown"


async def test_a_page_that_never_was_a_row_is_not_written_on_each_save(writing: None) -> None:
    connector, _ = _connector([_search_answer(world.DATA_SOURCES)])
    await connector._load_property_definitions()
    page = world.ROWS[4]
    record = _row_record(page)
    graph = _ClaimGraph({record.id: {"_key": record.id, ATTR_REV: 3, SOURCE_VERSION: CAPPED}})
    connector._set_row_values(record, page)
    _route_claims_to(connector, graph)
    await connector._write_row_values([record])
    assert graph.nodes[record.id][ATTR_REV] == 3


async def test_a_failed_claim_write_after_a_second_read_in_the_same_minute_leaves_no_old_value_current(
        writing: None, clock: Callable[[int], None]) -> None:
    """Notion gives two reads inside one minute one last_edited_time, though the row may have been edited between them.
    The second read's version is later, so if its claim write fails the first read's values read as unknown."""
    connector, _ = _connector([_search_answer(world.DATA_SOURCES)])
    await connector._load_property_definitions()
    row = world.ROWS[0]
    first, second = _row_record(row), _row_record(row)
    clock(EDITED + 10_000)
    connector._set_row_values(first, row)
    graph = _ClaimGraph({first.id: _claimed_node(first, {"stale": "value"}, version=first.source_version)})
    assert chunk_is_current(graph.nodes[first.id], 1)
    clock(EDITED + 30_000)
    connector._set_row_values(second, row)
    graph.nodes[first.id][SOURCE_VERSION] = second.source_version  # the upsert
    connector.data_entities_processor.data_store_provider.write_claim_chunk.side_effect = RuntimeError("down")
    await connector._write_row_values([second])
    assert not chunk_is_current(graph.nodes[first.id], 1)


def test_two_reads_within_the_edit_minute_get_different_versions() -> None:
    assert connector_module._row_read_version(EDITED, EDITED + 10_000) == EDITED + 10_000
    assert connector_module._row_read_version(EDITED, EDITED + 30_000) == EDITED + 30_000


@pytest.mark.parametrize("read_after_ms", [60_000, 61_000, 3_600_000])
def test_an_edit_in_a_later_minute_always_sorts_above_a_capped_read(read_after_ms: int) -> None:
    capped = connector_module._row_read_version(EDITED, EDITED + read_after_ms)
    assert capped == CAPPED
    later_edit = EDITED + 60_000
    assert connector_module._row_read_version(later_edit, later_edit) > capped


def test_a_read_stamp_never_falls_below_the_edit_time() -> None:
    """A clock behind Notion's stamps the edit time itself, never a version below it."""
    assert connector_module._row_read_version(EDITED, EDITED - 5_000) == EDITED
    assert connector_module._row_read_version(None, EDITED) is None


async def test_a_per_user_run_sets_no_row_values(writing: None) -> None:
    connector, _ = _connector([_search_answer(world.DATA_SOURCES)])
    await connector._load_property_definitions()
    connector._per_user = True
    record = _row_record(world.ROWS[0])
    connector._set_row_values(record, world.ROWS[0])
    assert record.source_attributes is None and record.source_version is None


def _reindexing(connector: NotionConnector, monkeypatch: pytest.MonkeyPatch) -> tuple[WebpageRecord, WebpageRecord]:
    """A stored row and the fresh record a reindex makes of it after Notion changed the row since the sync."""
    page = world.ROWS[0]
    stored = _row_record(page, revision="2026-01-01T00:00:00.000Z")
    fresh = _row_record(page, revision="2026-02-01T00:00:00.000Z")
    connector._load_access_mode = AsyncMock(return_value=False)
    connector._ensure_workspace_from_bot = AsyncMock()
    connector._bot_ids_complete = True
    connector._transform_to_webpage_record = AsyncMock(return_value=fresh)
    connector._get_fresh_datasource.return_value.retrieve_page = AsyncMock(return_value=SimpleNamespace(
        success=True, error=None, data=SimpleNamespace(status=200, json=lambda: page)))
    monkeypatch.setattr(connector_module, "save_synced_records", AsyncMock())
    connector.data_entities_processor.reindex_existing_records = AsyncMock()
    return stored, fresh


async def test_a_reindexed_row_that_changed_writes_its_version_and_claims(
        writing: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """A reindex saves a row Notion changed since the sync. Without its version the upsert keeps the last sync's, and
    the claims read at that version stay current although the row's values changed."""
    connector, _ = _connector([_search_answer(world.DATA_SOURCES)])
    await connector._load_property_definitions()
    stored, fresh = _reindexing(connector, monkeypatch)
    await connector.reindex_records([stored])
    connector_module.save_synced_records.assert_awaited_once()
    assert fresh.source_version == CAPPED and fresh.source_attributes == _values(world.ROWS[0])
    write = connector.data_entities_processor.data_store_provider.write_claim_chunk
    assert [r.record_id for r in write.await_args.args[3]] == [fresh.id]


async def _synced_catalog(config: InMemoryConfigService) -> None:
    """The catalog a sync on another instance saved."""
    sync, _ = _connector([_search_answer(world.DATA_SOURCES)])
    sync.config_service = config
    await sync._load_property_definitions()


async def test_a_fresh_instances_reindex_of_a_changed_row_writes_its_claims(
        writing: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """A reindex can run on an instance that never synced. Without the definitions the row saves its new version and
    no claims, so its values read as unknown until a later sync. It reads them for itself and leaves the instance's
    as they were, which only a sync sets."""
    connector, config = _connector([])
    await _synced_catalog(config)
    stored, fresh = _reindexing(connector, monkeypatch)
    await connector.reindex_records([stored])
    assert not connector._property_read.read
    assert fresh.source_version == CAPPED and fresh.source_attributes == _values(world.ROWS[0])
    write = connector.data_entities_processor.data_store_provider.write_claim_chunk
    assert [r.record_id for r in write.await_args.args[3]] == [fresh.id]


async def test_a_reindex_reads_the_stored_catalog_and_never_saves_one(
        writing: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """A reindex of one page must not save the connector's catalog: a definitions read it made before a sync saved a
    newer schema would replace that schema. It reads what the last sync saved and reads no definitions from Notion."""
    connector, config = _connector([_search_answer(world.DATA_SOURCES[:1])])
    await _synced_catalog(config)
    saved = AsyncMock()
    monkeypatch.setattr(GenerationalCatalogStore, "save_scope", saved)
    stored, _fresh = _reindexing(connector, monkeypatch)
    read = connector_module.NotionConnector._stored_property_read
    seen: list[Any] = []

    async def spy(self: NotionConnector) -> Any:  # noqa: ANN401
        seen.append(await read(self))
        return seen[-1]
    monkeypatch.setattr(connector_module.NotionConnector, "_stored_property_read", spy)
    await connector.reindex_records([stored])
    connector._get_fresh_datasource.return_value.search.assert_not_awaited()
    saved.assert_not_awaited()
    assert [{d.key for d in r.defs.definitions} for r in seen] == [{
        d.key for d in _kit().definitions(world.DEFINITIONS).definitions}]


@pytest.mark.parametrize("catalog", ["none_saved", "unreadable"])
async def test_a_reindex_without_a_readable_stored_catalog_writes_no_claims(
        writing: None, monkeypatch: pytest.MonkeyPatch, catalog: str) -> None:
    """As in the walk: the row stores only the version read, so its values read as unknown, never stale."""
    connector, config = _connector([])
    if catalog == "unreadable":
        await _synced_catalog(config)
        monkeypatch.setattr(GenerationalCatalogStore, "load_scope", AsyncMock(side_effect=RuntimeError("store down")))
    stored, fresh = _reindexing(connector, monkeypatch)
    await connector.reindex_records([stored])
    assert not connector._property_read.read
    connector_module.save_synced_records.assert_awaited_once()
    assert fresh.source_version == CAPPED and fresh.source_attributes == {}
    connector.data_entities_processor.data_store_provider.write_claim_chunk.assert_not_awaited()


def _stale_values(row: dict[str, Any]) -> dict[str, Any]:
    """``row``'s values with one of them as an earlier read of the row left it."""
    values = dict(_values(row))
    values[next(iter(values))] = "stale"
    return values


def _unchanged_reindex(connector: NotionConnector, monkeypatch: pytest.MonkeyPatch, page: dict[str, Any],
                       graph: _ClaimGraph, node: Callable[[WebpageRecord], dict[str, Any]]) -> WebpageRecord:
    """A stored row Notion has not edited since (its last_edited_time is the stored one), its node, and a reindex."""
    stored = _row_record(page, revision="2026-01-01T00:00:00.000Z")
    stored.source_version = CAPPED
    _reindexing(connector, monkeypatch)
    connector._transform_to_webpage_record = AsyncMock(
        return_value=_row_record(page, revision="2026-01-01T00:00:00.000Z"))
    connector._get_fresh_datasource.return_value.retrieve_page = AsyncMock(return_value=SimpleNamespace(
        success=True, error=None, data=SimpleNamespace(status=200, json=lambda: page)))
    graph.nodes[stored.id] = node(stored)
    _route_claims_to(connector, graph)
    return stored


async def test_a_reindex_writes_the_values_a_row_saved_without_them_still_owes(
        writing: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """A reindex that saved a changed row while the catalog was unreadable stored its new version and no claims. The
    next reindex finds the row unchanged; if it only queued it again, the values would read as unknown for good."""
    connector, config = _connector([])
    await _synced_catalog(config)
    row = world.ROWS[0]
    graph = _ClaimGraph({})
    stored = _unchanged_reindex(connector, monkeypatch, row, graph, lambda r: {
        **_claimed_node(r, _stale_values(row), version=EDITED), SOURCE_VERSION: CAPPED})
    assert not chunk_is_current(graph.nodes[stored.id], 1)
    await connector.reindex_records([stored])
    node = graph.nodes[stored.id]
    assert chunk_is_current(node, 1)
    assert node[SOURCE_ATTRIBUTES] == encode_map(_values(row))
    connector_module.save_synced_records.assert_not_awaited()
    connector.data_entities_processor.reindex_existing_records.assert_awaited_once_with([stored])


async def test_a_reindex_refreshes_a_value_changed_within_the_minute_of_the_last_read(
        writing: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Notion rounds last_edited_time down to the minute, so a property changed in the minute of the last read leaves
    the row reading as unchanged. The values just read replace the stored ones at the stored version."""
    connector, config = _connector([])
    await _synced_catalog(config)
    row = world.ROWS[0]
    graph = _ClaimGraph({})
    stored = _unchanged_reindex(connector, monkeypatch, row, graph, lambda r: _claimed_node(r, _stale_values(row)))
    await connector.reindex_records([stored])
    node = graph.nodes[stored.id]
    assert chunk_is_current(node, 1) and node[SOURCE_ATTRIBUTES] == encode_map(_values(row))


async def test_a_reindex_leaves_an_unchanged_row_whose_stored_membership_is_another(
        writing: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """A row moved between data sources without a new last_edited_time keeps its old parent until a sync saves it.
    Values of the new data source written now would read as current on a record the graph files under the old one."""
    connector, config = _connector([])
    await _synced_catalog(config)
    row = world.ROWS[0]
    graph = _ClaimGraph({})
    stored = _unchanged_reindex(connector, monkeypatch, row, graph, lambda r: _claimed_node(r, {"old": "value"}))
    stored.parent_external_record_id = "another-data-source"
    await connector.reindex_records([stored])
    assert graph.nodes[stored.id][SOURCE_ATTRIBUTES] == encode_map({"old": "value"})


async def test_a_page_moved_out_of_its_data_source_is_cleared_while_the_definitions_are_unread(writing: None) -> None:
    """A clear needs no definitions. Skipped while they are unread, the former row keeps values current that it
    no longer has, when its upsert writes the version its claims were stamped at."""
    connector, _ = _connector([_search_answer(world.DATA_SOURCES[:1], incomplete=True)])
    await connector._load_property_definitions()
    row = world.ROWS[0]
    graph = _ClaimGraph({})
    as_row = _row_record(row)
    graph.nodes[as_row.id] = _claimed_node(as_row, _values(row))
    moved_page = {**row, "parent": {"type": "workspace", "workspace": True}}
    moved = _row_record(moved_page)
    moved.id = as_row.id
    still_row = _row_record(world.ROWS[1])
    graph.nodes[still_row.id] = _claimed_node(still_row, _values(world.ROWS[1]))
    assert not connector._property_read.read
    connector._set_row_values(moved, moved_page)
    connector._set_row_values(still_row, world.ROWS[1])
    _route_claims_to(connector, graph)
    assert await connector._write_row_values([moved, still_row])
    assert SOURCE_ATTRIBUTES not in graph.nodes[as_row.id] and chunk_is_current(graph.nodes[as_row.id], 1)
    assert graph.nodes[still_row.id][SOURCE_ATTRIBUTES] == encode_map(_values(world.ROWS[1])), \
        "a row's unread values are not written as none"


async def _scope_type_gen(config: InMemoryConfigService) -> int:
    return await GenerationalCatalogStore(config).type_gen("org-1", CONNECTOR_ID)


def _moved_out(row: dict[str, Any], graph: _ClaimGraph, gen: int) -> tuple[WebpageRecord, dict[str, Any]]:
    """A row whose claims were read at its upsert's version under type generation ``gen``, and the page it is now:
    moved to the workspace with its last_edited_time kept."""
    as_row = _row_record(row)
    graph.nodes[as_row.id] = {**_claimed_node(as_row, _values(row)),
                              VALUES_AS_OF: encode_map({"1": CAPPED, gen_entry(1): gen})}
    moved_page = {**row, "parent": {"type": "workspace", "workspace": True}}
    moved = _row_record(moved_page)
    moved.id = as_row.id
    return moved, moved_page


async def test_a_clear_while_the_definitions_are_unread_carries_the_scopes_type_generation(writing: None) -> None:
    """A run whose definitions pass stopped short still clears a former row. Stamped 0, the clear loses to the claims
    it must remove (the same version, read under a later generation) and reports success while they stay current."""
    connector, config = _connector([_search_answer(world.DATA_SOURCES[:1], incomplete=True)])
    await _synced_catalog(config)
    gen = await _scope_type_gen(config)
    assert gen > 0
    await connector._load_property_definitions()
    assert not connector._property_read.read
    graph = _ClaimGraph({})
    moved, moved_page = _moved_out(world.ROWS[0], graph, gen)
    connector._set_row_values(moved, moved_page)
    _route_claims_to(connector, graph)
    assert await connector._write_row_values([moved])
    node = graph.nodes[moved.id]
    assert SOURCE_ATTRIBUTES not in node, "the former row's values are gone"
    assert decode_map(node, VALUES_AS_OF) == {"1": CAPPED, gen_entry(1): gen}


async def test_a_clear_is_not_written_while_the_scopes_type_generation_is_unread(
        writing: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """With neither the definitions nor the type generation read, a clear has no number to carry: it is not written
    and the save answers False. Its revision may not move again, so the page is saved as unread for the walk to read
    it again; otherwise the former row's values would stay current."""
    connector, config = _connector([_search_answer(world.DATA_SOURCES[:1], incomplete=True)])
    await _synced_catalog(config)
    gen = await _scope_type_gen(config)
    monkeypatch.setattr(GenerationalCatalogStore, "type_gen", AsyncMock(side_effect=RuntimeError("store down")))
    await connector._load_property_definitions()
    graph = _ClaimGraph({})
    moved, moved_page = _moved_out(world.ROWS[0], graph, gen)
    before = dict(graph.nodes[moved.id])
    connector._set_row_values(moved, moved_page)
    _route_claims_to(connector, graph)
    connector.data_entities_processor.batch_update_nodes = AsyncMock(return_value=True)
    assert not await connector._write_row_values([moved])
    assert graph.nodes[moved.id] == before
    nodes = connector.data_entities_processor.batch_update_nodes.await_args.args[0]
    assert [n["_key"] for n in nodes] == [moved.id]
    assert _is_unread(nodes[0]["externalRevisionId"]) and _is_unread(moved.external_revision_id)


def _retyped_data_sources() -> list[dict[str, Any]]:
    """The data sources with Estimate (a number) turned into a URL: a catalog save that raises the type generation."""
    data_sources = copy.deepcopy(world.DATA_SOURCES)
    estimate = data_sources[0]["properties"]["Estimate"]
    estimate.pop("number")
    estimate.update(type="url", url={})
    return data_sources


@pytest.mark.parametrize("row_changed", [True, False], ids=["changed_row", "unchanged_row"])
async def test_a_reindex_stamps_values_with_the_generation_of_the_definitions_it_parsed_them_with(
        writing: None, monkeypatch: pytest.MonkeyPatch, row_changed: bool) -> None:
    """A sync on the same instance saves a retype while a reindex has a page in hand. The page's values were parsed
    under the old definitions; stamped with the new generation they would read as current under the new type."""
    connector, config = _connector([_search_answer(world.DATA_SOURCES), _search_answer(_retyped_data_sources())])
    await connector._load_property_definitions()
    gen = await _scope_type_gen(config)
    row = world.ROWS[0]
    graph = _ClaimGraph({})
    if row_changed:
        stored, _fresh = _reindexing(connector, monkeypatch)
        _route_claims_to(connector, graph)
        graph.nodes[stored.id] = _claimed_node(stored, _values(row), version=EDITED)
    else:
        stored = _unchanged_reindex(connector, monkeypatch, row, graph, lambda r: _claimed_node(r, _stale_values(row)))
    page = connector._get_fresh_datasource.return_value.retrieve_page.return_value

    async def fetched_while_a_sync_saves_a_retype(_page_id: str) -> Any:  # noqa: ANN401
        await connector._load_property_definitions()
        return page
    connector._get_fresh_datasource.return_value.retrieve_page = AsyncMock(
        side_effect=fetched_while_a_sync_saves_a_retype)
    await connector.reindex_records([stored])
    assert await _scope_type_gen(config) == gen + 1, "the sync saved a retype"
    assert decode_map(graph.nodes[stored.id], VALUES_AS_OF)[gen_entry(1)] == gen


async def test_a_failed_claim_write_answers_false(writing: None) -> None:
    connector, _ = _connector([_search_answer(world.DATA_SOURCES)])
    await connector._load_property_definitions()
    connector.data_entities_processor.data_store_provider.write_claim_chunk.side_effect = RuntimeError("down")
    record = _row_record(world.ROWS[0])
    connector._set_row_values(record, world.ROWS[0])
    assert not await connector._write_row_values([record])


async def test_a_walk_batch_whose_claims_were_not_written_holds_the_checkpoint(writing: None) -> None:
    """Its rows are saved at a new version without claims, so their values read as unknown. An unedited row is read
    again only from behind the checkpoint: moved past it, the values would stay unknown until the row is edited."""
    from tests.unit.connectors.sources.test_notion_connector_sync_reconcile import (
        _connector_with,
        _page,
        _search,
    )

    ds = MagicMock()
    ds.search = AsyncMock(return_value=_search([_page("a", "2026-01-02T10:00:00.000Z"),
                                                _page("b", "2026-01-01T10:00:00.000Z")]))
    conn = _connector_with(ds)
    conn._save_content_records = AsyncMock(return_value=False)
    await conn._sync_objects_by_type("page")
    conn.pages_sync_point.update_sync_point.assert_awaited_once()
    assert conn.pages_sync_point.update_sync_point.await_args.args[1] == {"last_sync_time": "2026-01-01T10:00:00.000Z"}

    conn = _connector_with(ds)
    conn._save_content_records = AsyncMock(return_value=True)
    await conn._sync_objects_by_type("page")
    assert conn.pages_sync_point.update_sync_point.await_args.args[1] == {"last_sync_time": "2026-01-02T10:00:00.000Z"}


async def test_a_reindex_keeps_the_definitions_a_sync_already_read(
        writing: None, monkeypatch: pytest.MonkeyPatch) -> None:
    connector, _ = _connector([_search_answer(world.DATA_SOURCES)])
    await connector._load_property_definitions()
    stored, _fresh = _reindexing(connector, monkeypatch)
    await connector.reindex_records([stored])
    assert connector._get_fresh_datasource.return_value.search.await_count == 1


async def test_a_promoted_placeholder_row_writes_its_version_and_claims(writing: None) -> None:
    connector, _ = _connector([_search_answer(world.DATA_SOURCES)])
    await connector._load_property_definitions()
    page = world.ROWS[0]
    stub = _row_record(page)
    promoted = _row_record(page, revision="2026-02-01T00:00:00.000Z")
    connector._transform_to_webpage_record = AsyncMock(return_value=promoted)
    connector._with_user_grants = AsyncMock(side_effect=lambda rows, _connection: rows)
    connector.data_entities_processor.on_new_records = AsyncMock()
    await connector._materialize_placeholder(stub, page)
    assert promoted.source_version == CAPPED and promoted.source_attributes == _values(page)
    write = connector.data_entities_processor.data_store_provider.write_claim_chunk
    assert [r.record_id for r in write.await_args.args[3]] == [stub.id]


async def test_a_run_reset_forgets_the_last_runs_properties(writing: None) -> None:
    """A run that never reads properties (a switch to per-user mode) must not write with the last run's."""
    connector, _ = _connector([_search_answer(world.DATA_SOURCES)])
    await connector._load_property_definitions()
    connector._forget_last_run()
    assert not connector._property_read.read and not connector._property_read.defs.definitions


async def test_a_failed_claim_write_keeps_coverage_out_of_indexed(writing: None) -> None:
    connector, config = _connector([_search_answer(world.DATA_SOURCES)])
    await connector._load_property_definitions()
    connector.data_entities_processor.data_store_provider.write_claim_chunk.side_effect = RuntimeError("down")
    record = _row_record(world.ROWS[0])
    connector._set_row_values(record, world.ROWS[0])
    await connector._write_row_values([record])
    await connector._record_property_coverage()
    coverage = await CoverageStore(config).load_stored("org-1", CONNECTOR_ID)
    assert "indexed" not in coverage.values()


async def test_an_incremental_walk_adds_no_indexed_key(writing: None) -> None:
    connector, config = _connector([_search_answer(world.DATA_SOURCES)])
    await connector._load_property_definitions()
    connector._sync_incomplete = True
    await connector._record_property_coverage()
    coverage = await CoverageStore(config).load_stored("org-1", CONNECTOR_ID)
    assert "indexed" not in coverage.values()


def _retrieved(status: int, body: dict[str, Any] | None = None) -> SimpleNamespace:
    return SimpleNamespace(success=status == 200, error=None if status == 200 else "x",
                           data=SimpleNamespace(status=status, json=lambda: body or {}))


async def _walk_missing_deals(answer: Any) -> tuple[NotionConnector, InMemoryConfigService]:  # noqa: ANN401
    """The stored catalog holds both data sources; this walk returns only Tasks; Deals is read by id and answers
    ``answer``."""
    connector, config = _connector([_search_answer(world.DATA_SOURCES[:1])])
    await GenerationalCatalogStore(config).save_scope(
        "org-1", CONNECTOR_ID, _kit().definitions(world.DEFINITIONS).definitions)
    retrieve = AsyncMock(side_effect=answer if isinstance(answer, Exception) else [answer])
    connector._get_fresh_datasource.return_value.retrieve_data_source_by_id = retrieve
    await connector._load_property_definitions()
    return connector, config


def _deals_keys(stored: Any) -> set[str]:  # noqa: ANN401
    return {d.key for d in stored if world.DS_DEALS in d.key}


async def test_a_data_source_a_walk_missed_keeps_its_properties_while_notion_still_serves_it(writing: None) -> None:
    connector, config = await _walk_missing_deals(_retrieved(200, world.DATA_SOURCES[1]))
    connector._get_fresh_datasource.return_value.retrieve_data_source_by_id.assert_awaited_once_with(world.DS_DEALS)
    assert connector._property_read.read
    stored = await GenerationalCatalogStore(config).load_scope("org-1", CONNECTOR_ID)
    assert {d.key for d in stored} == {d.key for d in _kit().definitions(world.DEFINITIONS).definitions}
    assert _deals_keys(stored)


async def test_a_data_source_notion_answers_404_for_is_dropped(writing: None) -> None:
    connector, config = await _walk_missing_deals(_retrieved(404, {"object": "error", "code": "object_not_found"}))
    assert connector._property_read.read
    stored = await GenerationalCatalogStore(config).load_scope("org-1", CONNECTOR_ID)
    assert not _deals_keys(stored)
    assert any(world.DS_TASKS in d.key for d in stored)


@pytest.mark.parametrize("answer", [
    _retrieved(500), _retrieved(429), SimpleNamespace(success=False, error="timeout", data=None),
    _retrieved(200, {"object": "data_source", "id": world.DS_DEALS}),
], ids=["server_error", "rate_limited", "transport", "no_schema"])
async def test_a_data_source_that_cannot_be_confirmed_leaves_the_catalog_as_stored(
        writing: None, answer: Any) -> None:  # noqa: ANN401
    connector, config = await _walk_missing_deals(answer)
    assert not connector._property_read.read
    stored = await GenerationalCatalogStore(config).load_scope("org-1", CONNECTOR_ID)
    assert len(stored) == len(world.ATTRIBUTE_IDS) and _deals_keys(stored)


async def test_an_unauthorized_confirmation_raises_for_the_token_refresh(writing: None) -> None:
    with pytest.raises(Exception, match="401"):
        await _walk_missing_deals(_retrieved(401))


async def test_a_run_without_properties_stores_only_the_version_read(writing: None) -> None:
    connector, _ = _connector([_search_answer(world.DATA_SOURCES[:1], incomplete=True)])
    await connector._load_property_definitions()
    record = _row_record(world.ROWS[0])
    connector._set_row_values(record, world.ROWS[0])
    assert record.source_attributes == {} and record.source_version == CAPPED


# ---------------------------------------------------------------- declaration and guards

#: The last Notion-Version whose search and data source query answers hold every page property. From 2026-12-01 they
#: hold "only the title in each page's properties unless you pass filter_properties"
#: (https://developers.notion.com/guides/get-started/upgrade-guide-2026-12-01).
_LAST_FULL_PROPERTY_VERSION = "2026-03-11"


def _page_walk_passes_filter_properties(source: str) -> bool:
    """Whether every Search call of the page walk passes ``filter_properties``. It is a query parameter of Search, not a
    body field (https://developers.notion.com/reference/post-search), so the client takes it as a keyword argument."""
    walk = next((node for node in ast.walk(ast.parse(source))
                 if isinstance(node, ast.AsyncFunctionDef) and node.name == "_sync_objects_by_type"), None)
    calls = [node for node in ast.walk(walk) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Attribute) and node.func.attr == "search"] if walk else []
    return bool(calls) and all(any(k.arg == "filter_properties" for k in call.keywords) for call in calls)


def test_the_filter_properties_guard_reads_the_walks_search_call() -> None:
    planted = (
        "class C:\n"
        "    async def _sync_objects_by_type(self, object_type):\n"
        "        log('pass \"filter_properties\" before a version bump')\n"
        "        return await datasource.search(request_body={})\n"
    )
    assert not _page_walk_passes_filter_properties(planted), "a literal outside the walk's Search call satisfied it"
    assert _page_walk_passes_filter_properties(planted.replace(
        "search(request_body={})", "search(request_body={}, filter_properties=['title'])"))
    assert not _page_walk_passes_filter_properties("async def other():\n    await d.search(filter_properties=[])\n")


def test_a_notion_version_bump_past_full_page_properties_needs_filter_properties() -> None:
    """Row values come from the page objects of the walk. On a version that returns only the title there, every row
    would be written with an empty value set, read as cleared, unless the walk passes ``filter_properties``."""
    root = Path(__file__).resolve().parents[4]
    pinned = {path: set(re.findall(pattern, (root / path).read_text())) for path, pattern in (
        ("app/sources/client/notion/notion.py", r'"(\d{4}-\d\d-\d\d)"'),
        ("app/utils/oauth_config.py", r'"notion_version"\] = "(\d{4}-\d\d-\d\d)"'))}
    assert all(pinned.values()), "a pinned Notion-Version moved: update this guard to read it"
    newer = {v for versions in pinned.values() for v in versions if v > _LAST_FULL_PROPERTY_VERSION}
    walk = (root / "app/connectors/sources/notion/connector.py").read_text()
    assert not newer or _page_walk_passes_filter_properties(walk), (
        f"Notion-Version {sorted(newer)} returns only the title in search and query page results: pass "
        "filter_properties (raw property ids, title included) in the page walk before bumping it")


def test_the_declaration_validates_and_names_no_property() -> None:
    text = NOTION_DECLARATION.validate()
    assert NotionConnector.connector_declaration(MagicMock()) is NOTION_DECLARATION
    for d in world.DEFINITIONS:
        assert f'"{d["name"]}"' not in text


def _notion_in_code(text: str) -> set[str]:
    """Names, imports and non-docstring strings that mention Notion; docstrings may cite it as an example."""
    tree = ast.parse(text)
    docstrings = {id(n.body[0].value) for n in ast.walk(tree)
                  if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.body
                  and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            words = [node.id]
        elif isinstance(node, ast.Attribute):
            words = [node.attr]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            words = [a.name for a in node.names] + ([node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            words = [node.value]
        else:
            continue
        found.update(w for w in words if "notion" in w.lower())
    return found


def test_the_attribute_engine_names_no_notion() -> None:
    offenders = {str(path): sorted(found) for root in SHARED for path in _modules(root)
                 if (found := _notion_in_code(path.read_text(encoding="utf-8"))
                     | (connector_branches(path.read_text(encoding="utf-8")) & {"Connectors.NOTION", "'NOTION'"}))}
    assert not offenders


def test_the_notion_guard_catches_a_planted_branch() -> None:
    planted = 'def f(d):\n    """Notion is fine here."""\n    return d == "NOTION" or d.notion_id\n'
    assert _notion_in_code(planted) == {"NOTION", "notion_id"}
