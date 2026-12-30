"""``Neo4jIngestRows`` against a real Neo4j, run through the suite every store runs, and what rests on Neo4j alone:
the schema ``ensure_schema`` creates."""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

import pytest

from app.connectors.core.base.data_store.graph_data_store import (
    GraphTransactionStore,
)
from app.services.graph_db.ingest_rows import INGEST_COLLECTIONS, ingest_rows_for
from app.services.graph_db.neo4j.ingest_rows import (
    CONSTRAINTS,
    INDEXES,
    Neo4jIngestRows,
)
from tests.integration.graph_db import ingest_rows_contract as contract
from tests.integration.real_graph import connect_neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.neo4j_only, pytest.mark.timeout(300)]

LOG = logging.getLogger("ingest-rows-neo4j")


class Harness(contract.Harness):
    async def rows_examined(self, org: str, call) -> int:
        """The rows the call's statements read, from their profiles."""
        client = self.provider.client
        run, seen = client.execute_query, []

        async def profiled(query: str, parameters: dict | None = None, **_: object) -> list:
            async with client.driver.session(database=client.database) as session:
                result = await session.run(f"PROFILE {query}", parameters or {})
                records = [dict(r) async for r in result]
                seen.append(_hits((await result.consume()).profile))
            return records

        client.execute_query = profiled
        try:
            await call()
        finally:
            client.execute_query = run
        return sum(seen)


def _hits(plan: dict) -> int:
    """The most rows any step of the plan handled."""
    return max([plan.get("rows", plan.get("args", {}).get("Rows", 0)), *(_hits(c) for c in plan.get("children", []))])


@pytest.fixture
async def harness(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Harness]:
    provider = await connect_neo4j(LOG, monkeypatch)
    for statement in [*CONSTRAINTS, *INDEXES]:
        await provider.client.execute_query(statement)
    await provider.client.execute_query("CALL db.awaitIndexes(300)")
    h = Harness(provider, Neo4jIngestRows(provider), [*INGEST_COLLECTIONS])
    try:
        yield h
    finally:
        await h.clean_up()
        await provider.disconnect()


@pytest.mark.parametrize("case", contract.CASES, ids=contract.case_id)
async def test_ingest_rows(harness: Harness, case) -> None:
    await case(harness)


def test_the_provider_creates_the_rows_constraints_and_indexes(harness: Harness) -> None:
    provider = harness.provider
    assert set(CONSTRAINTS) <= set(provider._generate_unique_id_constraints())
    assert set(INDEXES) <= set(provider._generate_performance_indexes())


def test_the_factory_gives_this_store(harness: Harness) -> None:
    assert isinstance(ingest_rows_for(harness.provider), Neo4jIngestRows)


async def test_the_transaction_store_writes_in_its_transaction(harness: Harness) -> None:
    source = await harness.source()
    k = contract.key()
    with harness.scope(harness.org):
        tx = await harness.begin()
        store = GraphTransactionStore(harness.provider, tx)
        claimed = await store.lock_ingest_rows(harness.org, source, [k])
        await store.save_ingest_rows(harness.org, [claimed[k.id]])
        await harness.rollback(tx)
        assert (await harness.store.page(harness.org, source, "item", None, 10)).rows == ()
        tx = await harness.begin()
        await GraphTransactionStore(harness.provider, tx).lock_ingest_rows(harness.org, source, [k])
        await harness.commit(tx)
        assert [r.id for r in (await harness.store.page(harness.org, source, "item", None, 10)).rows] == [k.id]
