"""kg_0031's dependency statistics are filled by the upgrade itself: a statistics object is empty until the table is analysed, and the planner then keeps the
primary key for the viewer grants read (kg.viewer_grants)."""
from .conftest import run_migrate
from .test_integration import connect


def test_the_upgrade_analyses_scope_members_so_the_dependency_statistics_are_filled(db):
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    assert (r := run_migrate(url)).returncode == 0, r.stdout
    r = run_migrate(url, "downgrade", "kg_0030", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        # three organisations, each principal's grants in a handful of connectors: the shape the statistics describe
        c.execute(
            "INSERT INTO kg.scope_members (org_id, principal_sk, node_sk, gtype, role, app_sk) "
            "SELECT lpad(to_hex(o), 24, '0'), o * 1000 + p, o * 100000 + p * 100 + n, 'u', 'reader', o * 10 + n % 5 "
            "FROM generate_series(1, 3) o, generate_series(1, 50) p, generate_series(1, 20) n"
        )
        started = c.execute("SELECT clock_timestamp()").fetchone()[0]
    assert (r := run_migrate(url)).returncode == 0, r.stdout
    with connect(cluster, name) as c:
        # last_analyze is set by an ANALYZE command only (autovacuum sets last_autoanalyze), so this is the upgrade's own
        last = c.execute("SELECT last_analyze FROM pg_stat_user_tables WHERE relid = 'kg.scope_members'::regclass").fetchone()[0]
        assert last is not None and last >= started, last
        deps = c.execute(
            "SELECT d.stxddependencies IS NOT NULL FROM pg_statistic_ext s JOIN pg_statistic_ext_data d ON d.stxoid = s.oid "
            "WHERE s.stxname = 'scope_members_keys' AND s.stxnamespace = 'kg'::regnamespace"
        ).fetchone()
        assert deps == (True,), deps
