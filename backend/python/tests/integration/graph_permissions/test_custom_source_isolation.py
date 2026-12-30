"""A custom source's rows, across organisations and sources, on every graph store.

The cases are the row store's own (``graph_db/ingest_rows_contract.py``): another org holding the exact ids reads,
claims and changes nothing, another source of the same org sees nothing, an empty id is refused; and the erase of an
org takes its rows only. Nothing here empties a store: every row is under an org id of this run.

PostgreSQL (PG_CORE_URL, a migrated database) joins when it is configured; with PCC_GATE=1, which its CI step sets,
a missing address fails its cases.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any

import pytest

from app.services.graph_db.ingest_rows import INGEST_COLLECTIONS, ingest_rows_for

from ..graph_db import ingest_rows_contract as contract
from .conftest import _arango_settings, _neo4j_settings, _StubConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

LOG = logging.getLogger("custom-source-isolation")

CASES = (
    contract.another_org_sees_and_changes_nothing_also_with_the_exact_ids,
    contract.another_source_of_the_org_sees_nothing,
    contract.save_never_creates_and_never_crosses_orgs,
    contract.an_empty_org_or_source_is_refused,
    contract.a_row_of_another_org_is_refused_by_every_save,
    contract.writing_under_a_taken_id_changes_nothing_of_its_owner,
)


GATE = os.environ.get("PCC_GATE") == "1"
STORES = ["neo4j", "arango", *(["postgres"] if GATE or os.environ.get("PG_CORE_URL") else [])]


async def _postgres(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any]:
    if not os.environ.get("PG_CORE_URL"):
        pytest.fail("PG_CORE_URL is not set")
    from app.core.db import DbConfig, KernelDB
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    monkeypatch.setenv("PG_KG_SHADOW_SAMPLE", "0")
    db = KernelDB(DbConfig.from_env("connectors"))
    await db.start()
    return PostgresGraphProvider(LOG, db), db


@pytest.fixture(params=STORES)
async def harness(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[contract.Harness]:
    db = None
    if request.param == "postgres":
        provider, db = await _postgres(monkeypatch)
    elif request.param == "neo4j":
        from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

        settings = _neo4j_settings()
        for name, value in settings.items():
            monkeypatch.setenv(f"NEO4J_{'USERNAME' if name == 'username' else name.upper()}", value)
        provider = Neo4jProvider(LOG, _StubConfigService({}))
    else:
        from app.services.graph_db.arango.arango_http_provider import (
            ArangoHTTPProvider,
        )

        provider = ArangoHTTPProvider(LOG, _StubConfigService(_arango_settings()))
    assert await provider.connect()
    try:
        assert await provider.ensure_schema()
        store = ingest_rows_for(provider)
        if request.param == "arango":
            await store.ensure_schema()
        h = contract.Harness(provider, store, list(INGEST_COLLECTIONS))
        try:
            yield h
        finally:
            await h.clean_up()
    finally:
        await provider.disconnect()
        if db is not None:
            await db.close()


@pytest.mark.parametrize("case", CASES, ids=contract.case_id)
async def test_custom_source_rows_stay_in_their_org(harness: contract.Harness, case) -> None:
    await case(harness)


async def test_an_org_erase_takes_the_rows_of_that_org_only(harness: contract.Harness) -> None:
    mine, theirs = harness.org, harness.other_org
    sources: dict[str, str] = {}
    for org in (mine, theirs):
        with harness.scope(org):
            connector = sources[org] = await harness.source(org)
            await contract.put(harness, connector, contract.key(), org=org)
    with harness.scope(mine):
        for _ in range(20):
            if not await harness.provider.delete_org_data_page(mine, 100):
                break

    async def left(org: str) -> int:
        # through the store's own read: where the rows are kept differs, what the org can still read does not
        with harness.scope(org):
            return len((await harness.store.page(org, sources[org], "item", None, 10)).rows)

    assert await left(mine) == 0
    assert await left(theirs) == 1
