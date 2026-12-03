"""Where SharePoint drive items sit among the folders of their library, for the folder filter (``folder_ids``).

A filter value names a folder as ``{drive id}:{item id}``: Graph keeps an item's id when it is renamed or moved
inside its library. Delta never returns ``parentReference.path``, so an item is placed by going up
``parentReference.id``, through, in order:

- the folders this run's delta listed, where they are now (a later listing of one wins);
- the folder records stored: a folder delta did not list has not moved since the stored token;
- for a folder known to neither, one read of it at the source, kept for the run with its failure.

Paths are labels only, never the decision. A folder that cannot be found ends the chain incomplete, and an item
whose chain is incomplete is never taken as in scope (``ScopeOutcome.UNKNOWN``). The walk stops at the first
excluded folder: whatever is above it, the item is out of scope. Values are matched in one letter case
(``match_key``), as Graph may read an item by an id typed in another case than the one delta reports.
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, unquote, urlparse

from app.config.constants.arangodb import MimeTypes
from app.connectors.core.registry.folder_id_scope import Ancestry, FolderIdScope
from app.models.entities import RecordType
from app.utils import error_class

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from msgraph.generated.models.drive_item import DriveItem

    from app.models.entities import Record

# SharePoint caps a path at 400 characters, so a chain of more folders than that is a cycle in what was read.
MAX_FOLDER_DEPTH = 400
_GRAPH_ID = re.compile(r"[A-Za-z0-9!_\-]+")


def folder_value(drive_id: str, item_id: str) -> str:
    """The filter value of a folder: the drive id of its library and its own item id."""
    return f"{drive_id}:{item_id}"


def match_key(value: str) -> str:
    """The form a filter value is compared in: a value typed in another letter case names the same folder."""
    return value.lower()


def matched_as_placed(scope: FolderIdScope) -> FolderIdScope:
    """``scope`` with its values in ``match_key`` form, the form ``FolderPlaces`` places items in."""
    return replace(scope, folder_ids=frozenset(match_key(value) for value in scope.folder_ids))


def parse_folder_value(value: object) -> tuple[str, str] | None:
    """(drive id, item id) of a filter value, or None when the value is not one.

    Graph's drive ids ("b!" and base64url) and item ids hold no ``/`` or ``:``, so a link is never taken for one.
    """
    if not isinstance(value, str):
        return None
    drive_id, separator, item_id = value.strip().partition(":")
    if not separator or not _GRAPH_ID.fullmatch(drive_id) or not _GRAPH_ID.fullmatch(item_id):
        return None
    return drive_id, item_id


def path_in_library(item: DriveItem) -> str | None:
    """The folder's path inside its library ("Specs/2026"), from a read outside delta; None without one."""
    name = getattr(item, "name", None)
    if getattr(item, "root", None) is not None or not name:
        return None
    path = getattr(getattr(item, "parent_reference", None), "path", None) or ""
    _, separator, above = path.partition("root:")
    if not separator:
        return None
    return "/".join(part for part in (*unquote(above).split("/"), name) if part)


def link_path(link: str) -> str | None:
    """The host and decoded server-relative path a folder link names, or None when the text is not such a link.

    A library's view of a folder carries the folder in its ``id`` parameter (``.../Forms/AllItems.aspx?id=/sites/x/
    Shared Documents/Specs``); a plain link is the folder's own path. Sharing links (``/:f:/...``) name no path.
    """
    try:
        parsed = urlparse(link.strip())
    except ValueError:  # a malformed address, such as an unclosed IPv6 bracket
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    folder = (parse_qs(parsed.query).get("id") or [None])[0] or unquote(parsed.path)
    folder = folder.rstrip("/")
    if not folder.startswith("/") or folder.startswith("/:"):
        return None
    return f"{parsed.hostname.lower()}{folder}"


