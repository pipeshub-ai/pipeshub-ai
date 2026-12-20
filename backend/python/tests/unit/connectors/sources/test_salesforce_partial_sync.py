"""A Salesforce sync where one object type cannot be read.

One object type failing must not stop the others, every record the run wrote still gets its
access, and the run does not count as a success. A field the org does not expose is left out
of the query instead of failing it.
"""

import json
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.salesforce import soql_fields
from app.connectors.sources.salesforce.connector import (
    CASES_SYNC_POINT_KEY,
    DEALS_SYNC_POINT_KEY,
    FILES_SYNC_POINT_KEY,
    PRODUCTS_SYNC_POINT_KEY,
    SOLD_IN_SYNC_POINT_KEY,
    TASKS_SYNC_POINT_KEY,
    SalesforceConnector,
)
from app.models.entities import RecordType
from app.services.notification.types import NotificationType
from app.sources.client.salesforce.salesforce import SalesforceResponse

CASE_FIELDS = (
    "Id", "CaseNumber", "Subject", "Status", "Priority", "Type", "OwnerId", "AccountId", "ContactId",
    "CreatedById", "CreatedDate", "LastModifiedDate", "SystemModstamp", "IsClosed",
)
TASK_FIELDS = (
    "Id", "Subject", "Status", "Priority", "ActivityDate", "Description", "WhoId", "WhatId", "OwnerId",
    "TaskSubtype", "CreatedById", "CreatedDate", "LastModifiedDate", "SystemModstamp",
)
OPPORTUNITY_FIELDS = (
    "Id", "Name", "AccountId", "StageName", "Amount", "ExpectedRevenue", "CloseDate", "Probability", "Type",
    "Description", "OwnerId", "IsWon", "IsClosed", "CreatedDate", "LastModifiedDate",
)
REFS = {
    "OwnerId": "Owner", "AccountId": "Account", "ContactId": "Contact", "CreatedById": "CreatedBy",
    "WhoId": "Who", "WhatId": "What",
}
NOW_MS = 1_800_000_000_000


def _describe(fields: tuple[str, ...]) -> dict[str, Any]:
    return {"fields": [{"name": f, "relationshipName": REFS.get(f)} for f in fields]}


class _FakeSalesforce:
    """The REST calls a sync makes: every query answers no rows unless ``fail`` says otherwise."""

    def __init__(self, *, case_fields: tuple[str, ...] = CASE_FIELDS,
                 fail: tuple[str, int | None, str] | None = None,
                 described: dict[str, tuple[str, ...]] | None = None,
                 deleted_fail: dict[str, int] | None = None) -> None:
        self.case_fields = case_fields
        self.fail = fail  # (object, status or None for no answer, errorCode)
        self.described = {"Case": case_fields, **(described or {})}
        self.deleted_fail = deleted_fail or {}
        self.queries: list[str] = []
        self.deleted_asked: list[str] = []

    def _answer(self, q: str) -> SalesforceResponse:
        self.queries.append(q)
        if " FROM Case" in q:
            missing = [f for f in ("IsClosed",) if f in q and f not in self.case_fields]
            if missing:
                body = [{"errorCode": "INVALID_FIELD",
                         "message": f"\n{q[-60:]}\n^\nERROR at Row:1:Column:2\nNo such column '{missing[0]}' on entity 'Case'"}]
                return SalesforceResponse(success=False, error="HTTP 400", message=json.dumps(body), status_code=400)
        if self.fail and f" FROM {self.fail[0]} " in f"{q} ":
            obj, status, code = self.fail
            if status is None:
                # What the data source answers when the request raised (a lost connection).
                return SalesforceResponse(success=False, error="Server disconnected")
            body = [{"errorCode": code, "message": f"query {q} failed"}]
            return SalesforceResponse(success=False, error=f"HTTP {status}", message=json.dumps(body), status_code=status)
        return SalesforceResponse(success=True, data={"records": [], "done": True, "totalSize": 0})

    async def soql_query(self, api_version: str, q: str) -> SalesforceResponse:
        return self._answer(q)

    async def soql_query_all(self, api_version: str, q: str) -> SalesforceResponse:
        return self._answer(q)

    async def sobject_describe(self, api_version: str, sobject: str) -> SalesforceResponse:
        if sobject in self.described:
            return SalesforceResponse(success=True, data=_describe(self.described[sobject]), status_code=200)
        return SalesforceResponse(success=False, error="HTTP 404", status_code=404)

    async def s_object_get_deleted(self, sobject_api_name: str, version: str, start: str, end: str) -> SalesforceResponse:
        self.deleted_asked.append(sobject_api_name)
        status = self.deleted_fail.get(sobject_api_name)
        if status:
            body = [{"errorCode": "SERVER_UNAVAILABLE", "message": "try later"}]
            return SalesforceResponse(success=False, error=f"HTTP {status}", message=json.dumps(body), status_code=status)
        return SalesforceResponse(success=True, data={"deletedRecords": [], "latestDateCovered": None}, status_code=200)


