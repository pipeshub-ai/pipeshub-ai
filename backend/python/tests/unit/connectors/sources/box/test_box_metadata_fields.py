"""Box item fields and metadata template fields as catalog attributes: the map, the listing's fields, each item's
values, the definitions pass, coverage, and the record a walk writes."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.box import metadata_fields
from app.connectors.sources.box.attributes import BoxAttributes
from app.connectors.sources.box.connector import BoxConnector, item_fields
from app.models import entities
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.claims import Unreadable, encode_map, unreadable
from app.modules.attributes.coverage import BUILDING, INDEXED, CoverageStore
from app.modules.attributes.definition import AttributeType, Cardinality, Visibility
from app.modules.retrieval.attribute_key_scope import in_key_scope
from app.sources.client.box.box import BoxResponse
from tests.support.in_memory_config import InMemoryConfigService

CONN = "box-1"
ORG = "org-box"
SCOPE = "enterprise_4242"


def _template(key: str, fields: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"type": "metadata_template", "id": f"tpl-{key}", "scope": SCOPE, "templateKey": key,
            "displayName": key.title(), "hidden": False, "fields": fields, **extra}


CONTRACT = _template("contract", [
    {"id": "f-stage", "type": "enum", "key": "stage", "displayName": "Stage",
     "options": [{"id": "o1", "key": "Draft"}, {"id": "o2", "key": "Signed"}]},
    {"id": "f-regions", "type": "multiSelect", "key": "regions", "displayName": "Regions",
     "options": [{"id": "o3", "key": "EMEA"}, {"id": "o4", "key": "APAC"}]},
    {"id": "f-amount", "type": "float", "key": "amount", "displayName": "Amount"},
    {"id": "f-signed", "type": "date", "key": "signedOn", "displayName": "Signed on"},
    {"id": "f-party", "type": "string", "key": "party", "displayName": "Party"},
    {"id": "f-topic", "type": "taxonomy", "key": "topic", "displayName": "Topic",
     "taxonomyKey": "topics", "optionsRules": {"multiSelect": True, "selectableLevels": [1, 2]}},
])
INVOICE = _template("invoice", [{"id": "f-number", "type": "string", "key": "number", "displayName": "Number"}])
ZEBRA = _template("zebra", [{"id": "f-stripe", "type": "string", "key": "stripe", "displayName": "Stripe"}])
CLASSIFICATION = _template("securityClassification-6VMVochwUWo", [
    {"id": "f-cls", "type": "enum", "key": "Box__Security__Classification__Key", "displayName": "Classification"}])
GLOBAL = {**_template("properties", [{"id": "f-g", "type": "string", "key": "k", "displayName": "K"}]), "scope": "global"}


def _definitions(*templates: dict[str, Any]) -> list[dict[str, Any]]:
    return [*metadata_fields.item_definitions(), *metadata_fields.template_definitions(templates)]


def _found(*templates: dict[str, Any]) -> Any:  # noqa: ANN401
    definitions = _definitions(*templates)
    kit = metadata_fields.attribute_kit_for(CONN, Connectors.BOX.value, metadata_fields.template_places(definitions))
    return kit.definitions(definitions)


def _by_key(found: Any) -> dict[str, Any]:  # noqa: ANN401
    return {d.key: d for d in found.definitions}


# ------------------------------------------------------------------------------------------------- the map

def test_item_fields_are_open_to_the_item_s_readers_and_keyed_under_item() -> None:
    by_key = _by_key(_found())
    assert set(by_key) == {f"{CONN}/item:tags", f"{CONN}/item:classification", f"{CONN}/item:shared_link_access"}
    assert {d.visibility for d in by_key.values()} == {Visibility.RECORD}
    assert by_key[f"{CONN}/item:tags"].cardinality is Cardinality.MANY
    assert [v for v, _ in by_key[f"{CONN}/item:shared_link_access"].enum_values] == ["open", "company", "collaborators"]


@pytest.mark.parametrize(("field_id", "type_", "cardinality"), [
    ("f-stage", AttributeType.ENUM, Cardinality.ONE),
    ("f-regions", AttributeType.ENUM, Cardinality.MANY),
    ("f-amount", AttributeType.NUMBER, Cardinality.ONE),
    ("f-signed", AttributeType.DATE, Cardinality.ONE),
    ("f-party", AttributeType.KEYWORD, Cardinality.ONE),
    ("f-topic", AttributeType.KEYWORD, Cardinality.MANY),
])
def test_each_template_field_type_maps_to_its_value_kind(field_id: str, type_: AttributeType,
                                                         cardinality: Cardinality) -> None:
    definition = _by_key(_found(CONTRACT))[f"{CONN}/{SCOPE}.contract:{field_id}"]
    assert (definition.type, definition.cardinality) == (type_, cardinality)


def test_a_template_field_is_keyed_by_its_id_labelled_by_its_name_and_aliased_by_its_key() -> None:
    definition = _by_key(_found(CONTRACT))[f"{CONN}/{SCOPE}.contract:f-signed"]
    assert definition.label == "Signed on"
    assert definition.aliases == ("signedOn",)
    renamed = _template("contract", [{**CONTRACT["fields"][3], "key": "signedAt", "displayName": "Signed at"}])
    assert f"{CONN}/{SCOPE}.contract:f-signed" in _by_key(_found(renamed))


def test_every_template_field_is_restricted_until_field_grants_exist() -> None:
    found = _found(CONTRACT)
    assert {d.visibility for d in found.definitions if ":f-" in d.key} == {Visibility.RESTRICTED}


def test_enum_options_are_the_option_keys_an_instance_holds() -> None:
    definition = _by_key(_found(CONTRACT))[f"{CONN}/{SCOPE}.contract:f-stage"]
    assert definition.enum_values == (("Draft", "Draft"), ("Signed", "Signed"))


def test_classification_and_global_templates_are_not_attributes() -> None:
    assert metadata_fields.template_definitions([CLASSIFICATION, GLOBAL]) == []


def test_a_template_whose_field_list_is_unreadable_refuses_the_pass() -> None:
    with pytest.raises(ValueError):
        metadata_fields.template_definitions([{**CONTRACT, "fields": "oops"}])


def test_a_box_key_applies_to_files_and_folders_of_the_connector_only() -> None:
    key = f"{CONN}/{SCOPE}.contract:f-stage"
    assert in_key_scope(Connectors.BOX.value, key, {"recordType": "FILE"})
    assert not in_key_scope(Connectors.BOX.value, key, {"recordType": "COMMENT"})


# ------------------------------------------------------------------------------------------------- values

def _values(entry: dict[str, Any], *templates: dict[str, Any]) -> dict[str, Any]:
    found = _found(*templates)
    fields = metadata_fields.item_values(entry)
    assert fields is not None
    by_id = {d["id"]: d for d in metadata_fields.template_definitions(templates)}
    listed = BoxAttributes._listed_templates(found.fetched, by_id)
    fields = {**fields, **metadata_fields.template_values(entry, listed)}
    return metadata_fields.attribute_kit_for(CONN, Connectors.BOX.value).values(fields, found.fetched)


def test_an_entry_read_without_the_fields_keeps_what_the_record_holds() -> None:
    assert metadata_fields.item_values({"type": "file", "id": "1"}) is None


def test_tags_classification_and_link_access_are_read_from_the_listing() -> None:
    entry = {"tags": ["q3", "legal"], "classification": {"name": "Confidential", "color": "#f00"},
             "shared_link": {"access": "Company", "url": "https://example.invalid/s/x"}}
    assert _values(entry) == {f"{CONN}/item:tags": ["q3", "legal"], f"{CONN}/item:classification": "Confidential",
                              f"{CONN}/item:shared_link_access": "company"}


def test_a_null_classification_or_link_dropped_by_the_sdk_is_none_applied() -> None:
    assert _values({"tags": []}) == {}


def test_an_unreadable_link_is_stored_as_unreadable_never_as_none() -> None:
    assert _values({"tags": [], "shared_link": {"url": "x"}}) == {
        f"{CONN}/item:shared_link_access": unreadable(Unreadable.READ_FAILED)}


def test_an_instance_s_values_are_stored_by_field_id() -> None:
    entry = {"tags": [], "metadata": {SCOPE: {"contract": {
        "$id": "i1", "$template": "contract", "stage": "Signed", "regions": ["EMEA", "APAC"], "amount": 1250.5,
        "signedOn": "2026-11-03T00:00:00.000Z", "party": "Example Works", "topic": ["node-1", {"id": "node-2"}],
    }}}}
    assert _values(entry, CONTRACT) == {
        f"{CONN}/{SCOPE}.contract:f-stage": "Signed",
        f"{CONN}/{SCOPE}.contract:f-regions": ["EMEA", "APAC"],
        f"{CONN}/{SCOPE}.contract:f-amount": 1250.5,
        f"{CONN}/{SCOPE}.contract:f-signed": "2026-11-03",
        f"{CONN}/{SCOPE}.contract:f-party": "Example Works",
        f"{CONN}/{SCOPE}.contract:f-topic": ["node-1", "node-2"],
    }


def test_a_date_with_a_time_of_day_keeps_its_time() -> None:
    entry = {"tags": [], "metadata": {SCOPE: {"contract": {"signedOn": "2026-11-03T09:30:00.000Z"}}}}
    assert _values(entry, CONTRACT) == {f"{CONN}/{SCOPE}.contract:f-signed": "2026-11-03T09:30:00.000Z"}


def test_an_item_without_an_instance_holds_no_template_value() -> None:
    assert _values({"tags": [], "metadata": {SCOPE: {}}}, CONTRACT) == {}
    assert _values({"tags": []}, CONTRACT) == {}


def test_an_instance_that_is_not_an_object_is_unreadable() -> None:
    values = _values({"tags": [], "metadata": {SCOPE: {"contract": "oops"}}}, CONTRACT)
    assert len(values) == len(CONTRACT["fields"])
    assert all(v == unreadable(Unreadable.READ_FAILED) for v in values.values())


def test_a_boolean_is_no_template_value() -> None:
    entry = {"tags": [], "metadata": {SCOPE: {"contract": {"amount": True}}}}
    assert _values(entry, CONTRACT) == {f"{CONN}/{SCOPE}.contract:f-amount": unreadable(Unreadable.READ_FAILED)}


# ------------------------------------------------------------------------------------------------- the listing

def test_a_listing_carries_every_item_field_and_at_most_two_templates() -> None:
    templates = (ZEBRA, INVOICE, CONTRACT)
    found = _found(*templates)
    by_id = {d["id"]: d for d in metadata_fields.template_definitions(templates)}
    kept = BoxAttributes.within_listing(found.fetched, by_id)
    assert {"tags", "classification", "shared_link_access"} <= set(kept)
    assert set(BoxAttributes._listed_templates(kept, by_id)) == {f"{SCOPE}.contract", f"{SCOPE}.invoice"}
    assert "f-stripe" not in kept


# ------------------------------------------------------------------------------------------------- the sync

class _Templates:
    def __init__(self, pages: list[list[dict[str, Any]]], *, failing: bool = False) -> None:
        self.pages, self.failing, self.asked = pages, failing, 0

    async def metadata_templates_get_enterprise_templates(self, *, marker: str | None = None,
                                                          limit: int | None = None) -> BoxResponse:
        self.asked += 1
        if self.failing:
            return BoxResponse(success=False, error="HTTP 503")
        index = int(marker or 0)
        nxt = str(index + 1) if index + 1 < len(self.pages) else None
        return BoxResponse(success=True, data={"entries": self.pages[index], "next_marker": nxt, "limit": limit})


class _Connector(SimpleNamespace):
    """A stand-in connector a weak reference can name, as the real one can."""


def _sync(templates: _Templates) -> BoxAttributes:
    connector = _Connector(
        connector_id=CONN, connector_name=Connectors.BOX, config_service=InMemoryConfigService(),
        data_entities_processor=SimpleNamespace(org_id=ORG), data_source=templates,
        logger=logging.getLogger("test.box.attributes"), _to_dict=lambda obj: obj if isinstance(obj, dict) else {},
    )
    attributes = BoxAttributes(connector)
    attributes.keep = connector  # the test holds the connector, as the platform does
    return attributes


@pytest.fixture
def values_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.BOX}))


class TestDefinitionsPass:
    async def test_while_values_are_not_written_nothing_is_asked_of_box(self) -> None:
        templates = _Templates([[CONTRACT]])
        attributes = _sync(templates)
        await attributes.load()
        assert templates.asked == 0
        assert attributes.listing_fields() == ()
        assert attributes.values({"tags": ["x"]}) is None

    async def test_every_page_of_templates_is_registered_with_the_item_fields(self, values_on) -> None:
        templates = _Templates([[CONTRACT], [INVOICE, CLASSIFICATION]])
        attributes = _sync(templates)
        await attributes.load()
        stored = await GenerationalCatalogStore(attributes.c.config_service).load(ORG)
        assert templates.asked == 2
        assert {d.key for d in stored} >= {f"{CONN}/item:tags", f"{CONN}/{SCOPE}.contract:f-stage",
                                           f"{CONN}/{SCOPE}.invoice:f-number"}
        assert attributes.listing_fields() == (
            "tags", "classification", f"metadata.{SCOPE}.contract", f"metadata.{SCOPE}.invoice")

    async def test_one_unread_page_saves_nothing_and_asks_for_no_field(self, values_on) -> None:
        attributes = _sync(_Templates([[CONTRACT]], failing=True))
        await attributes.load()
        assert await GenerationalCatalogStore(attributes.c.config_service).load(ORG) == []
        assert attributes.listing_fields() == ()
        assert attributes.values({"tags": ["x"]}) is None

    async def test_the_pass_runs_once_a_run(self, values_on) -> None:
        templates = _Templates([[CONTRACT]])
        attributes = _sync(templates)
        await attributes.load()
        await attributes.load()
        assert templates.asked == 1
        attributes.reset()
        await attributes.load()
        assert templates.asked == 2


class TestCoverage:
    async def _states(self, *, complete: bool, templates: tuple[dict[str, Any], ...] = (CONTRACT,)) -> dict[str, str]:
        attributes = _sync(_Templates([list(templates)]))
        await attributes.load()
        await attributes.finish(complete=complete)
        return await CoverageStore(attributes.c.config_service).load(ORG, CONN)

    async def test_the_listed_keys_are_indexed_after_a_complete_walk(self, values_on) -> None:
        assert set((await self._states(complete=True)).values()) == {INDEXED}

    async def test_an_incremental_run_earns_no_indexed(self, values_on) -> None:
        assert set((await self._states(complete=False)).values()) == {BUILDING}

    async def test_a_template_past_the_listing_s_two_is_never_indexed(self, values_on) -> None:
        states = await self._states(complete=True, templates=(CONTRACT, INVOICE, ZEBRA))
        assert states[f"{CONN}/{SCOPE}.zebra:f-stripe"] != INDEXED
        assert states[f"{CONN}/{SCOPE}.invoice:f-number"] == INDEXED

    async def test_no_coverage_is_written_while_values_are_off(self) -> None:
        assert await self._states(complete=True) == {}


# ------------------------------------------------------------------------------------------------- the connector

@pytest.fixture()
def box_connector() -> BoxConnector:
    processor = MagicMock()
    processor.org_id = ORG
    processor.get_record_by_external_id = AsyncMock(return_value=None)
    processor.skips_permission_writes = AsyncMock(return_value=False)
    with patch("app.connectors.sources.box.connector.BoxApp"):
        connector = BoxConnector(
            logger=logging.getLogger("test.box.attributes"), data_entities_processor=processor,
            data_store_provider=MagicMock(), config_service=InMemoryConfigService(), connector_id=CONN,
            scope="personal", created_by="test-user-id",
        )
    connector.sync_filters = FilterCollection()
    connector._cached_date_filters = (None, None, None, None)
    connector._get_permissions = AsyncMock(return_value=[])
    # The rest of the data source is the connector's own business here; only the template list is read.
    connector.data_source = MagicMock()
    connector.data_source.metadata_templates_get_enterprise_templates = (
        _Templates([[CONTRACT]]).metadata_templates_get_enterprise_templates)
    return connector


FILE_ENTRY = {
    "type": "file", "id": "1234567", "name": "plan.docx", "size": 2048, "etag": "3",
    "created_at": "2026-01-01T10:00:00-08:00", "modified_at": "2026-02-01T10:00:00-08:00",
    "path_collection": {"total_count": 1, "entries": [{"type": "folder", "id": "0", "name": "All Files"}]},
    "owned_by": {"type": "user", "id": "333", "name": "Olga Owner", "login": "olga@example.invalid"},
    "tags": ["q3"], "metadata": {SCOPE: {"contract": {"stage": "Draft"}}},
}


async def _write(connector: BoxConnector, entry: dict[str, Any]) -> Any:  # noqa: ANN401
    update = await connector._process_box_entry(entry, "333", "olga@example.invalid", "rg-1", ds=connector.data_source)
    return update.record


async def test_a_listing_asks_for_the_attribute_fields_once_they_are_loaded(box_connector, values_on) -> None:
    assert box_connector.listing_fields() == item_fields()
    box_connector._start_run()
    await box_connector._attributes.load()
    assert box_connector.listing_fields() == ",".join(
        [item_fields(), "tags", "classification", f"metadata.{SCOPE}.contract"])


async def test_a_record_a_listing_wrote_carries_its_values(box_connector, values_on) -> None:
    box_connector._start_run()
    await box_connector._attributes.load()
    record = await _write(box_connector, FILE_ENTRY)
    expected = {f"{CONN}/item:tags": ["q3"], f"{CONN}/{SCOPE}.contract:f-stage": "Draft"}
    assert record.source_attributes == expected
    assert record.to_arango_base_record()["sourceAttributes"] == encode_map(expected)


async def test_a_record_read_without_the_fields_keeps_what_it_holds(box_connector, values_on) -> None:
    box_connector._start_run()
    await box_connector._attributes.load()
    entry = {k: v for k, v in FILE_ENTRY.items() if k not in ("tags", "metadata")}
    record = await _write(box_connector, entry)
    assert record.source_attributes is None
    assert "sourceAttributes" not in record.to_arango_base_record()


async def test_nothing_is_written_while_values_are_off(box_connector) -> None:
    box_connector._start_run()
    await box_connector._attributes.load()
    assert (await _write(box_connector, FILE_ENTRY)).source_attributes is None
