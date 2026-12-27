"""Box items as Box Personal records, and the sync filters and change events that decide which are written.

The record shape is the Box connector's (``app/connectors/sources/box/connector.py``): same ids, revision, mime type,
web link and people, so indexing, streaming and opening a record work the same. What differs is that every record
belongs to the signed-in user's one drive and carries no grants: the connector's creator reaches all of them.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import OriginTypes
from app.connectors.core.base.source_metadata import (
    apply_source_metadata,
    held_metadata,
    source_metadata,
)
from app.connectors.core.registry.filters import FilterOperator, SyncFilterKey
from app.connectors.core.registry.folder_id_scope import Ancestry
from app.connectors.sources.box.connector import (
    box_person,
    content_revision,
    get_file_extension,
    get_mimetype_enum_for_box,
)
from app.connectors.sources.box.scope import ROOT_ID
from app.models.entities import FileRecord, RecordGroupType, RecordType

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.config.constants.arangodb import Connectors
    from app.connectors.core.registry.filters import FilterCollection
    from app.models.entities import Record

# Items Box lists in a folder that are synced. A web link has no content to index.
SYNCED_TYPES = frozenset({"file", "folder"})

# Events of the user's "changes" stream that say an item was added, changed, moved, restored or taken away
# (https://developer.box.com/reference/get-events/). The item each names is read again, never taken from the event.
# A folder one of them names is listed again even when its own record looks unchanged: a collaboration can change what the
# user may list in it, and a run stopped while it read the folder has already written the folder itself.
ITEM_EVENTS = frozenset({
    "ITEM_CREATE", "ITEM_UPLOAD", "ITEM_MODIFY", "ITEM_MAKE_CURRENT_VERSION", "ITEM_MOVE", "ITEM_COPY",
    "ITEM_RENAME", "ITEM_TRASH", "ITEM_UNDELETE_VIA_TRASH", "ITEM_SYNC", "ITEM_UNSYNC",
    "COLLAB_ADD_COLLABORATOR", "COLLAB_INVITE_COLLABORATOR", "COLLAB_ROLE_CHANGE", "COLLAB_REMOVE_COLLABORATOR",
})
# Those that say only that the user marked a folder for Box's desktop app: it is read, not listed.
SYNC_MARK_EVENTS = frozenset({"ITEM_SYNC", "ITEM_UNSYNC"})
# The user joined or left a group: what the group's collaborations reach appears or goes, and no event names those
# items. Only a walk finds them.
WALK_EVENTS = frozenset({"GROUP_ADD_USER", "GROUP_REMOVE_USER"})


def parse_ms(value: object) -> int | None:
    """A Box ISO timestamp in epoch milliseconds (UTC); None when missing or unreadable."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def parent_of(entry: Mapping[str, Any]) -> str | None:
    """The folder an item sits in as the signed-in user sees it; None at their All Files."""
    path = (entry.get("path_collection") or {}).get("entries") or []
    parent = str((path[-1] or {}).get("id") or "") if path else ""
    return parent if parent and parent != ROOT_ID else None


def place_of(entry: Mapping[str, Any]) -> Ancestry:
    """Where an item sits among the user's folders, nearest first, read from its ``path_collection``.

    Box gives the path as the reading user sees it, so an item shared with them starts at the shared folder.
    """
    path = [str(p.get("id")) for p in ((entry.get("path_collection") or {}).get("entries") or []) if p.get("id")]
    own = str(entry.get("id")) if entry.get("type") == "folder" else None
    return Ancestry(own, tuple(reversed([p for p in path if p != ROOT_ID])), True)


def _path(entry: Mapping[str, Any]) -> str:
    names = [p.get("name") for p in ((entry.get("path_collection") or {}).get("entries") or [])
             if p.get("name") and str(p.get("id")) != ROOT_ID]
    names.append(entry.get("name"))
    return "/" + "/".join(str(n) for n in names if n)


def is_active(entry: Mapping[str, Any]) -> bool:
    """Box answers a trashed or deleted item's read with its status to whoever may still see it."""
    return (entry.get("item_status") or "active") == "active"


