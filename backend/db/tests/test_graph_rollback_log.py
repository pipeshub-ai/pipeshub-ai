"""The graph rollback log (migration_0002): once the graph store is switched to PostgreSQL, every write to graph.nodes and graph.edges logs
its keys in the writer's own transaction, so the switch can be undone by replaying those keys into the store it came from. One control
row, changed only by the owner, says whether writes are logged (logging), refused (held, closed) or left alone (off); every change of it
waits for every open graph writer, and the switch and the hand-over take the profile barrier (7341) before it."""
import re
import threading
import time
from pathlib import Path

import psycopg
import pytest

from db.lib import partitions, placement

from .conftest import run_migrate
from .test_integration import _pgbouncer, connect

ORG = "a" * 24
OTHER = "b" * 24      # used only to show that a write for another org is refused
NODE = "INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES (%s, 'records', %s, '{}')"
EDGE = "INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id) VALUES (%s, 'permission', 'users', %s, 'records', %s)"
PROFILE = "SELECT pg_advisory_xact_lock(7341, 1)"     # the profile barrier, which the store switch takes first
HELD = "graph writes held"
BACKEND = Path(__file__).resolve().parents[2]


def as_service(c, role="pipeshub_connectors", org=ORG):
    c.execute("RESET ROLE")
    c.execute(f"SET ROLE {role}")
    c.execute("SELECT set_config('app.org_id', %s, false)", (org,))


def move(m, to, epoch=None, profile=False):
    """Change the control as the migrate login, in one transaction."""
    with m.transaction():
        if profile:
            m.execute(PROFILE)
        m.execute("UPDATE migration.rollback_control SET state = %s, epoch = coalesce(%s, epoch)", (to, epoch))


def start_logging(cluster, name, epoch=1):
    with connect(cluster, name, "pipeshub_migrate") as m:
        move(m, "logging", epoch, profile=True)


def logged(cluster, name, after_seq=0):
    """Every logged key as (org, kind, coll, key, epoch); a pair's key is its four ends. after_seq: only rows logged after that seq."""
    with connect(cluster, name) as c:
        rows = c.execute("SELECT org_id, kind, coll, keys, epoch FROM migration.graph_rollback_log WHERE seq > %s ORDER BY seq",
                         (after_seq,)).fetchall()
    return {(o, k, coll, tuple(x) if isinstance(x, list) else x, e) for o, k, coll, keys, e in rows for x in keys}


def last_seq(cluster, name):
    with connect(cluster, name) as c:
        return c.execute("SELECT coalesce(max(seq), 0) FROM migration.graph_rollback_log").fetchone()[0]


def wait_for_lock_wait(cluster, name, pid):
    with connect(cluster, name) as c:
        for _ in range(200):
            if c.execute("SELECT count(*) FROM pg_locks WHERE pid = %s AND NOT granted", (pid,)).fetchone()[0]:
                return
            time.sleep(0.05)
    raise AssertionError(f"backend {pid} never waited for a lock")


def in_thread(fn):
    out = {}

    def run():
        try:
            out["value"] = fn()
        except Exception as e:      # handed back to the test thread
            out["error"] = e
    t = threading.Thread(target=run)
    t.start()
    return t, out


def test_nothing_is_logged_while_off(rdb):
    cluster, name = rdb
    with connect(cluster, name) as c:
        as_service(c)
        c.execute(NODE, (ORG, "r1"))
        c.execute(EDGE, (ORG, "u1", "r1"))
    assert logged(cluster, name) == set()


