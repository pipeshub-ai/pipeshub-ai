"""The synthetic world generator's smoke tier (tests/worldgen): a small world built through the provider's and pgvector's own write paths,
then the provider's access check on the manifest's sampled viewer x record pairs against the reference oracle, and the refusal probe.

WORLDGEN_SEED picks another world (default: a fixed seed); WORLDGEN_RECORDS another size.
"""
from __future__ import annotations

import dataclasses
import os
import uuid
from typing import TYPE_CHECKING

import asyncpg
import pytest

from app.services.vector_db.pgvector.config import PgVectorConfig
from app.services.vector_db.pgvector.pgvector import PgVectorService
from tests.worldgen import Stores, WorldSpec, build, passed, verify
from tests.worldgen.load import COLLECTION

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]


@pytest.fixture
async def world_org(pg_db, org_ctx) -> AsyncIterator[str]:
    org = uuid.uuid4().hex[:24]          # the format the org_id checks take
    yield org
    with org_ctx(org):
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


@pytest.fixture
async def vectors(world_org) -> AsyncIterator[PgVectorService]:
    """pgvector on the indexing login; afterwards the world's points go through the store's own org-scoped delete."""
    vdb = await PgVectorService.create(PgVectorConfig(dsn=os.environ["PG_TEST_INDEXING_URL"], jobs_dsn=os.environ["PG_TEST_JOBS_URL"],
                                                      pool_max=2, pooler="none", placement="none"))
    try:
        yield vdb
        await vdb.delete_points(COLLECTION, await vdb.filter_collection(must={"metadata.orgId": world_org}))
    finally:
        await vdb.disconnect()


async def test_a_small_world_loads_through_the_write_paths_and_the_access_check_matches_its_oracle(pg_provider, world_org, vectors,
                                                                                                    monkeypatch) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")     # the world's rows pass the schemas the services write under
    spec = WorldSpec(records=int(os.environ.get("WORLDGEN_RECORDS", "1500")), seed=int(os.environ.get("WORLDGEN_SEED", "20261222")),
                     org_id=world_org, points_per_record=2, dim=16)
    m = await build(spec, Stores(pg_provider, vectors), sample_records=400, sample_chunks=8)
    assert m.sha256 == (await build(spec, Stores(None), sample_records=400, sample_chunks=8)).sha256   # writing does not change the manifest

    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        records = await con.fetchval("SELECT count(*) FROM graph.nodes WHERE org_id = $1 AND coll = 'records'", world_org)
        points = await con.fetchval("SELECT count(*) FROM retrieval.points WHERE org_id = $1", world_org)
        users = await con.fetchval("SELECT count(*) FROM graph.nodes WHERE org_id = $1 AND coll = 'users'", world_org)
    finally:
        await con.close()
    assert (records, points, users) == (m.counts["records"], m.counts["points"], m.counts["users"])

    report = await verify(m, pg_provider)
    assert passed(report), report
    assert report["pairs"] == len(m.viewers) * len(m.access["records"]) and 0 < report["oracle_admits"] < report["pairs"]
    assert report["isolation"] == {"admitted": 0, "pairs": 6 * min(400, len(m.access["records"]))}

    # the comparison can fail: facts that deny each viewer one record it reads read as over-admits
    denied = dataclasses.replace(m, access={**m.access, "admitted": {k: v[1:] for k, v in m.access["admitted"].items()}})
    bad = await verify(denied, pg_provider)
    assert bad["over_admit"] == sum(1 for v in m.access["admitted"].values() if v) and not passed(bad)


def test_the_spec_names_one_org() -> None:
    fields = {f.name for f in dataclasses.fields(WorldSpec)}
    assert "org_id" in fields and not {"orgs", "org_count", "org_ids"} & fields
