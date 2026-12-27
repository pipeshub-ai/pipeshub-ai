"""Take back the index of records an indexing filter change now leaves out.

A save that turns a record AUTO_INDEX_OFF normally keeps a stored outcome: the connector's status applies only to what
is not indexed yet. After an admin changed the indexing filters (the app node carries ``indexingFiltersChangedAt``),
a record indexed before that change is de-indexed instead: the save writes AUTO_INDEX_OFF and a ``deindexRecord``
event removes its vectors and stored content (see the record events handler). The record keeps its virtual record id
until that handler detaches it, so a lost event is retried by the next sync, which finds the record AUTO_INDEX_OFF
with an id still set.

Never in manual mode (a user indexes by hand there), and never for a record indexed after the change.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import (
    CollectionNames,
    EventTypes,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.registry.filters import FilterCollection, IndexingFilterKey
from app.services.janitor.switches import INDEXING_OFF_DEINDEX, load_switches
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Iterable
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.models.entities import Record
    from app.models.permission import Permission
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

_OFF = ProgressStatus.AUTO_INDEX_OFF.value


@dataclass
class DeindexScope:
    """The records of one write that may be de-indexed, and what the write decided."""

    dry_run: bool
    eligible: set[tuple[str, str]]          # (connector id, external record id)
    events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    would: int = 0

    def applies(self, record: Record, stored_status: str | None, stored_vrid: str | None, *,
                indexed_statuses: frozenset[str]) -> bool:
        """Whether this save de-indexes ``record``: it turns AUTO_INDEX_OFF over a stored index (or over one a lost
        event left behind)."""
        if record.indexing_status != _OFF or record.is_placeholder:
            return False
        if (record.connector_id, record.external_record_id) not in self.eligible:
            return False
        return stored_status in indexed_statuses or (stored_status == _OFF and bool(stored_vrid))

    def add(self, record: Record, vrid: str | None) -> None:
        self.events.append((record.id, {
            "eventType": EventTypes.DEINDEX_RECORD.value,
            "timestamp": get_epoch_timestamp_in_ms(),
            "payload": {
                "orgId": record.org_id,
                "connectorId": record.connector_id,
                "recordId": record.id,
                "virtualRecordId": vrid,
            },
        }))


async def manual_indexing_on(config_service: ConfigurationService, connector_id: str) -> bool:
    """Raises when the config cannot be read: the caller then de-indexes nothing."""
    config = await config_service.get_config(
        f"/services/connectors/{connector_id}/config", default={}, raise_on_error=True
    )
    indexing = (((config or {}).get("filters") or {}).get("indexing") or {}).get("values") or {}
    return FilterCollection.from_dict(indexing).is_enabled(IndexingFilterKey.ENABLE_MANUAL_SYNC, default=False)


async def load_deindex_scope(
    graph: IGraphDBProvider | None,
    config_service: ConfigurationService,
    batch: Iterable[tuple[Record, list[Permission]]],
    logger: Logger,
) -> DeindexScope | None:
    """The scope for one slice of a sync write; None (nothing read) when no record of it turns AUTO_INDEX_OFF."""
    wanted: dict[str, list[str]] = {}
    for record, _ in batch:
        if (record.indexing_status == _OFF and not record.is_placeholder and record.origin != OriginTypes.UPLOAD
                and record.connector_id and record.external_record_id):
            wanted.setdefault(record.connector_id, []).append(record.external_record_id)
    if not wanted or graph is None:
        return None
    try:
        changed_at: dict[str, int] = {}
        for connector_id in wanted:
            app = await graph.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True) or {}
            stamp = app.get(ConnectorStateKeys.INDEXING_FILTERS_CHANGED_AT)
            if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
                changed_at[connector_id] = int(stamp)
        if not changed_at:
            return None
        switches = await load_switches(config_service, INDEXING_OFF_DEINDEX, logger)
        if not switches["enabled"]:
            return None
        for connector_id in list(changed_at):
            if await manual_indexing_on(config_service, connector_id):
                del changed_at[connector_id]
        external_ids = sorted({e for c in changed_at for e in wanted[c]})
        if not external_ids:
            return None
        rows = await graph.get_nodes_by_field_in(
            CollectionNames.RECORDS.value, "externalRecordId", external_ids,
            return_fields=["connectorId", "externalRecordId", "lastIndexTimestamp"], raise_on_error=True,
        )
    except Exception as exc:
        logger.warning("Indexing filter change: could not read what to de-index; nothing is de-indexed now: %s", exc)
        return None
    eligible = {
        (row.get("connectorId"), row.get("externalRecordId"))
        for row in rows or []
        if row.get("connectorId") in changed_at
        and (row.get("lastIndexTimestamp") or 0) < changed_at[row["connectorId"]]
    }
    return DeindexScope(dry_run=bool(switches["dryRun"]), eligible=eligible) if eligible else None
