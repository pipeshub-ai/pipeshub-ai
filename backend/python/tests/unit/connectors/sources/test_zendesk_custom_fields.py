"""Zendesk ticket custom fields as catalog attributes: the map, the paged definitions pass, values from the export page,
the claim write, coverage, fail-closed visibility on the query side, and the declaration.

The adapter's shared checks (complete definitions, renames, coverage, hidden twin on the catalog and index documents)
run in ``tests/unit/connectors/attributes`` through its conformance case.
"""

# ruff: noqa: F811 - the connector fixtures are imported from the connector's suite and taken as arguments

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.attributes.kit import AttributeKit, source_field_id
from app.connectors.sources.atlassian.jira.custom_attributes import (
    SOURCE as JIRA_SOURCE,
)
from app.connectors.sources.zendesk import custom_fields
from app.connectors.sources.zendesk.connector import ZendeskAuthError
from app.connectors.sources.zendesk.custom_fields import END_USER, SOURCE, STAFF
from app.connectors.sources.zendesk.declaration import (
    ZENDESK_DECLARATION,
    ZENDESK_DUE_DECLARATION,
)
from app.models import entities
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.claims import encode_map
from app.modules.attributes.coverage import BUILDING, INDEXED, CoverageStore
from app.modules.attributes.definition import (
    AttributeType,
    Cardinality,
    DefinitionStatus,
    Visibility,
)
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query import engine
from app.services.graph_db import attr_rev
from tests.support.in_memory_config import InMemoryConfigService
from tests.unit.connectors.attributes import zendesk_world
from tests.unit.connectors.sources.test_zendesk_connector import (  # noqa: F401 - fixtures
    _make_response,
    mock_config_service,
    mock_data_entities_processor,
    mock_data_store_provider,
    mock_logger,
    mock_tx_store,
    zendesk_connector,
)
from tests.unit.modules.retrieval.test_record_query_attributes import (
    CONTEXT,
    NOW,
    FakeProvider,
    q,
)
from tests.unit.modules.retrieval.test_record_query_attributes import (
    readable as readable,
)

CONN = "zd-conn-1"
ORG = "org-zd-1"
#: What the connector registers: the account's custom fields and the built-in values it adds to every pass.
CONNECTOR_IDS = zendesk_world.ATTRIBUTE_IDS | frozenset(custom_fields.BUILTIN_SPECS)


def _key(field_id: str) -> str:
    return f"{CONN}/{field_id}"


