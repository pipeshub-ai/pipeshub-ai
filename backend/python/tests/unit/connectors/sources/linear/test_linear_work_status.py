"""Where a Linear issue or project stands, as the connector stores it from
payloads shaped as Linear's GraphQL API returns them for the sync's queries."""

import os
import time
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import RecordRelations
from app.connectors.core.registry.filters import Filter, FilterCollection
from app.connectors.sources.linear.connector import (
    ProjectRefreshIncompleteError,
    cycle_name,
    linear_calendar_date_ms,
)
from app.connectors.sources.linear.cycles import cycle_external_id
from app.models.entities import DeliveryStatus, RecordType, Status
from app.models.work_state import StateCategory
from app.sources.client.linear.graphql_op import LinearGraphQLOperations
from tests.unit.connectors.sources.linear.test_linear_connector_behaviour import (
    _make_connector,
    _team_rg,
)


def _midnight_utc(year: int, month: int, day: int) -> int:
    return int(datetime(year, month, day, tzinfo=timezone.utc).timestamp() * 1000)


def _ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


ISSUE = {
    "id": "a1b2c3d4-issue",
    "identifier": "ENG-412",
    "number": 412,
    "title": "Retry webhook deliveries",
    "description": "Deliveries that time out are dropped.",
    "priority": 2,
    "estimate": 5,
    "url": "https://linear.app/acme/issue/ENG-412/retry-webhook-deliveries",
    "createdAt": "2026-09-01T09:12:44.120Z",
    "updatedAt": "2026-10-03T16:40:02.511Z",
    "completedAt": "2026-10-03T16:40:02.497Z",
    "trashed": None,
    "archivedAt": None,
    "canceledAt": None,
    "dueDate": "2026-10-15",
    "state": {"id": "st-done", "name": "Shipped", "type": "completed"},
    "cycle": {"id": "cy-14", "name": None, "number": 14},
    "projectMilestone": {"id": "ms-2", "name": "Beta"},
    "assignee": {"id": "u1", "name": "alice", "displayName": "Alice", "email": "alice@test.com"},
    "creator": {"id": "u2", "name": "bob", "displayName": "Bob", "email": "bob@test.com"},
    "team": {"id": "team-1", "key": "ENG", "name": "Engineering"},
    "labels": {"nodes": [{"id": "l1", "name": "backend"}, {"id": "l2", "name": "reliability"}]},
    "parent": None,
    "relations": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
    "comments": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
}

PROJECT = {
    "id": "p-9",
    "name": "Webhooks v2",
    "description": "",
    "slugId": "webhooks-v2",
    "url": "https://linear.app/acme/project/webhooks-v2",
    "priority": 2,
    "priorityLabel": "High",
    "progress": 0.6,
    "scope": 40,
    "health": "atRisk",
    "content": "",
    "trashed": None,
    "createdAt": "2026-08-01T10:00:00.000Z",
    "updatedAt": "2026-10-02T08:00:00.000Z",
    "archivedAt": None,
    "startDate": "2026-08-03",
    "targetDate": "2026-11-30",
    "startedAt": "2026-08-03T09:00:00.000Z",
    "completedAt": "2026-10-28T17:25:13.000Z",
    "canceledAt": None,
    "status": {"id": "ps-3", "name": "Completed", "type": "completed", "color": "#5e6ad2"},
    "lead": {"id": "u1", "name": "alice", "displayName": "Alice", "email": "alice@test.com"},
    "teams": {"nodes": [{"id": "team-1"}], "pageInfo": {"hasNextPage": False, "endCursor": None}},
    "issues": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
}


def _issue(**overrides) -> dict:
    return {**ISSUE, **overrides}


def _project(**overrides) -> dict:
    return {**PROJECT, **overrides}


_PROJECT_REF = {"id": "p-9", "createdAt": "2026-08-01T10:00:00.000Z", "updatedAt": "2026-10-01T10:00:00.000Z",
                "trashed": None}


