"""A filter save stamps when the sync scope or the indexing filters changed, and asks for a full sync."""

from collections.abc import Iterator
from unittest.mock import AsyncMock, patch

import pytest

from app.connectors.api.router import update_connector_instance_filters_sync_config
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.registry.code_indexing_flags import indexing_filters_changed
from tests.unit.connectors.api.test_router_config_response_hides_tokens import (
    _CONFIG_PATH,
    _ROUTER,
    _config_service,
    _instance,
    _request,
    _stored_config,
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


async def _save(body: dict) -> dict:
    request = _request(_config_service(), body)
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


def test_indexing_filters_changed_compares_values() -> None:
    row = {"operator": "is", "value": True, "type": "boolean"}
    assert not indexing_filters_changed({"values": {"pdfs": row}}, {"pdfs": dict(row)})
    assert indexing_filters_changed({"values": {"pdfs": row}}, {"values": {"pdfs": {**row, "value": False}}})
    assert not indexing_filters_changed(None, {})


async def _save_over(existing_sync: dict, body_sync: dict) -> dict:
    existing = {**_stored_config(), "filters": {"sync": {"values": existing_sync}}}
    service = _config_service()
    service.get_config = AsyncMock(side_effect=lambda path, **kwargs: existing if path == _CONFIG_PATH else kwargs.get("default", {}))
    request = _request(service, {"filters": {"sync": {"values": body_sync}}})
    with patch(f"{_ROUTER}._canonicalise_code_entries", new_callable=AsyncMock):      # the entries are already canonical; no repository lookup
        await update_connector_instance_filters_sync_config("conn1", request, AsyncMock())
    calls = request.app.state.connector_registry.update_connector_instance.await_args_list
    updates = dict(calls[-1].kwargs["updates"])
    if any(c.kwargs["updates"].get(ConnectorStateKeys.PENDING_FULL_SYNC) for c in calls[:-1]):
        updates[ConnectorStateKeys.PENDING_FULL_SYNC] = True
    return updates


async def test_an_include_only_save_owes_no_full_sync_and_stamps_no_scope_change() -> None:
    """The repository whose entries changed lists itself; a stamp would relax the unseen-record delete ceiling of a later, unrelated full sync."""
    spaces = {"spaces": _row(["S1"])}
    updates = await _save_over(
        {**spaces, "include_paths": _row(["acme/app#1:src/"])}, {**spaces, "include_paths": _row(["acme/app#1:src/", "acme/app#1:docs/"])},
    )
    assert ConnectorStateKeys.PENDING_FULL_SYNC not in updates
    assert ConnectorStateKeys.SCOPE_CHANGED_AT not in updates


async def test_an_include_change_with_an_exclude_change_still_owes_the_full_sync_and_stamps() -> None:
    old = {"include_paths": _row(["acme/app#1:src/"]), "exclude_paths": _row(["a/"])}
    new = {"include_paths": _row(["acme/app#1:src/", "acme/app#1:docs/"]), "exclude_paths": _row(["a/", "b/"])}
    updates = await _save_over(old, new)
    assert updates[ConnectorStateKeys.PENDING_FULL_SYNC] is True
    assert updates[ConnectorStateKeys.SCOPE_CHANGED_AT] == updates["updatedAtTimestamp"]