def _defs(fields: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    found = AttributeKit(SOURCE, CONN, "ZENDESK").definitions(fields or zendesk_world.TICKET_FIELDS)
    return {source_field_id(d): d for d in found.definitions}


# ---------------------------------------------------------------------------------------------------- the catalog map

class TestCatalogMap:
    def test_each_custom_type_maps_to_its_value_kind_and_the_rest_are_not_attributes(self) -> None:
        defs = _defs()
        assert set(defs) == zendesk_world.ATTRIBUTE_IDS
        assert {fid: (d.type, d.cardinality) for fid, d in defs.items()} == {
            "360001": (AttributeType.ENUM, Cardinality.ONE), "360002": (AttributeType.ENUM, Cardinality.ONE),
            "360003": (AttributeType.ENUM, Cardinality.MANY), "360004": (AttributeType.NUMBER, Cardinality.ONE),
            "360005": (AttributeType.NUMBER, Cardinality.ONE), "360006": (AttributeType.BOOL, Cardinality.ONE),
            "360007": (AttributeType.DATE, Cardinality.ONE), "360008": (AttributeType.KEYWORD, Cardinality.ONE),
            "360012": (AttributeType.ENUM, Cardinality.ONE), "360013": (AttributeType.KEYWORD, Cardinality.ONE),
        }
        # Long text, a card fragment, a lookup and the system fields never become filters.
        assert not {"1", "2", "3", "360009", "360010", "360011"} & set(defs)

    def test_the_key_is_the_field_id_and_titles_are_label_and_aliases(self) -> None:
        defs = _defs()
        region, staff_region = defs["360001"], defs["360002"]
        assert (region.key, staff_region.key) == (_key("360001"), _key("360002"))
        assert region.label == staff_region.label == "Region"
        # The dynamic content placeholder is not a name of the field.
        assert region.aliases == ("Your region",)
        assert defs["360008"].aliases == ("Your order number",)

    def test_a_dropdown_stores_the_option_tag_and_shows_its_name(self) -> None:
        products = _defs()["360003"]
        assert products.enum_values == (("web", "Web"), ("mobile", "Mobile"), ("web_legacy", "Web"))
        assert products.enum_options_named("Web") == ["web", "web_legacy"]

    def test_only_a_field_shown_in_the_portal_is_open_to_every_reader(self) -> None:
        defs = _defs()
        assert {fid for fid, d in defs.items() if d.visibility is Visibility.RESTRICTED} == zendesk_world.RESTRICTED_IDS
        assert SOURCE.record_audiences == {STAFF, END_USER}

    @pytest.mark.parametrize("flag", [False, None, "true", 1, "yes"])
    def test_anything_but_an_explicit_true_portal_flag_is_restricted(self, flag: object) -> None:
        raw = {"id": 9, "type": "integer", "title": "Seats", **({} if flag is None else {"visible_in_portal": flag})}
        assert _defs([raw])["9"].visibility is Visibility.RESTRICTED

    def test_a_deactivated_field_keeps_its_key_as_deprecated(self) -> None:
        defs = _defs()
        assert defs["360012"].status is DefinitionStatus.DEPRECATED
        assert all(d.status is DefinitionStatus.ACTIVE for fid, d in defs.items() if fid != "360012")

    @pytest.mark.parametrize("portal", [True, False, None])
    def test_a_deactivated_field_is_restricted_to_staff_whatever_its_portal_flag_says(self, portal: object) -> None:
        # "Deactivated ticket fields no longer appear in ticket forms, including those on Closed and Archived tickets."
        # https://support.zendesk.com/hc/en-us/articles/4408828883738-Editing-and-managing-your-ticket-fields
        raw = {"id": 9, "type": "tagger", "title": "Old tier", "active": False,
               **({} if portal is None else {"visible_in_portal": portal})}
        assert _defs([raw])["9"].visibility is Visibility.RESTRICTED
        assert _defs([{**raw, "active": True, "visible_in_portal": True}])["9"].visibility is Visibility.RECORD

    def test_values_come_from_the_export_page_keyed_by_field_id(self) -> None:
        kit = custom_fields.attribute_kit_for(CONN, "ZENDESK")
        found = kit.definitions(zendesk_world.TICKET_FIELDS)
        first, second, empty, older = (kit.values(t, found.fetched) for t in zendesk_world.TICKETS)
        assert first == {
            _key("360001"): "emea", _key("360002"): "eu_legal", _key("360003"): ["web", "mobile"], _key("360004"): 12,
            _key("360005"): "1500.50", _key("360006"): True, _key("360007"): "2027-01-31", _key("360008"): "A-1",
            _key("360012"): "gold",
        }
        # A removed option is kept as stored; unchecked is a value; empty values are left out.
        assert second == {_key("360001"): "na", _key("360002"): "us_legal", _key("360004"): "7", _key("360005"): 10,
                          _key("360006"): False}
        assert empty == older == {}


# -------------------------------------------------------------------------------- removed fields are deprecated

class TestRemovedFields:
    async def test_a_field_the_account_no_longer_lists_stays_deprecated_and_is_not_fetched(self) -> None:
        config = InMemoryConfigService()
        kit = custom_fields.attribute_kit_for(CONN, "ZENDESK")
        await kit.register(config, ORG, zendesk_world.TICKET_FIELDS)
        without_seats = [f for f in zendesk_world.TICKET_FIELDS if f["id"] != 360004]
        found = await kit.register(config, ORG, without_seats)
        stored = {d.key: d for d in await GenerationalCatalogStore(config).load_scope(ORG, CONN)}
        assert stored[_key("360004")].status is DefinitionStatus.DEPRECATED
        assert stored[_key("360004")].label == "Seats"
        assert "360004" not in found.fetched
        assert found.definitions[-1].key == _key("360004"), "a removed field moved a live key's place"
        await kit.record_coverage(config, ORG, found.definitions, found.fetched.values(), complete=True,
                                  log=MagicMock())
        states = await CoverageStore(config).load(ORG, CONN)
        assert states[_key("360004")] == BUILDING
        assert states[_key("360001")] == INDEXED

    async def test_a_removed_field_is_not_indexed_even_when_the_sync_stops_before_coverage(self) -> None:
        # Left indexed, the next run would read chunk 1 as covered and stay incremental, and the field, once back,
        # would answer from tickets read while the account did not list it.
        config = InMemoryConfigService()
        kit = custom_fields.attribute_kit_for(CONN, "ZENDESK")
        first = await kit.register(config, ORG, zendesk_world.TICKET_FIELDS)
        await kit.record_coverage(config, ORG, first.definitions, first.fetched.values(), complete=True,
                                  log=MagicMock())
        assert (await CoverageStore(config).load_stored(ORG, CONN))[_key("360004")] == INDEXED
        await kit.register(config, ORG, [f for f in zendesk_world.TICKET_FIELDS if f["id"] != 360004])
        assert (await CoverageStore(config).load_stored(ORG, CONN))[_key("360004")] == BUILDING
        back = await kit.register(config, ORG, zendesk_world.TICKET_FIELDS)
        await kit.record_coverage(config, ORG, back.definitions, back.fetched.values(), complete=False,
                                  log=MagicMock(), carried=back.carried)
        assert (await CoverageStore(config).load_stored(ORG, CONN))[_key("360004")] == BUILDING

    async def test_a_removed_field_is_restricted_even_when_it_was_open(self) -> None:
        # Zendesk shows a field it no longer lists to nobody, so the values tickets still hold for it must not stay
        # open to end users, as a deactivated field's do not.
        config = InMemoryConfigService()
        kit = custom_fields.attribute_kit_for(CONN, "ZENDESK")
        first = await kit.register(config, ORG, zendesk_world.TICKET_FIELDS)
        assert {d.key: d for d in first.definitions}[_key("360004")].visibility is Visibility.RECORD
        found = await kit.register(config, ORG, [f for f in zendesk_world.TICKET_FIELDS if f["id"] != 360004])
        stored = {d.key: d for d in await GenerationalCatalogStore(config).load_scope(ORG, CONN)}
        assert stored[_key("360004")].visibility is Visibility.RESTRICTED
        assert stored[_key("360004")].fails_closed
        assert found.restricted == sum(1 for d in found.definitions if d.fails_closed)

    async def test_a_removed_field_keeps_no_values_chunk_and_live_keys_keep_theirs(self) -> None:
        # The source cannot return a removed field's value, so no values pass may ask for it; the scope read that
        # finds it removed is the same one that gives every live key its stored chunk.
        config = InMemoryConfigService()
        kit = custom_fields.attribute_kit_for(CONN, "ZENDESK")
        first = await kit.register(config, ORG, zendesk_world.TICKET_FIELDS)
        held = {d.key: d.values_chunk for d in first.definitions}
        assert held[_key("360004")] > 0
        await kit.register(config, ORG, [f for f in zendesk_world.TICKET_FIELDS if f["id"] != 360004])
        stored = {d.key: d for d in await GenerationalCatalogStore(config).load_scope(ORG, CONN)}
        assert stored[_key("360004")].values_chunk == 0
        assert all(stored[k].values_chunk == c for k, c in held.items() if k != _key("360004"))

    async def test_a_removed_field_that_returns_is_live_again(self) -> None:
        config = InMemoryConfigService()
        kit = custom_fields.attribute_kit_for(CONN, "ZENDESK")
        await kit.register(config, ORG, [f for f in zendesk_world.TICKET_FIELDS if f["id"] != 360004])
        await kit.register(config, ORG, zendesk_world.TICKET_FIELDS)
        await kit.register(config, ORG, zendesk_world.TICKET_FIELDS)
        stored = {d.key: d for d in await GenerationalCatalogStore(config).load_scope(ORG, CONN)}
        assert stored[_key("360004")].status is DefinitionStatus.ACTIVE

    async def test_removed_fields_count_against_the_bound(self) -> None:
        config = InMemoryConfigService()
        kit = custom_fields.attribute_kit_for(CONN, "ZENDESK")
        await kit.register(config, ORG, zendesk_world.TICKET_FIELDS)
        live = [f for f in zendesk_world.TICKET_FIELDS if f["id"] not in (360004, 360007)]
        found = await kit.register(config, ORG, live, max_definitions=len(zendesk_world.ATTRIBUTE_IDS) - 1)
        assert len(found.definitions) == len(zendesk_world.ATTRIBUTE_IDS) - 1
        assert found.left_out == 1

    async def test_an_adapter_that_does_not_ask_drops_a_removed_field_as_before(self) -> None:
        config = InMemoryConfigService()
        kit = AttributeKit(JIRA_SOURCE, "jira-1", "JIRA")
        field = {"id": "customfield_1", "name": "Severity", "custom": True, "schema": {"type": "string"}}
        await kit.register(config, ORG, [field])
        await kit.register(config, ORG, [])
        assert await GenerationalCatalogStore(config).load_scope(ORG, "jira-1") == ()


# ------------------------------------------------------------------------------------- the connector's passes

def _fields_page(items: list[dict[str, Any]], after: str | None) -> Any:  # noqa: ANN401
    return _make_response(data={"ticket_fields": items, "meta": {"has_more": after is not None, "after_cursor": after}},
                          status_code=200)


def _wire(connector: Any, pages: list[Any]) -> MagicMock:  # noqa: ANN401
    datasource = MagicMock()
    datasource.list_ticket_fields = AsyncMock(side_effect=pages)
    connector._get_fresh_datasource = AsyncMock(return_value=datasource)
    connector.config_service = InMemoryConfigService()
    return datasource


@pytest.fixture
def values_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.ZENDESK}))


