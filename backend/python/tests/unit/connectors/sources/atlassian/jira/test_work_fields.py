"""Reading where a Jira issue stands from the fields the issue search returns."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.atlassian.jira.work_fields import (
    StoredTicketUnreadError,
    WorkFieldIds,
    jira_state_category,
    sprint_names,
    stored_work_ticket,
    story_points_of,
    with_stored_work_fields,
    work_field_ids,
    work_fields_of,
)
from app.connectors.sources.atlassian.jira.work_periods import sprint_period
from app.models.entities import Record, RecordType, TicketRecord
from app.models.work_state import StateCategory

SPRINT_SCHEMA = "com.pyxis.greenhopper.jira:gh-sprint"
FLOAT_SCHEMA = "com.atlassian.jira.plugin.system.customfieldtypes:float"
ESTIMATE_SCHEMA = "com.pyxis.greenhopper.jira:jsw-story-points"


def field(field_id: str, name: str, custom: str | None) -> dict:
    schema = {"type": "number"}
    if custom:
        schema["custom"] = custom
    return {"id": field_id, "name": name, "custom": bool(custom), "schema": schema}


def status(key: str | None, name: str = "Status") -> dict:
    return {"name": name, "statusCategory": {"key": key, "name": name} if key else None}


class TestFieldDiscovery:
    def test_ids_come_from_each_sites_own_field_list(self) -> None:
        site_a = [
            field("summary", "Summary", None),
            field("customfield_10020", "Sprint", SPRINT_SCHEMA),
            field("customfield_10016", "Story point estimate", ESTIMATE_SCHEMA),
        ]
        site_b = [
            field("customfield_10104", "Sprint", SPRINT_SCHEMA),
            field("customfield_10106", "Story Points", FLOAT_SCHEMA),
        ]

        assert work_field_ids(site_a) == WorkFieldIds(("customfield_10020",), ("customfield_10016",))
        assert work_field_ids(site_b) == WorkFieldIds(("customfield_10104",), ("customfield_10106",))

    def test_both_story_point_fields_are_kept_when_a_site_has_both(self) -> None:
        ids = work_field_ids([
            field("customfield_10016", "Story point estimate", ESTIMATE_SCHEMA),
            field("customfield_10028", "Story Points", FLOAT_SCHEMA),
        ])

        assert ids.story_points == ("customfield_10016", "customfield_10028")

    def test_a_float_field_with_another_name_is_not_story_points(self) -> None:
        ids = work_field_ids([field("customfield_10050", "Budget", FLOAT_SCHEMA)])

        assert ids == WorkFieldIds()
        assert ids.custom_fields() == []

    def test_a_field_list_that_is_not_a_list_is_unknown_not_empty(self) -> None:
        assert work_field_ids({"errorMessages": ["no"]}) is None

    @pytest.mark.parametrize("rows", [[None], [field("customfield_10020", "Sprint", SPRINT_SCHEMA), "customfield_10016"]])
    def test_a_field_list_with_a_row_that_is_not_an_object_is_unknown_not_empty(self, rows: list[object]) -> None:
        assert work_field_ids(rows) is None

    def test_an_empty_field_list_is_a_site_with_no_work_fields(self) -> None:
        assert work_field_ids([]) == WorkFieldIds()


class TestStateCategory:
    @pytest.mark.parametrize(("key", "expected"), [
        ("new", StateCategory.NOT_STARTED),
        ("indeterminate", StateCategory.IN_PROGRESS),
        ("done", StateCategory.DONE),
        ("undefined", None),
        (None, None),
    ])
    def test_jira_status_category_maps_to_the_shared_one(self, key, expected) -> None:
        assert jira_state_category(status(key), None) is expected

    @pytest.mark.parametrize("resolution", ["Won't Do", "won’t do", "WONT FIX", "Duplicate", "Cannot Reproduce", "Declined"])
    def test_done_with_a_not_to_be_done_resolution_is_cancelled(self, resolution) -> None:
        assert jira_state_category(status("done"), {"name": resolution}) is StateCategory.CANCELLED

    def test_done_with_a_done_resolution_stays_done(self) -> None:
        assert jira_state_category(status("done"), {"name": "Done"}) is StateCategory.DONE

    def test_a_reopened_issue_that_kept_its_resolution_is_not_cancelled(self) -> None:
        assert jira_state_category(status("indeterminate"), {"name": "Duplicate"}) is StateCategory.IN_PROGRESS

    def test_no_status_is_unknown(self) -> None:
        assert jira_state_category(None, None) is None


class TestSprints:
    def test_cloud_sprints_put_the_active_one_first_then_future_then_closed_newest_first(self) -> None:
        value = [
            {"id": 3, "name": "ENG Sprint 3", "state": "closed", "completeDate": "2026-10-14T16:00:00.000Z"},
            {"id": 6, "name": "ENG Sprint 6", "state": "future"},
            {"id": 5, "name": "ENG Sprint 5", "state": "active", "startDate": "2026-10-28T09:00:00.000Z"},
            {"id": 4, "name": "ENG Sprint 4", "state": "closed", "completeDate": "2026-10-28T08:00:00.000Z"},
        ]

        assert sprint_names(value) == ["ENG Sprint 5", "ENG Sprint 6", "ENG Sprint 4", "ENG Sprint 3"]

    def test_data_center_sprint_strings_are_parsed_and_keep_commas_in_names(self) -> None:
        value = [
            "com.atlassian.greenhopper.service.sprint.Sprint@6f1a2b3c[id=11,rapidViewId=2,state=CLOSED,"
            "name=Sprint 11, hardening,startDate=2026-09-01T09:00:00.000+02:00,endDate=2026-09-14T17:00:00.000+02:00,"
            "completeDate=2026-09-15T10:00:00.000+02:00,activatedDate=<null>,sequence=11,goal=,autoStartStop=false]",
            "com.atlassian.greenhopper.service.sprint.Sprint@7a8b9c0d[id=12,rapidViewId=2,state=ACTIVE,"
            "name=Sprint 12,startDate=2026-09-15T09:00:00.000+02:00,endDate=2026-09-28T17:00:00.000+02:00,"
            "completeDate=<null>,activatedDate=<null>,sequence=12,goal=Ship search,autoStartStop=false]",
        ]

        assert sprint_names(value) == ["Sprint 12", "Sprint 11, hardening"]

    def test_closed_sprints_without_dates_fall_back_to_the_newest_id(self) -> None:
        value = [{"id": 1, "name": "A", "state": "closed"}, {"id": 2, "name": "B", "state": "closed"}]

        assert sprint_names(value) == ["B", "A"]

    @pytest.mark.parametrize("value", [None, [], "garbage", [{"state": "active"}], ["not a sprint"]])
    def test_no_or_unreadable_sprints_give_none(self, value) -> None:
        assert sprint_names(value) == []


class TestStoryPoints:
    def test_the_first_filled_field_wins(self) -> None:
        fields = {"customfield_10016": None, "customfield_10028": 8}

        assert story_points_of(fields, ("customfield_10016", "customfield_10028")) == 8.0

    @pytest.mark.parametrize("value", [None, "5", True])
    def test_a_missing_or_non_numeric_value_is_none(self, value) -> None:
        assert story_points_of({"customfield_10016": value}, ("customfield_10016",)) is None


class TestWorkFields:
    def test_unreadable_field_list_leaves_sprints_and_points_to_the_stored_ticket(self) -> None:
        work = work_fields_of({"status": status("new"), "labels": ["x"]}, None)
        stored = TicketRecord(
            org_id="o", record_name="r", record_type=RecordType.TICKET, external_record_id="1", version=0,
            origin="CONNECTOR", connector_name="JIRA", connector_id="c", mime_type="text/plain",
            iterations=["Sprint 5"], story_points=3.0,
        )

        kept = with_stored_work_fields(work, stored)

        assert kept["iterations"] == ["Sprint 5"] and kept["story_points"] == 3.0
        assert kept["labels"] == ["x"] and kept["state_category"] is StateCategory.NOT_STARTED

    def test_a_new_ticket_with_an_unreadable_field_list_has_none(self) -> None:
        kept = with_stored_work_fields(work_fields_of({}, None), None)

        assert "iterations" not in kept and "story_points" not in kept

    def test_a_base_record_supplies_nothing(self) -> None:
        stored = Record(
            org_id="o", record_name="r", record_type=RecordType.TICKET, external_record_id="1", version=0,
            origin="CONNECTOR", connector_name="JIRA", connector_id="c", mime_type="text/plain",
        )

        assert "iterations" not in with_stored_work_fields(work_fields_of({}, None), stored)


def _stored_ticket() -> TicketRecord:
    return TicketRecord(
        org_id="o", record_name="r", record_type=RecordType.TICKET, external_record_id="1", version=0,
        origin="CONNECTOR", connector_name="JIRA", connector_id="c", mime_type="text/plain",
        iterations=["Sprint 5"], iteration_ids=["jira-sprint-10000-5"], story_points=3.0,
    )


class TestWorkFieldsTheAnswerLeftOut:
    """A field configuration can hide a custom field from an issue: Jira leaves it out of the answer."""

    IDS = WorkFieldIds(sprint=("customfield_10020",), story_points=("customfield_10016",))

    def test_a_sprint_field_left_out_keeps_the_stored_sprints_and_reads_the_points(self) -> None:
        work = work_fields_of({"status": status("new"), "customfield_10016": 5}, self.IDS)

        kept = with_stored_work_fields(work, _stored_ticket())

        assert (kept["iterations"], kept["iteration_ids"], kept["story_points"]) == (
            ["Sprint 5"], ["jira-sprint-10000-5"], 5.0,
        )

    def test_a_story_point_field_left_out_keeps_the_stored_points_and_reads_the_sprints(self) -> None:
        work = work_fields_of({"status": status("new"), "customfield_10020": None}, self.IDS)

        kept = with_stored_work_fields(work, _stored_ticket())

        assert (kept["iterations"], kept["iteration_ids"], kept["story_points"]) == ([], [], 3.0)

    def test_fields_answered_empty_clear_the_stored_values(self) -> None:
        work = work_fields_of(
            {"status": status("new"), "customfield_10020": None, "customfield_10016": None}, self.IDS,
        )

        assert with_stored_work_fields(work, _stored_ticket()) == work
        assert (work["iterations"], work["iteration_ids"], work["story_points"]) == ([], [], None)

    def test_a_site_without_the_field_reads_it_as_empty(self) -> None:
        work = work_fields_of({"status": status("new")}, WorkFieldIds())

        assert (work["iterations"], work["iteration_ids"], work["story_points"]) == ([], [], None)

    def test_one_of_two_point_fields_answered_is_read(self) -> None:
        ids = WorkFieldIds(sprint=(), story_points=("customfield_10016", "customfield_10026"))

        assert work_fields_of({"customfield_10026": 8}, ids)["story_points"] == 8.0


class TestSprintIds:
    """Each work item names its sprints' ITERATION records by id, so two sprints of one name stay two."""

    IDS = WorkFieldIds(("customfield_10020",), ())

    def test_two_sprints_of_one_name_in_a_project_stay_two(self) -> None:
        fields = {
            "status": status("indeterminate"), "project": {"id": "10000", "key": "ENG"},
            "customfield_10020": [
                {"id": 41, "name": "Sprint 1", "state": "active"},
                {"id": 7, "name": "Sprint 1", "state": "closed", "completeDate": "2025-03-01T10:00:00.000Z"},
            ],
        }

        work = work_fields_of(fields, self.IDS)

        assert work["iterations"] == ["Sprint 1"]
        assert work["iteration_ids"] == ["jira-sprint-10000-41", "jira-sprint-10000-7"]

    def test_the_id_is_the_one_its_iteration_record_is_stored_under(self) -> None:
        sprint = {"id": 41, "name": "Sprint 1", "state": "active"}
        fields = {"project": {"id": "10000"}, "customfield_10020": [sprint]}

        (record_id,) = work_fields_of(fields, self.IDS)["iteration_ids"]

        assert record_id == sprint_period(sprint, "10000").external_id

    def test_data_center_sprint_strings_give_ids_too(self) -> None:
        fields = {"project": {"id": "20000"}, "customfield_10020": [
            "com.atlassian.greenhopper.service.sprint.Sprint@7a8b9c0d[id=12,rapidViewId=2,state=ACTIVE,"
            "name=Sprint 12,startDate=<null>,endDate=<null>,completeDate=<null>,activatedDate=<null>,sequence=12,"
            "goal=,autoStartStop=false]",
        ]}

        assert work_fields_of(fields, self.IDS)["iteration_ids"] == ["jira-sprint-20000-12"]

    def test_an_unreadable_field_list_keeps_the_stored_ids(self) -> None:
        stored = TicketRecord(
            org_id="o", record_name="r", record_type=RecordType.TICKET, external_record_id="1", version=0,
            origin="CONNECTOR", connector_name="JIRA", connector_id="c", mime_type="text/plain",
            iterations=["Sprint 1"], iteration_ids=["jira-sprint-10000-41"],
        )

        kept = with_stored_work_fields(work_fields_of({}, None), stored)

        assert kept["iteration_ids"] == ["jira-sprint-10000-41"]

    def test_the_ids_are_stored_on_the_ticket_and_read_back(self) -> None:
        ticket = TicketRecord(
            org_id="o", record_name="r", record_type=RecordType.TICKET, external_record_id="1", version=0,
            origin="CONNECTOR", connector_name="JIRA", connector_id="c", mime_type="text/plain",
            iterations=["Sprint 1"], iteration_ids=["jira-sprint-10000-41", "jira-sprint-10000-7"],
        )

        doc = ticket.to_arango_record()

        assert doc["iterationIds"] == ["jira-sprint-10000-41", "jira-sprint-10000-7"]
        assert TicketRecord.from_arango_record(doc, ticket.to_arango_base_record()).iteration_ids == doc["iterationIds"]