def test_every_graph_write_is_logged_with_its_keys_while_logging(rdb):
    cluster, name = rdb
    start_logging(cluster, name, epoch=3)
    with connect(cluster, name) as c:
        as_service(c)
        with c.transaction():
            c.execute("INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES (%s, 'records', 'r1', '{}'), (%s, 'records', 'r2', '{}')", (ORG, ORG))
            txid = c.execute("SELECT pg_current_xact_id()::text::bigint").fetchone()[0]
        c.execute("INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES (%s, 'records', 'r1', '{\"a\": 1}') "
                  "ON CONFLICT (org_id, coll, id) DO UPDATE SET doc = excluded.doc", (ORG,))
        before = last_seq(cluster, name)
        c.execute("UPDATE graph.nodes SET id = 'r3' WHERE org_id = %s AND coll = 'records' AND id = 'r2'", (ORG,))     # a key change: both keys
        assert logged(cluster, name, before) == {(ORG, "N", "records", "r2", 3), (ORG, "N", "records", "r3", 3)}
        c.execute("DELETE FROM graph.nodes WHERE org_id = %s AND coll = 'records' AND id = 'r1'", (ORG,))
        c.execute("MERGE INTO graph.nodes t USING (SELECT %s::text AS org_id, 'r4'::text AS id) s ON t.org_id = s.org_id AND t.coll = 'records' AND t.id = s.id "
                  "WHEN NOT MATCHED THEN INSERT (org_id, coll, id, doc) VALUES (s.org_id, 'records', s.id, '{}')", (ORG,))
        c.execute(EDGE, (ORG, "u1", "r3"))
        before = last_seq(cluster, name)
        c.execute("UPDATE graph.edges SET to_id = 'r4' WHERE org_id = %s AND to_id = 'r3'", (ORG,))
        assert logged(cluster, name, before) == {(ORG, "P", "permission", ("users", "u1", "records", "r3"), 3),
                                                 (ORG, "P", "permission", ("users", "u1", "records", "r4"), 3)}
        c.execute("DELETE FROM graph.edges WHERE org_id = %s", (ORG,))
        c.execute("UPDATE graph.nodes SET doc = '{}' WHERE false")          # a statement that changes no row logs nothing
    with connect(cluster, name) as c:        # COPY into a table under row-level security is refused to every role but the superuser
        with c.cursor().copy("COPY graph.nodes (org_id, coll, id, doc) FROM STDIN") as cp:
            cp.write_row((ORG, "files", "f1", "{}"))
    assert logged(cluster, name) == {
        (ORG, "N", "records", "r1", 3), (ORG, "N", "records", "r2", 3), (ORG, "N", "records", "r3", 3), (ORG, "N", "records", "r4", 3),
        (ORG, "N", "files", "f1", 3),
        (ORG, "P", "permission", ("users", "u1", "records", "r3"), 3), (ORG, "P", "permission", ("users", "u1", "records", "r4"), 3)}
    with connect(cluster, name) as c:
        first = c.execute("SELECT txid, keys FROM migration.graph_rollback_log ORDER BY seq LIMIT 1").fetchone()
        assert (first[0], sorted(first[1])) == (txid, ["r1", "r2"])
        assert c.execute("SELECT count(*) FROM migration.graph_rollback_log WHERE keys = '[]' OR jsonb_typeof(keys) <> 'array'").fetchone()[0] == 0


def test_a_write_under_session_replication_role_replica_is_logged(rdb):
    cluster, name = rdb
    start_logging(cluster, name)
    with connect(cluster, name) as c:        # the superuser: no one else may set the replication role
        c.execute("SET session_replication_role = replica")
        c.execute(NODE, (ORG, "r1"))
    assert logged(cluster, name) == {(ORG, "N", "records", "r1", 1)}


def test_a_writer_can_neither_write_nor_read_the_log_nor_move_the_control(rdb):
    cluster, name = rdb
    start_logging(cluster, name)
    with connect(cluster, name) as c:
        as_service(c)
        c.execute(NODE, (ORG, "r1"))
        for stmt in (f"INSERT INTO migration.graph_rollback_log (org_id, epoch, kind, coll, keys) VALUES ('{ORG}', 1, 'N', 'records', '[\"x\"]')",
                     "UPDATE migration.graph_rollback_log SET keys = '[]'", "DELETE FROM migration.graph_rollback_log",
                     "SELECT count(*) FROM migration.graph_rollback_log", "UPDATE migration.rollback_control SET state = 'off'"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute(stmt)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):    # row-level security on the graph: another org's write is refused, and so not logged
            c.execute(NODE, (OTHER, "r2"))
    assert logged(cluster, name) == {(ORG, "N", "records", "r1", 1)}
    with connect(cluster, name) as c:        # the copy back reads every row
        c.execute("SET ROLE pipeshub_import")
        assert c.execute("SELECT count(*) FROM migration.graph_rollback_log").fetchone()[0] == 1


