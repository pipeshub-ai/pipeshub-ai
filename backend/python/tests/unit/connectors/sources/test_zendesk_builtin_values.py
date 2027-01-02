"""Zendesk ticket properties kept as attributes beside the custom fields, and the task due date as a ticket field.

Who sees each built-in value is read from Zendesk's end-user view of a ticket (the Requests API): the channel is open
to every reader, everything else is staff-only and so served to nobody until a staff grant exists. A value the pages
did not name is unknown, never none. Internal notes and their authors never reach a value.
"""

# ruff: noqa: F811 - the connector fixtures are imported from the connector's suite and taken as arguments

from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.attributes.kit import AttributeKit, source_field_id
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    SavedRecords,
)
from app.connectors.sources.zendesk import connector as zd
from app.connectors.sources.zendesk import custom_fields
from app.connectors.sources.zendesk.connector import SYNC_POINT_KEY, TICKET_VALUES_MODEL
from app.connectors.sources.zendesk.custom_fields import (
    BUILTIN_DEFINITIONS,
    BUILTIN_SPECS,
    SOURCE,
    TicketNames,
    builtin_values,
)
from app.connectors.sources.zendesk.declaration import (
    ZENDESK_DECLARATION,
    ZENDESK_DUE_DECLARATION,
)
from app.models import entities
from app.models.entities import TicketRecord
from app.modules.attributes.claims import Unreadable, is_unreadable, unreadable_reason
from app.modules.attributes.coverage import BUILDING, INDEXED, CoverageStore
from app.modules.attributes.definition import AttributeType, Cardinality, Visibility
from app.modules.retrieval.record_query import attributes as attr
from app.services.graph_db import attr_rev
from tests.unit.connectors.attributes import zendesk_world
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
ORG = "org-zd-1"
STAFF_ONLY = frozenset({"organization", "tags", "brand", "ticket_form", "satisfaction", "solved_at"})
NAMES = TicketNames(
    organizations={"77": "Acme Rockets"}, brands={"5": "Rocket Support"}, forms={"9": "Hardware fault"},
    metric_sets={"501": {"ticket_id": 501, "solved_at": "2026-02-03T10:00:00Z"}, "502": {"ticket_id": 502,
                                                                                         "solved_at": None}},
)
TICKET = {
    "id": 501, "via": {"channel": "email", "source": {"from": {"address": "someone@example.com"}}},
    "tags": ["vip", "hardware", ""], "organization_id": 77, "brand_id": 5, "ticket_form_id": 9,
    "satisfaction_rating": {"id": 3, "score": "good", "comment": "the agent Wilma Quill was rude"},
}


def _key(field_id: str) -> str:
    return f"{CONN}/{field_id}"


@pytest.fixture
def values_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.ZENDESK}))


@pytest.fixture
def claims_on(monkeypatch: pytest.MonkeyPatch, values_on: None) -> None:
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)


# ---------------------------------------------------------------------------------------------------- the catalog map

class TestBuiltinMap:
    def _defs(self) -> dict[str, Any]:
        found = AttributeKit(SOURCE, CONN, "ZENDESK").definitions([*zendesk_world.TICKET_FIELDS, *BUILTIN_DEFINITIONS])
        return {source_field_id(d): d for d in found.definitions}

    def test_each_builtin_is_keyed_by_its_word_beside_the_custom_fields(self) -> None:
        defs = self._defs()
        assert set(defs) == zendesk_world.ATTRIBUTE_IDS | set(BUILTIN_SPECS)
        assert defs["tags"].cardinality is Cardinality.MANY
        assert defs["solved_at"].type is AttributeType.DATE
        assert defs["satisfaction"].type is AttributeType.ENUM
        assert {v for v, _ in defs["satisfaction"].enum_values} == {"offered", "unoffered", "good", "bad"}

    def test_only_the_channel_is_open_and_the_rest_are_staff_only(self) -> None:
        defs = self._defs()
        assert defs["via_channel"].visibility is Visibility.RECORD
        assert {f for f in BUILTIN_SPECS if defs[f].visibility is Visibility.RESTRICTED} == STAFF_ONLY

    def test_a_field_list_item_without_the_mark_is_never_a_builtin(self) -> None:
        # Zendesk's own items never carry the mark; one that only shares a word id is judged as a custom field.
        assert SOURCE.field_spec({"id": "tags", "title": "Tags"}) is None

    def test_builtins_come_first_so_the_custom_fields_cannot_push_them_out(self) -> None:
        fields = [{"id": 360000 + i, "type": "text", "title": f"F{i}", "visible_in_portal": True, "active": True}
                  for i in range(10)]
        found = AttributeKit(SOURCE, CONN, "ZENDESK").definitions([*fields, *BUILTIN_DEFINITIONS], max_fetched=7)
        assert set(found.fetched) == set(BUILTIN_SPECS)


