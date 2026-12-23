"""The graph write capture tables (migration_0001): while a graph store is moved to PostgreSQL, each process that writes the graph
records the keys it is about to write, under its org, in a log it can only append to; it heartbeats its own row; one switch, written
only by the migrate role, says whether capture is on; the copy (the import role) reads every row in (txid, seq) order, below the
snapshot's xmin, and keeps a durable cursor."""
import psycopg
import pytest

from .conftest import run_migrate
from .test_integration import connect

ORG = "a" * 24
OTHER = "b" * 24      # used only to show that a write for another org is refused
INTENT = "INSERT INTO migration.graph_capture (org_id, epoch, pod, op, coll, key) VALUES (%s, 1, 'p1', 'N', 'records', %s) RETURNING seq, txid"
MARKER = "INSERT INTO migration.capture_marker (epoch, pod, coll, reason) VALUES (1, 'p1', 'records', 'org_unresolved') RETURNING seq"
BEAT = ("INSERT INTO migration.capture_heartbeat (pod, service, build, host, pid, epoch, floor_seq, seen_at) VALUES (%s, 'svc', 'b1', 'h', 1, 0, 1, now()) "
        "ON CONFLICT (owner_role, pod) DO UPDATE SET seen_at = now(), epoch = excluded.epoch")
XMIN = "pg_snapshot_xmin(pg_current_snapshot())::text::bigint"
# The copy's read: after a (txid, seq) cursor, and only transactions below the snapshot's xmin, which have all finished.
TXID_READ = f"SELECT txid, seq FROM migration.graph_capture WHERE (txid, seq) > (%s, %s) AND txid < {XMIN} ORDER BY txid, seq"
# The trap: a seq cursor with the same xmin bound. A lower seq can commit after a higher one, behind the cursor.
SEQ_READ = f"SELECT txid, seq FROM migration.graph_capture WHERE seq > %s AND txid < {XMIN} ORDER BY seq"


def as_service(c, role="pipeshub_connectors", org=ORG):
    c.execute("RESET ROLE")
    c.execute(f"SET ROLE {role}")
    c.execute("SELECT set_config('app.org_id', %s, false)", (org,))


def as_role(c, role):
    c.execute("RESET ROLE")
    c.execute("SELECT set_config('app.org_id', '', false)")
    c.execute(f"SET ROLE {role}")


def test_an_intent_is_appended_under_its_org_and_returns_its_position_and_transaction(rdb):
    cluster, name = rdb
    with connect(cluster, name) as c:
        as_service(c)
        with c.transaction():
            s1, t1 = c.execute(INTENT, (ORG, "r1")).fetchone()
            s2, t2 = c.execute(INTENT, (ORG, "r2")).fetchone()
            assert t1 == t2 == c.execute("SELECT pg_current_xact_id()::text::bigint").fetchone()[0]
        assert s2 == s1 + 1


def test_a_writer_cannot_choose_its_position_transaction_or_time(rdb):
    cluster, name = rdb
    with connect(cluster, name) as c:
        as_service(c)
        last = c.execute(INTENT, (ORG, "r0")).fetchone()[0]
        seq, txid, recent = c.execute(
            "INSERT INTO migration.graph_capture (org_id, epoch, pod, op, coll, key, seq, txid, at) "
            "VALUES (%s, 1, 'p1', 'N', 'records', 'r1', 1, 1, '2000-01-01') RETURNING seq, txid, at > now() - interval '1 minute'", (ORG,)).fetchone()
        assert (seq, recent) == (last + 1, True)
        assert txid != 1
        assert c.execute("INSERT INTO migration.capture_marker (epoch, pod, coll, reason, seq) VALUES (1, 'p1', 'records', 'ddl', 1) RETURNING seq").fetchone()[0] == last + 2


def test_an_intent_for_another_org_is_refused_and_another_orgs_intents_are_invisible(rdb):
    cluster, name = rdb
    with connect(cluster, name) as c:
        as_service(c, org=ORG)
        c.execute(INTENT, (ORG, "r1"))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):      # row-level security: new row violates the policy
            c.execute(INTENT, (OTHER, "r1"))
        as_service(c, org=OTHER)
        assert c.execute("SELECT count(*) FROM migration.graph_capture").fetchone()[0] == 0


