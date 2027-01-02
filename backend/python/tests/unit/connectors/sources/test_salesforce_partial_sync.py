"""A Salesforce sync where one object type cannot be read.

One object type failing must not stop the others, every record the run wrote still gets its
access, and the run does not count as a success. A field the org does not expose is left out
of the query instead of failing it.
"""

import contextlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from fastapi import HTTPException

from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.salesforce import soql_fields, steps
from app.connectors.sources.salesforce.connector import (
    ACCOUNTS_SYNC_POINT_KEY,
    CASES_SYNC_POINT_KEY,
    CONTACTS_SYNC_POINT_KEY,
    DEALS_SYNC_POINT_KEY,
    FILES_SYNC_POINT_KEY,
    PRODUCTS_SYNC_POINT_KEY,
    SOLD_IN_SYNC_POINT_KEY,
    TASKS_SYNC_POINT_KEY,
    SalesforceCase,
    SalesforceConnector,
    SalesforceOpportunity,
)
from app.connectors.sources.salesforce.deletions import TRACKED, DeletionStart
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
    "Description", "OwnerId", "IsWon", "IsClosed", "CreatedDate", "LastModifiedDate", "SystemModstamp",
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
    deletion_points: bool = True,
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
    connector._file_links = MagicMock(return_value=SimpleNamespace(run=step("file_links", {})))
    real_cases = connector._sync_cases

    async def _cases(pages: object) -> object:
        order.append("cases")
        return await real_cases(pages)

    connector._sync_cases = _cases
    connector.records_sync_point = MagicMock()
    async def _read_point(key: str) -> dict[str, Any]:
        # Deletion checkpoints an hour old; every record checkpoint set only on an incremental run.
        if key.startswith("deleted_") and key != "deleted_Account_held":
            return {"lastSyncTimestamp": NOW_MS - 3_600_000} if deletion_points else {}
        return {"lastSyncTimestamp": NOW_MS - 3_600_000} if incremental else {}

    connector.records_sync_point.read_sync_point = AsyncMock(side_effect=_read_point)
    connector.records_sync_point.update_sync_point = AsyncMock()
    connector.data_entities_processor.get_records_by_record_type = AsyncMock(return_value=[])
    if incremental:
        connector.data_entities_processor.full_sync_running = MagicMock(return_value=False)
    return connector


def _reading(order: list[str], name: str, result: object = None) -> Callable[..., Awaitable[object]]:
    """A step that reads its pages (so the fake's failure surfaces) and writes nothing."""
    async def _run(pages: object, *_a: object, **_k: object) -> object:
        order.append(name)
        async for _ in pages:
            pass
        return result
    return _run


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

    # The steps that do not hang under a case ran; those that do waited for the next sync.
    assert order.index("opportunities") < order.index("cases") < order.index("permissions")
    assert "tasks" not in order and "files" not in order
    saved = _saved_points(connector)
    assert not {CASES_SYNC_POINT_KEY, TASKS_SYNC_POINT_KEY, FILES_SYNC_POINT_KEY} & saved
    assert DEALS_SYNC_POINT_KEY in saved
    # A full sync that missed an object type did not see all of Salesforce.
    assert connector.full_sync_coverage().complete is False

    # The failure names the object type, the error class and the status; never the query.
    message = str(raised.value)
    assert "Case" in message and "HTTP 503" in message and "unavailable" in message
    assert "Task (waits for Case)" in message
    for text in (message, *(n.message for n in _notices(connector)), caplog.text):
        assert "SELECT" not in text and "query " not in text
    [notice] = _notices(connector)
    assert notice.type is NotificationType.CONNECTOR_WARNING
    assert "Case" in notice.message and "HTTP 503" in notice.message
    assert "Task was not synced this time because Case could not be read" in notice.message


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
async def test_line_items_wait_for_the_next_sync_when_the_deals_could_not_be_read() -> None:
    # A line item whose deal was not stored would be skipped; moving its cursor on would lose it for good.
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

    assert "sold_in" not in order
    assert SOLD_IN_SYNC_POINT_KEY not in _saved_points(connector)
    assert PRODUCTS_SYNC_POINT_KEY in _saved_points(connector)