@pytest.fixture
def claims_on(monkeypatch: pytest.MonkeyPatch, values_on: None) -> None:
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)


@pytest.fixture
def claims_off(monkeypatch: pytest.MonkeyPatch, values_on: None) -> None:
    """Values on, the store clock off: the upsert writes the map itself and no claim is written."""
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", False)


class TestDefinitionsPass:
    async def test_every_page_of_the_field_list_is_read_before_anything_is_saved(self, zendesk_connector) -> None:
        fields = zendesk_world.TICKET_FIELDS
        datasource = _wire(zendesk_connector, [_fields_page(fields[:5], "c1"), _fields_page(fields[5:10], "c2"),
                                               _fields_page(fields[10:], None)])
        await zendesk_connector._load_ticket_fields()
        assert datasource.list_ticket_fields.await_count == 3
        assert zendesk_connector._ticket_fields_read
        stored = await GenerationalCatalogStore(zendesk_connector.config_service).load_scope(ORG, CONN)
        assert {source_field_id(d) for d in stored} == CONNECTOR_IDS

    async def test_a_walk_that_stops_short_saves_nothing_and_the_run_has_no_values(self, zendesk_connector) -> None:
        _wire(zendesk_connector, [_fields_page(zendesk_world.TICKET_FIELDS, None)])
        await zendesk_connector._load_ticket_fields()
        before = await GenerationalCatalogStore(zendesk_connector.config_service).load_scope(ORG, CONN)
        await zendesk_connector._read_ticket_fields_generation()  # the next run starts
        config = zendesk_connector.config_service
        _wire(zendesk_connector, [_fields_page(zendesk_world.TICKET_FIELDS[:4], "c1"),
                                  _make_response(success=False, error="forbidden", status_code=403)])
        zendesk_connector.config_service = config
        await zendesk_connector._load_ticket_fields()
        assert not zendesk_connector._ticket_fields_read
        assert zendesk_connector._ticket_fields.fetched == {}
        # Saved, the cut list would have deprecated every field past the first page.
        assert _unconfirmed(await GenerationalCatalogStore(config).load_scope(ORG, CONN), before)

    async def test_a_malformed_page_registers_nothing(self, zendesk_connector) -> None:
        _wire(zendesk_connector, [_fields_page(zendesk_world.TICKET_FIELDS, None)])
        zendesk_connector._extract_list = MagicMock(return_value=[*zendesk_world.TICKET_FIELDS, "x"])
        await zendesk_connector._load_ticket_fields()
        assert not zendesk_connector._ticket_fields_read
        assert await GenerationalCatalogStore(zendesk_connector.config_service).load_scope(ORG, CONN) == ()


    async def test_a_page_with_an_entry_that_is_not_a_field_registers_nothing(self, zendesk_connector) -> None:
        # Dropped by the walk, the entry would read as a field the account removed.
        _wire(zendesk_connector, [_fields_page([*zendesk_world.TICKET_FIELDS, None], None)])
        await zendesk_connector._load_ticket_fields()
        assert not zendesk_connector._ticket_fields_read
        assert await GenerationalCatalogStore(zendesk_connector.config_service).load_scope(ORG, CONN) == ()

    async def test_an_empty_page_that_says_more_follow_is_a_walk_cut_short(self, zendesk_connector) -> None:
        _wire(zendesk_connector, [_fields_page(zendesk_world.TICKET_FIELDS[:4], "c1"), _fields_page([], "c2")])
        await zendesk_connector._load_ticket_fields()
        assert not zendesk_connector._ticket_fields_read
        assert await GenerationalCatalogStore(zendesk_connector.config_service).load_scope(ORG, CONN) == ()

    async def test_a_lone_field_object_in_place_of_the_list_registers_nothing(self, zendesk_connector) -> None:
        # Read as a complete list of one, it would retire every other stored field.
        _wire(zendesk_connector, [_fields_page(zendesk_world.TICKET_FIELDS, None)])
        await zendesk_connector._load_ticket_fields()
        config = zendesk_connector.config_service
        before = await GenerationalCatalogStore(config).load_scope(ORG, CONN)
        await zendesk_connector._read_ticket_fields_generation()  # the next run starts
        lone = _make_response(data={"ticket_fields": zendesk_world.TICKET_FIELDS[0]}, status_code=200)
        _wire(zendesk_connector, [lone])
        zendesk_connector.config_service = config
        await zendesk_connector._load_ticket_fields()
        assert not zendesk_connector._ticket_fields_read
        assert _unconfirmed(await GenerationalCatalogStore(config).load_scope(ORG, CONN), before)

    @pytest.mark.parametrize("failure", ["cut_short", "malformed", "store_down", "auth"])
    async def test_a_walk_that_fails_serves_no_field_under_its_old_visibility(self, zendesk_connector,
                                                                              failure: str) -> None:
        # Zendesk may have made a field staff-only or deactivated it since; that moves no ticket, so the values
        # tickets already hold would keep reaching end users under the visibility stored before.
        _wire(zendesk_connector, [_fields_page(zendesk_world.TICKET_FIELDS, None)])
        await zendesk_connector._load_ticket_fields()
        config = zendesk_connector.config_service
        before = await GenerationalCatalogStore(config).load_scope(ORG, CONN)
        await zendesk_connector._read_ticket_fields_generation()  # the next run starts
        assert any(d.visibility is Visibility.RECORD for d in before)
        pages = {
            "cut_short": [_fields_page(zendesk_world.TICKET_FIELDS[:4], "c1"),
                          _make_response(success=False, error="forbidden", status_code=403)],
            "malformed": [_fields_page([*zendesk_world.TICKET_FIELDS, None], None)],
            "store_down": [_fields_page(zendesk_world.TICKET_FIELDS, None)],
            "auth": [ZendeskAuthError("expired")],
        }[failure]
        _wire(zendesk_connector, pages)
        zendesk_connector.config_service = config
        if failure == "store_down":
            zendesk_connector._ticket_field_kit = MagicMock(return_value=MagicMock(
                register=AsyncMock(side_effect=ConnectionError("store down")),
                restrict_stored=custom_fields.attribute_kit_for(CONN, "ZENDESK").restrict_stored))
        if failure == "auth":
            with pytest.raises(ZendeskAuthError):
                await zendesk_connector._load_ticket_fields()
        else:
            await zendesk_connector._load_ticket_fields()
        assert not zendesk_connector._ticket_fields_read
        assert _unconfirmed(await GenerationalCatalogStore(config).load_scope(ORG, CONN), before)

    async def test_the_next_walk_that_finishes_gives_each_field_the_visibility_zendesk_shows(
            self, zendesk_connector) -> None:
        _wire(zendesk_connector, [_fields_page(zendesk_world.TICKET_FIELDS, None)])
        await zendesk_connector._load_ticket_fields()
        config = zendesk_connector.config_service
        stored = await GenerationalCatalogStore(config).load_scope(ORG, CONN)
        before = {d.key: d.visibility for d in stored}
        await zendesk_connector._read_ticket_fields_generation()  # the next run starts
        _wire(zendesk_connector, [_fields_page([*zendesk_world.TICKET_FIELDS, None], None)])
        zendesk_connector.config_service = config
        await zendesk_connector._load_ticket_fields()
        assert _unconfirmed(await GenerationalCatalogStore(config).load_scope(ORG, CONN), stored)
        _wire(zendesk_connector, [_fields_page(zendesk_world.TICKET_FIELDS, None)])
        zendesk_connector.config_service = config
        await zendesk_connector._load_ticket_fields()
        assert {d.key: d.visibility for d in await GenerationalCatalogStore(config).load_scope(ORG, CONN)} == before


