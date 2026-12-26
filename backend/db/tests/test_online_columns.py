"""db.migrate's ONLINE_COLUMNS step (kg_0035 adds kg.records.hdepth with it): a nullable column with no default is added before the upgrade's transaction, so that an
ONLINE_INDEXES entry of the same revisions can key on it and be built without blocking writers; any other column is refused; a column added for an upgrade that did
not commit is dropped again, and a run that commits leaves the surface the snapshot names."""
import pathlib

import pytest

from db import migrate

from .conftest import MIGRATE_TIMEOUT_S, run_migrate
from .test_integration import connect


@pytest.mark.parametrize("col", [{"table": "kg.records", "name": "x", "type": "smallint"}, {"table": "kg.records", "name": "x", "type": "bigint[]"},
                                 {"table": "kg.records", "name": "x", "type": "character varying(10)"}])
def test_a_nullable_column_with_no_default_is_taken(col):
    assert migrate._online_column(col) == (col["table"], col["name"], col["type"])


@pytest.mark.parametrize("col", [{"table": "kg.records", "name": "x", "type": "smallint DEFAULT 0"}, {"table": "kg.records", "name": "x", "type": "int NOT NULL"},
                                 {"table": "kg.records", "name": "x", "type": "int generated always as (1) stored"}, {"table": "kg.records", "name": "x", "type": "int check (x > 0)"},
                                 {"table": "kg.records", "name": "x", "type": "int; DROP TABLE kg.records"}, {"table": "kg.records", "name": "x", "type": "int", "default": "0"},
                                 {"table": "kg.records", "name": "x", "type": "int", "nullable": False}, {"table": "kg.records", "name": "X; DROP", "type": "int"},
                                 {"table": "kg.records", "name": "x", "type": "serial"}, {"table": "kg.records", "name": "x", "type": "bigserial"},
                                 {"table": "kg.records", "name": "x", "type": "smallserial"}, {"table": "kg.records", "name": "x", "type": "serial8"}])
def test_anything_but_a_nullable_column_with_no_default_is_refused(col):
    with pytest.raises((migrate.RunnerError, ValueError)) as e:
        migrate._online_column(col)
    assert not isinstance(e.value, migrate.RunnerError) or e.value.code == migrate.EXIT_CONFIG


# the kg branch's head epoch: the newest kg revision, so a later revision does not break the check that a committed run reaches the head
KG_HEAD = max(int(p.name[:4]) for p in (pathlib.Path(__file__).resolve().parents[1] / "versions" / "kg").glob("[0-9][0-9][0-9][0-9]_*.py"))


def _hdepth(c) -> bool:
    return c.execute("SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'kg.records'::regclass AND attname = 'hdepth' AND NOT attisdropped)").fetchone()[0]


@pytest.mark.postgres
def test_a_column_added_for_an_upgrade_that_did_not_commit_is_dropped_and_a_committed_run_matches_the_surface(db, tmp_path):
    """From kg_0034: the upgrade's checks refuse it (exit 4), so its revisions roll back; the column and the index the online steps added for kg_0035 are dropped again
    and the database is as kg_0034 left it. The next run adds both before its transaction, commits and passes the surface check (exit 0)."""
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    assert run_migrate(url).returncode == 0
    r = run_migrate(url, "downgrade", "kg_0034", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout + r.stderr
    with connect(cluster, name) as c:
        assert not _hdepth(c)
    extra = tmp_path / "surface.extra.txt"
    extra.write_text("index kg.records_never on kg.records unique=false exclusion=false valid=true def=0\n")
    r = run_migrate(url, PG_MIGRATE_SURFACE_FILES=str(extra))
    assert r.returncode == 4, r.stdout + r.stderr
    assert "column kg.records.hdepth: added online" in r.stdout and "column kg.records.hdepth: dropped (the upgrade did not commit)" in r.stdout, r.stdout
    assert "index kg.records_depth_name: dropped (the upgrade did not commit)" in r.stdout, r.stdout
    with connect(cluster, name) as c:
        assert not _hdepth(c)
        assert c.execute("SELECT to_regclass('kg.records_depth_name') IS NULL").fetchone()[0]
        assert c.execute("SELECT epoch FROM kernel.schema_epoch WHERE branch = 'kg'").fetchone()[0] == 34
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout + r.stderr          # the surface check of a committed run passes: what was added is what the snapshot names
    assert "column kg.records.hdepth: added online" in r.stdout and "index kg.records_depth_name: built in" in r.stdout, r.stdout
    # kg_0036: its index keys on the column too, so it is built online after it; kg_0035's goes after the commit
    assert "index kg.records_depth_updated: built in" in r.stdout and "index kg.records_depth_name: dropped (retired by a revision)" in r.stdout, r.stdout
    with connect(cluster, name) as c:
        assert _hdepth(c)
        assert c.execute("SELECT epoch FROM kernel.schema_epoch WHERE branch = 'kg'").fetchone()[0] == KG_HEAD


def _rv(c) -> bool:
    return c.execute("SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'graph.nodes'::regclass AND attname = 'rv' AND NOT attisdropped)").fetchone()[0]


@pytest.mark.postgres
def test_graph_nodes_rv_is_added_online_outside_the_upgrade_transaction(db):
    """graph_0048 adds graph.nodes.rv with the online column step. Added in the upgrade's transaction, the column's exclusive lock on graph.nodes would be
    held until that transaction commits (its checks take seconds), and every reader of the table would queue behind it. Online, readers still queue behind
    each attempt of the step, up to its 2 s lock_timeout, and a reader that holds the table past the step's retries (about 7.5 s) fails the upgrade, which a
    later run completes. The reader here commits before the step can reach it, so the test pins only that the transaction holds no lock a reader waits for:
    a reader polling under a 1 s lock_timeout while the rest of the upgrade runs is never refused."""
    import threading
    import time

    import psycopg

    from .conftest import start_migrate
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    assert run_migrate(url).returncode == 0
    r = run_migrate(url, "downgrade", "graph_0047", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout + r.stderr
    with connect(cluster, name) as c:
        assert not _rv(c)
    holder = psycopg.connect(host="127.0.0.1", port=cluster.port, user="postgres", dbname=name)
    holder.execute("SELECT count(*) FROM graph.nodes")            # the reader's lock, held until the commit below
    refused: list[str] = []
    reads: list[int] = []
    stop = threading.Event()

    def poll() -> None:
        with connect(cluster, name) as c:
            c.execute("SET lock_timeout = '1s'")
            while not stop.is_set():
                try:
                    c.execute("SELECT count(*) FROM graph.nodes").fetchone()
                    reads.append(1)
                except psycopg.errors.LockNotAvailable as exc:
                    refused.append(str(exc).splitlines()[0])
                time.sleep(0.05)

    proc = start_migrate(url, PG_MIGRATE_RETRY_BASE_S="0.1")
    time.sleep(1.5)
    holder.commit()
    holder.close()
    poller = threading.Thread(target=poll)
    poller.start()
    try:
        out, _ = proc.communicate(timeout=MIGRATE_TIMEOUT_S)
    finally:
        stop.set()
        poller.join()
    assert proc.returncode == 0, out
    assert "column graph.nodes.rv: added online" in out, out
    # an upgrade that finished before the poller's first read would show nothing about readers
    assert reads, "the poller completed no read during the upgrade"
    assert refused == [], refused
    with connect(cluster, name) as c:
        assert _rv(c)
