"""Dropbox's owner of an item is the member whose own space holds it: an item outside any shared folder has no
``sharing_info`` (files.stone FileMetadata/FolderMetadata.sharing_info) and lives in that member's namespace. Inside a
shared or team folder the owner is not told, so it is unknown, never "nobody"."""

import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from dropbox.files import (
    FileMetadata,
    FileSharingInfo,
    FolderMetadata,
    FolderSharingInfo,
)

from app.config.constants.arangodb import Connectors, EntityRelations
from app.connectors.core.base.data_processor import record_people
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.dropbox.connector import DropboxConnector
from app.connectors.sources.dropbox.team_directory import TeamMembers, space_owner
from app.models.entities import SourcePerson
from app.sources.client.dropbox.dropbox_ import DropboxResponse

LOGGER = logging.getLogger("dropbox-owner")
ANN_ACCOUNT = "dbid:AAH4f99T0taONIb-OurWxbNQ6ywGRopQngc"
OWNED = EntityRelations.OWNED_BY.value
WHEN = datetime(2026, 1, 1, tzinfo=timezone.utc)
ANN = SourcePerson(source_id="dbmid:ann", email="ann@example.com", display_name="Ann Ash")


def _member(team_member_id: str, account_id: str | None, email: str, name: str) -> SimpleNamespace:
    return SimpleNamespace(profile=SimpleNamespace(team_member_id=team_member_id, account_id=account_id, email=email,
                                                   name=SimpleNamespace(display_name=name)))


# bob has no account id: the owner is found by team member id, which every listed member has.
MEMBERS = TeamMembers(raw=[_member("dbmid:ann", ANN_ACCOUNT, "ann@example.com", "Ann Ash"),
                           _member("dbmid:bob", None, "bob@example.com", "Bob Birch")], complete=True)


def _file(*, shared: bool = False) -> FileMetadata:
    entry = FileMetadata(name="plan.pdf", id="id:a", path_lower="/plan.pdf", path_display="/plan.pdf",
                         rev="0123456789", client_modified=WHEN, server_modified=WHEN, size=3)
    entry.has_explicit_shared_members = False
    if shared:
        entry.sharing_info = FileSharingInfo(read_only=False, parent_shared_folder_id="84528192421", modified_by=None)
    return entry


def _folder(*, mount: bool = False) -> FolderMetadata:
    entry = FolderMetadata(name="Plans", id="id:f", path_lower="/plans", path_display="/Plans")
    if mount:
        entry.sharing_info = FolderSharingInfo(read_only=False, shared_folder_id="84528192421")
    return entry


def test_members_are_found_by_their_team_member_id() -> None:
    people = MEMBERS.people_by_member()
    assert people["dbmid:ann"] == ANN
    assert people["dbmid:bob"] == SourcePerson(source_id="dbmid:bob", email="bob@example.com", display_name="Bob Birch")


@pytest.mark.parametrize(("entry", "space", "expected"), [
    (_file(), "dbmid:ann", "dbmid:ann"),
    (_file(), "dbmid:bob", "dbmid:bob"),
    (_folder(), "dbmid:ann", "dbmid:ann"),
    (_file(shared=True), "dbmid:ann", None),  # inside a shared folder
    (_folder(mount=True), "dbmid:ann", None),  # a shared folder's mount point
    (_file(), None, None),  # not in a member's own space (a team folder)
    (_file(), "dbmid:gone", None),  # a member the team list did not name
])
def test_the_owner_is_the_member_whose_own_space_holds_the_item(entry: object, space: str | None,
                                                                expected: str | None) -> None:
    owner = space_owner(entry, space, MEMBERS.people_by_member())
    assert (owner.source_id if owner else None) == expected


def test_dropbox_declares_the_owner_as_told_on_some_items_only() -> None:
    assert (Connectors.DROPBOX.value, "FILE", EntityRelations.OWNED_BY) in record_people.PARTIAL_ROLE_WRITERS
    assert "owns" in record_people.PARTIAL_ROLE_NOTES[Connectors.DROPBOX.value]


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
    p.on_records_deleted_cascade = AsyncMock(return_value={"success": True})
    conn._people_by_account = MEMBERS.people_by_account()
    conn._people_by_member = MEMBERS.people_by_member()
    links = MagicMock()
    links.link_for = AsyncMock(return_value="https://www.dropbox.com/home/plan.pdf")
    conn._links = MagicMock(return_value=links)
    return conn


async def test_a_file_of_a_members_own_space_names_them_owner(team: DropboxConnector) -> None:
    update = await team._process_dropbox_entry(_file(), "dbmid:ann", "ann@example.com", "dbmid:ann",
                                               is_person_folder=True)
    assert update.record.owners == [ANN]
    assert OWNED not in update.record.people_unknown


async def test_the_owner_is_the_space_member_not_the_member_it_was_read_as(team: DropboxConnector) -> None:
    # A file shared on its own is read back as any member who can open it; it is still its space member's.
    update = await team._process_dropbox_entry(_file(), "dbmid:bob", "", "dbmid:ann", is_person_folder=True)
    assert update.record.owners == [ANN]


async def test_a_members_own_item_whose_member_is_not_listed_keeps_its_stored_owner(team: DropboxConnector) -> None:
    # Still in the member's own space: the owner has not changed, only the team list read short.
    update = await team._process_dropbox_entry(_file(), "dbmid:gone", "", "dbmid:gone", is_person_folder=True)
    assert update.record.owners == []
    assert OWNED in update.record.people_unknown


@pytest.mark.parametrize(("entry", "group", "person_folder"), [
    (_file(shared=True), "dbmid:ann", True),  # moved into a shared folder
    (_file(), "84528192421", False),  # in a team folder
])
async def test_an_item_outside_a_members_own_space_drops_a_stored_owner(
        team: DropboxConnector, entry: object, group: str, person_folder: bool) -> None:
    # Its owner is no longer the space member an earlier sync linked, so that link goes; with no owner edge the
    # record reads as not known (PARTIAL_ROLE_WRITERS), never as nobody's.
    update = await team._process_dropbox_entry(entry, "dbmid:ann", "ann@example.com", group,
                                               is_person_folder=person_folder)
    assert update.record.owners == []
    assert OWNED not in update.record.people_unknown


async def test_a_file_moved_from_a_members_own_space_into_a_shared_folder_loses_its_owner(
        team: DropboxConnector) -> None:
    before = await team._process_dropbox_entry(_file(), "dbmid:ann", "ann@example.com", "dbmid:ann",
                                               is_person_folder=True)
    after = await team._process_dropbox_entry(_file(shared=True), "dbmid:ann", "ann@example.com", "dbmid:ann",
                                              is_person_folder=True)
    assert before.record.owners == [ANN]
    assert after.record.owners == [] and OWNED not in after.record.people_unknown
