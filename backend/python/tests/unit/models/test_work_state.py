"""Work state: the category every source's status maps to, and the work fields a
ticket and a project store (``app.models.work_state``)."""

from __future__ import annotations

import jsonschema
import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.models.entities import (
    DeliveryStatus,
    ProjectRecord,
    PullRequestRecord,
    RecordType,
    Status,
    TicketRecord,
)
from app.models.work_state import StateCategory, state_category_of
from app.schema.node_schema_registry import get_node_schema

TARGET = 1781049600000  # 2026-06-10 00:00 UTC


def _base(**overrides: object) -> dict:
    return {
        "record_name": "Record", "external_record_id": "ext-1", "version": 1,
        "origin": OriginTypes.CONNECTOR, "connector_id": "conn-1", "org_id": "org-1", **overrides,
    }


def _record_doc(record: TicketRecord | ProjectRecord | PullRequestRecord) -> dict:
    return {
        "_key": record.id, "orgId": "org-1", "recordName": "Record", "recordType": record.record_type.value,
        "externalRecordId": "ext-1", "version": 1, "origin": OriginTypes.CONNECTOR.value,
        "connectorName": record.connector_name.value, "connectorId": "conn-1",
        "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
    }


class TestStateCategory:
    @pytest.mark.parametrize(("status", "expected"), [
        (Status.NEW, "not_started"), (Status.OPEN, "open"), (Status.REOPENED, "open"),
        (Status.IN_PROGRESS, "in_progress"), (Status.QA, "in_progress"), (Status.BLOCKED, "in_progress"),
        (Status.PENDING, "in_progress"), (Status.RESOLVED, "done"), (Status.DONE, "done"),
        (Status.CLOSED, "done"), (Status.CANCELLED, "cancelled"), ("in_progress", "in_progress"),
    ])
    def test_the_normalised_status_decides_when_the_source_gives_no_category(
        self, status: Status | str, expected: str,
    ) -> None:
        assert state_category_of(status) == expected

    def test_the_sources_own_category_wins_over_the_status(self) -> None:
        # Jira files "Won't do" as a Done status; the source's category says cancelled.
        assert state_category_of(Status.DONE, StateCategory.CANCELLED) == "cancelled"
        assert state_category_of(Status.OPEN, "in_progress") == "in_progress"

    @pytest.mark.parametrize("status", [None, Status.UNKNOWN, "Ready for triage"])
    def test_a_status_no_rule_covers_is_not_mapped_never_guessed(self, status: object) -> None:
        assert state_category_of(status) is None  # type: ignore[arg-type]

    def test_an_unknown_source_category_is_refused(self) -> None:
        with pytest.raises(ValueError):
            state_category_of(Status.OPEN, "almost_done")


class TestTicketFields:
    def _ticket(self, **overrides: object) -> TicketRecord:
        return TicketRecord(**_base(record_type=RecordType.TICKET, connector_name=Connectors.JIRA, **overrides))

    def test_stored_fields_round_trip_and_fit_the_schema(self) -> None:
        ticket = self._ticket(
            status=Status.IN_PROGRESS, fix_versions=["2.4"], components=["Auth"], iterations=["Sprint 12"],
            story_points=5.0, state_category="in_progress",
        )
        doc = ticket.to_arango_record()
        assert doc["stateCategory"] == "in_progress"
        assert (doc["fixVersions"], doc["components"], doc["iterations"], doc["storyPoints"]) == (
            ["2.4"], ["Auth"], ["Sprint 12"], 5.0,
        )
        jsonschema.validate({k: v for k, v in doc.items() if k != "_key"},
                            get_node_schema(CollectionNames.TICKETS.value))
        back = TicketRecord.from_arango_record(doc, _record_doc(ticket))
        assert (back.fix_versions, back.components, back.iterations, back.story_points, back.state_category) == (
            ["2.4"], ["Auth"], ["Sprint 12"], 5.0, "in_progress",
        )

    def test_a_connector_that_sets_no_category_gets_the_one_its_status_implies(self) -> None:
        assert self._ticket(status=Status.RESOLVED).to_arango_record()["stateCategory"] == "done"
        assert self._ticket(status=Status.UNKNOWN).to_arango_record()["stateCategory"] is None

    def test_the_llm_context_names_release_sprint_points_and_state_category(self) -> None:
        text = self._ticket(status=Status.QA, fix_versions=["2.4"], iterations=["Sprint 12"],
                            story_points=3.0, components=["Auth"]).to_llm_context()
        for line in ("* Fix Versions: 2.4", "* Components: Auth", "* Sprint: Sprint 12", "* Story Points: 3",
                     "* State category: in progress"):
            assert line in text