@pytest.mark.asyncio
async def test_tasks_and_files_wait_for_the_next_sync_when_the_cases_could_not_be_read() -> None:
    order: list[str] = []
    connector = _connector(_FakeSalesforce(fail=("Case", 500, "UNKNOWN_EXCEPTION")), order, incremental=True)

    with pytest.raises(IncompleteSyncError):
        await _run(connector)

    # Nothing is written under a parent the sync could not read; the next sync reads them again.
    assert "tasks" not in order and "files" not in order and order[-1] == "permissions"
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
async def test_a_full_sync_that_missed_an_object_leaves_deletion_tracking_to_a_complete_sync() -> None:
    # Its cleanup unlinks nothing, so it must not start tracking from now (deletions before it
    # would never be found), nor remove what a listing does not show (see the trash test below).
    order: list[str] = []
    connector = _connector(_FakeSalesforce(fail=("Case", 503, "SERVER_UNAVAILABLE")), order)

    with pytest.raises(IncompleteSyncError):
        await _run(connector)

    runs = connector._deletions.return_value.run_one.await_args_list
    assert runs and all(c.kwargs["mode"] is DeletionStart.LATER for c in runs)


@pytest.mark.asyncio
async def test_a_complete_full_sync_still_starts_deletion_tracking_from_now() -> None:
    order: list[str] = []
    connector = _connector(_FakeSalesforce(), order)

    await _run(connector)

    runs = connector._deletions.return_value.run_one.await_args_list
    assert runs and all(c.kwargs["mode"] is DeletionStart.FROM_NOW for c in runs)


@pytest.mark.asyncio
async def test_a_request_that_got_no_answer_stops_the_sync() -> None:
    # No status: the connection or the sign-in failed, not the object; every later step would fail too. Only access is
    # tried once more, to the records and to private files: who lost it in Salesforce must not keep it while syncs break.
    order: list[str] = []
    connector = _connector(_FakeSalesforce(fail=("Case", None, "")), order)

    with pytest.raises(Exception) as raised:
        await _run(connector)

    assert not isinstance(raised.value, IncompleteSyncError)
    assert "tasks" not in order
    assert order[order.index("cases") + 1:] == ["permissions", "file_links"]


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


# --- review round 2: steps wait for their parents; an incomplete sync removes nothing it did not see deleted ---


def _stored_deal(connector: SalesforceConnector) -> None:
    """The graph holds one deal (and so one record of every kind the deletions read)."""
    node = {"id": "rec-1", "externalRecordId": "006000000000001AAA", "recordType": RecordType.DEAL.value,
            "connectorId": connector.connector_id}
    tx_store = MagicMock()
    tx_store.get_nodes_by_field_in = AsyncMock(return_value=[node])
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=tx_store)
    transaction.__aexit__ = AsyncMock(return_value=False)
    connector.data_store_provider.transaction = MagicMock(return_value=transaction)
    connector.data_entities_processor.on_record_deleted = AsyncMock()


@pytest.mark.asyncio
@pytest.mark.parametrize("incremental", [False, True])
async def test_an_incomplete_sync_removes_nothing_it_did_not_see_deleted(incremental: bool) -> None:
    # No deletion checkpoint yet, and the Case step failed. A listing of live ids cannot tell a
    # deleted record from one the connected user no longer sees: nothing may go to the trash.
    order: list[str] = []
    fake = _FakeSalesforce(fail=("Case", 503, "SERVER_UNAVAILABLE"))
    connector = _connector(fake, order, real_deletions=True, incremental=incremental, deletion_points=False)
    _stored_deal(connector)

    with pytest.raises(IncompleteSyncError):
        await _run(connector)

    connector.data_entities_processor.on_record_deleted.assert_not_awaited()
    assert not [q for q in fake.queries if q.startswith("SELECT Id FROM ")]
    assert not {p for p in _saved_points(connector) if p.startswith("deleted_")}
    # The incremental check that each stored file is still on its record removes what it does not find. In an incomplete
    # sync it only reads which files are private.
    assert connector._file_links.return_value.run.await_args_list == ([call(remove=False)] if incremental else [])


@pytest.mark.asyncio
async def test_a_complete_incremental_sync_still_reconciles_an_untracked_object() -> None:
    order: list[str] = []
    fake = _FakeSalesforce()
    connector = _connector(fake, order, real_deletions=True, incremental=True, deletion_points=False)
    _stored_deal(connector)

    await _run(connector)

    assert "SELECT Id FROM Opportunity" in fake.queries
    assert "deleted_Opportunity" in _saved_points(connector)
    assert "file_links" in order