def _created_after(iso: str) -> FilterCollection:
    return FilterCollection(filters=[
        Filter(key="created", type="datetime", operator="is_after", value={"start": _ms(iso), "end": None}),
    ])


class TestIssueWorkStatus:
    def test_a_completed_issue_keeps_what_linear_returned(self) -> None:
        ticket = _make_connector()._transform_issue_to_ticket_record(_issue(), "team-1", None)

        assert ticket.state_category == StateCategory.DONE
        assert ticket.source_status == "Shipped"
        assert ticket.labels == ["backend", "reliability"]
        assert ticket.story_points == 5.0
        assert ticket.iterations == ["Cycle 14"]
        assert ticket.milestone == "Beta"
        assert ticket.due_date == _midnight_utc(2026, 10, 15)
        assert ticket.resolved_at == _ms("2026-10-03T16:40:02.497Z")

    def test_the_fields_reach_the_stored_document(self) -> None:
        doc = _make_connector()._transform_issue_to_ticket_record(_issue(), "team-1", None).to_arango_record()

        assert doc["stateCategory"] == "done"
        assert doc["labels"] == ["backend", "reliability"]
        assert doc["iterations"] == ["Cycle 14"]
        assert doc["storyPoints"] == 5.0
        assert doc["milestone"] == "Beta"
        assert doc["dueDateTimestamp"] == _midnight_utc(2026, 10, 15)

    @pytest.mark.parametrize("state_type, category", [
        ("triage", StateCategory.NOT_STARTED),
        ("backlog", StateCategory.NOT_STARTED),
        ("unstarted", StateCategory.NOT_STARTED),
        ("started", StateCategory.IN_PROGRESS),
        ("completed", StateCategory.DONE),
        ("canceled", StateCategory.CANCELLED),
        ("duplicate", StateCategory.CANCELLED),
    ])
    def test_the_state_type_gives_the_category(self, state_type, category) -> None:
        issue = _issue(state={"id": "s", "name": "Whatever this team calls it", "type": state_type})
        ticket = _make_connector()._transform_issue_to_ticket_record(issue, "team-1", None)
        assert ticket.state_category == category

    @pytest.mark.parametrize("state_type, status", [
        ("triage", Status.NEW),
        ("backlog", Status.NEW),
        ("unstarted", Status.NEW),
        ("started", Status.IN_PROGRESS),
        ("completed", Status.DONE),
        ("canceled", Status.CANCELLED),
        ("duplicate", Status.CANCELLED),
    ])
    def test_a_state_name_no_rule_knows_takes_its_status_from_the_state_type(self, state_type, status) -> None:
        """The types WorkflowState.type lists in Linear's SDL; the name is the team's own."""
        state = {"id": "s", "name": "Whatever this team calls it", "type": state_type}
        connector = _make_connector()

        ticket = connector._transform_issue_to_ticket_record(_issue(state=state), "team-1", None)
        stub = connector._build_ancestor_stub(
            _issue(state=state),
            MagicMock(external_record_group_id="team-1", external_record_id=ISSUE["id"], id="node-1", version=0))

        assert ticket.status == status
        assert stub.status == status

    def test_a_duplicate_is_resolved_when_it_was_marked_duplicate(self) -> None:
        """canceledAt is set when an issue enters a canceled or duplicate status (SDL, Issue.canceledAt)."""
        issue = _issue(
            state={"id": "s", "name": "Duplicate", "type": "duplicate"},
            completedAt=None, canceledAt="2026-10-04T11:00:00.000Z")
        ticket = _make_connector()._transform_issue_to_ticket_record(issue, "team-1", None)

        assert ticket.state_category == StateCategory.CANCELLED
        assert ticket.status == Status.CANCELLED
        assert ticket.resolved_at == _ms("2026-10-04T11:00:00.000Z")

    @pytest.mark.parametrize("relation_type, relation", [
        ("blocks", RecordRelations.BLOCKS),
        ("duplicate", RecordRelations.DUPLICATES),
        ("related", RecordRelations.RELATED),
        # Deprecated in the SDL, but issues linked that way still return it.
        ("similar", RecordRelations.RELATED),
    ])
    def test_every_relation_type_is_kept(self, relation_type, relation) -> None:
        issue = _issue(relations={"nodes": [{"id": "r1", "type": relation_type, "relatedIssue": {"id": "other-issue"}}],
                                  "pageInfo": {"hasNextPage": False, "endCursor": None}})
        ticket = _make_connector()._transform_issue_to_ticket_record(issue, "team-1", None)

        assert [(r.external_record_id, r.relation_type) for r in ticket.related_external_records
                if r.record_type == RecordType.TICKET] == [("other-issue", relation)]

    def test_a_canceled_issue_is_resolved_when_it_was_canceled(self) -> None:
        issue = _issue(
            state={"id": "s", "name": "Won't do", "type": "canceled"},
            completedAt=None, canceledAt="2026-10-04T11:00:00.000Z")
        ticket = _make_connector()._transform_issue_to_ticket_record(issue, "team-1", None)

        assert ticket.state_category == StateCategory.CANCELLED
        assert ticket.resolved_at == _ms("2026-10-04T11:00:00.000Z")

    def test_an_open_issue_with_nothing_set_stores_empty_values(self) -> None:
        issue = _issue(
            state={"id": "s", "name": "Todo", "type": "unstarted"}, estimate=None, cycle=None,
            projectMilestone=None, dueDate=None, completedAt=None, canceledAt=None, labels={"nodes": []})
        ticket = _make_connector()._transform_issue_to_ticket_record(issue, "team-1", None)

        assert ticket.state_category == StateCategory.NOT_STARTED
        assert ticket.labels == []
        assert ticket.iterations == []
        assert ticket.story_points is None
        assert ticket.milestone is None
        assert ticket.due_date is None
        assert ticket.resolved_at is None

    def test_an_unknown_state_type_is_left_to_the_status(self) -> None:
        issue = _issue(state={"id": "s", "name": "In Progress", "type": "something-new"})
        ticket = _make_connector()._transform_issue_to_ticket_record(issue, "team-1", None)

        assert ticket.state_category is None
        assert ticket.status == Status.IN_PROGRESS
        assert ticket.to_arango_record()["stateCategory"] == StateCategory.IN_PROGRESS.value

    def test_a_named_cycle_keeps_its_name(self) -> None:
        issue = _issue(cycle={"id": "c", "name": "Hardening", "number": 15})
        ticket = _make_connector()._transform_issue_to_ticket_record(issue, "team-1", None)
        assert ticket.iterations == ["Hardening"]

    def test_a_fractional_estimate_is_kept(self) -> None:
        ticket = _make_connector()._transform_issue_to_ticket_record(_issue(estimate=0.5), "team-1", None)
        assert ticket.story_points == 0.5

    def test_the_cycle_names_its_iteration_record(self) -> None:
        ticket = _make_connector()._transform_issue_to_ticket_record(_issue(), "team-1", None)

        assert ticket.iteration_ids == [cycle_external_id("cy-14")]
        assert ticket.to_arango_record()["iterationIds"] == [cycle_external_id("cy-14")]

    def test_an_issue_in_no_cycle_names_no_iteration_record(self) -> None:
        ticket = _make_connector()._transform_issue_to_ticket_record(_issue(cycle=None), "team-1", None)
        assert ticket.iteration_ids == []

    def test_the_issue_links_to_its_project(self) -> None:
        ticket = _make_connector()._transform_issue_to_ticket_record(_issue(project=_PROJECT_REF), "team-1", None)

        assert [(r.external_record_id, r.record_type, r.relation_type) for r in ticket.related_external_records] == [
            ("p-9", RecordType.PROJECT, RecordRelations.LINKED_TO),
        ]

    def test_a_project_the_date_filters_leave_out_gets_no_link(self) -> None:
        """Issues sync before projects; a link to a project the project sync skips would leave a placeholder
        PROJECT that no sync fills."""
        connector = _make_connector()
        connector.sync_filters = _created_after("2026-09-01T00:00:00.000Z")

        ticket = connector._transform_issue_to_ticket_record(_issue(project=_PROJECT_REF), "team-1", None)

        assert ticket.related_external_records == []

    def test_a_project_the_date_filters_keep_is_linked(self) -> None:
        connector = _make_connector()
        connector.sync_filters = _created_after("2026-07-01T00:00:00.000Z")

        ticket = connector._transform_issue_to_ticket_record(_issue(project=_PROJECT_REF), "team-1", None)

        assert [r.external_record_id for r in ticket.related_external_records] == ["p-9"]

    def test_a_trashed_project_gets_no_link(self) -> None:
        ticket = _make_connector()._transform_issue_to_ticket_record(
            _issue(project={**_PROJECT_REF, "trashed": True}), "team-1", None)
        assert ticket.related_external_records == []

    def test_an_issue_in_no_project_links_to_none(self) -> None:
        ticket = _make_connector()._transform_issue_to_ticket_record(_issue(project=None), "team-1", None)
        assert ticket.related_external_records == []

    def test_a_project_on_the_modified_after_bound_gets_no_link(self) -> None:
        """The project listing asks for updatedAt strictly after the bound, so it never stores this project; a
        link to it would leave a placeholder PROJECT that no sync fills."""
        connector = _make_connector()
        connector.sync_filters = _dated("modified", start=_PROJECT_REF["updatedAt"])

        ticket = connector._transform_issue_to_ticket_record(_issue(project=_PROJECT_REF), "team-1", None)

        assert ticket.related_external_records == []


