"""The source times Dropbox gives for an item, and the ones it does not.

files.stone: a file has ``server_modified`` ("The last time the file was modified on Dropbox") and ``client_modified``,
which the desktop client sets unverified and which "should only be used for display purposes". Neither is when the file
was made, and ``FolderMetadata`` carries no time at all. So a file's source created time and both of a folder's are not
given: they are stored empty and read as not known, never as the time of a sync or of a client's clock.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

CREATED = "source_created_at"
UPDATED = "source_updated_at"


@dataclass(frozen=True)
class ItemTimes:
    created_at: int  # when PipesHub first stored the item
    updated_at: int
    source_created_at: int | None
    source_updated_at: int | None
    not_given: frozenset[str]


def item_times(entry: Any, existing_record: Any | None, *, is_file: bool) -> ItemTimes:  # noqa: ANN401 - a Dropbox SDK entry and a stored record
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    created_at = existing_record.created_at if existing_record is not None and existing_record.created_at else now_ms
    if is_file:
        modified = entry.server_modified
        if modified.tzinfo is None:
            modified = modified.replace(tzinfo=timezone.utc)
        modified_ms = int(modified.timestamp() * 1000)
        return ItemTimes(created_at, modified_ms, None, modified_ms, frozenset({CREATED}))
    updated_at = existing_record.updated_at if existing_record is not None and existing_record.updated_at else now_ms
    return ItemTimes(created_at, updated_at, None, None, frozenset({CREATED, UPDATED}))
