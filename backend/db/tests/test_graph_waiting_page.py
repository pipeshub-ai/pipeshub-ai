"""graph_0027: the vetted read of a connector's waiting records and its partial index (the recovery pass's stranded-record sweep)."""
from .conftest import run_migrate
from .test_integration import connect

SIGNATURE = "graph.records_waiting_page(text,text,text,integer)"


def test_the_index_holds_only_the_waiting_records_and_the_function_is_vetted_and_granted(db):
    cluster, name = db
    r = run_migrate(cluster.url(name, "pipeshub_migrate"))
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        definition = c.execute("SELECT pg_get_indexdef('graph.nodes_record_waiting'::regclass)").fetchone()[0]
        assert "indexingStatus" in definition and "connectorId" in definition and "ucs_basic" in definition
        assert "'QUEUED'" in definition and "'NOT_STARTED'" in definition and "coll = 'records'" in definition      # a partial index: its size follows the backlog
        assert c.execute("SELECT to_regprocedure(%s) IS NOT NULL", (SIGNATURE,)).fetchone()[0]
        assert c.execute("SELECT prosecdef FROM pg_proc WHERE oid = to_regprocedure(%s)", (SIGNATURE,)).fetchone()[0]
        assert c.execute("SELECT has_function_privilege('pipeshub_connectors', %s, 'EXECUTE')", (SIGNATURE,)).fetchone()[0]
        assert c.execute("SELECT has_function_privilege('pipeshub_indexing', %s, 'EXECUTE')", (SIGNATURE,)).fetchone()[0]
        assert not c.execute("SELECT has_function_privilege('pipeshub_query', %s, 'EXECUTE')", (SIGNATURE,)).fetchone()[0]
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []


def test_the_function_refuses_a_status_that_does_not_wait_and_answers_nothing_without_an_org(db):
    import psycopg

    cluster, name = db
    assert run_migrate(cluster.url(name, "pipeshub_migrate")).returncode == 0
    with connect(cluster, name) as c:
        c.execute("SET ROLE pipeshub_connectors")          # the role the connectors service logs in as (a login role of its own is not set up here)
        c.execute("SELECT set_config('app.org_id', 'a' || repeat('0', 23), false)")
        assert c.execute("SELECT count(*) FROM graph.records_waiting_page('c1', 'QUEUED', '', 10)").fetchone()[0] == 0
        for bad in ("COMPLETED", "queued", ""):
            try:
                c.execute("SELECT count(*) FROM graph.records_waiting_page('c1', %s, '', 10)", (bad,))
            except psycopg.errors.InvalidParameterValue:
                continue
            raise AssertionError(f"{bad!r} was accepted")
        c.execute("SELECT set_config('app.org_id', '', false)")
        assert c.execute("SELECT count(*) FROM graph.records_waiting_page('c1', 'QUEUED', '', 10)").fetchone()[0] == 0      # no org: no rows


def test_a_development_downgrade_takes_the_function_and_the_index_away_and_an_upgrade_brings_them_back(db):
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    assert run_migrate(url).returncode == 0
    r = run_migrate(url, "downgrade", "graph_0023", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert not c.execute("SELECT to_regprocedure(%s) IS NOT NULL", (SIGNATURE,)).fetchone()[0]
        assert c.execute("SELECT to_regclass('graph.nodes_record_waiting') IS NULL").fetchone()[0]
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
    assert run_migrate(url).returncode == 0
    with connect(cluster, name) as c:
        assert c.execute("SELECT to_regprocedure(%s) IS NOT NULL", (SIGNATURE,)).fetchone()[0]
        assert c.execute("SELECT to_regclass('graph.nodes_record_waiting') IS NOT NULL").fetchone()[0]
