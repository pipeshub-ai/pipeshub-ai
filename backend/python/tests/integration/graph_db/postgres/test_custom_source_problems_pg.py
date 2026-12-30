"""The list of a source's problems on PostgreSQL.

Its harness counts rows read with EXPLAIN ANALYZE, so the file stays in the shards that a pull request runs on PostgreSQL 17.
"""
from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest

import app.core.db.uow as uow
from tests.integration.graph_db import custom_source_problems_cases as cases
from tests.integration.graph_db import ingest_rows_contract as contract
from tests.integration.graph_db.ingest_rows_contract import case_id
from tests.integration.graph_db.postgres.test_ingest_rows_pg import (  # noqa: F401 - the fixture
    harness,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

pytestmark = [pytest.mark.integration, pytest.mark.timeout(180)]


@pytest.mark.parametrize("case", cases.CASES, ids=case_id)
async def test_custom_source_problems(harness, case) -> None:  # noqa: F811
    await case(harness)


_FILL = """INSERT INTO graph.nodes (org_id, coll, id, doc)
    SELECT $1, 'records', $2 || '-' || g, jsonb_build_object('orgId', $1::text, 'connectorId', $2::text,
        'indexingStatus', 'COMPLETED', 'recordName', 'item', 'externalRecordId', g::text, 'recordType', 'FILE')
    FROM generate_series(1, $3::int) g"""


async def _buffers(h: contract.Harness, org: str, call: Callable[[], Awaitable[object]]) -> int:
    """The buffers the record reads of ``call`` touched, inside functions too, by running each again under EXPLAIN ANALYZE."""
    sent: list[tuple[str, tuple]] = []
    real = uow.Tx._run

    async def spy(tx: Any, op: str, sql: str, *args: Any, internal: bool = False) -> Any:  # noqa: ANN401
        if "pipeshub:graph." in sql:
            sent.append((sql, args))
        return await real(tx, op, sql, *args, internal=internal)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(uow.Tx, "_run", spy)
        await call()
    assert sent, "no statement was seen"
    total = 0

    async def explain(tx: Any) -> None:  # noqa: ANN401
        nonlocal total
        for sql, args in sent:
            row = await tx.fetchrow("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, *args)
            plan = json.loads(row[0])[0]["Plan"]
            total += plan.get("Shared Hit Blocks", 0) + plan.get("Shared Read Blocks", 0)

    with h.scope(org):
        await h.provider._q(explain, None)
    return total


@pytest.mark.pg_table_lock           # analyses the shared nodes table
async def test_a_page_of_a_big_source(harness) -> None:  # noqa: F811
    admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    filled: list[tuple[str, str]] = []

    async def fill(org: str, source: str, n: int) -> None:
        filled.append((org, source))
        await admin.execute(_FILL, org, source, n)
        await admin.execute("ANALYZE graph.nodes")

    try:
        await cases.a_page_of_a_big_source_reads_its_problems_only(
            harness, fill, lambda org, call: _buffers(harness, org, call), bound=1500)
    finally:
        for org, source in filled:
            await admin.execute(
                "DELETE FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND starts_with(id, $2)", org, source + "-")
        await admin.close()
