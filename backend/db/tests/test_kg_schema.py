"""The kg schema (kg_0001): the typed tables are read-only to the graph services, every row belongs to one organisation, and the change log refuses an
empty entry. The services write only the change log (the capture triggers, kg_0004); the typed tables are written by the vetted writers alone."""
import psycopg
import pytest

from .test_integration import connect

TABLES = ("node_keys", "records", "links", "scope_members", "principal_closure", "scope_classes", "class_literals", "graph_changes", "projection_state", "scopes", "counts")
READERS = ("pipeshub_connectors", "pipeshub_indexing", "pipeshub_query")


def test_the_graph_services_read_the_tables_and_nothing_can_write_them(rdb):
    cluster, name = rdb
    with connect(cluster, name) as c:
        for role in READERS:
            for t in TABLES:
                assert c.execute("SELECT has_table_privilege(%s, %s, 'SELECT')", (role, f"kg.{t}")).fetchone()[0], (role, t)
                for priv in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                    if (t, priv) == ("graph_changes", "INSERT"):      # the capture trigger inserts as the role that wrote the graph (kg_0004): the one write the services hold
                        assert c.execute("SELECT has_table_privilege(%s, %s, %s)", (role, f"kg.{t}", priv)).fetchone()[0], role
                        continue
                    assert not c.execute("SELECT has_table_privilege(%s, %s, %s)", (role, f"kg.{t}", priv)).fetchone()[0], (role, t, priv)
        # no column-level write either (a column grant does not show in the table privilege)
        for role in READERS:
            assert c.execute("SELECT count(*) FROM pg_attribute a WHERE a.attrelid = ANY(%s::regclass[]) AND a.attnum > 0 AND NOT a.attisdropped"
                             " AND (has_column_privilege(%s, a.attrelid, a.attnum, 'INSERT') OR has_column_privilege(%s, a.attrelid, a.attnum, 'UPDATE'))",
                             ([f"kg.{t}" for t in TABLES if t != "graph_changes"], role, role)).fetchone()[0] == 0, role


@pytest.mark.parametrize("role", ["pipeshub_node", "pipeshub_kv", "pipeshub_jobs"])
def test_other_services_hold_nothing_on_kg(rdb, role):
    cluster, name = rdb
    with connect(cluster, name) as c:
        # the jobs role reads and deletes the analyze requests (kg_0016, the maintenance worker) and nothing else of kg
        assert c.execute("SELECT has_schema_privilege(%s, 'kg', 'USAGE')", (role,)).fetchone()[0] == (role == "pipeshub_jobs")
        for t in TABLES:
            assert not c.execute("SELECT has_table_privilege(%s, %s, 'SELECT, INSERT, UPDATE, DELETE')", (role, f"kg.{t}")).fetchone()[0], t
        held = [p for p in ("SELECT", "INSERT", "UPDATE", "DELETE") if c.execute("SELECT has_table_privilege(%s, 'kg.analyze_requests', %s)", (role, p)).fetchone()[0]]
        assert held == (["SELECT", "DELETE"] if role == "pipeshub_jobs" else [])


def test_every_table_has_a_row_policy_for_its_organisation(rdb):
    cluster, name = rdb
    with connect(cluster, name) as c:
        for t in TABLES:
            assert c.execute("SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE oid = %s::regclass", (f"kg.{t}",)).fetchone()[0], t
        assert [tuple(r) for r in c.execute("SELECT rule, object FROM kernel.rls_violations WHERE object LIKE 'kg.%'")] == []


def test_the_change_log_refuses_an_entry_that_names_no_node(rdb):
    cluster, name = rdb
    with connect(cluster, name) as c:
        with pytest.raises(psycopg.errors.CheckViolation):
            c.execute("INSERT INTO kg.graph_changes (org_id, ends) VALUES (%s, '{}')", ("a" * 24,))      # a valid org id: only the ends check can refuse it