@pytest.mark.parametrize("state", ["held", "closed"])
def test_held_and_closed_refuse_every_graph_write_and_reads_go_on(rdb, state):
    cluster, name = rdb
    with connect(cluster, name) as c:
        as_service(c)
        c.execute(NODE, (ORG, "r1"))
    start_logging(cluster, name)
    with connect(cluster, name, "pipeshub_migrate") as m:
        move(m, "held")
        if state == "closed":
            move(m, "closed", profile=True)
    with connect(cluster, name) as c:
        as_service(c)
        for stmt, args in ((NODE, (ORG, "r2")), ("UPDATE graph.nodes SET doc = '{}' WHERE org_id = %s", (ORG,)),
                           ("DELETE FROM graph.nodes WHERE org_id = %s", (ORG,)), (EDGE, (ORG, "u1", "r1"))):
            with pytest.raises(psycopg.errors.ReadOnlySqlTransaction, match=HELD):
                c.execute(stmt, args)
        assert c.execute("SELECT count(*) FROM graph.nodes").fetchone()[0] == 1


@pytest.mark.parametrize("isolation", ["REPEATABLE READ", "SERIALIZABLE"])
def test_a_graph_write_that_is_not_read_committed_is_refused(rdb, isolation):
    """A transaction whose snapshot was taken before the switch would read the control as it was and write unlogged: refused, before and
    after the switch alike, so no writer depends on when its snapshot was taken."""
    cluster, name = rdb
    with connect(cluster, name) as c:
        as_service(c)
        c.execute(f"BEGIN ISOLATION LEVEL {isolation}")
        c.execute("SELECT count(*) FROM graph.nodes")
        start_logging(cluster, name)
        with pytest.raises(psycopg.errors.InvalidTransactionState):
            c.execute(NODE, (ORG, "r1"))
        c.execute("ROLLBACK")
        c.execute(f"BEGIN ISOLATION LEVEL {isolation}")
        with pytest.raises(psycopg.errors.InvalidTransactionState):
            c.execute(NODE, (ORG, "r1"))
        c.execute("ROLLBACK")
    assert logged(cluster, name) == set()


def test_a_control_change_waits_for_every_open_graph_writer(rdb):
    """The barrier is the control's own: an update of the control takes the lock whoever runs it, so no caller can skip it."""
    cluster, name = rdb
    with connect(cluster, name) as w, connect(cluster, name, "pipeshub_migrate") as m:
        as_service(w)
        w.execute("BEGIN")
        w.execute(NODE, (ORG, "r1"))
        m.execute("SET lock_timeout = '300ms'")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            move(m, "logging", 1, profile=True)
        w.execute("COMMIT")
        move(m, "logging", 1, profile=True)
        assert m.execute("SELECT state FROM migration.rollback_control").fetchone()[0] == "logging"


@pytest.mark.parametrize("frm, to", [("off", "logging"), ("logging", "held")])
def test_a_write_queued_behind_a_control_change_acts_on_the_state_it_commits(rdb, frm, to):
    """A writer that reaches the graph while a control change is open waits for its commit and then reads the new state: it is logged
    once logging is on, and refused once writes are held. Never written under the old state after the change."""
    cluster, name = rdb
    if frm == "logging":
        start_logging(cluster, name)
    with connect(cluster, name, "pipeshub_migrate") as h, connect(cluster, name) as u:
        as_service(u)
        pid = u.execute("SELECT pg_backend_pid()").fetchone()[0]
        h.execute("BEGIN")
        if to == "logging":
            h.execute(PROFILE)
        h.execute("UPDATE migration.rollback_control SET state = %s, epoch = %s", (to, 1))
        t, out = in_thread(lambda: u.execute(NODE, (ORG, "r1")))
        wait_for_lock_wait(cluster, name, pid)
        h.execute("COMMIT")
        t.join(30)
    if to == "logging":
        assert "error" not in out, out
        assert logged(cluster, name) == {(ORG, "N", "records", "r1", 1)}
    else:
        assert isinstance(out.get("error"), psycopg.errors.ReadOnlySqlTransaction), out
        assert logged(cluster, name) == set()