@pytest.mark.asyncio
async def test_each_object_s_deletions_see_a_failure_of_the_one_before() -> None:
    # A full sync whose getDeleted for Opportunity failed is no longer complete: Case, with no
    # checkpoint yet, must not start tracking from now.
    order: list[str] = []
    fake = _FakeSalesforce(deleted_fail={"Opportunity": 503})
    connector = _connector(fake, order, real_deletions=True)
    points = {"deleted_Opportunity": {"lastSyncTimestamp": NOW_MS - 3_600_000}}
    connector.records_sync_point.read_sync_point = AsyncMock(side_effect=lambda key: points.get(key, {}))
    _stored_deal(connector)

    with patch("app.connectors.sources.salesforce.connector.get_epoch_timestamp_in_ms", return_value=NOW_MS), \
            pytest.raises(IncompleteSyncError):
        await _run(connector)

    saved = _saved_points(connector)
    assert not {"deleted_Opportunity", "deleted_Case", "deleted_Task"} & saved
    connector.data_entities_processor.on_record_deleted.assert_not_awaited()


@pytest.mark.asyncio
async def test_contacts_wait_for_the_next_sync_when_the_accounts_could_not_be_read() -> None:
    # A contact written now would have no membership of its account, and the next sync would
    # skip it as unchanged: it is not written until its account can be.
    order: list[str] = []
    connector = _connector(_FakeSalesforce(fail=("Account", 503, "SERVER_UNAVAILABLE")), order, incremental=True)
    connector._sync_accounts = _reading(order, "accounts", set())

    with pytest.raises(IncompleteSyncError) as raised:
        await _run(connector)

    assert "contacts" not in order and "leads" in order and "products" in order
    assert not {ACCOUNTS_SYNC_POINT_KEY, CONTACTS_SYNC_POINT_KEY} & _saved_points(connector)
    assert "Contact (waits for Account)" in str(raised.value)
    assert order[-1] == "permissions"


@pytest.mark.asyncio
async def test_tasks_wait_for_the_next_sync_when_the_products_could_not_be_read() -> None:
    order: list[str] = []
    connector = _connector(_FakeSalesforce(fail=("Product2", 500, "UNKNOWN_EXCEPTION")), order, incremental=True)
    connector._sync_products = _reading(order, "products")

    with pytest.raises(IncompleteSyncError):
        await _run(connector)

    assert "tasks" not in order and "sold_in" not in order and "opportunities" in order
    assert not {TASKS_SYNC_POINT_KEY, SOLD_IN_SYNC_POINT_KEY, FILES_SYNC_POINT_KEY} & _saved_points(connector)


def test_each_step_s_parents_are_read_from_the_lookups_it_selects() -> None:
    parents = {name: steps.parents_of(soql) for name, soql in steps.STEPS}
    assert parents == {
        "Account": set(),
        "Contact": {"Account"},
        "Lead": set(),
        "Product2": set(),
        "Opportunity": {"Account"},
        "OpportunityLineItem": {"Opportunity", "Product2"},
        "Case": {"Account"},
        "Task": {"Account", "Opportunity", "Case", "Product2"},
        "ContentVersion": {"Account", "Opportunity", "Case", "Task"},
    }
    # A step runs after every step it hangs under.
    names = [name for name, _ in steps.STEPS]
    for name, of in parents.items():
        assert all(names.index(parent) < names.index(name) for parent in of), name


def test_a_query_that_reads_a_new_lookup_must_say_what_it_hangs_under() -> None:
    with pytest.raises(steps.UnknownLookupError):
        steps.parents_of("SELECT Id, ParentId FROM Case")
    with pytest.raises(steps.UnknownLookupError):
        steps.parents_of("SELECT Id, Campaign.Name FROM Opportunity")


@pytest.mark.asyncio
async def test_the_sync_runs_the_steps_in_order_with_the_queries_their_parents_come_from() -> None:
    order: list[str] = []
    connector = _connector(_FakeSalesforce(), order)
    real_run_step = connector._run_step
    ran: list[tuple[str, str]] = []

    async def _spy(what: str, soql: str, body: object) -> None:
        ran.append((what, soql))
        await real_run_step(what, soql, body)

    connector._run_step = _spy
    real_readable = connector._readable_soql
    read: dict[str, str] = {}

    async def _readable(api_version: str, sobject: str, soql: str) -> str:
        read.setdefault(sobject, soql)
        return await real_readable(api_version, sobject, soql)

    connector._readable_soql = _readable

    await _run(connector)

    assert ran == list(steps.STEPS)
    # The query each step sends is the one its parents were read from.
    for name, soql in steps.STEPS:
        if name in read:
            assert read[name] == soql, name
    assert set(read) == {
        "Account", "Contact", "Lead", "Product2", "Opportunity", "OpportunityLineItem", "Case", "Task",
    }


