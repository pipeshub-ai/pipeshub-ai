# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""Without a licence key a company-wide Dropbox or Google Drive connector reads no access through these methods."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.dropbox_individual.connector import (
    DropboxIndividualConnector,
)
from app.connectors.sources.google.drive.individual.connector import (
    GoogleDriveIndividualConnector,
)
from app.ee.permission_sync.dropbox_team import DropboxPermissionsMixin
from app.ee.permission_sync.google_drive_workspace import (
    GoogleDriveWorkspacePermissionsMixin,
)


def _connector(mixin: type, *, gated: bool) -> object:
    """The mixin alone, with every way it reaches the source, a checkpoint or the graph replaced by a mock."""
    connector = type("Connector", (mixin,), {})()
    connector.connector_id = "connector-1"
    connector.logger = MagicMock()
    connector.data_entities_processor = MagicMock()
    connector.data_entities_processor.skips_permission_writes = AsyncMock(return_value=gated)
    connector.data_source = MagicMock()
    connector.admin_data_source = MagicMock()
    connector.dropbox_cursor_sync_point = MagicMock()
    connector._load_limited_pending = AsyncMock(return_value={})
    connector._save_limited_pending = AsyncMock()
    connector._upgrade_drives = set()
    connector._checks_to_list = {}
    connector.drive_data_source = MagicMock()
    connector.drive_delta_sync_point = MagicMock()
    return connector


def _assert_nothing_read(connector: object) -> None:
    connector.data_entities_processor.skips_permission_writes.assert_awaited_with("connector-1")
    assert connector.data_source.method_calls == []
    assert connector.admin_data_source.method_calls == []
    assert connector.dropbox_cursor_sync_point.method_calls == []
    assert connector.drive_data_source.method_calls == []
    assert connector.drive_delta_sync_point.method_calls == []
    connector._load_limited_pending.assert_not_awaited()
    # Only the gate was asked: nothing was written either.
    assert [call[0] for call in connector.data_entities_processor.mock_calls] == ["skips_permission_writes"]


# Every gated method the free connector calls, and what it gets back when the gate holds.
ENTRY_POINTS = [
    (DropboxPermissionsMixin, "_convert_dropbox_permissions_to_permissions", ("id:1",), {"is_file": True, "team_member_id": "dbmid:a"}, []),
    (DropboxPermissionsMixin, "_shared_folder_members", ("sf-1", "dbmid:a"), {}, []),
    (DropboxPermissionsMixin, "_sync_user_groups", (), {}, None),
    (DropboxPermissionsMixin, "_sync_group_changes_with_cursor", (), {}, None),
    (DropboxPermissionsMixin, "_sync_sharing_changes_with_cursor", ("sharing-key", "cursor-1"), {}, None),
    (GoogleDriveWorkspacePermissionsMixin, "_sync_user_groups", (), {}, None),
    (GoogleDriveWorkspacePermissionsMixin, "_clear_cut_out_grants_below_limited_folders", (), {}, None),
    # A new item gets no grants, as one whose list came back empty, and counts as changed like any item read.
    (
        GoogleDriveWorkspacePermissionsMixin, "_read_item_access",
        ("file-1", {"id": "file-1"}, MagicMock(), None, "alice@example.com", None, set()),
        {},
        ([], [], True, False, False),
    ),
    (GoogleDriveWorkspacePermissionsMixin, "_reconcile_drive_restrictions", ({"id": "sd-1"},), {}, None),
    (GoogleDriveWorkspacePermissionsMixin, "_drop_reporters_grant", (MagicMock(), MagicMock(), {}, None), {}, None),
    (GoogleDriveWorkspacePermissionsMixin, "_recheck_parked_holders", (), {}, None),
    (GoogleDriveWorkspacePermissionsMixin, "_check_stored_root_items_once", (), {}, None),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mixin", "name", "args", "kwargs", "expected"), ENTRY_POINTS, ids=[f"{e[0].__name__}.{e[1]}" for e in ENTRY_POINTS],
)
async def test_gated_connector_reads_nothing_from_the_source(
    mixin: type, name: str, args: tuple, kwargs: dict, expected: object,
) -> None:
    connector = _connector(mixin, gated=True)

    assert await getattr(connector, name)(*args, **kwargs) == expected

    _assert_nothing_read(connector)


