"""What a connector took out of our store, and Drive may have again."""

from __future__ import annotations

from typing import TYPE_CHECKING

from googleapiclient.errors import HttpError

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.sources.google.drive.utils.folder_filter_utils import (
    is_permission_denied_403,
)
from app.services.graph_db.common.record_visibility import in_connector_trash

if TYPE_CHECKING:
    from app.models.entities import Record
    from app.sources.external.google.drive.drive import GoogleDriveDataSource

# In an item's metadata: Drive was asked for it by id (``read_returned``).
READ_BY_ID = "_read_by_id"
# In an item's metadata: Drive did not show it to this reader when asked for it by id, so they get nothing on it.
NOT_SHOWN = "_not_shown"
# In an item's metadata: it came from the contents of a folder that changed (``listed_in_folder``).
LISTED_IN_FOLDER = "_listed_in_folder"


def returns_unconfirmed(stored: Record | None, metadata: dict) -> bool:
    """Whether a listing or a change names an item our trash holds. It may be behind Drive, so it brings nothing back."""
    return in_connector_trash(stored) and not metadata.get(READ_BY_ID)


def listed_in_folder(items: list[dict]) -> list[dict]:
    """The contents of a folder that changed, marked: the list may be behind Drive."""
    return [{**item, LISTED_IN_FOLDER: True} for item in items]


def place_unconfirmed(stored: Record | None, metadata: dict) -> bool:
    """Whether a folder's list names an item we don't hold, or hold in another folder. It may have left the folder, or be
    gone, and no later change says so again."""
    if not metadata.get(LISTED_IN_FOLDER) or metadata.get(READ_BY_ID):
        return False
    if stored is None or stored.is_placeholder:
        return True
    parents = metadata.get("parents")
    return bool(parents) and stored.parent_external_record_id not in parents


def not_live_in(drive_id: str | None, stored: Record | None) -> bool:
    """Whether a feed names an item that we don't hold there: new, back from the trash, or, for a shared drive's own feed
    (``drive_id``), moved in. Of a folder, no change need name what is below it."""
    return stored is None or stored.is_placeholder or in_connector_trash(stored) or (
        drive_id is not None and stored.external_record_group_id != drive_id)


async def read_returned(source: GoogleDriveDataSource, metadata: dict, fields: str) -> dict | None:
    """The item as Drive has it now for this reader. None, and it stays in our trash, when they are not shown it, or
    refused it for good, it is in Drive's trash, or it is in another drive, whose own sync has it. Any other failure, a
    rate limit too, raises: it is read again later. So does a refusal of an item that a folder's list has just named."""
    try:
        now = await source.files_get(fileId=metadata["id"], supportsAllDrives=True, fields=fields)
    except HttpError as e:
        if e.resp.status == HttpStatusCode.NOT_FOUND.value or (
            is_permission_denied_403(e) and not metadata.get(LISTED_IN_FOLDER)
        ):
            return None
        raise
    if not now or now.get("trashed") or now.get("driveId") != metadata.get("driveId"):
        return None
    return {**now, READ_BY_ID: True, LISTED_IN_FOLDER: metadata.get(LISTED_IN_FOLDER, False)}
