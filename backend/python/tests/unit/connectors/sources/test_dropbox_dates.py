"""Dropbox gives a file's last change on Dropbox (files.stone FileMetadata.server_modified) and nothing else: no creation
time (client_modified is a client's unverified clock, for display only) and no time for a folder. Those are stored empty,
named as not given, so a sync's time or a client's clock never stands in for them."""

import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from dropbox.files import FileMetadata, FolderMetadata

from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.dropbox.connector import DropboxConnector
from app.connectors.sources.dropbox.dates import CREATED, UPDATED, item_times
from app.sources.client.dropbox.dropbox_ import DropboxResponse

LOGGER = logging.getLogger("dropbox-dates")
SERVER = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
CLIENT = datetime(2019, 1, 1, tzinfo=timezone.utc)
SERVER_MS = int(SERVER.timestamp() * 1000)


def _file(server: datetime = SERVER) -> FileMetadata:
    entry = FileMetadata(name="plan.pdf", id="id:a", path_lower="/plan.pdf", path_display="/plan.pdf",
                         rev="0123456789", client_modified=CLIENT, server_modified=server, size=3)
    entry.has_explicit_shared_members = False
    return entry


def _folder() -> FolderMetadata:
    return FolderMetadata(name="Plans", id="id:f", path_lower="/plans", path_display="/Plans")


def test_a_files_created_time_is_not_given_and_its_change_is_the_server_time() -> None:
    times = item_times(_file(), None, is_file=True)
    assert times.source_created_at is None and times.source_updated_at == SERVER_MS
    assert times.not_given == {CREATED}


def test_a_server_time_the_sdk_hands_back_without_a_zone_is_utc() -> None:
    # files.stone DropboxTimestamp is UTC ("%Y-%m-%dT%H:%M:%SZ").
    assert item_times(_file(SERVER.replace(tzinfo=None)), None, is_file=True).source_updated_at == SERVER_MS


def test_a_folder_has_no_source_time() -> None:
    times = item_times(_folder(), None, is_file=False)
    assert times.source_created_at is None and times.source_updated_at is None
    assert times.not_given == {CREATED, UPDATED}


def test_a_stored_folder_keeps_when_pipeshub_stored_it() -> None:
    stored = SimpleNamespace(created_at=111, updated_at=222, source_created_at=333, source_updated_at=444)
    times = item_times(_folder(), stored, is_file=False)
    assert (times.created_at, times.updated_at) == (111, 222)
    # Not the source times an older build stored: those were a sync's time.
    assert times.source_created_at is None and times.source_updated_at is None


@pytest.fixture
def team() -> DropboxConnector:
    with patch("app.connectors.sources.dropbox.connector.DropboxApp"):
        conn = DropboxConnector(LOGGER, MagicMock(), MagicMock(), AsyncMock(), "dbx-1", "team", "admin")
    conn.sync_filters = FilterCollection()
    conn.indexing_filters = FilterCollection()
    conn.data_source = AsyncMock()
    conn.data_source.files_get_metadata = AsyncMock(
        return_value=DropboxResponse(success=True, data=SimpleNamespace(id="id:root")))
    conn.dropbox_cursor_sync_point = AsyncMock()
    conn.dropbox_cursor_sync_point.read_sync_point = AsyncMock(return_value={})
    p = conn.data_entities_processor
    p.org_id = "org-1"
    p.skips_permission_writes = AsyncMock(return_value=False)
    p.get_record_by_external_id = AsyncMock(return_value=None)
    p.get_records_by_file_path = AsyncMock(return_value=[])
    p.get_file_record_by_id = AsyncMock(return_value=None)
    p.get_records_in_record_group = AsyncMock(return_value=[])
    links = MagicMock()
    links.link_for = AsyncMock(return_value="https://www.dropbox.com/home/plan.pdf")
    conn._links = MagicMock(return_value=links)
    return conn


async def test_the_team_connector_stores_no_made_up_time(team: DropboxConnector) -> None:
    file_record = (await team._process_dropbox_entry(_file(), "dbmid:ann", "ann@example.com", "dbmid:ann",
                                                     is_person_folder=True)).record
    assert file_record.source_created_at is None and file_record.source_updated_at == SERVER_MS
    assert file_record.source_times_not_given == {CREATED}
    folder_record = (await team._process_dropbox_entry(_folder(), "dbmid:ann", "ann@example.com", "dbmid:ann",
                                                       is_person_folder=True)).record
    assert folder_record.source_created_at is None and folder_record.source_updated_at is None
    assert folder_record.source_times_not_given == {CREATED, UPDATED}