class TestStoredWorkTicket:
    """The stored ticket whose sprints and points an issue with unread work fields keeps."""

    IDS = WorkFieldIds(sprint=("customfield_10020",), story_points=("customfield_10016",))

    @staticmethod
    def _processor(answer: Record | None) -> MagicMock:
        processor = MagicMock()
        processor.get_typed_record_by_external_id = AsyncMock(return_value=answer)
        return processor

    @staticmethod
    def _existing(*, placeholder: bool = False) -> Record:
        return Record(
            id="rec-1", org_id="o", record_name="r", record_type=RecordType.TICKET, external_record_id="1",
            version=0, origin="CONNECTOR", connector_name="JIRA", connector_id="c", is_placeholder=placeholder,
        )

    async def test_a_stored_ticket_the_store_cannot_build_raises(self) -> None:
        processor = self._processor(None)

        with pytest.raises(StoredTicketUnreadError):
            await stored_work_ticket(processor, "c", self._existing(), work_fields_of({}, None))

        processor.get_typed_record_by_external_id.assert_awaited_once_with("c", "1", raise_on_error=True)

    async def test_a_placeholder_with_no_ticket_behind_it_is_promoted(self) -> None:
        assert await stored_work_ticket(
            self._processor(None), "c", self._existing(placeholder=True), work_fields_of({}, None),
        ) is None

    async def test_the_typed_ticket_is_returned_when_it_reads(self) -> None:
        ticket = _stored_ticket()
        assert await stored_work_ticket(
            self._processor(ticket), "c", self._existing(), work_fields_of({}, None),
        ) is ticket

    async def test_work_fields_all_read_need_no_typed_read(self) -> None:
        processor = self._processor(None)
        existing = self._existing()
        work = work_fields_of({"customfield_10020": None, "customfield_10016": 3}, self.IDS)

        assert await stored_work_ticket(processor, "c", existing, work) is existing
        processor.get_typed_record_by_external_id.assert_not_awaited()

    async def test_a_new_issue_needs_no_typed_read(self) -> None:
        processor = self._processor(None)
        assert await stored_work_ticket(processor, "c", None, work_fields_of({}, None)) is None
        processor.get_typed_record_by_external_id.assert_not_awaited()
