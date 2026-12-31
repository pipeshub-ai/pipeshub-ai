"""The attribute catalog's type generation floor on every graph store, through the real ``SyncPoint`` and
``GraphDataStore``: it only rises, of many raisers the highest wins, a full sync's preparation keeps it, and a catalog
whose pointer was lost from the config store is rebuilt above it.

Used by the Neo4j and ArangoDB cases in ``test_type_gen_floor_real_backends.py`` and the PostgreSQL case in
``postgres/test_type_gen_floor.py``. Call inside the org's context.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from app.connectors.core.attributes.type_gen_floor import FLOOR_KEY, type_gen_floor
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.base.sync_point.sync_point import SyncDataPointType, SyncPoint
from app.modules.attributes import catalog_store as cs
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.definition import AttributeDefinition, AttributeType
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

SYNC_POINTS = "syncPoints"
NOW_S = 1_800_000_000
LOG = logging.getLogger("type-gen-floor-it")


def _floor(provider: IGraphDBProvider, org: str, connector: str):  # noqa: ANN202
    return type_gen_floor(GraphDataStore(LOG, provider), connector, org)


async def remove_floor(provider: IGraphDBProvider, org: str, connector: str) -> None:
    await provider.remove_sync_point(f"{org}/{connector}/{SyncDataPointType.RECORDS.value}/{FLOOR_KEY}", SYNC_POINTS)


async def assert_the_floor_only_rises_and_a_full_sync_keeps_it(provider: IGraphDBProvider, org: str, connector: str) -> None:
    floor = _floor(provider, org, connector)
    assert await floor.read() is None
    await floor.raise_to(10)
    assert await floor.read() == 10
    await floor.raise_to(5)
    assert await floor.read() == 10, "a raise to a lower number lowered the floor"
    await asyncio.gather(*(_floor(provider, org, connector).raise_to(n) for n in (40, 12, 33, 27, 19, 40, 11, 38)))
    assert await floor.read() == 40

    other = SyncPoint(connector, org, SyncDataPointType.RECORDS, GraphDataStore(LOG, provider))
    await other.update_sync_point("cursor", {"last_sync_time": 1})
    _deleted, ok = await provider.delete_sync_points_by_connector_id(connector)
    assert ok
    assert await floor.read() == 40, "a full sync's preparation deleted the floor"
    assert not await other.read_sync_point("cursor")


async def assert_a_first_raise_by_many_creates_one_floor_at_the_highest(
        provider: IGraphDBProvider, org: str, connector: str) -> None:
    await asyncio.gather(*(_floor(provider, org, connector).raise_to(n) for n in (7, 3, 9, 5)))
    assert await _floor(provider, org, connector).read() == 9


async def assert_a_catalog_rebuilt_in_the_same_second_is_above_the_floor(
        provider: IGraphDBProvider, org: str, connector: str) -> None:
    config = InMemoryConfigService()
    floor = _floor(provider, org, connector)
    store = GenerationalCatalogStore(config, clock=lambda: float(NOW_S))  # type: ignore[arg-type]

    def defs(t: AttributeType) -> list[AttributeDefinition]:
        return [AttributeDefinition(key=f"{connector}/points", label="points", type=t, connector_name="JIRA",
                                    connector_id=connector, values_chunk=1)]

    await store.save_scope(org, connector, defs(AttributeType.TEXT), floor=floor)
    await store.save_scope(org, connector, defs(AttributeType.NUMBER), floor=floor)
    held = await store.type_gen(org, connector)
    assert await floor.read() == held == NOW_S + 1
    for key in await config.list_keys_in_directory(f"{cs.V2_ROOT}/{org}/"):
        await config.delete_config(key)
    await store.save_scope(org, connector, defs(AttributeType.TEXT), floor=floor)
    rebuilt = await store.load_scope(org, connector)
    assert rebuilt and all(d.type_gen > held for d in rebuilt), rebuilt
    assert await floor.read() == await store.type_gen(org, connector)