def test_the_switch_and_the_hand_over_take_the_profile_barrier_before_the_graph_lock(rdb):
    cluster, name = rdb
    with connect(cluster, name, "pipeshub_migrate") as m:
        with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
            move(m, "logging", 1)
        move(m, "logging", 1, profile=True)
        move(m, "held")
        with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
            move(m, "closed")
        move(m, "closed", profile=True)


def test_a_switch_waits_for_a_fenced_unit_without_a_deadlock(rdb):
    """A write unit takes the profile barrier shared at its start (kernel.assert_profile_epoch) and then the graph's ROW EXCLUSIVE. The
    switch takes the barrier first, so it waits for the unit to end; the other order would wait on each other."""
    cluster, name = rdb
    with connect(cluster, name) as u, connect(cluster, name, "pipeshub_migrate") as s:
        as_service(u)
        u.execute("BEGIN")
        u.execute("SELECT pg_try_advisory_xact_lock_shared(7341, 1)")
        pid = s.execute("SELECT pg_backend_pid()").fetchone()[0]
        s.execute("SET lock_timeout = '20s'")
        t, out = in_thread(lambda: move(s, "logging", 1, profile=True))
        wait_for_lock_wait(cluster, name, pid)
        u.execute(NODE, (ORG, "r1"))
        u.execute("COMMIT")
        t.join(30)
        assert "error" not in out, out
    assert logged(cluster, name) == set()          # the unit committed before logging was on


def test_a_control_change_does_not_deadlock_with_a_writer_that_takes_edges_before_nodes(rdb):
    """Records removal deletes edges, then nodes. A change that held the nodes lock while it waited for edges would wait on that writer
    while the writer waited on it, and one of the two would be aborted (40P01)."""
    cluster, name = rdb
    start_logging(cluster, name)
    with connect(cluster, name) as c:
        as_service(c)
        c.execute(NODE, (ORG, "r1"))
        c.execute(EDGE, (ORG, "u1", "r1"))
    with connect(cluster, name) as w, connect(cluster, name, "pipeshub_migrate") as m:
        as_service(w)
        w.execute("BEGIN")
        w.execute("DELETE FROM graph.edges WHERE org_id = %s", (ORG,))
        pid = m.execute("SELECT pg_backend_pid()").fetchone()[0]
        m.execute("SET lock_timeout = '20s'")
        t, out = in_thread(lambda: move(m, "held"))
        wait_for_lock_wait(cluster, name, pid)
        w.execute("DELETE FROM graph.nodes WHERE org_id = %s", (ORG,))
        w.execute("COMMIT")
        t.join(30)
        assert "error" not in out, out
        assert m.execute("SELECT state FROM migration.rollback_control").fetchone()[0] == "held"
    assert logged(cluster, name) == {(ORG, "N", "records", "r1", 1), (ORG, "P", "permission", ("users", "u1", "records", "r1"), 1)}


WINDOW = "INSERT INTO kernel.restore_window (org, until) VALUES (%s, now() + interval '1 hour')"


def test_no_control_change_while_a_restore_window_is_open(rdb):
    """The restore role writes unlogged and is not held, so a window and a switch that can be undone never overlap."""
    cluster, name = rdb
    with connect(cluster, name, "pipeshub_migrate") as m:
        m.execute(WINDOW, (OTHER,))
        with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState, match="restore window is open"):
            move(m, "logging", 1, profile=True)
        m.execute("DELETE FROM kernel.restore_window")
        move(m, "logging", 1, profile=True)
        for state in ("logging", "held"):
            if state == "held":
                move(m, "held")
            with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState, match="opens only while the graph rollback control is off"):
                m.execute(WINDOW, (OTHER,))
        move(m, "logging")
        move(m, "off")
        m.execute(WINDOW, (OTHER,))