def _unconfirmed(stored: Any, before: Any) -> bool:  # noqa: ANN401
    """The fields stored before, each kept with its chunk, every one restricted."""
    return (sorted((d.key, d.values_chunk, d.status) for d in stored)
            == sorted((d.key, d.values_chunk, d.status) for d in before)
            and all(d.visibility is Visibility.RESTRICTED and d.fails_closed for d in stored))


async def _ticket_record(connector: Any, ticket: dict[str, Any]) -> Any:  # noqa: ANN401
    record, _ = await connector._ticket_to_record({
        "group_id": 7, "requester_id": 10, "status": "open", "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-02T00:00:00Z", **ticket,
    })
    return record


class TestDiscoveryEveryRun:
    """The field list does not depend on users, groups or organizations, so a run whose ticket stage is skipped still
    confirms each field's visibility; a run that stops before the walk restricts every stored field."""

    @staticmethod
    def _stub(connector: Any, *, memberships_complete: bool = True) -> None:  # noqa: ANN401
        connector._ensure_admin_account = AsyncMock()
        connector.records_sync_point.read_sync_point = AsyncMock(return_value={"lastEndTime": 1767312000})
        connector._fetch_users = AsyncMock(return_value=([], {}, True))
        connector._fetch_custom_role_ticket_access = AsyncMock(return_value=({}, True))
        connector._fetch_custom_status_labels = AsyncMock(return_value={})
        connector._fetch_groups = AsyncMock(return_value=([], [], memberships_complete))
        connector._sync_ticket_access_groups = AsyncMock()
        connector._sync_organizations = AsyncMock(return_value=(0, True))
        connector._users_revoked_since_last_sync = AsyncMock(return_value=(False, None))
        connector._ticket_grants_outdated = AsyncMock(return_value=False)
        connector._ticket_field_coverage_owed = AsyncMock(return_value=False)
        connector._record_ticket_field_coverage = AsyncMock()
        connector._sync_tickets = AsyncMock(return_value=0)
        connector._sync_help_center_articles = AsyncMock(return_value=0)
        connector.notify = AsyncMock()

    @staticmethod
    async def _seeded(connector: Any) -> tuple[Any, Any]:  # noqa: ANN401
        _wire(connector, [_fields_page(zendesk_world.TICKET_FIELDS, None)])
        await connector._load_ticket_fields()
        config = connector.config_service
        before = await GenerationalCatalogStore(config).load_scope(ORG, CONN)
        assert any(d.visibility is Visibility.RECORD for d in before)
        return config, before

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_a_field_hidden_since_is_hidden_when_the_ticket_stage_is_skipped(
            self, _f: Any, zendesk_connector) -> None:  # noqa: ANN401
        config, _ = await self._seeded(zendesk_connector)
        hidden = [{**f, "visible_in_portal": False} for f in zendesk_world.TICKET_FIELDS]
        datasource = _wire(zendesk_connector, [_fields_page(hidden, None)])
        zendesk_connector.config_service = config
        self._stub(zendesk_connector, memberships_complete=False)

        await zendesk_connector.run_sync()

        zendesk_connector._sync_tickets.assert_not_awaited()
        datasource.list_ticket_fields.assert_awaited_once()
        after = await GenerationalCatalogStore(config).load_scope(ORG, CONN)
        # The channel is open whatever the field list says: its audience is fixed (``custom_fields.BUILTIN_SPECS``).
        assert after and all(d.visibility is not Visibility.RECORD for d in after
                             if source_field_id(d) not in custom_fields.BUILTIN_SPECS)

    @patch("app.connectors.sources.zendesk.connector.load_connector_filters",
           new_callable=AsyncMock, return_value=({}, {}))
    async def test_a_run_that_stops_before_the_walk_restricts_every_stored_field(
            self, _f: Any, zendesk_connector) -> None:  # noqa: ANN401
        config, before = await self._seeded(zendesk_connector)
        datasource = _wire(zendesk_connector, [_fields_page(zendesk_world.TICKET_FIELDS, None)])
        zendesk_connector.config_service = config
        self._stub(zendesk_connector)
        zendesk_connector._fetch_users = AsyncMock(side_effect=RuntimeError("users down"))

        with pytest.raises(RuntimeError):
            await zendesk_connector.run_sync()

        datasource.list_ticket_fields.assert_not_awaited()
        assert _unconfirmed(await GenerationalCatalogStore(config).load_scope(ORG, CONN), before)