# ------------------------------------------------------------------------------------------------- reading values

class TestBuiltinValues:
    def test_each_value_is_read_from_the_ticket_and_the_names_its_pages_sideload(self) -> None:
        values, unread = builtin_values(TICKET, NAMES)
        assert values == {
            "via_channel": "email", "tags": ["vip", "hardware"], "organization": "Acme Rockets",
            "brand": "Rocket Support", "ticket_form": "Hardware fault", "satisfaction": "good",
            "solved_at": "2026-02-03T10:00:00Z",
        }
        assert unread == frozenset()

    def test_a_rating_comment_and_the_via_address_are_never_kept(self) -> None:
        text = json.dumps(builtin_values(TICKET, NAMES)[0])
        assert "Wilma" not in text and "rude" not in text and "someone@example.com" not in text

    @pytest.mark.parametrize(("channel", "expected"), [(4, "mail"), (" Web ", "web"), (55, "any_channel")])
    def test_a_channel_number_reads_as_its_via_type(self, channel: object, expected: str) -> None:
        assert builtin_values({"id": 502, "via": {"channel": channel}}, NAMES)[0]["via_channel"] == expected

    @pytest.mark.parametrize("field", ["organization", "brand", "ticket_form"])
    def test_an_id_no_sideload_named_is_unread_not_none(self, field: str) -> None:
        ticket = {**TICKET, "organization_id": 1, "brand_id": 2, "ticket_form_id": 3}
        values, unread = builtin_values(ticket, NAMES)
        assert values[field] is Unreadable.READ_FAILED and field in unread

    def test_unknown_channel_and_score_are_unread(self) -> None:
        values, unread = builtin_values({"id": 502, "via": {"channel": 9999},
                                         "satisfaction_rating": {"score": "great"}}, NAMES)
        assert {"via_channel", "satisfaction"} <= unread
        assert values["via_channel"] is values["satisfaction"] is Unreadable.READ_FAILED

    @pytest.mark.parametrize(("rating", "score"), [("offered", "offered"), ("unoffered", "unoffered"),
                                                    (" Good ", "good"), ("bad", "bad")])
    def test_a_rating_given_as_its_state_alone_is_that_score(self, rating: str, score: str) -> None:
        values, unread = builtin_values({"id": 502, "satisfaction_rating": rating}, NAMES)
        assert values["satisfaction"] == score and "satisfaction" not in unread

    @pytest.mark.parametrize("rating", ["great", "", 5, True, ["good"], {"score": None}, {"id": 3}])
    def test_a_rating_of_any_other_shape_is_unread_not_none(self, rating: object) -> None:
        values, unread = builtin_values({"id": 502, "satisfaction_rating": rating}, NAMES)
        assert values["satisfaction"] is Unreadable.READ_FAILED and "satisfaction" in unread

    def test_no_rating_on_a_plan_without_csat_is_none_not_unread(self) -> None:
        values, unread = builtin_values({"id": 502, "satisfaction_rating": None}, NAMES)
        assert "satisfaction" not in values and "satisfaction" not in unread

    def test_no_metric_set_leaves_the_solved_date_unread_and_an_unsolved_one_has_none(self) -> None:
        values, unread = builtin_values({"id": 999}, NAMES)
        assert values["solved_at"] is Unreadable.READ_FAILED and "solved_at" in unread
        values, unread = builtin_values({"id": 502}, NAMES)
        assert "solved_at" not in values and "solved_at" not in unread

    def test_fields_a_ticket_does_not_hold_are_none_not_unread(self) -> None:
        values, unread = builtin_values({"id": 502}, NAMES)
        assert values == {} and unread == frozenset()


