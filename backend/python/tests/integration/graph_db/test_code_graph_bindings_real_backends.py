"""CG13 binding edges end to end on real Neo4j and ArangoDB: a JNI BINDS and a pybind11 binding CALLS are written by
the real edge builder (through the ArangoDB relation enum, which must list BINDS), read back both ways with their
`binding` kind.

Reads NEO4J_IT_URI / ARANGO_IT_URL (through tests.integration.real_graph), which is how backend-matrix finds it.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import test_code_graph_real_backends as base
from tests.integration.graph_db.bindings_support import (
    BINDING_FILES,
    assert_binding_edges_round_trip,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture(params=["neo4j", "arango"])
async def repo(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[base._Repo]:
    async with base._connected_repo(request, monkeypatch, BINDING_FILES) as built:
        yield built


async def test_binding_edges_round_trip(repo: base._Repo) -> None:
    await base._build(repo)
    await assert_binding_edges_round_trip(repo.graph, repo.block)

