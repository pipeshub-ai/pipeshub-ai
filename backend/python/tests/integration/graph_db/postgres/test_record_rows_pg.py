"""Record rows on PostgreSQL: the store's own listing and ``check_access`` give the oracle's documents for every viewer of
the generated worlds, and a hidden crowd under the viewer's granted containers changes no page (the twin of
``graph_permissions/test_record_rows_stores.py``). CI: pg-runtime."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames
from tests.permissions.graph import Namespace, compile_world
from tests.permissions.layers import world_org
from tests.support.record_rows_stores import SEEDS, store_ask, store_conformance
from tests.support.record_rows_world import enrich

from .test_conformance import PgLayer, _hex

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.services.graph_db.postgres.provider import PostgresGraphProvider
    from tests.permissions.graph import Graph
    from tests.permissions.model import World

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]


def _stored(ns: Namespace) -> Namespace:
    """``ns`` with its org as this store names it."""
    out = Namespace(ns.prefix)
    out.org = _hex(ns.org)
    return out


class RowsLayer(PgLayer):
    """A world with the rows' content fields and the org→app links a real install has."""

    def shape(self, graph: Graph) -> Graph:
        return enrich(super().shape(graph))

    async def preload(self, worlds: Iterable[World]) -> None:
        fresh = [w for w in dict.fromkeys(worlds) if w not in self._prefix]
        await super().preload(fresh)
        for world in fresh:
            ns = await self._ns(world)
            org = _hex(ns.org)
            links = [{"from_id": org, "from_collection": CollectionNames.ORGS.value, "to_id": n["id"],
                      "to_collection": CollectionNames.APPS.value, "createdAtTimestamp": 1}
                     for n in compile_world(world, ns.prefix)["nodes"] if n["kind"] == "App" and n["props"].get("orgId") == ns.org]
            with world_org(_stored(ns)):
                await self._provider.batch_create_edges(links, CollectionNames.ORG_APP_RELATION.value)


async def _ask(provider: PostgresGraphProvider, ns: Namespace, user: str, body: dict[str, Any]) -> list[dict[str, Any]]:
    return await store_ask(provider, _stored(ns), user, body)


async def test_rows_on_store_postgres(pg_service_provider: PostgresGraphProvider, pg_db: object) -> None:
    layer = RowsLayer(pg_service_provider, pg_db)
    try:
        await store_conformance(pg_service_provider, layer, SEEDS, ask=_ask)
    finally:
        await layer.release(list(layer._prefix))