def _dated(key: str, start: str | None = None, end: str | None = None) -> FilterCollection:
    return FilterCollection(filters=[Filter(
        key=key, type="datetime", operator="is_between",
        value={"start": _ms(start) if start else None, "end": _ms(end) if end else None},
    )])


class TestDateBoundsMatchTheListing:
    def test_a_date_on_a_bound_is_kept_by_the_check_exactly_when_linear_lists_it(self) -> None:
        """The in-process check decides what an issue may link to; the listing decides what is stored. A date on a
        bound must get the same answer from both, for every filter and side."""
        on_bound = "2026-10-01T10:00:00.000Z"
        stamp = _ms(on_bound)
        comparators = {"gt": stamp > stamp, "gte": stamp >= stamp, "lt": stamp < stamp, "lte": stamp <= stamp}
        disagreements = []
        for key, field in (("modified", "updatedAt"), ("created", "createdAt")):
            for side in ("start", "end"):
                connector = _make_connector()
                connector.sync_filters = _dated(key, **{side: on_bound})
                listing: dict = {}
                connector._apply_date_filters_to_linear_filter(listing)
                [(comparator, sent)] = listing[field].items()
                assert sent == on_bound
                kept = connector._dates_in_scope(
                    stamp if key == "created" else None, stamp if key == "modified" else None)
                if kept != comparators[comparator]:
                    disagreements.append((key, side, comparator, kept))

        assert disagreements == []


