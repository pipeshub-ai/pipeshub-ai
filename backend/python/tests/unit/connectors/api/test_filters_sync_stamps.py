"""A filter save stamps when the sync scope or the indexing filters changed, and asks for a full sync."""

from collections.abc import Iterator
from unittest.mock import AsyncMock, patch

import pytest

from app.connectors.api.router import (
    update_connector_instance_config,
    update_connector_instance_filters_sync_config,
)
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.registry.code_indexing_flags import indexing_filters_changed
from tests.unit.connectors.api.test_router_config_response_hides_tokens import (
    _ROUTER,
    _config_service,
    _instance,
    _request,
)


@pytest.fixture(autouse=True)
def _route_checks() -> Iterator[None]:
    with (
        patch(f"{_ROUTER}.resolve_config_service", side_effect=lambda container, org_id: container.config_service()),
        patch(f"{_ROUTER}.get_validated_connector_instance", new_callable=AsyncMock, return_value=_instance()),
        patch(f"{_ROUTER}.check_beta_connector_access", new_callable=AsyncMock),
        patch(f"{_ROUTER}._validate_sync_filter_selections", new_callable=AsyncMock),
        patch(f"{_ROUTER}._validate_sync_custom_fields", new_callable=AsyncMock),
    ):
        yield


async def _save(body: dict, *, full_config: bool = False) -> dict:
    request = _request(_config_service(), body)
    if full_config:
        await update_connector_instance_config("conn1", request)
    else:
        await update_connector_instance_filters_sync_config("conn1", request, AsyncMock())
    calls = request.app.state.connector_registry.update_connector_instance.await_args_list
    updates = dict(calls[-1].kwargs["updates"])
    # The full sync is owed in its own write, made before the filters are saved.
    if any(c.kwargs["updates"].get(ConnectorStateKeys.PENDING_FULL_SYNC) for c in calls[:-1]):
        updates[ConnectorStateKeys.PENDING_FULL_SYNC] = True
    return updates


def _row(value: object) -> dict:
    return {"operator": "in", "value": value, "type": "list"}


async def test_sync_filter_narrowing_stamps_scope_changed_at() -> None:
    updates = await _save({"filters": {"sync": {"values": {"spaces": _row(["S1"])}}}})
    assert updates[ConnectorStateKeys.PENDING_FULL_SYNC] is True
    assert updates[ConnectorStateKeys.SCOPE_CHANGED_AT] == updates["updatedAtTimestamp"]
    assert ConnectorStateKeys.INDEXING_FILTERS_CHANGED_AT not in updates


async def test_indexing_filter_change_stamps_and_requests_full_sync() -> None:
    updates = await _save({"filters": {"indexing": {"values": {"pdfs": {"operator": "is", "value": False, "type": "boolean"}}}}})
    assert updates[ConnectorStateKeys.PENDING_FULL_SYNC] is True
    assert updates[ConnectorStateKeys.INDEXING_FILTERS_CHANGED_AT] == updates["updatedAtTimestamp"]
    assert ConnectorStateKeys.SCOPE_CHANGED_AT not in updates


async def test_an_unchanged_save_stamps_nothing() -> None:
    updates = await _save({"sync": {"selectedStrategy": "SCHEDULED"}})
    assert ConnectorStateKeys.PENDING_FULL_SYNC not in updates
    assert ConnectorStateKeys.SCOPE_CHANGED_AT not in updates
    assert ConnectorStateKeys.INDEXING_FILTERS_CHANGED_AT not in updates


async def test_the_full_config_save_stamps_an_indexing_filter_change_like_the_filters_route() -> None:
    updates = await _save(
        {"filters": {"indexing": {"values": {"pdfs": {"operator": "is", "value": False, "type": "boolean"}}}}}, full_config=True,
    )
    assert updates[ConnectorStateKeys.PENDING_FULL_SYNC] is True
    assert updates[ConnectorStateKeys.INDEXING_FILTERS_CHANGED_AT] == updates["updatedAtTimestamp"]


async def test_the_full_config_save_stamps_nothing_when_the_indexing_filters_are_unchanged() -> None:
    updates = await _save({"filters": {"indexing": {"values": {}}}}, full_config=True)
    assert ConnectorStateKeys.PENDING_FULL_SYNC not in updates
    assert ConnectorStateKeys.INDEXING_FILTERS_CHANGED_AT not in updates
    updates = await _save({"sync": {"selectedStrategy": "SCHEDULED"}}, full_config=True)
    assert ConnectorStateKeys.INDEXING_FILTERS_CHANGED_AT not in updates


def test_indexing_filters_changed_compares_values() -> None:
    row = {"operator": "is", "value": True, "type": "boolean"}
    assert not indexing_filters_changed({"values": {"pdfs": row}}, {"pdfs": dict(row)})
    assert indexing_filters_changed({"values": {"pdfs": row}}, {"values": {"pdfs": {**row, "value": False}}})
    assert not indexing_filters_changed(None, {})