@pytest.mark.parametrize("stmt", ["UPDATE migration.graph_capture SET key = 'x'", "DELETE FROM migration.graph_capture",
                                  "TRUNCATE migration.graph_capture",
                                  "UPDATE migration.capture_marker SET coll = 'x'", "DELETE FROM migration.capture_marker",
                                  "UPDATE migration.capture_control SET state = 'armed'",
                                  "SELECT setval('migration.capture_seq', 1)",
                                  "INSERT INTO migration.capture_cursor (consumer, upto_txid, upto_seq) VALUES ('graph', 0, 0)"])
def test_the_application_can_only_append_and_cannot_switch_capture(rdb, stmt):
    cluster, name = rdb
    with connect(cluster, name) as c:
        as_service(c)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(stmt)


@pytest.mark.parametrize("op, extra, ok", [
    ("N", {}, True), ("C", {"key": None}, True), ("C", {}, False), ("N", {"key": None}, False),
    ("P", {"edge_coll": "permission", "to_coll": "users", "to_key": "u1"}, True), ("P", {"edge_coll": "permission"}, False),
    ("E", {"edge_coll": "permission", "direction": "o"}, True), ("E", {}, False), ("E", {"direction": "o"}, False), ("N", {"direction": "o"}, False),
    ("F", {"field": "connectorId"}, True), ("F", {}, False), ("X", {}, False),
])
def test_each_operation_carries_exactly_the_fields_it_needs(rdb, op, extra, ok):
    cluster, name = rdb
    row = {"key": "k", **extra}
    cols = ", ".join(row)
    with connect(cluster, name) as c:
        as_service(c)
        stmt = f"INSERT INTO migration.graph_capture (org_id, epoch, pod, op, coll, {cols}) VALUES (%s, 1, 'p1', %s, 'records', {', '.join(['%s'] * len(row))})"
        if ok:
            c.execute(stmt, (ORG, op, *row.values()))
        else:
            with pytest.raises(psycopg.errors.CheckViolation):
                c.execute(stmt, (ORG, op, *row.values()))


def test_markers_and_intents_share_one_position_sequence_that_allocates_one_value_at_a_time(rdb):
    cluster, name = rdb
    with connect(cluster, name) as c:
        as_service(c)
        a = c.execute(INTENT, (ORG, "r1")).fetchone()[0]
        m = c.execute(MARKER).fetchone()[0]
        b = c.execute(INTENT, (ORG, "r2")).fetchone()[0]
        assert a < m < b
        c.execute("RESET ROLE")
        assert c.execute("SELECT cache_size FROM pg_sequences WHERE schemaname = 'migration' AND sequencename = 'capture_seq'").fetchone()[0] == 1
        # a marker names collections only: it has no org column and no key
        cols = {r[0] for r in c.execute("SELECT attname FROM pg_attribute WHERE attrelid = 'migration.capture_marker'::regclass AND attnum > 0")}
        assert not cols & {"org_id", "key", "to_key"}
        # the floor reads the last position handed out
        as_service(c)
        assert c.execute("SELECT last_value FROM migration.capture_seq").fetchone()[0] == b


