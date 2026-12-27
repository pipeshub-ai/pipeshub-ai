"""Before a full sync with a date window lifts a connector's licence access limit: the shares of the records it did not read.

A record older than the window keeps its links after a full sync, and the unlink already takes its direct grants
(``full_sync_unlink.unlink_missed``). What it keeps besides are the record groups it was shared into: an inherit edge
to a group other than the one it is filed in (a Slack file shared into a second channel). While the connector was
unlicensed, a share withdrawn at the source was not removed (``skips_permission_writes``), so one of those may be
stale, and lifting the limit would let that channel read the record again.

So each such share is checked with the source where the connector can (``current_shared_groups``), and every share it
does not confirm is dropped. A source that did not answer decides nothing: every share and the limit stay, and the
next full sync asks again. A record keeps what it inherits from the group it is filed in, which the sync read.

The same goes for a record the sync saw without reading where it is shared (one kept as stored, or whose answer left the
shares out). Without ``current_shared_groups`` such a record holds the limit instead (``access_kept_unread``).
"""

from __future__ import annotations

import inspect
import logging
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.common.full_sync_unlink import _fields_by_key, plan_missed
from app.services.graph_db.conditions import EdgeSpec
from app.services.permissions.structure_generation import note_structure_change
from app.utils import error_class

if TYPE_CHECKING:
    from app.connectors.core.base.connector.connector_service import BaseConnector
    from app.connectors.core.sync.full_sync_coverage import (
        FullSyncCoverage,
        FullSyncSeen,
    )
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

_RECORDS = CollectionNames.RECORDS.value
_GROUPS = CollectionNames.RECORD_GROUPS.value
_BATCH = 1000


async def shares_of(graph: IGraphDBProvider, record_keys: list[str]) -> dict[str, set[str]]:
    """Record key -> the record group keys it inherits from besides the one it is filed in."""
    shares: dict[str, set[str]] = {}
    for i in range(0, len(record_keys), _BATCH):
        batch = record_keys[i:i + _BATCH]
        inherits = await graph.edge_neighbors(
            _RECORDS, batch, match=EdgeSpec(CollectionNames.INHERIT_PERMISSIONS.value, "out", _GROUPS),
        )
        if not inherits:
            continue
        filed = await _fields_by_key(graph, _RECORDS, list(inherits), ("recordGroupId",), None)
        for key, others in inherits.items():
            home = (filed.get(key) or {}).get("recordGroupId")
            groups = {other.partition("/")[2] for other in others} - {home, ""}
            if groups:
                shares[key] = groups
    return shares


async def _confirmed(
    connector: BaseConnector, graph: IGraphDBProvider, shares: dict[str, set[str]],
) -> dict[str, set[str]]:
    """Of ``shares``, the ones the source still lists (``connector.current_shared_groups``). Without that hook there are
    none: every share is then dropped, which can hide a record from a channel but never shows it to one. A hook that
    fails raises: the source did not say."""
    hook = getattr(connector, "current_shared_groups", None)
    if not callable(hook):
        return {}
    records = await _fields_by_key(graph, _RECORDS, list(shares), ("externalRecordId",), None)
    group_keys = sorted({g for groups in shares.values() for g in groups})
    groups = await _fields_by_key(graph, _GROUPS, group_keys, ("externalGroupId",), None)
    by_external = {
        str(ext): key for key, fields in records.items() if (ext := fields.get("externalRecordId"))
    }
    answer = hook(list(by_external))
    listed: dict[str, Any] = (await answer if inspect.isawaitable(answer) else answer) or {}
    confirmed: dict[str, set[str]] = {}
    for external_id, external_groups in listed.items():
        key = by_external.get(str(external_id))
        if key is None or not isinstance(external_groups, (list, tuple, set, frozenset)):
            continue
        still = {str(g) for g in external_groups}
        confirmed[key] = {g for g in shares.get(key, ()) if (groups.get(g) or {}).get("externalGroupId") in still}
    return confirmed


def settles_shares(connector: BaseConnector) -> bool:
    """Whether the connector can ask the source where a record is shared now."""
    return callable(getattr(connector, "current_shared_groups", None))


async def settle_shares_outside_window(
    connector: BaseConnector,
    connector_id: str,
    graph: IGraphDBProvider,
    seen: FullSyncSeen,
    coverage: FullSyncCoverage,
    logger: logging.Logger,
) -> bool:
    """Drop every share this full sync did not read (of a record outside its window, or one it saw without its shares)
    that the source does not confirm now. True when each was confirmed or dropped; False leaves the limit on."""
    unread = sorted(k for k in seen.by_collection[_RECORDS] if (_RECORDS, k) not in seen.access_read) \
        if settles_shares(connector) else []
    if coverage.window_start_ms is None and not unread:
        return True
    try:
        outside: set[str] = set()
        if coverage.window_start_ms is not None:
            _, outside, _ = await plan_missed(
                graph, connector_id, seen.by_collection, coverage.window_start_ms, coverage.windowed_group_types,
            )
        shares = await shares_of(
            graph, [*unread, *(k for c, _, k in (n.partition("/") for n in outside) if c == _RECORDS)])
        if not shares:
            return True
        try:
            confirmed = await _confirmed(connector, graph, shares)
        except Exception as e:
            error_class.log_failure(logger, "sync_step.failed", e, level=logging.WARNING, step="reread_shares")
            return False  # nothing was dropped
        dropped = 0
        for key, groups in shares.items():
            for group in sorted(groups - confirmed.get(key, set())):
                # The hierarchy edge first: search admits along it, so a share left with only that edge admits nothing.
                await graph.delete_edge(group, _GROUPS, key, _RECORDS, CollectionNames.NODE_RELATIONS.value)
                await graph.delete_edge(key, _RECORDS, group, _GROUPS, CollectionNames.INHERIT_PERMISSIONS.value)
                await graph.delete_edge(key, _RECORDS, group, _GROUPS, CollectionNames.BELONGS_TO.value)
                dropped += 1
    except Exception as e:
        error_class.log_failure(logger, "sync_step.failed", e, level=logging.ERROR, step="settle_shares_outside_window")
        await note_structure_change(graph, connector_id, logger)  # part of it may have run
        return False
    kept = sum(len(groups) for groups in confirmed.values())
    if dropped:
        await note_structure_change(graph, connector_id, logger)
    logger.info(
        "Shares the full sync did not read: %d confirmed with the source, %d dropped", kept, dropped,
        extra={"records": len(shares)},
    )
    return True