class FolderPlaces:
    """What one sync run, or one reindex, knows of where folders are, and the walk up from an item.

    ``stored`` looks a record up by its external id and raises when the store cannot be read: an outage is not
    "not stored". ``fetch`` reads a drive item at the source and raises when it cannot; each folder is read at
    most once here, and a failed read places nothing through that folder. ``excluded`` are the values of the
    folders the filter leaves out: the walk stops at the first of them. The places it gives hold ``match_key``
    values.
    """

    def __init__(
        self,
        stored: Callable[[str], Awaitable[Record | None]],
        fetch: Callable[[str, str], Awaitable[DriveItem | None]],
        logger: logging.Logger,
        excluded: frozenset[str] = frozenset(),
    ) -> None:
        self.excluded = frozenset(match_key(value) for value in excluded)
        self._stored_lookup = stored
        self._fetch = fetch
        self._logger = logger
        self._seen: dict[str, dict[str, str | None]] = {}
        self._roots: dict[str, str] = {}
        self._stored: dict[tuple[str, str], str | None] = {}
        self._fetched: dict[tuple[str, str], tuple[bool, str | None]] = {}
        # Reads of folders known neither to this run nor to the store.
        self.reads = 0

    def know_root(self, drive_id: str, root_id: str | None) -> None:
        if root_id:
            self._roots[drive_id] = root_id

    def saw(self, drive_id: str, item: DriveItem) -> None:
        """A drive item this run's delta listed: where a folder is now."""
        item_id = getattr(item, "id", None)
        if not item_id or getattr(item, "deleted", None) is not None:
            return
        if getattr(item, "root", None) is not None:
            self._roots[drive_id] = item_id
            self._seen.setdefault(drive_id, {})[item_id] = None
        elif getattr(item, "folder", None) is not None or getattr(item, "package", None) is not None:
            # A package (a OneNote notebook) holds items as a folder does.
            parent_id = getattr(getattr(item, "parent_reference", None), "id", None)
            if parent_id:
                self._seen.setdefault(drive_id, {})[item_id] = parent_id
            else:
                self._seen.get(drive_id, {}).pop(item_id, None)

    async def place_item(self, drive_id: str, item: DriveItem) -> Ancestry:
        """Where a drive item read at the source is now."""
        excluded = self.excluded
        item_id = item.id
        if getattr(item, "root", None) is not None:
            return Ancestry(self._value(drive_id, item_id), (), True)
        own = self._value(drive_id, item_id) if getattr(item, "folder", None) is not None else None
        if own is not None and own in excluded:
            return Ancestry(own, (), False)
        reference = getattr(item, "parent_reference", None)
        parent_id = getattr(reference, "id", None)
        if not parent_id:
            return Ancestry(own, (), False)
        self._note_root(drive_id, parent_id, getattr(reference, "path", None))
        parents, complete = await self._above(drive_id, parent_id)
        return Ancestry(own, parents, complete)

    async def place_record(self, record: Record) -> Ancestry:
        """Where a stored record sits: by its stored parents, and the source for a folder they do not name."""
        excluded = self.excluded
        drive_id = record.external_record_group_id
        external_id = record.external_record_id
        if getattr(record.record_type, "value", record.record_type) != RecordType.FILE.value or not (
            drive_id and external_id
        ):
            # Not a drive item (a page, a list): no folder of a library holds it.
            return Ancestry(None, (), True, outside_folders=True)
        root_prefix = f"{drive_id}:root:"
        if external_id.startswith(root_prefix):
            root_id = external_id[len(root_prefix):]
            self._roots.setdefault(drive_id, root_id)
            return Ancestry(self._value(drive_id, root_id), (), True)
        own = self._value(drive_id, external_id) if record.mime_type == MimeTypes.FOLDER.value else None
        if own is not None and own in excluded:
            return Ancestry(own, (), False)
        parent_id = self._stored_parent_id(drive_id, record.parent_external_record_id)
        if parent_id is None:
            # Stored without a parent, as a placeholder is: where it is now, at the source.
            found, parent_id = await self._fetched_parent(drive_id, external_id)
            if not found:
                return Ancestry(own, (), False)
            if parent_id is None:
                return Ancestry(self._value(drive_id, external_id), (), True)
        parents, complete = await self._above(drive_id, parent_id)
        return Ancestry(own, parents, complete)

    @staticmethod
    def _value(drive_id: str, item_id: str) -> str:
        return match_key(folder_value(drive_id, item_id))

    def _stored_parent_id(self, drive_id: str, parent_external_id: str | None) -> str | None:
        if not parent_external_id:
            return None
        root_prefix = f"{drive_id}:root:"
        if parent_external_id.startswith(root_prefix):
            root_id = parent_external_id[len(root_prefix):]
            self._roots.setdefault(drive_id, root_id)
            return root_id
        return parent_external_id

    async def _above(self, drive_id: str, parent_id: str) -> tuple[tuple[str, ...], bool]:
        """The folders above an item whose parent folder is ``parent_id``, nearest first, and whether they reach the
        root of the library."""
        parents: list[str] = []
        current: str | None = parent_id
        while current is not None:
            value = self._value(drive_id, current)
            if value in parents or len(parents) >= MAX_FOLDER_DEPTH:
                return tuple(parents), False
            parents.append(value)
            if value in self.excluded:
                return tuple(parents), False
            found, current = await self._parent_of(drive_id, current)
            if not found:
                return tuple(parents), False
        return tuple(parents), True

    async def _parent_of(self, drive_id: str, folder_id: str) -> tuple[bool, str | None]:
        """(found, the folder's parent id, None at the root of the library)."""
        seen = self._seen.get(drive_id, {})
        if folder_id in seen:
            return True, seen[folder_id]
        if self._roots.get(drive_id) == folder_id:
            return True, None
        stored = await self._stored_parent(drive_id, folder_id)
        if stored is not None:
            return True, stored
        return await self._fetched_parent(drive_id, folder_id)

    async def _stored_parent(self, drive_id: str, folder_id: str) -> str | None:
        key = (drive_id, folder_id)
        if key not in self._stored:
            record = await self._stored_lookup(folder_id)
            parent_id = None
            if (
                record is not None
                and record.external_record_group_id == drive_id
                and record.mime_type == MimeTypes.FOLDER.value
                and not record.is_placeholder
            ):
                parent_id = self._stored_parent_id(drive_id, record.parent_external_record_id)
            self._stored[key] = parent_id
        return self._stored[key]

    async def _fetched_parent(self, drive_id: str, item_id: str) -> tuple[bool, str | None]:
        key = (drive_id, item_id)
        if key not in self._fetched:
            self.reads += 1
            try:
                item = await self._fetch(drive_id, item_id)
            except Exception as e:  # nothing is placed through a folder that cannot be read
                error_class.log_failure(
                    self._logger, "sharepoint.folder_read_failed", e, level=logging.WARNING,
                    include_error_text=False, drive_id=drive_id, item_id=item_id,
                )
                item = None
            self._fetched[key] = self._parent_in(drive_id, item_id, item)
        return self._fetched[key]

    def _parent_in(self, drive_id: str, item_id: str, item: DriveItem | None) -> tuple[bool, str | None]:
        if item is None or getattr(item, "deleted", None) is not None:
            return False, None
        if getattr(item, "root", None) is not None:
            self._roots[drive_id] = item_id
            return True, None
        reference = getattr(item, "parent_reference", None)
        parent_id = getattr(reference, "id", None)
        if not parent_id:
            return False, None
        self._note_root(drive_id, parent_id, getattr(reference, "path", None))
        return True, parent_id

    def _note_root(self, drive_id: str, parent_id: str, path: str | None) -> None:
        """A read outside delta carries the parent's path: one that ends at ``root:`` names the library's root."""
        if path and (path.endswith("/root:") or path == "/drive/root:"):
            self._roots.setdefault(drive_id, parent_id)
