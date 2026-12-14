"""The cleanup contract (``tests/cleanup_contract``) on the PostgreSQL graph provider.

The same scenarios as ``tests/integration/graph_db/test_cleanup_contract_real_backends.py`` (Neo4j, ArangoDB); every
call runs bound to the org it is made for, as a request would. A known gap is a strict xfail that names its cause.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none. ``CLEANUP_CONTRACT_SCALE``
and ``CLEANUP_CONTRACT_TIMINGS`` as in the Neo4j and ArangoDB driver.
"""
from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from app.core.db import DbConfig, KernelDB
from app.core.org_context import OrgContext, bind
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from tests.cleanup_contract.scenarios import SCENARIOS, play, run_aside
from tests.cleanup_contract.world import Ctx, org_id_of, scale_from_env
from tests.integration.graph_db.postgres.pg_support import OrgBound

if TYPE_CHECKING:
    from tests.cleanup_contract.scenarios import Scenario

SCALE = scale_from_env()
pytestmark = [pytest.mark.integration, pytest.mark.timeout(7200 if SCALE.big else 600)]
logger = logging.getLogger("pg-cleanup-contract")


async def _wipe(db: KernelDB, org: str) -> None:
    async def go(tx) -> None:
        await tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org)
        await tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org)
    with bind(OrgContext(org, None, "job", "job:test", "t")):
        await db.run(go, write=True)


@pytest.mark.parametrize("scenario", [
    pytest.param(s, id=s.name, marks=[pytest.mark.xfail(strict="postgres" not in s.flaky, reason=r)]
                 if (r := s.known_for("postgres")) else [])
    for s in SCENARIOS
])
async def test_cleanup_contract(pg_provider: PostgresGraphProvider, pg_db: KernelDB, scenario: Scenario) -> None:
    async def second() -> tuple:
        db = KernelDB(DbConfig.from_env("connectors"))
        await db.start()
        other = PostgresGraphProvider(logger, db)
        return (lambda org: OrgBound(other, org)), db.close

    ns = f"cc{uuid.uuid4().hex[:8]}"
    ctx = Ctx(backend="postgres", graph=lambda org: OrgBound(pg_provider, org), raw=pg_provider,
              aside=lambda fn: run_aside(second, fn), scale=SCALE, partitioned=True, wipe=lambda _prefixes: wipe())

    async def wipe() -> None:
        for letter in ("A", "B"):
            await _wipe(pg_db, org_id_of(ns, letter))
    try:
        await play(scenario, ctx, ns)
    finally:
        await wipe()
