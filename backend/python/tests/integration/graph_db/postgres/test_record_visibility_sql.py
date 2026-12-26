"""The visibility predicate of the PostgreSQL record listing keeps the records the shared rule keeps, on a real server.

A record is live unless ``isDeleted`` is the boolean true: a missing property, a null, false and any stored value that is not a boolean (a string, a number)
are live, as in Python (``is_live_record``) and the other backends. The statement of ``get_records_by_status`` takes its visibility as a code (0 both, 1 live,
2 trashed); its predicate is read from the source here and run over a table of documents holding each stored value, so a cast that errors on text or reads
the string "true" as a boolean fails here. Needs a server: PG_CORE_URL (any login that can connect; no schema and no table are needed).
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import asyncpg
import pytest

from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    matches_visibility,
    sql_live_record,
)
from app.services.graph_db.postgres import lookups

pytestmark = pytest.mark.integration

MISSING = object()
STORED = [MISSING, None, True, False, "true", "false", "x", "", 0, 1, [True], {"a": 1}]
CODES = {RecordVisibility.ALL: 0, RecordVisibility.LIVE: 1, RecordVisibility.DELETED: 2}


def _listing_predicate() -> str:
    """The visibility term of the listing's WHERE, from the source of ``get_records_by_status``, over alias ``n`` with the code as ``$1``."""
    source = Path(lookups.__file__).read_text()
    statement = source[source.index("/* pipeshub:graph.get_records_by_status */"):]
    found = re.search(r"\(\$11::int = 0 OR .*?\$11::int = [12]\)\)", statement)
    assert found, "the listing's visibility term is not where this test reads it"
    return found.group(0).replace("$11", "$1")


@pytest.fixture
async def con() -> asyncpg.Connection:
    url = os.environ.get("PG_CORE_URL")
    assert url, "PG_CORE_URL must name a PostgreSQL server for this test"
    connection = await asyncpg.connect(url)
    yield connection
    await connection.close()


DOCS = [json.dumps({} if v is MISSING else {"isDeleted": v}) for v in STORED]
# The documents are an inline relation, not a table: the login the suite runs as has no right to create one (not even a temporary one).
def _rows(first: int) -> str:
    return f"(SELECT i AS id, d::jsonb AS doc FROM unnest(${first}::int[], ${first + 1}::text[]) AS u(i, d))"



def _expected(visibility: RecordVisibility) -> list[int]:
    return [i for i, v in enumerate(STORED) if matches_visibility({} if v is MISSING else {"isDeleted": v}, visibility)]


@pytest.mark.parametrize("visibility", list(RecordVisibility), ids=lambda v: v.value)
async def test_the_listings_term_keeps_the_records_the_shared_rule_keeps(con: asyncpg.Connection, visibility: RecordVisibility) -> None:
    rows = await con.fetch(f"SELECT n.id FROM {_rows(2)} n WHERE {_listing_predicate()} ORDER BY n.id", CODES[visibility], list(range(len(DOCS))), DOCS)
    assert [r["id"] for r in rows] == _expected(visibility)


async def test_the_shared_sql_predicate_keeps_the_live_records(con: asyncpg.Connection) -> None:
    rows = await con.fetch(f"SELECT n.id FROM {_rows(1)} n WHERE {sql_live_record('n')} ORDER BY n.id", list(range(len(DOCS))), DOCS)
    assert [r["id"] for r in rows] == _expected(RecordVisibility.LIVE)


def _placeholder_predicate() -> str:
    """The placeholder term of the listing's WHERE, from the same statement, over alias ``n`` with the flag as ``$1``."""
    source = Path(lookups.__file__).read_text()
    statement = source[source.index("/* pipeshub:graph.get_records_by_status */"):]
    found = re.search(r"\(\$6::boolean IS NULL OR .*?= \$6\)", statement)
    assert found, "the listing's placeholder term is not where this test reads it"
    return found.group(0).replace("$6", "$1")


PLACEHOLDER_DOCS = [json.dumps({} if v is MISSING else {"isPlaceholder": v}) for v in STORED]


@pytest.mark.parametrize("flag", [None, True, False], ids=["any", "stubs only", "no stubs"])
async def test_the_placeholder_term_treats_only_the_boolean_true_as_a_placeholder(con: asyncpg.Connection, flag: bool | None) -> None:
    """A stored value that is not a boolean is no placeholder (as ``coalesce(isPlaceholder, false) = true`` on the other backends): the cast of text raised
    on "x" and read "true" as true."""
    rows = await con.fetch(
        f"SELECT n.id FROM {_rows(2)} n WHERE {_placeholder_predicate()} ORDER BY n.id", flag, list(range(len(DOCS))), PLACEHOLDER_DOCS)
    wanted = [i for i, v in enumerate(STORED) if flag is None or (v is True) == flag]
    assert [r["id"] for r in rows] == wanted
