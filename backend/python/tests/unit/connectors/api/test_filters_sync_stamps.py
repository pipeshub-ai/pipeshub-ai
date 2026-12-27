"""A filter save stamps when the sync scope or the indexing filters changed, and asks for a full sync."""

from collections.abc import Iterator
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.connectors.api.router import (
    update_connector_instance_config,
    update_connector_instance_filters_sync_config,
)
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


async def _save(body: dict, *, full_config: bool = False, stored_indexing: dict | None = None) -> dict:
    config_service = _config_service()
    if stored_indexing is not None:
        stored = await config_service.get_config(_CONFIG_PATH)
        stored["filters"]["indexing"] = stored_indexing
    request = _request(config_service, body)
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


@pytest.mark.parametrize("full_config", [False, True], ids=["filters-route", "full-config"])
async def test_a_save_that_moves_a_stored_flat_indexing_row_into_values_stamps_it(full_config: bool) -> None:
    # The loaders ignored the flat row; once under ``values`` it applies, so what it leaves out is de-indexed.
    row = {"operator": "is", "value": False, "type": "boolean"}
    updates = await _save(
        {"filters": {"indexing": {"pdfs": dict(row)}}}, full_config=full_config, stored_indexing={"pdfs": dict(row)},
    )
    assert updates[ConnectorStateKeys.PENDING_FULL_SYNC] is True
    assert updates[ConnectorStateKeys.INDEXING_FILTERS_CHANGED_AT] == updates["updatedAtTimestamp"]


@pytest.mark.parametrize("full_config", [False, True], ids=["filters-route", "full-config"])
async def test_an_indexing_change_is_stamped_before_the_save_so_a_failed_final_update_keeps_it(full_config: bool) -> None:
    # A retry compares equal filters and stamps nothing, so the stamp must already be stored when the final update fails.
    request = _request(_config_service(), {"filters": {"indexing": {"values": {"pdfs": _row(False) | {"type": "boolean", "operator": "is"}}}}})
    registry = request.app.state.connector_registry
    registry.update_connector_instance.side_effect = [{"_key": "conn1"}, RuntimeError("store down")]
    with pytest.raises((RuntimeError, HTTPException)):  # the routes answer a store failure as a 500
        if full_config:
            await update_connector_instance_config("conn1", request)
        else:
            await update_connector_instance_filters_sync_config("conn1", request, AsyncMock())
    first = registry.update_connector_instance.await_args_list[0].kwargs["updates"]
    assert first[ConnectorStateKeys.PENDING_FULL_SYNC] is True
    assert isinstance(first[ConnectorStateKeys.INDEXING_FILTERS_CHANGED_AT], int)
    request.app.container.config_service().set_config.assert_awaited_once()


async def test_a_sync_only_change_owes_a_full_sync_without_an_indexing_stamp() -> None:
    request = _request(_config_service(), {"filters": {"sync": {"values": {"spaces": _row(["S1"])}}}})
    await update_connector_instance_filters_sync_config("conn1", request, AsyncMock())
    first = request.app.state.connector_registry.update_connector_instance.await_args_list[0].kwargs["updates"]
    assert first == {ConnectorStateKeys.PENDING_FULL_SYNC: True}


def test_indexing_filters_changed_compares_values() -> None:
    row = {"operator": "is", "value": True, "type": "boolean"}
    # The loaders read only ``values``: a flat row is ignored, so moving one in or out is a change.
    assert indexing_filters_changed({"values": {"pdfs": row}}, {"pdfs": dict(row)})
    assert indexing_filters_changed({"pdfs": row}, {"values": {"pdfs": dict(row)}})
    assert not indexing_filters_changed({"values": {"pdfs": row}}, {"values": {"pdfs": dict(row)}})
    assert not indexing_filters_changed({"pdfs": row}, {})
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