@pytest.mark.asyncio
async def test_a_describe_that_cannot_be_read_keeps_the_field_list_the_sync_used() -> None:
    order: list[str] = []
    fake = _FakeSalesforce(described={"Opportunity": tuple(f for f in OPPORTUNITY_FIELDS if f != "Description")})
    connector = _connector(fake, order)
    await _run(connector)

    # Describe now fails; the next sync and the content stream still leave the field out.
    del fake.described["Opportunity"]
    fake.queries.clear()
    await _run(connector)
    with pytest.raises(HTTPException):
        await connector._process_deal_record(SimpleNamespace(external_record_id="006000000000001AAA"))

    [stream_query] = [q for q in fake.queries if q.startswith("SELECT Id") and " FROM Opportunity WHERE Id =" in q]
    assert "Description" not in stream_query


@pytest.mark.asyncio
async def test_a_describe_that_could_not_be_read_is_asked_again() -> None:
    order: list[str] = []
    fake = _FakeSalesforce()
    connector = _connector(fake, order)
    asked: list[str] = []
    real_describe = fake.sobject_describe

    async def _describe_once_down(api_version: str, sobject: str) -> SalesforceResponse:
        asked.append(sobject)
        if asked.count(sobject) == 1:
            return SalesforceResponse(success=False, error="HTTP 503", status_code=503)
        return await real_describe(api_version, sobject)

    fake.sobject_describe = _describe_once_down
    fake.described["Opportunity"] = tuple(f for f in OPPORTUNITY_FIELDS if f != "Description")

    first = await connector._readable_soql("59.0", "Opportunity", steps.OPPORTUNITY_SOQL)
    second = await connector._readable_soql("59.0", "Opportunity", steps.OPPORTUNITY_SOQL)

    assert first == steps.OPPORTUNITY_SOQL
    assert "Description" not in second


# --- review round 3: no incomplete sync removes what Salesforce's delete log did not list ---

_STORED = {  # tracked object -> (stored record, what removing it looks like)
    "Opportunity": {"id": "rec-deal", "externalRecordId": "006000000000001AAA", "recordType": RecordType.DEAL.value},
    "Case": {"id": "rec-case", "externalRecordId": "500000000000001AAA", "recordType": RecordType.CASE.value},
    "Task": {"id": "rec-task", "externalRecordId": "00T000000000001AAA", "recordType": RecordType.TASK.value},
    "Product2": {"id": "rec-product", "externalRecordId": "01t000000000001AAA",
                 "recordType": RecordType.PRODUCT.value},
    "ContentDocument": {"id": "rec-file", "externalRecordId": "069000000000001-006000000000002",
                        "recordType": RecordType.FILE.value, "externalParentId": "006000000000002AAA"},
}
_ACCOUNT_ID = "001000000000001AAA"
_DELETED_ID = {**{k: v["externalRecordId"].split("-")[0] for k, v in _STORED.items()}, "Account": _ACCOUNT_ID}
_STEP_MOCKS = {
    "Account": "_sync_accounts", "Contact": "_sync_contacts", "Lead": "_sync_leads", "Product2": "_sync_products",
    "Opportunity": "_sync_opportunities", "OpportunityLineItem": "_sync_sold_in_edges", "Case": "_sync_cases",
    "Task": "_sync_tasks", "ContentVersion": "_sync_files",
}


class _DeleteLog(_FakeSalesforce):
    """getDeleted answers one way for every object: ``listed`` names the object's stored record."""

    def __init__(self, log: str, **kwargs: object) -> None:
        super().__init__(**kwargs)
        self.log = log

    async def s_object_get_deleted(self, sobject_api_name: str, version: str, start: str, end: str) -> SalesforceResponse:
        if sobject_api_name in self.deleted_fail:
            return await super().s_object_get_deleted(sobject_api_name, version, start, end)
        if self.log == "lost":
            body = [{"errorCode": "INVALID_REPLICATION_DATE", "message": "too old"}]
            return SalesforceResponse(success=False, error="HTTP 400", message=json.dumps(body), status_code=400)
        if self.log == "unreplicated":
            return SalesforceResponse(success=False, error="HTTP 404", message="[]", status_code=404)
        rows = [{"id": _DELETED_ID[sobject_api_name]}] if self.log == "listed" else []
        return SalesforceResponse(success=True, status_code=200,
                                  data={"deletedRecords": rows, "latestDateCovered": None})