@dataclass(frozen=True)
class FileFilters:
    """The date and file type sync filters. They apply to files only: folders hold the tree together."""

    modified_after: int | None = None
    modified_before: int | None = None
    created_after: int | None = None
    created_before: int | None = None
    extensions: frozenset[str] | None = None
    exclude_extensions: bool = False

    @classmethod
    def from_filters(cls, sync_filters: FilterCollection | None) -> FileFilters:
        bounds: dict[str, int | None] = {}
        for key, prefix in ((SyncFilterKey.MODIFIED, "modified"), (SyncFilterKey.CREATED, "created")):
            chosen = sync_filters.get(key) if sync_filters else None
            after = before = None
            if chosen is not None and not chosen.is_empty():
                after_iso, before_iso = chosen.get_datetime_iso()
                after = _iso_ms(after_iso)
                before = _iso_ms(before_iso)
            bounds[f"{prefix}_after"], bounds[f"{prefix}_before"] = after, before
        extensions, exclude = None, False
        chosen = sync_filters.get(SyncFilterKey.FILE_EXTENSIONS) if sync_filters else None
        if chosen is not None and not chosen.is_empty() and isinstance(chosen.value, list):
            extensions = frozenset(str(e).lower().lstrip(".") for e in chosen.value if str(e).strip())
            exclude = chosen.operator_value == FilterOperator.NOT_IN
        return cls(**bounds, extensions=extensions, exclude_extensions=exclude)

    def keeps(self, entry: Mapping[str, Any], *, undated: bool = False) -> bool:
        """``undated``: the answer for a file with no date a date filter needs, which is otherwise left out."""
        if entry.get("type") != "file":
            return True
        modified, created = parse_ms(entry.get("modified_at")), parse_ms(entry.get("created_at"))
        for value, after, before in (
            (modified, self.modified_after, self.modified_before),
            (created, self.created_after, self.created_before),
        ):
            if after is None and before is None:
                continue
            if value is None:
                if not undated:
                    return False
                continue
            if (after is not None and value < after) or (before is not None and value > before):
                return False
        if self.extensions is not None:
            extension = get_file_extension(str(entry.get("name") or ""))
            listed = extension is not None and extension in self.extensions
            return not listed if self.exclude_extensions else listed
        return True


def _iso_ms(value: str | None) -> int | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def to_record(
    entry: Mapping[str, Any],
    *,
    connector_name: Connectors,
    connector_id: str,
    org_id: str,
    drive_id: str,
    parent_id: str | None,
    existing: Record | None,
) -> FileRecord:
    """The record for one Box file or folder, under ``parent_id`` (None: at the top of the drive)."""
    entry_type = str(entry.get("type"))
    entry_id = str(entry.get("id"))
    name = str(entry.get("name") or entry_id)
    is_file = entry_type == "file"
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    created = parse_ms(entry.get("created_at"))
    modified = parse_ms(entry.get("modified_at"))
    if existing is not None:
        created = created or existing.source_created_at
        modified = modified or existing.source_updated_at
    size = entry.get("size") if is_file else 0
    owner = box_person(entry.get("owned_by"))
    record = FileRecord(
        id=existing.id if existing is not None else str(uuid.uuid4()),
        org_id=org_id,
        record_name=name,
        record_type=RecordType.FILE,
        record_group_type=RecordGroupType.DRIVE,
        external_record_id=entry_id,
        external_record_group_id=drive_id,
        parent_external_record_id=parent_id,
        parent_record_type=RecordType.FILE if parent_id else None,
        # The processor sets the version: it moves on a content change only.
        version=0,
        origin=OriginTypes.CONNECTOR,
        connector_name=connector_name,
        connector_id=connector_id,
        mime_type=get_mimetype_enum_for_box(entry_type, name).value,
        weburl=f"https://app.box.com/{entry_type}/{entry_id}",
        created_at=existing.created_at if existing is not None else now,
        updated_at=now,
        source_created_at=created or now,
        source_updated_at=modified or created or now,
        is_file=is_file,
        preview_renderable=is_file,
        size_in_bytes=int(size) if isinstance(size, (int, float, str)) and str(size).isdigit() else 0,
        extension=get_file_extension(name) if is_file else None,
        path=_path(entry),
        etag=entry.get("etag"),
        sha1_hash=entry.get("sha1"),
        external_revision_id=content_revision(dict(entry)),
        is_shared=bool(entry.get("shared_link")),
        authored_by=box_person(entry.get("created_by")),
        last_modified_by=box_person(entry.get("modified_by")),
        owners=[owner] if owner else [],
    )
    # A personal connector's records carry no grants of their own: they inherit the app, which only its creator
    # reaches.
    record.inherit_permissions = True
    record.rewrite_permissions = True
    if is_file:
        apply_source_metadata(record, existing, source_metadata().box_metadata(entry, held_metadata(existing)))
    return record


def item_of_event(event: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """The item a change event names, and its type: the event's source, or the item of a collaboration."""
    source = event.get("source") or {}
    if not isinstance(source, dict):
        return None, None
    item = source.get("item")
    if isinstance(item, dict) and item.get("id") and item.get("type") in SYNCED_TYPES:
        return str(item["id"]), str(item["type"])
    if source.get("id") and source.get("type") in SYNCED_TYPES:
        return str(source["id"]), str(source["type"])
    for key, kind in (("folder_id", "folder"), ("file_id", "file")):
        if source.get(key):
            return str(source[key]), kind
    return None, None
