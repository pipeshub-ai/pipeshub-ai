"""Scope fields are on by default; on a graph store with no permission stamp graph (PostgreSQL today) writers write the stale marker
without trying and no sweep starts, so a PostgreSQL install logs no failure per write and no failing connector per pass."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import platform_events
from app.modules.indexing import scope_sweep_loop
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.base import NotImplementedInPostgres
from app.services.graph_db.postgres.permission_stamps import PostgresStampGraph
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from app.services.permissions.mode import graph_serves_scope_fields
from app.services.vector_db import membership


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


def test_postgres_refuses_the_stamp_graph_loudly_never_with_an_empty_walk() -> None:
    """The subtree walk the scope rewrite stamps record index documents from is not served on PostgreSQL: asking raises, so nothing reads
    "no records below this root" from it."""
    provider = _bare(PostgresGraphProvider)
    with pytest.raises(NotImplementedInPostgres):
        provider.permission_stamp_graph()
    assert not provider.serves("permission_stamp_graph")
    assert not graph_serves_scope_fields(provider)


def test_postgres_still_answers_why_somebody_can_open_a_record() -> None:
    """`explain` reads apps and nodes only, which PostgreSQL has: it does not need the stamps that store refuses."""
    assert isinstance(_bare(PostgresGraphProvider).explain_graph(), PostgresStampGraph)