# ------------------------------------------------------------------------------------------------- the connector

async def _load(connector: Any) -> None:  # noqa: ANN401
    _wire(connector, [_fields_page(zendesk_world.TICKET_FIELDS, None)])
    await connector._load_ticket_fields()


def _page() -> dict[str, Any]:
    return {
        "tickets": [TICKET],
        "organizations": [{"id": 77, "name": "Acme Rockets"}], "brands": [{"id": 5, "name": "Rocket Support"}],
        "ticket_forms": [{"id": 9, "name": "Hardware fault"}],
        "metric_sets": [{"ticket_id": 501, "solved_at": "2026-02-03T10:00:00Z"}],
    }


class TestConnector:
    async def test_the_builtins_are_registered_on_every_pass(self, zendesk_connector) -> None:
        await _load(zendesk_connector)
        assert set(BUILTIN_SPECS) <= set(zendesk_connector._ticket_fields.fetched)

    async def test_values_come_off_the_page_and_its_sideloads(self, zendesk_connector, values_on) -> None:
        await _load(zendesk_connector)
        zendesk_connector._cache_value_sideloads(_page())
        record = await _ticket_record(zendesk_connector, TICKET)
        attrs = record.source_attributes
        assert attrs[_key("organization")] == "Acme Rockets"
        assert attrs[_key("brand")] == "Rocket Support"
        assert attrs[_key("ticket_form")] == "Hardware fault"
        assert attrs[_key("via_channel")] == "email"
        assert attrs[_key("tags")] == ["vip", "hardware"]
        assert attrs[_key("satisfaction")] == "good"
        assert attrs[_key("solved_at")] == "2026-02-03T10:00:00Z"
        assert zendesk_connector._ticket_values_unread == set()

    async def test_a_value_that_could_not_be_read_is_stored_unreadable_not_left_out(
            self, zendesk_connector, values_on) -> None:
        """Left out, the ticket's current claim would say it holds no channel, and a filter on it would answer "none"."""
        await _load(zendesk_connector)
        zendesk_connector._cache_value_sideloads(_page())
        record = await _ticket_record(zendesk_connector, {**TICKET, "via": {"channel": 9999}, "brand_id": 404})
        attrs = record.source_attributes
        assert unreadable_reason(attrs[_key("via_channel")]) is Unreadable.READ_FAILED
        assert is_unreadable(attrs[_key("brand")])
        assert attrs[_key("organization")] == "Acme Rockets"
        assert zendesk_connector._ticket_values_unread == {"via_channel", "brand"}

    async def test_one_shown_ticket_sideloads_its_metric_set_as_one_object(self, zendesk_connector) -> None:
        zendesk_connector._cache_value_sideloads({"ticket": TICKET, "metric_set": {"ticket_id": 501, "solved_at": "x"}})
        assert zendesk_connector._sideloaded_metric_sets["501"]["solved_at"] == "x"

    async def test_a_list_payload_names_nothing(self, zendesk_connector) -> None:
        zendesk_connector._cache_value_sideloads([{"id": 77, "name": "Not an organization"}])
        assert all(not names for names in zendesk_connector._sideloaded_names.values())

    async def test_internal_note_authors_and_comments_reach_no_value(self, zendesk_connector, values_on) -> None:
        await _load(zendesk_connector)
        page = {**_page(), "users": [{"id": 66, "name": "Hidden Agent Ostrander", "role": "agent"}],
                "comments": [{"author_id": 66, "public": False, "body": "internal: refund approved"}]}
        zendesk_connector._cache_value_sideloads(page)
        record = await _ticket_record(zendesk_connector, TICKET)
        text = json.dumps(record.source_attributes)
        assert "Ostrander" not in text and "refund" not in text and "66" not in text

    def test_the_page_sideloads_are_asked_only_while_values_are_written(
            self, zendesk_connector, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
        assert zendesk_connector._ticket_includes("users,groups,organizations") == "users,groups,organizations"
        monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.ZENDESK}))
        assert zendesk_connector._ticket_includes("users").split(",") == [
            "users", "organizations", "brands", "ticket_forms", "metric_sets"]
        assert "slas" not in zendesk_connector._ticket_includes("users")


