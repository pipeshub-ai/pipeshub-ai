"""A connector's access limit flips null -> CREATOR -> ORG -> null -> CREATOR in place on PostgreSQL, with the connector served
from kg (copied, stamped and promoted) and the projection never drained after a flip (the worst case: the restamp not landed
yet), then again drained. After each flip the access check equals the oracle on every viewer x node pair, the search access
list names no record of a limited connector the oracle denies, and entity search reaches the limited connector as its limit says.
A limit of NONE admits nobody, the creator included.
(Neo4j and ArangoDB: ``tests/permissions/test_access_limit_flip.py``.)"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import AccessLimit
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.core.org_context import for_org
from app.services.graph_db.postgres.kg.drainer import drain_org
from tests.permissions.graph import Namespace, compile_world
from tests.permissions.limit_reach import org_apps
from tests.permissions.test_access_limit_flip import (
    STEPS,
    at_step,
    flip_world,
    nobody_findings,
    step_findings,
)

from .test_conformance import PgLayer, _hex, _props
from .test_kg_read import KgLayer, _admin

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import AccessCheck

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800)]


class _Hexed:
    """The provider as the flip steps ask it, under the world's hexed org (the store's org id): the caller binds that org once
    (``step_findings(..., bound_org=org)``), so these calls bind none of their own."""

    def __init__(self, provider, org: str) -> None:
        self._p, self._org = provider, org

    async def check_access(self, user: str, _org: str, **kw: object) -> AccessCheck:
        return await self._p.check_access(user, self._org, **kw)

    async def get_accessible_virtual_record_ids(self, user: str, _org: str, **kw: object) -> dict[str, str]:
        return await self._p.get_accessible_virtual_record_ids(user, self._org, **kw)

    async def get_entity_access_context(self, user: str, _org: str) -> dict | None:
        return await self._p.get_entity_access_context(user, self._org)


@pytest.mark.parametrize("drained", [False, True], ids=["projection-stale", "projection-drained"])
async def test_flipping_the_limit_is_seen_at_once_when_kg_serves_the_connector(pg_provider, pg_db, drained: bool) -> None:
    base = flip_world()
    layer = KgLayer(pg_provider, pg_db)
    try:
        await layer.preload([base])
        assert layer.promoted["promoted"], "no connector was promoted: kg never served the check"
        prefix = layer._prefix[base]
        ns = Namespace(prefix)
        org = _hex(ns.org)
        found: list[str] = []
        for i, (limit, model) in enumerate(STEPS):
            fields = _props({"accessLimit": limit, "permissionModel": model})
            await _admin("UPDATE graph.nodes SET doc = (doc - 'accessLimit' - 'permissionModel') || $3::jsonb WHERE org_id = $1 AND coll = 'apps' AND id = $2",
                         org, ns.id("A"), json.dumps(fields))
            if drained:
                await drain_org(pg_db, org)
            world = at_step(base, limit, model)
            graph = compile_world(world, prefix)
            found += [f"postgres step {i} ({limit}): {b}" for b in await step_findings(_Hexed(pg_provider, org), world, graph, ns, bound_org=org)]
        assert not found, "\n".join(found[:40])
    finally:
        await layer.release(list(layer._prefix))


async def test_limit_none_lets_nobody_read_and_nobody_list(pg_provider, pg_db) -> None:
    base = flip_world()
    layer = PgLayer(pg_provider, pg_db)
    try:
        await layer.preload([base])
        ns = await layer._ns(base)
        graph = compile_world(base, layer._prefix[base])
        org = _hex(ns.org)
        app, creator = ns.id("A"), base.node("A").created_by

        async def team(user: str) -> list[str]:
            return [a["_key"] for a in await pg_provider.get_user_apps(user)]     # the gate alone, as the access check asks it

        with for_org(org, job="access-limit-none"):
            await pg_provider.batch_create_edges(
                [{"from_id": org, "from_collection": "organizations", "to_id": a, "to_collection": "apps"}
                 for a in org_apps(graph, ns)], "orgAppRelation")
            before = await nobody_findings(pg_provider, base, graph, ns, team, org=org)
            assert any(f.startswith(f"check {creator}") for f in before), \
                "the control read nothing, so an empty answer would prove nothing"

            processor = DataSourceEntitiesProcessor(MagicMock(), GraphDataStore(MagicMock(), pg_provider), AsyncMock())
            processor.org_id = org
            with patch("app.connectors.core.base.data_processor.data_source_entities_processor"
                       ".notify_connector_permissions_changed", new=AsyncMock()):
                await processor.set_access_limit(app, AccessLimit.NONE)

            found = await nobody_findings(pg_provider, base, graph, ns, team, org=org)
            assert not found, "\n".join(found[:20])
            admin, _ = await pg_provider.get_filtered_connector_instances(
                "apps", "orgAppRelation", org, ns.id(creator), limit=10000, is_admin=True, apply_access_limit=False)
            assert app in {a["_key"] for a in admin}, "an admin lost the connector"
    finally:
        await layer.release([base])
