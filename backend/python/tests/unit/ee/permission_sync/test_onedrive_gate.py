# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""Without a licence key a company-wide OneDrive connector reads no access from OneDrive, SharePoint or Entra ID."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.microsoft.onedrive.connector import (
    DrivePageIncompleteError,
    OneDriveConnector,
    OneDriveUserStatus,
)
from app.ee.permission_sync.onedrive import (
    LicenceGateUnreadable,
    OneDrivePermissionsMixin,
    _FolderWalk,
)


def _connector(*, gated: bool) -> OneDriveConnector:
    """A OneDrive connector whose every way to the source, a checkpoint or the graph is a mock."""
    processor = MagicMock()
    processor.org_id = "org-1"
    processor.skips_permission_writes = AsyncMock(return_value=gated)
    connector = OneDriveConnector(MagicMock(), processor, MagicMock(), MagicMock(), "connector-1", "team", "creator")
    processor.reset_mock()      # the source accounts the constructor takes from the processor read nothing
    connector.source_accounts.ensure_loaded = AsyncMock()      # PipesHub's own store, not the source
    connector.msgraph_client = MagicMock()
    connector.client = MagicMock()
    connector.scope_reader = MagicMock()
    connector.drive_delta_sync_point = MagicMock()
    connector.user_group_sync_point = MagicMock()
    connector._reset_permission_scopes()
    connector._items_without_known_inheritance = {}
    connector._inheriting_from_full_read = {}
    return connector


def _assert_nothing_read(connector: OneDriveConnector) -> None:
    for source in (connector.msgraph_client, connector.client, connector.scope_reader):
        assert source.method_calls == []
    assert connector.drive_delta_sync_point.method_calls == []
    assert connector.user_group_sync_point.method_calls == []
    assert [call[0] for call in connector.data_entities_processor.mock_calls] == ["skips_permission_writes"]
    assert connector._items_without_known_inheritance == {}


def _item() -> MagicMock:
    item = MagicMock()
    item.id = "item-1"
    item.parent_reference.drive_id = "drive-1"
    item.parent_reference.id = "folder-1"
    item.root = None
    return item


# Every gated method the free connector calls, and what it gets back when the gate holds.
ENTRY_POINTS = [
    # Taken as inheriting its folder's access: nothing of its own to read, so no grants.
    ("_inherits_parent_access", (_item(),), True),
    ("_update_folder_children_permissions", ("drive-1", "folder-1"), _FolderWalk()),
    # Still owed: the first licensed run reads them.
    ("_retry_pending_access_reads", (["item-1"], "sync-key"), ["item-1"]),
    ("_reevaluate_item_access", ("drive-1", ["item-1"]), ["item-1"]),
    ("_sync_user_groups", (), None),
    # Free, with its own gate: the drive's permission mode is not settled from a run that read no access.
    ("_settle_permission_mode", ("user-1", "drive-1", {"enumerating": True}, []), None),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "args", "expected"), ENTRY_POINTS, ids=[e[0] for e in ENTRY_POINTS])
async def test_gated_connector_reads_nothing_from_the_source(name: str, args: tuple, expected: object) -> None:
    connector = _connector(gated=True)

    assert await getattr(connector, name)(*args) == expected

    _assert_nothing_read(connector)


def _new_file(connector: OneDriveConnector) -> MagicMock:
    """A new file the delta lists, passing every filter."""
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
    connector.msgraph_client.get_signed_url = AsyncMock(return_value="https://signed")
    connector.msgraph_client.get_file_permission = AsyncMock()
    item = _item()
    item.deleted = item.shared = item.folder = None
    item.name, item.e_tag, item.c_tag, item.size, item.web_url = "plan.pdf", "etag", "ctag", 10, "https://item"
    item.created_date_time = item.last_modified_date_time = datetime.now(timezone.utc)
    item.file.mime_type = "application/pdf"
    item.file.hashes = None
    item.parent_reference.path = "/drive/root:"
    connector._pass_date_filters = MagicMock(return_value=True)
    connector._pass_extension_filter = MagicMock(return_value=True)
    return item