class TestIssueCheckpoint:
    @pytest.mark.asyncio
    async def test_a_team_checkpointed_before_issues_named_their_cycle_is_listed_in_full_once(self) -> None:
        """Placing an issue in its cycle or linking it to its project does not advance its updatedAt, so issues
        stored under the old checkpoint get neither until a full listing reads them again."""
        connector = _make_connector()
        connector.issues_sync_point.store["team_issues_v2_team-1"] = {"last_sync_time": 1_700_000_000_000}
        connector._team_has_changes = AsyncMock(return_value=True)
        since: list = []

        async def listing(**kwargs: object) -> AsyncIterator[list]:
            since.append(kwargs["last_sync_time"])
            yield []

        connector._fetch_issues_for_team_batch = listing

        full, failed = await connector._sync_issues_for_teams([(_team_rg(), [])])
        again, _ = await connector._sync_issues_for_teams([(_team_rg(), [])])

        assert (full, failed) == ({"team-1"}, [])
        assert again == set()
        assert since[0] is None and since[1] is not None


class _StoredProjects:
    """The records of one connector as the processor holds them, written and removed through it."""

    def __init__(self, connector, *, listed: set[str], write_failures: int = 0) -> None:
        self.records: dict[str, MagicMock] = {"p-9": MagicMock(
            id="node-p-9", record_type=RecordType.PROJECT, external_record_id="p-9", is_placeholder=True)}
        self._write_failures = write_failures
        processor = connector.data_entities_processor
        processor.get_placeholder_records = AsyncMock(
            side_effect=lambda _cid: [r for r in self.records.values() if r.is_placeholder])
        processor.get_record_by_external_id = AsyncMock(
            side_effect=lambda connector_id, external_record_id: self.records.get(external_record_id))
        processor.on_new_records = AsyncMock(side_effect=self._write)
        connector._reconciler.run_projects = AsyncMock(return_value=(0, {pid: {"id": pid} for pid in listed}, {}))
        connector._remover.remove_record = AsyncMock(
            side_effect=lambda record: self.records.pop(record.external_record_id))
        connector._project_to_records = AsyncMock(side_effect=lambda project_id, _scope: [(MagicMock(
            external_record_id=project_id, is_placeholder=False, source_created_at=_ms("2026-08-01T10:00:00.000Z"),
            source_updated_at=_ms("2026-10-01T10:00:00.000Z")), [])])

    async def _write(self, records: list) -> None:
        if self._write_failures:
            self._write_failures -= 1
            raise RuntimeError("write failed")
        for record, _ in records:
            self.records[record.external_record_id] = record


