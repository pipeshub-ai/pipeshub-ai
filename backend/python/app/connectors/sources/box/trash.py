"""Whether Box holds an item in the trash, from what Box documents.

An item's ``item_status`` is ``active``, ``trashed`` (moved to the trash) or ``deleted`` (permanently deleted)
(Box OpenAPI ``File.item_status``, ``Folder.item_status``). A read of a trashed item answers 404, which Box documents only
as "not found, or the user does not have access" (``GET /files/{file_id}``): the item's own trash read
(``GET /files/{file_id}/trash``, ``GET /folders/{folder_id}/trash``) tells the trash from the rest. It answers 404 for
an item whose parent folder, not the item, was trashed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from app.sources.external.box.box import BoxDataSource

GONE_STATUSES = frozenset({"trashed", "deleted"})
#: The fields a trash read asks for: only the one that says whether the item is there.
TRASH_FIELDS = "id,type,item_status"


def is_gone(entry: Mapping[str, Any] | None) -> bool:
    """Whether Box answered the item as trashed or permanently deleted."""
    return bool(entry) and entry.get("item_status") in GONE_STATUSES


async def in_trash(view: BoxDataSource, item_id: str, *, is_folder: bool,
                   to_dict: Callable[[Any], dict[str, Any]]) -> bool:
    """Whether ``view``'s account finds the item in its trash. Only asked after a 404: any answer but the item, trashed,
    reads as not in the trash."""
    response = await view.trashed_item_get(item_id, is_folder=is_folder, fields=TRASH_FIELDS)
    return bool(response.success) and is_gone(to_dict(response.data))
