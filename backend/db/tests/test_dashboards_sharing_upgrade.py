"""dashboards_0004 (sharing) on a database that holds dashboards and readers already, while the build before it goes on writing them;
back to dashboards_0003 and forward again. The build before is this one without the later revisions of the branch."""
import shutil
import threading
from pathlib import Path

import pytest

from .conftest import BACKEND, run_migrate
from .test_integration import HEADS, MIGRATE, connect, epochs

ORG, ADA, ADMIN = "a" * 24, "b" * 24, "c" * 24
DASHBOARDS, READERS = 3000, 10
# What the build before writes: none of these names a column of 0004.
NEW_DASHBOARD = """INSERT INTO dashboards.dashboards (org_id, id, owner_user_id, version, share_revision, next_tile, definition, saved_by, saved_at, created_at)
    SELECT %(org)s, lpad(to_hex(g), 24, '0'), %(ada)s, 1, 1, 1, '{}', %(ada)s, now(), now() FROM generate_series(%(first)s::int, %(last)s::int) g"""
NEW_READERS = """INSERT INTO dashboards.dashboard_shares (org_id, dashboard_id, pos, principal_type, principal_id, shared_by, shared_at)
    SELECT %(org)s, lpad(to_hex(g), 24, '0'), p, 'user', lpad(to_hex(p), 24, 'e'), %(ada)s, now()
    FROM generate_series(1, %(last)s::int) g, generate_series(0, %(readers)s::int - 1) p"""
SHAPE = (
    "SELECT table_name, column_name, data_type, is_nullable, column_default FROM information_schema.columns WHERE table_schema = 'dashboards' ORDER BY 1, 2",
    "SELECT relname, relrowsecurity, relforcerowsecurity, relacl::text FROM pg_class WHERE relnamespace = 'dashboards'::regnamespace AND relkind IN ('r', 'p') ORDER BY 1",
    "SELECT tablename, policyname, cmd, roles::text, qual, with_check FROM pg_policies WHERE schemaname = 'dashboards' ORDER BY 1, 2",
    "SELECT i.indexrelid::regclass::text, i.indisvalid, pg_get_indexdef(i.indexrelid) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
    "WHERE c.relnamespace = 'dashboards'::regnamespace ORDER BY 1",
    "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE connamespace = 'dashboards'::regnamespace ORDER BY 1, 2",
)


def shape(cluster, name: str) -> list:
    with connect(cluster, name) as c:
        return [c.execute(q).fetchall() for q in SHAPE]


def build_at(tmp_path: Path, revision: int) -> Path:
    """This build as it was when ``dashboards_<revision>`` was its newest of the branch."""
    root = tmp_path / f"at{revision}"
    shutil.copytree(BACKEND / "db", root / "db", ignore=shutil.ignore_patterns("tests", "__pycache__"))
    (root / "python").symlink_to(BACKEND / "python")
    later = [f for f in (root / "db/versions/dashboards").glob("0*") if int(f.name[:4]) > revision]
    assert any(f.name == "0004_sharing.py" for f in later)
    for f in later:
        f.unlink()
    return root


class Writer(threading.Thread):
    """The build before, saving a dashboard and changing a reader again and again. A wait of ten seconds is an error."""

    def __init__(self, cluster, name: str) -> None:
        super().__init__(daemon=True)
        self.conn, self.done, self.rounds, self.error = connect(cluster, name), threading.Event(), 0, None

    def run(self) -> None:
        first = {"org": ORG, "id": "1".rjust(24, "0")}
        try:
            with self.conn as c:
                c.execute("SET lock_timeout = '10s'")
                while not self.done.is_set():
                    c.execute("UPDATE dashboards.dashboards SET version = version + 1 WHERE org_id = %(org)s AND id = %(id)s", first)
                    c.execute("UPDATE dashboards.dashboard_shares SET shared_at = now() WHERE org_id = %(org)s AND dashboard_id = %(id)s", first)
                    self.rounds += 1
        except Exception as e:
            self.error = e

    def stop(self) -> None:
        self.done.set()
        self.join(30)


