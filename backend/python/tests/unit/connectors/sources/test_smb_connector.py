# ruff: noqa: ANN201, ANN202
"""SmbConnector tests with a fake data source and processor."""

from __future__ import annotations

import json
import logging
import stat
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import Connectors, OriginTypes, ProgressStatus
from app.connectors.core.base.connector.connector_service import ConnectorInitError
from app.connectors.core.base.error.stream_errors import SOURCE_REFUSAL_HEADER
from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)
from app.connectors.core.registry.connector_builder import ConnectorScope
from app.connectors.core.registry.filters import (
    Filter,
    FilterCollection,
    FilterType,
    MultiselectOperator,
)
from app.connectors.core.registry.folder_scope import FILE_SHARE_PATHS
from app.connectors.sources.network_share.entry import DirectoryEntry, ShareInfo
from app.connectors.sources.network_share.errors import (
    AccessDeniedError,
    NetworkShareAuthError,
    ShareListingError,
    ShareWalkIncompleteError,
)
from app.connectors.sources.network_share.record_mapper import revision_id
from app.connectors.sources.smb.connector import SmbConnector
from app.models.entities import FileRecord, Record, RecordGroupType, RecordType, User
from app.models.permission import EntityType, PermissionType
from app.services.notification.types import NotificationType
from app.sources.client.smb.smb import REPARSE_POINT, SmbClient
from tests.unit.connectors.sources.test_network_share_walker import (
    FakeNetworkShareDataSource,
    InsensitiveShare,
    _folder_filter,
    _share_tree,
)

NOW = datetime(2024, 6, 1, tzinfo=timezone.utc)
SHARE = "departments"


def _entry(
    name: str,
    *,
    is_directory: bool = False,
    size: int = 10,
    file_id: int | None = 11,
    last_write_time: datetime | None = NOW,
) -> DirectoryEntry:
    return DirectoryEntry(
        name=name,
        is_directory=is_directory,
        is_symlink=False,
        size=size,
        created_time=last_write_time,
        last_write_time=last_write_time,
        file_id=file_id,
    )


def _file_record(
    *,
    ext_id: str,
    revision: str,
    record_id: str = "rec-1",
    is_file: bool = True,
    indexing_status: str = ProgressStatus.COMPLETED.value,
) -> FileRecord:
    return FileRecord(
        id=record_id,
        record_name=ext_id.rsplit("/", 1)[-1],
        record_type=RecordType.FILE,
        record_group_type=RecordGroupType.FILE_SHARE.value,
        external_record_group_id=SHARE,
        external_record_id=ext_id,
        external_revision_id=revision,
        version=1,
        origin=OriginTypes.CONNECTOR.value,
        connector_name=Connectors.SMB,
        connector_id="smb-1",
        indexing_status=indexing_status,
        is_file=is_file,
    )


def _stored_record(*, ext_id: str, revision: str, record_id: str = "rec-1") -> Record:
    """The graph stores answer both lookups with a plain Record, never a FileRecord."""
    return Record(
        id=record_id,
        record_name=ext_id.rsplit("/", 1)[-1],
        record_type=RecordType.FILE,
        external_record_id=ext_id,
        external_revision_id=revision,
        version=1,
        origin=OriginTypes.CONNECTOR.value,
        connector_name=Connectors.SMB,
        connector_id="smb-1",
        indexing_status=ProgressStatus.COMPLETED.value,
    )


@pytest.fixture()
def mock_logger():
    return logging.getLogger("test.smb")


@pytest.fixture()
def mock_processor():
    proc = MagicMock()
    proc.org_id = "org-1"
    proc.on_new_app_users = AsyncMock()
    proc.on_new_record_groups = AsyncMock()
    proc.on_new_records = AsyncMock()
    proc.on_records_moved = AsyncMock()
    proc.on_record_deleted = AsyncMock()
    proc.reindex_existing_records = AsyncMock()
    proc.get_all_active_users = AsyncMock(return_value=[])
    proc.get_record_by_external_id = AsyncMock(return_value=None)
    proc.get_record_by_external_revision_id = AsyncMock(return_value=None)
    proc.get_records_by_record_type = AsyncMock(return_value=[])
    proc.ensure_team_app_edge = AsyncMock()
    proc.get_user_by_user_id = AsyncMock(
        return_value=User(
            email="user@test.com",
            source_user_id="src-1",
            org_id="org-1",
            full_name="Test User",
            title="Title",
        )
    )
    return proc


@pytest.fixture()
def mock_data_store_provider():
    provider = MagicMock()
    mock_tx = MagicMock()
    mock_tx.get_record_by_external_id = AsyncMock(return_value=None)
    mock_tx.get_user_by_user_id = AsyncMock(return_value={"email": "user@test.com"})
    mock_tx.__aenter__ = AsyncMock(return_value=mock_tx)
    mock_tx.__aexit__ = AsyncMock(return_value=None)
    provider.transaction.return_value = mock_tx
    return provider


@pytest.fixture()
def mock_config_service():
    svc = AsyncMock()
    svc.get_config = AsyncMock(
        return_value={
            "auth": {
                "server": "fileserver.example.com",
                "username": "alice",
                "password": "secret",
                "share": SHARE,
            }
        }
    )
    return svc


def _connector(mock_logger, mock_processor, mock_data_store_provider, mock_config_service, scope=ConnectorScope.PERSONAL.value):
    connector = SmbConnector(
        logger=mock_logger,
        data_entities_processor=mock_processor,
        data_store_provider=mock_data_store_provider,
        config_service=mock_config_service,
        connector_id="smb-1",
        scope=scope,
        created_by="user-1",
    )
    connector.notify = AsyncMock()
    connector.record_sync_point = MagicMock()
    connector.record_sync_point.update_sync_point = AsyncMock()
    connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
    return connector


@pytest.fixture()
def smb_connector(mock_logger, mock_processor, mock_data_store_provider, mock_config_service):
    return _connector(mock_logger, mock_processor, mock_data_store_provider, mock_config_service)


def _ds(**kwargs) -> FakeNetworkShareDataSource:
    kwargs.setdefault("shares", [ShareInfo(name=SHARE, share_type="disk")])
    return FakeNetworkShareDataSource(**kwargs)


def _empty_filters():
    return (FilterCollection(), FilterCollection())


class _SmbInfo:
    def __init__(self, attributes: int) -> None:
        self.file_attributes = attributes
        self.end_of_file = 8
        self.creation_time = NOW
        self.last_write_time = NOW


class _DirItem:
    def __init__(self, name: str, *, directory: bool, inode: int) -> None:
        self.name = name
        self.smb_info = _SmbInfo(REPARSE_POINT)
        self._directory = directory
        self._inode = inode

    def is_dir(self) -> bool:
        return self._directory

    def is_symlink(self) -> bool:
        return False

    def inode(self) -> int:
        return self._inode


