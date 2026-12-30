"""An ``isOfType`` edge starts at a record: the record listings probe these edges with ``from_coll = 'records'`` (a probe that names the whole key is bounded by
the primary key even on a store with no statistics), and no constraint of the schema pins it. The writers of edges do, and this lists them."""
from __future__ import annotations

import logging
import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.core.org_context import for_org
from app.services.graph_db.postgres.provider import PostgresGraphProvider

POSTGRES = Path(__file__).resolve().parents[4] / "app/services/graph_db/postgres"


def _provider() -> PostgresGraphProvider:
    provider = object.__new__(PostgresGraphProvider)
    provider.logger = logging.getLogger("t")
    provider._q = AsyncMock()  # type: ignore[method-assign]
    return provider


GOOD = {"from_id": "r1", "from_collection": "records", "to_id": "r1", "to_collection": "files"}
BAD = {"from_id": "u1", "from_collection": "users", "to_id": "r1", "to_collection": "files"}


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", ["batch_create_edges", "create_edges_if_absent"])
async def test_the_edge_writers_refuse_a_type_edge_that_does_not_start_at_a_record(writer: str) -> None:
    provider = _provider()
    with for_org("org-1", job="t"), pytest.raises(ValueError, match="starts at a record"):
        await getattr(provider, writer)([BAD], "isOfType")
    with for_org("org-1", job="t"):
        await getattr(provider, writer)([GOOD], "isOfType")        # reaches the (mocked) store
    provider._q.assert_awaited()


@pytest.mark.asyncio
async def test_another_edge_collection_is_not_held_to_it() -> None:
    provider = _provider()
    with for_org("org-1", job="t"):
        await provider.batch_create_edges([BAD], "belongsTo")
    provider._q.assert_awaited()


def test_every_statement_that_inserts_type_edges_names_a_record_as_their_start() -> None:
    """The set-based writers (batch_upsert_records and the copies of a record's edges) are SQL, not the generic writers: each INSERT INTO graph.edges that
    writes an isOfType edge writes it from 'records'."""
    found = []
    for path in sorted(POSTGRES.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"INSERT INTO graph\.edges[^\"]*?(?=\"\"\"|\Z)", text, re.S):
            statement = m.group(0)
            if "isOfType" in statement:
                found.append((path.name, "'records'" in statement))
    assert found, "no statement that inserts type edges was found: the scan is stale"
    assert all(ok for _name, ok in found), found