@pytest.mark.asyncio
async def test_gated_dropbox_file_grants_cover_nobody() -> None:
    connector = _connector(DropboxPermissionsMixin, gated=True)

    grants = await connector._convert_dropbox_permissions_to_permissions("id:1", is_file=True, team_member_id="dbmid:a")

    # The same answer as a file Dropbox says has no members of its own: the record is written and inherits.
    assert grants == [] and grants.covered_emails == set()


@pytest.mark.asyncio
async def test_licensed_dropbox_still_reads_shared_folder_members() -> None:
    connector = _connector(DropboxPermissionsMixin, gated=False)
    connector.data_source.sharing_list_folder_members = AsyncMock(return_value=MagicMock(success=False, error="down"))

    assert await connector._shared_folder_members("sf-1", "dbmid:a") is None

    connector.data_source.sharing_list_folder_members.assert_awaited_once_with(
        shared_folder_id="sf-1", team_member_id="dbmid:a",
    )


@pytest.mark.asyncio
async def test_licensed_drive_still_settles_limited_folders() -> None:
    connector = _connector(GoogleDriveWorkspacePermissionsMixin, gated=False)

    await connector._clear_cut_out_grants_below_limited_folders()

    connector._load_limited_pending.assert_awaited_once()


@pytest.mark.asyncio
async def test_gated_stored_drive_item_counts_as_changed_and_keeps_its_inherit_flag() -> None:
    connector = _connector(GoogleDriveWorkspacePermissionsMixin, gated=True)
    record = SimpleNamespace()

    *_, updated, metadata_changed = await connector._read_item_access(
        "file-1", {"id": "file-1", "inheritedPermissionsDisabled": True}, record, MagicMock(), "a@example.com", None, set(),
    )

    # As for any item whose list was read; the processor keeps its stored grants and edges.
    assert updated is True and metadata_changed is False
    assert vars(record) == {}


@pytest.mark.asyncio
async def test_licensed_drive_still_asks_about_parked_holders() -> None:
    from app.ee.permission_sync.google_drive_workspace import (
        HOLDER_RECHECK_SYNC_POINT_KEY,
    )

    connector = _connector(GoogleDriveWorkspacePermissionsMixin, gated=False)
    connector.drive_delta_sync_point.read_sync_point = AsyncMock(return_value={})

    await connector._recheck_parked_holders()

    connector.drive_delta_sync_point.read_sync_point.assert_awaited_once_with(HOLDER_RECHECK_SYNC_POINT_KEY)


@pytest.mark.asyncio
async def test_a_removal_the_licence_gate_skipped_leaves_the_folder_pending() -> None:
    """A lapse after the entry check: the members' grants were not removed, so the folder is not settled."""
    connector = _connector(GoogleDriveWorkspacePermissionsMixin, gated=True)
    connector._drive_member_email_list = AsyncMock(return_value=["member@example.com"])
    connector._drive_manager_emails = AsyncMock(return_value=[])
    connector._drive_members_unread, connector._drive_sharers_unread = set(), set()
    connector.data_entities_processor.remove_user_grants_from_records = AsyncMock(return_value=0)
    state: dict[str, object] = {"after": None, "stripped": False, "retry": []}

    done = await connector._clear_cut_out_grants_below(
        "drive-1", "folder-1", state, [10], {"folder-1": [MagicMock(external_record_id="child-1", id="rec-1")]},
    )

    assert done is False and state["stripped"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("gated", [True, False])
async def test_the_one_time_drive_relist_waits_for_a_licence(gated: bool) -> None:
    """Its cleanup is skipped while unlicensed, so relisting then would list every drive in full on every run."""
    from app.connectors.sources.google.drive.team.connector import (
        GoogleDriveTeamConnector,
    )

    connector = MagicMock()
    connector._copies_no_source_access = AsyncMock(return_value=gated)
    connector.drive_delta_sync_point.read_sync_point = AsyncMock(return_value={})
    connector._synced_drive_ids = {"drive-1"}
    connector._read_drive_again = AsyncMock()
    connector._upgrade_drives = set()

    await GoogleDriveTeamConnector._list_drives_again_once(connector)

    assert connector._read_drive_again.await_count == (0 if gated else 1)


@pytest.mark.parametrize(
    ("personal", "mixin"),
    [
        (DropboxIndividualConnector, DropboxPermissionsMixin),
        (GoogleDriveIndividualConnector, GoogleDriveWorkspacePermissionsMixin),
    ],
)
def test_personal_connectors_share_no_permission_reading(personal: type, mixin: type) -> None:
    assert mixin not in personal.__mro__