def _connector(
    fake: _FakeSalesforce, order: list[str], *, real_deletions: bool = False, incremental: bool = False,
) -> SalesforceConnector:
    from tests.unit.connectors.sources.test_salesforce_connector import _make_connector

    connector = _make_connector()
    connector.data_source = fake
    connector._reinitialize_token_if_needed = AsyncMock()
    connector.drop_authenticator_link_if_listed = AsyncMock()
    connector._get_api_version = AsyncMock(return_value="59.0")
    connector._notify = AsyncMock()

    def step(name: str, result: object = None) -> AsyncMock:
        async def _run(*_a: object, **_k: object) -> object:
            order.append(name)
            return result
        return AsyncMock(side_effect=_run)

    connector._sync_user_list = step("users")
    connector._sync_roles = step("roles")
    connector._sync_user_groups = step("groups")
    connector._sync_accounts = step("accounts", set())
    connector._sync_contacts = step("contacts")
    connector._sync_leads = step("leads")
    connector._sync_products = step("products")
    connector._sync_opportunities = step("opportunities", {"006A"})
    connector._sync_sold_in_edges = step("sold_in")
    connector._sync_tasks = step("tasks")
    connector._sync_files = step("files")
    connector._sync_permissions_edges = step("permissions")
    if not real_deletions:
        connector._deletions = MagicMock(return_value=SimpleNamespace(
            run=step("deletions"), run_one=step("deletions"),
            release_held_account_groups=step("held_groups"),
        ))
    connector._file_links = MagicMock(return_value=SimpleNamespace(run=step("file_links")))
    real_cases = connector._sync_cases

    async def _cases(pages: object) -> object:
        order.append("cases")
        return await real_cases(pages)

    connector._sync_cases = _cases
    connector.records_sync_point = MagicMock()
    async def _read_point(key: str) -> dict[str, Any]:
        # Deletion checkpoints an hour old; every record checkpoint set only on an incremental run.
        if key.startswith("deleted_") and key != "deleted_Account_held":
            return {"lastSyncTimestamp": NOW_MS - 3_600_000}
        return {"lastSyncTimestamp": NOW_MS - 3_600_000} if incremental else {}

    connector.records_sync_point.read_sync_point = AsyncMock(side_effect=_read_point)
    connector.records_sync_point.update_sync_point = AsyncMock()
    return connector


async def _run(connector: SalesforceConnector) -> None:
    with patch(
        "app.connectors.sources.salesforce.connector.load_connector_filters",
        new_callable=AsyncMock, return_value=(FilterCollection(), FilterCollection()),
    ):
        await connector.run_sync()


def _saved_points(connector: SalesforceConnector) -> set[str]:
    return {c.args[0] for c in connector.records_sync_point.update_sync_point.await_args_list}


def _notices(connector: SalesforceConnector) -> list[Any]:
    return [c.args[0] for c in connector._notify.await_args_list]


@pytest.mark.asyncio
async def test_a_case_field_the_org_does_not_expose_is_left_out_of_the_query() -> None:
    order: list[str] = []
    fake = _FakeSalesforce(case_fields=tuple(f for f in CASE_FIELDS if f != "IsClosed"))
    connector = _connector(fake, order)

    await _run(connector)

    case_queries = [q for q in fake.queries if " FROM Case" in q]
    assert case_queries and all("IsClosed" not in q for q in case_queries)
    assert CASES_SYNC_POINT_KEY in _saved_points(connector)
    assert order[-1] == "permissions"
    # The admin hears which field was left out, as a warning, not as a stopped sync.
    [notice] = _notices(connector)
    assert notice.type is NotificationType.CONNECTOR_WARNING
    assert "Case" in notice.message and "IsClosed" in notice.message


@pytest.mark.asyncio
async def test_a_5xx_on_one_object_type_does_not_stop_the_others(caplog: pytest.LogCaptureFixture) -> None:
    order: list[str] = []
    fake = _FakeSalesforce(fail=("Case", 503, "SERVER_UNAVAILABLE"))
    connector = _connector(fake, order)

    with caplog.at_level(logging.DEBUG), pytest.raises(IncompleteSyncError) as raised:
        await _run(connector)

    # Every step after the cases ran, and only the cases' checkpoint stayed where it was.
    assert order.index("cases") < order.index("tasks") < order.index("files") < order.index("permissions")
    saved = _saved_points(connector)
    assert CASES_SYNC_POINT_KEY not in saved
    assert DEALS_SYNC_POINT_KEY in saved
    # A full sync that missed an object type did not see all of Salesforce.
    assert connector.full_sync_coverage().complete is False

    # The failure names the object type, the error class and the status; never the query.
    message = str(raised.value)
    assert "Case" in message and "HTTP 503" in message and "unavailable" in message
    for text in (message, *(n.message for n in _notices(connector)), caplog.text):
        assert "SELECT" not in text and "query " not in text
    [notice] = _notices(connector)
    assert notice.type is NotificationType.CONNECTOR_WARNING
    assert "Case" in notice.message and "HTTP 503" in notice.message