@pytest.mark.parametrize("role", READERS)
def test_a_service_logs_a_change_only_through_the_capture_trigger(rdb, role):
    """kg_0022: the INSERT the services hold on the change log is for the capture trigger alone. A row a service inserts itself names keys the worker would re-project
    (or a whole connector as pending), so it is refused; a write of the graph still logs its keys, and the demotion request (one constant key) is still taken."""
    from .rls_fixture import ORG_A
    from .test_vetted_pins import unit
    cluster, name = rdb
    with connect(cluster, name) as c:
        for row in ("(org_id, ends) VALUES (%s, ARRAY['3:forged'])", "(org_id, app_id, ends) VALUES (%s, 'app1', ARRAY['3:@demote', '3:forged'])",
                    "(org_id, ends) SELECT %s, ARRAY['3:forged'] FROM generate_series(1, 2)"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match="capture triggers"), unit(c, role, ORG_A):
                c.execute(f"INSERT INTO kg.graph_changes {row}", (ORG_A,))
        with unit(c, role, ORG_A):
            c.execute("INSERT INTO kg.graph_changes (org_id, app_id, ends) VALUES (%s, 'app1', ARRAY['3:@demote'])", (ORG_A,))
        assert c.execute("SELECT app_id, ends FROM kg.graph_changes WHERE org_id = %s", (ORG_A,)).fetchall() == [("app1", ["3:@demote"])]
        c.execute("DELETE FROM kg.graph_changes")
        if c.execute("SELECT has_table_privilege(%s, 'graph.nodes', 'INSERT')", (role,)).fetchone()[0]:
            with unit(c, role, ORG_A):
                c.execute("INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES (%s, 'records', 'r1', %s::jsonb)", (ORG_A, '{"connectorId": "app1"}'))
            assert c.execute("SELECT app_id, ends FROM kg.graph_changes WHERE org_id = %s", (ORG_A,)).fetchall() == [("app1", ["3:r1"])]


def test_the_graph_carries_the_eight_capture_triggers_and_refuses_a_truncate(rdb):
    """Statement triggers on the partitioned parents (always enabled, so a replica session logs too); a truncate of either table is refused."""
    cluster, name = rdb
    with connect(cluster, name) as c:
        rows = {tuple(r) for r in c.execute("SELECT tgrelid::regclass::text, tgname, tgenabled FROM pg_trigger WHERE tgrelid IN ('graph.nodes'::regclass, 'graph.edges'::regclass) AND NOT tgisinternal")}
        assert rows == ({(t, f"kg_{t.split('.')[1]}_{ev}", "A") for t in ("graph.nodes", "graph.edges") for ev in ("insert", "update", "delete", "truncate")}
                        | {(t, f"stats_{t.split('.')[1]}_{ev}", "A") for t in ("graph.nodes", "graph.edges") for ev in ("insert", "update", "delete")}      # graph_0021's log
                        | {(t, f"rollback_{x}", "A") for t in ("graph.nodes", "graph.edges")
                           for x in ("log_insert", "log_update", "log_delete", "truncate")}      # migration_0002's rollback log
                        | {("graph.nodes", x, "A") for x in ("record_attr_rev", "record_type_rows_bump_records_ins", "record_type_rows_bump_records_upd",
                                                             "deletion_log_nodes")}      # the record revision and the deletion log
                        | {("graph.nodes", f"record_status_{ev}", "A") for ev in ("insert", "update", "delete")})      # graph_0053's status rows
        with pytest.raises(psycopg.errors.FeatureNotSupported):
            c.execute("TRUNCATE graph.edges")