class TestValues:
    async def test_values_are_read_off_the_export_page_with_no_request_per_ticket(
            self, zendesk_connector, values_on) -> None:
        datasource = _wire(zendesk_connector, [_fields_page(zendesk_world.TICKET_FIELDS, None)])
        await zendesk_connector._load_ticket_fields()
        record = await _ticket_record(zendesk_connector, zendesk_world.TICKETS[0])
        assert record.source_attributes[_key("360001")] == "emea"
        assert record.source_attributes[_key("360003")] == ["web", "mobile"]
        assert record.source_version == record.source_updated_at
        assert datasource.list_ticket_fields.await_count == 1
        assert [c for c in datasource.mock_calls if not str(c).startswith("call.list_ticket_fields")] == []

    async def test_nothing_is_set_while_values_are_not_written(self, zendesk_connector,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
        _wire(zendesk_connector, [_fields_page(zendesk_world.TICKET_FIELDS, None)])
        await zendesk_connector._load_ticket_fields()
        record = await _ticket_record(zendesk_connector, zendesk_world.TICKETS[0])
        assert record.source_attributes is None and record.source_version is None

    async def test_without_the_field_list_a_ticket_keeps_its_stored_values(
            self, zendesk_connector, claims_off, mock_tx_store) -> None:
        stored = MagicMock(id="rec-1", version=1, source_updated_at=0, source_attributes={_key("360001"): "apac"})
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=stored)
        record = await _ticket_record(zendesk_connector, zendesk_world.TICKETS[0])
        assert record.source_attributes == {_key("360001"): "apac"}

    async def test_through_claims_a_ticket_read_without_the_field_list_reads_as_unknown(
            self, zendesk_connector, claims_on, mock_tx_store) -> None:
        stored = MagicMock(id="rec-1", version=1, source_updated_at=0, source_attributes={_key("360001"): "apac"})
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=stored)
        record = await _ticket_record(zendesk_connector, zendesk_world.TICKETS[0])
        # The upsert records only the version read; no chunk follows, so its values are stale, never cleared.
        assert record.source_attributes == {}
        assert record.to_arango_record().get("sourceAttributes") is None