class TestProjectStubs:
    """An issue links to its project before the project sync stores it. Whatever happens to the project sync,
    the next sync leaves no PROJECT placeholder behind: it stores the project or removes the placeholder."""

    @pytest.mark.asyncio
    async def test_a_listed_project_left_as_a_placeholder_is_stored(self) -> None:
        connector = _make_connector()
        world = _StoredProjects(connector, listed={"p-9"})

        await connector._sync_deleted_projects([(_team_rg(), [])])

        assert world.records["p-9"].is_placeholder is False
        connector._remover.remove_record.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_placeholder_for_a_project_linear_no_longer_lists_is_removed(self) -> None:
        connector = _make_connector()
        world = _StoredProjects(connector, listed=set())

        await connector._sync_deleted_projects([(_team_rg(), [])])

        assert "p-9" not in world.records

    @pytest.mark.asyncio
    async def test_a_placeholder_for_a_project_the_date_filters_now_leave_out_is_removed(self) -> None:
        connector = _make_connector()
        connector.sync_filters = _created_after("2026-09-01T00:00:00.000Z")
        world = _StoredProjects(connector, listed={"p-9"})

        await connector._sync_deleted_projects([(_team_rg(), [])])

        assert "p-9" not in world.records

    @pytest.mark.asyncio
    async def test_a_project_whose_write_failed_keeps_its_placeholder_until_a_later_sync_stores_it(self) -> None:
        connector = _make_connector()
        world = _StoredProjects(connector, listed={"p-9"}, write_failures=1)

        await connector._sync_deleted_projects([(_team_rg(), [])])
        kept = world.records["p-9"].is_placeholder
        await connector._sync_deleted_projects([(_team_rg(), [])])

        assert kept is True
        assert world.records["p-9"].is_placeholder is False
        connector._remover.remove_record.assert_not_awaited()


def _projects_world(connector, *, listed: set[str], fail_writes: int = 0) -> list[str]:
    """A stored project whose stamp matches what Linear lists, so only the pending mark makes the sync re-read it.
    Returns the ids of the projects written."""
    written: list[str] = []
    stored = MagicMock(external_record_id="p-1", external_revision_id="rev:s:g", is_placeholder=False)
    connector._reconciler.run_projects = AsyncMock(return_value=(0, {pid: {"id": pid} for pid in listed}, {"p-1": stored}))
    connector._project_children_stamp = lambda _project: "s"
    connector._project_grants_stamp = lambda _project, _teams: "g"
    connector.data_entities_processor.get_placeholder_records = AsyncMock(return_value=[])
    connector._project_to_records = AsyncMock(side_effect=lambda project_id, _scope: [
        (MagicMock(external_record_id=project_id, source_created_at=None, source_updated_at=None), [])])
    failures = [fail_writes]

    async def write(records: list) -> None:
        if failures[0]:
            failures[0] -= 1
            raise RuntimeError("the second slice failed after the project committed")
        written.extend(r.external_record_id for r, _ in records)

    connector.data_entities_processor.on_new_records = AsyncMock(side_effect=write)
    return written


