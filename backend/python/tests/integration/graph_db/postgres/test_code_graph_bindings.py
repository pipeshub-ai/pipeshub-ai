"""CG13 binding edges on PostgreSQL: the JNI BINDS and the pybind11 binding CALLS the edge builder writes come back
both ways with their `binding` kind (the same checks ``test_code_graph_bindings_real_backends.py`` runs on Neo4j and
ArangoDB).

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import logging
import uuid

import pytest

from app.modules.code_graph.block_projection import block_key_for
from app.modules.code_graph.edge_builder import build_code_graph_edges
from tests.integration.graph_db.bindings_support import (
    BINDING_FILES,
    assert_binding_edges_round_trip,
)
from tests.integration.graph_db.test_code_graph_real_backends import _write_repo

from .pg_support import OrgBound, StandInProvider, new_org

pytestmark = pytest.mark.integration


async def test_binding_edges_round_trip(pg_db) -> None:
    p = OrgBound(StandInProvider(logging.getLogger("cg"), pg_db), new_org())
    group, connector = f"g-{uuid.uuid4().hex[:8]}", f"c-{uuid.uuid4().hex[:8]}"
    record_ids, blobs = await _write_repo(p, p.org, connector, group, BINDING_FILES)
    await build_code_graph_edges(graph_provider=p, org_id=p.org, record_group_id=group, facts_source=blobs)
    await assert_binding_edges_round_trip(p, lambda path, name: block_key_for(record_ids[path], name))
