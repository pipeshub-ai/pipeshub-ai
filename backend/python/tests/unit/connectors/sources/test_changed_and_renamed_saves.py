"""A connector that saves the metadata of a change ahead of its content says, on the metadata save, that the content comes later."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.google.drive.individual.connector import (
    GoogleDriveIndividualConnector,
)
from app.connectors.sources.google.drive.team.connector import GoogleDriveTeamConnector
from app.connectors.sources.microsoft.onedrive.connector import OneDriveConnector
from app.connectors.sources.microsoft.sharepoint_online.connector import (
    SharePointConnector,
)
from app.connectors.sources.web.connector import WebConnector

WITH_GRANTS = [GoogleDriveIndividualConnector, GoogleDriveTeamConnector, OneDriveConnector, SharePointConnector]


@pytest.mark.parametrize("content_changed", [True, False], ids=["edited", "not-edited"])
@pytest.mark.parametrize("connector", [*WITH_GRANTS, WebConnector], ids=lambda connector: connector.__name__)
async def test_the_metadata_save_says_whether_the_content_follows(connector: type, content_changed: bool) -> None:
    processor = AsyncMock()

    async def _now(write, _what: str) -> None:
        await write()

    this = SimpleNamespace(
        data_entities_processor=processor, logger=MagicMock(), connector_id="c", _store_with_retry=_now,
        _note_sharing_stored=AsyncMock(),
    )
    update = SimpleNamespace(
        record=MagicMock(), is_new=False, is_updated=True, is_deleted=False, metadata_changed=True,
        content_changed=content_changed, permissions_changed=connector is not WebConnector, new_permissions=[],
        external_record_id="x",
    )

    await connector._handle_record_updates(this, update)

    # SharePoint saves a new text and its metadata in one step, so nothing is saved ahead of the text.
    in_one_step = connector is SharePointConnector and content_changed
    saves = [name for name, _, _ in processor.method_calls if name.startswith("on_")]
    assert saves == [
        *([] if in_one_step else ["on_record_metadata_update"]),
        *(["on_updated_record_permissions"] if connector is not WebConnector else []),
        *(["on_record_content_update"] if content_changed else []),
    ]
    if in_one_step:
        processor.on_record_content_update.assert_awaited_once_with(update.record)
    else:
        processor.on_record_metadata_update.assert_awaited_once_with(update.record, content_follows=content_changed)