def _next_sync(connector) -> None:
    connector._pending_projects = None
    connector._refreshed_project_ids = set()


class TestPartlyWrittenProjects:
    """The processor commits a project with its revision stamp before its links, documents and files. A write that
    fails part way must leave the project to be read again, though its stamp says it is current."""

    @pytest.mark.asyncio
    async def test_a_project_whose_write_failed_part_way_is_read_again_until_it_is_written_whole(self) -> None:
        connector = _make_connector()
        written = _projects_world(connector, listed={"p-1"}, fail_writes=1)

        with pytest.raises(ProjectRefreshIncompleteError):
            await connector._refresh_projects(["p-1"], {"team-1"})
        _next_sync(connector)
        await connector._sync_deleted_projects([(_team_rg(), [])])
        _next_sync(connector)
        await connector._sync_deleted_projects([(_team_rg(), [])])

        assert written == ["p-1"]

    @pytest.mark.asyncio
    async def test_a_pending_project_linear_no_longer_lists_is_forgotten(self) -> None:
        connector = _make_connector()
        connector.projects_sync_point.store["projects-pending-write"] = {"ids": ["p-1", "p-gone"]}
        written = _projects_world(connector, listed={"p-1"})

        await connector._sync_deleted_projects([(_team_rg(), [])])

        assert written == ["p-1"]
        assert connector.projects_sync_point.store["projects-pending-write"] == {"ids": []}


class TestOneFailingProjectStopsNoOther:
    """A pending project is retried on every sync. If its write keeps failing, the projects after it in the refresh must
    still be stored: one may be losing a team's grants, and only this refresh removes them."""

    @staticmethod
    def _world(connector) -> list[str]:
        written: list[str] = []
        current = MagicMock(external_record_id="p-1", external_revision_id="rev:s:g", is_placeholder=False)
        regranted = MagicMock(external_record_id="p-2", external_revision_id="rev:s:old-grants", is_placeholder=False)
        connector.projects_sync_point.store["projects-pending-write"] = {"ids": ["p-1"]}
        connector._reconciler.run_projects = AsyncMock(
            return_value=(0, {"p-1": {"id": "p-1"}, "p-2": {"id": "p-2"}}, {"p-1": current, "p-2": regranted}))
        connector._project_children_stamp = lambda _project: "s"
        connector._project_grants_stamp = lambda _project, _teams: "g"
        connector.data_entities_processor.get_placeholder_records = AsyncMock(return_value=[])
        connector._project_to_records = AsyncMock(side_effect=lambda project_id, _scope: [
            (MagicMock(external_record_id=project_id, source_created_at=None, source_updated_at=None), [])])

        async def write(records: list) -> None:
            if records[0][0].external_record_id == "p-1":
                raise RuntimeError("the second slice fails on every sync")
            written.extend(r.external_record_id for r, _ in records)

        connector.data_entities_processor.on_new_records = AsyncMock(side_effect=write)
        return written

    @pytest.mark.asyncio
    async def test_a_project_that_keeps_failing_does_not_hold_back_a_later_projects_grants(self) -> None:
        connector = _make_connector()
        written = self._world(connector)

        await connector._sync_deleted_projects([(_team_rg(), [])])
        _next_sync(connector)
        await connector._sync_deleted_projects([(_team_rg(), [])])

        assert written == ["p-2", "p-2"]          # stored on both syncs, though p-1 failed before it each time
        assert connector.projects_sync_point.store["projects-pending-write"] == {"ids": ["p-1"]}

    @pytest.mark.asyncio
    async def test_the_projects_left_unrefreshed_are_reported(self) -> None:
        connector = _make_connector()
        self._world(connector)

        await connector._sync_deleted_projects([(_team_rg(), [])])

        connector.notify.assert_awaited_once()
        assert "1 Linear project(s)" in connector.notify.await_args.kwargs["message"]

    @pytest.mark.asyncio
    async def test_a_stub_whose_store_failed_keeps_its_placeholder_while_the_others_are_refreshed(self) -> None:
        connector = _make_connector()
        written = self._world(connector)
        stub = MagicMock(record_type=RecordType.PROJECT, external_record_id="p-1", is_placeholder=True)
        connector.data_entities_processor.get_placeholder_records = AsyncMock(return_value=[stub])
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=stub)
        connector._remover.remove_record = AsyncMock()

        await connector._sync_deleted_projects([(_team_rg(), [])])

        assert "p-2" in written
        connector._remover.remove_record.assert_not_awaited()