class TestClaims:
    async def _batch(self, connector: Any, mock_data_entities_processor: Any, write: AsyncMock) -> list[str]:  # noqa: ANN401
        mock_data_entities_processor.data_store_provider = MagicMock(write_claim_chunk=write)
        _wire(connector, [_fields_page(zendesk_world.TICKET_FIELDS, None)])
        await connector._load_ticket_fields()
        connector._fetch_public_comments = AsyncMock(return_value=[])
        connector._sync_ticket_attachments = AsyncMock()
        tickets = [{"group_id": 7, "requester_id": 10, "status": "open", "updated_at": "2026-01-02T00:00:00Z", **t}
                   for t in zendesk_world.TICKETS]
        _, _, failed = await connector._process_ticket_batch(tickets)
        return failed

    async def test_one_chunk_write_per_batch_after_the_upsert(
            self, zendesk_connector, mock_data_entities_processor, claims_on) -> None:
        write = AsyncMock()
        assert await self._batch(zendesk_connector, mock_data_entities_processor, write) == []
        write.assert_awaited_once()
        connector_id, chunk, keys, reads = write.await_args.args
        assert (connector_id, chunk) == (CONN, 1)
        assert set(keys) == {_key(f) for f in CONNECTOR_IDS}
        assert len(reads) == len(zendesk_world.TICKETS)
        assert reads[0].values[_key("360002")] == "eu_legal"  # stored; the catalog keeps it from every reader

    async def test_a_failed_chunk_write_sets_its_tickets_aside(
            self, zendesk_connector, mock_data_entities_processor, claims_on) -> None:
        failed = await self._batch(zendesk_connector, mock_data_entities_processor,
                                   AsyncMock(side_effect=RuntimeError("down")))
        assert sorted(failed) == ["501", "502", "503", "504"]
        assert zendesk_connector._ticket_values_unwritten

    @pytest.mark.parametrize("rebuild", [False, True])
    @pytest.mark.parametrize("claims", [True, False])
    async def test_a_stored_ticket_takes_its_new_grants_in_the_upsert_that_writes_its_fields(
            self, zendesk_connector, mock_data_entities_processor, mock_tx_store, values_on,
            monkeypatch: pytest.MonkeyPatch, claims: bool, rebuild: bool) -> None:
        # Added to the old grants, a ticket moved to another requester or group would stand readable by its former
        # readers with this read's fields (on the record, or through its claims) until the replacement after it.
        # A rebuild is no exception: a run with no sync point need not be a full sync (one cut short before its
        # first checkpoint, or a full sync stopped early, leaves stored tickets with their old grants behind it).
        monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", claims)
        zendesk_connector._rebuild_ticket_edges = rebuild
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=MagicMock(
            id="rec-1", version=1, source_updated_at=0, source_attributes=None))
        sent: list[Any] = []
        saved = mock_data_entities_processor.on_new_records.side_effect

        async def upsert(batch: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            sent.extend(record for record, _ in batch)
            return saved(batch, **kwargs)

        mock_data_entities_processor.on_new_records = AsyncMock(side_effect=upsert)
        await self._batch(zendesk_connector, mock_data_entities_processor, AsyncMock())
        assert sent and all(r.rewrite_permissions for r in sent)

    async def test_claims_are_written_only_after_the_grants_are_replaced(
            self, zendesk_connector, mock_data_entities_processor, mock_tx_store, claims_on) -> None:
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=MagicMock(
            id="rec-1", version=1, source_updated_at=0, source_attributes=None))
        order: list[str] = []
        mock_data_entities_processor.on_updated_record_permissions = AsyncMock(
            side_effect=lambda *_a, **_k: order.append("grants"))
        write = AsyncMock(side_effect=lambda *_a, **_k: order.append("claims"))
        await self._batch(zendesk_connector, mock_data_entities_processor, write)
        assert order and order[-1] == "claims" and set(order[:-1]) == {"grants"}

    async def test_a_sync_stopped_before_the_grants_are_replaced_publishes_no_new_claim(
            self, zendesk_connector, mock_data_entities_processor, mock_tx_store, claims_on) -> None:
        # The upsert stamped this read's version, so the ticket's old claims already read as unknown.
        mock_tx_store.get_record_by_external_id = AsyncMock(return_value=MagicMock(
            id="rec-1", version=1, source_updated_at=0, source_attributes=None))
        mock_data_entities_processor.on_updated_record_permissions = AsyncMock(side_effect=RuntimeError("stopped"))
        write = AsyncMock()
        with pytest.raises(RuntimeError):
            await self._batch(zendesk_connector, mock_data_entities_processor, write)
        write.assert_not_awaited()

    async def test_no_chunk_is_written_while_claims_are_off(
            self, zendesk_connector, mock_data_entities_processor, claims_off) -> None:
        write = AsyncMock()
        await self._batch(zendesk_connector, mock_data_entities_processor, write)
        write.assert_not_awaited()


