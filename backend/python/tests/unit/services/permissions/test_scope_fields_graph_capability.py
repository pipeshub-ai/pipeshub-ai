"""Scope fields are on by default; on a graph store that does not serve them (PostgreSQL today) writers write the stale marker
without trying and no sweep, back-fill or rewrite starts, so a PostgreSQL install logs no failure per write and no failing connector per pass."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import platform_events
from app.core.org_context import for_org
from app.modules.indexing import scope_sweep_loop
from app.modules.record_index import access
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from app.services.permissions.explain import ExplainNotFound, ExplainService
from app.services.permissions.mode import graph_serves_scope_fields
from app.services.permissions.scope_fields import ScopeFields
from app.services.vector_db import membership
from app.services.vector_db.membership import RecordMembership
from app.services.vector_db.scope_backfill import ScopeBackfill, ScopeFieldsOff
from app.services.vector_db.scope_rewrite import ScopeRewriteJob


def _bare(cls: type) -> object:
    return cls.__new__(cls)


def test_neo4j_and_arango_serve_scope_fields_and_postgres_does_not() -> None:
    assert graph_serves_scope_fields(_bare(Neo4jProvider)) and graph_serves_scope_fields(_bare(ArangoHTTPProvider))
    assert not graph_serves_scope_fields(_bare(PostgresGraphProvider))


async def test_a_point_on_postgres_gets_the_stale_marker_without_a_failure(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    graph = _bare(PostgresGraphProvider)
    state = MagicMock(complete=True)
    monkeypatch.setattr(membership, "records_of_state", lambda s: [{"_key": "r1"}])
    failed: list[dict] = []
    unsubscribe = platform_events.on("permission.scope_fields.failed", lambda name, payload: failed.append(payload))
    try:
        with caplog.at_level(logging.WARNING):
            assert await membership.scope_fields_for_state(graph, state, "o1", logging.getLogger("t")) == membership.STALE_SCOPE
    finally:
        unsubscribe()
    assert not failed and not caplog.records


async def test_no_sweep_starts_on_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.permissions.mode.SCOPE_FIELDS_ON", True)
    swept = AsyncMock()
    monkeypatch.setattr(scope_sweep_loop, "sweep_forever", swept)
    container = MagicMock()
    await scope_sweep_loop.run_scope_sweep_loop(container, _bare(PostgresGraphProvider), AsyncMock(), sleep=AsyncMock())
    assert not swept.called
    await scope_sweep_loop.run_scope_sweep_loop(container, _bare(Neo4jProvider), AsyncMock(), sleep=AsyncMock())
    assert swept.called


async def test_postgres_explains_an_access_decision_from_its_stamp_graph_and_still_serves_no_scope_fields() -> None:
    provider = _bare(PostgresGraphProvider)
    read = AsyncMock(return_value={})      # the store holds no such record
    provider._q = read
    with for_org("o1", job="test"), pytest.raises(ExplainNotFound):      # the answer for a missing record, never "not implemented"
        await ExplainService(provider)._facts("o1", "r1", "u1")
    assert read.await_count == 1
    assert not provider.serves("permission_stamp_graph")
    assert not graph_serves_scope_fields(provider)


@pytest.mark.parametrize("job", [ScopeBackfill, ScopeRewriteJob])
async def test_no_back_fill_or_rewrite_starts_on_postgres(job: type, monkeypatch: pytest.MonkeyPatch) -> None:
    """Asked for by an operator (`app.scripts.scope_projection`), either would write stamps: it stops before the first read, lease or write."""
    monkeypatch.setattr("app.services.permissions.mode.SCOPE_FIELDS_ON", True)
    provider = _bare(PostgresGraphProvider)
    provider._q = AsyncMock()
    vectors = MagicMock()
    asked = job(provider, vectors, MagicMock(), logger=logging.getLogger("t"))
    vectors.reset_mock()
    with pytest.raises(ScopeFieldsOff, match="graph store"):
        await asked.run_connector("o1", "c1")
    assert not provider._q.await_count and not vectors.method_calls


async def test_the_record_index_gets_no_stamp_on_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _bare(PostgresGraphProvider)
    provider.get_edges_from_node = AsyncMock(return_value=[])
    provider._q = AsyncMock()
    monkeypatch.setattr(access, "record_membership", AsyncMock(return_value=RecordMembership("c1", ("g1",), "g1", True)))
    out = await access.resolve_access(provider, "o1", [{"_key": "r1"}])
    assert out.undecided == out.legacy == {"r1"}
    assert ScopeFields.legacy().to_payload().items() <= out.payloads["r1"].items()
    assert not provider._q.await_count
