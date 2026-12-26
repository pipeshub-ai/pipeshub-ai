"""``stale_record_writes_contract`` against a real Neo4j and a real ArangoDB.

Requires the graph stack from
deployment/docker-compose/integration/docker-compose.integration.graph-db.yml (NEO4J_IT_URI,
NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD; the defaults match it).
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import httpx
import pytest
from neo4j.exceptions import TransientError

from app.services.graph_db.arango.arango_http_client import ArangoQueryError
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from tests.integration.graph_db.stale_record_writes_contract import (
    logger,
    test_a_record_read_before_a_replace_keeps_the_new_content_fields,  # noqa: F401 -- collected here
    test_a_row_read_for_a_save_cannot_be_changed_before_the_commit,  # noqa: F401
    test_a_save_takes_nothing_from_the_row_of_another_org,  # noqa: F401
    test_a_save_that_cannot_keep_the_stored_content_fails_and_writes_nothing,  # noqa: F401
    test_a_save_that_loses_a_write_conflict_is_run_again,  # noqa: F401
)
from tests.integration.real_graph import (
    ARANGO_PASSWORD,
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.support import it_backends

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.timeout(300)]


@pytest.fixture(scope="module")
def arango_database() -> Iterator[str]:
    """A database of this run's own: each edition has its own schema, and two runs must not share one.

    Only a test that opens ArangoDB may ask for it. The Neo4j job sets ARANGO_IT_URL too but runs no
    ArangoDB, so a delete there would fail.
    """
    name = f"stale_record_writes_{uuid.uuid4().hex[:8]}"
    yield name
    url = it_backends.configured("ARANGO_IT_URL")
    if url:
        httpx.delete(f"{url}/_db/_system/_api/database/{name}", auth=("root", ARANGO_PASSWORD), timeout=60)


@pytest.fixture(params=["neo4j", "arango"])
async def graph(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[object]:
    try:
        provider = (
            await connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
            else await connect_arango(logger, request.getfixturevalue("arango_database"))
        )
    except Exception as e:
        backend_unavailable(request.param, e)
    yield provider
    await provider.disconnect()


@pytest.fixture
def org_id() -> str:
    return uuid.uuid4().hex[:24]


@pytest.fixture
def write_conflict(graph: object) -> Callable[[], Exception]:
    if isinstance(graph, ArangoHTTPProvider):
        return lambda: ArangoQueryError("AQL", 409, '{"errorNum": 1200, "errorMessage": "write-write conflict"}')
    return lambda: TransientError("Neo.TransientError.Transaction.DeadlockDetected: deadlock detected")