class TestProjectWorkStatus:
    def test_a_completed_project_at_risk_keeps_what_linear_returned(self) -> None:
        project = _make_connector()._transform_to_project_record(_project(), "team-1", None)

        assert project.health == DeliveryStatus.AT_RISK
        assert project.progress == 0.6
        assert project.start_date == _midnight_utc(2026, 8, 3)
        assert project.target_date == _midnight_utc(2026, 11, 30)
        assert project.completed_at == _ms("2026-10-28T17:25:13.000Z")
        assert project.state_category == StateCategory.DONE
        assert project.status == "Completed"

    def test_the_fields_reach_the_stored_document(self) -> None:
        doc = _make_connector()._transform_to_project_record(_project(), "team-1", None).to_arango_record()

        assert doc["health"] == "AT_RISK"
        assert doc["progress"] == 0.6
        assert doc["startDateTimestamp"] == _midnight_utc(2026, 8, 3)
        assert doc["targetDateTimestamp"] == _midnight_utc(2026, 11, 30)
        assert doc["completedAtTimestamp"] == _ms("2026-10-28T17:25:13.000Z")
        assert doc["stateCategory"] == "done"

    @pytest.mark.parametrize("health, expected", [
        ("onTrack", DeliveryStatus.ON_TRACK),
        ("atRisk", DeliveryStatus.AT_RISK),
        ("offTrack", DeliveryStatus.OFF_TRACK),
        (None, None),
    ])
    def test_health(self, health, expected) -> None:
        project = _make_connector()._transform_to_project_record(_project(health=health), "team-1", None)
        assert project.health == expected

    @pytest.mark.parametrize("status_type, category", [
        ("backlog", StateCategory.NOT_STARTED),
        ("planned", StateCategory.NOT_STARTED),
        ("started", StateCategory.IN_PROGRESS),
        ("paused", StateCategory.IN_PROGRESS),
        ("completed", StateCategory.DONE),
        ("canceled", StateCategory.CANCELLED),
    ])
    def test_the_status_type_gives_the_category(self, status_type, category) -> None:
        data = _project(status={"id": "s", "name": status_type.title(), "type": status_type})
        project = _make_connector()._transform_to_project_record(data, "team-1", None)
        assert project.state_category == category

    def test_a_paused_project_keeps_its_status_name(self) -> None:
        data = _project(status={"id": "s", "name": "Paused", "type": "paused"}, completedAt=None)
        project = _make_connector()._transform_to_project_record(data, "team-1", None)
        assert project.status == "Paused"
        assert project.completed_at is None

    def test_a_project_with_no_dates_or_progress(self) -> None:
        data = _project(progress=None, startDate=None, targetDate=None, completedAt=None, health=None)
        project = _make_connector()._transform_to_project_record(data, "team-1", None)
        assert (project.progress, project.start_date, project.target_date, project.completed_at) == (None,) * 4