def test_the_backlog_is_read_by_the_import_role_and_never_reads_zero_on_a_login_that_cannot_see_the_rows(rdb):
    cluster, name = rdb
    with connect(cluster, name) as c:
        as_service(c)
        first, first_txid = c.execute(INTENT, (ORG, "r1")).fetchone()
        c.execute(INTENT, (ORG, "r2"))
        c.execute(MARKER)
    # The migrate login (a member of the owner, no org bound) sees none of the rows under forced row security: a count there reads 0.
    with connect(cluster, name, "pipeshub_migrate") as m:
        assert m.execute("SELECT count(*) FROM migration.graph_capture").fetchone()[0] == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            m.execute("SELECT * FROM migration.capture_backlog(0, 0)")
    with connect(cluster, name) as c:
        as_role(c, "pipeshub_import")
        assert tuple(c.execute("SELECT pending, first_txid, markers FROM migration.capture_backlog(0, 0)").fetchone()) == (2, first_txid, 1)
        assert tuple(c.execute("SELECT pending, markers FROM migration.capture_backlog(%s, %s)", (first_txid, first)).fetchone()) == (1, 1)
        assert c.execute("SELECT count(*) FROM migration.graph_capture").fetchone()[0] == 2
        # the import role reads and keeps its cursor, and deletes nothing before retire
        c.execute("INSERT INTO migration.capture_cursor (consumer, upto_txid, upto_seq) VALUES ('graph', %s, %s) "
                  "ON CONFLICT (consumer) DO UPDATE SET upto_txid = excluded.upto_txid, upto_seq = excluded.upto_seq", (first_txid, first))
        # it neither deletes nor writes an intent: its table privilege is SELECT, whatever its row policy allows
        for stmt in ("DELETE FROM migration.graph_capture", "UPDATE migration.graph_capture SET key = 'x'",
                     f"INSERT INTO migration.graph_capture (org_id, epoch, pod, op, coll, key) VALUES ('{ORG}', 1, 'p1', 'N', 'records', 'r9')"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute(stmt)
    with connect(cluster, name) as c:
        as_service(c)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("SELECT * FROM migration.capture_backlog(0, 0)")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("UPDATE migration.capture_cursor SET upto_seq = 0")


def test_a_heartbeat_row_is_written_only_by_its_own_role_at_the_database_clock(rdb):
    cluster, name = rdb
    with connect(cluster, name) as c:
        as_service(c, "pipeshub_connectors")
        c.execute(BEAT, ("p1",))
        assert c.execute("SELECT owner_role FROM migration.capture_heartbeat").fetchone()[0] == "pipeshub_connectors"
        with pytest.raises(psycopg.errors.InsufficientPrivilege):          # a seen_at that is not the database's clock
            c.execute("UPDATE migration.capture_heartbeat SET seen_at = now() + interval '1 hour' WHERE pod = 'p1'")
        as_service(c, "pipeshub_indexing")
        assert c.execute("SELECT count(*) FROM migration.capture_heartbeat").fetchone()[0] == 0
        assert c.execute("UPDATE migration.capture_heartbeat SET epoch = 9 WHERE pod = 'p1'").rowcount == 0
        assert c.execute("DELETE FROM migration.capture_heartbeat WHERE pod = 'p1'").rowcount == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege):          # nor write a row in another role's name
            c.execute("INSERT INTO migration.capture_heartbeat (pod, owner_role, service, build, host, pid, epoch, floor_seq, seen_at) "
                      "VALUES ('p2', 'pipeshub_connectors', 's', 'b', 'h', 1, 0, 1, now())")
        # a pod name another role holds does not block this role: the key is (role, pod), and the other row is untouched
        c.execute(BEAT, ("p1",))
        c.execute(BEAT, ("p2",))
        as_role(c, "pipeshub_import")
        assert sorted(tuple(r) for r in c.execute("SELECT owner_role, pod, epoch FROM migration.capture_heartbeat")) == [
            ("pipeshub_connectors", "p1", 0), ("pipeshub_indexing", "p1", 0), ("pipeshub_indexing", "p2", 0)]
    with connect(cluster, name, "pipeshub_migrate") as m:   # the orchestrator sees every row and forgets a dead one
        assert m.execute("SELECT count(*) FROM migration.capture_heartbeat").fetchone()[0] == 3
        assert m.execute("DELETE FROM migration.capture_heartbeat WHERE pod = 'p2'").rowcount == 1


def read_by_txid(c, cursor):
    rows = [tuple(x) for x in c.execute(TXID_READ, cursor)]
    return rows, rows[-1] if rows else cursor


def read_by_seq(c, cursor):
    rows = [tuple(x) for x in c.execute(SEQ_READ, (cursor[1],))]
    return rows, rows[-1] if rows else cursor