def test_a_downgrade_takes_the_schema_away_and_an_upgrade_brings_it_back(db):
    from .conftest import run_migrate
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    assert run_migrate(url).returncode == 0
    r = run_migrate(url, "downgrade", "kg@base", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert c.execute("SELECT to_regnamespace('kg')").fetchone()[0] is None
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
    assert run_migrate(url).returncode == 0


def test_the_records_carry_the_three_counter_triggers(rdb):
    """kg_0015: statement triggers on kg.records for the counter deltas; the function is a reviewed exemption pinned to its body."""
    cluster, name = rdb
    with connect(cluster, name) as c:
        rows = {tuple(r) for r in c.execute("SELECT tgname, tgfoid::regprocedure::text FROM pg_trigger WHERE tgrelid = 'kg.records'::regclass AND NOT tgisinternal")}
        assert rows == {(f"kg_records_{kind}_{ev}", fn) for ev in ("insert", "update", "delete")
                        for kind, fn in (("count", "kg.count_change()"), ("mark", "kg.write_mark()"), ("depth", "kg.depth_stale()"))}
        assert c.execute("SELECT count(*) FROM kernel.trigger_exemptions WHERE proc = 'kg.count_change()'::regprocedure").fetchone()[0] == 1
        # kg_0034: the write marks of kg.links too, by the same reviewed function
        links = {tuple(r) for r in c.execute("SELECT tgname, tgfoid::regprocedure::text FROM pg_trigger WHERE tgrelid = 'kg.links'::regclass AND NOT tgisinternal")}
        assert links == {(f"kg_links_{kind}_{ev}", fn) for ev in ("insert", "update", "delete") for kind, fn in (("mark", "kg.write_mark()"), ("depth", "kg.depth_stale()"))}
        assert c.execute("SELECT count(*) FROM kernel.trigger_exemptions WHERE proc = 'kg.write_mark()'::regprocedure").fetchone()[0] == 1
        # a restore keeps no counter row: the worker counts the restored connectors whole again
        assert [tuple(r) for r in c.execute("SELECT tgname, tgfoid::regprocedure::text FROM pg_trigger WHERE tgrelid = 'kg.counts'::regclass AND NOT tgisinternal")] == \
            [("kg_counts_restore", "kg.count_restored()")]


def test_the_capture_finds_a_written_files_records_by_key_and_reads_no_other_type_edge(rdb):
    """kg_0040: the function runs with enable_nestloop = off; the lookup of a file's records must still be one by key, not a read of every isOfType edge."""
    from .rls_fixture import ORG_A
    cluster, name = rdb
    with connect(cluster, name) as c:
        c.execute("INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT %s, 'records', 'r' || i, '{\"connectorId\": \"app1\"}' FROM generate_series(1, 5000) i", (ORG_A,))
        c.execute("INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, doc) SELECT %s, 'isOfType', 'records', 'r' || i, 'files', 'f' || i, '{}'"
                  " FROM generate_series(1, 5000) i", (ORG_A,))
        c.execute("ANALYZE graph.nodes")
        c.execute("ANALYZE graph.edges")
        read = "SELECT coalesce(sum(coalesce(seq_tup_read, 0) + coalesce(idx_tup_fetch, 0)), 0) FROM pg_stat_xact_user_tables WHERE schemaname = 'graph' AND relname LIKE %s"
        for write in ("INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES (%s, 'files', 'f7', '{\"isFile\": true}')",
                      "UPDATE graph.nodes SET doc = '{\"isFile\": false}' WHERE org_id = %s AND coll = 'files' AND id = 'f7'",
                      "DELETE FROM graph.nodes WHERE org_id = %s AND coll = 'files' AND id = 'f7'"):
            c.execute("DELETE FROM kg.graph_changes")
            c.execute("SELECT pg_stat_force_next_flush()")       # the counts of the statements before are still this session's own for up to a second
            with c.transaction():
                c.execute(write, (ORG_A,))
                edges, nodes = (c.execute(read, (t,)).fetchone()[0] for t in ("edges%", "nodes%"))
            assert edges < 50 and nodes < 50, (write, edges, nodes)
            assert ("app1", ["3:r7"]) in c.execute("SELECT app_id, ends FROM kg.graph_changes WHERE org_id = %s", (ORG_A,)).fetchall(), write


def test_the_capture_looks_up_by_key_in_a_session_that_first_wrote_on_an_empty_graph(rdb):
    """The function has no parameter, so a session keeps the plan of its first write until the tables are analysed: one made on an empty graph must not become a read of
    everything written since for each file or edge."""
    from .rls_fixture import ORG_A
    cluster, name = rdb
    nodes = "INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT %s, %s, left(%s, 1) || i, '{\"connectorId\": \"app1\"}' FROM generate_series(%s::int, %s::int) i"
    edges = "INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id) SELECT %s, 'isOfType', 'records', 'r' || i, 'files', 'f' || i FROM generate_series(%s::int, %s::int) i"
    read = "SELECT coalesce(sum(coalesce(seq_tup_read, 0) + coalesce(idx_tup_fetch, 0)), 0) FROM pg_stat_xact_user_tables WHERE schemaname = 'graph'"
    with connect(cluster, name) as c:
        c.execute("ANALYZE graph.nodes")          # the migrate job leaves the tables of a new installation analysed and empty
        c.execute("ANALYZE graph.edges")
    with connect(cluster, name) as c, c.transaction():
        for first, last in ((0, 0), (1, 2000)):
            c.execute(edges, (ORG_A, first, last))
            c.execute(nodes, (ORG_A, "records", "records", first, last))
            c.execute(nodes, (ORG_A, "files", "files", first, last // 20))
        before = c.execute(read).fetchone()[0]
        c.execute(nodes, (ORG_A, "files", "files", 101, 200))
        c.execute(edges, (ORG_A, 2001, 2100))
        assert c.execute(read).fetchone()[0] - before < 1000


def test_the_capture_logs_an_edge_under_the_connector_of_the_node_it_names(rdb):
    """kg_0041: a change of an edge waits on the connector of its record or group, found by key; a principal's, or one of a node that is not there, on the whole organisation. The
    rows that leave their node where it is are marked: a grant, a membership, a link to a connector, and a connector's own fields unless it changes organisation."""
    from .rls_fixture import ORG_A
    cluster, name = rdb
    edge = "INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, doc) SELECT %s, c, fc, f, tc, t, d::jsonb FROM (VALUES {}) v(c, fc, f, tc, t, d)"
    parent = '{"relationshipType": "PARENT_CHILD"}'
    with connect(cluster, name) as c:
        def logged(sql: str, *args) -> set:
            c.execute("DELETE FROM kg.graph_changes")
            c.execute(sql, args)
            return {(a, g, tuple(sorted(e))) for a, g, e in c.execute("SELECT app_id, grant_only, ends FROM kg.graph_changes WHERE org_id = %s", (ORG_A,)).fetchall()}
        c.execute("INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT %s, 'records', 'e' || i, jsonb_build_object('connectorId', 'app' || i %% 2) FROM generate_series(1, 5000) i", (ORG_A,))
        c.execute("INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES (%s, 'recordGroups', 'eg', '{\"connectorId\": \"app1\"}'), (%s, 'apps', 'app1', jsonb_build_object('orgId', %s::text, 'name', 'One')),"
                  " (%s, 'users', 'eu', '{}')", (ORG_A,) * 4)
        c.execute("ANALYZE graph.nodes")
        assert logged(edge.format("('permission', 'users', 'eu', 'records', 'e1', '{}'), ('permission', 'users', 'eu', 'recordGroups', 'eg', '{}'), ('permission', 'users', 'eu', 'records', 'e2', '{}'),"
                                  f" ('nodeRelations', 'records', 'e1', 'records', 'e3', '{parent}'), ('belongsTo', 'records', 'missing', 'recordGroups', 'eg', '{{}}'),"
                                  " ('permission', 'users', 'eu', 'groups', 'g', '{}'), ('userAppRelation', 'users', 'eu', 'apps', 'app1', '{}')"), ORG_A) == {
            ("app1", True, ("1:app1", "2:eg", "3:e1")), ("app0", True, ("3:e2",)), ("app1", False, ("3:e3",)), ("", False, ("3:missing",)), ("", True, ("4:eu",))}
        assert logged("UPDATE graph.edges SET doc = doc || '{\"role\": \"READER\"}' WHERE org_id = %s AND coll = 'permission' AND to_id IN ('e1', 'g')", ORG_A) == {("app1", True, ("3:e1",)), ("", True, ("4:eu",))}
        assert logged("DELETE FROM graph.edges WHERE org_id = %s AND to_id IN ('e2', 'e3')", ORG_A) == {("app0", True, ("3:e2",)), ("app1", False, ("3:e3",))}
        assert logged("UPDATE graph.nodes SET doc = doc || '{\"name\": \"Uno\"}' WHERE org_id = %s AND id = 'app1'", ORG_A) == {("app1", True, ("1:app1",))}
        assert logged("UPDATE graph.nodes SET doc = doc || '{\"orgId\": \"another\"}' WHERE org_id = %s AND id = 'app1'", ORG_A) == {("app1", False, ("1:app1",))}
        # the connector of an edge's record is a lookup by key, whatever the planner would choose for a statement of many edges
        with c.transaction():
            before = c.execute("SELECT coalesce(sum(coalesce(seq_tup_read, 0)), 0) FROM pg_stat_xact_user_tables WHERE schemaname = 'graph' AND relname LIKE 'nodes%'").fetchone()[0]
            c.execute("INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, doc) SELECT %s, 'permission', 'users', 'eu', 'records', 'e' || i, '{}' FROM generate_series(100, 4900) i", (ORG_A,))
            assert c.execute("SELECT coalesce(sum(coalesce(seq_tup_read, 0)), 0) FROM pg_stat_xact_user_tables WHERE schemaname = 'graph' AND relname LIKE 'nodes%'").fetchone()[0] == before