@pytest.mark.asyncio
async def test_records_synced_before_a_failed_object_type_still_get_their_permissions() -> None:
    order: list[str] = []
    fake = _FakeSalesforce(fail=("Case", 500, "UNKNOWN_EXCEPTION"))
    connector = _connector(fake, order)

    with pytest.raises(IncompleteSyncError):
        await _run(connector)

    assert order.index("opportunities") < order.index("cases") < order.index("permissions")
    connector._sync_permissions_edges.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_spent_api_allowance_still_stops_the_run() -> None:
    order: list[str] = []
    fake = _FakeSalesforce(fail=("Case", 403, "REQUEST_LIMIT_EXCEEDED"))
    connector = _connector(fake, order)

    with pytest.raises(Exception) as raised:
        await _run(connector)

    assert not isinstance(raised.value, IncompleteSyncError)
    assert "tasks" not in order and "permissions" not in order


def _readable(soql: str, describe: dict[str, Any]) -> tuple[str, list[str]]:
    kept, dropped, needed = soql_fields.readable_select(soql, describe, soql_fields.DROPPABLE["Case"])
    assert needed == []
    return kept, dropped


def test_readable_select_keeps_relationships_and_subqueries() -> None:
    soql = (
        "SELECT Id, Owner.Email, CreatedBy.Name, IsClosed, "
        "(SELECT Id, IsClosed FROM Opportunities ORDER BY CloseDate ASC) FROM Case WHERE IsDeleted = false"
    )
    kept, dropped = _readable(soql, _describe(tuple(f for f in CASE_FIELDS if f != "IsClosed")))
    assert dropped == ["IsClosed"]
    # A subquery is the child object's own fields: kept as written.
    assert kept == (
        "SELECT Id, Owner.Email, CreatedBy.Name, "
        "(SELECT Id, IsClosed FROM Opportunities ORDER BY CloseDate ASC) FROM Case WHERE IsDeleted = false"
    )


def test_readable_select_drops_a_relationship_whose_field_is_hidden() -> None:
    kept, dropped = _readable(
        "SELECT Id, Contact.Email, Contact.Name, What.Name FROM Case", _describe(("Id", "CaseNumber", "WhatId")),
    )
    # WhatId is listed without its relationship name: the path through it is kept.
    assert dropped == ["Contact.Email", "Contact.Name"]
    assert kept == "SELECT Id, What.Name FROM Case"


def test_readable_select_never_drops_a_field_that_places_the_record() -> None:
    soql = "SELECT Id, Subject, WhatId, What.Type FROM Task"
    kept, dropped, needed = soql_fields.readable_select(
        soql, _describe(("Id", "Subject")), soql_fields.DROPPABLE["Task"],
    )
    assert (kept, dropped, needed) == (soql, [], ["WhatId", "What.Type"])


def test_readable_select_leaves_a_query_it_cannot_read_unchanged() -> None:
    soql = "SELECT COUNT() FROM Case"
    assert _readable(soql, {"fields": "not a list"}) == (soql, [])


# --- review round 1: dependent checkpoints, getDeleted, requests that got no answer, field lists ---


@pytest.mark.asyncio
async def test_line_items_keep_their_checkpoint_when_the_deals_could_not_be_read() -> None:
    # A line item whose deal was not stored is skipped; moving its cursor on would lose it for good.
    order: list[str] = []
    connector = _connector(_FakeSalesforce(), order, incremental=True)

    async def _deals_unreadable(pages: object) -> object:
        order.append("opportunities")
        async for _ in pages:
            pass
        return set()

    connector._sync_opportunities = _deals_unreadable
    connector.data_source.fail = ("Opportunity", 503, "SERVER_UNAVAILABLE")

    with pytest.raises(IncompleteSyncError):
        await _run(connector)

    assert "sold_in" in order
    assert SOLD_IN_SYNC_POINT_KEY not in _saved_points(connector)
    assert PRODUCTS_SYNC_POINT_KEY in _saved_points(connector)


