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

from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.salesforce import soql_fields
from app.connectors.sources.salesforce.connector import (
    CASES_SYNC_POINT_KEY,
    DEALS_SYNC_POINT_KEY,
    TASKS_SYNC_POINT_KEY,
    SalesforceConnector,
)
from app.services.notification.types import NotificationType
from app.sources.client.salesforce.salesforce import SalesforceResponse

CASE_FIELDS = (
    "Id", "CaseNumber", "Subject", "Status", "Priority", "Type", "OwnerId", "AccountId", "ContactId",
    "CreatedById", "CreatedDate", "LastModifiedDate", "SystemModstamp", "IsClosed",
)
REFS = {"OwnerId": "Owner", "AccountId": "Account", "ContactId": "Contact", "CreatedById": "CreatedBy"}


def _describe(fields: tuple[str, ...]) -> dict[str, Any]:
    return {"fields": [{"name": f, "relationshipName": REFS.get(f)} for f in fields]}


class _FakeSalesforce:
    """The REST calls a sync makes: every query answers no rows unless ``fail`` says otherwise."""

    def __init__(self, *, case_fields: tuple[str, ...] = CASE_FIELDS,
                 fail: tuple[str, int, str] | None = None) -> None:
        self.case_fields = case_fields
        self.fail = fail  # (object, status, errorCode)
        self.queries: list[str] = []

    def _answer(self, q: str) -> SalesforceResponse:
        self.queries.append(q)
        if " FROM Case" in q:
            missing = [f for f in ("IsClosed",) if f in q and f not in self.case_fields]
            if missing:
                body = [{"errorCode": "INVALID_FIELD",
                         "message": f"\n{q[-60:]}\n^\nERROR at Row:1:Column:2\nNo such column '{missing[0]}' on entity 'Case'"}]
                return SalesforceResponse(success=False, error="HTTP 400", message=json.dumps(body), status_code=400)
        if self.fail and f" FROM {self.fail[0]}" in q:
            obj, status, code = self.fail
            body = [{"errorCode": code, "message": f"query {q} failed"}]
            return SalesforceResponse(success=False, error=f"HTTP {status}", message=json.dumps(body), status_code=status)
        return SalesforceResponse(success=True, data={"records": [], "done": True, "totalSize": 0})

    async def soql_query(self, api_version: str, q: str) -> SalesforceResponse:
        return self._answer(q)

    async def soql_query_all(self, api_version: str, q: str) -> SalesforceResponse:
        return self._answer(q)

    async def sobject_describe(self, api_version: str, sobject: str) -> SalesforceResponse:
        if sobject == "Case":
            return SalesforceResponse(success=True, data=_describe(self.case_fields), status_code=200)
        return SalesforceResponse(success=False, error="HTTP 404", status_code=404)


def _connector(fake: _FakeSalesforce, order: list[str]) -> SalesforceConnector:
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
    connector._deletions = MagicMock(return_value=SimpleNamespace(run=step("deletions")))
    connector._file_links = MagicMock(return_value=SimpleNamespace(run=step("file_links")))
    real_cases = connector._sync_cases

    async def _cases(pages: object) -> object:
        order.append("cases")
        return await real_cases(pages)

    connector._sync_cases = _cases
    connector.records_sync_point = MagicMock()
    connector.records_sync_point.read_sync_point = AsyncMock(return_value={})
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
    assert {DEALS_SYNC_POINT_KEY, TASKS_SYNC_POINT_KEY} <= saved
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


def test_readable_select_keeps_relationships_and_subqueries() -> None:
    soql = (
        "SELECT Id, Owner.Email, CreatedBy.Name, IsClosed, "
        "(SELECT Id, IsClosed FROM Opportunities ORDER BY CloseDate ASC) FROM Case WHERE IsDeleted = false"
    )
    kept, dropped = soql_fields.readable_select(soql, _describe(tuple(f for f in CASE_FIELDS if f != "IsClosed")))
    assert dropped == ["IsClosed"]
    # A subquery is the child object's own fields: kept as written.
    assert kept == (
        "SELECT Id, Owner.Email, CreatedBy.Name, "
        "(SELECT Id, IsClosed FROM Opportunities ORDER BY CloseDate ASC) FROM Case WHERE IsDeleted = false"
    )


def test_readable_select_drops_a_relationship_whose_field_is_hidden() -> None:
    kept, dropped = soql_fields.readable_select(
        "SELECT Id, Contact.Email, ContactId, What.Name FROM Case", _describe(("Id", "CaseNumber", "WhatId")),
    )
    # WhatId is listed without its relationship name: the path through it is kept.
    assert dropped == ["Contact.Email", "ContactId"]
    assert kept == "SELECT Id, What.Name FROM Case"


def test_readable_select_leaves_a_query_it_cannot_read_unchanged() -> None:
    soql = "SELECT COUNT() FROM Case"
    assert soql_fields.readable_select(soql, {"fields": "not a list"}) == (soql, [])