@pytest.mark.parametrize("first", ["control", "window"])
def test_a_window_and_a_control_change_that_overlap_refuse_the_second(rdb, first):
    """Both sides meet on the control row's lock: the second waits for the first to commit and then sees it."""
    cluster, name = rdb
    with connect(cluster, name, "pipeshub_migrate") as a, connect(cluster, name, "pipeshub_migrate") as b:
        pid = b.execute("SELECT pg_backend_pid()").fetchone()[0]
        a.execute("BEGIN")
        if first == "control":
            a.execute(PROFILE)
            a.execute("UPDATE migration.rollback_control SET state = 'logging', epoch = 1")
            t, out = in_thread(lambda: b.execute(WINDOW, (OTHER,)))
        else:
            a.execute(WINDOW, (OTHER,))
            t, out = in_thread(lambda: move(b, "logging", 1, profile=True))
        wait_for_lock_wait(cluster, name, pid)
        a.execute("COMMIT")
        t.join(30)
        assert isinstance(out.get("error"), psycopg.errors.ObjectNotInPrerequisiteState), out
        state, windows = a.execute("SELECT state, (SELECT count(*) FROM kernel.restore_window) FROM migration.rollback_control").fetchone()
    assert (state, windows) == (("logging", 0) if first == "control" else ("off", 1))


def test_a_control_change_that_is_not_read_committed_is_refused(rdb):
    """Its read of the restore window must see a window that committed while it waited for the control row."""
    cluster, name = rdb
    with connect(cluster, name, "pipeshub_migrate") as m:
        with pytest.raises(psycopg.errors.InvalidTransactionState, match="READ COMMITTED"):
            with m.transaction():
                m.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                m.execute(PROFILE)
                m.execute("UPDATE migration.rollback_control SET state = 'logging', epoch = 1")


def test_only_the_listed_control_transitions_are_allowed(rdb):
    cluster, name = rdb
    refused = psycopg.errors.ObjectNotInPrerequisiteState
    with connect(cluster, name, "pipeshub_migrate") as m:
        for to, epoch, profile in (("held", None, False), ("closed", None, True), ("off", None, False), ("logging", 0, True)):
            with pytest.raises(refused):
                move(m, to, epoch, profile)
        move(m, "logging", 1, profile=True)
        for to, epoch, profile in (("logging", None, True), ("closed", None, True), ("held", 2, False)):
            with pytest.raises(refused):
                move(m, to, epoch, profile)
        move(m, "held")
        with pytest.raises(refused):
            move(m, "off")
        move(m, "logging")
        move(m, "held")
        move(m, "closed", profile=True)
        with pytest.raises(refused):
            move(m, "logging", 2, profile=True)
        move(m, "off")
        with pytest.raises(refused):            # a new window needs a new epoch
            move(m, "logging", 1, profile=True)
        move(m, "logging", 2, profile=True)
        move(m, "off")
        assert m.execute("SELECT state, epoch FROM migration.rollback_control").fetchone() == ("off", 2)
        with pytest.raises(psycopg.errors.UniqueViolation):
            m.execute("INSERT INTO migration.rollback_control (only_row) VALUES (true)")


@pytest.mark.parametrize("table", ["nodes", "edges"])
def test_truncating_a_graph_table_is_refused_without_the_kg_trigger(rdb, table):
    cluster, name = rdb
    with connect(cluster, name) as c:
        c.execute(f"ALTER TABLE graph.{table} DISABLE TRIGGER kg_{table}_truncate")
        with pytest.raises(psycopg.errors.FeatureNotSupported, match="rollback"):
            c.execute(f"TRUNCATE graph.{table}")


