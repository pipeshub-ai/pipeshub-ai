"""Who created and last changed a deal, case or task, and when a case was closed.

A deal names its creator and last editor, a case and a task their last editor, by the Salesforce user id the user sync
links people by, so "deals Ann last changed" is a person question like the owner. A closed case carries its
``ClosedDate`` as the resolved date. Records written before they held these are read once more on the next sync.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import EntityRelations
from app.connectors.core.base.data_processor.record_people import person_links
from app.connectors.sources.salesforce import hidden_values, soql_fields, steps
from app.connectors.sources.salesforce.connector import (
    SalesforceCase,
    SalesforceOpportunity,
    SalesforceTask,
)
from tests.unit.connectors.sources.test_salesforce_connector import _make_connector

CLOSED_AT = "2024-03-05T10:00:00.000+0000"
CLOSED_AT_MS = 1709632800000


def _links(record: Any) -> dict[EntityRelations, list[str | None]]:  # noqa: ANN401
    out: dict[EntityRelations, list[str | None]] = {}
    for link in person_links(record):
        out.setdefault(link.edge_type, []).append(link.source_id or link.email)
    return out


def _deal(**extra: Any) -> SalesforceOpportunity:  # noqa: ANN401
    return SalesforceOpportunity.model_validate({
        "Id": "006A", "Name": "Renewal", "AccountId": "001A", "Account": {"Name": "Acme"}, "OwnerId": "005OWNER",
        "CreatedDate": "2024-01-01T00:00:00.000+0000", "LastModifiedDate": "2024-02-01T00:00:00.000+0000", **extra,
    })


def _case(**extra: Any) -> SalesforceCase:  # noqa: ANN401
    return SalesforceCase.model_validate({
        "Id": "500A", "CaseNumber": "00001001", "Subject": "Sync stalls", "Status": "Closed", "AccountId": "001A",
        "CreatedDate": "2024-01-01T00:00:00.000+0000", "LastModifiedDate": "2024-03-05T10:00:00.000+0000", **extra,
    })


def _task(**extra: Any) -> SalesforceTask:  # noqa: ANN401
    return SalesforceTask.model_validate({
        "Id": "00TA", "Subject": "Call back", "Status": "Open", "WhatId": "001A", "What": {"Type": "Account"},
        "CreatedDate": "2024-01-01T00:00:00.000+0000", "LastModifiedDate": "2024-02-01T00:00:00.000+0000", **extra,
    })


class TestWhoCreatedAndChanged:
    def test_a_deal_names_its_owner_creator_and_last_editor_by_user_id(self) -> None:
        record = _make_connector()._build_deal_record(_deal(CreatedById="005MAKER", LastModifiedById="005EDITOR"))

        links = _links(record)
        assert links[EntityRelations.OWNED_BY] == ["005OWNER"]
        assert links[EntityRelations.CREATED_BY] == ["005MAKER"]
        assert links[EntityRelations.LAST_MODIFIED_BY] == ["005EDITOR"]

    def test_a_deal_read_without_them_names_neither(self) -> None:
        record = _make_connector()._build_deal_record(_deal())

        links = _links(record)
        assert EntityRelations.CREATED_BY not in links and EntityRelations.LAST_MODIFIED_BY not in links

    def test_a_case_names_its_last_editor_beside_its_creator_by_address(self) -> None:
        record = _make_connector()._build_case_record(_case(
            IsClosed=True, CreatedBy={"Name": "Maker", "Email": "maker@example.com"}, LastModifiedById="005EDITOR",
        ))

        links = _links(record)
        assert links[EntityRelations.LAST_MODIFIED_BY] == ["005EDITOR"]
        # The creator stays the one the case's own field names.
        assert links[EntityRelations.CREATED_BY] == ["maker@example.com"]

    def test_a_task_names_its_last_editor(self) -> None:
        record = _make_connector()._build_task_record(_task(LastModifiedById="005EDITOR"))

        assert _links(record)[EntityRelations.LAST_MODIFIED_BY] == ["005EDITOR"]


class TestClosedDate:
    def test_a_closed_case_is_resolved_when_it_was_closed(self) -> None:
        record = _make_connector()._build_case_record(_case(IsClosed=True, ClosedDate=CLOSED_AT))

        assert record.resolved_at == CLOSED_AT_MS

    def test_a_reopened_case_is_not_resolved(self) -> None:
        record = _make_connector()._build_case_record(_case(Status="Working", IsClosed=False, ClosedDate=CLOSED_AT))

        assert record.resolved_at is None

    @pytest.mark.parametrize("is_closed", [True, None])
    def test_a_case_read_without_its_closed_date_has_none(self, is_closed: bool | None) -> None:
        record = _make_connector()._build_case_record(_case(IsClosed=is_closed))

        assert record.resolved_at is None


class TestTheQueriesAskForThem:
    @pytest.mark.parametrize(("sobject", "soql", "fields"), [
        ("Opportunity", steps.OPPORTUNITY_SOQL, ("CreatedById", "LastModifiedById")),
        ("Case", steps.CASE_SOQL, ("ClosedDate", "LastModifiedById")),
        ("Task", steps.TASK_SOQL, ("LastModifiedById",)),
    ])
    def test_each_step_selects_them_and_may_leave_them_out(self, sobject: str, soql: str, fields: tuple[str, ...]) -> None:
        selected = soql_fields.selected_fields(soql)
        for field in fields:
            assert field in selected
            # Only describes the record: an org that does not show one still has its records read without it.
            assert field.lower() in soql_fields.DROPPABLE[sobject]

    def test_a_closed_date_hidden_from_a_reader_goes_from_the_stored_case(self) -> None:
        assert hidden_values.KEPT_IN["Case"]["closeddate"] == ("resolvedAtTimestamp",)
        # Kept only while the case is closed, the resolved date says what IsClosed says.
        assert "resolvedAtTimestamp" in hidden_values.KEPT_IN["Case"]["isclosed"]
        assert "closeddate" not in hidden_values.KEPT_IN["Task"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("record_type", ["DEAL", "CASE", "TASK"])
    async def test_the_reindex_check_reads_the_same_fields(self, record_type: str) -> None:
        connector = _make_connector()
        connector._readable_soql = AsyncMock(side_effect=lambda _v, _o, soql, **_k: soql)
        connector._fetch_first_record = AsyncMock(return_value=None)
        step_soql = {"DEAL": steps.OPPORTUNITY_SOQL, "CASE": steps.CASE_SOQL, "TASK": steps.TASK_SOQL}[record_type]

        await connector._fetch_salesforce_record_if_updated("006000000000001AAA", record_type, 0, "59.0")

        asked = connector._fetch_first_record.await_args.kwargs["soql"]
        assert set(soql_fields.selected_fields(step_soql)) <= set(soql_fields.selected_fields(asked))


class TestRecordsWrittenBeforeAreReadAgain:
    @staticmethod
    def _connector(point: dict[str, Any]) -> Any:  # noqa: ANN401
        connector = _make_connector()
        connector.records_sync_point.read_sync_point = AsyncMock(return_value=point)
        connector._known_texts = AsyncMock(return_value={})
        return connector

    @pytest.mark.asyncio
    @pytest.mark.parametrize("sobject", ["Opportunity", "Case", "Task"])
    async def test_a_checkpoint_from_before_reads_every_record(self, sobject: str) -> None:
        connector = self._connector({"lastSyncTimestamp": 1_700_000_000_000})

        assert await connector._since("59.0", sobject, {"lastSyncTimestamp": 1_700_000_000_000}) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("sobject", ["Opportunity", "Case", "Task"])
    async def test_a_checkpoint_that_read_them_reads_what_changed(self, sobject: str) -> None:
        point = {"lastSyncTimestamp": 1_700_000_000_000, "fieldsRead": 1}
        connector = self._connector(point)

        assert await connector._since("59.0", sobject, point) == 1_700_000_000_000

    @pytest.mark.asyncio
    async def test_a_product_checkpoint_is_not_read_again(self) -> None:
        point = {"lastSyncTimestamp": 1_700_000_000_000}
        connector = self._connector(point)

        assert await connector._since("59.0", "Product2", point) == 1_700_000_000_000
