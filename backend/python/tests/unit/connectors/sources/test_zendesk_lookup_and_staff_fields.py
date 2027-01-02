"""Zendesk lookup relationship fields and the staff-only built-ins beside them: assignee, group, followers, CCs and the
agent status.

A lookup's value is the linked object's id; it is kept as the linked user's or organization's name, or the linked
ticket's id, from what the sync already holds, with no request per ticket. An id nothing names reads unknown, never
none. Every lookup and every one of these built-ins is staff-only, so an end user's key for one reads as a key that
does not exist.
"""

# ruff: noqa: F811 - the connector fixtures are imported from the connector's suite and taken as arguments

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.attributes.kit import AttributeKit, source_field_id
from app.connectors.sources.zendesk import custom_fields
from app.connectors.sources.zendesk.custom_fields import (
    BUILTIN_DEFINITIONS,
    LOOKUP_VALUES,
    SOURCE,
    TicketNames,
    builtin_values,
    lookup_values,
)
from app.models import entities
from app.modules.attributes.claims import Unreadable, is_unreadable
from app.modules.attributes.definition import AttributeType, Cardinality, Visibility
from app.modules.retrieval.record_query import attributes as attr
from tests.unit.connectors.sources.test_zendesk_connector import (  # noqa: F401 - fixtures
    _make_response,
    _ready,
    _stateful_sync_points,
    mock_config_service,
    mock_data_entities_processor,
    mock_data_store_provider,
    mock_logger,
    mock_tx_store,
    zendesk_connector,
)
from tests.unit.connectors.sources.test_zendesk_custom_fields import (
    _fields_page,
    _ticket_record,
    _wire,
)
from tests.unit.modules.retrieval.test_record_query_attributes import q

CONN = "zd-conn-1"
NEW_BUILTINS = frozenset({"assignee", "group", "followers", "ccs", "agent_status"})
USERS = {"10": "Rita Requester", "21": "Alan Agent", "22": "Bea Agent", "30": "Carl Customer"}
GROUPS = {"7": "Technical Support"}

FIELDS: list[dict[str, Any]] = [
    {"id": 7001, "type": "lookup", "title": "Account manager", "relationship_target_type": "zen:user",
     "visible_in_portal": True, "active": True},
    {"id": 7002, "type": "lookup", "title": "Partner", "relationship_target_type": "zen:organization",
     "visible_in_portal": False, "active": True},
    {"id": 7003, "type": "lookup", "title": "Parent ticket", "relationship_target_type": "zen:ticket",
     "visible_in_portal": False, "active": True},
    {"id": 7004, "type": "multi_lookup", "title": "Reviewers", "relationship_target_type": "zen:user",
     "visible_in_portal": False, "active": True, "max_selections": 20},
    {"id": 7005, "type": "lookup", "title": "Asset", "relationship_target_type": "zen:custom_object:asset",
     "visible_in_portal": True, "active": True},
    {"id": 7006, "type": "lookup", "title": "No target", "visible_in_portal": False, "active": True},
]
TARGETS = {"7001": "zen:user", "7002": "zen:organization", "7003": "zen:ticket", "7004": "zen:user"}


def _by_id(table: dict[str, str]) -> Any:  # noqa: ANN401
    """A name lookup as the connector's: ids arrive as numbers or strings."""
    return lambda raw_id: table.get(str(raw_id))


def _names(**over: Any) -> TicketNames:  # noqa: ANN401
    return TicketNames(organizations={"77": "Acme Rockets"}, brands={}, forms={}, metric_sets={},
                       user_name=_by_id(USERS), group_name=_by_id(GROUPS),
                       agent_statuses={"501": "Escalated to tier 3"}, **over)


def _key(field_id: str) -> str:
    return f"{CONN}/{field_id}"


def _defs() -> dict[str, Any]:
    found = AttributeKit(SOURCE, CONN, "ZENDESK").definitions([*FIELDS, *BUILTIN_DEFINITIONS])
    return {source_field_id(d): d for d in found.definitions}


@pytest.fixture
def values_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.ZENDESK}))


# ---------------------------------------------------------------------------------------------------- the catalog map

