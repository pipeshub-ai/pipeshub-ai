"""The release of an abandoned virtual record on a real Neo4j and a real ArangoDB (cases in ``vrid_mapping_release_cases.py``)."""
from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.graph_db import vrid_mapping_release_cases as cases
from tests.support import it_backends

pytestmark = pytest.mark.integration

NEO4J_PASSWORD = os.environ.get("NEO4J_IT_PASSWORD", "ensure-it-pass")
ARANGO_PASSWORD = os.environ.get("ARANGO_IT_PASSWORD", "ensure-it-pass")
_logger = logging.getLogger("vrid-release-it")


@pytest.fixture(autouse=True)
def _loose_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")


@pytest.fixture
async def neo4j(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Neo4jProvider]:
    uri = it_backends.endpoint("NEO4J_IT_URI")
    monkeypatch.setenv("NEO4J_URI", uri)
    monkeypatch.setenv("NEO4J_USERNAME", "neo4j")
    monkeypatch.setenv("NEO4J_PASSWORD", NEO4J_PASSWORD)
    monkeypatch.setenv("NEO4J_DATABASE", "neo4j")
    provider = Neo4jProvider(_logger, AsyncMock())
    if not await provider.connect():
        it_backends.unavailable("NEO4J_IT_URI", "connect() returned False")
    # The constraint the mapping rows are created under: a fresh store has none until the schema is built.
    assert await provider.ensure_schema()
    yield provider
    await provider.client.execute_query(
        "MATCH (n) WHERE n.orgId STARTS WITH $org DETACH DELETE n", parameters={"org": cases.ORG}
    )
    await provider.disconnect()


@pytest.fixture
async def arango() -> AsyncIterator[ArangoHTTPProvider]:
    url = it_backends.endpoint("ARANGO_IT_URL")
    config = AsyncMock()
    config.get_config = AsyncMock(return_value={"url": url, "username": "root", "password": ARANGO_PASSWORD, "db": "ensure_it"})
    provider = ArangoHTTPProvider(_logger, config)
    if not await provider.connect():
        it_backends.unavailable("ARANGO_IT_URL", "connect() returned False")
    # The collections (and stageStates, which the release reads) a fresh database does not have yet.
    assert await provider.ensure_schema()
    client = provider.http_client
    yield provider
    for collection in (CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value, CollectionNames.RECORDS.value):
        await client.execute_aql(
            "FOR d IN @@c FILTER STARTS_WITH(d.orgId, @org) REMOVE d IN @@c", {"@c": collection, "org": cases.ORG}
        )
    await provider.disconnect()


@pytest.fixture(params=["neo4j", "arango"])
def provider(request: pytest.FixtureRequest):  # noqa: ANN201
    return request.getfixturevalue(request.param)


async def test_an_abandoned_mapping_row_is_removed(provider) -> None:  # noqa: ANN001
    await cases.an_abandoned_mapping_row_is_removed(provider, cases.unscoped)


async def test_removing_by_a_key_field_is_refused(provider) -> None:  # noqa: ANN001
    await cases.removing_by_a_key_field_is_refused(provider, cases.unscoped)


async def test_release_of_an_abandoned_copy_leaves_nothing(provider, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    await cases.the_release_of_an_abandoned_copy_leaves_nothing(provider, cases.unscoped, monkeypatch)


async def test_a_failed_purge_leaves_a_tombstone(provider) -> None:  # noqa: ANN001
    await cases.a_failed_purge_leaves_a_tombstone(provider, cases.unscoped)