@pytest.mark.asyncio
async def test_tasks_and_files_keep_their_checkpoints_when_the_cases_could_not_be_read() -> None:
    order: list[str] = []
    connector = _connector(_FakeSalesforce(fail=("Case", 500, "UNKNOWN_EXCEPTION")), order, incremental=True)

    with pytest.raises(IncompleteSyncError):
        await _run(connector)

    assert order.index("tasks") < order.index("files") < order.index("permissions")
    saved = _saved_points(connector)
    assert not {TASKS_SYNC_POINT_KEY, FILES_SYNC_POINT_KEY} & saved
    assert {DEALS_SYNC_POINT_KEY, SOLD_IN_SYNC_POINT_KEY} <= saved


@pytest.mark.asyncio
async def test_a_failed_get_deleted_does_not_stop_the_sync() -> None:
    order: list[str] = []
    fake = _FakeSalesforce(deleted_fail={"Opportunity": 503})
    connector = _connector(fake, order, real_deletions=True)

    with patch("app.connectors.sources.salesforce.connector.get_epoch_timestamp_in_ms", return_value=NOW_MS), \
            pytest.raises(IncompleteSyncError) as raised:
        await _run(connector)

    # Every other object's deletions were still read, and the records got their access.
    assert fake.deleted_asked == ["Opportunity", "Case", "Task", "Product2", "ContentDocument", "Account"]
    assert order[-1] == "permissions"
    assert "deleted Opportunity" in str(raised.value) and "HTTP 503" in str(raised.value)
    assert "deleted_Opportunity" not in _saved_points(connector)
    assert "deleted_Case" in _saved_points(connector)


@pytest.mark.asyncio
async def test_a_full_sync_that_missed_an_object_reconciles_deletions_instead_of_starting_from_now() -> None:
    # Its cleanup unlinks nothing, so deletions before its start would otherwise never be found.
    order: list[str] = []
    connector = _connector(_FakeSalesforce(fail=("Case", 503, "SERVER_UNAVAILABLE")), order)

    with pytest.raises(IncompleteSyncError):
        await _run(connector)

    runs = connector._deletions.return_value.run_one.await_args_list
    assert runs and all(c.kwargs["full_run"] is False for c in runs)


@pytest.mark.asyncio
async def test_a_complete_full_sync_still_starts_deletion_tracking_from_now() -> None:
    order: list[str] = []
    connector = _connector(_FakeSalesforce(), order)

    await _run(connector)

    runs = connector._deletions.return_value.run_one.await_args_list
    assert runs and all(c.kwargs["full_run"] is True for c in runs)


@pytest.mark.asyncio
async def test_a_request_that_got_no_answer_stops_the_sync() -> None:
    # No status: the connection or the sign-in failed, not the object; every later request would too.
    order: list[str] = []
    connector = _connector(_FakeSalesforce(fail=("Case", None, "")), order)

    with pytest.raises(Exception) as raised:
        await _run(connector)

    assert not isinstance(raised.value, IncompleteSyncError)
    assert "tasks" not in order and "permissions" not in order


@pytest.mark.asyncio
async def test_a_hidden_field_that_places_a_task_fails_the_task_step_instead_of_unlinking_it() -> None:
    order: list[str] = []
    hidden = tuple(f for f in TASK_FIELDS if f != "WhatId")
    fake = _FakeSalesforce(described={"Task": hidden})
    connector = _connector(fake, order)
    real_tasks = SalesforceConnector._sync_tasks.__get__(connector)

    async def _tasks(pages: object, **kwargs: object) -> object:
        order.append("tasks")
        return await real_tasks(pages, **kwargs)

    connector._sync_tasks = _tasks

    await _run(connector)

    task_queries = [q for q in fake.queries if " FROM Task" in q and "SELECT Id, Subject" in q]
    assert task_queries and all("WhatId" in q for q in task_queries)
    [notice] = _notices(connector)
    assert "Task" in notice.message and "WhatId" in notice.message


@pytest.mark.asyncio
async def test_the_content_stream_reads_the_fields_the_sync_read() -> None:
    order: list[str] = []
    fake = _FakeSalesforce(described={"Opportunity": tuple(f for f in OPPORTUNITY_FIELDS if f != "Description")})
    connector = _connector(fake, order)
    record = SimpleNamespace(external_record_id="006000000000001AAA")

    with pytest.raises(HTTPException):  # the fake has no such deal
        await connector._process_deal_record(record)

    [q] = [q for q in fake.queries if " FROM Opportunity" in q]
    assert "Description" not in q


@pytest.mark.asyncio
async def test_the_reindex_freshness_check_reads_the_fields_the_sync_read() -> None:
    order: list[str] = []
    fake = _FakeSalesforce(case_fields=tuple(f for f in CASE_FIELDS if f != "IsClosed"))
    connector = _connector(fake, order)

    found = await connector._fetch_salesforce_record_if_updated(
        "500000000000001AAA", RecordType.CASE.value, NOW_MS - 3_600_000, "59.0",
    )

    assert found is None
    [q] = [q for q in fake.queries if " FROM Case" in q]
    assert "IsClosed" not in q