def _graph(connector: SalesforceConnector) -> tuple[list[str], list[str]]:
    """The stored records and the account's group; returns (records removed, groups removed)."""
    nodes = [{**n, "connectorId": connector.connector_id} for n in _STORED.values()]
    group = {"externalGroupId": _ACCOUNT_ID, "groupType": "SALESFORCE_ORG", "connectorId": connector.connector_id}

    async def _nodes(
        *, collection: str, field: str, values: list[str], raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        if collection != "records":
            return [group] if field == "connectorId" else []
        return [n for n in nodes if n.get(field) in values]

    tx_store = MagicMock()
    tx_store.get_nodes_by_field_in = AsyncMock(side_effect=_nodes)
    tx_store.filter_linked_record_ids = AsyncMock(side_effect=lambda ids: ids)
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=tx_store)
    transaction.__aexit__ = AsyncMock(return_value=False)
    connector.data_store_provider.transaction = MagicMock(return_value=transaction)
    connector.data_store_provider.graph_provider.keys_with_edges = AsyncMock(return_value=set())
    connector.data_store_provider.graph_provider.edge_neighbors = AsyncMock(return_value={})
    removed: list[str] = []

    groups: list[str] = []

    async def _deleted(record_id: str) -> None:
        removed.append(record_id)

    async def _group_deleted(external_group_id: str, connector_id: str) -> None:
        groups.append(external_group_id)

    connector.data_entities_processor.on_record_deleted = AsyncMock(side_effect=_deleted)
    connector.data_entities_processor.on_record_group_deleted = AsyncMock(side_effect=_group_deleted)
    return removed, groups


def _incomplete(connector: SalesforceConnector, fake: _FakeSalesforce, shape: str) -> None:
    """Make one part of the sync go unread: a step that fails, a row a step skips, a step whose query Salesforce
    cut short (more rows follow, no URL to them), or a getDeleted read."""
    kind, _, what = shape.partition(":")
    if kind == "getDeleted":
        fake.deleted_fail[what] = 503
        return
    if what == "Case":
        connector._sync_cases = AsyncMock(return_value=set())
    real = getattr(connector, _STEP_MOCKS[what])

    async def _step(*args: object, **kwargs: object) -> object:
        if kind == "skipped":
            connector._skip_record(what, "x", ValueError("unreadable row"))
            return await real(*args, **kwargs)
        if kind == "cut":
            connector._soql_cut = True
            return await real(*args, **kwargs)
        from app.connectors.sources.salesforce.api_errors import SalesforceRequestFailed
        raise RuntimeError(f"{what} query failed") from SalesforceRequestFailed(503, "[]")

    setattr(connector, _STEP_MOCKS[what], _step)


@pytest.mark.asyncio
async def test_no_incomplete_sync_removes_a_record_salesforce_did_not_list_as_deleted() -> None:
    shapes = (
        [f"failed:{step}" for step in _STEP_MOCKS]
        + [f"skipped:{step}" for step in ("Account", "Opportunity", "Case", "Task")]
        + [f"cut:{step}" for step in ("Account", "Opportunity", "Case", "Task")]
        + ["getDeleted:Opportunity"]
    )
    violations: list[str] = []
    runs = 0
    for shape in shapes:
        for log in ("no_cursor", "lost", "unreplicated", "listed", "empty"):
            if shape.startswith("getDeleted") and log == "no_cursor":
                continue  # no cursor, no getDeleted read to fail
            for incremental in (False, True):
                order: list[str] = []
                fake = _DeleteLog(log)
                connector = _connector(fake, order, real_deletions=True, incremental=incremental,
                                       deletion_points=log != "no_cursor")
                connector._file_links = SalesforceConnector._file_links.__get__(connector)
                removed, groups = _graph(connector)
                _incomplete(connector, fake, shape)
                with patch("app.connectors.sources.salesforce.connector.get_epoch_timestamp_in_ms",
                           return_value=NOW_MS):
                    with contextlib.suppress(IncompleteSyncError):
                        await _run(connector)
                assert connector.full_sync_coverage().complete is False, shape
                runs += 1
                listed = {sobject for sobject in TRACKED if log == "listed" and sobject not in fake.deleted_fail}
                allowed = {_STORED[s]["id"] for s in listed if s in _STORED}
                wrong = sorted(set(removed) - allowed)
                wrong_groups = sorted(set(groups) - ({_ACCOUNT_ID} if "Account" in listed else set()))
                if wrong or wrong_groups:
                    violations.append(f"{shape} log={log} incremental={incremental}: {wrong} {wrong_groups}")
    assert runs == len(shapes) * 10 - 2
    assert violations == []
    # The same graph is emptied by a complete sync whose delete log was lost: the check sees removals.
    order.clear()
    fake = _DeleteLog("lost")
    connector = _connector(fake, order, real_deletions=True, incremental=True)
    removed, _ = _graph(connector)
    with patch("app.connectors.sources.salesforce.connector.get_epoch_timestamp_in_ms", return_value=NOW_MS):
        await _run(connector)
    assert set(removed) == {n["id"] for n in _STORED.values()}


