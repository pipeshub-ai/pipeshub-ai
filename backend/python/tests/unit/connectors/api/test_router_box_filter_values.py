"""The save and enable routes refuse filter values the connector cannot read (``BaseConnector.sync_filter_problems``)."""

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.connectors.api.router import _validate_sync_filter_selections


def _registry() -> AsyncMock:
    registry = AsyncMock()
    registry.get_connector_metadata = AsyncMock(
        return_value={"config": {"filters": {"sync": {"schema": {"fields": [{"name": "folder_ids"}, {"name": "owner_ids"}]}}}}}
    )
    return registry


def _config(**values: list[str]) -> dict:
    return {"filters": {"sync": {"values": {
        key: {"operator": "not_in", "type": "list", "value": items} for key, items in values.items()
    }}}}


@pytest.mark.parametrize("action", ["saving", "enabling this connector"])
async def test_a_box_folder_that_is_not_an_id_or_a_link_is_a_400(action: str) -> None:
    with pytest.raises(HTTPException) as exc_info:
        await _validate_sync_filter_selections(
            _registry(), "Box", _config(folder_ids=["https://app.box.com/folder/101", "Finance"]), action,
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Folders: entry 2 is not a Box folder ID or a folder link (app.box.com/folder/<ID>)."


async def test_a_box_owner_is_never_quoted_in_the_answer() -> None:
    with pytest.raises(HTTPException) as exc_info:
        await _validate_sync_filter_selections(_registry(), "Box", _config(owner_ids=["Ann Smith"]), "saving")

    assert "Ann" not in exc_info.value.detail


async def test_include_by_box_folder_is_accepted_and_its_entries_still_checked() -> None:
    def include(*folders: str) -> dict:
        return {"filters": {"sync": {"values": {"folder_ids": {"operator": "in", "type": "list", "value": list(folders)}}}}}

    await _validate_sync_filter_selections(_registry(), "Box", include("101", "app.box.com/folder/102"), "saving")

    with pytest.raises(HTTPException) as exc_info:
        await _validate_sync_filter_selections(_registry(), "Box", include("101", "Finance"), "saving")

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Folders: entry 2 is not a Box folder ID or a folder link (app.box.com/folder/<ID>)."


async def test_box_ids_links_and_logins_are_accepted() -> None:
    await _validate_sync_filter_selections(_registry(), "Box", _config(
        folder_ids=["101", "app.box.com/folder/102"], owner_ids=["11", "ann@acme.test"],
    ), "saving")


async def test_another_connector_keeps_its_own_values() -> None:
    """Drive's folder IDs are not numbers; only a connector's own check judges its values."""
    await _validate_sync_filter_selections(_registry(), "Drive", _config(folder_ids=["1AbC-dEf_ghi"]), "saving")
    await _validate_sync_filter_selections(_registry(), "No Such Connector", _config(folder_ids=["x"]), "saving")