class TestCatalogMap:
    def test_a_lookup_to_a_user_an_organization_or_a_ticket_is_a_keyword(self) -> None:
        defs = _defs()
        for fid in ("7001", "7002", "7003"):
            assert defs[fid].type is AttributeType.KEYWORD and defs[fid].cardinality is Cardinality.ONE, fid
        assert defs["7004"].cardinality is Cardinality.MANY

    def test_a_lookup_to_a_custom_object_or_with_no_target_is_no_attribute(self) -> None:
        defs = _defs()
        assert "7005" not in defs and "7006" not in defs

    def test_every_lookup_is_staff_only_even_when_zendesk_shows_it_in_the_portal(self) -> None:
        defs = _defs()
        assert all(defs[fid].visibility is Visibility.RESTRICTED for fid in TARGETS)

    def test_the_new_builtins_are_staff_only_and_the_people_ones_many_valued(self) -> None:
        defs = _defs()
        assert all(defs[f].visibility is Visibility.RESTRICTED for f in NEW_BUILTINS)
        assert defs["followers"].cardinality is Cardinality.MANY and defs["ccs"].cardinality is Cardinality.MANY
        assert defs["assignee"].cardinality is Cardinality.ONE

    def test_an_end_user_cannot_name_any_of_them(self) -> None:
        found = AttributeKit(SOURCE, "zd", "ZENDESK").definitions([*FIELDS, *BUILTIN_DEFINITIONS])
        visible = attr.visible(found.definitions, ["zd"])
        errors = set()
        for field in sorted(NEW_BUILTINS | set(TARGETS) | {"404"}):
            with pytest.raises(attr.UnknownAttribute) as raised:
                attr.bind(q(where=[{"field": f"zd/{field}", "in": ["x"]}]), visible)
            errors.add(str(raised.value).replace(f"zd/{field}", "<key>"))
        assert len(errors) == 1


# ---------------------------------------------------------------------------------------------------- lookup values

def _ticket(**values: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"id": 501, "custom_fields": [{"id": int(fid), "value": v} for fid, v in values.items()]}


class TestLookupValues:
    def test_each_linked_object_is_named_from_what_the_sync_holds(self) -> None:
        out, unread = lookup_values(_ticket(**{"7001": 21, "7002": "77", "7003": 9001, "7004": [21, 22, 21]}),
                                    TARGETS, _names())
        assert out == {"7001": "Alan Agent", "7002": "Acme Rockets", "7003": "9001",
                       "7004": ["Alan Agent", "Bea Agent"]}
        assert unread is False

    def test_an_id_nothing_names_reads_unknown_never_none(self) -> None:
        out, unread = lookup_values(_ticket(**{"7001": 999, "7002": 88, "7004": [21, 999]}), TARGETS, _names())
        assert out == dict.fromkeys(("7001", "7002", "7004"), Unreadable.READ_FAILED)
        assert unread is True

    def test_an_organization_no_page_sideloaded_is_named_from_the_listed_organizations(self) -> None:
        names = _names(organization_name=_by_id({"88": "Partner Org"}))
        out, unread = lookup_values(_ticket(**{"7002": 88}), TARGETS, names)
        assert out == {"7002": "Partner Org"} and unread is False
        builtin, _ = builtin_values({"id": 1, "organization_id": 88}, names)
        assert builtin["organization"] == "Partner Org"

    def test_an_unset_lookup_is_left_as_zendesk_gives_it(self) -> None:
        out, unread = lookup_values(_ticket(**{"7001": None, "7004": [], "7003": ""}), TARGETS, _names())
        assert out == {} and unread is False

    def test_fields_that_are_no_kept_lookup_are_not_touched(self) -> None:
        out, _ = lookup_values(_ticket(**{"7005": "asset-1", "360001": "emea"}), TARGETS, _names())
        assert out == {}

    def test_the_resolved_name_replaces_the_raw_id_in_the_record_fields(self) -> None:
        ticket = _ticket(**{"7001": 21})
        fields = SOURCE.record_fields({**ticket, LOOKUP_VALUES: {"7001": "Alan Agent"}})
        assert fields["7001"] == "Alan Agent"


# -------------------------------------------------------------------------------------------- the staff built-ins

class TestStaffBuiltins:
    def test_assignee_group_followers_ccs_and_agent_status_are_named(self) -> None:
        out, unread = builtin_values({"id": 1, "assignee_id": 21, "group_id": 7, "follower_ids": [22, 21],
                                      "email_cc_ids": [30], "custom_status_id": 501}, _names())
        assert {k: out[k] for k in NEW_BUILTINS} == {
            "assignee": "Alan Agent", "group": "Technical Support", "followers": ["Bea Agent", "Alan Agent"],
            "ccs": ["Carl Customer"], "agent_status": "Escalated to tier 3"}
        assert not (unread & NEW_BUILTINS)

    def test_the_legacy_collaborators_stand_in_for_ccs_only_when_zendesk_gives_no_cc_list(self) -> None:
        out, _ = builtin_values({"id": 1, "collaborator_ids": [30]}, _names())
        assert out["ccs"] == ["Carl Customer"]
        out, _ = builtin_values({"id": 1, "collaborator_ids": [30], "email_cc_ids": []}, _names())
        assert "ccs" not in out

    def test_an_id_nothing_names_reads_unknown_never_none(self) -> None:
        out, unread = builtin_values({"id": 1, "assignee_id": 99, "group_id": 99, "follower_ids": [21, 99],
                                      "email_cc_ids": [99], "custom_status_id": 999}, _names())
        assert {k: out[k] for k in NEW_BUILTINS} == dict.fromkeys(NEW_BUILTINS, Unreadable.READ_FAILED)
        assert NEW_BUILTINS <= unread

    def test_a_ticket_without_them_holds_no_value(self) -> None:
        out, unread = builtin_values({"id": 1, "assignee_id": None, "group_id": None, "follower_ids": [],
                                      "email_cc_ids": [], "custom_status_id": None}, _names())
        assert not (set(out) & NEW_BUILTINS) and not (unread & NEW_BUILTINS)

    def test_without_names_in_hand_every_one_reads_unknown(self) -> None:
        bare = TicketNames(organizations={}, brands={}, forms={}, metric_sets={})
        out, _ = builtin_values({"id": 1, "assignee_id": 21, "group_id": 7, "custom_status_id": 501}, bare)
        assert out["assignee"] is out["group"] is out["agent_status"] is Unreadable.READ_FAILED