class TestChangeDetection:
    """Health follows the latest project update and progress follows the issues, neither
    of which moves the project's updatedAt: the light listing's stamp must see them."""

    @staticmethod
    def _listed(**overrides) -> dict:
        empty = {"nodes": [], "pageInfo": {"hasNextPage": False}}
        return {"id": "p-9", "updatedAt": PROJECT["updatedAt"], "health": "onTrack", "progress": 0.6,
                "teams": {"nodes": [{"id": "team-1"}], "pageInfo": {"hasNextPage": False}},
                "externalLinks": empty, "projectMilestones": empty, **overrides}

    @pytest.mark.parametrize("change", [{"health": "atRisk"}, {"health": None}, {"progress": 0.7}])
    def test_a_health_or_progress_change_changes_the_stamp(self, change) -> None:
        connector = _make_connector()
        assert connector._project_children_stamp(self._listed()) != connector._project_children_stamp(
            self._listed(**change))

    def test_a_progress_move_under_a_percent_does_not(self) -> None:
        connector = _make_connector()
        assert connector._project_children_stamp(self._listed(progress=0.6)) == connector._project_children_stamp(
            self._listed(progress=0.6001))

    def test_the_stored_revision_matches_the_listing_of_the_same_project(self) -> None:
        connector = _make_connector()
        listed = self._listed(health="atRisk")
        full = _project(externalLinks=listed["externalLinks"], projectMilestones=listed["projectMilestones"])
        record = connector._transform_to_project_record(full, "team-1", None)
        assert record.external_revision_id.endswith(f":{connector._project_children_stamp(listed)}")

    def test_the_listing_asks_for_health_and_progress(self) -> None:
        query = LinearGraphQLOperations.QUERIES["projectIds"]["query"]
        assert "health" in query and "progress" in query


class TestQueriesAskForTheFields:
    """The fields ride on the issue queries already made: no request per issue."""

    @pytest.mark.parametrize("fragment", ["IssueFields", "IssueListFields"])
    def test_issue_fragments(self, fragment) -> None:
        text = " ".join(LinearGraphQLOperations.FRAGMENTS[fragment].split())
        for field in ("estimate", "dueDate", "completedAt", "canceledAt", "cycle { id name number }",
                      "projectMilestone { id name }", "project { id createdAt updatedAt trashed }", "labels("):
            assert field in text, field


class TestCalendarDates:
    """A calendar date is midnight UTC of that day, wherever the sync runs."""

    @pytest.fixture
    def local_zone(self) -> Iterator[Callable[[str], None]]:
        original = os.environ.get("TZ")

        def use(zone: str) -> None:
            os.environ["TZ"] = zone
            time.tzset()

        yield use
        if original is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = original
        time.tzset()

    @pytest.mark.parametrize("zone", ["UTC", "America/Los_Angeles", "Pacific/Kiritimati", "Pacific/Pago_Pago"])
    def test_the_day_does_not_shift_with_the_local_zone(self, local_zone, zone) -> None:
        local_zone(zone)
        assert linear_calendar_date_ms("2026-03-31") == _midnight_utc(2026, 3, 31)
        assert linear_calendar_date_ms("2026-01-01") == _midnight_utc(2026, 1, 1)
        assert linear_calendar_date_ms("2028-02-29") == _midnight_utc(2028, 2, 29)

    def test_a_date_with_a_time_keeps_its_own_day(self) -> None:
        # Late evening west of UTC is already the next day in UTC.
        assert linear_calendar_date_ms("2026-03-31T23:30:00-05:00") == _midnight_utc(2026, 3, 31)

    @pytest.mark.parametrize("value", [None, "", "not-a-date", "2026-02-30", 20260331])
    def test_no_date(self, value) -> None:
        assert linear_calendar_date_ms(value) is None


class TestCycleName:
    @pytest.mark.parametrize("cycle, expected", [
        ({"name": "Hardening", "number": 3}, "Hardening"),
        ({"name": "  ", "number": 3}, "Cycle 3"),
        ({"name": None, "number": 3.0}, "Cycle 3"),
        ({"name": None, "number": None}, None),
        (None, None),
    ])
    def test_cycle_name(self, cycle, expected) -> None:
        assert cycle_name(cycle) == expected
