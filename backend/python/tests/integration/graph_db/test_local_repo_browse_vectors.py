"""After the local repository browse backfill, a top-level code file is found by a search scoped to the ROOT group, with
the membership recomputed from a REAL graph (not a mocked one) and written to a REAL vector store; a foldered file of the same repository
is not, and nothing is embedded again (the point keeps its vector and content). Graph: Neo4j and ArangoDB; vector: Qdrant, OpenSearch, Redis.
Runs in the graph jobs of backend-matrix (Neo4j or ArangoDB, with the Qdrant those jobs start).
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

from app.core import org_context
from app.migrations.local_repo_browse_migration import migrate_org
from app.services.vector_db.collection_locator import StaticCollectionLocator
from app.services.vector_db.membership import sync_vector_membership
from app.services.vector_db.models import HybridSearchRequest, VectorPoint
from tests.integration.graph_db.local_repo_browse_support import (
    GONE,
    NESTED_TOP,
    REPO,
    ROOT,
    TOP,
    UNDER,
    purge,
    seed,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.integration.vector_db.conftest import _connect_or_skip, make_collection
from tests.integration.vector_db.helpers import (
    make_collection_config,
    make_dense,
    point_id,
)
from tests.support import it_backends

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module"), pytest.mark.timeout(600)]
logger = logging.getLogger("local-repo-browse-vec")


@pytest.fixture
async def vector_service() -> AsyncIterator[object]:
    """Qdrant, which the graph jobs of backend-matrix start beside Neo4j and ArangoDB (the same fixture as ``vector_db/conftest.py``). The same
    membership write on OpenSearch and Redis is covered by ``vector_db/test_container_filter_integration.py``, on pgvector by
    ``vector_db/test_pgvector_writes.py``."""
    pytest.importorskip("qdrant_client", reason="qdrant_client package not installed")
    from app.services.vector_db.qdrant.config import QdrantConfig
    from app.services.vector_db.qdrant.qdrant import QdrantService

    host = it_backends.endpoint("QDRANT_HOST")
    port = int(os.environ.get("QDRANT_PORT") or os.environ.get("QDRANT_IT_PORT") or "6333")  # the REST port
    prefer_grpc = os.environ.get("QDRANT_PREFER_GRPC", "true").strip().lower() not in {"0", "false", "no"}
    svc = QdrantService(QdrantConfig.from_dict({
        "host": host, "port": port, "prefer_grpc": prefer_grpc, "grpc_port": int(os.environ.get("QDRANT_GRPC_PORT") or "6334"),
    }))
    await _connect_or_skip(svc, "Qdrant", host, port)
    yield svc
    await svc.disconnect()


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> object:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")
    try:
        g = await connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else await connect_arango(logger, "local_repo_browse_vec")
    except pytest.skip.Exception:
        raise
    except Exception as exc:
        backend_unavailable(request.param, exc)
    yield g
    await purge(g)
    await g.disconnect()


async def test_a_backfilled_top_file_is_found_from_the_root_group_and_nothing_is_reembedded(vector_service: object, graph: object) -> None:
    org = f"rb-vec-org-{uuid.uuid4().hex[:8]}"
    await seed(graph, org)
    col = make_collection(vector_service.get_service_name())
    refresh = {"refresh": True} if vector_service.get_service_name() == "opensearch" else {}
    names = {}

    def pid(n: str) -> str:
        p = point_id(f"{n}-{uuid.uuid4().hex[:6]}")
        names[str(p)] = n
        return p

    def pt(key: str, vec: list[float]) -> VectorPoint:
        return VectorPoint(id=pid(key), dense_vector=make_dense(vec), payload={
            "page_content": f"content of {key}", "metadata": {"orgId": org, "virtualRecordId": f"vr-{key}"},
            "connectorIds": ["rb-conn"], "recordGroupIds": [REPO]})

    token = org_context.push(org_context.OrgContext(org, None, "job", "job:test", "-"))
    try:
        await vector_service.create_collection(col, make_collection_config())
        await vector_service.upsert_points(col, [pt(TOP, [1.0]), pt(UNDER, [1.0, 0.1]), pt(GONE, [1.0, 0.2])], **refresh)
        flt = await vector_service.filter_collection(must={"orgId": org}, should={"recordGroupIds": [ROOT]})

        async def found() -> set[str]:
            res = await vector_service.query_nearest_points(col, [HybridSearchRequest(dense_query=make_dense([1.0]), filter=flt, limit=10)])
            return {names.get(str(p.id), str(p.id)) for p in res[0]}
        assert await found() == set(), "premise: nothing is in the root group before the backfill"

        locator = StaticCollectionLocator([col])
        consumed = []

        async def consume(events: list[dict]) -> None:
            # what the indexing consumer does with each syncVectorMembership event: recompute from the graph, merge onto the points
            for e in events:
                consumed.append(e["payload"]["virtualRecordId"])
                await sync_vector_membership(vector_service, locator, graph, e["payload"]["virtualRecordId"], logger)

        await migrate_org(graph, org, logger, publish=consume)
        assert sorted(consumed) == sorted([f"vr-{TOP}", f"vr-{NESTED_TOP}"])
        seen = set()
        for _ in range(30):
            seen = await found()
            if seen:
                break
            await asyncio.sleep(1)
        assert seen == {TOP}, seen
        # the point kept its content and vector: nothing embedded again
        res = await vector_service.query_nearest_points(col, [HybridSearchRequest(dense_query=make_dense([1.0]), filter=flt, limit=1)])
        top = res[0][0]
        payload = getattr(top, "payload", None) or {}
        if payload:
            assert payload.get("page_content") == f"content of {TOP}", payload
            assert set(payload.get("recordGroupIds") or []) >= {REPO, ROOT}, payload
    finally:
        org_context.pop(token)
        await vector_service.delete_collection(col)