def _stored_points(connector: SalesforceConnector, points: dict[str, dict[str, Any]]) -> None:
    async def _read(key: str) -> dict[str, Any]:
        return dict(points.get(key) or {})

    async def _update(key: str, value: dict[str, Any], **_: object) -> None:
        points[key] = dict(value)

    connector.records_sync_point.read_sync_point = AsyncMock(side_effect=_read)
    connector.records_sync_point.update_sync_point = AsyncMock(side_effect=_update)


# --- review round 4: a parent's older children stay owed until every child step under it has read them ---

_DEAL_A = "006000000000011AAA"
_CASE_C = "500000000000011AAA"
_CHECKPOINTED = (
    "accounts", "contacts", "leads", "products", "deals", "sold_in", "cases", "tasks", "files",
    *(f"deleted_{s}" for s in TRACKED),
)


def _failing(status: int, code: str) -> Exception:
    from app.connectors.sources.salesforce.api_errors import SalesforceRequestFailed
    body = json.dumps([{"errorCode": code, "message": "x"}])
    error = RuntimeError("query failed")
    error.__cause__ = SalesforceRequestFailed(status, body)
    return error


class _Org(_FakeSalesforce):
    """Answers the file backfill's walk: the deal has one task; EmailMessage may not exist."""

    def __init__(self) -> None:
        super().__init__()
        self.email_absent = False

    def _answer(self, q: str) -> SalesforceResponse:
        if q.startswith("SELECT Id FROM Task WHERE WhatId IN"):
            self.queries.append(q)
            return SalesforceResponse(success=True, status_code=200, data={
                "records": [{"Id": "00T000000000011AAA"}], "done": True, "totalSize": 1})
        if " FROM EmailMessage " in q and self.email_absent:
            self.queries.append(q)
            body = [{"errorCode": "INVALID_TYPE", "message": "sObject type 'EmailMessage' is not supported."}]
            return SalesforceResponse(success=False, error="HTTP 400", message=json.dumps(body), status_code=400)
        return super()._answer(q)


