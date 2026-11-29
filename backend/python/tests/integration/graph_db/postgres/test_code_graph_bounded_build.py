"""The bounded code graph build (G-43) on PostgreSQL: the same two properties the Neo4j and ArangoDB tests pin
(tests/integration/graph_db/test_code_graph_bounded_build_real_backends.py).

* a bounded build (1-file units, bindings pre-pass) leaves the edges the whole build leaves;
* an incremental bounded build after an edit leaves what a whole build leaves.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import logging
import uuid

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.code_graph.block_projection import BlockProjectionContext, write_code_file_blocks_to_graph
from app.modules.code_graph.edge_builder import CODE_GRAPH_SOURCE, build_code_graph_edges
from app.modules.code_graph.partitioned_build import build_partitioned_edges
from app.modules.parsers.code_parser import CodeFileParser
from tests.integration.graph_db.test_code_graph_real_backends import FILES, _write_repo

from .pg_support import OrgBound, StandInProvider, new_org

pytestmark = pytest.mark.integration
BLOCKS = CollectionNames.BLOCKS.value
RELATIONS = CollectionNames.RECORD_LINKS.value


async def _edges(p: OrgBound, record_ids: dict[str, str]) -> dict[tuple, tuple]:
    out: dict[tuple, tuple] = {}
    keys = [f"{CollectionNames.RECORDS.value}/{rid}" for rid in record_ids.values()]
    for rid in record_ids.values():
        rows = await p.get_documents_paginated(collection=BLOCKS, limit=1000, filters={"recordId": rid}, raise_on_error=True)
        keys += [f"{BLOCKS}/{r.get('_key') or r.get('id')}" for r in rows]
    for key in keys:
        for e in await p.get_edges_from_node(key, RELATIONS) or []:
            if e.get("source") == CODE_GRAPH_SOURCE:
                out[(e["_from"], e["_to"], e["relationshipType"])] = (e.get("confidence"), e.get("resolution"), e.get("line"))
    return out


async def _repo(pg_db):  # noqa: ANN001, ANN202
    p = OrgBound(StandInProvider(logging.getLogger("cg"), pg_db), new_org())
    group, connector = f"g-{uuid.uuid4().hex[:8]}", f"c-{uuid.uuid4().hex[:8]}"
    record_ids, blobs = await _write_repo(p, p.org, connector, group, FILES)
    return p, group, connector, record_ids, blobs


async def _bounded(p, group, blobs, touched=None):  # noqa: ANN001, ANN202
    return await build_partitioned_edges(graph_provider=p, org_id=p.org, record_group_id=group, facts_source=blobs,
                                         batch_files=1, partition_files=1, touched_record_ids=touched)


async def test_a_bounded_build_writes_the_edges_the_whole_build_writes(pg_db) -> None:
    p, group, _, record_ids, blobs = await _repo(pg_db)
    await _bounded(p, group, blobs)
    bounded = await _edges(p, record_ids)
    assert bounded, "the world writes cross-file edges"
    result = await build_code_graph_edges(graph_provider=p, org_id=p.org, record_group_id=group, facts_source=blobs)
    assert result.edges_removed == 0
    assert await _edges(p, record_ids) == bounded


async def test_an_incremental_bounded_build_equals_a_whole_build_after_an_edit(pg_db) -> None:
    p, group, connector, record_ids, blobs = await _repo(pg_db)
    await _bounded(p, group, blobs)
    path = "src/shop/b.py"
    rid = record_ids[path]
    container = CodeFileParser().parse_to_blocks(
        b"def target(x):\n    return x\n\n\ndef other(x):\n    return target(x)\n", "b.py", path, "python")
    blobs.records[rid] = {"block_containers": container.model_dump(mode="json", exclude_none=True)}
    await write_code_file_blocks_to_graph(
        graph_provider=p, context=BlockProjectionContext(org_id=p.org, record_id=rid, record_group_id=group,
                                                         connector_id=connector, language="python", file_path=path),
        block_containers=container)
    await _bounded(p, group, blobs, touched={rid})
    incremental = await _edges(p, record_ids)
    await build_code_graph_edges(graph_provider=p, org_id=p.org, record_group_id=group, facts_source=blobs)
    assert await _edges(p, record_ids) == incremental