@pytest.mark.asyncio
async def test_gated_item_is_written_with_no_grants_and_no_permission_read() -> None:
    connector = _connector(gated=True)
    item = _new_file(connector)

    update = await connector._process_delta_item(item)

    # The content is still synced; the processor keeps whatever access is stored.
    assert update is not None and update.is_new and update.record.record_name == "plan.pdf"
    assert update.new_permissions == []
    connector.msgraph_client.get_file_permission.assert_not_called()
    assert connector.scope_reader.method_calls == []


@pytest.mark.asyncio
async def test_gated_run_keeps_the_full_read_answers_for_a_licensed_run() -> None:
    connector = _connector(gated=True)
    connector._inheriting_from_full_read = {"drive-1": {"unique-1": "item-1"}}
    connector._drive_scopes["drive-1"] = scope = MagicMock()

    await connector._verify_scanned_inheritance("drive-1")

    assert connector._inheriting_from_full_read == {"drive-1": {"unique-1": "item-1"}}
    assert scope.method_calls == []
    _assert_nothing_read(connector)


@pytest.mark.asyncio
@pytest.mark.parametrize(("hold", "raised"), [(True, DrivePageIncompleteError), (False, LicenceGateUnreadable)])
async def test_an_unreadable_access_limit_does_not_drop_the_item(hold: bool, raised: type) -> None:
    connector = _connector(gated=False)
    item = _new_file(connector)
    connector.data_entities_processor.skips_permission_writes = AsyncMock(side_effect=RuntimeError("limit not set"))

    # Neither returned as nothing (the page would be saved past it) nor swallowed.
    with pytest.raises(raised) as caught:
        await connector._process_delta_item(item, hold_page_on_incomplete_walk=hold)
    if hold:
        assert isinstance(caught.value.__cause__, LicenceGateUnreadable), "what the batch caller fails the run on"


@pytest.mark.asyncio
async def test_an_unreadable_access_limit_in_a_folder_walk_is_not_taken_as_one_unread_child() -> None:
    connector = _connector(gated=False)
    child = _item()
    child.id, child.folder = "child-1", None
    connector.msgraph_client.list_folder_children = AsyncMock(return_value=[child])
    connector._inherits_parent_access = AsyncMock(side_effect=LicenceGateUnreadable("limit not set"))

    with pytest.raises(LicenceGateUnreadable):
        await connector._update_folder_children_permissions("drive-1", "folder-1")


def _page_held_for_the_gate() -> DrivePageIncompleteError:
    """As ``_process_delta_item`` raises it while the page can still be held."""
    try:
        try:
            raise LicenceGateUnreadable("limit not set")
        except LicenceGateUnreadable as e:
            raise DrivePageIncompleteError("access limit unreadable for item item-1") from e
    except DrivePageIncompleteError as held:
        return held


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [LicenceGateUnreadable("limit not set"), _page_held_for_the_gate()],
                         ids=["page not held", "page held"])
async def test_an_unreadable_access_limit_fails_the_run_and_keeps_the_drive(failure: Exception) -> None:
    connector = _connector(gated=False)
    user = MagicMock(email="a@x.test", source_user_id="user-1")
    connector.data_entities_processor.get_all_active_users = AsyncMock(return_value=[user])
    connector._user_has_onedrive = AsyncMock(return_value=OneDriveUserStatus.AVAILABLE)
    connector._notify_onedrive_user_failures = AsyncMock()
    connector._run_sync_with_yield = AsyncMock(side_effect=failure)
    connector._user_drive_ids = {"user-1": "drive-1"}
    connector._keep_stored_drive = AsyncMock()

    with pytest.raises(LicenceGateUnreadable):
        await connector._process_users_in_batches([user])
    connector._keep_stored_drive.assert_awaited_once_with("drive-1")


@pytest.mark.asyncio
async def test_licensed_connector_still_reads_pending_access() -> None:
    connector = _connector(gated=False)
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
    connector.drive_delta_sync_point.update_sync_point = AsyncMock()

    assert await connector._retry_pending_access_reads(["item-1"], "sync-key") == []

    connector.data_entities_processor.get_record_by_external_id.assert_awaited_once_with("connector-1", "item-1")
    connector.drive_delta_sync_point.update_sync_point.assert_awaited_once_with(
        "sync-key", sync_point_data={"pendingAccessReads": []}
    )


def test_the_connector_takes_its_permission_reading_from_ee() -> None:
    assert OneDrivePermissionsMixin in OneDriveConnector.__mro__