class _World:
    """One connector over a stored graph and persisted checkpoints, synced several times. The
    deal and case writers are the connector's own; the parent pages of each sync are scripted."""

    def __init__(self) -> None:
        self.fake = _Org()
        self.order: list[str] = []
        self.connector = _connector(self.fake, self.order, incremental=True)
        c = self.connector
        self.points: dict[str, dict[str, Any]] = {k: {"lastSyncTimestamp": NOW_MS - 3_600_000} for k in _CHECKPOINTED}
        self.points["files_layout"] = {"version": 99}
        _stored_points(c, self.points)
        self.graph: dict[str, dict[str, Any]] = {}

        async def _nodes(
            *, collection: str, field: str, values: list[str], raise_on_error: bool = False,
        ) -> list[dict[str, Any]]:
            return [n for n in self.graph.values() if n.get(field) in values]

        async def _nodes_like(
            *, collection: str, filters: dict[str, Any], return_fields: list[str], raise_on_error: bool = False,
        ) -> list[dict[str, Any]]:
            return [n for n in self.graph.values() if all(n.get(name) == value for name, value in filters.items())]

        async def _linked(record_ids: list[str]) -> list[str]:
            return record_ids

        tx_store = MagicMock()
        tx_store.get_nodes_by_field_in = AsyncMock(side_effect=_nodes)
        tx_store.get_nodes_by_filters = AsyncMock(side_effect=_nodes_like)
        tx_store.filter_linked_record_ids = AsyncMock(side_effect=_linked)
        transaction = MagicMock()
        transaction.__aenter__ = AsyncMock(return_value=tx_store)
        transaction.__aexit__ = AsyncMock(return_value=False)
        c.data_store_provider.transaction = MagicMock(return_value=transaction)
        c.data_store_provider.execute_in_transaction = AsyncMock()

        async def _new(pairs: list[tuple[Any, Any]]) -> None:
            for record, _ in pairs:
                self.graph[record.external_record_id] = {
                    "_key": record.id, "externalRecordId": record.external_record_id, "connectorId": c.connector_id,
                    "externalGroupId": record.external_record_group_id, "recordType": record.record_type.value,
                }

        c.data_entities_processor.on_new_records = AsyncMock(side_effect=_new)
        c.data_entities_processor.on_record_content_update = AsyncMock()
        c.data_entities_processor.on_new_record_groups = AsyncMock()
        c._sync_opportunities = SalesforceConnector._sync_opportunities.__get__(c)
        c._sync_cases = SalesforceConnector._sync_cases.__get__(c)
        self.deal_pages: list[Any] = []
        self.case_pages: list[Any] = []
        c._get_updated_deal = lambda *_a, **_k: self._pages(self.deal_pages, SalesforceOpportunity)
        c._get_updated_case = lambda *_a, **_k: self._pages(self.case_pages, SalesforceCase)

        # What each child step was asked to backfill, and whether the step wrote every row.
        self.asked: dict[str, list[set[str]]] = {"Task": [], "ContentVersion": []}
        self.clean: dict[str, list[bool]] = {"Task": [], "ContentVersion": []}
        self.skip_task = False
        real_file = SalesforceConnector._get_updated_file.__get__(c)

        def _task_pages(*_a: object, newly_synced_parent_ids: set[str], **_k: object) -> AsyncIterator[list[Any]]:
            self.asked["Task"][-1] = set(newly_synced_parent_ids)
            return _empty()

        def _file_pages(api_version: str, since: object, newly_synced_parent_ids: set[str]) -> AsyncIterator[list[Any]]:
            self.asked["ContentVersion"][-1] = set(newly_synced_parent_ids)
            return real_file(api_version, since, newly_synced_parent_ids=newly_synced_parent_ids)

        async def _tasks(pages: AsyncIterator[list[Any]], **_k: object) -> None:
            async for _ in pages:
                pass
            if self.skip_task:
                c._skip_record("task", "00T000000000011AAA", ValueError("unbuildable"))

        async def _files(*, file_records_pages: AsyncIterator[list[Any]], **_k: object) -> None:
            async for _ in file_records_pages:
                pass

        c._get_updated_task = _task_pages
        c._get_updated_file = _file_pages
        c._sync_tasks = _tasks
        c._sync_files = _files
        real_run_step = c._run_step

        async def _run_step(what: str, soql: str, body: Callable[[], Awaitable[None]]) -> bool:
            if what in self.asked:
                self.asked[what].append(set())
                skipped = c._problems.skipped_records
                failed = set(c._failed_objects)
                result = await real_run_step(what, soql, body)
                # Judged here, not by the connector: the step ran and wrote every row it read.
                self.clean[what].append(what not in c._failed_objects - failed
                                        and c._problems.skipped_records == skipped)
                return result
            return await real_run_step(what, soql, body)

        c._run_step = _run_step

    @staticmethod
    async def _pages(script: list[Any], model: type) -> AsyncIterator[list[Any]]:
        for page in script:
            if isinstance(page, Exception):
                raise page
            yield [model(**row) for row in page]

    async def sync(self) -> None:
        mark = {child: len(v) for child, v in self.asked.items()}
        with patch("app.connectors.sources.salesforce.connector.get_epoch_timestamp_in_ms", return_value=NOW_MS), \
                contextlib.suppress(Exception):
            await _run(self.connector)
        for child, n in mark.items():
            if len(self.asked[child]) == n:  # the sync stopped before this step
                self.asked[child].append(set())
                self.clean[child].append(False)


async def _empty() -> AsyncIterator[list[Any]]:
    return
    yield


