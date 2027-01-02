"""A Salesforce task's and case's status and priority as the normalised fields, with the label kept as ``source_status``,
and a task's state from ``IsClosed`` (Object Reference v68.0, Case and Task)."""

from __future__ import annotations

import pytest

from app.connectors.sources.salesforce import hidden_values, soql_fields
from app.connectors.sources.salesforce.connector import (
    SalesforceCase,
    SalesforceConnector,
    SalesforceTask,
)
from app.connectors.sources.salesforce.steps import TASK_SOQL
from app.models.entities import Priority, Status
from app.models.work_state import StateCategory
from tests.unit.connectors.sources.test_salesforce_connector import _make_connector

TASK = "00T000000000001AAA"


def _task(**row: object) -> SalesforceTask:
    return SalesforceTask.model_validate({"Id": TASK, "Subject": "Call back", **row})


def _case(**row: object) -> SalesforceCase:
    return SalesforceCase.model_validate({"Id": "500000000000001AAA", "CaseNumber": "00001001", "Subject": "Pump", **row})


class TestTaskState:
    @pytest.mark.parametrize(("status", "is_closed", "category"), [
        # The standard values, and what their IsClosed says.
        ("Not Started", False, StateCategory.NOT_STARTED),
        ("In Progress", False, StateCategory.IN_PROGRESS),
        ("Waiting on someone else", False, StateCategory.IN_PROGRESS),
        ("Deferred", False, StateCategory.OPEN),
        ("Completed", True, StateCategory.DONE),
        # An org's own closed status: IsClosed, not the name, decides.
        ("Handed over", True, StateCategory.DONE),
        # Named like a finished one, but open.
        ("Completed", False, StateCategory.OPEN),
        # IsClosed not read: unknown, never a guess from the name.
        ("Completed", None, None),
    ])
    def test_is_closed_decides_done(self, status: str, is_closed: bool | None, category: StateCategory | None) -> None:
        record = _make_connector()._build_task_record(_task(Status=status, IsClosed=is_closed))
        assert record.state_category == category
        assert record.source_status == status

    @pytest.mark.parametrize(("status", "normalised"), [
        ("Not Started", Status.NEW),
        ("In Progress", Status.IN_PROGRESS),
        ("Waiting on someone else", Status.WAITING),
        ("Completed", Status.DONE),
        ("Deferred", None),
        ("Handed over", None),
        (None, None),
    ])
    def test_status_is_normalised_or_none(self, status: str | None, normalised: Status | None) -> None:
        record = _make_connector()._build_task_record(_task(Status=status, IsClosed=False))
        assert record.status == normalised
        assert record.source_status == status

    @pytest.mark.parametrize(("priority", "normalised"), [
        # A task's default priority.
        ("Normal", Priority.MEDIUM),
        ("High", Priority.HIGH),
        ("Low", Priority.LOW),
        ("Whenever", None),
        (None, None),
    ])
    def test_priority_is_normalised_or_none(self, priority: str | None, normalised: Priority | None) -> None:
        assert _make_connector()._build_task_record(_task(Priority=priority)).priority == normalised


class TestCaseStatus:
    @pytest.mark.parametrize(("status", "normalised"), [
        ("New", Status.NEW),
        ("Closed", Status.CLOSED),
        ("Working", None),
        ("Escalated", None),
    ])
    def test_status_is_normalised_and_the_label_kept(self, status: str, normalised: Status | None) -> None:
        record = _make_connector()._build_case_record(_case(Status=status, IsClosed=status == "Closed"))
        assert record.status == normalised
        assert record.source_status == status

    @pytest.mark.parametrize(("priority", "normalised"), [
        ("High", Priority.HIGH), ("Medium", Priority.MEDIUM), ("Low", Priority.LOW), ("Whenever", None),
    ])
    def test_priority_is_normalised_or_none(self, priority: str, normalised: Priority | None) -> None:
        assert _make_connector()._build_case_record(_case(Priority=priority)).priority == normalised


class TestTheQueriesAskForIsClosed:
    def test_the_task_step_and_reindex_check_select_it(self) -> None:
        import inspect

        assert "IsClosed" in TASK_SOQL.split(" FROM ")[0]
        assert "SystemModstamp, IsClosed FROM Task" in inspect.getsource(SalesforceConnector)

    def test_a_hidden_is_closed_or_status_empties_what_it_decided(self) -> None:
        assert "isclosed" in soql_fields.DROPPABLE["Task"]
        assert hidden_values.KEPT_IN["Task"]["isclosed"] == ("stateCategory",)
        assert "sourceStatus" in hidden_values.KEPT_IN["Task"]["status"]
        assert "sourceStatus" in hidden_values.KEPT_IN["Case"]["status"]
