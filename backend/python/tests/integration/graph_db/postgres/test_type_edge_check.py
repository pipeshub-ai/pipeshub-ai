"""graph_0040: an isOfType edge starts at a record, as a NOT VALID CHECK. A new row that does not is refused, and the migration judged no row already
stored. Needs a migrated database with PG_ADMIN_URL (the owner adds and drops the constraint); runs alone, as it changes the table's constraints."""
from __future__ import annotations

import os

import asyncpg
import pytest

pytestmark = [pytest.mark.integration, pytest.mark.pg_table_lock]

NAME = "edges_type_edge_from_record"
INSERT = ("INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc) "
          "VALUES ($1, 'isOfType', $2, 'k1', 'files', 'k1', '', '{}')")
CHECK = "CHECK (coll <> 'isOfType' OR from_coll = 'records')"


@pytest.fixture(autouse=True)
def pg_admin_required() -> None:
    """Skips both tests where the owner's URL is not configured (a local run without a database); a configured run still runs them."""
    if not os.environ.get("PG_ADMIN_URL"):
        pytest.skip("PG_ADMIN_URL is not set")


async def test_a_type_edge_from_anywhere_but_a_record_is_refused_and_a_record_s_is_not() -> None:
    org = os.urandom(12).hex()
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await con.execute(INSERT, org, "records")
        with pytest.raises(asyncpg.CheckViolationError):
            await con.execute(INSERT.replace("'k1', 'files'", "'k2', 'files'"), org, "users")
        # another edge collection is not held to it
        await con.execute("INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc) VALUES ($1, 'belongsTo', 'users', 'u', 'teams', 't', '', '{}')", org)
    finally:
        await con.execute("DELETE FROM graph.edges WHERE org_id = $1", org)
        await con.close()


async def test_the_migration_added_it_not_valid_and_a_row_already_stored_did_not_stop_it() -> None:
    """The constraint is NOT VALID (no row was judged); re-adding it over a stray row succeeds, and the stray row stays, while a new one is refused."""
    org = os.urandom(12).hex()
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        valid = await con.fetchval("SELECT convalidated FROM pg_constraint WHERE conrelid = 'graph.edges'::regclass AND conname = $1", NAME)
        assert valid is False, "the constraint is missing or was validated"
        await con.execute(f"ALTER TABLE graph.edges DROP CONSTRAINT {NAME}")
        try:
            await con.execute(INSERT, org, "users")                     # a stray row, as an older store might hold
            await con.execute(f"ALTER TABLE graph.edges ADD CONSTRAINT {NAME} {CHECK} NOT VALID")      # succeeds: it reads no row
            assert await con.fetchval("SELECT count(*) FROM graph.edges WHERE org_id = $1 AND from_coll = 'users'", org) == 1
            with pytest.raises(asyncpg.CheckViolationError):
                await con.execute(INSERT.replace("'k1', 'files'", "'k3', 'files'"), org, "users")
            # The stray row is read by nothing (the listings name from_coll = 'records') and no release writes one, so it has no automatic repair. An
            # UPDATE of it is refused, as it writes a row that is still not from a record; a DELETE is not checked, and is the operator's repair.
            with pytest.raises(asyncpg.CheckViolationError):
                await con.execute("UPDATE graph.edges SET doc = '{\"x\": 1}' WHERE org_id = $1 AND from_coll = 'users'", org)
            assert await con.execute("DELETE FROM graph.edges WHERE org_id = $1 AND from_coll = 'users'", org) == "DELETE 1"
        finally:
            await con.execute("DELETE FROM graph.edges WHERE org_id = $1", org)
            await con.execute(f"ALTER TABLE graph.edges DROP CONSTRAINT IF EXISTS {NAME}")
            await con.execute(f"ALTER TABLE graph.edges ADD CONSTRAINT {NAME} {CHECK} NOT VALID")
    finally:
        await con.close()

