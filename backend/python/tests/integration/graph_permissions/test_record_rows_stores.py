"""Record rows on Neo4j and ArangoDB: the store's own listing and ``check_access`` give the oracle's documents
for every viewer of the generated worlds, and a hidden crowd under the viewer's granted containers changes no page.
CI: permission-conformance, graph shard 2 (a missing store fails the shard's no-skip check)."""

from __future__ import annotations

import os

import pytest

from tests.permissions.layers import arango_layer, neo4j_layer
from tests.support.record_rows_stores import prepare_layer, store_conformance

from .conftest import _neo4j_settings

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

SEEDS = [0, 1, 2, int(os.environ.get("RECORD_ROWS_SEED") or os.environ.get("GITHUB_RUN_ID") or 3)]


async def test_rows_on_store_neo4j(neo4j_provider: object) -> None:
    layer = neo4j_layer(neo4j_provider, _neo4j_settings())
    prepare_layer(layer, org_app_links=True)
    stats = await store_conformance(neo4j_provider, layer, SEEDS)
    assert stats["checked"] > 0, stats


async def test_rows_on_store_arango(arango_provider: object, arango_settings: dict) -> None:
    layer = arango_layer(arango_provider, arango_settings)
    prepare_layer(layer, org_app_links=True)
    stats = await store_conformance(arango_provider, layer, SEEDS)
    assert stats["checked"] > 0, stats