def interleave(cluster, name, t2_xid_first, read):
    """T1 appends (the lower seq) and stays open; T2 appends (the higher seq) and commits; the copy reads; T1 commits; the copy reads
    on from its cursor. With t2_xid_first, T2 wrote earlier in its transaction, so it holds the lower txid."""
    with connect(cluster, name) as t1, connect(cluster, name) as t2, connect(cluster, name) as copy:
        as_service(t1)
        as_service(t2)
        as_role(copy, "pipeshub_import")
        t2.execute("BEGIN")
        if t2_xid_first:
            t2.execute("SELECT pg_current_xact_id()")
        t1.execute("BEGIN")
        seq1, txid1 = t1.execute(INTENT, (ORG, "k1")).fetchone()
        seq2, txid2 = t2.execute(INTENT, (ORG, "k2")).fetchone()
        t2.execute("COMMIT")
        assert seq1 < seq2 and (txid1 > txid2) == t2_xid_first
        while_open, cursor = read(copy, (0, 0))
        t1.execute("COMMIT")
        after, _ = read(copy, cursor)
    return (txid1, seq1), (txid2, seq2), while_open, while_open + after


@pytest.mark.parametrize("t2_xid_first", [False, True], ids=["t1-lower-txid", "t2-lower-txid"])
def test_a_txid_cursor_below_the_snapshot_xmin_skips_no_row_that_commits_after_a_higher_seq(rdb, t2_xid_first):
    cluster, name = rdb
    r1, r2, while_open, seen = interleave(cluster, name, t2_xid_first, read_by_txid)
    if not t2_xid_first:
        assert while_open == []          # T2's row waits behind the open T1, which holds the lower txid
    assert sorted(seen) == sorted([r1, r2])
    with connect(cluster, name) as c:   # the read walks the (txid, seq) index, not the whole table
        as_role(c, "pipeshub_import")
        c.execute("SET enable_seqscan = off")
        assert "graph_capture_by_txid" in "\n".join(x[0] for x in c.execute("EXPLAIN " + TXID_READ, (0, 0)))


def test_a_seq_cursor_with_the_same_xmin_bound_skips_a_lower_seq_that_commits_late(rdb):
    """Why the cursor is (txid, seq): T2 holds the lower txid and the higher seq and commits first; xmin is then T1's txid, so a seq
    cursor reads T2's row, moves past T1's seq, and never returns T1's row."""
    cluster, name = rdb
    r1, r2, _, seen = interleave(cluster, name, True, read_by_seq)
    assert r2 in seen and r1 not in seen


def test_a_heartbeat_always_reports_a_floor(rdb):
    """The feed holds at the lowest floor of the live writers; a row with no floor would be left out of min() and let it pass an
    unsettled write."""
    cluster, name = rdb
    with connect(cluster, name) as c:
        as_service(c)
        with pytest.raises(psycopg.errors.NotNullViolation):
            c.execute("INSERT INTO migration.capture_heartbeat (pod, service, build, host, pid, epoch, seen_at) "
                      "VALUES ('p1', 'svc', 'b1', 'h', 1, 0, now())")
        c.execute(BEAT, ("p1",))
        with pytest.raises(psycopg.errors.NotNullViolation):
            c.execute("UPDATE migration.capture_heartbeat SET floor_seq = NULL, seen_at = now() WHERE pod = 'p1'")
        with pytest.raises(psycopg.errors.CheckViolation):
            c.execute("UPDATE migration.capture_heartbeat SET floor_seq = -1, seen_at = now() WHERE pod = 'p1'")


def test_capture_starts_off_and_only_the_migrate_role_switches_it(rdb):
    cluster, name = rdb
    with connect(cluster, name) as c:
        as_service(c)
        assert tuple(c.execute("SELECT epoch, state FROM migration.capture_control").fetchone()) == (0, "off")
    with connect(cluster, name, "pipeshub_migrate") as m:
        m.execute("UPDATE migration.capture_control SET epoch = 1, state = 'planned', changed_at = clock_timestamp()")
        with pytest.raises(psycopg.errors.CheckViolation):
            m.execute("UPDATE migration.capture_control SET state = 'on'")
        with pytest.raises(psycopg.errors.UniqueViolation):
            m.execute("INSERT INTO migration.capture_control (only_row) VALUES (true)")


def test_the_module_downgrades_to_a_clean_catalog_and_upgrades_again(db):
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    assert (r := run_migrate(url)).returncode == 0, r.stdout
    r = run_migrate(url, "downgrade", "migration@base", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT count(*) FROM pg_namespace WHERE nspname = 'migration'").fetchone()[0] == 0
    assert (r := run_migrate(url)).returncode == 0, r.stdout
