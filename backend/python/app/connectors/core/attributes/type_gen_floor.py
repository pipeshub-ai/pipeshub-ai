"""A connector scope's type generation floor, kept as one sync point in the graph store beside the scope's records.

The catalog pointer, which holds the scope's ``type_gen``, lives in the config store; the stamps its writers put on
records live in the graph store. A floor in the config store would be lost in the same wipe as the pointer, so it is
kept here, where it is lost only with the records: the point is stored with ``keepOnFullSync`` (a full sync's
preparation spares it) and names its connector, so deleting the connector removes it with the records.

Stored as ``{"floor": <int>}``. ``raise_to`` creates it if absent, then compare-and-sets it upward, so two writers never
lower it; no new provider method, schema or migration.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Protocol

from app.connectors.core.base.sync_point.sync_point import SyncDataPointType, SyncPoint
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from app.connectors.core.base.data_store.data_store import DataStoreProvider

logger = logging.getLogger(__name__)

#: The sync point's key under the connector's records sync points.
FLOOR_KEY = "attributeTypeGenFloor"
FLOOR_FIELD = "floor"
#: Compare-and-set rounds before a raise gives up to writers that keep moving the floor.
MAX_RAISE_ATTEMPTS = 8


class TypeGenFloorConflict(RuntimeError):
    """Other writers kept moving the floor; the save that asked fails and its run goes on without values."""


class _Points(Protocol):
    async def read_sync_point(self, sync_point_key: str) -> dict[str, Any]: ...

    async def create_sync_point_if_absent(self, sync_point_key: str, sync_point_data: dict[str, Any]) -> bool: ...

    async def update_sync_point_if(self, sync_point_key: str, expected: dict[str, Any],
                                   sync_point_data: dict[str, Any]) -> bool: ...


def _floor_of(point: dict[str, Any]) -> int | None:
    value = point.get(FLOOR_FIELD)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


class SyncPointTypeGenFloor:
    """``catalog_store.TypeGenFloor`` on a connector's sync points. A read or write the store did not serve raises."""

    def __init__(self, points: _Points, connector_id: str) -> None:
        self._points = points
        self._connector_id = connector_id

    async def read(self) -> int | None:
        # ``read_sync_point`` raises on a store failure: an outage must not read as a scope that never had a floor.
        return _floor_of(await self._points.read_sync_point(FLOOR_KEY))

    async def raise_to(self, count: int) -> None:
        data = {FLOOR_FIELD: count, "keepOnFullSync": True}
        for _ in range(MAX_RAISE_ATTEMPTS):
            if await self._points.create_sync_point_if_absent(FLOOR_KEY, data):
                log_event(logger, "attributes.type_gen_floor.created", level=logging.DEBUG,
                          connector_id=self._connector_id, floor=count)
                return
            point = await self._points.read_sync_point(FLOOR_KEY)
            held = point.get(FLOOR_FIELD)
            if _floor_of(point) is not None and held >= count:
                return
            # ``held`` as stored (None for a point without one): the swap applies only over what was read.
            if await self._points.update_sync_point_if(FLOOR_KEY, {FLOOR_FIELD: held}, data):
                log_event(logger, "attributes.type_gen_floor.raised", level=logging.DEBUG,
                          connector_id=self._connector_id, floor=count)
                return
        raise TypeGenFloorConflict(f"type_gen floor of connector {self._connector_id}: kept changing")


def type_gen_floor(data_store_provider: DataStoreProvider, connector_id: str, org_id: str) -> SyncPointTypeGenFloor:
    """The floor of ``connector_id``'s catalog scope, for ``AttributeKit.register`` and ``restrict_stored``."""
    return SyncPointTypeGenFloor(
        SyncPoint(connector_id, org_id, SyncDataPointType.RECORDS, data_store_provider), connector_id)