class TestCoverage:
    async def _run(self, connector: Any, *, every: bool, complete: bool = True, unwritten: bool = False) -> dict:  # noqa: ANN401
        _wire(connector, [_fields_page(zendesk_world.TICKET_FIELDS, None)])
        await connector._load_ticket_fields()
        connector._ticket_sync_complete = complete
        connector._ticket_values_unwritten = unwritten
        await connector._record_ticket_field_coverage(every_ticket_read=every)
        return await CoverageStore(connector.config_service).load(ORG, CONN)

    async def test_chunk_one_is_indexed_after_a_run_that_read_every_ticket(self, zendesk_connector, claims_on) -> None:
        states = await self._run(zendesk_connector, every=True)
        assert set(states) == {_key(f) for f in CONNECTOR_IDS}
        assert set(states.values()) == {INDEXED}

    @pytest.mark.parametrize(("every", "complete", "unwritten"), [(False, True, False), (True, False, False),
                                                                    (True, True, True)])
    async def test_otherwise_every_key_is_building(self, zendesk_connector, claims_on, every, complete,
                                                   unwritten) -> None:
        states = await self._run(zendesk_connector, every=every, complete=complete, unwritten=unwritten)
        assert set(states.values()) == {BUILDING}


    async def test_a_run_that_leaves_tickets_set_aside_indexes_nothing(self, zendesk_connector, claims_on) -> None:
        # A ticket whose comments could not be read never reached its values.
        zendesk_connector._ticket_ids_pending = True
        states = await self._run(zendesk_connector, every=True)
        assert set(states.values()) == {BUILDING}

    async def test_a_coverage_save_that_fails_after_a_full_read_asks_for_another_full_read(
            self, zendesk_connector, claims_on, monkeypatch: pytest.MonkeyPatch) -> None:
        # Recorded as current, the model would ask for no other full read, and only a full read indexes these keys.
        sync_point = MagicMock(read_sync_point=AsyncMock(return_value={"lastEndTime": 5, "grantModel": 4}),
                               update_sync_point=AsyncMock())
        zendesk_connector.records_sync_point = sync_point
        monkeypatch.setattr(AttributeKit, "record_coverage", AsyncMock(return_value=False))
        await self._run(zendesk_connector, every=True)
        key, state = sync_point.update_sync_point.await_args.args
        assert key == "zendesk_incremental"
        assert state["grantModel"] is None and state["lastEndTime"] == 5
        sync_point.update_sync_point.reset_mock()
        await self._run(zendesk_connector, every=False)
        sync_point.update_sync_point.assert_not_awaited()


class TestFullReadOwed:
    """A full read that left a ticket to retry, or stopped before its coverage save, records the model as current; the
    run after the retries drain must still read every ticket, as only such a run indexes chunk 1."""

    async def _owed(self, connector: Any, *, state: dict[str, Any], coverage: dict[str, str] | None = None) -> bool:  # noqa: ANN401
        _wire(connector, [_fields_page(zendesk_world.TICKET_FIELDS, None)])
        await connector._load_ticket_fields()
        if coverage is not None:
            await CoverageStore(connector.config_service).update(ORG, CONN, lambda _: coverage)
        connector.records_sync_point = MagicMock(read_sync_point=AsyncMock(return_value=state))
        return await connector._ticket_field_coverage_owed()

    def _all(self, state: str) -> dict[str, str]:
        return {_key(f): state for f in CONNECTOR_IDS}

    async def test_a_drained_retry_queue_with_chunk_one_building_owes_a_full_read(
            self, zendesk_connector, claims_on) -> None:
        state = {"lastEndTime": 5, "grantModel": 4, "pendingTicketIds": []}
        assert await self._owed(zendesk_connector, state=state, coverage=self._all(BUILDING)) is True

    async def test_coverage_never_saved_owes_a_full_read(self, zendesk_connector, claims_on) -> None:
        # The run stopped between its last checkpoint and the coverage save.
        assert await self._owed(zendesk_connector, state={"lastEndTime": 5, "grantModel": 4}) is True

    async def test_a_ticket_still_waiting_for_its_retry_owes_nothing_yet(self, zendesk_connector, claims_on) -> None:
        state = {"lastEndTime": 5, "grantModel": 4, "pendingTicketIds": ["101"]}
        assert await self._owed(zendesk_connector, state=state, coverage=self._all(BUILDING)) is False

    async def test_indexed_coverage_owes_nothing(self, zendesk_connector, claims_on) -> None:
        state = {"lastEndTime": 5, "grantModel": 4}
        assert await self._owed(zendesk_connector, state=state, coverage=self._all(INDEXED)) is False

    async def test_without_claims_nothing_is_owed(self, zendesk_connector, claims_off) -> None:
        assert await self._owed(zendesk_connector, state={"lastEndTime": 5, "grantModel": 4}) is False

    async def test_without_the_field_list_nothing_is_owed(self, zendesk_connector, claims_on) -> None:
        zendesk_connector._ticket_fields_read = False
        zendesk_connector.records_sync_point = MagicMock(read_sync_point=AsyncMock(return_value={"lastEndTime": 5}))
        assert await zendesk_connector._ticket_field_coverage_owed() is False

    async def test_a_coverage_read_that_fails_keeps_the_run_incremental(
            self, zendesk_connector, claims_on, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(CoverageStore, "load_stored", AsyncMock(side_effect=RuntimeError("down")))
        assert await self._owed(zendesk_connector, state={"lastEndTime": 5, "grantModel": 4}) is False


class TestTicketModel:
    @pytest.mark.parametrize(("claims", "expected"), [(False, 4), (True, None)])
    def test_a_first_sync_that_writes_values_records_no_model_until_it_finishes(
            self, zendesk_connector, monkeypatch: pytest.MonkeyPatch, claims: bool, expected: int | None) -> None:
        # Resumed from a page as current, it would never read the earlier tickets again in one run, and only such a
        # run indexes the custom fields.
        monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.ZENDESK}))
        monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", claims)
        zendesk_connector._rebuild_ticket_edges = True
        zendesk_connector._refresh_ticket_grants = False
        zendesk_connector._tickets_unsettled = False
        assert zendesk_connector._page_checkpoint_model({}, rebuild_over_stored=False) == expected

    def test_tickets_are_reread_once_only_when_values_start_being_written(
            self, zendesk_connector, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
        assert zendesk_connector._ticket_model() == 3
        monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.ZENDESK}))
        assert zendesk_connector._ticket_model() == 4


# --------------------------------------------------------------- hidden twin on the query side, for end users

