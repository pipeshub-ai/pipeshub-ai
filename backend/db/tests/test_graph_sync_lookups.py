"""graph_0043: the vetted reads of the records of a checksum and of a connector's record by revision id, their partial indexes, and the index of the
record-group parent edges."""
import pytest

from .conftest import run_migrate
from .test_integration import connect

pytestmark = pytest.mark.postgres

SIGNATURES = ("graph.records_by_md5(text,integer)", "graph.record_by_external_revision(text,text)")
INDEXES = ("graph.nodes_record_md5", "graph.nodes_record_ext_revision", "graph.edges_group_parent")


def test_the_indexes_are_partial_and_the_functions_are_vetted_and_granted(db):
    cluster, name = db
    r = run_migrate(cluster.url(name, "pipeshub_migrate"))
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        md5 = c.execute("SELECT pg_get_indexdef('graph.nodes_record_md5'::regclass)").fetchone()[0]
        assert "md5Checksum" in md5 and "coll = 'records'" in md5 and "IS NOT NULL" in md5      # records without a checksum (folders) are not in it
        rev = c.execute("SELECT pg_get_indexdef('graph.nodes_record_ext_revision'::regclass)").fetchone()[0]
        assert "connectorId" in rev and "externalRevisionId" in rev and "IS NOT NULL" in rev
        parent = c.execute("SELECT pg_get_indexdef('graph.edges_group_parent'::regclass)").fetchone()[0]
        assert "from_id" in parent and "'belongsTo'" in parent and "'recordGroups'" in parent
        for sig in SIGNATURES:
            assert c.execute("SELECT prosecdef FROM pg_proc WHERE oid = to_regprocedure(%s)", (sig,)).fetchone()[0]
            for role in ("pipeshub_connectors", "pipeshub_indexing", "pipeshub_query"):
                assert c.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, sig)).fetchone()[0]
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []


def test_the_reads_answer_the_bound_org_only_and_refuse_out_of_bounds_arguments(db):
    import psycopg

    cluster, name = db
    assert run_migrate(cluster.url(name, "pipeshub_migrate")).returncode == 0
    with connect(cluster, name) as c:
        c.execute("SET ROLE pipeshub_connectors")
        c.execute("SELECT set_config('app.org_id', 'a' || repeat('0', 23), false)")
        assert c.execute("SELECT count(*) FROM graph.records_by_md5('m', 10)").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM graph.record_by_external_revision('c1', 'r1')").fetchone()[0] == 0
        for sql, args in (("SELECT count(*) FROM graph.records_by_md5(%s, 10)", ("",)), ("SELECT count(*) FROM graph.records_by_md5('m', %s)", (0,)),
                          ("SELECT count(*) FROM graph.records_by_md5('m', %s)", (10001,)),
                          ("SELECT count(*) FROM graph.record_by_external_revision('c1', %s)", ("r" * 2001,))):
            try:
                c.execute(sql, args)
            except psycopg.errors.InvalidParameterValue:
                c.rollback()
                c.execute("SET ROLE pipeshub_connectors")
                c.execute("SELECT set_config('app.org_id', 'a' || repeat('0', 23), false)")
                continue
            raise AssertionError(f"{sql} {args!r} was accepted")
        c.execute("SELECT set_config('app.org_id', '', false)")
        assert c.execute("SELECT count(*) FROM graph.records_by_md5('m', 10)").fetchone()[0] == 0      # no org: no rows


# What graph_0044 adds, which the downgrade below passes on its way.
SIGNATURES_0044 = ("graph.records_by_external_ids(text,text[])", "graph.records_page_by_group(text,text,integer)")


def test_a_development_downgrade_takes_the_functions_and_indexes_away_and_an_upgrade_brings_them_back(db):
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    assert run_migrate(url).returncode == 0
    r = run_migrate(url, "downgrade", "graph_0042", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        for sig in SIGNATURES:
            assert not c.execute("SELECT to_regprocedure(%s) IS NOT NULL", (sig,)).fetchone()[0]
        for sig in SIGNATURES_0044:
            assert not c.execute("SELECT to_regprocedure(%s) IS NOT NULL", (sig,)).fetchone()[0]
        for ix in (*INDEXES, "graph.nodes_record_group_page"):
            assert c.execute("SELECT to_regclass(%s) IS NULL", (ix,)).fetchone()[0]
    assert run_migrate(url).returncode == 0
    with connect(cluster, name) as c:
        for sig in SIGNATURES:
            assert c.execute("SELECT to_regprocedure(%s) IS NOT NULL", (sig,)).fetchone()[0]
        for ix in INDEXES:
            assert c.execute("SELECT to_regclass(%s) IS NOT NULL", (ix,)).fetchone()[0]
