"""Before a full sync lifts a connector's licence access limit: whether any stored access was kept without being read.

A full sync keeps what it could not read (a refused member list, a suspended account's files, a drive that answered an
error), so a failed call takes nothing away. No permission is written while a connector is limited, so what is stored
is confirmed with the source only by a read in this sync. Every node this sync saw holds the limit while it gives
anyone access, unless the processor noted that this sync confirmed it:

* its whole list of members or grants was read and written (``ACCESS_READ``): it never holds;
* a record written without that list, or read through what it is filed under (``ACCESS_PLACED``): what it inherits there
  is confirmed, so it holds only while it has a grant of its own (unless settled another way, ``GRANTS_READ``) or a
  share into another record group;
* a record group written without its grants: the same, for where it is placed;
* anything else, noted kept or not, holds while it has a member or grant, or inherits from anything.

So a connector that keeps something and says nothing keeps the limit. What was emptied, removed or closed gives nobody
access, so it never holds the limit.

shortcut: one full sync has to confirm everything (``FullSyncSeen`` lives for one sync), so where a rate limit outlasts the
client's retries in every sync, the limit stays. Go on in the same run after a wait if a large connector is seen to keep it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.sync.shares_outside_window import shares_of
from app.models.entities import AccessRule
from app.services.graph_db.common.full_sync_unlink import _fields_by_key
from app.services.graph_db.conditions import EdgeSpec

if TYPE_CHECKING:
    from app.connectors.core.sync.full_sync_coverage import FullSyncSeen
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

_RECORDS = CollectionNames.RECORDS.value
_RECORD_GROUPS = CollectionNames.RECORD_GROUPS.value
_HOLDERS = (CollectionNames.GROUPS.value, CollectionNames.ROLES.value, _RECORD_GROUPS)
_GRANTED = (EdgeSpec(CollectionNames.PERMISSION.value, "in"),)
_INHERITS = (EdgeSpec(CollectionNames.INHERIT_PERMISSIONS.value, "out"),)
_BATCH = 1000


async def access_kept_unread(
    graph: IGraphDBProvider, seen: FullSyncSeen, *, settles_shares: bool = False,
) -> dict[str, list[str]]:
    """Collection -> the nodes whose stored access this full sync kept without reading it; empty when there are none.
    ``settles_shares``: a record's shares into other record groups are settled next (``settle_shares_outside_window``), so they do not
    hold the limit here. A read that fails raises."""
    held: dict[str, list[str]] = {}
    for collection in (*_HOLDERS, _RECORDS):
        keys = sorted(key for key in seen.by_collection[collection] if (collection, key) not in seen.access_read)
        for start in range(0, len(keys), _BATCH):
            batch = keys[start:start + _BATCH]
            unread = [key for key in batch if collection != _RECORDS or key not in seen.grants_read]
            found = await graph.keys_with_edges(collection, unread, match=_GRANTED) if unread else set()
            if collection in (_RECORDS, _RECORD_GROUPS):
                found = found | await _open(graph, collection, await _inheriting(
                    graph, collection, [key for key in batch if key not in found], seen, settles_shares=settles_shares))
            if found:
                held.setdefault(collection, []).extend(sorted(found))
    return held


async def _inheriting(
    graph: IGraphDBProvider, collection: str, keys: list[str], seen: FullSyncSeen, *, settles_shares: bool,
) -> set[str]:
    """Those of ``keys`` (records or record groups with no grant of their own) that inherit from something this sync did not confirm."""
    placed = {key for key in keys if seen.placed(key)}
    unread = [key for key in keys if key not in placed]
    inherits = await graph.keys_with_edges(collection, unread, match=_INHERITS) if unread else set()
    if placed and collection == _RECORDS and not settles_shares:
        inherits = inherits | set(await shares_of(graph, sorted(placed)))
    return inherits


async def _open(graph: IGraphDBProvider, collection: str, keys: set[str]) -> set[str]:
    """Those of ``keys`` (nodes with no grant of their own) that others read through what they inherit from. One
    stored ``RESTRICTED`` needs a grant of its own, so without one nobody reads it."""
    if not keys:
        return set()
    rules = await _fields_by_key(graph, collection, sorted(keys), ("accessRule",), None)
    return {key for key in keys if (rules.get(key) or {}).get("accessRule") != AccessRule.RESTRICTED.value}