def test_every_role_that_writes_the_graph_can_log_and_no_service_writes_a_leaf(rdb):
    cluster, name = rdb
    with connect(cluster, name) as c:
        writers = {r for (r,) in c.execute(
            "SELECT DISTINCT a.grantee::regrole::text FROM pg_class t, aclexplode(t.relacl) a "
            "WHERE t.oid IN ('graph.nodes'::regclass, 'graph.edges'::regclass) AND a.privilege_type IN ('INSERT', 'UPDATE', 'DELETE')")}
        assert {"pipeshub_connectors", "pipeshub_indexing", "pipeshub_query"} <= writers
        # the owner owns both tables; the restore role loads an org that has no rows yet (db.restore_window), so there is nothing to roll back
        for role in writers - {"pipeshub_owner", "pipeshub_restore"}:
            assert c.execute("SELECT has_table_privilege(%s, 'migration.graph_rollback_log', 'INSERT') "
                             "AND has_table_privilege(%s, 'migration.rollback_control', 'SELECT')", (role, role)).fetchone()[0], role
        leaf_writers = {r for (r,) in c.execute(
            "SELECT DISTINCT a.grantee::regrole::text FROM pg_inherits i JOIN pg_class t ON t.oid = i.inhrelid, aclexplode(t.relacl) a "
            "WHERE t.relnamespace = 'graph'::regnamespace AND (t.relname LIKE 'nodes%%' OR t.relname LIKE 'edges%%') AND a.privilege_type <> 'SELECT'")}
        assert leaf_writers <= {"pipeshub_owner", "pipeshub_restore"}
        triggers = c.execute("SELECT tgname, tgenabled FROM pg_trigger WHERE tgrelid IN ('graph.nodes'::regclass, 'graph.edges'::regclass) "
                             "AND tgname LIKE 'rollback%%'").fetchall()
        assert len(triggers) == 8 and {e for _, e in triggers} == {"A"}, triggers
    # A leaf attached or detached runs no DML trigger: nothing in the product moves a graph leaf.
    assert not [r for r in placement.ROOTS if r.startswith("graph.")]
    assert not [t for t in partitions.TABLES if partitions._root(t).startswith("graph.")]
    pattern = re.compile(r"(ATTACH|DETACH)\s+PARTITION\s+\"?graph\b", re.I)
    hits = [str(p) for p in BACKEND.rglob("*") if p.suffix in (".py", ".sql", ".ts") and "node_modules" not in p.parts
            and p.is_file() and pattern.search(p.read_text(encoding="utf-8", errors="replace"))]
    assert hits == []


def test_writes_through_a_transaction_pooler_are_logged_and_held(rdb, tmp_path):
    """The services reach PostgreSQL through a transaction pooler with the kernel's reset query: the log trigger reads only its own
    transaction, so two clients that share one server connection are each logged under their own transaction, and both are held."""
    cluster, name = rdb
    start_logging(cluster, name)

    def unit(c, stmt, args):
        with c.transaction():
            c.execute("SET LOCAL ROLE pipeshub_connectors")
            c.execute("SELECT set_config('app.org_id', %s, true)", (ORG,))
            c.execute(stmt, args)
            return c.execute("SELECT pg_current_xact_id()::text::bigint").fetchone()[0]
    with _pgbouncer(cluster, name, tmp_path, ["postgres"], pool_size=1) as port:
        pooled = {"host": "127.0.0.1", "port": port, "user": "postgres", "dbname": name, "autocommit": True, "prepare_threshold": None}
        with psycopg.connect(**pooled) as a, psycopg.connect(**pooled) as b:
            ta = unit(a, NODE, (ORG, "r1"))
            tb = unit(b, EDGE, (ORG, "u1", "r1"))
            with connect(cluster, name, "pipeshub_migrate") as m:
                move(m, "held")
            for c, stmt, args in ((a, NODE, (ORG, "r2")), (b, EDGE, (ORG, "u2", "r1"))):
                with pytest.raises(psycopg.errors.ReadOnlySqlTransaction, match=HELD):
                    unit(c, stmt, args)
    assert logged(cluster, name) == {(ORG, "N", "records", "r1", 1), (ORG, "P", "permission", ("users", "u1", "records", "r1"), 1)}
    with connect(cluster, name) as c:
        assert sorted(t for (t,) in c.execute("SELECT txid FROM migration.graph_rollback_log")) == sorted([ta, tb])


def test_the_module_downgrades_to_its_first_revision_and_upgrades_again(db):
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    assert (r := run_migrate(url)).returncode == 0, r.stdout
    r = run_migrate(url, "downgrade", "migration_0001", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT to_regclass('migration.graph_rollback_log') IS NULL AND to_regclass('migration.rollback_control') IS NULL").fetchone()[0]
        assert c.execute("SELECT count(*) FROM pg_trigger WHERE tgname LIKE 'rollback%'").fetchone()[0] == 0
        c.execute(NODE, (ORG, "r1"))
    assert (r := run_migrate(url)).returncode == 0, r.stdout