class TestCoverage:
    async def _run(self, connector: Any, unread: set[str], stored: dict[str, str] | None = None) -> dict[str, str]:  # noqa: ANN401
        await _load(connector)
        if stored:
            await CoverageStore(connector.config_service).update(ORG, CONN, lambda _c: dict(stored))
        connector._ticket_sync_complete = True
        connector._ticket_values_unread = set(unread)
        await connector._record_ticket_field_coverage(every_ticket_read=True)
        return await CoverageStore(connector.config_service).load(ORG, CONN)

    async def test_a_field_some_ticket_held_unread_is_indexed_with_the_rest(self, zendesk_connector, claims_on) -> None:
        """That ticket stores the value as unreadable, so it reads unknown; held back from ``indexed``, a value that is
        never readable would owe a full read of every ticket on every run."""
        states = await self._run(zendesk_connector, {"organization"})
        assert states[_key("organization")] == INDEXED
        assert states[_key("tags")] == INDEXED and states[_key("360001")] == INDEXED
        zendesk_connector.records_sync_point.read_sync_point = AsyncMock(return_value={"lastEndTime": 100})
        assert await zendesk_connector._ticket_field_coverage_owed() is False

    async def test_an_indexed_field_read_unread_later_stays_indexed(self, zendesk_connector, claims_on) -> None:
        await _load(zendesk_connector)
        indexed = {d.key: INDEXED for d in zendesk_connector._ticket_fields.definitions}
        states = await self._run(zendesk_connector, {"brand"}, stored=indexed)
        assert states[_key("brand")] == INDEXED
        assert states[_key("tags")] == INDEXED

    async def test_an_incomplete_pass_still_leaves_every_fetched_key_building(self, zendesk_connector,
                                                                              claims_on) -> None:
        await _load(zendesk_connector)
        zendesk_connector._ticket_sync_complete = False
        await zendesk_connector._record_ticket_field_coverage(every_ticket_read=True)
        states = await CoverageStore(zendesk_connector.config_service).load(ORG, CONN)
        assert states[_key("organization")] == BUILDING and states[_key("tags")] == BUILDING


# ------------------------------------------------------------------------------------------- what end users see

def test_an_end_user_can_name_the_channel_and_no_staff_only_builtin() -> None:
    found = AttributeKit(SOURCE, "zd", "ZENDESK").definitions(list(BUILTIN_DEFINITIONS))
    visible = attr.visible(found.definitions, ["zd"])
    assert set(visible) == {"zd/via_channel"}
    errors = set()
    for field in sorted(STAFF_ONLY | {"404"}):
        with pytest.raises(attr.UnknownAttribute) as raised:
            attr.bind(q(where=[{"field": f"zd/{field}", "in": ["x"]}]), visible)
        errors.add(str(raised.value).replace(f"zd/{field}", "<key>"))
    # A staff-only key reads as a key that does not exist.
    assert len(errors) == 1


# ------------------------------------------------------------------------------------------------- the due date

def _account_zone(connector: Any, name: object = "UTC") -> AsyncMock:  # noqa: ANN401
    """Zendesk's account settings naming ``name`` as the account's IANA time zone."""
    settings = AsyncMock(return_value=SimpleNamespace(
        success=True, status_code=200, headers={},
        data={"settings": {"localization": {"time_zone": "Display name", "iana_time_zone": name}}}))
    connector._show_account_settings = settings
    return settings


def _midnight(day: dt.date) -> int:
    return int(dt.datetime(day.year, day.month, day.day, tzinfo=dt.UTC).timestamp() * 1000)


