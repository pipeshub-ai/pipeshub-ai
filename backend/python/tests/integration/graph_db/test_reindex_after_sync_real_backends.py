"""``legacy_page_reindex_contract`` and ``drive_reindex_after_sync_contract`` on Neo4j and ArangoDB; the PostgreSQL twin is
``postgres/test_reindex_after_sync_pg.py``. Runs in backend-matrix on both graph jobs.
Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD."""

from __future__ import annotations

import contextlib
import logging
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING

import httpx
import pytest

from tests.integration.graph_db.drive_reindex_after_sync_contract import (
    DRIVE_SCENARIOS,
)
from tests.integration.graph_db.dropbox_reindex_after_sync_contract import (
    DROPBOX_SCENARIOS,
)
from tests.integration.graph_db.legacy_page_reindex_contract import SCENARIOS
from tests.integration.real_graph import (
    ARANGO_PASSWORD,
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.support import it_backends

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

logger = logging.getLogger("legacy-page-reindex-it")


@pytest.fixture(scope="module")
def arango_database() -> Iterator[SimpleNamespace]:
    """A database of this run's own: two checkouts have different schemas, and two runs must not share one. An ArangoDB
    case marks it ``created``: a run of the Neo4j cases alone never calls ArangoDB."""
    database = SimpleNamespace(name=f"reindex_after_sync_{uuid.uuid4().hex[:8]}", created=False)
    yield database
    url = it_backends.configured("ARANGO_IT_URL")
    if database.created and url:
        httpx.delete(
            f"{url}/_db/_system/_api/database/{database.name}", auth=("root", ARANGO_PASSWORD), timeout=60,
        ).raise_for_status()


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[IGraphDBProvider]:
    try:
        if request.param == "neo4j":
            provider = await connect_neo4j(logger, monkeypatch)
        else:
            database = request.getfixturevalue("arango_database")
            provider = await connect_arango(logger, database.name)
            database.created = True
    except Exception as exc:
        backend_unavailable(request.param, exc)
    try:
        yield provider
    finally:
        with contextlib.suppress(Exception):
            await provider.disconnect()


@pytest.mark.parametrize("scenario", SCENARIOS + DRIVE_SCENARIOS + DROPBOX_SCENARIOS, ids=lambda s: s.__name__)
async def test_reindex_after_sync(graph: IGraphDBProvider, scenario: Callable) -> None:
    await scenario(graph)