class TestSmbConnectorInit:
    async def test_init_missing_config_notifies(self, smb_connector):
        smb_connector.config_service.get_config = AsyncMock(return_value=None)
        with pytest.raises(ConnectorInitError, match="configuration not found"):
            await smb_connector.init()
        smb_connector.notify.assert_awaited()

    async def test_init_missing_password_notifies(self, smb_connector):
        smb_connector.config_service.get_config = AsyncMock(
            return_value={"auth": {"server": "h", "username": "u"}}
        )
        with pytest.raises(ConnectorInitError, match="password is required"):
            await smb_connector.init()
        smb_connector.notify.assert_awaited()

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    @patch("app.connectors.sources.smb.connector.SmbClient.build_from_services", new_callable=AsyncMock)
    async def test_init_connection_failure_notifies(self, mock_build, mock_filters, smb_connector):
        mock_build.side_effect = NetworkShareAuthError("LOGON_FAILURE")
        mock_filters.return_value = _empty_filters()
        with pytest.raises(ConnectorInitError, match="LOGON_FAILURE"):
            await smb_connector.init()
        smb_connector.notify.assert_awaited()

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    @patch("app.connectors.sources.smb.connector.SmbClient.build_from_services", new_callable=AsyncMock)
    async def test_init_unreachable_server_names_the_connector(self, mock_build, mock_filters, smb_connector):
        mock_build.side_effect = ValueError("Failed to connect to '10.0.0.1:445': timed out")
        mock_filters.return_value = _empty_filters()
        with pytest.raises(ConnectorInitError, match="Could not reach fileserver.example.com on port 445"):
            await smb_connector.init()
        assert smb_connector.notify.await_args.kwargs["title"] == "SMB: Connection failed"

        smb_connector.connector_instance_name = "Finance share"
        with pytest.raises(ConnectorInitError, match="Could not reach fileserver.example.com on port 445"):
            await smb_connector.init()
        assert smb_connector.notify.await_args.kwargs["title"] == "SMB (Finance share): Connection failed"

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    @patch("app.connectors.sources.smb.connector.SmbClient.build_from_services", new_callable=AsyncMock)
    async def test_init_success(self, mock_build, mock_filters, smb_connector):
        mock_build.return_value = MagicMock()
        mock_filters.return_value = _empty_filters()
        assert await smb_connector.init() is True
        assert smb_connector.configured_share == SHARE
        assert smb_connector.creator_email == "user@test.com"


CHECK_AUTH = {"server": "fs01.example", "port": "445", "username": "u", "password": "p", "share": SHARE}


class TestSmbConnectorPorts:
    """Members create personal connectors; only admins create team ones."""

    @patch("app.connectors.sources.smb.connector.SmbClient.build_from_services", new_callable=AsyncMock)
    async def test_a_personal_connector_on_another_port_is_refused_before_connecting(self, mock_build, smb_connector):
        smb_connector.config_service.get_config = AsyncMock(
            return_value={"auth": {"server": "h", "username": "u", "password": "p", "port": "3000", "share": SHARE}}
        )

        with pytest.raises(ConnectorInitError, match="port"):
            await smb_connector.init()

        mock_build.assert_not_awaited()
        assert smb_connector.notify.await_args.kwargs["title"] == "SMB: Port not allowed"

    @pytest.mark.parametrize("port", ["445", "139", "", None])
    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    @patch("app.connectors.sources.smb.connector.SmbClient.build_from_services", new_callable=AsyncMock)
    async def test_a_personal_connector_on_a_standard_port_connects(self, mock_build, mock_filters, port, smb_connector):
        mock_filters.return_value = _empty_filters()
        smb_connector.config_service.get_config = AsyncMock(
            return_value={"auth": {"server": "h", "username": "u", "password": "p", "port": port, "share": SHARE}}
        )

        assert await smb_connector.init() is True

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    @patch("app.connectors.sources.smb.connector.SmbClient.build_from_services", new_callable=AsyncMock)
    async def test_a_team_connector_may_use_any_port(
        self, mock_build, mock_filters, mock_logger, mock_processor, mock_data_store_provider, mock_config_service
    ):
        mock_filters.return_value = _empty_filters()
        subject = _connector(
            mock_logger, mock_processor, mock_data_store_provider, mock_config_service, scope=ConnectorScope.TEAM.value
        )
        subject.config_service.get_config = AsyncMock(
            return_value={"auth": {"server": "h", "username": "u", "password": "p", "port": "2445", "share": SHARE}}
        )

        assert await subject.init() is True


CHECK_AUTH = {"server": "fs01.example", "port": "445", "username": "u", "password": "p", "share": SHARE}


class TestSmbConnectionCheck:
    def test_smb_offers_a_connection_check(self):
        assert SmbConnector.supports_connection_check()

    def test_auth_settings_are_checked_before_a_save(self):
        assert SmbConnector.auth_config_problems({**CHECK_AUTH, "port": "99999"}) == [
            "Port must be a whole number from 1 to 65535."
        ]

    async def test_lists_the_share_and_closes_the_connection(self, mock_logger):
        with patch.object(SmbClient, "list_directory", return_value=[]) as listing, patch.object(
            SmbClient, "close"
        ) as close:
            result = await SmbConnector.check_connection(CHECK_AUTH, mock_logger)

        assert result.success
        listing.assert_called_once_with(SHARE, "")
        close.assert_called_once()

    async def test_a_login_failure_is_reported(self, mock_logger):
        with patch.object(SmbClient, "list_directory", side_effect=NetworkShareAuthError("STATUS_LOGON_FAILURE")), patch.object(
            SmbClient, "close"
        ):
            result = await SmbConnector.check_connection(CHECK_AUTH, mock_logger)

        assert not result.success
        assert "STATUS_LOGON_FAILURE" in result.message

    async def test_a_protocol_error_outside_our_types_is_reported(self, mock_logger):
        # smbprotocol's LogonFailure, raised by register_session for a wrong password, is one.
        class LogonFailure(Exception):
            pass

        with patch.object(SmbClient, "list_directory", side_effect=LogonFailure("STATUS_LOGON_FAILURE")), patch.object(
            SmbClient, "close"
        ):
            result = await SmbConnector.check_connection(CHECK_AUTH, mock_logger)

        assert not result.success
        assert result.message.startswith(f"Could not open share {SHARE}")

    async def test_a_server_that_cannot_be_reached_is_reported(self, mock_logger):
        with patch.object(SmbClient, "list_directory", side_effect=ValueError("Failed to connect: timed out")), patch.object(
            SmbClient, "close"
        ):
            result = await SmbConnector.check_connection(CHECK_AUTH, mock_logger)

        assert not result.success

    async def test_invalid_settings_are_not_tried(self, mock_logger):
        with patch.object(SmbClient, "list_directory") as listing:
            result = await SmbConnector.check_connection({**CHECK_AUTH, "server": ""}, mock_logger)

        assert result.message == "Server is required."
        listing.assert_not_called()

    async def test_only_standard_ports_are_tried(self, mock_logger):
        with patch.object(SmbClient, "list_directory") as listing:
            result = await SmbConnector.check_connection({**CHECK_AUTH, "port": "3000"}, mock_logger)

        assert not result.success
        assert "445 or 139" in result.message
        listing.assert_not_called()


