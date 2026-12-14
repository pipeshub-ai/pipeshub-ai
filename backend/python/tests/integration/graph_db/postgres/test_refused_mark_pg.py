"""The membership refused mark on PostgreSQL: one ``syncPoints`` node per org, read by key, replaced by each write, and never read across orgs.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none."""
from __future__ import annotations

import logging

import pytest

from app.services.vector_db import membership_seq as seq
from tests.integration.graph_db.refused_mark_contract import (
    assert_the_refused_mark_contract,
)

from .pg_support import OrgBound, StandInProvider, new_org

pytestmark = pytest.mark.integration


async def test_the_refused_mark_contract_on_postgresql(pg_db) -> None:
    org = new_org()
    await assert_the_refused_mark_contract(OrgBound(StandInProvider(logging.getLogger("mark"), pg_db), org), org)


async def test_one_orgs_mark_is_not_anothers(pg_db) -> None:
    provider = StandInProvider(logging.getLogger("mark"), pg_db)
    a, b = OrgBound(provider, new_org()), OrgBound(provider, new_org())
    seq.set_refused_mark_writer(a)  # type: ignore[arg-type]
    mark_a = await seq.write_refused_mark()
    seq.set_refused_mark_writer(b)  # type: ignore[arg-type]
    assert await seq.refused_mark() is None, "a mark written in one org was read in another"
    mark_b = await seq.write_refused_mark()
    seq.set_refused_mark_writer(a)  # type: ignore[arg-type]
    assert await seq.refused_mark() == mark_a and mark_a != mark_b


async def test_the_refused_mark_read_stays_within_its_budget_with_100k_sync_points(pg_db) -> None:
    from tests.integration.graph_db.refused_mark_contract import (
        READ_P95_BUDGET_MS,
        refused_mark_read_p95_ms,
    )

    org = new_org()
    p95 = await refused_mark_read_p95_ms(OrgBound(StandInProvider(logging.getLogger("mark"), pg_db), org), org)
    print(f"refused-mark read p95 at 100k sync points: {p95:.2f} ms")
    assert p95 <= READ_P95_BUDGET_MS, f"p95 {p95:.2f} ms is over {READ_P95_BUDGET_MS} ms"