# ----------------------------------------------------------------------------------------------- the connector

class TestConnector:
    async def _load(self, connector: Any) -> Any:  # noqa: ANN401
        datasource = _wire(connector, [_fields_page(FIELDS, None)])
        await connector._load_ticket_fields()
        return datasource

    async def test_the_field_walk_keeps_each_lookup_s_target(self, zendesk_connector, values_on) -> None:
        await self._load(zendesk_connector)
        assert zendesk_connector._lookup_targets == TARGETS

    async def test_a_ticket_stores_names_never_the_linked_ids_with_no_request_per_ticket(
            self, zendesk_connector, values_on) -> None:
        datasource = await self._load(zendesk_connector)
        zendesk_connector._user_id_to_data = {"21": {"id": 21, "name": "Alan Agent", "role": "agent"}}
        zendesk_connector._cache_value_sideloads({"organizations": [{"id": 77, "name": "Acme Rockets"}]})
        zendesk_connector._custom_status_agent_labels = {"501": "Escalated to tier 3"}
        record = await _ticket_record(zendesk_connector, {
            "id": 501, "assignee_id": 21, "custom_status_id": 501, "follower_ids": [21],
            "custom_fields": [{"id": 7001, "value": "21"}, {"id": 7002, "value": 77}, {"id": 7003, "value": 42},
                              {"id": 7005, "value": "asset-secret-id"}]})
        values = record.source_attributes
        assert values[_key("7001")] == "Alan Agent" and values[_key("7002")] == "Acme Rockets"
        assert values[_key("7003")] == "42"
        assert values[_key("assignee")] == "Alan Agent" and values[_key("group")] == "Technical Support"
        assert values[_key("followers")] == ["Alan Agent"] and values[_key("agent_status")] == "Escalated to tier 3"
        assert "asset-secret-id" not in json.dumps(values)
        assert [c for c in datasource.mock_calls if not str(c).startswith("call.list_ticket_fields")] == []

    async def test_a_linked_user_no_page_named_reads_unknown(self, zendesk_connector, values_on) -> None:
        await self._load(zendesk_connector)
        record = await _ticket_record(zendesk_connector, {"id": 502, "custom_fields": [{"id": 7001, "value": 404}]})
        assert is_unreadable(record.source_attributes[_key("7001")])
        assert "lookup" in zendesk_connector._ticket_values_unread

    async def test_the_custom_status_read_keeps_the_agent_labels(self, zendesk_connector) -> None:
        _ready(zendesk_connector)
        del zendesk_connector._fetch_custom_status_labels
        zendesk_connector._call_api_with_retry = AsyncMock(return_value=_make_response(data={"custom_statuses": [
            {"id": 501, "agent_label": "Escalated to tier 3", "end_user_label": "In Progress"},
            {"id": 502, "agent_label": "", "end_user_label": "Open"}]}))
        assert await zendesk_connector._fetch_custom_status_labels() == {"501": "In Progress", "502": "Open"}
        assert zendesk_connector._custom_status_agent_labels == {"501": "Escalated to tier 3"}

    async def test_a_failed_custom_status_read_leaves_no_agent_label_from_before(self, zendesk_connector) -> None:
        _ready(zendesk_connector)
        del zendesk_connector._fetch_custom_status_labels
        zendesk_connector._custom_status_agent_labels = {"501": "Stale"}
        zendesk_connector._call_api_with_retry = AsyncMock(
            return_value=_make_response(success=False, status_code=403, error="Forbidden"))
        assert await zendesk_connector._fetch_custom_status_labels() == {}
        assert zendesk_connector._custom_status_agent_labels == {}


def test_a_single_tag_string_is_one_tag() -> None:
    """The Ticket schema allows tags as one string; dropped, the ticket would read as holding no tag."""
    out, _ = builtin_values({"id": 1, "tags": "vip"}, _names())
    assert out["tags"] == ["vip"]


def test_the_lookup_map_names_every_type_it_keeps() -> None:
    assert set(custom_fields.LOOKUP_TYPES) == {"lookup", "multi_lookup"}
    assert not set(custom_fields.LOOKUP_TYPES) & custom_fields.NOT_ATTRIBUTES
