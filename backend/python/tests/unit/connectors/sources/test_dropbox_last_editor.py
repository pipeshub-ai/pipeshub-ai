"""Dropbox names who last changed a file only inside a shared folder (files.stone FileSharingInfo.modified_by), as an
account id; the team list maps it to the member. Anything Dropbox does not say is unknown, never "nobody"."""

import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from dropbox.files import FileMetadata, FileSharingInfo, FolderMetadata

from app.config.constants.arangodb import EntityRelations
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.dropbox.connector import DropboxConnector
from app.connectors.sources.dropbox.team_directory import TeamMembers, last_editor
from app.models.entities import SourcePerson
from app.sources.client.dropbox.dropbox_ import DropboxResponse

LOGGER = logging.getLogger("dropbox-last-editor")
ANN = "dbid:AAH4f99T0taONIb-OurWxbNQ6ywGRopQngc"  # an account id of the documented length (40)
OUTSIDER = "dbid:AAB00000000000000000000000000000000"
LAST = EntityRelations.LAST_MODIFIED_BY.value
WHEN = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _member(team_member_id: str, account_id: str | None, email: str, name: str) -> SimpleNamespace:
    return SimpleNamespace(profile=SimpleNamespace(team_member_id=team_member_id, account_id=account_id, email=email,
                                                   name=SimpleNamespace(display_name=name)))


def _file(modified_by: str | None = None, shared: bool = True) -> FileMetadata:
    entry = FileMetadata(name="plan.pdf", id="id:a", path_lower="/team/plan.pdf", path_display="/Team/plan.pdf",
                         rev="0123456789", client_modified=WHEN, server_modified=WHEN, size=3)
    entry.has_explicit_shared_members = False
    if shared:
        entry.sharing_info = FileSharingInfo(read_only=False, parent_shared_folder_id="84528192421", modified_by=modified_by)
    return entry


MEMBERS = TeamMembers(raw=[_member("dbmid:ann", ANN, "ann@example.com", "Ann Ash"),
                           _member("dbmid:bob", None, "bob@example.com", "Bob Birch")], complete=True)


def test_members_are_found_by_their_account_id() -> None:
    people = MEMBERS.people_by_account()
    assert people == {ANN: SourcePerson(source_id="dbmid:ann", email="ann@example.com", display_name="Ann Ash")}


@pytest.mark.parametrize(("entry", "expected"), [
    (_file(ANN), "dbmid:ann"),
    (_file(None), None),  # the account was deleted
    (_file(OUTSIDER), None),  # not a member the list named
    (_file(shared=False), None),  # not in a shared folder: Dropbox names no one
])
def test_the_last_editor_is_named_only_when_dropbox_names_a_listed_member(entry: FileMetadata, expected: str | None) -> None:
    editor = last_editor(entry, MEMBERS.people_by_account())
    assert (editor.source_id if editor else None) == expected


@pytest.fixture
def team() -> DropboxConnector:
    with patch("app.connectors.sources.dropbox.connector.DropboxApp"):
        conn = DropboxConnector(LOGGER, MagicMock(), MagicMock(), AsyncMock(), "dbx-1", "team", "admin")
    conn.sync_filters = FilterCollection()
    conn.indexing_filters = FilterCollection()
    conn.data_source = AsyncMock()
    conn.data_source.sharing_create_shared_link_with_settings = AsyncMock(
        return_value=DropboxResponse(success=True, data=SimpleNamespace(url="https://www.dropbox.com/scl/fi/x")))
    conn.data_source.files_get_metadata = AsyncMock(
        return_value=DropboxResponse(success=True, data=SimpleNamespace(id="id:team")))
    conn.dropbox_cursor_sync_point = AsyncMock()
    conn.dropbox_cursor_sync_point.read_sync_point = AsyncMock(return_value={})
    p = conn.data_entities_processor
    p.org_id = "org-1"
    p.skips_permission_writes = AsyncMock(return_value=False)
    p.get_record_by_external_id = AsyncMock(return_value=None)
    p.get_records_by_file_path = AsyncMock(return_value=[])
    p.get_file_record_by_id = AsyncMock(return_value=None)
    p.get_records_in_record_group = AsyncMock(return_value=[])
    p.on_records_deleted_cascade = AsyncMock(return_value={"success": True})
    conn._people_by_account = MEMBERS.people_by_account()
    links = MagicMock()
    links.link_for = AsyncMock(return_value="https://www.dropbox.com/home/Team/plan.pdf")
    conn._links = MagicMock(return_value=links)
    return conn


async def _record(team: DropboxConnector, entry: object):  # noqa: ANN202
    update = await team._process_dropbox_entry(entry, "dbmid:ann", "ann@example.com", "rg-1", is_person_folder=False)
    return update.record


async def test_a_file_in_a_shared_folder_names_its_last_editor(team: DropboxConnector) -> None:
    record = await _record(team, _file(ANN))
    assert record.last_modified_by == SourcePerson(source_id="dbmid:ann", email="ann@example.com", display_name="Ann Ash")
    assert LAST not in record.people_unknown


@pytest.mark.parametrize("entry", [_file(shared=False), _file(None), _file(OUTSIDER)])
async def test_a_file_dropbox_names_no_member_for_keeps_its_editor_unknown(team: DropboxConnector, entry: object) -> None:
    record = await _record(team, entry)
    assert record.last_modified_by is None
    assert record.people_unknown == [LAST]


async def test_a_folder_has_no_editor_dropbox_tells(team: DropboxConnector) -> None:
    folder = FolderMetadata(name="Team", id="id:f", path_lower="/team", path_display="/Team")
    record = await _record(team, folder)
    assert record.last_modified_by is None and record.people_unknown == [LAST]


async def test_dropboxs_block_hash_is_not_stored_as_the_files_sha256(team: DropboxConnector) -> None:
    # content_hash is SHA-256 over the SHA-256 of each 4 MB block, not the SHA-256 of the file's bytes.
    entry = _file(ANN)
    entry.content_hash = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    record = await _record(team, entry)
    assert record.sha256_hash is None
