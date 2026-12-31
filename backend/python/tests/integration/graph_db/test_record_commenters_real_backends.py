"""Against real servers: the commenters-only write replaces a record's COMMENTED_BY edges and commenterCount and keeps
every other person edge, on Neo4j 5.26 and ArangoDB 3.12 (PostgreSQL: ``postgres/test_record_commenters_pg.py``).

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && pytest tests/integration/graph_db/test_record_commenters_real_backends.py -m integration
"""
from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames
from tests.integration.graph_db.record_commenters_support import (
    check_commenters_only_write,
    check_commenters_partial_marks,
    users,
)
from tests.integration.graph_db.test_record_graph_write_concurrency import (
    _open_arango,
    _open_neo4j,
)
from tests.integration.graph_db.test_record_people_real_backends import (
    _cleanup,
    _edges,
)
from tests.support import it_backends

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

_ENDPOINTS = {"arango": "ARANGO_IT_URL", "neo4j": "NEO4J_IT_URI"}


@pytest.fixture(params=["arango", "neo4j"])
async def backend(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, str]]:
    try:
        provider = await (_open_arango() if request.param == "arango" else _open_neo4j(monkeypatch, explicit=False))
    except pytest.skip.Exception:
        raise
    except Exception as exc:
        it_backends.unavailable(_ENDPOINTS[request.param], exc)
    org = f"org-it-{uuid.uuid4().hex[:10]}"
    try:
        yield provider, org
    finally:
        await _cleanup(provider, org)


async def test_a_commenters_only_write_replaces_commenters_and_keeps_every_other_person_edge(
    backend: tuple[Any, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, org = backend
    await provider.ensure_schema()
    await provider.batch_upsert_nodes(
        [{"id": org, "accountType": "enterprise", "isActive": True}], CollectionNames.ORGS.value,
    )
    await provider.batch_upsert_nodes([{k: v for k, v in u.items() if k != "_key"} for u in users(org)],
                                      CollectionNames.USERS.value)
    await check_commenters_only_write(provider, org, lambda rid: _edges(provider, rid), monkeypatch)


async def test_the_commenters_partial_mark_is_set_kept_and_settled(
    backend: tuple[Any, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, org = backend
    await provider.ensure_schema()
    await provider.batch_upsert_nodes(
        [{"id": org, "accountType": "enterprise", "isActive": True}], CollectionNames.ORGS.value,
    )
    await provider.batch_upsert_nodes([{k: v for k, v in u.items() if k != "_key"} for u in users(org)],
                                      CollectionNames.USERS.value)
    await check_commenters_partial_marks(provider, org, monkeypatch)
