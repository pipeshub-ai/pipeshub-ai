"""The custom sources' schema (branch ``ingest``): up, down and up again, with a clean catalog and surface each way."""
import pytest

from db.lib import keep_rows
from db.tests.test_integration import MIGRATE, connect, epochs, run_migrate

TABLES = ["ingest_details", "ingest_ledger", "ingest_sessions", "ingest_uploads", "ingest_waiting"]


def _tables(cluster, name):
    with connect(cluster, name) as c:
        return [t for (t,) in c.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'ingest' ORDER BY 1")]


def _catalog(cluster, name):
    with connect(cluster, name) as c:
        stale = c.execute("SELECT count(*) FROM kernel.rls_registry WHERE rel::oid NOT IN (SELECT oid FROM pg_class)").fetchone()[0]
        return stale, c.execute("SELECT rule, object FROM kernel.rls_violations").fetchall()


@pytest.mark.superuser_bootstrap
def test_the_ingest_branch_goes_up_down_and_up(db):
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    assert _tables(cluster, name) == TABLES
    assert "ingest" in epochs(cluster, name)

    r = run_migrate(url, "downgrade", "ingest@base", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    assert _tables(cluster, name) == []
    assert "ingest" not in epochs(cluster, name)
    assert _catalog(cluster, name) == (0, [])

    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    assert _tables(cluster, name) == TABLES
    assert _catalog(cluster, name) == (0, [])


@pytest.mark.superuser_bootstrap
def test_the_way_down_refuses_while_it_would_lose_rows(db):
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    rows = {
        "ingest_ledger": "(org_id, id, connector_id, entity, external_id) VALUES (%s, 'l1', 'c1', 'item', 'x1')",
        "ingest_sessions": "(org_id, connector_id, session_id, sync_id, state, round, created_at) VALUES (%s, 'c1', 's1', 'y1', 'open', 1, 1)",
        "ingest_waiting": "(org_id, entry_id, address, connector_id, entity) VALUES (%s, 'e1', 'a@x.test', 'c1', 'record')",
        "ingest_uploads": "(org_id, upload_id, connector_id, owner_id, state, created_at, updated_at) VALUES (%s, 'u1', 'c1', 'o1', 'kept', 1, 1)",
        "ingest_details": "(org_id, id, connector_id) VALUES (%s, 'd1', 'c1')",
    }
    for table, row in rows.items():
        with connect(cluster, name) as c:
            c.execute(f"INSERT INTO ingest.{table} {row}", ("a" * 24,))
        r = run_migrate(url, "downgrade", "ingest@base", PG_MIGRATE_ALLOW_DOWNGRADE="1")
        assert r.returncode != 0 and "downgrade refused" in r.stdout + r.stderr, r.stdout + r.stderr
        assert _tables(cluster, name) == TABLES, table        # nothing went half way down
        with connect(cluster, name) as c:        # as the superuser: the row is still there
            assert c.execute("SELECT version_num FROM kernel.alembic_version WHERE version_num LIKE 'ingest%'").fetchall() == [("ingest_0002",)]
            assert c.execute(f"SELECT count(*) FROM ingest.{table}").fetchone()[0] == 1
            c.execute(f"DELETE FROM ingest.{table}")


@pytest.mark.parametrize("given", [
    {"table": "ingest.x; DROP TABLE y"}, {"revision": "ingest_0001' --"}, {"where": "true OR 1=1"}, {"lost": "a $$ b"}, {"advice": "a\\'"},
])
def test_the_way_down_check_sends_nothing_for_an_argument_that_is_not_plain(monkeypatch, given):
    sent = []
    monkeypatch.setattr(keep_rows.op, "execute", sent.append, raising=False)
    args = {"revision": "ingest_0001", "table": "ingest.ingest_ledger", "lost": "rows", **given}
    with pytest.raises(ValueError):
        keep_rows.refuse_while_rows(**args)
    assert sent == []


def test_a_quote_in_a_message_stays_inside_its_literal(monkeypatch):
    sent = []
    monkeypatch.setattr(keep_rows.op, "execute", sent.append, raising=False)
    keep_rows.refuse_while_rows("ingest_0001", "ingest.ingest_ledger", "the source's rows")
    assert "it would lose the source''s rows'" in sent[1]
