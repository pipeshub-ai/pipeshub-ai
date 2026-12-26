"""Before a full sync lifts a connector's licence access limit: whether any stored access was kept without being read.

A full sync keeps what it could not read (a refused member list, a suspended account's files, a drive that answered an
error), so a failed call takes nothing away. No permission is written while a connector is limited, so what is stored
is confirmed with the source only by a read in this sync. The limit stays while one node keeps access that was not read:

* a user group, role or record group this sync saw but did not write a full member or grant list for, that still has
  members or grants;
* a record noted kept (``note_kept_records``) that no write of this sync gave a full list of grants, unless nobody reads it.

What was emptied, removed or closed gives nobody access, so it never holds the limit. A caller that did confirm the
access of what it keeps says so (``access_read=True``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.models.entities import AccessRule
from app.services.graph_db.common.full_sync_unlink import _fields_by_key
from app.services.graph_db.conditions import EdgeSpec

if TYPE_CHECKING:
    from app.connectors.core.sync.full_sync_coverage import FullSyncSeen
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

_RECORDS = CollectionNames.RECORDS.value
_HOLDERS = (CollectionNames.GROUPS.value, CollectionNames.ROLES.value, CollectionNames.RECORD_GROUPS.value)
_GRANTED = (EdgeSpec(CollectionNames.PERMISSION.value, "in"),)
_INHERITS = (EdgeSpec(CollectionNames.INHERIT_PERMISSIONS.value, "out"),)
_BATCH = 1000


async def access_kept_unread(graph: IGraphDBProvider, seen: FullSyncSeen) -> list[str]:
    """Some of the nodes (``collection/key``) whose stored access this full sync kept without reading it: those of the
    first batch that has any, so an empty list means there are none. A read that fails raises."""
    for collection in (*_HOLDERS, _RECORDS):
        kept = seen.kept_records if collection == _RECORDS else seen.by_collection[collection]
        keys = sorted(key for key in kept if (collection, key) not in seen.access_read)
        for start in range(0, len(keys), _BATCH):
            batch = keys[start:start + _BATCH]
            held = await graph.keys_with_edges(collection, batch, match=_GRANTED)
            if collection == _RECORDS:
                held = held | await _inheriting(graph, [key for key in batch if key not in held])
            if held:
                return [f"{collection}/{key}" for key in sorted(held)]
    return []


async def _inheriting(graph: IGraphDBProvider, keys: list[str]) -> set[str]:
    """Those of ``keys`` (records with no grant of their own) that others read through what they are filed under. One
    stored ``RESTRICTED`` needs a grant of its own, so without one nobody reads it."""
    inherits = await graph.keys_with_edges(_RECORDS, keys, match=_INHERITS) if keys else set()
    if not inherits:
        return set()
    rules = await _fields_by_key(graph, _RECORDS, sorted(inherits), ("accessRule",), None)
    return {key for key in inherits if (rules.get(key) or {}).get("accessRule") != AccessRule.RESTRICTED.value}