async def test_no_due_date_is_written_before_the_ticket_values_are(zendesk_connector,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """Written earlier, the tickets the values' first full read had not yet reached would read "no due date"."""
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
    settings = _account_zone(zendesk_connector, "UTC")
    record = await _ticket_record(zendesk_connector, {"id": 601, "type": "task", "due_at": "2026-03-05T12:00:00Z"})
    assert record.due_date is None
    settings.assert_not_awaited()


@pytest.mark.usefixtures("values_on")
class TestDueDate:
    """Zendesk takes a date only and stores an instant "based on the time zone of the user who set the due time"; the
    day is read in the account's zone, the one every profile starts with."""

    @pytest.mark.parametrize(("zone", "due_at", "day"), [
        # Noon on 5 March at UTC+13 is 23:00 UTC on 4 March: the UTC date is the day before.
        ("Pacific/Tongatapu", "2026-03-04T23:00:00Z", dt.date(2026, 3, 5)),
        # Noon on 5 March at UTC-11 is 23:00 UTC on 5 March.
        ("Pacific/Pago_Pago", "2026-03-05T23:00:00Z", dt.date(2026, 3, 5)),
        # The same instant is another day at UTC-11.
        ("Pacific/Pago_Pago", "2026-03-04T23:00:00Z", dt.date(2026, 3, 4)),
        ("UTC", "2026-03-05T12:00:00Z", dt.date(2026, 3, 5)),
        ("Europe/Berlin", "2026-03-05T23:30:00-05:00", dt.date(2026, 3, 6)),
    ])
    async def test_the_day_is_the_one_the_account_zone_shows(self, zendesk_connector, zone: str, due_at: str,
                                                             day: dt.date) -> None:
        _account_zone(zendesk_connector, zone)
        record = await _ticket_record(zendesk_connector, {"id": 601, "type": "task", "due_at": due_at})
        assert record.due_date == _midnight(day)

    async def test_the_zone_is_read_once_a_run(self, zendesk_connector) -> None:
        settings = _account_zone(zendesk_connector, "Pacific/Tongatapu")
        for ticket_id in (601, 602, 603):
            await _ticket_record(zendesk_connector, {"id": ticket_id, "due_at": "2026-03-04T23:00:00Z"})
        settings.assert_awaited_once()

    @pytest.mark.parametrize("due_at", [None, ""])
    async def test_no_due_date_stores_none_and_reads_no_settings(self, zendesk_connector, due_at: object) -> None:
        settings = _account_zone(zendesk_connector)
        record = await _ticket_record(zendesk_connector, {"id": 602, "due_at": due_at})
        assert record.due_date is None
        settings.assert_not_awaited()

    @pytest.mark.parametrize("name", [None, "", "Not/AZone", 5])
    async def test_an_unknown_zone_keeps_the_stored_day_and_is_not_read_again_this_run(
            self, zendesk_connector, mock_data_entities_processor, name: object) -> None:
        settings = _account_zone(zendesk_connector, name)
        typed = self._stored(mock_data_entities_processor, {"601"})
        kept = await _ticket_record(zendesk_connector, {"id": 601, "due_at": "2026-03-05T12:00:00Z"})
        new = await _ticket_record(zendesk_connector, {"id": 602, "due_at": "2026-03-05T12:00:00Z"})
        assert kept.due_date == typed.due_date and new.due_date is None
        assert zendesk_connector._due_dates_unread == {"601", "602"}
        settings.assert_awaited_once()

    @staticmethod
    def _stored(processor: Any, stored_ids: set[str]) -> Any:  # noqa: ANN401
        """The lookup contract: the external-id read gives a base Record, which holds no due date; only the typed
        read gives the stored ticket's."""
        base = SimpleNamespace(id="rec-601", version=1, source_updated_at=0, source_attributes=None)
        typed = MagicMock(spec=TicketRecord)
        typed.due_date = _midnight(dt.date(2026, 3, 1))

        async def lookup(connector_id: str, external_record_id: str, **_: Any) -> Any:  # noqa: ANN401
            return base if external_record_id in stored_ids else None

        processor.get_record_by_external_id = AsyncMock(side_effect=lookup)
        processor.get_typed_record_by_external_id = AsyncMock(return_value=typed)
        return typed

    async def test_a_stored_ticket_whose_typed_read_fails_is_set_aside_not_cleared(
            self, zendesk_connector, mock_data_entities_processor) -> None:
        """Saved with no date, the stored due date would be gone: an outage is not an absence."""
        _account_zone(zendesk_connector, None)
        self._stored(mock_data_entities_processor, {"601"})
        mock_data_entities_processor.get_typed_record_by_external_id = AsyncMock(side_effect=RuntimeError("down"))
        with pytest.raises(RuntimeError):
            await _ticket_record(zendesk_connector, {"id": 601, "due_at": "2026-03-05T12:00:00Z"})
        assert zendesk_connector._due_dates_unread == set()

    @pytest.mark.parametrize(("answer", "reason", "status"), [
        (SimpleNamespace(success=False, status_code=403, headers={}, data=None, error="Forbidden"), "refused", 403),
        (SimpleNamespace(success=True, status_code=200, headers={},
                         data={"settings": {"localization": {"locale_ids": [1]}}}), "no_zone", 200),
        (SimpleNamespace(success=True, status_code=200, headers={},
                         data={"settings": {"localization": {"iana_time_zone": "Not/AZone"}}}), "unknown_zone", 200),
    ])
    async def test_the_failure_line_says_which_step_failed_and_zendesks_status(
            self, zendesk_connector, monkeypatch: pytest.MonkeyPatch, answer: Any, reason: str, status: int) -> None:  # noqa: ANN401
        """A refused read needs an admin; a settings answer naming no zone does not. No vendor text is logged."""
        logged = MagicMock()
        monkeypatch.setattr(zd.error_class, "log_failure", logged)
        zendesk_connector._show_account_settings = AsyncMock(return_value=answer)
        await _ticket_record(zendesk_connector, {"id": 601, "due_at": "2026-03-05T12:00:00Z"})
        (_, event, _), fields = logged.call_args
        assert event == "zendesk.account_time_zone.unread"
        assert fields["reason"] == reason and fields["status_code"] == status
        assert fields["include_error_text"] is False

    async def test_a_refused_settings_read_keeps_the_stored_day(self, zendesk_connector) -> None:
        zendesk_connector._show_account_settings = AsyncMock(return_value=SimpleNamespace(
            success=False, status_code=403, headers={}, data=None, error="Forbidden"))
        record = await _ticket_record(zendesk_connector, {"id": 601, "due_at": "2026-03-05T12:00:00Z"})
        assert record.due_date is None and zendesk_connector._due_dates_unread == {"601"}

    @pytest.mark.parametrize("due_at", ["soon", 5])
    async def test_an_unreadable_due_date_raises_rather_than_reading_as_none(self, zendesk_connector,
                                                                             due_at: object) -> None:
        _account_zone(zendesk_connector)
        with pytest.raises(ValueError):
            await _ticket_record(zendesk_connector, {"id": 601, "due_at": due_at})

    async def test_a_ticket_whose_day_cannot_be_read_is_still_saved(
            self, zendesk_connector, mock_data_entities_processor) -> None:
        """Its content and grants are current; only the day waits for the zone."""
        _ready(zendesk_connector)
        _account_zone(zendesk_connector, None)
        mock_data_entities_processor.on_new_records = AsyncMock(return_value=SavedRecords([], []))
        tickets = [{"id": 701, "subject": "Task", "status": "open", "type": "task", "due_at": "2026-03-05T12:00:00Z"},
                   {"id": 702, "subject": "Question", "status": "open"}]

        _, _, failed = await zendesk_connector._process_ticket_batch(tickets)

        assert failed == []
        saved = mock_data_entities_processor.on_new_records.await_args.args[0]
        assert [record.external_record_id for record, _ in saved] == ["701", "702"]
        assert zendesk_connector._due_dates_unread == {"701"}

    async def test_a_new_run_reads_the_zone_again(self, zendesk_connector) -> None:
        settings = _account_zone(zendesk_connector, None)
        await _ticket_record(zendesk_connector, {"id": 601, "due_at": "2026-03-05T12:00:00Z"})
        zendesk_connector._account_time_zone = None  # what the run start sets
        _account_zone(zendesk_connector, "UTC")
        record = await _ticket_record(zendesk_connector, {"id": 601, "due_at": "2026-03-05T12:00:00Z"})
        assert record.due_date == _midnight(dt.date(2026, 3, 5))
        settings.assert_awaited_once()

    def test_the_tickets_kept_for_their_day_are_bounded(self, zendesk_connector) -> None:
        zendesk_connector._due_dates_unread = {str(i) for i in range(zd.DUE_DATE_RETRY_CAP)}
        assert zendesk_connector._due_date_state(set(), beyond=False)["dueDatesBeyondRetry"] is False
        state = zendesk_connector._due_date_state({"x"}, beyond=False)
        assert len(state["dueDatePendingIds"]) == zd.DUE_DATE_RETRY_CAP and state["dueDatesBeyondRetry"] is True


@pytest.mark.usefixtures("values_on")
class TestDueDateRetry:
    """A ticket saved with its stored day is read again by id once a run reads the account's zone, and only then."""

    @staticmethod
    def _sync(connector: Any, state: dict[str, Any]) -> tuple[Any, dict[str, Any]]:  # noqa: ANN401
        datasource = _ready(connector)
        datasource.incremental_tickets = AsyncMock(return_value=_make_response(data={
            "tickets": [{"id": 9, "subject": "s", "group_id": 7, "status": "open", "type": "task",
                         "due_at": "2026-03-05T12:00:00Z", "updated_at": "2026-01-01T00:00:00Z"}],
            "end_of_stream": True,
        }))
        datasource.show_ticket = AsyncMock(return_value=_make_response(data={
            "ticket": {"id": 1, "subject": "s", "group_id": 7, "status": "open", "type": "task",
                       "due_at": "2026-03-05T12:00:00Z"},
        }))
        return datasource, _stateful_sync_points(connector, {SYNC_POINT_KEY: {"lastEndTime": 100, **state}})

    async def test_while_the_zone_is_unread_no_kept_ticket_is_read_and_the_list_grows(self, zendesk_connector) -> None:
        settings = _account_zone(zendesk_connector, None)
        datasource, states = self._sync(zendesk_connector, {"dueDatePendingIds": ["1"]})

        await zendesk_connector._sync_tickets()

        datasource.show_ticket.assert_not_awaited()
        settings.assert_awaited_once()
        assert states[SYNC_POINT_KEY]["dueDatePendingIds"] == ["1", "9"]
        assert states[SYNC_POINT_KEY]["pendingTicketIds"] == []

    async def test_once_the_zone_reads_the_kept_tickets_are_read_again(self, zendesk_connector) -> None:
        _account_zone(zendesk_connector, "UTC")
        datasource, states = self._sync(zendesk_connector, {"dueDatePendingIds": ["1"]})

        await zendesk_connector._sync_tickets()

        datasource.show_ticket.assert_awaited_once()
        assert states[SYNC_POINT_KEY]["dueDatePendingIds"] == []
        assert states[SYNC_POINT_KEY]["dueDatesBeyondRetry"] is False
        assert states[SYNC_POINT_KEY]["grantModel"] == TICKET_VALUES_MODEL

    async def test_tickets_past_the_cap_ask_for_one_full_read_once_the_zone_reads(self, zendesk_connector) -> None:
        _account_zone(zendesk_connector, "UTC")
        _, states = self._sync(zendesk_connector, {"dueDatesBeyondRetry": True, "grantModel": TICKET_VALUES_MODEL})

        await zendesk_connector._sync_tickets()

        assert states[SYNC_POINT_KEY]["grantModel"] is None
        assert states[SYNC_POINT_KEY]["dueDatesBeyondRetry"] is False

    async def test_tickets_past_the_cap_wait_while_the_zone_is_unread(self, zendesk_connector) -> None:
        _account_zone(zendesk_connector, None)
        _, states = self._sync(zendesk_connector, {"dueDatesBeyondRetry": True, "grantModel": TICKET_VALUES_MODEL})

        await zendesk_connector._sync_tickets()

        assert states[SYNC_POINT_KEY]["grantModel"] == TICKET_VALUES_MODEL
        assert states[SYNC_POINT_KEY]["dueDatesBeyondRetry"] is True


@pytest.mark.usefixtures("values_on")
async def test_tickets_the_group_cleanup_saved_without_their_day_are_kept_for_a_retry(
        zendesk_connector, mock_tx_store) -> None:
    """The cleanup re-reads a deleted group's tickets after the ticket stage wrote the sync point. Each is on the list
    before its re-read saves it: recorded after, a run stopped in between would leave it read again by nothing."""
    states = _stateful_sync_points(zendesk_connector, {
        SYNC_POINT_KEY: {"lastEndTime": 100, "dueDatePendingIds": ["5"], "dueDatesBeyondRetry": False},
        "zendesk_ticket_groups": {"groupIds": ["group_7", "group_8"]},
    })
    zendesk_connector._current_ticket_group_ids = ["group_7"]
    zendesk_connector._delete_empty_record_groups = AsyncMock(side_effect=[["group_8"], []])
    zendesk_connector._ticket_ids_in_groups = AsyncMock(return_value=["1"])
    _account_zone(zendesk_connector, None)

    async def reread(ticket_ids: list[str]) -> set[str]:
        assert "1" in states[SYNC_POINT_KEY]["dueDatePendingIds"], "kept only after the re-read saved it"
        zendesk_connector._due_dates_unread.update(ticket_ids)
        return set()

    zendesk_connector._retry_pending_tickets = AsyncMock(side_effect=reread)

    await zendesk_connector._delete_removed_ticket_group_folders()

    assert states[SYNC_POINT_KEY]["dueDatePendingIds"] == ["1", "5"]
    assert states[SYNC_POINT_KEY]["lastEndTime"] == 100


@pytest.mark.usefixtures("values_on")
async def test_the_group_cleanup_keeps_nothing_while_the_zone_reads(zendesk_connector, mock_tx_store) -> None:
    states = _stateful_sync_points(zendesk_connector, {
        SYNC_POINT_KEY: {"lastEndTime": 100, "dueDatePendingIds": ["5"]},
        "zendesk_ticket_groups": {"groupIds": ["group_7", "group_8"]},
    })
    zendesk_connector._current_ticket_group_ids = ["group_7"]
    zendesk_connector._delete_empty_record_groups = AsyncMock(side_effect=[["group_8"], []])
    zendesk_connector._ticket_ids_in_groups = AsyncMock(return_value=["1"])
    zendesk_connector._retry_pending_tickets = AsyncMock(return_value=set())
    _account_zone(zendesk_connector, "UTC")

    await zendesk_connector._delete_removed_ticket_group_folders()

    assert states[SYNC_POINT_KEY]["dueDatePendingIds"] == ["5"]


def test_the_due_date_is_declared_only_while_it_is_written(zendesk_connector,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """A declaration names only what the connector writes, and the due date is written only with the values."""
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
    off = zendesk_connector.connector_declaration()
    off.validate()
    assert off.record_types[0].field("due") is None and off.version == 1
    assert custom_fields.SOURCE.declaration() is off
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.ZENDESK}))
    on = zendesk_connector.connector_declaration()
    on.validate()
    field = on.record_types[0].field("due")
    assert field is not None and field.since == on.version == 2
    assert custom_fields.SOURCE.declaration() is on


def test_the_declaration_names_no_staff_only_builtin() -> None:
    text = "".join(d.validate() + repr(d) for d in (ZENDESK_DECLARATION, ZENDESK_DUE_DECLARATION))
    for field in STAFF_ONLY:
        assert BUILTIN_SPECS[field].label not in text


def test_the_builtin_ids_cannot_meet_a_custom_field_id() -> None:
    assert not any(f.isdigit() for f in custom_fields.BUILTIN_SPECS)