class TestProjectFields:
    def _project(self, **overrides: object) -> ProjectRecord:
        return ProjectRecord(**_base(record_type=RecordType.PROJECT, connector_name=Connectors.LINEAR, **overrides))

    def test_health_progress_and_dates_round_trip_and_fit_the_schema(self) -> None:
        project = self._project(status="In Progress", health=DeliveryStatus.AT_RISK, progress=0.6,
                                start_date=TARGET - 86_400_000, target_date=TARGET, state_category="in_progress")
        doc = project.to_arango_record()
        assert (doc["health"], doc["progress"], doc["targetDateTimestamp"], doc["stateCategory"]) == (
            "AT_RISK", 0.6, TARGET, "in_progress",
        )
        jsonschema.validate({k: v for k, v in doc.items() if k != "_key"},
                            get_node_schema(CollectionNames.PROJECTS.value))
        back = ProjectRecord.from_arango_record(doc, _record_doc(project))
        assert (back.health, back.progress, back.target_date, back.state_category) == (
            "AT_RISK", 0.6, TARGET, "in_progress",
        )

    def test_the_summary_keeps_health_and_progress_apart(self) -> None:
        summary = self._project(status="In Progress", health="OFF_TRACK", progress=0.8, target_date=TARGET).status_summary()
        assert summary == "In Progress, health OFF_TRACK, 80% done, target 2026-06-10"


class TestPullRequestStateCategory:
    def _pr(self, **overrides: object) -> PullRequestRecord:
        return PullRequestRecord(
            **_base(record_type=RecordType.PULL_REQUEST, connector_name=Connectors.GITLAB, **overrides),
        )

    def test_the_state_category_round_trips_and_fits_the_schema(self) -> None:
        pr = self._pr(status="closed", state_category=StateCategory.CANCELLED)
        doc = pr.to_arango_record()
        assert doc["stateCategory"] == "cancelled"
        jsonschema.validate({k: v for k, v in doc.items() if k != "_key"},
                            get_node_schema(CollectionNames.PULLREQUESTS.value))
        assert "stateCategory" in get_node_schema(CollectionNames.PULLREQUESTS.value)["properties"]
        assert PullRequestRecord.from_arango_record(doc, _record_doc(pr)).state_category == "cancelled"

    def test_without_a_source_category_the_normalised_status_decides(self) -> None:
        assert self._pr(status=Status.DONE.value).to_arango_record()["stateCategory"] == "done"
        # GitLab's own state words are not normalised statuses; they map nothing on their own.
        assert self._pr(status="merged").to_arango_record()["stateCategory"] is None
        # GitLab's "closed" is a merge request dropped unmerged, never done.
        assert self._pr(status="closed").to_arango_record()["stateCategory"] is None

    def test_the_llm_context_names_the_state_category(self) -> None:
        assert "* State category: open" in self._pr(status="opened", state_category=StateCategory.OPEN).to_llm_context()


@pytest.mark.parametrize("record_cls", [TicketRecord, ProjectRecord])
def test_every_stored_type_field_is_read_back_by_the_shared_mapping(record_cls: type) -> None:
    """from_arango_record and chat's record rebuild both read fields_from_arango;
    a field written to the type document but not read there is lost on every
    fetch, as releases and project health once were."""
    kind = RecordType.TICKET if record_cls is TicketRecord else RecordType.PROJECT
    written = record_cls(**_base(record_type=kind, connector_name=Connectors.JIRA)).to_arango_record()
    read = record_cls.fields_from_arango(written)
    stored_names = {k for k in written if k not in ("_key", "orgId")}
    snake = {"".join("_" + c.lower() if c.isupper() else c for c in k) for k in stored_names}
    # Stored names differ from field names by case and a Timestamp suffix only.
    unread = {k for k in snake
              if k.removesuffix("_timestamp") not in read and k not in read
              and k.replace("_date_timestamp", "_date").replace("_at_timestamp", "_at") not in read
              and not (k == "lead_id" and "lead_id" in read)}
    assert not unread, f"{record_cls.__name__} writes but never reads: {sorted(unread)}"