@pytest.mark.parametrize("revision", [2, 3])
def test_dashboards_with_readers_come_through_while_the_build_before_writes(db, tmp_path, revision):
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    before = {"PYTHONPATH": str(build_at(tmp_path, revision)), "PG_MIGRATE_SURFACE_CHECK": "skip"}
    r = run_migrate(url, **before)
    assert r.returncode == 0, r.stdout + r.stderr
    assert epochs(cluster, name)["dashboards"] == (revision, 0)
    with connect(cluster, name) as c:
        c.execute(NEW_DASHBOARD, {"org": ORG, "ada": ADA, "first": 1, "last": DASHBOARDS})
        c.execute(NEW_READERS, {"org": ORG, "ada": ADA, "last": DASHBOARDS, "readers": READERS})
    writer = Writer(cluster, name)
    writer.start()
    try:
        r = run_migrate(url)
    finally:
        writer.stop()
    assert r.returncode == 0, r.stdout + r.stderr
    assert writer.error is None and writer.rounds > 0, writer.error
    assert epochs(cluster, name)["dashboards"] == HEADS["dashboards"]
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*), count(shares_changed_at), count(sharing_stopped_by), count(sharing_stopped_at) FROM dashboards.dashboards").fetchone() == (DASHBOARDS, 0, 0, 0)
        assert c.execute("SELECT count(*) FROM dashboards.dashboard_shares").fetchone() == (DASHBOARDS * READERS,)
        assert c.execute("SELECT version FROM dashboards.dashboards WHERE id = %s", ("1".rjust(24, "0"),)).fetchone() == (1 + writer.rounds,)
        assert c.execute("SELECT i.indisvalid FROM pg_index i WHERE i.indexrelid = 'dashboards.dashboard_shares_by_principal'::regclass").fetchall() == [(True,)]
        assert c.execute("SELECT rule, object FROM kernel.rls_violations").fetchall() == []
        # and the build before writes on, and starts again
        c.execute(NEW_DASHBOARD, {"org": ORG, "ada": ADA, "first": DASHBOARDS + 1, "last": DASHBOARDS + 1})
    r = run_migrate(url, **before)
    assert r.returncode == 0, r.stdout + r.stderr
    assert epochs(cluster, name)["dashboards"] == HEADS["dashboards"]


def test_sharing_goes_back_and_forward_and_keeps_the_dashboards_and_their_readers(db):
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout + r.stderr
    new = shape(cluster, name)
    with connect(cluster, name) as c:
        c.execute(NEW_DASHBOARD, {"org": ORG, "ada": ADA, "first": 1, "last": 2})
        c.execute(NEW_READERS, {"org": ORG, "ada": ADA, "last": 1, "readers": 2})
        c.execute("UPDATE dashboards.dashboards SET shares_changed_at = now(), sharing_stopped_by = %s, sharing_stopped_at = now()", (ADMIN,))
        c.execute("INSERT INTO dashboards.dashboard_hand_overs (org_id, dashboard_id, pos, user_id, at) SELECT %s, %s, p, CASE p WHEN 1 THEN %s END, now() "
                  "FROM generate_series(1, 2) p", (ORG, "1".rjust(24, "0"), ADMIN))
    r = run_migrate(url, "downgrade", "dashboards_0003", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert epochs(cluster, name)["dashboards"][0] == 3
    old = shape(cluster, name)
    assert not any(word in str(old) for word in ("sharing_stopped", "shares_changed_at", "dashboard_shares_by_principal"))
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout + r.stderr
    assert shape(cluster, name) == new
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*), count(sharing_stopped_by) FROM dashboards.dashboards").fetchone() == (2, 0)
        assert c.execute("SELECT count(*) FROM dashboards.dashboard_shares").fetchone() == (2,)
        # of two who had it before, the one without a name is gone
        assert c.execute("SELECT pos, user_id FROM dashboards.dashboard_hand_overs").fetchall() == [(1, ADMIN)]
        assert c.execute("SELECT rule, object FROM kernel.rls_violations").fetchall() == []
