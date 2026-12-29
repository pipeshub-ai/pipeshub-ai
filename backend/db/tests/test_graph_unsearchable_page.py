"""graph_0056: a connector's records that search cannot find, its partial index and its vetted read (a custom source's list of problems)."""
import psycopg
import pytest

from .conftest import run_migrate
from .test_integration import connect

SIGNATURE = "graph.records_by_status_page(text,text,text[],jsonb[],boolean,text,integer)"
STATUSES = ("FAILED", "FILE_TYPE_NOT_SUPPORTED", "EMPTY", "ENABLE_MULTIMODAL_MODELS", "PASSWORD_PROTECTED")
CALL = "SELECT node_id FROM graph.records_by_status_page(%s, %s, '{}'::text[], '{}'::jsonb[], false, %s, %s)"
A, B = "a" + "0" * 23, "b" + "0" * 23


def _migrated(db) -> tuple:
    cluster, name = db
    r = run_migrate(cluster.url(name, "pipeshub_migrate"))
    assert r.returncode == 0, r.stdout
    return cluster, name


def _store(c, org: str, connector: str, record: str, status: str) -> None:
    c.execute("INSERT INTO graph.nodes VALUES (%s, 'records', %s, jsonb_build_object('orgId', %s::text, 'connectorId', %s::text, "
              "'indexingStatus', %s::text))", (org, record, org, connector, status))


def test_the_index_holds_only_those_statuses_and_the_function_is_vetted_and_granted(db):
    cluster, name = _migrated(db)
    with connect(cluster, name) as c:
        definition = c.execute("SELECT pg_get_indexdef('graph.nodes_record_unsearchable'::regclass)").fetchone()[0]
        assert "connectorId" in definition and "ucs_basic" in definition and "coll = 'records'" in definition
        assert all(f"'{s}'" in definition for s in STATUSES) and "COMPLETED" not in definition
        assert c.execute("SELECT prosecdef FROM pg_proc WHERE oid = to_regprocedure(%s)", (SIGNATURE,)).fetchone()[0]
        for role in ("pipeshub_connectors", "pipeshub_indexing", "pipeshub_query"):
            assert c.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, SIGNATURE)).fetchone()[0], role
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []


def test_the_function_answers_the_bound_organisation_only(db):
    cluster, name = _migrated(db)
    with connect(cluster, name) as c:
        c.execute("SET ROLE pipeshub_connectors")
        for org, connector, records in ((A, "c1", ("r2", "r1", "r3")), (A, "c2", ("r4",)), (B, "c1", ("r5",))):
            c.execute("SELECT set_config('app.org_id', %s, false)", (org,))
            for record in records:
                _store(c, org, connector, record, "EMPTY")

        def page(connector: str, after: str = "", limit: int = 10) -> list[str]:
            return [r[0] for r in c.execute(CALL, (connector, "EMPTY", after, limit))]

        c.execute("SELECT set_config('app.org_id', %s, false)", (A,))
        assert page("c1") == ["r1", "r2", "r3"] and page("c1", "r1", 1) == ["r2"]
        assert page("c2") == ["r4"]
        c.execute("SELECT set_config('app.org_id', %s, false)", (B,))
        assert page("c1") == ["r5"]
        assert page("c2") == []          # another organisation's connector id
        c.execute("SELECT set_config('app.org_id', '', false)")
        assert page("c1") == []          # no organisation bound


@pytest.mark.parametrize("status", ["COMPLETED", "QUEUED", "failed", ""])
def test_the_function_refuses_a_status_its_index_does_not_hold(db, status):
    cluster, name = _migrated(db)
    with connect(cluster, name) as c:
        c.execute("SET ROLE pipeshub_connectors")
        c.execute("SELECT set_config('app.org_id', %s, false)", (A,))
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            c.execute(CALL, ("c1", status, "", 10))


def test_a_development_downgrade_takes_both_away_and_an_upgrade_brings_them_back(db):
    cluster, name = _migrated(db)
    url = cluster.url(name, "pipeshub_migrate")
    r = run_migrate(url, "downgrade", "graph_0055", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert c.execute("SELECT to_regprocedure(%s) IS NULL AND to_regclass('graph.nodes_record_unsearchable') IS NULL",
                         (SIGNATURE,)).fetchone()[0]
    assert run_migrate(url).returncode == 0
    with connect(cluster, name) as c:
        assert c.execute("SELECT to_regprocedure(%s) IS NOT NULL AND to_regclass('graph.nodes_record_unsearchable') IS NOT NULL",
                         (SIGNATURE,)).fetchone()[0]