def _view(world: tuple[list[dict[str, Any]], list[dict[str, Any]]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """What the query side holds for this world: the catalog an asker can see, and each ticket's stored row."""
    definitions, tickets = world
    kit = custom_fields.attribute_kit_for("zd", "ZENDESK")
    found = kit.definitions(definitions)
    rows = []
    for i, ticket in enumerate(tickets):
        values = kit.values(ticket, found.fetched)
        rows.append({
            "_key": f"r{i:03d}", "recordName": f"Ticket {i}", "recordType": "TICKET", "connectorName": "ZENDESK",
            "connectorId": "zd", "recordGroupId": "g", "createdAt": NOW - i, "updatedAt": NOW - i,
            "ticket": {"status": "OPEN", "priority": "HIGH"}, "people": [], "organizations": [], "links": [],
            "contentRev": "cr1", "sourceAttributes": encode_map(values) if values else None,
        })
    return attr.visible(found.definitions, ["zd"]), rows


async def _answers(world: tuple[list[dict[str, Any]], list[dict[str, Any]]], readable: set[str]) -> str:
    visible, rows = _view(world)
    readable.clear()
    readable.update(r["_key"] for r in rows)
    out: dict[str, Any] = {"keys": sorted(visible), "labels": sorted(d.label for d in visible.values())}
    open_keys = sorted(visible)
    queries = [
        q(where=[{"field": "zd/360001", "in": ["EMEA"]}], group_by={"field": "zd/360003"}, describe=open_keys),
        q(where=[{"field": "zd/360004", "from": 1}], aggregate={"op": "sum", "field": "zd/360004"}),
        q(where=[{"field": "zd/360008", "missing": False}], limit=0),
    ]
    for i, query in enumerate(queries):
        bound = attr.bind(query, visible)
        result = await engine.run_record_query(FakeProvider([dict(r) for r in rows]), CONTEXT, query,
                                               attributes=bound, people_and_companies=True)
        out[f"q{i}"] = {"total": result.total, "approximate": result.approximate, "unknown": result.unknown,
                        "value": result.value, "groups": [(g.key, g.count, g.value) for g in result.groups],
                        "rows": result.rows, "summaries": {k: repr(v) for k, v in result.attribute_summaries.items()}}
    errors = []
    for fid in sorted(zendesk_world.RESTRICTED_IDS | {"404"}):
        with pytest.raises(attr.UnknownAttribute) as raised:
            attr.bind(q(where=[{"field": f"zd/{fid}", "in": ["x"]}]), visible)
        errors.append(str(raised.value).replace(f"zd/{fid}", "<key>"))
    out["errors"] = errors
    return json.dumps(out, sort_keys=True, default=str)


async def test_an_end_user_sees_nothing_of_a_field_zendesk_shows_to_staff_alone(readable: set[str]) -> None:
    world = (zendesk_world.TICKET_FIELDS, zendesk_world.TICKETS)
    twin = zendesk_world.twin(world, zendesk_world.RESTRICTED_IDS)
    base = await _answers(world, readable)
    assert base == await _answers(twin, readable)
    for word in ("eu_legal", "us_legal", "1500.50", "ARR", "VIP", "gold", "Old tier", "360002", "360005", "360006",
                 "360012", "twin"):
        assert word not in base
    # One error text whatever the key: a restricted key reads as a key that does not exist.
    assert len(set(json.loads(base)["errors"])) == 1


async def test_the_query_side_twin_does_see_a_change_to_an_open_field(readable: set[str]) -> None:
    world = (zendesk_world.TICKET_FIELDS, zendesk_world.TICKETS)
    control = zendesk_world.twin(world, frozenset({"360001", "360003", "360004", "360008"}))
    assert await _answers(world, readable) != await _answers(control, readable)


# ------------------------------------------------------------------------------------ declaration and guards

@pytest.mark.parametrize("declaration", [ZENDESK_DECLARATION, ZENDESK_DUE_DECLARATION], ids=["off", "on"])
def test_the_declaration_validates_and_names_no_custom_field(declaration: Any) -> None:  # noqa: ANN401
    text = declaration.validate()
    assert declaration.version >= 1
    for field in zendesk_world.TICKET_FIELDS:
        assert str(field["id"]) not in text or field["type"] in ("subject", "priority", "assignee")
        if str(field["id"]).startswith("360"):
            assert field["title"] not in text


def test_the_connector_publishes_the_declaration(zendesk_connector) -> None:
    # Zendesk writes its ticket values (``SOURCE_ATTRIBUTE_WRITERS``), so it declares the due date.
    assert zendesk_connector.connector_declaration() is ZENDESK_DUE_DECLARATION
    assert SOURCE.declaration() is ZENDESK_DUE_DECLARATION


def test_zendesk_values_go_through_the_claim_writer() -> None:
    assert Connectors.ZENDESK in entities.CLAIM_WRITING_CONNECTORS


_APP = Path(__file__).resolve().parents[4] / "app"
#: The engine: the kit, the attribute modules, the record index, the record query and the stores' shared query code.
_ENGINE = ("connectors/core/attributes", "modules/attributes", "modules/record_index", "modules/retrieval/record_query",
           "services/graph_db/common")


def _zendesk_mentions(text: str) -> set[str]:
    out = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Attribute) and node.attr == "ZENDESK":
            out.add("ZENDESK")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "zendesk" in node.value.lower():
            out.add(node.value)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] + ([node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
            out.update(n for n in names if "zendesk" in n.lower())
    return out


def test_the_engine_gained_no_zendesk_branch() -> None:
    offenders = {str(p.relative_to(_APP)): sorted(found) for root in _ENGINE for p in sorted((_APP / root).rglob("*.py"))
                 if (found := _zendesk_mentions(p.read_text(encoding="utf-8")))}
    assert not offenders


def test_the_zendesk_guard_catches_a_planted_branch() -> None:
    planted = "import app.connectors.sources.zendesk\nif c == Connectors.ZENDESK or c == 'zendesk':\n    pass\n"
    assert _zendesk_mentions(planted) == {"ZENDESK", "zendesk", "app.connectors.sources.zendesk"}
