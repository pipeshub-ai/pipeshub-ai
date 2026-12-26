"""A block's ``externalRefs`` on PostgreSQL: a lapsed build owner's late write does not replace a newer owner's
(the same property as ``tests/integration/graph_db/test_code_graph_external_refs_real_backends.py`` pins on Neo4j and ArangoDB).

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import logging
import uuid

import pytest

from app.modules.code_graph.edge_builder import build_code_graph_edges
from tests.integration.graph_db.external_refs_race_support import (
    assert_a_lapsed_owners_external_refs_never_replace_a_newer_builds,
)
from tests.integration.graph_db.test_code_graph_real_backends import FILES, _write_repo

from .pg_support import OrgBound, StandInProvider, new_org

pytestmark = pytest.mark.integration


async def test_a_lapsed_owners_external_refs_never_replace_a_newer_builds(pg_db) -> None:
    p = OrgBound(StandInProvider(logging.getLogger("cg"), pg_db), new_org())
    group, connector = f"g-{uuid.uuid4().hex[:8]}", f"c-{uuid.uuid4().hex[:8]}"
    record_ids, blobs = await _write_repo(p, p.org, connector, group, FILES)
    await build_code_graph_edges(graph_provider=p, org_id=p.org, record_group_id=group, facts_source=blobs)
    await assert_a_lapsed_owners_external_refs_never_replace_a_newer_builds(p, list(record_ids.values()))