_SHAPES = {
    # A parent step saves a page, then fails on the next one.
    "deal page then failure": {"deals": [[{"Id": _DEAL_A, "Name": "A"}], _failing(503, "SERVER_UNAVAILABLE")]},
    "case page then failure": {"cases": [[{"Id": _CASE_C, "CaseNumber": "1"}], _failing(500, "UNKNOWN_EXCEPTION")]},
    # Another parent fails, so the children wait.
    "other parent fails": {"deals": [[{"Id": _DEAL_A, "Name": "A"}]], "fail": "Product2"},
    # A failure every later request would share stops the sync after the deal was written.
    "sync stops": {"deals": [[{"Id": _DEAL_A, "Name": "A"}]], "cases": [_failing(401, "INVALID_SESSION_ID")]},
    # A child step reads everything but cannot write one of its rows.
    "task row skipped": {"deals": [[{"Id": _DEAL_A, "Name": "A"}]], "skip_task": True},
    # The file backfill's walk reaches an object this org does not have.
    "no EmailMessage in the org": {"deals": [[{"Id": _DEAL_A, "Name": "A"}]], "email_absent": True},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", list(_SHAPES))
async def test_a_parent_s_older_children_stay_owed_until_each_child_step_has_read_them(shape: str) -> None:
    script = _SHAPES[shape]
    world = _World()
    world.deal_pages = list(script.get("deals", []))
    world.case_pages = list(script.get("cases", []))
    world.skip_task = bool(script.get("skip_task"))
    world.fake.email_absent = bool(script.get("email_absent"))
    if "fail" in script:
        _incomplete(world.connector, world.fake, f"failed:{script['fail']}")
    await world.sync()
    written = {_DEAL_A, _CASE_C} & set(world.graph)
    assert written, shape

    # Later syncs read everything and find the parents already stored, so not new.
    world.deal_pages, world.case_pages, world.skip_task = [], [], False
    if "fail" in script:
        world.connector._sync_products = AsyncMock()
    for _ in range(2):
        await world.sync()

    for child in ("Task", "ContentVersion"):
        first_clean = world.clean[child].index(True)
        assert written <= world.asked[child][first_clean], (shape, child, world.asked[child], world.clean[child])
        assert world.asked[child][-1] == set(), (shape, child, world.asked[child])
    assert world.points.get("owed_parent_backfill", {}).get("Task", []) == []
    assert world.points.get("owed_parent_backfill", {}).get("ContentVersion", []) == []


@pytest.mark.asyncio
async def test_the_file_backfill_finishes_when_the_org_has_no_email_message() -> None:
    fake = _Org()
    fake.email_absent = True
    connector = _connector(fake, [])

    pages = [p async for p in connector._get_updated_file("59.0", NOW_MS - 3_600_000, newly_synced_parent_ids={_DEAL_A})]

    assert pages == [] or all(isinstance(p, list) for p in pages)
    assert any(" FROM EmailMessage " in q for q in fake.queries)


@pytest.mark.asyncio
async def test_a_failed_email_message_read_still_fails_the_file_backfill() -> None:
    fake = _Org()
    fake.fail = ("EmailMessage", 503, "SERVER_UNAVAILABLE")
    connector = _connector(fake, [])

    with pytest.raises(Exception) as raised:
        [p async for p in connector._get_updated_file("59.0", NOW_MS - 3_600_000, newly_synced_parent_ids={_DEAL_A})]

    assert "503" in repr(raised.value) or "503" in repr(raised.value.__cause__)


# --- review round 5: a step that skipped a row it read keeps its checkpoint ---

_STEP_POINTS = {
    "Account": ACCOUNTS_SYNC_POINT_KEY, "Contact": CONTACTS_SYNC_POINT_KEY, "Lead": "leads",
    "Product2": PRODUCTS_SYNC_POINT_KEY, "Opportunity": DEALS_SYNC_POINT_KEY, "Case": CASES_SYNC_POINT_KEY,
    "Task": TASKS_SYNC_POINT_KEY,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("step", list(_STEP_POINTS))
async def test_a_step_that_skipped_a_row_keeps_its_checkpoint(step: str) -> None:
    order: list[str] = []
    fake = _FakeSalesforce()
    connector = _connector(fake, order, incremental=True)
    _incomplete(connector, fake, f"skipped:{step}")

    await _run(connector)

    saved = _saved_points(connector)
    assert _STEP_POINTS[step] not in saved
    # Every other step moved on.
    assert {key for name, key in _STEP_POINTS.items() if name != step} <= saved
    assert order[-1] == "permissions"


# --- a step whose query Salesforce cut short (done=false with no nextRecordsUrl) ---


@pytest.mark.asyncio
@pytest.mark.parametrize("step", list(_STEP_POINTS))
async def test_a_step_whose_query_was_cut_keeps_its_checkpoint(step: str) -> None:
    order: list[str] = []
    fake = _FakeSalesforce()
    connector = _connector(fake, order, incremental=True)
    _incomplete(connector, fake, f"cut:{step}")

    await _run(connector)

    saved = _saved_points(connector)
    assert _STEP_POINTS[step] not in saved
    assert {key for name, key in _STEP_POINTS.items() if name != step} <= saved
    assert connector.full_sync_coverage().complete is False
    assert any("gave no way to read them" in n.message for n in _notices(connector))


class _CutCases(_FakeSalesforce):
    """The case query answers its first page, says more follow, and names no URL to them."""

    def _answer(self, q: str) -> SalesforceResponse:
        answer = super()._answer(q)
        if " FROM Case" in q and answer.success:
            return SalesforceResponse(success=True, data={"records": [], "done": False, "totalSize": 400})
        return answer


@pytest.mark.asyncio
async def test_a_case_query_cut_short_by_salesforce_keeps_the_case_checkpoint() -> None:
    order: list[str] = []
    connector = _connector(_CutCases(), order, incremental=True)

    await _run(connector)

    assert CASES_SYNC_POINT_KEY not in _saved_points(connector)
    assert DEALS_SYNC_POINT_KEY in _saved_points(connector)
    assert connector.full_sync_coverage().complete is False