class TestSmbConnectorConnection:
    async def test_test_connection_success(self, smb_connector):
        ds = _ds(tree={(SHARE, ""): [_entry("a.txt")]})
        smb_connector.data_source = ds
        smb_connector.configured_share = SHARE
        assert await smb_connector.test_connection_and_access() is True

    async def test_test_connection_share_listing_failure_notifies(self, smb_connector):
        smb_connector.data_source = _ds(shares=ShareListingError("NetrShareEnum failed"))
        smb_connector.configured_share = None
        assert await smb_connector.test_connection_and_access() is False
        smb_connector.notify.assert_awaited()

    async def test_test_connection_auth_failure_notifies(self, smb_connector):
        ds = _ds(fail_dirs={(SHARE, "")})
        smb_connector.data_source = ds
        smb_connector.configured_share = SHARE
        assert await smb_connector.test_connection_and_access() is False
        smb_connector.notify.assert_awaited()

    async def test_handle_webhook_notification_not_implemented(self, smb_connector):
        with pytest.raises(NotImplementedError):
            smb_connector.handle_webhook_notification({})

    async def test_get_signed_url_is_none(self, smb_connector):
        assert await smb_connector.get_signed_url(_file_record(ext_id=f"{SHARE}/a.txt", revision="r")) is None

    async def test_cleanup_closes_data_source(self, smb_connector):
        ds = FakeNetworkShareDataSource()
        smb_connector.data_source = ds
        smb_connector._thread_pool_lease = None
        await smb_connector.cleanup()
        assert ds.closed is True
        assert smb_connector.data_source is None

    def test_cleanup_clears_smb_client_cache(self):
        from app.sources.client.smb.smb import SmbClient

        client = SmbClient(server="h", username="u", password="p")
        client._connection_cache["session"] = object()
        client._registered = True
        with patch.object(client, "_smbclient") as smbclient:
            smbclient.return_value.reset_connection_cache = MagicMock()
            client.close()
        assert client.connection_cache() == {}
        assert client._registered is False


    def test_every_call_carries_the_credentials_for_a_reconnect(self):
        from app.sources.client.smb.smb import SmbClient

        client = SmbClient(server="h", username="u", password="p", domain="CORP", port=4450)
        client._registered = True
        with patch.object(client, "_smbclient") as smbclient:
            smbclient.return_value.scandir.return_value.__enter__.return_value = []
            client.list_directory(SHARE, "")
        kwargs = smbclient.return_value.scandir.call_args.kwargs
        assert (kwargs["username"], kwargs["password"], kwargs["port"]) == ("CORP\\u", "p", 4450)
        assert kwargs["connection_cache"] is client.connection_cache()


    def test_calls_on_one_connection_do_not_overlap(self):
        import threading
        import time

        from app.sources.client.smb.smb import SmbClient

        client = SmbClient(server="h", username="u", password="p")
        client._registered = True
        inside = 0
        most = 0

        def slow_scandir(*_args, **_kwargs):
            nonlocal inside, most
            inside += 1
            most = max(most, inside)
            time.sleep(0.02)
            inside -= 1
            scan = MagicMock()
            scan.__enter__.return_value = []
            return scan

        handle = MagicMock()
        handle.read.side_effect = lambda _size: slow_scandir() and b""
        with patch.object(client, "_smbclient") as smbclient:
            smbclient.return_value.scandir.side_effect = slow_scandir
            workers = [threading.Thread(target=client.list_directory, args=(SHARE, "")) for _ in range(4)]
            workers += [threading.Thread(target=client.serialized, args=(handle.read, 8192)) for _ in range(4)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()
        assert most == 1

    async def test_file_chunks_are_read_through_the_connection_lock(self):
        from app.sources.external.smb.smb import SmbDataSource

        handle = MagicMock()
        handle.read.side_effect = [b"ab", b""]
        client = MagicMock()
        client.open_file.return_value = handle
        client.serialized.side_effect = lambda fn, *args: fn(*args)
        chunks = [chunk async for chunk in SmbDataSource(client).read_file(SHARE, "a.txt")]
        assert chunks == [b"ab"]
        assert [call.args[0] for call in client.serialized.call_args_list] == [
            handle.read,
            handle.read,
            handle.close,
        ]


class TestSmbConnectorSync:
    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_run_sync_creates_groups_walks_and_prunes(self, mock_filters, smb_connector, mock_processor):
        mock_filters.return_value = _empty_filters()
        ds = FakeNetworkShareDataSource(
            tree={(SHARE, ""): [_entry("a.txt", file_id=5)]},
            shares=[ShareInfo(name=SHARE, share_type="disk")],
        )
        smb_connector.data_source = ds
        smb_connector.configured_share = SHARE
        stale = _file_record(ext_id=f"{SHARE}/gone.txt", revision="old")
        mock_processor.get_records_by_record_type = AsyncMock(return_value=[stale])
        await smb_connector.run_sync()
        mock_processor.on_new_record_groups.assert_awaited()
        mock_processor.on_new_records.assert_awaited()
        mock_processor.on_record_deleted.assert_awaited_with(stale.id)
        written = smb_connector.record_sync_point.update_sync_point.await_args.args[1]
        assert written["last_sync_time"] == int(NOW.timestamp() * 1000)

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_run_sync_removes_nothing_when_the_share_root_fails(self, mock_filters, smb_connector, mock_processor):
        mock_filters.return_value = _empty_filters()
        ds = _ds(fail_dirs={(SHARE, "")})
        smb_connector.data_source = ds
        smb_connector.configured_share = SHARE
        stored = _file_record(ext_id=f"{SHARE}/a.txt", revision="old")
        mock_processor.get_records_by_record_type = AsyncMock(return_value=[stored])
        with pytest.raises(ShareWalkIncompleteError):
            await smb_connector.run_sync()
        mock_processor.on_record_deleted.assert_not_awaited()
        smb_connector.record_sync_point.update_sync_point.assert_not_awaited()
        assert smb_connector.notify.await_args.kwargs["title"] == "SMB: Sync could not read the share"
        assert SHARE in smb_connector.notify.await_args.kwargs["message"]

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_one_unreadable_subfolder_fails_the_run_with_one_notice(self, mock_filters, smb_connector, mock_processor):
        mock_filters.return_value = _empty_filters()
        smb_connector.data_source = _ds(
            tree={(SHARE, ""): [_entry("locked", is_directory=True, file_id=5)]},
            fail_dirs={(SHARE, "locked")},
        )
        smb_connector.configured_share = SHARE
        with pytest.raises(ShareWalkIncompleteError):
            await smb_connector.run_sync()
        mock_processor.on_record_deleted.assert_not_awaited()
        smb_connector.notify.assert_awaited_once()
        assert smb_connector.notify.await_args.kwargs["title"] == "SMB: Some folders could not be read"
        assert not smb_connector.full_sync_coverage().complete

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_a_failed_subfolder_keeps_only_its_own_records(self, mock_filters, smb_connector, mock_processor):
        mock_filters.return_value = _empty_filters()
        smb_connector.data_source = _ds(
            tree={(SHARE, ""): [_entry("flaky", is_directory=True, file_id=5), _entry("kept.txt", file_id=6)]},
            fail_dirs={(SHARE, "flaky")},
        )
        smb_connector.configured_share = SHARE
        inside = _file_record(ext_id=f"{SHARE}/flaky/report.txt", revision="old", record_id="inside")
        # Shares the failed folder's name as a prefix without being inside it.
        sibling = _file_record(ext_id=f"{SHARE}/flaky-old.txt", revision="old", record_id="sibling")
        gone = _file_record(ext_id=f"{SHARE}/gone.txt", revision="old", record_id="gone")
        mock_processor.get_records_by_record_type = AsyncMock(return_value=[inside, sibling, gone])
        with pytest.raises(ShareWalkIncompleteError):
            await smb_connector.run_sync()
        deleted = {call.args[0] for call in mock_processor.on_record_deleted.await_args_list}
        assert deleted == {"sibling", "gone"}

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_what_was_synced_from_a_denied_subfolder_is_removed(self, mock_filters, smb_connector, mock_processor):
        mock_filters.return_value = _empty_filters()
        smb_connector.data_source = _ds(
            tree={(SHARE, ""): [_entry("private", is_directory=True, file_id=5)]},
            denied_dirs={(SHARE, "private")},
        )
        smb_connector.configured_share = SHARE
        folder = _file_record(ext_id=f"{SHARE}/private", revision="old", record_id="folder", is_file=False)
        inside = _file_record(ext_id=f"{SHARE}/private/secret.txt", revision="old", record_id="inside")
        gone = _file_record(ext_id=f"{SHARE}/gone.txt", revision="old", record_id="gone")
        mock_processor.get_records_by_record_type = AsyncMock(return_value=[folder, inside, gone])
        await smb_connector.run_sync()
        deleted = {call.args[0] for call in mock_processor.on_record_deleted.await_args_list}
        assert deleted == {"inside", "gone"}
        smb_connector.notify.assert_not_awaited()
        smb_connector.record_sync_point.update_sync_point.assert_awaited()

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_a_denied_share_root_removes_nothing(self, mock_filters, smb_connector, mock_processor):
        mock_filters.return_value = _empty_filters()
        smb_connector.data_source = _ds(denied_dirs={(SHARE, "")})
        smb_connector.configured_share = SHARE
        stored = _file_record(ext_id=f"{SHARE}/a.txt", revision="old")
        mock_processor.get_records_by_record_type = AsyncMock(return_value=[stored])
        with pytest.raises(ShareWalkIncompleteError):
            await smb_connector.run_sync()
        mock_processor.on_record_deleted.assert_not_awaited()
        assert smb_connector.notify.await_args.kwargs["title"] == "SMB: Sync could not read the share"

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_a_share_walk_that_raises_removes_nothing(self, mock_filters, smb_connector, mock_processor):
        mock_filters.return_value = _empty_filters()
        smb_connector.data_source = _ds(tree={(SHARE, ""): [_entry("a.txt", file_id=5)]})
        smb_connector.configured_share = SHARE
        mock_processor.on_new_records = AsyncMock(side_effect=RuntimeError("graph unavailable"))
        stored = _file_record(ext_id=f"{SHARE}/b.txt", revision="old")
        mock_processor.get_records_by_record_type = AsyncMock(return_value=[stored])
        with pytest.raises(ShareWalkIncompleteError):
            await smb_connector.run_sync()
        mock_processor.on_record_deleted.assert_not_awaited()

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_same_revision_reuses_existing_id(self, mock_filters, smb_connector, mock_processor):
        mock_filters.return_value = _empty_filters()
        item = _entry("a.txt", file_id=9, size=10)
        existing = _stored_record(
            ext_id=f"{SHARE}/a.txt",
            revision=revision_id(SHARE, item, "a.txt"),
        )
        mock_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        ds = _ds(tree={(SHARE, ""): [item]})
        smb_connector.data_source = ds
        smb_connector.configured_share = SHARE
        await smb_connector.run_sync()
        mock_processor.on_records_moved.assert_not_awaited()
        batch = mock_processor.on_new_records.await_args.args[0]
        record, _perms = batch[0]
        assert record.id == existing.id
        assert record.external_revision_id == existing.external_revision_id
        assert record.version == existing.version

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_changed_revision_is_upsert_not_move(self, mock_filters, smb_connector, mock_processor):
        mock_filters.return_value = _empty_filters()
        item = _entry("a.txt", file_id=9, size=99)
        existing = _stored_record(ext_id=f"{SHARE}/a.txt", revision="stale-rev")
        mock_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        ds = _ds(tree={(SHARE, ""): [item]})
        smb_connector.data_source = ds
        smb_connector.configured_share = SHARE
        await smb_connector.run_sync()
        mock_processor.on_records_moved.assert_not_awaited()
        batch = mock_processor.on_new_records.await_args.args[0]
        record, _perms = batch[0]
        assert record.external_record_id == f"{SHARE}/a.txt"
        assert record.external_revision_id != existing.external_revision_id
        assert record.version == existing.version + 1

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_nonzero_file_id_at_new_path_calls_on_records_moved(self, mock_filters, smb_connector, mock_processor):
        mock_filters.return_value = _empty_filters()
        item = _entry("renamed.txt", file_id=44, size=10)
        rev = revision_id(SHARE, item, "renamed.txt")
        old = _stored_record(ext_id=f"{SHARE}/old.txt", revision=rev, record_id="keep-me")
        mock_processor.get_record_by_external_revision_id = AsyncMock(return_value=old)
        ds = _ds(tree={(SHARE, ""): [item]})
        smb_connector.data_source = ds
        smb_connector.configured_share = SHARE
        await smb_connector.run_sync()
        mock_processor.on_records_moved.assert_awaited()
        moved = mock_processor.on_records_moved.await_args.args[0]
        old_id, record, _perms = moved[0]
        assert old_id == f"{SHARE}/old.txt"
        assert record.external_record_id == f"{SHARE}/renamed.txt"
        assert record.id == "keep-me"
        assert record.version == old.version
        mock_processor.on_new_records.assert_not_awaited()

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_rename_with_same_named_files_elsewhere_moves_only_the_renamed_one(
        self, mock_filters, smb_connector, mock_processor
    ):
        mock_filters.return_value = _empty_filters()
        renamed = _entry("renamed-set.json", file_id=44, size=387)
        sibling = _entry("set.json", file_id=45, size=384)
        folders = [_entry(name, is_directory=True, file_id=fid) for name, fid in (("1", 2), ("2", 3))]
        rev = revision_id(SHARE, renamed, "1/renamed-set.json")
        old = _stored_record(ext_id=f"{SHARE}/1/set.json", revision=rev, record_id="keep-me")
        kept = _stored_record(
            ext_id=f"{SHARE}/2/set.json",
            revision=revision_id(SHARE, sibling, "2/set.json"),
            record_id="sibling",
        )
        stored = {old.external_record_id: old, kept.external_record_id: kept}
        mock_processor.get_record_by_external_id = AsyncMock(
            side_effect=lambda _connector_id, ext_id: stored.get(ext_id)
        )
        mock_processor.get_record_by_external_revision_id = AsyncMock(
            side_effect=lambda _connector_id, r: old if r == rev else None
        )
        smb_connector.data_source = _ds(
            tree={
                (SHARE, ""): folders,
                (SHARE, "1"): [renamed],
                (SHARE, "2"): [sibling],
            }
        )
        smb_connector.configured_share = SHARE
        await smb_connector.run_sync()
        old_id, record, _perms = mock_processor.on_records_moved.await_args.args[0][0]
        assert (old_id, record.id) == (f"{SHARE}/1/set.json", "keep-me")
        upserted = {
            r.external_record_id: r.id
            for call in mock_processor.on_new_records.await_args_list
            for r, _perms in call.args[0]
        }
        assert f"{SHARE}/1/renamed-set.json" not in upserted
        assert upserted[f"{SHARE}/2/set.json"] == "sibling"

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_personal_scope_owner_permission(
        self, mock_filters, smb_connector, mock_processor, mock_data_store_provider
    ):
        mock_filters.return_value = _empty_filters()
        smb_connector.creator_email = "user@test.com"
        ds = _ds(tree={(SHARE, ""): [_entry("a.txt")]})
        smb_connector.data_source = ds
        smb_connector.configured_share = SHARE
        await smb_connector.run_sync()
        # A cached creator email is not looked up again.
        mock_data_store_provider.transaction.return_value.get_user_by_user_id.assert_not_awaited()
        mock_processor.on_new_app_users.assert_awaited()
        mock_processor.ensure_team_app_edge.assert_not_awaited()
        batch = mock_processor.on_new_records.await_args.args[0]
        record, perms = batch[0]
        assert perms == [] and record.inherit_permissions is True and record.rewrite_permissions is True
        _group, group_perms = mock_processor.on_new_record_groups.await_args.args[0][0]
        assert [(p.type, p.entity_type, p.email) for p in group_perms] == [
            (PermissionType.OWNER, EntityType.USER, "user@test.com")
        ]

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_team_scope_ensure_team_app_edge(
        self, mock_filters, mock_logger, mock_processor, mock_data_store_provider, mock_config_service
    ):
        mock_filters.return_value = _empty_filters()
        connector = _connector(
            mock_logger, mock_processor, mock_data_store_provider, mock_config_service, scope=ConnectorScope.TEAM.value
        )
        ds = _ds(tree={(SHARE, ""): [_entry("a.txt")]})
        connector.data_source = ds
        connector.configured_share = SHARE
        await connector.run_sync()
        mock_processor.ensure_team_app_edge.assert_awaited_with("smb-1")
        mock_processor.on_new_app_users.assert_not_awaited()
        batch = mock_processor.on_new_records.await_args.args[0]
        record, perms = batch[0]
        assert perms == [] and record.inherit_permissions is True
        _group, group_perms = mock_processor.on_new_record_groups.await_args.args[0][0]
        assert [(p.type, p.entity_type, p.external_id) for p in group_perms] == [
            (PermissionType.READ, EntityType.ORG, "org-1")
        ]

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_a_failed_creator_lookup_keeps_the_stored_share_grants(
        self, mock_filters, smb_connector, mock_processor, mock_data_store_provider
    ):
        mock_filters.return_value = _empty_filters()
        tx = mock_data_store_provider.transaction.return_value
        tx.get_user_by_user_id = AsyncMock(side_effect=RuntimeError("store down"))
        smb_connector.data_source = _ds(tree={(SHARE, ""): [_entry("a.txt")]})
        smb_connector.configured_share = SHARE
        await smb_connector.run_sync()
        tx.get_user_by_user_id.assert_awaited_once_with("user-1", raise_on_error=True, org_id="org-1")
        _group, group_perms = mock_processor.on_new_record_groups.await_args.args[0][0]
        assert group_perms is None
        assert smb_connector.creator_email is None
        mock_processor.on_new_records.assert_awaited()

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_a_creator_lookup_that_failed_at_init_is_retried_at_sync(
        self, mock_filters, smb_connector, mock_processor, mock_data_store_provider
    ):
        mock_filters.return_value = _empty_filters()
        tx = mock_data_store_provider.transaction.return_value
        smb_connector.data_source = _ds(tree={(SHARE, ""): [_entry("a.txt")]})
        smb_connector.configured_share = SHARE
        assert smb_connector.creator_email is None
        await smb_connector.run_sync()
        tx.get_user_by_user_id.assert_awaited_once_with("user-1", raise_on_error=True, org_id="org-1")
        _group, group_perms = mock_processor.on_new_record_groups.await_args.args[0][0]
        assert [(p.type, p.entity_type, p.email) for p in group_perms] == [
            (PermissionType.OWNER, EntityType.USER, "user@test.com")
        ]

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_only_the_configured_share_is_synced(
        self, mock_filters, smb_connector, mock_processor
    ):
        mock_filters.return_value = _empty_filters()
        finance = "Finance"
        ds = FakeNetworkShareDataSource(
            tree={(finance, ""): [_entry("a.txt", file_id=5)]},
            shares=[
                ShareInfo(name="C$", share_type="disk"),
                ShareInfo(name="IPC$", share_type="ipc"),
                ShareInfo(name=finance, share_type="disk"),
            ],
        )
        smb_connector.data_source = ds
        smb_connector.configured_share = finance
        await smb_connector.run_sync()
        assert {share for share, _path in ds.list_calls} == {finance}
        upserted = [
            record.external_record_id
            for call in mock_processor.on_new_records.await_args_list
            for record, _perms in call.args[0]
        ]
        assert f"{finance}/a.txt" in upserted

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_a_saved_shares_filter_from_an_older_version_is_ignored(
        self, mock_filters, smb_connector, mock_processor
    ):
        mock_filters.return_value = (
            FilterCollection(
                filters=[
                    Filter(
                        key="shares",
                        value=["Archive"],
                        type=FilterType.MULTISELECT,
                        operator=MultiselectOperator.IN,
                    )
                ]
            ),
            FilterCollection(),
        )
        ds = FakeNetworkShareDataSource(
            tree={
                ("Finance", ""): [_entry("a.txt", file_id=3)],
                ("Archive", ""): [_entry("old.txt", file_id=4)],
            }
        )
        smb_connector.data_source = ds
        smb_connector.configured_share = "Finance"
        await smb_connector.run_sync()
        assert {share for share, _path in ds.list_calls} == {"Finance"}

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_no_configured_share_syncs_nothing(self, mock_filters, smb_connector, mock_processor):
        mock_filters.return_value = _empty_filters()
        ds = _ds(tree={(SHARE, ""): [_entry("a.txt", file_id=5)]})
        smb_connector.data_source = ds
        smb_connector.configured_share = None
        await smb_connector.run_sync()
        assert ds.list_calls == []
        mock_processor.on_new_record_groups.assert_not_awaited()

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_reparse_file_is_upserted_and_directory_reparse_is_not_walked(
        self, mock_filters, smb_connector, mock_processor
    ):
        mock_filters.return_value = _empty_filters()
        client = SmbClient(server="files", username="u", password="p")
        deduped = client._from_dir_entry(_DirItem("deduped.bin", directory=False, inode=41))
        junction = client._from_dir_entry(_DirItem("junction", directory=True, inode=40))
        assert deduped.is_symlink is False
        assert deduped.is_reparse is True
        ds = FakeNetworkShareDataSource(
            tree={
                (SHARE, ""): [deduped, junction],
                (SHARE, "junction"): [_entry("secret.txt", file_id=10)],
            }
        )
        smb_connector.data_source = ds
        smb_connector.configured_share = SHARE
        kept = _file_record(ext_id=f"{SHARE}/deduped.bin", revision="old", record_id="keep")
        mock_processor.get_records_by_record_type = AsyncMock(return_value=[kept])
        await smb_connector.run_sync()
        upserted = [
            record.external_record_id
            for call in mock_processor.on_new_records.await_args_list
            for record, _perms in call.args[0]
        ]
        assert f"{SHARE}/deduped.bin" in upserted
        assert (SHARE, "junction") not in ds.list_calls
        deleted = [call.args[0] for call in mock_processor.on_record_deleted.await_args_list]
        assert kept.id not in deleted

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_incremental_sync_lists_directories_older_than_the_checkpoint(
        self, mock_filters, smb_connector, mock_processor
    ):
        mock_filters.return_value = _empty_filters()
        checkpoint = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
        smb_connector.record_sync_point.read_sync_point = AsyncMock(
            return_value={"last_sync_time": checkpoint}
        )
        old = datetime(2020, 1, 1, tzinfo=timezone.utc)
        newer = datetime(2024, 1, 1, tzinfo=timezone.utc)
        folder = _entry("docs", is_directory=True, file_id=2, last_write_time=old)
        created = _entry("new.txt", file_id=8, last_write_time=newer)
        renamed = _entry("renamed.txt", file_id=44, size=10, last_write_time=old)
        ds = FakeNetworkShareDataSource(
            tree={
                (SHARE, ""): [folder, renamed],
                (SHARE, "docs"): [created],
            },
            shares=[ShareInfo(name=SHARE, share_type="disk")],
        )
        smb_connector.data_source = ds
        smb_connector.configured_share = SHARE
        moved = _stored_record(
            ext_id=f"{SHARE}/old.txt",
            revision=revision_id(SHARE, renamed, "renamed.txt"),
            record_id="keep-me",
        )
        stale = _file_record(ext_id=f"{SHARE}/gone.txt", revision="old", record_id="gone")
        mock_processor.get_record_by_external_revision_id = AsyncMock(
            side_effect=lambda _connector_id, rev: moved if rev == moved.external_revision_id else None
        )
        mock_processor.get_records_by_record_type = AsyncMock(return_value=[stale])
        await smb_connector.run_incremental_sync()
        assert (SHARE, "docs") in ds.list_calls
        upserted = [
            record.external_record_id
            for call in mock_processor.on_new_records.await_args_list
            for record, _perms in call.args[0]
        ]
        assert f"{SHARE}/docs/new.txt" in upserted
        old_id, record, _perms = mock_processor.on_records_moved.await_args.args[0][0]
        assert old_id == f"{SHARE}/old.txt"
        assert record.external_record_id == f"{SHARE}/renamed.txt"
        mock_processor.on_record_deleted.assert_awaited_with(stale.id)
        key, payload = smb_connector.record_sync_point.update_sync_point.await_args.args
        assert key == generate_record_sync_point_key(RecordType.FILE.value, "share", SHARE)
        assert payload["last_sync_time"] == checkpoint


class TestSmbConnectorStreamAndFilters:
    async def test_sharing_violation_raises_stream_error_not_raw_oserror(self, smb_connector):
        ds = FakeNetworkShareDataSource(stats={(SHARE, "locked.docx"): _entry("locked.docx", file_id=5)})
        ds.read_file = MagicMock(side_effect=OSError("STATUS_SHARING_VIOLATION"))
        smb_connector.data_source = ds
        record = _file_record(ext_id=f"{SHARE}/locked.docx", revision="r")
        with pytest.raises(HTTPException) as exc:
            await smb_connector.stream_record(record)
        assert not isinstance(exc.value, OSError)
        assert exc.value.status_code == 500

    async def test_file_deleted_at_the_source_is_a_404_naming_the_connector(self, smb_connector):
        ds = FakeNetworkShareDataSource(stats={(SHARE, "gone.txt"): None})
        ds.read_file = MagicMock()
        smb_connector.data_source = ds
        record = _file_record(ext_id=f"{SHARE}/gone.txt", revision="r")
        with pytest.raises(HTTPException) as exc:
            await smb_connector.stream_record(record)
        assert exc.value.status_code == 404
        assert "no longer exists" in exc.value.detail
        ds.read_file.assert_not_called()

    @pytest.mark.parametrize(
        ("failure", "status"),
        [
            # stat needs less than read, so a file the account may not read passes it.
            (AccessDeniedError(SHARE, "no-access/secret.txt", "STATUS_ACCESS_DENIED"), 403),
            (FileNotFoundError("no-access/secret.txt"), 404),
            (NetworkShareAuthError("files.example refused the user name or password."), 409),
        ],
    )
    async def test_a_file_that_fails_to_open_answers_with_its_own_status(
        self, smb_connector, failure, status, caplog
    ):
        path = "no-access/secret.txt"
        smb_connector.data_source = FakeNetworkShareDataSource(
            stats={(SHARE, path): _entry("secret.txt", file_id=7)},
            files={(SHARE, path): failure},
        )
        record = _file_record(ext_id=f"{SHARE}/{path}", revision="r")
        with caplog.at_level(logging.WARNING), pytest.raises(HTTPException) as exc:
            await smb_connector.stream_record(record)
        assert exc.value.status_code == status
        if status == 403:
            # The indexer stores a refusal as the reason and does not retry it.
            assert exc.value.headers.get(SOURCE_REFUSAL_HEADER) == "1"
        # The server's reason is logged once, as an expected refusal: no traceback.
        logged = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert [(r.levelno, r.exc_info) for r in logged] == [(logging.WARNING, None)]
        assert str(failure) in logged[0].getMessage()

    @pytest.mark.parametrize(
        ("ntstatus", "status"),
        [(0xC0000022, 403), (0xC0000034, 404), (0xC000006D, 409)],
    )
    async def test_the_servers_status_on_open_is_answered_and_logged(
        self, smb_connector, ntstatus, status, caplog
    ):
        from smbprotocol.exceptions import SMBOSError

        from app.sources.external.smb.smb import SmbDataSource

        fake = MagicMock()
        fake.stat.return_value = MagicMock(
            st_mode=stat.S_IFREG | 0o644, st_size=5, st_ctime=0.0, st_mtime=0.0, st_ino=7, st_file_attributes=0
        )
        fake.open_file.side_effect = SMBOSError(ntstatus, r"\\10.0.0.5\share\no-access\secret.txt")
        client = SmbClient(server="10.0.0.5", username="u", password="p", share=SHARE)
        smb_connector.data_source = SmbDataSource(client)
        record = _file_record(ext_id=f"{SHARE}/no-access/secret.txt", revision="r")
        with (
            patch.object(client, "_smbclient", return_value=fake),
            caplog.at_level(logging.WARNING),
            pytest.raises(HTTPException) as exc,
        ):
            await smb_connector.stream_record(record)
        assert exc.value.status_code == status
        assert f"0x{ntstatus:08x}" in caplog.records[-1].getMessage()

    async def test_any_other_open_failure_is_a_logged_500(self, smb_connector, caplog):
        smb_connector.data_source = FakeNetworkShareDataSource(
            stats={(SHARE, "locked.docx"): _entry("locked.docx", file_id=9)},
            files={(SHARE, "locked.docx"): OSError("STATUS_SHARING_VIOLATION")},
        )
        with caplog.at_level(logging.ERROR), pytest.raises(HTTPException) as exc:
            await smb_connector.stream_record(_file_record(ext_id=f"{SHARE}/locked.docx", revision="r"))
        assert exc.value.status_code == 500
        assert [r.exc_info[0] for r in caplog.records if r.levelno == logging.ERROR] == [OSError]

    async def test_a_readable_file_streams_its_content(self, smb_connector):
        smb_connector.data_source = FakeNetworkShareDataSource(
            stats={(SHARE, "a.txt"): _entry("a.txt", file_id=8)},
            files={(SHARE, "a.txt"): b"hello"},
        )
        response = await smb_connector.stream_record(_file_record(ext_id=f"{SHARE}/a.txt", revision="r"))
        assert [chunk async for chunk in response.body_iterator] == [b"hello"]

    async def test_directory_is_not_downloadable(self, smb_connector):
        smb_connector.data_source = FakeNetworkShareDataSource()
        record = _file_record(ext_id=f"{SHARE}/folder", revision="r", is_file=False)
        with pytest.raises(HTTPException) as exc:
            await smb_connector.stream_record(record)
        assert exc.value.status_code == 400

    async def test_there_are_no_dynamic_filter_options(self, smb_connector):
        smb_connector.data_source = FakeNetworkShareDataSource()
        for key in ("shares", "folder_paths"):
            with pytest.raises(ValueError):
                await smb_connector.get_filter_options(key)

    def test_the_share_is_an_auth_field_and_not_a_sync_filter(self):
        metadata = SmbConnector._connector_metadata
        sync_filters = [f["name"] for f in metadata["config"]["filters"]["sync"]["schema"]["fields"]]
        auth_fields = [f["name"] for f in metadata["config"]["auth"]["schemas"]["BASIC_AUTH"]["fields"]]
        assert "shares" not in sync_filters
        assert "share" in auth_fields

    def test_stat_reparse_file_is_not_a_symlink(self):
        client = SmbClient(server="files", username="u", password="p")
        listed = client._from_dir_entry(_DirItem("deduped.bin", directory=False, inode=41))
        assert listed.is_symlink is False
        assert listed.is_reparse is True
        assert listed.is_directory is False
        result = MagicMock()
        result.st_mode = stat.S_IFREG
        result.st_file_attributes = REPARSE_POINT
        result.st_size = 8
        result.st_ctime = None
        result.st_mtime = None
        result.st_ino = 41
        with (
            patch.object(client, "register"),
            patch.object(client, "_smbclient") as smbclient,
        ):
            smbclient.return_value.stat.return_value = result
            followed = client.stat("Finance", "deduped.bin")
            opened = client.stat("Finance", "junction", follow=False)
        assert followed is not None
        assert followed.is_symlink is False
        assert followed.is_reparse is True
        assert followed.is_directory is False
        assert smbclient.return_value.stat.call_args_list[0].kwargs["follow_symlinks"] is True
        assert smbclient.return_value.stat.call_args_list[1].kwargs["follow_symlinks"] is False
        assert opened is not None
        assert opened.is_reparse is True

    def test_stat_time_equals_the_listing_time_of_the_same_file(self):
        # FILETIME 2026-10-05T20:32:12.6567569Z. The listing truncates to .656756;
        # float seconds round to .656757.
        nanos = 1791232332656756900
        listed = datetime(2026, 10, 5, 20, 32, 12, 656756, tzinfo=timezone.utc)
        assert datetime.fromtimestamp(nanos / 1_000_000_000, tz=timezone.utc) != listed
        result = MagicMock()
        result.st_mode = stat.S_IFREG
        result.st_file_attributes = 0
        result.st_size = 43
        result.st_ino = 7
        result.st_mtime = nanos / 1_000_000_000
        result.st_mtime_ns = nanos
        result.st_ctime = nanos / 1_000_000_000
        result.st_ctime_ns = nanos
        client = SmbClient(server="files", username="u", password="p")
        with patch.object(client, "register"), patch.object(client, "_smbclient") as smbclient:
            smbclient.return_value.stat.return_value = result
            entry = client.stat("Finance", "budget.csv")
        assert entry.last_write_time == listed
        assert entry.created_time == listed

    async def test_reindex_changed_vs_unchanged(self, smb_connector, mock_processor):
        item = _entry("a.txt", file_id=3, size=10)
        unchanged_rev = revision_id(SHARE, item, "a.txt")
        unchanged = _file_record(ext_id=f"{SHARE}/a.txt", revision=unchanged_rev, record_id="same")
        changed = _file_record(ext_id=f"{SHARE}/b.txt", revision="old", record_id="upd")
        ds = FakeNetworkShareDataSource(
            stats={
                (SHARE, "a.txt"): item,
                (SHARE, "b.txt"): _entry("b.txt", file_id=4, size=50),
            }
        )
        smb_connector.data_source = ds
        smb_connector.indexing_filters = FilterCollection()
        await smb_connector.reindex_records([unchanged, changed])
        mock_processor.reindex_existing_records.assert_awaited()
        assert mock_processor.reindex_existing_records.await_args.args[0][0].id == "same"
        mock_processor.on_new_records.assert_awaited()
        updated = mock_processor.on_new_records.await_args.args[0][0][0]
        assert updated.id == "upd"
        assert updated.external_revision_id != "old"

    async def test_create_connector(self, mock_logger, mock_data_store_provider, mock_config_service, mock_processor):
        created = await SmbConnector.create_connector(
            mock_logger,
            mock_data_store_provider,
            mock_config_service,
            "smb-1",
            mock_processor,
            org_id="org-1",
            scope=ConnectorScope.TEAM.value,
            created_by="user-1",
        )
        assert isinstance(created, SmbConnector)
        assert created.scope == ConnectorScope.TEAM.value
        # The factory's processor, not a second one with its own Redis connection.
        assert created.data_entities_processor is mock_processor


class TestSmbConnectorEditionSeams:
    """An edition replaces the processor and the data source by subclassing.
    These are the defaults it replaces; removing either breaks that edition."""

    def test_default_processor_is_the_network_share_one(self):
        from app.connectors.sources.network_share.entities_processor import (
            NetworkShareEntitiesProcessor,
        )

        assert SmbConnector.processor_cls is NetworkShareEntitiesProcessor

    async def test_create_connector_keeps_the_factory_processor(
        self, mock_logger, mock_data_store_provider, mock_config_service, mock_processor
    ):
        """The factory builds processor_cls; a second one here would leak its connection."""
        processor_cls = MagicMock()

        class Edition(SmbConnector):
            pass

        Edition.processor_cls = processor_cls
        created = await Edition.create_connector(
            mock_logger, mock_data_store_provider, mock_config_service, "smb-1", mock_processor,
            org_id="org-1",
        )

        processor_cls.assert_not_called()
        assert created.data_entities_processor is mock_processor

    @patch("app.connectors.sources.smb.connector.SmbClient.build_from_services", new_callable=AsyncMock)
    async def test_default_data_source_wraps_the_smb_client(self, mock_build, smb_connector):
        from app.sources.external.smb.smb import SmbDataSource

        mock_build.return_value = MagicMock()

        source = await smb_connector._build_data_source()

        assert isinstance(source, SmbDataSource)
        assert source._client is mock_build.return_value

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_init_uses_the_data_source_the_hook_returns(self, mock_filters, smb_connector):
        mock_filters.return_value = _empty_filters()
        replacement = MagicMock()
        smb_connector._build_data_source = AsyncMock(return_value=replacement)

        assert await smb_connector.init() is True
        assert smb_connector.data_source is replacement


def _extension_filters(operator: MultiselectOperator, values: list[str]):
    return (
        FilterCollection(
            filters=[
                Filter(
                    key="file_extensions",
                    value=values,
                    type=FilterType.MULTISELECT,
                    operator=operator,
                )
            ]
        ),
        FilterCollection(),
    )


def _synced_names(mock_processor) -> list[str]:
    return sorted(
        record.record_name
        for call in mock_processor.on_new_records.await_args_list
        for record, _perms in call.args[0]
        if record.is_file
    )


class TestSmbExtensionFilter:
    def test_the_schema_offers_archive_and_database_types(self):
        fields = SmbConnector._connector_metadata["config"]["filters"]["sync"]["schema"]["fields"]
        field = next(f for f in fields if f["name"] == "file_extensions")
        ids = [o.id for o in field["options"]]
        assert "zip" in ids
        assert "db" in ids
        assert "pdf" in ids
        assert len(ids) == len(set(ids))
        # What the options API sends: plain JSON with an id and a label per option.
        wire = json.loads(json.dumps([o.to_dict() for o in field["options"]]))
        assert all(isinstance(o["id"], str) and isinstance(o["label"], str) for o in wire)

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_not_in_skips_the_excluded_types_and_keeps_the_rest(self, mock_filters, smb_connector, mock_processor):
        mock_filters.return_value = _extension_filters(MultiselectOperator.NOT_IN, ["zip", "db"])
        smb_connector.data_source = _ds(
            tree={
                (SHARE, ""): [
                    _entry("a.zip", file_id=1),
                    _entry("b.db", file_id=2),
                    _entry("c.pdf", file_id=3),
                ]
            }
        )
        smb_connector.configured_share = SHARE
        await smb_connector.run_sync()
        assert _synced_names(mock_processor) == ["c.pdf"]

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_in_still_keeps_only_the_listed_types(self, mock_filters, smb_connector, mock_processor):
        mock_filters.return_value = _extension_filters(MultiselectOperator.IN, ["pdf"])
        smb_connector.data_source = _ds(
            tree={
                (SHARE, ""): [
                    _entry("a.zip", file_id=1),
                    _entry("c.pdf", file_id=3),
                    _entry("d.txt", file_id=4),
                ]
            }
        )
        smb_connector.configured_share = SHARE
        await smb_connector.run_sync()
        assert _synced_names(mock_processor) == ["c.pdf"]


class TestSmbSyncOutcome:
    """A sync that did not read everything must not report success, and must not let a full sync unlink."""

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_a_refused_sign_in_notifies_an_auth_error_and_fails_the_run(
        self, mock_filters, smb_connector, mock_processor
    ):
        mock_filters.return_value = _empty_filters()
        smb_connector.data_source = _ds(
            tree={(SHARE, ""): [_entry("hr", is_directory=True, file_id=5)]},
            refused_dirs={(SHARE, "hr")},
        )
        smb_connector.configured_share = SHARE
        mock_processor.get_records_by_record_type = AsyncMock(
            return_value=[_file_record(ext_id=f"{SHARE}/hr/a.txt", revision="r")]
        )
        with pytest.raises(NetworkShareAuthError):
            await smb_connector.run_sync()
        mock_processor.on_record_deleted.assert_not_awaited()
        smb_connector.notify.assert_awaited_once()
        kwargs = smb_connector.notify.await_args.kwargs
        assert kwargs["type"] == NotificationType.CONNECTOR_AUTH_ERROR
        assert kwargs["title"] == "SMB: Sign-in refused"
        assert "user name or password" in kwargs["message"]

    async def test_a_full_sync_before_any_walk_unlinks_nothing(self, smb_connector):
        assert not smb_connector.full_sync_coverage().complete

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_a_walk_that_read_everything_lets_a_full_sync_unlink(self, mock_filters, smb_connector):
        mock_filters.return_value = _empty_filters()
        smb_connector.data_source = _ds(tree={(SHARE, ""): [_entry("a.txt", file_id=5)]})
        smb_connector.configured_share = SHARE
        await smb_connector.run_sync()
        assert smb_connector.full_sync_coverage().complete
        smb_connector.notify.assert_not_awaited()

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_an_unreachable_share_unlinks_nothing_on_a_full_sync(self, mock_filters, smb_connector):
        mock_filters.return_value = _empty_filters()
        smb_connector.data_source = _ds(fail_dirs={(SHARE, "")})
        smb_connector.configured_share = SHARE
        with pytest.raises(ShareWalkIncompleteError):
            await smb_connector.run_sync()
        assert not smb_connector.full_sync_coverage().complete

    async def test_a_refused_sign_in_while_streaming_asks_to_reconnect(self, smb_connector):
        ds = FakeNetworkShareDataSource()
        ds.stat = AsyncMock(side_effect=NetworkShareAuthError("files.example refused the user name or password."))
        smb_connector.data_source = ds
        record = _file_record(ext_id=f"{SHARE}/a.txt", revision="r")
        with pytest.raises(HTTPException) as exc:
            await smb_connector.stream_record(record)
        # Never our own 401: the frontend reads that as the PipesHub session ending.
        assert exc.value.status_code == 409
        assert "Reconnect" in exc.value.detail

    async def test_a_wrong_password_at_init_is_reported_in_plain_words(self, smb_connector, mock_config_service):
        with patch(
            "app.connectors.sources.smb.connector.SmbClient.build_from_services",
            AsyncMock(side_effect=NetworkShareAuthError("files.example refused the user name or password.")),
        ):
            with pytest.raises(ConnectorInitError, match="refused the user name or password"):
                await smb_connector.init()
        kwargs = smb_connector.notify.await_args.kwargs
        assert kwargs["title"] == "SMB: Authentication failed"
        assert kwargs["message"] == "files.example refused the user name or password."


def _folder_filters(*values: str):
    return (FilterCollection(filters=[_folder_filter(*values)]), FilterCollection())


def _customers(**kwargs) -> FakeNetworkShareDataSource:
    paths = [f"customer/{name}/{folder}/f.txt" for name in ("acme", "beta") for folder in ("quotes", "invoices")]
    kwargs.setdefault("shares", [ShareInfo(name=SHARE, share_type="disk")])
    return InsensitiveShare(tree=_share_tree(*paths, share=SHARE), **kwargs)


class TestSmbFolderPatterns:
    @pytest.fixture(autouse=True)
    def _nothing_stored_in_the_share(self, mock_processor):
        mock_processor.get_records_in_record_group = AsyncMock(return_value=[])

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_a_complete_walk_flags_a_pattern_that_matched_nothing(self, mock_filters, smb_connector):
        mock_filters.return_value = _folder_filters("custmer/*/quotes")
        smb_connector.data_source = _customers()
        smb_connector.configured_share = SHARE
        await smb_connector.run_sync()
        [item] = smb_connector.last_action_items
        assert item.code == "folder_filter_unmatched"
        assert item.title == "Folder pattern matched nothing"
        assert '"custmer/*/quotes"' in item.message
        assert item.params == {"count": "1", "values": '"custmer/*/quotes"'}

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_the_flag_is_shown_once_however_many_runs_find_it(self, mock_filters, smb_connector):
        mock_filters.return_value = _folder_filters("custmer/*/quotes")
        smb_connector.data_source = _customers()
        smb_connector.configured_share = SHARE
        await smb_connector.run_sync()
        await smb_connector.run_sync()
        assert [i.code for i in smb_connector.last_action_items] == ["folder_filter_unmatched"]

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_an_incomplete_walk_leaves_the_flag_as_it_was(self, mock_filters, smb_connector):
        mock_filters.return_value = _folder_filters("custmer/*/quotes", "customer/*/quotes")
        smb_connector.data_source = _customers(fail_dirs={(SHARE, "customer/beta")})
        smb_connector.configured_share = SHARE
        with pytest.raises(ShareWalkIncompleteError):
            await smb_connector.run_sync()
        assert smb_connector.last_action_items is None

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_a_corrected_pattern_clears_the_flag(self, mock_filters, smb_connector):
        smb_connector.data_source = _customers()
        smb_connector.configured_share = SHARE
        mock_filters.return_value = _folder_filters("custmer/*/quotes")
        await smb_connector.run_sync()
        mock_filters.return_value = _folder_filters("customer/*/quotes")
        await smb_connector.run_sync()
        assert smb_connector.last_action_items == []

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_the_walk_and_the_clean_up_compare_names_as_the_share_does(
        self, mock_filters, smb_connector, mock_processor
    ):
        mock_filters.return_value = _folder_filters("Customer\\*\\QUOTES")
        smb_connector.data_source = _customers()
        smb_connector.configured_share = SHARE
        with patch("app.connectors.sources.network_share.operations.clean_up_scope", new_callable=AsyncMock) as clean:
            await smb_connector.run_sync()
        scope = clean.await_args.args[4]
        assert scope.rules == FILE_SHARE_PATHS
        assert [p.raw for p in scope.patterns] == ["Customer/*/QUOTES"]
        written = {r.external_record_id for call in mock_processor.on_new_records.await_args_list for r, _ in call.args[0]}
        assert written == {
            f"{SHARE}/Customer", f"{SHARE}/Customer/acme", f"{SHARE}/Customer/acme/quotes",
            f"{SHARE}/Customer/acme/quotes/f.txt", f"{SHARE}/Customer/beta", f"{SHARE}/Customer/beta/quotes",
            f"{SHARE}/Customer/beta/quotes/f.txt",
        }

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_nothing_is_cleaned_up_after_an_incomplete_walk(self, mock_filters, smb_connector):
        mock_filters.return_value = _folder_filters("customer/*/quotes")
        smb_connector.data_source = _customers(fail_dirs={(SHARE, "customer/beta")})
        smb_connector.configured_share = SHARE
        with patch("app.connectors.sources.network_share.operations.clean_up_scope", new_callable=AsyncMock) as clean:
            with pytest.raises(ShareWalkIncompleteError):
                await smb_connector.run_sync()
        clean.assert_not_awaited()

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_a_second_spelling_of_a_saved_folder_is_removed_once(self, mock_filters, smb_connector, mock_processor):
        # Both values name one folder of a share; it is walked once, under the outer spelling.
        mock_filters.return_value = _folder_filters("Reports", "reports/2026")
        smb_connector.data_source = InsensitiveShare(
            tree=_share_tree("Reports/2026/x.txt", share=SHARE), shares=[ShareInfo(name=SHARE, share_type="disk")]
        )
        smb_connector.configured_share = SHARE
        inner = _file_record(ext_id=f"{SHARE}/reports/2026/x.txt", revision="old", record_id="inner")
        outer = _file_record(ext_id=f"{SHARE}/Reports/2026/x.txt", revision="old", record_id="outer")
        mock_processor.get_records_by_record_type = AsyncMock(return_value=[inner, outer])
        await smb_connector.run_sync()
        assert [c.args[0] for c in mock_processor.on_record_deleted.await_args_list] == ["inner"]

    @patch("app.connectors.sources.smb.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_a_denied_folder_above_a_saved_folder_removes_nothing_under_it(
        self, mock_filters, smb_connector, mock_processor
    ):
        mock_filters.return_value = _folder_filters("dept/secret/keep", "*/archive")
        smb_connector.data_source = _ds(
            tree=_share_tree("dept/secret/keep/a.txt", "c/archive/z.txt", share=SHARE),
            denied_dirs={(SHARE, "dept/secret")},
        )
        smb_connector.configured_share = SHARE
        stored = _file_record(ext_id=f"{SHARE}/dept/secret/keep/a.txt", revision="old", record_id="kept")
        mock_processor.get_records_by_record_type = AsyncMock(return_value=[stored])
        with pytest.raises(ShareWalkIncompleteError):
            await smb_connector.run_sync()
        mock_processor.on_record_deleted.assert_not_awaited()


class TestNarrowingAFolderPattern:
    async def test_what_a_narrower_pattern_leaves_out_is_removed_and_the_way_to_it_kept(self):
        from app.config.constants.arangodb import MimeTypes
        from app.connectors.core.registry.folder_scope import (
            remove_records_outside_scope,
        )
        from app.connectors.sources.network_share.filters import share_folder_scope

        folders = ["customer", "customer/acme", "customer/acme/quotes", "customer/beta", "customer/beta/quotes"]
        files = ["customer/acme/quotes/a.txt", "customer/beta/quotes/b.txt"]
        records = [
            _file_record(ext_id=f"{SHARE}/{path}", revision="r", record_id=path) for path in folders + files
        ]
        for record in records[: len(folders)]:
            record.mime_type = MimeTypes.FOLDER.value
        processor = MagicMock()
        processor.get_records_in_record_group = AsyncMock(return_value=records)
        processor.on_record_deleted = AsyncMock()
        narrowed = share_folder_scope(FilterCollection(filters=[_folder_filter("Customer/ACME/quotes")]))
        await remove_records_outside_scope(processor, "smb-1", SHARE, narrowed, logging.getLogger("test"))
        removed = {c.args[0] for c in processor.on_record_deleted.await_args_list}
        assert removed == {"customer/beta", "customer/beta/quotes", "customer/beta/quotes/b.txt"}
