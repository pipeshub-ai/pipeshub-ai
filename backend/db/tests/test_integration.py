"""Integration tests against real PostgreSQL (every version in MIGRATE_TEST_PG_BINS). See conftest.py."""
import contextlib
import os
import re
import shutil
import subprocess
import sys
import textwrap
import time

import psycopg
import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError

from db import epoch_lint, locations, restore_window, surface
from db.lib import ddl
from db.locations import version_locations

from .conftest import BACKEND, MIGRATE_TIMEOUT_S, _free_port, run_migrate, start_migrate

MIGRATE = "pipeshub_migrate"


def connect(cluster, db, user="postgres"):
    return psycopg.connect(host="127.0.0.1", port=cluster.port, user=user, dbname=db, autocommit=True)


def epochs(cluster, db):
    with connect(cluster, db) as c:
        return {b: (e, m) for b, e, m in c.execute("SELECT branch, epoch, min_code_epoch FROM kernel.schema_epoch")}


def _applied(cluster, name):
    """What a run leaves behind: the revisions in the version table and the module epochs."""
    with connect(cluster, name) as c:
        if not c.execute("SELECT to_regclass('kernel.alembic_version') IS NOT NULL").fetchone()[0]:
            return None, None
        revisions = sorted(v for (v,) in c.execute("SELECT version_num FROM kernel.alembic_version"))
        has_epochs = c.execute("SELECT to_regclass('kernel.schema_epoch') IS NOT NULL").fetchone()[0]
    return revisions, (epochs(cluster, name) if has_epochs else None)


def edition_with(tmp_path, *module_dirs):
    ed = tmp_path / "edition.py"
    ed.write_text(f"EXTRA_MIGRATION_LOCATIONS = {[str(d) for d in module_dirs]!r}\n")
    return {"PIPESHUB_EDITION_FILE": str(ed), "PG_MIGRATE_SURFACE_CHECK": "skip"}      # the probe module ships no surface file


def write_probe(tmp_path, second_sql="CREATE TABLE probe.t2 (id int);\nSELECT kernel.register_internal('probe.t2')", third=False):
    d = tmp_path / "probe"
    d.mkdir(exist_ok=True)
    py = textwrap.dedent('''
        from alembic import op
        from db.lib.run_sql import run_sql
        revision = "probe_{n:04d}"
        down_revision = {down!r}
        branch_labels = {labels!r}
        depends_on = {dep!r}
        {extra}
        def upgrade():
            run_sql(__file__)
        def downgrade():
            {down_sql}
    ''')
    spec = [(1, None, ("probe",), "kernel_0010", "", "CREATE SCHEMA probe;\nCREATE TABLE probe.t1 (id int, note text DEFAULT 'a%b:c');\nSELECT kernel.register_internal('probe.t1');"),
            (2, "probe_0001", None, None, "", second_sql)]
    if third:
        spec.append((3, "probe_0002", None, None, "min_code_epoch = 3", "ALTER TABLE probe.t1 ADD COLUMN extra int"))
    for n, down, labels, dep, extra, sql in spec:
        (d / f"{n:04d}_p.py").write_text(py.format(n=n, down=down, labels=labels, dep=dep, extra=extra,
                                                    down_sql='op.execute("DROP SCHEMA probe CASCADE")' if n == 1 else "pass"))
        (d / f"{n:04d}_p.sql").write_text(sql)
    return d


# the modules besides the kernel: platform (the store fence, background jobs and the runtime tables), the document store's branches and the vector retrieval module
DOCSTORE_BRANCHES = ("content", "conversation", "dashboards", "identity", "integrations", "oauth", "platform_data")
MODULES = ("platform", *DOCSTORE_BRANCHES, "retrieval")
# read from the revision files, not pinned by hand: every pull request that adds a revision would edit the same line.
# HEADS is this tree's branches; BUILT_HEADS adds the running edition's (``EXTRA_MIGRATION_LOCATIONS``), which is what a
# run of the migrations leaves (a test that sets its own edition file compares with HEADS)
_EXTRA = locations.extra_locations()
HEADS, REVISION_HEADS = epoch_lint.expected_heads([p for p in version_locations() if p not in _EXTRA])
BUILT_HEADS, BUILT_REVISION_HEADS = epoch_lint.expected_heads(version_locations())
# the tables added by the build's extra migration modules (backend/db/extra/<module>/allowlist.yaml; none in a core build) are reviewed
# in their allowlist.yaml; a check of this tree's tables leaves them out
# a relation as regclass spells it: schema.table, each part bare or double-quoted ("" inside a quoted part), so " kind=" may sit in a name
_REL_TABLE = re.compile(r'rel ((?:"(?:[^"]|"")*"|[^". ]+)\.(?:"(?:[^"]|"")*"|[^". ]+)) kind=r ')


def _rel_table(line):
    m = _REL_TABLE.match(line)
    return m.group(1) if m else None


EXTRA_MODULE_TABLES = sorted({t for x in surface.expected_lines([f for f in surface.expected_files() if f.suffix == ".yaml"])
                              if (t := _rel_table(x))})


def test_extra_module_table_names_are_read_as_regclass_spells_them():
    assert _rel_table('rel identity.extra_audit kind=r owner=x rls=true') == 'identity.extra_audit'
    assert _rel_table('rel identity."Extra Audit" kind=r owner=x') == 'identity."Extra Audit"'
    assert _rel_table('rel identity."Extra kind=Audit" kind=r owner=x') == 'identity."Extra kind=Audit"'
    assert _rel_table('rel "my schema"."say ""hi""" kind=r owner=x') == '"my schema"."say ""hi"""'
    assert _rel_table('rel identity.extra_view kind=v owner=x') is None
    assert _rel_table('relacl identity.extra_audit x SELECT') is None


def test_fresh_install(db):
    cluster, name = db
    r = run_migrate(cluster.url(name, MIGRATE))
    assert r.returncode == 0, r.stdout + r.stderr
    assert all(f"epoch {b}={e} min_code={m}" in r.stdout for b, (e, m) in BUILT_HEADS.items())
    assert epochs(cluster, name) == BUILT_HEADS
    with connect(cluster, name) as c:
        assert {n for (n,) in c.execute("SELECT DISTINCT tableowner FROM pg_tables WHERE schemaname IN ('kernel','platform')")} \
            == {"pipeshub_owner"}
        assert c.execute("SELECT nspowner::regrole::text FROM pg_namespace WHERE nspname = 'kernel'").fetchone()[0] == "pipeshub_owner"
        assert c.execute("SELECT kernel.pg_major()").fetchone()[0] == cluster.major
        assert c.execute("SELECT kernel.has_extension('plpgsql'), kernel.has_extension('nope')").fetchone() == (True, False)
        assert {v for (v,) in c.execute("SELECT version_num FROM kernel.alembic_version")} \
            == BUILT_REVISION_HEADS


def test_service_role_grants(db):
    cluster, name = db
    assert run_migrate(cluster.url(name, MIGRATE)).returncode == 0
    with connect(cluster, name, "pipeshub_node_login") as c:
        c.execute("SET ROLE pipeshub_node")
        assert c.execute("SELECT epoch FROM kernel.schema_epoch WHERE branch = 'kernel'").fetchone()[0] == HEADS["kernel"][0]
        c.execute("SELECT kernel.assert_profile_epoch(1)")
        with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState, match="expects 2"):
            c.execute("SELECT kernel.assert_profile_epoch(2)")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("SELECT kernel.set_epoch('x', 9, 9)")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("CREATE TABLE kernel.nope (a int)")


def test_require_job_done(db):
    cluster, name = db
    assert run_migrate(cluster.url(name, MIGRATE)).returncode == 0
    with connect(cluster, name, MIGRATE) as c:
        c.execute("SET ROLE pipeshub_owner")
        with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState, match='backfill job "b1" has not completed'):
            c.execute("SELECT kernel.require_job_done('b1')")
        c.execute("INSERT INTO kernel.completed_jobs (name) VALUES ('b1')")
        c.execute("SELECT kernel.require_job_done('b1')")


def test_rerun_is_a_noop(db):
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    assert run_migrate(url).returncode == 0
    with connect(cluster, name) as c:
        before = c.execute("SELECT * FROM kernel.schema_epoch").fetchall(), c.execute("SELECT * FROM kernel.alembic_version").fetchall()
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert (c.execute("SELECT * FROM kernel.schema_epoch").fetchall(), c.execute("SELECT * FROM kernel.alembic_version").fetchall()) == before


def test_bare_database_as_superuser(bare_db):
    cluster, name = bare_db
    url = cluster.url(name, "postgres")
    skip = {"PG_MIGRATE_SURFACE_CHECK": "skip"}                   # a bare database has a different (migration-made) role layout
    assert run_migrate(url, **skip).returncode == 0
    assert run_migrate(url, **skip).returncode == 0                                            # second run: ownership is consistent
    assert epochs(cluster, name) == BUILT_HEADS
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*) FROM pg_roles WHERE rolname LIKE 'pipeshub\\_%' AND NOT rolcanlogin").fetchone()[0] == 18
        assert c.execute("SELECT count(*) FROM pg_tables WHERE schemaname = 'kernel' AND tableowner <> 'pipeshub_owner'").fetchone()[0] == 0
        assert c.execute("SELECT NOT has_database_privilege('pipeshub_query', current_database(), 'TEMP')").fetchone()[0]


def test_concurrent_runners_serialise(db):
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    holder = connect(cluster, name, MIGRATE)
    holder.execute("SELECT pg_advisory_lock(hashtext('pipeshub:migrate'))")
    mine = holder.execute("SELECT pg_backend_pid()").fetchone()[0]
    p = start_migrate(url)
    try:
        for _ in range(100):                                                           # it must be parked on the lock: connected, polling
            with connect(cluster, name) as c:
                waiting = c.execute("SELECT count(*) FROM pg_stat_activity WHERE usename = %s AND pid <> %s", (MIGRATE, mine)).fetchone()[0]
            if waiting:
                break
            time.sleep(0.1)
        time.sleep(1.5)                                                                # a few polls
        assert waiting == 1 and p.poll() is None
        with connect(cluster, name) as c:
            # between polls it holds no snapshot: a waiter inside pg_advisory_lock did, and a CREATE INDEX CONCURRENTLY of the holder waited for it
            q = "SELECT backend_xmin FROM pg_stat_activity WHERE usename = %s AND pid <> %s"
            xmins = []
            for _ in range(10):
                xmins.append(c.execute(q, (MIGRATE, mine)).fetchone()[0])
                time.sleep(0.05)
            assert xmins.count(None) >= 5, xmins
            assert c.execute("SELECT to_regclass('kernel.schema_epoch')").fetchone()[0] is None
    finally:
        holder.close()
    out, _ = p.communicate(timeout=MIGRATE_TIMEOUT_S)
    assert p.returncode == 0, out
    assert epochs(cluster, name) == BUILT_HEADS


def test_two_runners_at_once_apply_once(db):
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    procs = [start_migrate(url), start_migrate(url)]
    outs = [p.communicate(timeout=MIGRATE_TIMEOUT_S)[0] for p in procs]
    assert [p.returncode for p in procs] == [0, 0], outs
    assert epochs(cluster, name) == BUILT_HEADS
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*) FROM platform.deployment_profile").fetchone()[0] == 1


def test_lock_wait_times_out_with_exit_3(db):
    cluster, name = db
    holder = connect(cluster, name, MIGRATE)
    holder.execute("SELECT pg_advisory_lock(hashtext('pipeshub:migrate'))")
    try:
        r = run_migrate(cluster.url(name, MIGRATE), PG_MIGRATE_LOCK_TIMEOUT_S="1")
    finally:
        holder.close()
    assert r.returncode == 3 and "another migration run held the lock" in r.stdout


def test_configuration_errors_exit_2(db):
    cluster, name = db
    assert run_migrate("").returncode == 2
    assert run_migrate(f"postgresql+psycopg://{MIGRATE}@127.0.0.1:1/{name}").returncode == 2
    r = run_migrate(cluster.url(name, MIGRATE), "downgrade", "kernel_0001")
    assert r.returncode == 2 and "development only" in r.stdout


def test_failed_revision_rolls_back_cleanly(db, tmp_path):
    cluster, name = db
    probe = write_probe(tmp_path, second_sql="CREATE TABLE probe.t2 (id int);\nSELECT 1/0;")
    url, env = cluster.url(name, MIGRATE), edition_with(tmp_path, probe)
    r = run_migrate(url, **env)
    assert r.returncode == 1 and "DivisionByZero" in r.stdout
    assert "postgresql+psycopg://" not in r.stdout                                      # the DSN is never printed
    with connect(cluster, name) as c:
        assert c.execute("SELECT to_regclass('probe.t1') IS NOT NULL, to_regclass('probe.t2') IS NULL").fetchone() == (True, True)
        assert c.execute("SELECT note FROM probe.t1 LIMIT 1").fetchone() is None
        versions = {v for (v,) in c.execute("SELECT version_num FROM kernel.alembic_version")}
        # the probe fails mid-run; the branches that ran before it (in an order Alembic does not fix) are complete revisions, never partial
        assert "probe_0001" in versions and all(v == "probe_0001" or v.startswith(("kernel_", *(f"{b}_" for b in (*MODULES, "graph", "kg", "harness", "ingest")))) for v in versions)
    assert epochs(cluster, name)["probe"] == (1, 0)
    write_probe(tmp_path)                                                              # the fix is a plain re-run
    r = run_migrate(url, **env)
    assert r.returncode == 0, r.stdout
    assert epochs(cluster, name)["probe"] == (2, 0)
    with connect(cluster, name) as c:
        assert c.execute("SELECT to_regclass('probe.t2') IS NOT NULL").fetchone()[0]


def test_contract_epochs_and_dev_downgrade(db, tmp_path):
    cluster, name = db
    probe = write_probe(tmp_path, third=True)
    url, env = cluster.url(name, MIGRATE), edition_with(tmp_path, probe)
    assert run_migrate(url, **env).returncode == 0
    assert epochs(cluster, name) == {**HEADS, "probe": (3, 3)}
    r = run_migrate(url, "downgrade", "probe_0002", PG_MIGRATE_ALLOW_DOWNGRADE="1", **env)
    assert r.returncode == 0, r.stdout
    assert epochs(cluster, name)["probe"] == (2, 3)                                    # min_code_epoch stays: a contract stays one
    r = run_migrate(url, "downgrade", "probe@base", PG_MIGRATE_ALLOW_DOWNGRADE="1", **env)
    assert r.returncode == 0 and "probe" not in epochs(cluster, name), r.stdout
    r = run_migrate(url, "downgrade", "kernel_0001", PG_MIGRATE_ALLOW_DOWNGRADE="1", **env)
    assert r.returncode == 0, r.stdout
    assert epochs(cluster, name) == {"kernel": (1, 11)}                      # the contract stays
    assert run_migrate(url, **env).returncode == 0                                     # and forward again
    assert epochs(cluster, name)["kernel"] == HEADS["kernel"]


def test_one_module_down_and_up_leaves_a_clean_catalog(db):
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    assert run_migrate(url).returncode == 0
    for down in ("platform_0002", "platform@base", "graph@base"):                                       # registry rows must go with their tables
        r = run_migrate(url, "downgrade", down, PG_MIGRATE_ALLOW_DOWNGRADE="1")
        assert r.returncode == 0, r.stdout
        with connect(cluster, name) as c:
            assert c.execute("SELECT count(*) FROM kernel.rls_registry WHERE rel::oid NOT IN (SELECT oid FROM pg_class)").fetchone()[0] == 0
            assert c.execute("SELECT count(*) FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)").fetchone()[0] == 0
            assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    assert epochs(cluster, name) == BUILT_HEADS


def test_violations_in_the_catalog_view_fail_the_run(db):
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    assert run_migrate(url).returncode == 0
    with connect(cluster, name) as c:                                                  # a table with org_id nobody registered
        c.execute("SET ROLE pipeshub_owner")
        c.execute("CREATE SCHEMA loose; CREATE TABLE loose.t (org_id text NOT NULL, x int)")
    r = run_migrate(url)
    assert r.returncode == 4 and "VIOLATION" in r.stdout and "01 unregistered" in r.stdout
    assert "VIOLATION" in r.stderr and "01 unregistered" in r.stderr, r.stderr      # also on stderr: a caller that keeps only stderr sees the cause


# ---- lib.ddl ---------------------------------------------------------------------------------

@pytest.fixture
def autocommit(db):
    cluster, name = db
    assert run_migrate(cluster.url(name, MIGRATE)).returncode == 0
    with connect(cluster, name) as c:
        c.execute("CREATE SCHEMA d AUTHORIZATION pipeshub_owner")
    engine = create_engine(cluster.url(name, MIGRATE), isolation_level="AUTOCOMMIT")
    with engine.connect() as conn:
        conn.exec_driver_sql("SET ROLE pipeshub_owner")
        yield cluster, name, conn


def test_ensure_index_rebuilds_an_invalid_index(autocommit):
    cluster, name, conn = autocommit
    conn.exec_driver_sql("CREATE TABLE d.ih (org_id text, id text, k text, PRIMARY KEY (org_id, id))")
    conn.exec_driver_sql("INSERT INTO d.ih VALUES ('a','1','dup'), ('a','2','dup'), ('a','3','x')")
    create = "CREATE UNIQUE INDEX CONCURRENTLY ih_k ON d.ih (org_id, k)"
    with pytest.raises(DBAPIError):
        conn.exec_driver_sql(create)
    assert ddl._index_valid(conn, "d.ih_k") is False                                   # the failed build left it behind
    conn.exec_driver_sql("DELETE FROM d.ih WHERE id = '2'")
    conn.exec_driver_sql("CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS ih_k ON d.ih (org_id, k)")
    assert ddl._index_valid(conn, "d.ih_k") is False                                   # the naive retry keeps it invalid
    ddl.ensure_index(conn, "d.ih_k", create)
    assert ddl._index_valid(conn, "d.ih_k") is True
    ddl.ensure_index(conn, "d.ih_k", create)                                           # idempotent


def test_ensure_partitioned_index_on_a_nested_tree(autocommit):
    cluster, name, conn = autocommit
    conn.exec_driver_sql("""
      CREATE TABLE d.p (org_id text NOT NULL, ts date NOT NULL, k text) PARTITION BY LIST (org_id);
      CREATE TABLE d.p_a PARTITION OF d.p FOR VALUES IN ('a') PARTITION BY RANGE (ts);
      CREATE TABLE d.p_a_1 PARTITION OF d.p_a FOR VALUES FROM ('2026-01-01') TO ('2026-02-01');
      CREATE TABLE d.p_a_2 PARTITION OF d.p_a FOR VALUES FROM ('2026-02-01') TO ('2026-03-01');
      CREATE TABLE d.p_b PARTITION OF d.p FOR VALUES IN ('b')""")
    with pytest.raises(DBAPIError, match="partitioned"):
        conn.exec_driver_sql("CREATE INDEX CONCURRENTLY x ON d.p (org_id, k)")
    ddl.ensure_partitioned_index(conn, "d.p", "p_k", "org_id, k")
    ddl.ensure_partitioned_index(conn, "d.p", "p_k", "org_id, k")                      # idempotent
    rows = conn.exec_driver_sql("SELECT indexrelid::regclass::text, indisvalid FROM pg_index WHERE indexrelid::regclass::text LIKE 'd.%%p%%k'").all()
    assert len(rows) == 5 and all(v for _, v in rows)                                  # root, p_a, p_b, two leaves


def test_ensure_partitioned_index_can_be_partial_and_keep_columns_beside_its_key(autocommit):
    cluster, name, conn = autocommit
    conn.exec_driver_sql("""
      CREATE TABLE d.q (org_id text NOT NULL, kind text, k text) PARTITION BY LIST (org_id);
      CREATE TABLE d.q_a PARTITION OF d.q FOR VALUES IN ('a');
      CREATE TABLE d.q_b PARTITION OF d.q DEFAULT""")
    conn.exec_driver_sql("INSERT INTO d.q_a VALUES ('a', 'x', 'k1')")                                 # one leaf holds a row (built concurrently), the other is empty
    ddl.ensure_partitioned_index(conn, "d.q", "q_k", "org_id", where="kind = 'x'", include="k")
    rows = conn.exec_driver_sql("SELECT pg_get_indexdef(indexrelid), indisvalid FROM pg_index WHERE indexrelid::regclass::text LIKE 'd.%%q%%k'").all()
    assert len(rows) == 3 and all(v and "(org_id) INCLUDE (k) WHERE (kind = 'x'::text)" in d for d, v in rows)      # root and both leaves


def test_ensure_months_creates_the_coming_months_and_drops_the_old_ones(autocommit):
    from datetime import date
    cluster, name, conn = autocommit
    conn.exec_driver_sql("""
      CREATE TABLE d.ev (org_id text NOT NULL, created_at timestamptz NOT NULL, v int) PARTITION BY RANGE (created_at);
      CREATE TABLE d.ev_y2025m01 PARTITION OF d.ev FOR VALUES FROM ('2025-01-01') TO ('2025-02-01')""")
    conn.exec_driver_sql("SELECT kernel.apply_rls('d.ev', 'org')")
    made, dropped = ddl.ensure_months(conn, "d.ev", 2, 3, today=date(2026, 11, 15))
    assert made == ["d.ev_y2026m10", "d.ev_y2026m11", "d.ev_y2026m12", "d.ev_y2027m01"] and dropped == ["d.ev_y2025m01"]
    assert ddl.ensure_months(conn, "d.ev", 2, 3, today=date(2026, 11, 15)) == ([], [])                  # idempotent
    assert conn.exec_driver_sql("SELECT count(*) FROM pg_inherits WHERE inhparent = 'd.ev'::regclass").scalar() == 4
    assert conn.exec_driver_sql("SELECT bool_and(relforcerowsecurity) FROM pg_class WHERE oid = 'd.ev_y2027m01'::regclass").scalar()


def test_add_partition_does_not_wait_for_a_reader(autocommit):
    cluster, name, conn = autocommit
    conn.exec_driver_sql("""
      CREATE TABLE d.ev (org_id text NOT NULL, ts timestamptz NOT NULL, v int) PARTITION BY RANGE (ts);
      CREATE TABLE d.ev_2026_01 PARTITION OF d.ev FOR VALUES FROM ('2026-01-01') TO ('2026-02-01')""")
    conn.exec_driver_sql("SELECT kernel.apply_rls('d.ev', 'org')")
    reader = connect(cluster, name, "postgres")
    reader.autocommit = False
    reader.execute("SELECT count(*) FROM d.ev")                                        # ACCESS SHARE on the tree, held open
    try:
        t = time.monotonic()
        ddl.add_partition(conn, "d.ev", "d.ev_2026_02", "FROM ('2026-02-01') TO ('2026-03-01')", "ts >= '2026-02-01' AND ts < '2026-03-01'")
        assert time.monotonic() - t < 2
    finally:
        reader.close()
    assert conn.exec_driver_sql("SELECT count(*) FROM pg_inherits WHERE inhparent = 'd.ev'::regclass").scalar() == 2
    assert conn.exec_driver_sql("SELECT count(*) FROM pg_constraint WHERE conrelid = 'd.ev_2026_02'::regclass AND conname = 'ev_2026_02_bounds'").scalar() == 0
    assert conn.exec_driver_sql("SELECT relforcerowsecurity, relowner::regrole::text FROM pg_class WHERE oid = 'd.ev_2026_02'::regclass").one() \
        == (True, "pipeshub_owner")                                                      # secured before it was attached, owned by the owner
    assert conn.exec_driver_sql("SELECT count(*) FROM kernel.rls_violations").scalar() == 0
    ddl.add_partition(conn, "d.ev", "d.ev_2026_02", "FROM ('2026-02-01') TO ('2026-03-01')", "ts >= '2026-02-01' AND ts < '2026-03-01'")  # idempotent


def test_add_partition_secures_a_leaf_that_an_interrupted_run_left_unattached(autocommit):
    cluster, name, conn = autocommit
    conn.exec_driver_sql("""
      CREATE TABLE d.ev (org_id text NOT NULL, ts timestamptz NOT NULL, v int) PARTITION BY RANGE (ts);
      CREATE TABLE d.ev_2026_01 PARTITION OF d.ev FOR VALUES FROM ('2026-01-01') TO ('2026-02-01')""")
    conn.exec_driver_sql("SELECT kernel.apply_rls('d.ev', 'org')")
    conn.exec_driver_sql("CREATE TABLE d.ev_2026_02 (LIKE d.ev INCLUDING ALL EXCLUDING IDENTITY)")    # the run stopped right here
    assert not conn.exec_driver_sql("SELECT relforcerowsecurity FROM pg_class WHERE oid = 'd.ev_2026_02'::regclass").scalar()
    ddl.add_partition(conn, "d.ev", "d.ev_2026_02", "FROM ('2026-02-01') TO ('2026-03-01')", "ts >= '2026-02-01' AND ts < '2026-03-01'")
    assert conn.exec_driver_sql("SELECT count(*) FROM pg_inherits WHERE inhparent = 'd.ev'::regclass").scalar() == 2
    assert conn.exec_driver_sql("SELECT relforcerowsecurity FROM pg_class WHERE oid = 'd.ev_2026_02'::regclass").scalar()   # secured before it joined
    assert conn.exec_driver_sql("SELECT count(*) FROM kernel.rls_violations").scalar() == 0


# ---- real PgBouncer (set MIGRATE_TEST_PGBOUNCER to the binary) ------------------------------------------------------

@contextlib.contextmanager
def _pgbouncer(cluster, name, tmp_path, users, pool_size=2):
    """A real PgBouncer in transaction mode with the kernel's reset settings, in front of ``name``; yields its port."""
    pgb = os.environ.get("MIGRATE_TEST_PGBOUNCER") or shutil.which("pgbouncer")
    if not pgb:
        pytest.skip("no pgbouncer (set MIGRATE_TEST_PGBOUNCER)")
    port = _free_port(cluster.port + 100)
    (tmp_path / "users.txt").write_text("".join(f'"{u}" ""\n' for u in users))
    (tmp_path / "pgb.ini").write_text(f"""[databases]
{name} = host=127.0.0.1 port={cluster.port} dbname={name}
[pgbouncer]
listen_addr = 127.0.0.1
listen_port = {port}
unix_socket_dir =
pool_mode = transaction
auth_type = trust
auth_file = {tmp_path}/users.txt
server_reset_query = RESET ALL; SET SESSION AUTHORIZATION DEFAULT; CLOSE ALL; DISCARD TEMP; UNLISTEN *; SELECT pg_advisory_unlock_all()
server_reset_query_always = 1
default_pool_size = {pool_size}
ignore_startup_parameters = extra_float_digits,options
pidfile = {tmp_path}/pgb.pid
logfile = {tmp_path}/pgb.log
""")
    p = subprocess.Popen([pgb, str(tmp_path / "pgb.ini")], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(600):
            try:
                psycopg.connect(host="127.0.0.1", port=port, user=users[0], dbname=name).close()
                break
            except psycopg.Error:
                time.sleep(0.1)
        else:
            raise AssertionError(f"pgbouncer did not start: {(tmp_path / 'pgb.log').read_text() if (tmp_path / 'pgb.log').exists() else ''}")
        yield port
    finally:
        p.terminate()
        p.wait(timeout=10)


@pytest.mark.parametrize("pool_size", [1, 8])
def test_pooler_is_refused(db, tmp_path, pool_size):
    cluster, name = db
    with _pgbouncer(cluster, name, tmp_path, [MIGRATE], pool_size) as port:
        r = run_migrate(f"postgresql+psycopg://{MIGRATE}@127.0.0.1:{port}/{name}")
        assert r.returncode == 2 and "connection pooler" in r.stdout, r.stdout
        with connect(cluster, name) as c:                                             # and nothing was applied
            assert c.execute("SELECT to_regclass('kernel.schema_epoch')").fetchone()[0] is None


# ---- a killed runner does not leave its work running --------------------------------------------------------

def test_killed_runner_backend_is_cancelled(db, tmp_path):
    cluster, name = db
    d = write_probe(tmp_path, second_sql="SELECT pg_sleep(120)")
    p = start_migrate(cluster.url(name, MIGRATE), **edition_with(tmp_path, d))
    try:
        for _ in range(300):
            with connect(cluster, name) as c:
                n = c.execute("SELECT count(*) FROM pg_stat_activity WHERE query LIKE 'SELECT pg_sleep%' AND pid <> pg_backend_pid()").fetchone()[0]
            if n:
                break
            time.sleep(0.1)
        assert n == 1
        p.kill()
        p.wait()
        for _ in range(100):                                                         # client_connection_check_interval = 5s
            with connect(cluster, name) as c:
                n = c.execute("SELECT count(*) FROM pg_stat_activity WHERE query LIKE 'SELECT pg_sleep%' AND pid <> pg_backend_pid()").fetchone()[0]
                locks = c.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'").fetchone()[0]
            if not n:
                break
            time.sleep(0.2)
        assert n == 0 and locks == 0
    finally:
        p.kill()



# ---- a lock the upgrade needs is held: bounded retries, the holder named, readers not held behind the wait ---------------------

def _probe_then(tmp_path, cluster, name, second_sql, extra=""):
    """probe_0001 (table probe.t1, 1,000 rows) applied, then probe_0002 (``second_sql``, ``extra`` module attributes) pending. Returns the
    environment that runs the pending revision."""
    d = write_probe(tmp_path, second_sql=second_sql)
    (d / "0002_p.py").rename(tmp_path / "0002_p.py.held")
    env = edition_with(tmp_path, d)
    assert run_migrate(cluster.url(name, MIGRATE), **env).returncode == 0
    (tmp_path / "0002_p.py.held").rename(d / "0002_p.py")
    if extra:
        (d / "0002_p.py").write_text((d / "0002_p.py").read_text().replace("def upgrade():", f"{extra}\ndef upgrade():", 1))
    with connect(cluster, name) as c:
        c.execute("INSERT INTO probe.t1 (id) SELECT generate_series(1, 1000)")
    return env


def _holder(cluster, name, sql="SELECT count(*) FROM probe.t1", snapshot=False, app="lock-holder"):
    """A session idle in a transaction that ran ``sql``: it keeps the locks that took, and with ``snapshot`` its snapshot too."""
    h = psycopg.connect(host="127.0.0.1", port=cluster.port, user="postgres", dbname=name, application_name=app)
    if snapshot:
        h.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    h.execute(sql)
    return h


def _upgrade_waits_on(cluster, name, holder_pid, timeout=60.0):
    """Block until a session of the migrate login waits for a lock that ``holder_pid`` holds."""
    deadline = time.monotonic() + timeout
    with connect(cluster, name) as c:
        while time.monotonic() < deadline:
            if c.execute("SELECT count(*) FROM pg_stat_activity WHERE usename = %s AND %s = ANY(pg_blocking_pids(pid))",
                         (MIGRATE, holder_pid)).fetchone()[0]:
                return
            time.sleep(0.05)
    raise AssertionError("the upgrade never waited for the holder")


def test_a_held_lock_ends_the_upgrade_at_its_deadline_and_names_the_holder(db, tmp_path):
    cluster, name = db
    env = _probe_then(tmp_path, cluster, name, "ALTER TABLE probe.t1 ADD COLUMN c int")
    with _holder(cluster, name) as h:
        pid = h.info.backend_pid
        t0 = time.monotonic()
        r = run_migrate(cluster.url(name, MIGRATE), PG_MIGRATE_DDL_WAIT_S="6", PG_MIGRATE_RETRY_BASE_S="0.5", **env)
        took = time.monotonic() - t0
    out = r.stdout + r.stderr
    assert r.returncode == 7, out
    assert took < 6 + 15, took                                         # the deadline, one last attempt and the start-up of the runner
    named = set(re.findall(r"pid (\d+) ", out.split("was held by", 1)[-1]))
    assert named == {str(pid)} and "login postgres" in out and "application lock-holder" in out, out   # only the holder: never the runner's own sessions
    assert "SELECT count(*)" not in out                                # no query text
    assert "runs as one transaction and was rolled back" in out, out   # an installed database: the whole upgrade or none of it
    with connect(cluster, name) as c:                                  # nothing of the revision stays
        assert c.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'probe' AND column_name = 'c'").fetchone()[0] == 0


def test_on_an_empty_database_the_deadline_names_the_waiting_revision_and_the_earlier_ones_stay(db, tmp_path):
    """On an empty database each revision commits on its own: the message names the one that waited, says nothing was rolled back as a
    whole, and the next run continues from it."""
    cluster, name = db
    env = edition_with(tmp_path, write_probe(tmp_path, second_sql="SELECT pg_advisory_xact_lock(424242)"))
    with _holder(cluster, name, sql="SELECT pg_advisory_xact_lock(424242)") as h:
        r = run_migrate(cluster.url(name, MIGRATE), PG_MIGRATE_DDL_WAIT_S="4", PG_MIGRATE_RETRY_BASE_S="0.5", **env)
        pid = h.info.backend_pid
    out = r.stdout + r.stderr
    current, _, _ = out.split("was held by", 1)[-1].partition("seen blocking earlier")
    assert r.returncode == 7 and f"pid {pid} " in current, out
    assert "still stopped revision probe_0002 after" in out and "those before probe_0002 stay applied" in out and "rolled back" not in out, out
    with connect(cluster, name) as c:                                  # probe_0001 committed before probe_0002 waited
        assert c.execute("SELECT to_regclass('probe.t1') IS NOT NULL").fetchone()[0]
    assert run_migrate(cluster.url(name, MIGRATE), **env).returncode == 0



def test_at_the_deadline_a_holder_that_already_ended_is_named_only_as_seen_earlier(db, tmp_path):
    cluster, name = db
    env = _probe_then(tmp_path, cluster, name, "ALTER TABLE probe.t1 ADD COLUMN c int")
    with _holder(cluster, name, app="early-holder") as early, _holder(cluster, name, app="late-holder") as late:
        p = start_migrate(cluster.url(name, MIGRATE), PG_MIGRATE_DDL_WAIT_S="8", PG_MIGRATE_RETRY_BASE_S="0.5", **env)
        try:
            _upgrade_waits_on(cluster, name, early.info.backend_pid)
            time.sleep(0.6)                                            # sampled at 5 Hz while the attempt waits
            early.commit()                                             # the session stays; its transaction, and its lock, end
            out, _ = p.communicate(timeout=120)
        finally:
            p.kill()
        early_pid, late_pid = early.info.backend_pid, late.info.backend_pid
    assert p.returncode == 7, out
    current, _, earlier = out.split("was held by", 1)[-1].partition("also seen blocking earlier")
    assert f"pid {late_pid} " in current and "application late-holder" in current, out
    assert f"pid {early_pid} " not in current and "early-holder" not in current, out
    assert f"pid {early_pid} " in earlier and "application early-holder" in earlier, out


def test_no_attempt_starts_after_the_deadline_even_when_the_lock_is_freed_in_the_last_backoff(db, tmp_path):
    cluster, name = db
    env = _probe_then(tmp_path, cluster, name, "ALTER TABLE probe.t1 ADD COLUMN c int")
    with _holder(cluster, name) as h:
        p = start_migrate(cluster.url(name, MIGRATE), PG_MIGRATE_DDL_WAIT_S="4", PG_MIGRATE_RETRY_BASE_S="30", **env)
        try:
            _upgrade_waits_on(cluster, name, h.info.backend_pid)
            time.sleep(1.5)                                            # the 1 s wait has timed out: the backoff runs to the deadline
            h.commit()
            out, _ = p.communicate(timeout=120)
        finally:
            p.kill()
    assert p.returncode == 7 and out.count("lock timeout, retrying") == 1, out
    assert "also seen blocking earlier" in out, out                    # it had ended by the deadline
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'probe' AND column_name = 'c'").fetchone()[0] == 0


def test_a_blocker_report_whose_session_hangs_still_ends_the_upgrade_at_its_deadline(db, tmp_path, monkeypatch, capsys):
    """The report of who blocks is read on a session of its own. When that session's reads hang, the run still stops close to its deadline,
    names what it saw without claiming it still holds the lock, and lets go of the migrate lock."""
    from db import migrate
    cluster, name = db
    env = _probe_then(tmp_path, cluster, name, "ALTER TABLE probe.t1 ADD COLUMN c int")
    with connect(cluster, name) as c:                                  # the 11th sample on, each read of the report hangs for a minute
        c.execute("CREATE SEQUENCE probe.samples; GRANT USAGE ON SCHEMA probe TO PUBLIC; GRANT USAGE ON SEQUENCE probe.samples TO PUBLIC")
    monkeypatch.setattr(migrate, "BLOCKERS_SQL", "SELECT q.* FROM (SELECT nextval('probe.samples') AS n) s CROSS JOIN LATERAL "
                        "(SELECT pg_sleep(CASE WHEN s.n > 10 THEN 60 ELSE 0 END)) z CROSS JOIN LATERAL (" + migrate.BLOCKERS_SQL + ") q")
    for k, v in {**env, "PG_MIGRATE_URL": cluster.url(name, MIGRATE), "PG_MIGRATE_DDL_WAIT_S": "4", "PG_MIGRATE_RETRY_BASE_S": "0.5"}.items():
        monkeypatch.setenv(k, v)
    with _holder(cluster, name) as h:
        t0 = time.monotonic()
        code = migrate.main(["upgrade"])
        took = time.monotonic() - t0
        pid = h.info.backend_pid
    out = capsys.readouterr().out
    assert code == 7, out
    assert took < 4 + 12, (took, out)                                  # not the minute a hung read takes
    current, _, earlier = out.split("was held by", 1)[-1].partition("seen blocking earlier")
    assert f"pid {pid} " not in current and f"pid {pid} " in earlier, out
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'").fetchone()[0] == 0


def _prepared(cluster, name, gid, sql="SELECT count(*) FROM probe.t1"):
    """A prepared transaction that ran ``sql`` (by default a read of probe.t1): it keeps that lock with no session at all, until COMMIT or
    ROLLBACK PREPARED."""
    with psycopg.connect(host="127.0.0.1", port=cluster.port, user="postgres", dbname=name) as c:
        if c.execute("SHOW max_prepared_transactions").fetchone()[0] == "0":
            pytest.skip("the server allows no prepared transactions (max_prepared_transactions)")
        c.execute(sql)
        c.execute(f"PREPARE TRANSACTION '{gid}'")


def _end_prepared(cluster, name, gid, how="ROLLBACK"):
    with psycopg.connect(host="127.0.0.1", port=cluster.port, user="postgres", dbname=name, autocommit=True) as c:
        if c.execute("SELECT 1 FROM pg_prepared_xacts WHERE gid = %s", (gid,)).fetchone():
            c.execute(f"{how} PREPARED '{gid}'")


def test_a_prepared_transaction_that_holds_the_lock_is_named_by_its_gid(db, tmp_path):
    cluster, name = db
    env = _probe_then(tmp_path, cluster, name, "ALTER TABLE probe.t1 ADD COLUMN c int")
    _prepared(cluster, name, "pg14-held")
    try:
        r = run_migrate(cluster.url(name, MIGRATE), PG_MIGRATE_DDL_WAIT_S="4", PG_MIGRATE_RETRY_BASE_S="0.5", **env)
    finally:
        _end_prepared(cluster, name, "pg14-held")
    current, _, _ = r.stdout.split("was held by", 1)[-1].partition("seen blocking earlier")
    assert r.returncode == 7 and "prepared transaction 'pg14-held'" in current, r.stdout


def test_a_prepared_transaction_that_ended_before_the_deadline_is_only_seen_earlier(db, tmp_path):
    cluster, name = db
    env = _probe_then(tmp_path, cluster, name, "ALTER TABLE probe.t1 ADD COLUMN c int")
    _prepared(cluster, name, "pg14-gone")
    try:
        with _holder(cluster, name, app="late-holder") as late:
            p = start_migrate(cluster.url(name, MIGRATE), PG_MIGRATE_DDL_WAIT_S="8", PG_MIGRATE_RETRY_BASE_S="0.5", **env)
            try:
                _upgrade_waits_on(cluster, name, 0)                    # pg_blocking_pids gives 0 for a prepared transaction
                time.sleep(0.6)
                _end_prepared(cluster, name, "pg14-gone", "COMMIT")
                out, _ = p.communicate(timeout=120)
            finally:
                p.kill()
            late_pid = late.info.backend_pid
    finally:
        _end_prepared(cluster, name, "pg14-gone")
    current, _, earlier = out.split("was held by", 1)[-1].partition("seen blocking earlier")
    assert p.returncode == 7 and f"pid {late_pid} " in current, out
    assert "prepared" not in current and "prepared transaction 'pg14-gone'" in earlier, out


def test_only_a_prepared_transaction_whose_lock_conflicts_is_named(db, tmp_path):
    """A plain index build takes SHARE: a prepared reader (ACCESS SHARE) is not in its way, a prepared writer (ROW EXCLUSIVE) is."""
    cluster, name = db
    env = _probe_then(tmp_path, cluster, name, "CREATE INDEX t1_id_plain ON probe.t1 (id)")
    _prepared(cluster, name, "pg14-reader")
    try:
        _prepared(cluster, name, "pg14-writer", "INSERT INTO probe.t1 (id) VALUES (-1)")
        r = run_migrate(cluster.url(name, MIGRATE), PG_MIGRATE_DDL_WAIT_S="4", PG_MIGRATE_RETRY_BASE_S="0.5", **env)
    finally:
        _end_prepared(cluster, name, "pg14-writer")
        _end_prepared(cluster, name, "pg14-reader")
    current, _, _ = r.stdout.split("was held by", 1)[-1].partition("seen blocking earlier")
    assert r.returncode == 7 and "prepared transaction 'pg14-writer'" in current, r.stdout
    assert "pg14-reader" not in r.stdout, r.stdout


def test_a_holder_that_rolled_back_to_a_savepoint_before_the_deadline_is_only_seen_earlier(db, tmp_path):
    """ROLLBACK TO SAVEPOINT lets go of the locks taken after the savepoint: the transaction is still open, but no longer in the way."""
    cluster, name = db
    env = _probe_then(tmp_path, cluster, name, "ALTER TABLE probe.t1 ADD COLUMN c int")
    with psycopg.connect(host="127.0.0.1", port=cluster.port, user="postgres", dbname=name, application_name="savepoint-holder") as h:
        h.execute("SELECT 1")
        h.execute("SAVEPOINT s")
        h.execute("SELECT count(*) FROM probe.t1")
        p = start_migrate(cluster.url(name, MIGRATE), PG_MIGRATE_DDL_WAIT_S="4", PG_MIGRATE_RETRY_BASE_S="30", **env)
        try:
            _upgrade_waits_on(cluster, name, h.info.backend_pid)
            time.sleep(1.5)                                            # the 1 s wait has timed out: the backoff runs to the deadline
            h.execute("ROLLBACK TO SAVEPOINT s")
            out, _ = p.communicate(timeout=120)
        finally:
            p.kill()
        pid = h.info.backend_pid
        h.rollback()
    current, _, earlier = out.split("was held by", 1)[-1].partition("seen blocking earlier")
    assert p.returncode == 7, out
    assert f"pid {pid} " not in current and f"pid {pid} " in earlier, out


def test_a_lock_held_past_the_online_steps_fixed_retries_ends_at_the_deadline_and_names_the_holder(db, tmp_path):
    """An ONLINE_COLUMNS entry is added before the upgrade's transaction, one statement at a time: its lock waits count against the same
    PG_MIGRATE_DDL_WAIT_S, which here outlasts the ~12.5 s that five 1 s waits and their backoff take."""
    cluster, name = db
    env = _probe_then(tmp_path, cluster, name, "ALTER TABLE probe.t1 ADD COLUMN IF NOT EXISTS c2 int",
                      extra='ONLINE_COLUMNS = [{"table": "probe.t1", "name": "c2", "type": "int"}]')
    with _holder(cluster, name) as h:
        r = run_migrate(cluster.url(name, MIGRATE), PG_MIGRATE_DDL_WAIT_S="15", PG_MIGRATE_RETRY_BASE_S="0.5", **env)
        pid = h.info.backend_pid
    current, _, _ = r.stdout.split("was held by", 1)[-1].partition("seen blocking earlier")
    assert r.returncode == 7 and f"pid {pid} " in current and "application lock-holder" in current, r.stdout
    assert "still stopped the online step `ALTER TABLE probe.t1 ADD COLUMN IF NOT EXISTS c2 int` after" in r.stdout, r.stdout     # the statement that waited
    assert "The upgrade had not started" in r.stdout and "rolled back" not in r.stdout, r.stdout
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'probe' AND column_name = 'c2'").fetchone()[0] == 0


def test_one_lock_report_session_serves_every_online_statement_and_the_upgrade(db, tmp_path, monkeypatch, capsys):
    """Many quick online statements, then the upgrade: one report, one session (its application_name), handed each statement's backend and
    attempt in turn, and closed when the run ends."""
    import threading

    from db import migrate
    cluster, name = db
    cols = [f"c{i}" for i in range(30)]
    env = _probe_then(tmp_path, cluster, name, "ALTER TABLE probe.t1 " + ", ".join(f"ADD COLUMN IF NOT EXISTS {c} int" for c in cols),
                      extra=f"ONLINE_COLUMNS = {[{'table': 'probe.t1', 'name': c, 'type': 'int'} for c in cols]!r}")
    made: list[object] = []

    class Counted(migrate._Blockers):
        def __init__(self, cfg) -> None:
            made.append(self)
            super().__init__(cfg)
    monkeypatch.setattr(migrate, "_Blockers", Counted)
    for k, v in {**env, "PG_MIGRATE_URL": cluster.url(name, MIGRATE)}.items():
        monkeypatch.setenv(k, v)
    counts, done = [], threading.Event()
    sql = "SELECT count(*) FROM pg_stat_activity WHERE application_name = 'db.migrate lock report'"

    def poll() -> None:
        with connect(cluster, name) as c:
            while not done.is_set():
                counts.append(c.execute(sql).fetchone()[0])
                time.sleep(0.005)
    poller = threading.Thread(target=poll, daemon=True)
    poller.start()
    try:
        code = migrate.main(["upgrade"])
    finally:
        done.set()
        poller.join(10)
    out = capsys.readouterr().out
    assert code == 0 and out.count("added online") == len(cols), out
    assert len(made) == 1 and max(counts) == 1, (len(made), max(counts))
    with connect(cluster, name) as c:                                  # the worker closes its session once the run has ended
        deadline = time.monotonic() + 5
        while c.execute(sql).fetchone()[0] and time.monotonic() < deadline:
            time.sleep(0.05)
        assert c.execute(sql).fetchone()[0] == 0

def test_a_held_lock_is_retried_and_readers_queued_behind_the_wait_get_their_rows(db, tmp_path):
    """The table's lock is the last step of the revision, so what readers wait behind is the upgrade's lock wait, not its hold (that one lasts
    to its commit)."""
    cluster, name = db
    env = _probe_then(tmp_path, cluster, name, "ALTER TABLE probe.t1 ADD COLUMN c int")
    errors: list[str] = []
    reads = 0
    with _pgbouncer(cluster, name, tmp_path, ["postgres"]) as port, _holder(cluster, name) as h:
        p = start_migrate(cluster.url(name, MIGRATE), PG_MIGRATE_RETRY_BASE_S="0.1", **env)
        try:
            _upgrade_waits_on(cluster, name, h.info.backend_pid)
            stop = time.monotonic() + 4.0
            with psycopg.connect(host="127.0.0.1", port=port, user="postgres", dbname=name, autocommit=True) as reader:
                while time.monotonic() < stop:                         # a reader of the query class: it waits 2 s for a lock at most
                    try:
                        with reader.transaction():
                            reader.execute("SET LOCAL lock_timeout = '2s'")
                            reader.execute("SELECT count(*) FROM probe.t1").fetchone()
                        reads += 1
                    except psycopg.errors.LockNotAvailable as exc:
                        errors.append(str(exc).splitlines()[0])
            h.commit()
            out, _ = p.communicate(timeout=120)
        finally:
            p.kill()
    assert errors == [] and reads > 0, (errors, reads)
    assert p.returncode == 0 and "lock timeout, retrying" in out, out
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'probe' AND column_name = 'c'").fetchone()[0] == 1


def test_a_deadlock_the_upgrade_loses_is_retried_and_the_next_attempt_applies_it(db, tmp_path):
    """A ``.sql`` revision takes two locks in the opposite order to a writer that already holds the second and waits for the first. The
    upgrade's wait closes the cycle; it waits 1 s (deadlock_timeout) before the check, the writer 60 s, so the upgrade is the one aborted
    (40P01). The whole attempt is rolled back, the writer finishes, and the next attempt applies the revision."""
    import threading
    cluster, name = db
    first, second = 424243, 424244
    # lock_timeout above deadlock_timeout for the closing wait: the deadlock check, not the 1 s lock wait, ends it
    env = _probe_then(tmp_path, cluster, name, f"SELECT pg_advisory_xact_lock({first});\nSELECT pg_sleep(2);\n"
                      f"SET LOCAL lock_timeout = '30s';\nSELECT pg_advisory_xact_lock({second});\nALTER TABLE probe.t1 ADD COLUMN c int")
    errors: list[BaseException] = []
    with psycopg.connect(host="127.0.0.1", port=cluster.port, user="postgres", dbname=name, application_name="deadlock-writer") as w:
        w.execute("SET deadlock_timeout = '60s'")
        w.execute("SELECT pg_advisory_xact_lock(%s)", (second,))
        p = start_migrate(cluster.url(name, MIGRATE), PG_MIGRATE_DDL_WAIT_S="60", PG_MIGRATE_RETRY_BASE_S="0.5", **env)
        try:
            with connect(cluster, name) as c:                          # the upgrade holds the first lock (and sleeps)
                deadline = time.monotonic() + 60
                while not c.execute("SELECT EXISTS (SELECT 1 FROM pg_locks l JOIN pg_stat_activity a USING (pid) WHERE l.locktype = 'advisory' "
                                    "AND l.objid = %s AND l.granted AND a.usename = %s)", (first, MIGRATE)).fetchone()[0]:
                    assert time.monotonic() < deadline, "the upgrade never took the first lock"
                    time.sleep(0.05)

            def wait_for_first() -> None:
                try:
                    w.execute("SELECT pg_advisory_xact_lock(%s)", (first,))
                    w.commit()
                except BaseException as exc:
                    errors.append(exc)
            writer = threading.Thread(target=wait_for_first, daemon=True)
            writer.start()
            out, _ = p.communicate(timeout=120)
            writer.join(30)
        finally:
            p.kill()
    assert errors == [] and not writer.is_alive(), errors              # the writer was never the one aborted
    assert p.returncode == 0 and out.count("deadlock, retrying") == 1, out
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'probe' AND column_name = 'c'").fetchone()[0] == 1


def test_a_long_transaction_on_another_table_or_a_snapshot_holds_up_no_upgrade(db, tmp_path):
    cluster, name = db
    env = _probe_then(tmp_path, cluster, name, "ALTER TABLE probe.t1 ADD COLUMN c int")
    with _holder(cluster, name, "SELECT count(*) FROM kernel.settings"), _holder(cluster, name, "SELECT now()", snapshot=True):
        t0 = time.monotonic()
        r = run_migrate(cluster.url(name, MIGRATE), PG_MIGRATE_DDL_WAIT_S="30", **env)
        took = time.monotonic() - t0
    assert r.returncode == 0 and "lock timeout" not in r.stdout, r.stdout
    assert took < 30, took


def test_an_online_index_build_that_waits_for_an_older_transaction_names_it(db, tmp_path):
    """CREATE INDEX CONCURRENTLY waits for every transaction with an older snapshot, which may hold no lock on the table at all."""
    from db.migrate import PROGRESS_EVERY_S
    cluster, name = db
    env = _probe_then(tmp_path, cluster, name, "CREATE INDEX IF NOT EXISTS t1_id_idx ON probe.t1 (id)",
                      extra='ONLINE_INDEXES = [{"table": "probe.t1", "name": "t1_id_idx", "cols": "id"}]')
    with _holder(cluster, name, "SELECT now()", snapshot=True) as h:
        pid = h.info.backend_pid
        p = start_migrate(cluster.url(name, MIGRATE), **env)
        try:
            _upgrade_waits_on(cluster, name, pid)
            time.sleep(PROGRESS_EVERY_S + 1.5)                         # one progress report while it waits
            h.commit()
            out, _ = p.communicate(timeout=120)
        finally:
            p.kill()
    assert p.returncode == 0, out
    waits = [line for line in out.splitlines() if "probe.t1_id_idx: waiting for pid" in line]
    assert waits and all(f"pid {pid} " in w and "application lock-holder" in w for w in waits), out
    assert "SELECT now()" not in out


def test_profile_fence_is_volatile_read_committed_and_callable_by_the_login(db):
    cluster, name = db
    assert run_migrate(cluster.url(name, MIGRATE)).returncode == 0
    with connect(cluster, name, "pipeshub_node_login") as c:
        c.autocommit = False
        # the fence is SECURITY DEFINER: the login runs it before any role switch and holds no privilege on the table it reads
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="deployment_profile"):
            c.execute("SELECT epoch FROM platform.deployment_profile")
        c.rollback()
        c.execute("SELECT kernel.assert_profile_epoch(1)")
        c.rollback()
        c.execute("SELECT set_config('role', 'pipeshub_node', true)")
        c.execute("SELECT kernel.assert_profile_epoch(1)")
        with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):               # not planned away although its result is unused
            c.execute("SELECT 1 FROM (SELECT kernel.assert_profile_epoch(2) AS x) s")
        c.rollback()
    with connect(cluster, name, "pipeshub_node_login") as c:
        c.autocommit = False
        c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        c.execute("SELECT set_config('role', 'pipeshub_node', true)")
        with pytest.raises(psycopg.errors.InvalidTransactionState, match="READ COMMITTED"):
            c.execute("SELECT kernel.assert_profile_epoch(1)")
        c.rollback()
    with connect(cluster, name) as c:
        assert c.execute("SELECT provolatile FROM pg_proc WHERE oid = 'kernel.assert_profile_epoch(int)'::regprocedure").fetchone()[0] == "v"
        grants = {(r[0], r[1]) for r in c.execute(
            "SELECT grantee::regrole::text, privilege_type FROM information_schema.role_usage_grants WHERE false UNION ALL "
            "SELECT a.grantee::regrole::text, a.privilege_type FROM pg_namespace n, aclexplode(n.nspacl) a WHERE n.nspname = 'kernel' AND a.grantee <> n.nspowner")}
        assert {("pipeshub_query_login", "USAGE"), ("pipeshub_node_login", "USAGE")} <= grants


def _prologue(fence: str) -> str:
    """The units' shape (app/core/db/uow.py, src/libs/db/uow.ts): the org is set in a materialized pre that the fence's subquery reads."""
    return ("WITH pre AS MATERIALIZED (SELECT %s::text AS role, set_config('app.org_id', %s, true) AS org) "
            f"SELECT s.fence FROM pre, LATERAL (SELECT set_config('role', pre.role, true), {fence}(1) AS fence WHERE pre.org IS NOT NULL) s")


def test_the_write_fences_refuse_only_an_org_whose_writes_are_held(db):
    """kernel.org_writes_held holds no org here, so both fences answer as before; a body that holds one org (as an extra migration
    location would plant) refuses that org's write units with 25006, and only them."""
    cluster, name = db
    assert run_migrate(cluster.url(name, MIGRATE)).returncode == 0
    held, other = "a" * 24, "b" * 24

    def prologue(login: str, role: str, fence: str, org: str) -> None:
        with connect(cluster, name, login) as c:
            c.autocommit = False
            try:
                c.execute(_prologue(fence), (role, org))
            finally:
                c.rollback()

    def every_unit(org: str) -> None:
        prologue("pipeshub_node_login", "pipeshub_node", "kernel.assert_profile_epoch", org)
        prologue("pipeshub_node_login", "pipeshub_node", "kernel.assert_store_epoch", org)

    for org in (held, other, ""):
        every_unit(org)
    def hold_body(body: str) -> None:      # what an extra migration location's run does: the owner replaces the body
        with connect(cluster, name) as c:
            c.execute("GRANT CREATE ON SCHEMA kernel TO pipeshub_vetted_kernel")
            c.execute("SET ROLE pipeshub_vetted_kernel")
            c.execute("CREATE OR REPLACE FUNCTION kernel.org_writes_held(p_org text) RETURNS boolean LANGUAGE plpgsql STABLE SECURITY DEFINER "
                      f"SET search_path = pg_catalog, kernel, pg_temp SET standard_conforming_strings = on AS $fn$ BEGIN {body} END $fn$")
            c.execute("RESET ROLE")
            c.execute("REVOKE CREATE ON SCHEMA kernel FROM pipeshub_vetted_kernel")

    hold_body(f"RETURN p_org = '{held}';")
    try:
        for fence in ("kernel.assert_profile_epoch", "kernel.assert_store_epoch"):
            with pytest.raises(psycopg.errors.ReadOnlySqlTransaction, match="writes are held"):
                prologue("pipeshub_node_login", "pipeshub_node", fence, held)
        every_unit(other)
        every_unit("")
    finally:
        hold_body("RETURN false;")
    with connect(cluster, name) as c:      # nobody but the fences' owner can call the hook
        for role in ("pipeshub_node", "pipeshub_jobs"):
            assert c.execute("SELECT has_function_privilege(%s, 'kernel.org_writes_held(text)', 'EXECUTE')", (role,)).fetchone()[0] is False


def test_the_owner_removes_rows_only_of_an_org_that_org_erase_allows_names_with_no_table_lock(db):
    """Every org table carries org_erase for the owner role. Here kernel.org_erase_allows names no org, so the owner reaches no
    org row; a body that names one org (as an extra migration location would plant) lets the owner delete that org's rows, with
    the triggers writing that org's derived rows, under row security: no ACCESS EXCLUSIVE lock and nothing of another org."""
    cluster, name = db
    assert run_migrate(cluster.url(name, MIGRATE)).returncode == 0
    gone, kept = "a" * 24, "b" * 24
    with connect(cluster, name) as c:
        for org in (gone, kept):
            c.execute("INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT %s, 'records', 'r' || i, '{}' FROM generate_series(1, 50) i", (org,))
        missing = c.execute("SELECT g.rel::text FROM kernel.rls_registry g WHERE g.class IN ('org', 'lineage') AND NOT EXISTS "
                            "(SELECT 1 FROM pg_policy p WHERE p.polrelid = g.rel AND p.polname = 'org_erase')").fetchall()
        assert missing == []

    def owner_delete(org: str) -> tuple[int, list]:
        with connect(cluster, name, MIGRATE) as m:
            m.autocommit = False
            n = m.execute("DELETE FROM graph.nodes WHERE org_id = %s", (org,)).rowcount
            modes = m.execute("SELECT DISTINCT mode FROM pg_locks WHERE pid = pg_backend_pid() AND locktype = 'relation'").fetchall()
            m.commit()
            return n, sorted(x for (x,) in modes)

    def erase_body(body: str) -> None:      # what an extra migration location's run does: the owner replaces the body
        with connect(cluster, name) as c:
            c.execute("SET ROLE pipeshub_owner")
            c.execute(f"CREATE OR REPLACE FUNCTION kernel.org_erase_allows(p_org text) RETURNS boolean LANGUAGE sql STABLE "
                      f"SET search_path = pg_catalog, kernel, pg_temp AS $fn$ {body} $fn$")

    assert owner_delete(gone)[0] == 0
    erase_body(f"SELECT p_org = '{gone}'")
    try:
        assert owner_delete(kept)[0] == 0
        n, modes = owner_delete(gone)
        assert n == 50 and "AccessExclusiveLock" not in modes, modes
        with connect(cluster, name) as c:
            assert c.execute("SELECT count(*) FROM graph.nodes WHERE org_id = %s", (kept,)).fetchone()[0] == 50
            assert c.execute("SELECT count(*) FROM kg.graph_changes WHERE org_id = %s", (gone,)).fetchone()[0] > 0     # the capture trigger ran
            with pytest.raises(psycopg.errors.InsufficientPrivilege):             # the owner writes nothing of another org
                with connect(cluster, name, MIGRATE) as m:
                    m.execute("INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES (%s, 'records', 'x', '{}')", (kept,))
    finally:
        erase_body("SELECT false")
    with connect(cluster, name) as c, c.transaction(force_rollback=True):        # the check expects the policy on every org table
        c.execute("DROP POLICY org_erase ON graph.edges")
        assert ("142 org_erase policy is missing or differs", "graph.edges") in c.execute("SELECT rule, object FROM kernel.rls_violations").fetchall()
    with connect(cluster, name) as c, c.transaction(force_rollback=True):        # and only in its own shape: for the owner alone
        c.execute("ALTER POLICY org_erase ON graph.edges TO pipeshub_owner, pipeshub_node")
        found = c.execute("SELECT rule, object FROM kernel.rls_violations").fetchall()
        assert {("04 unexpected policy org_erase", "graph.edges"), ("142 org_erase policy is missing or differs", "graph.edges")} <= set(found)


def test_the_backup_login_reads_only_what_backup_allows_admits(db):
    """Every org table's backup_read policy asks kernel.backup_allows(org_id), and a global table's SELECT for the backup login
    follows kernel.settings.backup_reads_global. Here both admit everything, so the backup login reads the install's org and its
    global tables, as before. A body that admits only that org (as an extra migration location would plant) refuses a row of any
    other org; one that admits nothing shows none; with the setting off, a re-applied global table loses the backup login's SELECT."""
    cluster, name = db
    assert run_migrate(cluster.url(name, MIGRATE)).returncode == 0
    mine, other = "a" * 24, "b" * 24
    seed = "INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT %s, 'records', 'r' || i, '{}' FROM generate_series(1, 5) i"
    with connect(cluster, name) as c:
        c.execute(seed, (mine,))
        wrong = c.execute("SELECT p.polrelid::regclass::text, pg_get_expr(p.polqual, p.polrelid) FROM pg_policy p WHERE p.polname = 'backup_read' "
                          "AND pg_get_expr(p.polqual, p.polrelid) <> 'kernel.backup_allows(org_id)'").fetchall()
        assert wrong == []
        org_rels = [r for (r,) in c.execute("SELECT g.rel::text FROM kernel.rls_registry g WHERE g.class IN ('org', 'lineage') ORDER BY 1")]
        glob = c.execute("SELECT g.rel::text, g.jobs_access, g.vetted_read, g.vetted_write FROM kernel.rls_registry g "
                         "WHERE g.class = 'global' ORDER BY 1 LIMIT 1").fetchone()
        assert org_rels and glob

    def backup_sees() -> tuple[set, bool]:
        with connect(cluster, name, "pipeshub_backup") as b:
            orgs = {o for (o,) in b.execute("SELECT DISTINCT org_id FROM graph.nodes")}
            for rel in org_rels:            # every org relation is readable (no permission error) under any body
                b.execute(f"SELECT count(*) FROM {rel}")
            return orgs, b.execute("SELECT has_table_privilege(%s, 'SELECT')", (glob[0],)).fetchone()[0]

    def backup_body(body: str, reads_global: bool) -> None:    # what an extra migration location's run does, as the owner
        with connect(cluster, name) as c:
            c.execute("SET ROLE pipeshub_owner")
            c.execute(f"CREATE OR REPLACE FUNCTION kernel.backup_allows(p_org text) RETURNS boolean LANGUAGE sql STABLE AS $fn$ {body} $fn$")
            c.execute("UPDATE kernel.settings SET backup_reads_global = %s", (reads_global,))
            c.execute("SELECT kernel.apply_rls(%s::regclass, 'global', %s, %s, '5s', %s)", glob)

    assert backup_sees() == ({mine}, True)
    with connect(cluster, name, "pipeshub_backup") as b:    # the default body is inlined: no call per row
        plan = "\n".join(r for (r,) in b.execute("EXPLAIN (COSTS OFF) SELECT * FROM graph.nodes"))
        assert "backup_allows" not in plan, plan
    backup_body(f"SELECT p_org = '{mine}'", False)
    with connect(cluster, name) as c:       # a row of another org, only to prove the narrowed bodies refuse it
        c.execute(seed, (other,))
    try:
        assert backup_sees() == ({mine}, False)
        backup_body("SELECT false", False)
        assert backup_sees() == (set(), False)
    finally:
        backup_body("SELECT true", True)
        with connect(cluster, name) as c:
            c.execute("DELETE FROM graph.nodes WHERE org_id = %s", (other,))
    assert backup_sees() == ({mine}, True)
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*) FROM kernel.rls_violations").fetchone()[0] == 0
        with c.transaction(force_rollback=True):        # the check still pins the policy's text
            c.execute("ALTER POLICY backup_read ON graph.edges USING (true)")
            found = c.execute("SELECT rule, object FROM kernel.rls_violations").fetchall()
            assert ("05 policy differs from template backup_read", "graph.edges") in found
    with connect(cluster, name) as c:                   # nobody but the backup login (and the owner) can call the hook
        for role in ("pipeshub_node", "pipeshub_jobs", "pipeshub_restore"):
            assert c.execute("SELECT has_function_privilege(%s, 'kernel.backup_allows(text)', 'EXECUTE')", (role,)).fetchone()[0] is False


def test_global_backup_reads_follow_the_setting_not_who_asks_the_row_rule(db):
    """kernel.backup_allows is asked only by the backup login (its policies, and db.restore_window on that login's connection).
    Whether that login reads the global tables is the setting kernel.settings.backup_reads_global, which kernel.apply_rls reads as
    the migrator: a row rule that depends on who asks (here: only the backup login itself) cannot take the global tables away."""
    cluster, name = db
    assert run_migrate(cluster.url(name, MIGRATE)).returncode == 0

    def reapply_globals(c) -> set:
        c.execute("SELECT kernel.apply_rls(rel, 'global', jobs_access, vetted_read, '5s', vetted_write) FROM kernel.rls_registry WHERE class = 'global'")
        return {s for (s,) in c.execute("SELECT has_table_privilege('pipeshub_backup', rel, 'SELECT') FROM kernel.rls_registry WHERE class = 'global'")}

    with connect(cluster, name) as c:
        c.execute("SET ROLE pipeshub_owner")
        c.execute("CREATE OR REPLACE FUNCTION kernel.backup_allows(p_org text) RETURNS boolean LANGUAGE sql STABLE "
                  "AS $fn$ SELECT current_user = 'pipeshub_backup' $fn$")
        assert reapply_globals(c) == {True}
        c.execute("UPDATE kernel.settings SET backup_reads_global = false")
        assert reapply_globals(c) == {False}
        c.execute("UPDATE kernel.settings SET backup_reads_global = true")
        assert reapply_globals(c) == {True}


def test_sole_org_refuses_while_the_backup_read_rule_may_hide_rows(db):
    """db.restore_window export without --org takes the only org whose rows the backup login sees. That is the install's org only
    while the backup read rule admits every org; under a narrowed rule an org it hides would look absent, so sole_org refuses and
    asks for --org."""
    cluster, name = db
    assert run_migrate(cluster.url(name, MIGRATE)).returncode == 0
    mine = "a" * 24
    with connect(cluster, name) as su, connect(cluster, name, MIGRATE) as migrate, connect(cluster, name, "pipeshub_backup") as backup:
        def backup_body(body: str) -> None:
            su.execute("SET ROLE pipeshub_owner")
            su.execute(f"CREATE OR REPLACE FUNCTION kernel.backup_allows(p_org text) RETURNS boolean LANGUAGE sql STABLE AS $fn$ {body} $fn$")
            su.execute("RESET ROLE")

        su.execute("INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES (%s, 'records', 'r1', '{}')", (mine,))
        assert restore_window.sole_org(migrate, backup) == mine
        backup_body("SELECT false")                     # the install's own org, hidden
        with pytest.raises(restore_window.Refused, match="backup read rule"):
            restore_window.sole_org(migrate, backup)
        backup_body(f"SELECT p_org = '{mine}'")         # narrowed, though it still admits the org: discovery is still not complete
        with pytest.raises(restore_window.Refused, match="backup read rule"):
            restore_window.sole_org(migrate, backup)
        backup_body("SELECT true")
        assert restore_window.sole_org(migrate, backup) == mine


def test_sole_org_refuses_when_the_backup_read_rule_is_replaced_while_it_lists_orgs(db):
    """sole_org checks that the rule is the default, then lists orgs table by table. A replacement that commits in between is
    used by the listing (the policy reads the function through the catalog, not the transaction snapshot), so sole_org reads
    the function's row again after the listing and refuses when it changed. The replacement is injected at the registry read
    that starts the listing."""
    cluster, name = db
    assert run_migrate(cluster.url(name, MIGRATE)).returncode == 0
    mine = "a" * 24
    with connect(cluster, name) as su, connect(cluster, name, MIGRATE) as migrate, connect(cluster, name, "pipeshub_backup") as backup:
        def backup_body(body: str) -> None:
            su.execute("SET ROLE pipeshub_owner")
            su.execute(f"CREATE OR REPLACE FUNCTION kernel.backup_allows(p_org text) RETURNS boolean LANGUAGE sql STABLE AS $fn$ {body} $fn$")
            su.execute("RESET ROLE")

        class ReplacedAtListing:
            def __init__(self, body: str) -> None:
                self.body = body

            def __getattr__(self, attr: str) -> object:
                return getattr(migrate, attr)

            def execute(self, query, *args):
                if self.body and "rls_registry" in str(query):
                    backup_body(self.body)
                    self.body = ""
                return migrate.execute(query, *args)

        su.execute("INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES (%s, 'records', 'r1', '{}')", (mine,))
        try:
            for body in ("SELECT false", "SELECT true"):        # hidden, and replaced by the same body
                backup_body("SELECT true")
                with pytest.raises(restore_window.Refused, match="was replaced while"):
                    restore_window.sole_org(ReplacedAtListing(body), backup)
            assert restore_window.sole_org(migrate, backup) == mine
        finally:
            backup_body("SELECT true")


@pytest.mark.parametrize("body", ["SELECT false", "SELECT true"])        # hides the org, and the same body again
@pytest.mark.parametrize("step", ["open", "export", "sequences"])
def test_a_backup_snapshot_refuses_when_the_read_rule_is_replaced_during_it(db, tmp_path, step, body):
    """open, export and sequences read as the backup login in one REPEATABLE READ snapshot. A replacement of the rule committed
    inside it is used by its later reads (policies reach the function through the catalog, not the snapshot), and a pg_proc
    SELECT inside it would still see the old row; so the rule's row is read outside the snapshot, before and after, and a change
    is refused before anything is recorded. The replacement is injected right after the snapshot's own access check."""
    cluster, name = db
    assert run_migrate(cluster.url(name, MIGRATE)).returncode == 0
    mine = "a" * 24
    with connect(cluster, name) as su, connect(cluster, name, MIGRATE) as migrate, connect(cluster, name, "pipeshub_backup") as backup:
        def backup_body(body: str) -> None:
            su.execute("SET ROLE pipeshub_owner")
            su.execute(f"CREATE OR REPLACE FUNCTION kernel.backup_allows(p_org text) RETURNS boolean LANGUAGE sql STABLE AS $fn$ {body} $fn$")
            su.execute("RESET ROLE")

        class ReplacedInSnapshot:
            def __init__(self, at: int) -> None:
                self.at = at

            def __getattr__(self, attr: str) -> object:
                return getattr(backup, attr)

            def execute(self, query, *args):
                cur = backup.execute(query, *args)
                if isinstance(query, str) and query.startswith("SELECT kernel.backup_allows("):
                    self.at -= 1
                    if self.at == 0:
                        backup_body(body)
                return cur

        try:
            if step == "sequences":
                restore_window.open_window(su, migrate, backup, mine, "pw-" + "x" * 20, hours=1)
                with pytest.raises(restore_window.Refused, match="was replaced while"):
                    restore_window.restore_sequences(migrate, ReplacedInSnapshot(1))
                assert migrate.execute("SELECT sequences_restored FROM kernel.restore_window").fetchone() == (False,)
            else:
                su.execute("INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES (%s, 'records', 'r1', '{}')", (mine,))
                with pytest.raises(restore_window.Refused, match="was replaced while"):
                    if step == "open":           # its first access check runs before the snapshot, its second inside
                        restore_window.open_window(su, migrate, ReplacedInSnapshot(2), mine, "pw-" + "x" * 20, hours=1)
                    else:
                        restore_window.export_org(migrate, ReplacedInSnapshot(1), mine, tmp_path)
                assert not (tmp_path / "order.txt").exists()
        finally:
            backup_body("SELECT true")
            restore_window.close_window(su, migrate, abandon=True)


def test_the_backup_read_rule_downgrades_to_the_open_policy_and_back(db):
    """The downgrade gives the backup login back what it read before the rule, even where a narrowed rule had taken the global
    tables' SELECT and nothing re-granted it: every global table is secured again from its registry row."""
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    assert run_migrate(url).returncode == 0

    def quals() -> set:
        with connect(cluster, name) as c:
            return {q for (q,) in c.execute("SELECT DISTINCT pg_get_expr(polqual, polrelid) FROM pg_policy WHERE polname = 'backup_read'")}

    def backup_reads_globals() -> set:
        with connect(cluster, name) as c:
            return {(r, s, u) for r, s, u in c.execute(
                "SELECT g.rel::text, has_table_privilege('pipeshub_backup', g.rel, 'SELECT'), has_schema_privilege('pipeshub_backup', c.relnamespace, 'USAGE') "
                "FROM kernel.rls_registry g JOIN pg_class c ON c.oid = g.rel WHERE g.class = 'global'")}

    before = backup_reads_globals()
    assert before and all(s and u for _, s, u in before)
    with connect(cluster, name) as c:       # a narrowed rule, as an extra migration location would plant
        c.execute("SET ROLE pipeshub_owner")
        c.execute("CREATE OR REPLACE FUNCTION kernel.backup_allows(p_org text) RETURNS boolean LANGUAGE sql STABLE AS $fn$ SELECT false $fn$")
        c.execute("UPDATE kernel.settings SET backup_reads_global = false")
        c.execute("SELECT kernel.apply_rls(rel, 'global', jobs_access, vetted_read, '5s', vetted_write) FROM kernel.rls_registry WHERE class = 'global'")
        for (rel,) in c.execute("SELECT rel::text FROM kernel.rls_registry WHERE class = 'global'").fetchall():
            c.execute(f"REVOKE USAGE ON SCHEMA {rel.split('.')[0]} FROM pipeshub_backup")
    assert not any(s for _, s, _ in backup_reads_globals())
    r = run_migrate(url, "downgrade", "kernel_0025", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert quals() == {"true"}
    assert backup_reads_globals() == before
    with connect(cluster, name) as c:
        assert c.execute("SELECT to_regprocedure('kernel.backup_allows(text)')").fetchone()[0] is None
        assert c.execute("SELECT count(*) FROM kernel.rls_violations").fetchone()[0] == 0
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout + r.stderr
    assert quals() == {"kernel.backup_allows(org_id)"}


def test_a_hold_is_recorded_behind_the_fences_barriers_so_no_writer_in_flight_outlives_it(db):
    """The fences ask for the hold after they hold their install-wide barrier (7341 for the profile fence, 7340 for the document
    store's), shared to commit: whoever records a hold takes both exclusively first, so it cannot start while any writer is past its
    fence, and while it is open every new writer is refused; the fences take no lock of their own for the hold."""
    cluster, name = db
    assert run_migrate(cluster.url(name, MIGRATE)).returncode == 0
    org, other = "a" * 24, "b" * 24
    take = "SELECT pg_try_advisory_xact_lock(7341, 1) AND pg_try_advisory_xact_lock(7340, 1)"

    def unit(fence: str, who: str) -> psycopg.Connection:
        c = connect(cluster, name, "pipeshub_node_login")
        c.autocommit = False
        c.execute(_prologue(fence), ("pipeshub_node", who))
        return c

    with connect(cluster, name) as k:
        for fence in ("assert_profile_epoch", "assert_store_epoch"):
            src = k.execute("SELECT prosrc FROM pg_proc WHERE oid = %s::regprocedure", (f"kernel.{fence}(int)",)).fetchone()[0]
            assert src.count("advisory") == 1 and "org_writes_held" in src
    for fence in ("kernel.assert_profile_epoch", "kernel.assert_store_epoch"):
        with unit(fence, org) as writer, connect(cluster, name) as opener:      # a writer is past its fence
            opener.autocommit = False
            assert opener.execute(take).fetchone()[0] is False
            opener.rollback()
            writer.rollback()                                                  # it ends
            assert opener.execute(take).fetchone()[0] is True                  # now the hold can be recorded
            for who in (org, other, ""):                                       # and nobody writes until it commits
                with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                    unit(fence, who).close()
            opener.rollback()
        unit(fence, org).close()


def test_a_downgrade_to_the_previous_revision_leaves_a_clean_catalog_and_upgrades_again(db):
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    assert run_migrate(url).returncode == 0
    r = run_migrate(url, "downgrade", "kernel_0010", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert c.execute("SELECT to_regclass('platform.jobs')").fetchone()[0] is None
        assert c.execute("SELECT count(*) FROM kernel.rls_registry WHERE rel::oid NOT IN (SELECT oid FROM pg_class)").fetchone()[0] == 0
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    assert epochs(cluster, name) == BUILT_HEADS


def test_the_conversation_downgrade_keeps_an_extension_the_graph_indexes_still_use(db):
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    assert run_migrate(url).returncode == 0
    # only the conversation module goes down: graph stays at its head, and its record indexes keep using btree_gin and pg_trgm
    r = run_migrate(url, "downgrade", "conversation_0001", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert c.execute("SELECT to_regclass('conversation.chat_sessions')").fetchone()[0] is None
        assert c.execute("SELECT to_regclass('graph.nodes_record_name_trgm')").fetchone()[0] is not None
        assert {x[0] for x in c.execute("SELECT extname FROM pg_extension WHERE extname IN ('btree_gin', 'pg_trgm')")} == {"btree_gin", "pg_trgm"}
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    assert epochs(cluster, name) == BUILT_HEADS


def test_the_jobs_role_reads_the_organisation_gauges_only_through_functions_and_the_revisions_round_trip(db):
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    assert run_migrate(url).returncode == 0
    policies = ("SELECT count(*) FROM pg_policies WHERE schemaname = 'identity' AND policyname = 'jobs_all' "
                "AND quote_ident(schemaname) || '.' || quote_ident(tablename) <> ALL(%s)", (EXTRA_MODULE_TABLES,))
    grants = ("SELECT table_name, privilege_type FROM information_schema.role_table_grants WHERE grantee = 'pipeshub_jobs' AND table_schema = 'identity' "
              "AND quote_ident(table_schema) || '.' || quote_ident(table_name) <> ALL(%s) ORDER BY 1, 2", (EXTRA_MODULE_TABLES,))
    gauges = {"gauge_user_counts": ["org_id", "n"], "gauge_live_orgs": ["org_id", "account_type", "domain"], "gauge_auth_configs": ["org_id", "auth_steps"]}
    readable_before = ("users", "orgs", "org_auth_config")      # what identity_0004 left the jobs role and identity_0006 takes away
    # identity_0007 (session families) and identity_0009 (used reset links) give the jobs role SELECT and DELETE on those tables, for the
    # expiry sweep, each under its own policy
    swept = ("session_families", "used_reset_links")
    families = [(t, p) for t in swept for p in ("DELETE", "SELECT")]

    def as_jobs(c, readable, n_tables, swept=swept):
        tables = [r[0] for r in c.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'identity' AND table_type = 'BASE TABLE' "
                                          "AND quote_ident(table_schema) || '.' || quote_ident(table_name) <> ALL(%s)", (EXTRA_MODULE_TABLES,)).fetchall()]
        assert len(tables) == n_tables
        c.execute("SET ROLE pipeshub_jobs")      # no app.org_id: the system context of the gauges
        for fn, cols in gauges.items():
            cur = c.execute(f"SELECT * FROM identity.{fn}()")
            assert [d.name for d in cur.description] == cols and len(cur.fetchall()) == 2
        for t in tables:
            if t in readable:
                assert len(c.execute(f"SELECT 1 FROM identity.{t}").fetchall()) == 2
            elif t in swept:
                assert c.execute(f"SELECT 1 FROM identity.{t}").fetchall() == []
            else:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute(f"SELECT 1 FROM identity.{t}")
        c.execute("RESET ROLE")

    with connect(cluster, name) as c:
        for org in ("a" * 24, "b" * 24):
            c.execute("INSERT INTO identity.orgs (org_id, domain, contact_email, account_type, created_at, updated_at) VALUES (%s, 'x.test', 'a@x.test', 'business', now(), now())", (org,))
            c.execute("INSERT INTO identity.users (org_id, id, slug, email, created_at, updated_at) VALUES (%s, %s, 'user-1', 'a@x.test', now(), now())", (org, "a" * 24))
            c.execute("INSERT INTO identity.org_auth_config (org_id, id, auth_steps, created_at, updated_at) VALUES (%s, %s, '[1]', now(), now())", (org, "a" * 24))
        assert c.execute(*policies).fetchone()[0] == len(swept)
        assert [tuple(x) for x in c.execute(*grants)] == families
        as_jobs(c, (), 14)      # every identity table refused (identity_0008 adds org_slugs, identity_0014 used_addresses), the gauges still answer
        for fn in gauges:
            who = [r[0] for r in c.execute("SELECT r.rolname FROM pg_roles r WHERE has_function_privilege(r.oid, %s::regprocedure, 'EXECUTE') AND NOT r.rolsuper ORDER BY 1", (f"identity.{fn}()",))]
            assert who == ["pipeshub_jobs", "pipeshub_vetted_identity"], who      # the grant, and the owner
    r = run_migrate(url, "downgrade", "identity_0005", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:      # the downgrade gives the jobs role back what identity_0005's code may still read
        assert [tuple(x) for x in c.execute(*grants)] == [(t, "SELECT") for t in ("org_auth_config", "orgs", "users")]
        assert c.execute(*policies).fetchone()[0] == 3
        as_jobs(c, readable_before, 11, swept=())      # identity_0009's sweep grant is gone; used_reset_links (identity_0002) stays
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        c.execute("DELETE FROM identity.org_auth_config; DELETE FROM identity.users; DELETE FROM identity.orgs")
    r = run_migrate(url, "downgrade", "identity_0004", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert [tuple(x) for x in c.execute(*grants)] == [(t, "SELECT") for t in ("org_auth_config", "orgs", "users")]
        assert c.execute(*policies).fetchone()[0] == 3
        assert c.execute("SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'identity' AND p.proname LIKE 'gauge\\_%%'").fetchone()[0] == 0
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
    with connect(cluster, name) as c:      # PGOPTIONS does not reach the migration session (env.py sets its own options), a role setting does
        c.execute("ALTER ROLE pipeshub_migrate SET search_path = identity, public")
    r = run_migrate(url, PG_MIGRATE_SURFACE_CHECK="skip")      # the surface lists the role setting; the asserts below check what the run left
    assert r.returncode == 0, r.stdout
    assert epochs(cluster, name) == BUILT_HEADS
    with connect(cluster, name) as c:      # the tables are found whatever the session's search_path is
        assert c.execute(*policies).fetchone()[0] == len(swept)
        assert [tuple(x) for x in c.execute(*grants)] == families
        assert c.execute("SELECT count(*) FROM information_schema.routine_privileges WHERE grantee = 'pipeshub_jobs' AND routine_schema = 'identity'").fetchone()[0] == 3
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []


def test_the_one_running_job_index_comes_and_goes_with_the_platform_job_functions(db):
    """A database that is already past kernel_0011 gets the index from platform_0002, and a downgrade of it takes the index away again."""
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    index = "SELECT to_regclass('platform.jobs_one_running_per_kind') IS NOT NULL"
    assert run_migrate(url).returncode == 0
    with connect(cluster, name) as c:
        assert c.execute(index).fetchone()[0] is True
    r = run_migrate(url, "downgrade", "platform_0001", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert c.execute(index).fetchone()[0] is False and c.execute("SELECT to_regclass('platform.jobs') IS NOT NULL").fetchone()[0] is True
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    assert epochs(cluster, name) == BUILT_HEADS
    with connect(cluster, name) as c:
        assert c.execute(index).fetchone()[0] is True


def test_the_runtime_tables_come_and_go_with_platform_0003_to_0005(db):
    """The key-value, queue, scheduler and cache tables are internal tables the service roles may use; a downgrade takes them and their registry rows away."""
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    tables = ("kv_entries", "queue_messages", "queue_groups", "queue_deliveries", "sched_jobs", "sched_repeats", "cache_entries")
    assert run_migrate(url).returncode == 0
    with connect(cluster, name) as c:
        for t in tables:
            assert c.execute("SELECT class FROM kernel.rls_registry WHERE rel = %s::regclass", (f"platform.{t}",)).fetchone()[0] == "internal"
            who = {  # who may use each table: the Node API everything; the Python services the key-value and queue tables; the config-only role just key-value
                "sched_jobs": {"pipeshub_node"}, "sched_repeats": {"pipeshub_node"}, "cache_entries": {"pipeshub_node"},
                "kv_entries": {"pipeshub_node", "pipeshub_connectors", "pipeshub_indexing", "pipeshub_query", "pipeshub_kv"},
            }.get(t, {"pipeshub_node", "pipeshub_connectors", "pipeshub_indexing", "pipeshub_query"})
            for role in ("pipeshub_node", "pipeshub_connectors", "pipeshub_indexing", "pipeshub_query", "pipeshub_kv", "pipeshub_jobs"):
                got = c.execute("SELECT has_table_privilege(%s, %s, 'SELECT') OR has_table_privilege(%s, %s, 'INSERT')",
                                (role, f"platform.{t}", role, f"platform.{t}")).fetchone()[0]
                assert got is (role in who), (t, role)
    r = run_migrate(url, "downgrade", "platform_0002", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert all(c.execute("SELECT to_regclass(%s)", (f"platform.{t}",)).fetchone()[0] is None for t in tables)
        assert c.execute("SELECT count(*) FROM kernel.rls_registry WHERE rel::oid NOT IN (SELECT oid FROM pg_class)").fetchone()[0] == 0
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    assert epochs(cluster, name) == BUILT_HEADS


def test_the_runtimes_read_the_profile_epoch_through_the_definer_reader(db):
    cluster, name = db
    assert run_migrate(cluster.url(name, MIGRATE)).returncode == 0
    for login, role in (("pipeshub_node_login", "pipeshub_node"), ("pipeshub_query_login", "pipeshub_query")):
        with connect(cluster, name, login) as c:
            c.autocommit = False
            c.execute("SELECT set_config('role', %s, true)", (role,))
            assert c.execute("SELECT kernel.profile_epoch()").fetchone()[0] == 1
            with pytest.raises(psycopg.errors.InsufficientPrivilege):                 # and still not the table
                c.execute("SELECT epoch FROM platform.deployment_profile")
            c.rollback()
    with connect(cluster, name, "pipeshub_jobs") as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute("SELECT kernel.profile_epoch()")                                    # reads are for the services
    with connect(cluster, name) as c:
        assert c.execute("SELECT provolatile, prosecdef, proconfig[1] FROM pg_proc WHERE oid = 'kernel.profile_epoch()'::regprocedure").fetchone() \
            == ("s", True, "search_path=pg_catalog, kernel, pg_temp")


def test_the_fence_is_a_barrier_not_a_check(db):
    """A writer holds the shared key to commit; the switch takes it exclusively and waits; later writers are refused (25006)."""
    cluster, name = db
    assert run_migrate(cluster.url(name, MIGRATE)).returncode == 0
    with connect(cluster, name, "pipeshub_node_login") as w, connect(cluster, name) as admin:
        w.autocommit = False
        w.execute("SELECT kernel.assert_profile_epoch(1)")                                # a writer in flight
        admin.autocommit = False
        got = admin.execute("SELECT pg_try_advisory_xact_lock(7341, 1)").fetchone()[0]
        assert got is False                                                               # the switch must wait for the writer
        admin.rollback()
        w.rollback()
        admin.execute("SELECT pg_advisory_xact_lock(7341, 1)")                            # the switch holds the key exclusively
        with connect(cluster, name, "pipeshub_node_login") as late:
            late.autocommit = False
            with pytest.raises(psycopg.errors.ReadOnlySqlTransaction, match="being switched"):
                late.execute("SELECT kernel.assert_profile_epoch(1)")
        admin.rollback()


def test_an_extra_location_extends_the_allowlist_with_its_own_file(db, tmp_path):
    cluster, name = db
    with cluster.admin() as admin:
        admin.execute("CREATE ROLE pipeshub_ext_reader NOLOGIN")
    d = tmp_path / "ext"
    d.mkdir()
    (d / "0001_grant.py").write_text(textwrap.dedent('''
        from db.lib.run_sql import run_sql
        revision = "ext_0001"
        down_revision = None
        branch_labels = ("ext",)
        depends_on = "kernel_0010"
        def upgrade():
            run_sql(__file__)
        def downgrade():
            pass
    '''))
    (d / "0001_grant.sql").write_text("GRANT USAGE ON SCHEMA kernel TO pipeshub_ext_reader;\n")
    ed = tmp_path / "edition.py"
    ed.write_text(f"EXTRA_MIGRATION_LOCATIONS = {[str(d)]!r}\n")
    env = {"PIPESHUB_EDITION_FILE": str(ed)}
    url = cluster.url(name, MIGRATE)
    r = run_migrate(url, **env)                                     # not listed: the snapshot refuses it
    assert r.returncode == 4 and "50 surface: unexpected" in r.stdout and "pipeshub_ext_reader" in r.stdout, r.stdout
    items = [line.split(", '", 1)[1].rstrip(")'") for line in r.stdout.splitlines() if "50 surface: unexpected" in line]
    assert len(items) == 2                                          # the role and the grant, nothing else
    (d / "allowlist.yaml").write_text("surface:\n" + "".join(f'  - "{i}"\n' for i in items))
    r = run_migrate(url, **env)                                     # listed: accepted
    assert r.returncode == 0, r.stdout
    (d / "allowlist.yaml").write_text("surface:\n" + f'  - "{items[0]}"\n')      # only half listed: still refused
    assert run_migrate(url, **env).returncode == 4


def _grant_revision(tmp_path):
    """An extra module whose only effect is a grant the surface snapshot does not list: a surface violation."""
    d = tmp_path / "ext"
    d.mkdir()
    (d / "0001_grant.py").write_text(textwrap.dedent('''
        from db.lib.run_sql import run_sql
        revision = "ext_0001"
        down_revision = None
        branch_labels = ("ext",)
        depends_on = "kernel_0010"
        def upgrade():
            run_sql(__file__)
        def downgrade():
            pass
    '''))
    (d / "0001_grant.sql").write_text("GRANT USAGE ON SCHEMA kernel TO pipeshub_ext_reader;\n")
    ed = tmp_path / "edition.py"
    # beside the running edition's own modules, so the only change the run sees is this one
    ed.write_text(f"EXTRA_MIGRATION_LOCATIONS = {[*locations.extra_locations(), str(d)]!r}\n")
    return {"PIPESHUB_EDITION_FILE": str(ed)}


def test_a_refused_upgrade_leaves_the_revisions_and_epochs_as_they_were(db, tmp_path):
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    assert run_migrate(url).returncode == 0
    before = _applied(cluster, name)
    assert before[0] and before[1] == BUILT_HEADS
    with cluster.admin() as admin:
        admin.execute("CREATE ROLE pipeshub_ext_reader NOLOGIN")
    r = run_migrate(url, **_grant_revision(tmp_path))
    assert r.returncode == 4 and "50 surface: unexpected" in r.stdout, r.stdout
    assert _applied(cluster, name) == before                                         # no ext_0001, no ext epoch
    with connect(cluster, name) as c:
        assert c.execute("SELECT has_schema_privilege('pipeshub_ext_reader', 'kernel', 'USAGE')").fetchone()[0] is False


def test_extended_statistics_are_part_of_the_surface(db):
    """A CREATE STATISTICS object is a line of the security surface, like an index: one that no snapshot lists fails the check."""
    from psycopg import sql

    from db import surface
    cluster, name = db
    assert run_migrate(cluster.url(name, MIGRATE)).returncode == 0
    with connect(cluster, name) as c:
        assert surface.violations(c) == []
        c.execute("CREATE STATISTICS kernel.probe_stats (ndistinct) ON branch, epoch FROM kernel.schema_epoch")
        found = surface.violations(c)
        assert [k for k, _ in found] == ["50 surface: unexpected"] and re.fullmatch(
            r"statistics kernel\.probe_stats on kernel\.schema_epoch owner=\S+ def=[0-9a-f]{32}", found[0][1]), found
        c.execute("DROP STATISTICS kernel.probe_stats")
        assert surface.violations(c) == []
        # CREATE STATISTICS does not recurse onto partitions: one on a leaf is its own object, which the planner reads after pruning, so a leaf
        # folded into its root (its indexes and policies are the root's) still lists its statistics
        leaf = c.execute("SELECT f.oid::regclass::text FROM (" + surface._FOLD_SELECT + ") f ORDER BY 1 LIMIT 1").fetchone()[0]
        a, b = (r[0] for r in c.execute("SELECT quote_ident(attname) FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 "
                                        "AND NOT attisdropped ORDER BY attnum LIMIT 2", (leaf,)))
        c.execute(sql.SQL("CREATE STATISTICS kernel.leaf_stats (ndistinct) ON {}, {} FROM {}").format(
            sql.SQL(a), sql.SQL(b), sql.SQL(leaf)))
        found = surface.violations(c)
        assert [k for k, _ in found] == ["50 surface: unexpected"] and found[0][1].startswith(f"statistics kernel.leaf_stats on {leaf} "), found
        c.execute("DROP STATISTICS kernel.leaf_stats")
        assert surface.violations(c) == []


def test_a_first_run_on_an_empty_database_commits_revision_by_revision(db, tmp_path):
    """Every revision in one transaction holds ~6,600 locks, more than the table a default server sizes: an empty database
    (nothing to protect) is built revision by revision and checked at the end, as before."""
    cluster, name = db
    with cluster.admin() as admin:
        admin.execute("CREATE ROLE pipeshub_ext_reader NOLOGIN")
    r = run_migrate(cluster.url(name, MIGRATE), **_grant_revision(tmp_path))
    assert r.returncode == 4 and "50 surface: unexpected" in r.stdout, r.stdout
    revisions, heads = _applied(cluster, name)
    assert "ext_0001" in revisions and heads["ext"] == (1, 0)


def test_skipping_the_surface_check_is_loud_and_remembered(db):
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    assert run_migrate(url).returncode == 0
    with connect(cluster, name) as c:
        c.execute("ALTER ROLE pipeshub_node_login CONNECTION LIMIT 5")                 # a surface-only change
    assert run_migrate(url).returncode == 4
    r = run_migrate(url, PG_MIGRATE_SURFACE_CHECK="skip")
    assert r.returncode == 0 and "WARNING *** the security surface check was SKIPPED" in r.stdout, r.stdout
    with connect(cluster, name) as c:
        c.execute("ALTER ROLE pipeshub_node_login CONNECTION LIMIT -1")
        assert c.execute("SELECT count(*) FROM kernel.surface_skips").fetchone()[0] == 1
    r = run_migrate(url)                                                               # the next run reports it
    assert r.returncode == 0 and "skipped 1 time(s)" in r.stdout, r.stdout


def run_doctor(url: str, **env) -> subprocess.CompletedProcess:
    e = {**os.environ, "PYTHONPATH": str(BACKEND), "PG_MIGRATE_URL": url, **env}
    return subprocess.run([sys.executable, "-m", "db.doctor"], env=e, capture_output=True, text=True, timeout=120)


def test_the_doctor_reports_each_layer_and_changes_nothing(db):
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    assert run_doctor("").returncode == 2
    assert run_doctor(f"postgresql+psycopg://{MIGRATE}@127.0.0.1:1/{name}").returncode == 2
    r = run_doctor(url)                                                                # nothing migrated yet
    assert r.returncode == 4 and "PROBLEM schema kernel epoch 0 < required" in r.stdout, r.stdout
    assert run_migrate(url).returncode == 0
    r = run_doctor(url)
    assert r.returncode == 0 and "doctor: healthy" in r.stdout, r.stdout
    # what the services' start-up check sees of the server, reported (a local cluster: no TLS; io_method from PostgreSQL 18)
    with connect(cluster, name) as c:                                                  # the server's own: worker, io_uring or sync
        io_method = c.execute("SELECT current_setting('io_method', true)").fetchone()[0]
    assert f"doctor: server TLS off, io_method {io_method or 'n/a'}" in r.stdout, r.stdout
    with connect(cluster, name) as c:                                                  # migrations pending for this build
        c.execute("UPDATE kernel.schema_epoch SET epoch = epoch - 1 WHERE branch = 'platform'")
    r = run_doctor(url)
    assert r.returncode == 4 and "PROBLEM schema platform epoch" in r.stdout, r.stdout
    with connect(cluster, name) as c:
        c.execute("UPDATE kernel.schema_epoch SET epoch = epoch + 1 WHERE branch = 'platform'")
        c.execute("ALTER ROLE pipeshub_node_login CONNECTION LIMIT 5")                 # a surface-only change
    r = run_doctor(url, PG_MIGRATE_SURFACE_CHECK="skip")                               # the doctor never skips the surface
    assert r.returncode == 4 and "50 surface" in r.stdout, r.stdout
    with connect(cluster, name) as c:
        c.execute("ALTER ROLE pipeshub_node_login CONNECTION LIMIT -1")
        assert c.execute("SELECT count(*) FROM kernel.surface_skips").fetchone()[0] == 0
        c.execute("SET ROLE pipeshub_owner")                                           # a table with org_id nobody registered
        c.execute("CREATE SCHEMA loose; CREATE TABLE loose.t (org_id text NOT NULL, x int)")
    r = run_doctor(url)
    assert r.returncode == 4 and "01 unregistered" in r.stdout, r.stdout
    with connect(cluster, name) as c:
        assert c.execute("SELECT to_regclass('loose.t') IS NOT NULL").fetchone()[0]    # reported, not repaired
        c.execute("DROP SCHEMA loose CASCADE")
        # every epoch current, but the semantic check is gone: the catalog, vetted and surface layers cannot run, which is not healthy
        c.execute("ALTER VIEW kernel.rls_violations RENAME TO rls_violations_away")
    r = run_doctor(url)
    assert r.returncode == 4 and "kernel.rls_violations is missing" in r.stdout and "healthy" not in r.stdout, r.stdout


# ---- a build older than the database (helm rollback of a deployment whose migrate Job is created again) ----------------------------

def _as_newer_build(cluster, name, revision=None, min_code=None):
    """Emulate a database migrated by a newer build: one head carries a revision id this tree does not have."""
    revision = revision or next(r for r in REVISION_HEADS if r.startswith("platform_0"))  # the platform head (not platform_data)
    with cluster.admin(name) as c:
        c.execute("UPDATE kernel.alembic_version SET version_num = 'platform_0099' WHERE version_num = %s", (revision,))
        if min_code is not None:
            c.execute("UPDATE kernel.schema_epoch SET min_code_epoch = %s WHERE branch = 'platform'", (min_code,))


def test_an_older_build_finds_nothing_to_do_on_a_database_that_is_ahead_and_compatible(db):
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    assert run_migrate(url).returncode == 0
    _as_newer_build(cluster, name)
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    assert "database is ahead of this build" in r.stdout and "platform_0099" in r.stdout
    with cluster.admin(name) as c:                                           # nothing was touched
        assert c.execute("SELECT version_num FROM kernel.alembic_version WHERE version_num ~ '^platform_0'").fetchall() == [("platform_0099",)]


def test_an_older_build_tells_the_operator_to_roll_forward_when_the_newer_schema_needs_newer_code(db):
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    assert run_migrate(url).returncode == 0
    _as_newer_build(cluster, name, min_code=99)
    r = run_migrate(url)
    assert r.returncode == 2 and "roll forward" in r.stdout, r.stdout


def test_an_install_with_such_helpers_upgrades_to_the_pinned_writes_revision(db):
    """kernel_0015 -> kernel_0016 on a database that already holds admin-owned helpers with constructs the routine rules refuse in a vetted function's reach:
    the run must succeed (the migrate job exits 4 and rolls back on any catalog violation)."""
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    assert run_migrate(url, PG_MIGRATE_SURFACE_CHECK="skip").returncode == 0
    r = run_migrate(url, "downgrade", "kernel_0015", PG_MIGRATE_ALLOW_DOWNGRADE="1", PG_MIGRATE_SURFACE_CHECK="skip")
    assert r.returncode == 0, r.stdout + r.stderr
    with cluster.admin(name) as c:
        c.execute("CREATE FUNCTION public.h_set() RETURNS void LANGUAGE plpgsql AS 'BEGIN SET LOCAL statement_timeout = 5; END'")
        c.execute("CREATE FUNCTION public.h_analyze() RETURNS void LANGUAGE plpgsql AS 'BEGIN ANALYZE; END'")
        c.execute("CREATE FUNCTION public.h_temp() RETURNS void LANGUAGE plpgsql AS 'BEGIN CREATE TEMP TABLE h_t (a int); END'")
        c.execute("CREATE FUNCTION public.h_cfg() RETURNS text LANGUAGE sql AS $$ SELECT set_config('statement_timeout', '5', true) $$")
        c.execute("CREATE FUNCTION public.h_ret(a int) RETURNS int LANGUAGE sql RETURN a + 1")
    r = run_migrate(url, PG_MIGRATE_SURFACE_CHECK="skip")
    assert r.returncode == 0, r.stdout + r.stderr
    with cluster.admin(name) as c:
        assert c.execute("SELECT rule, object FROM kernel.rls_violations").fetchall() == []


# ---- key-value access by prefix (kernel_0018, platform_0006) ------------------------------------------------------------------------

def test_a_policy_on_an_internal_table_is_refused_unless_registered_and_kept_as_registered(db):
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    assert run_migrate(url).returncode == 0
    with connect(cluster, name) as c:                                       # a stray permissive policy would widen what a role reads
        c.execute("SET ROLE pipeshub_owner")
        c.execute("CREATE POLICY stray ON platform.queue_groups FOR SELECT TO pipeshub_query USING (true)")
    r = run_migrate(url, PG_MIGRATE_SURFACE_CHECK="skip")
    assert r.returncode == 4 and "04 unexpected policy stray" in r.stdout, r.stdout
    with connect(cluster, name) as c:
        c.execute("SET ROLE pipeshub_owner")
        with pytest.raises(psycopg.errors.RaiseException, match="not a registered internal table"):
            c.execute("SELECT kernel.register_internal_policy('kernel.schema_epoch', 'stray')")
        c.execute("SELECT kernel.register_internal_policy('platform.queue_groups', 'stray')")
    assert run_migrate(url, PG_MIGRATE_SURFACE_CHECK="skip").returncode == 0     # (the security surface still lists the policy)
    with connect(cluster, name) as c:                                       # edited after registration
        c.execute("SET ROLE pipeshub_owner")
        c.execute("ALTER POLICY stray ON platform.queue_groups TO pipeshub_query, pipeshub_kv")
    r = run_migrate(url, PG_MIGRATE_SURFACE_CHECK="skip")
    assert r.returncode == 4 and "141 internal policy differs from its registration: stray" in r.stdout, r.stdout
    with connect(cluster, name) as c:                                       # dropped after registration
        c.execute("SET ROLE pipeshub_owner")
        c.execute("DROP POLICY stray ON platform.queue_groups")
    r = run_migrate(url, PG_MIGRATE_SURFACE_CHECK="skip")
    assert r.returncode == 4 and "140 registered internal policy is missing: stray" in r.stdout, r.stdout


def test_pg_kv_access_sets_the_mode_and_unset_keeps_it(db):
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    r = run_migrate(url, PG_KV_ACCESS="on")
    assert r.returncode == 2 and "PG_KV_ACCESS must be shadow or enforce" in r.stdout, r.stdout

    def mode():
        with connect(cluster, name) as c:
            return c.execute("SELECT enforce FROM platform.kv_access").fetchone()[0]

    r = run_migrate(url)
    assert r.returncode == 0 and mode() is True and "shadow mode" not in r.stdout   # enforce by default (platform_0014)
    r = run_migrate(url, PG_KV_ACCESS="shadow")
    assert r.returncode == 0 and "key-value access by prefix: shadow" in r.stdout and mode() is False
    assert "WARNING key-value access by prefix is in shadow mode" in r.stdout, r.stdout
    r = run_migrate(url)
    assert r.returncode == 0 and mode() is False and "WARNING" in r.stdout        # unset keeps what the operator chose, and warns again
    assert run_migrate(url, PG_KV_ACCESS="enforce").returncode == 0 and mode() is True
    with connect(cluster, name, "pipeshub_query_login") as c:                     # no service role can switch it
        c.execute("SET ROLE pipeshub_query")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("UPDATE platform.kv_access SET enforce = false")


# (role, key, may read, may write): one key of each kind the services use, and the admin-only ones
KV_MATRIX = [
    *[("node", k, True, True) for k in ("/services/secretKeys", "/services/smtp", "/services/auth/google", "crawl:reconcile:c1",
                                         "/services/mcp/accessPolicy/o1", "/services/connectors/c1/config", "state:lock:x:leader")],
    # the key fence and its leases (platform_0024): every service that writes a secret reads the fence; only connectors creates it
    # (and node, which writes every key); each service writes only its own lease. The recover command's audit and quarantine records
    # are node's only, so recover runs with the Node API's login.
    *[("node", k, True, True) for k in ("/services/keyFence", "/services/keyFence/live/5f5342e2/query-h-1",
                                        "/recovery/audit/20261117T000000Z", "/recovery/quarantine/20261117T000000Z/services/secretKeys")],
    ("connectors", "/services/keyFence", True, True),
    ("connectors", "/services/metricsCollection", True, True),       # its one-time re-encryption of the legacy plaintext key
    ("query", "/services/metricsCollection", True, False),
    *[(role, "/services/keyFence", True, False) for role in ("query", "indexing", "kv")],
    *[(role, f"/services/keyFence/live/5f5342e2/{role}-h-1", True, True) for role in ("connectors", "query", "indexing")],
    *[(role, f"/services/keyFence/live/5f5342e2/{other}-h-1", True, False)
      for role, other in (("connectors", "query"), ("query", "connectors"), ("query", "indexing"))],
    *[("indexing", f"/services/keyFence/live/5f5342e2/{other}-h-1", False, False) for other in ("connectors", "query")],
    ("indexing", "/services/keyFence/live/5f5342e2/x/indexing-h-1", False, False),   # its own name, one segment too deep
    *[(role, k, True, False) for role in ("connectors", "query")
      for k in ("/recovery/audit/20261117T000000Z", "/recovery/quarantine/20261117T000000Z/services/secretKeys")],
    *[("indexing", k, False, False) for k in ("/recovery/audit/20261117T000000Z", "/recovery/quarantine/20261117T000000Z/services/secretKeys")],
    ("kv", "/services/keyFence/live/5f5342e2/x", False, False),
    ("kv", "/recovery/audit/20261117T000000Z", False, False), ("kv", "/recovery/quarantine/20261117T000000Z/services/secretKeys", False, False),
    ("indexing", "/services/keyFencex", False, False), ("indexing", "/recoveryx", False, False),
    ("connectors", "/services/secretKeys", True, False), ("connectors", "/services/endpoints", True, False),
    ("connectors", "/services/aiModels", True, False), ("connectors", "/services/redis", True, False),
    ("connectors", "/services/connectors/c1/config", True, True), ("connectors", "/services/oauth/jira", True, True),
    ("connectors", "/services/toolsets/i1/u1", True, True), ("connectors", "/services/toolset-instances", True, True),
    ("connectors", "/services/mcp/credentials/i1/u1", True, True), ("connectors", "/services/api-toolsets/credentials/i1/u1", True, True),
    ("connectors", "/services/softDeletePurge/state", True, True), ("connectors", "/services/deployment", True, True),
    ("connectors", "/migrations/node_relation_v1", True, True), ("connectors", "state:lock:x:leader", True, True),
    ("connectors", "/services/vectordb/embedding_epoch/records/current", True, True),      # the cleanup moves the epoch (platform_0010)
    ("connectors", "/services/vectordb/embedding_epoch/records/tokens/r1/issuing", True, True),
    ("connectors", "/services/vectordb/embedding_epoch/records/debt/o1/ab12", True, True),  # debt of unconfirmed batches sits under the epoch prefix
    ("indexing", "/services/vectordb/embedding_epoch/records/debt/o1/ab12", True, True),
    ("query", "/services/vectordb/embedding_epoch/records/debt/o1/ab12", True, True),
    ("connectors", "/services/vectordb/embedding_pin/records", True, False),               # pins are written by indexing and query
    ("connectors", "/services/vectordb/embedding_epochx", True, False), ("connectors", "/services/vectordb/collection_manifest", True, False),
    ("connectors", "/services/vectordb/precision_verdict", True, False),
    # the memory collection's own manifest entry, which the harness worker records on the connectors login (platform_0033): that key alone
    *[(r, "/services/vectordb/collection_manifest/memory", True, True) for r in ("connectors", "indexing", "query")],
    ("kv", "/services/vectordb/collection_manifest/memory", False, False),
    *[("connectors", f"/services/vectordb/collection_manifest/{other}", True, False)
      for other in ("records", "entities", "memoryx", "memory/x", "memory_records", "Memory", "")],
    ("indexing", "/services/vectordb/embedding_pin/records", True, True), ("query", "/services/vectordb/embedding_pin/records", True, True),
    ("connectors", "/services/agents/parked-turns/c1", True, False), ("connectors", "/services/smtp", False, False),
    ("connectors", "/services/slackBot", False, False), ("connectors", "/services/auth/google", False, False),
    ("connectors", "/services/mcp/accessPolicy/o1", False, False), ("connectors", "crawl:reconcile:c1", False, False),
    ("query", "/services/secretKeys", True, False), ("query", "/services/connectors/c1/config", True, False),
    ("query", "/services/oauth/jira", True, False), ("query", "/services/deployment", True, False),
    ("query", "/services/toolsets/i1/u1", True, True), ("query", "/services/oauths/toolsets/jira", True, True),
    ("query", "/services/mcp/credentials/i1/u1", True, True), ("query", "/services/agents/parked-turns/c1", True, True),
    ("query", "/services/aiModelApiModes", True, True), ("query", "/services/vectordb/collection_strategy", True, True),
    ("query", "/services/scopeFields/enabled", True, True), ("query", "state:counter:retry:fail:m1", True, True),
    ("query", "/migrations/node_relation_v1", True, False), ("query", "/services/smtp", False, False),
    ("query", "/services/toolset-instancesx", True, False),
    ("query", "/services/sandbox/alerts/org/o1/critical", True, True),                  # the sandbox alert cooldown claims (platform_0011)
    ("connectors", "/services/sandbox/alerts/org/o1/critical", True, False), ("indexing", "/services/sandbox/alerts/org/o1/critical", False, False),
    ("indexing", "/services/secretKeys", True, False), ("indexing", "/services/aiModels", True, False),
    ("indexing", "/services/platform/settings", True, False), ("indexing", "/migrations/kh_listing_state_v1", True, False),
    ("indexing", "/services/connectors/c1/metadataSchemas/latest", True, False),
    ("indexing", "/services/vectordb/collection_manifest", True, True),
    ("indexing", "/services/platform/artifactRollout/membership/h1", True, True),
    ("indexing", "/services/entityCleanup/pending/c1", True, True), ("indexing", "/migrations/class_units_backfill/1", True, True),
    ("indexing", "state:lease:record:r1:o1", True, True),
    *[("indexing", k, True, True) for k in ("/migrations/pdf_page_limit_audit", "/migrations/pdf_page_limit_audit_cursor",
                                            "/migrations/pdf_page_limit_audit_reruns")],      # the PDF page limit audit (platform_0013)
    ("kv", "/migrations/pdf_page_limit_audit", False, False), ("query", "/migrations/pdf_page_limit_audit", True, False),
    ("indexing", "/services/vectorStorage/autotune/rebuildClaim", True, True),         # the autotuner's rebuild claim (platform_0016)
    ("indexing", "/services/vectorStorage/autotune/rebuildClaimx", False, False), ("kv", "/services/vectorStorage/autotune/rebuildClaim", False, False),
    ("connectors", "/services/janitor/heartbeat/state", True, True),                     # the janitor's task states (platform_0017)
    ("query", "/services/janitor/heartbeat/state", True, False), ("indexing", "/services/janitor/heartbeat/state", False, False),
    ("connectors", "/services/janitorx", True, False),
    ("indexing", "/services/indexing/pointsRepair/o1", True, True),                       # points repair state (platform_0018)
    ("connectors", "/services/indexing/pointsRepair/o1", True, True), ("kv", "/services/indexing/pointsRepair/o1", False, False),
    ("indexing", "/services/janitor/orgPurge/requested/o1", True, False), ("indexing", "/services/janitor/orgPurge/results/o1", False, False),
    ("indexing", "/services/indexing/pointsRepairx", False, False),
    ("connectors", "/services/licence/affected", True, True),                            # the licensed-feature report (platform_0019)
    ("connectors", "/services/licence/permissionSync", True, False), ("connectors", "/services/licence/affectedx", True, False),
    ("query", "/services/licence/affected", True, False), ("indexing", "/services/licence/affected", False, False),
    ("connectors", "/services/licence/connectors", True, True),                          # the connector licence states (platform_0020)
    ("connectors", "/services/licence/connectorsx", True, False),
    ("query", "/services/licence/connectors", True, False), ("indexing", "/services/licence/connectors", False, False),
    *[("indexing", k, False, False) for k in ("/services/connectors/c1/config", "/services/connectors/c1/configx/metadataSchemas",
                                              "/services/oauth/jira", "/services/toolsets/i1/u1", "/services/mcp/credentials/i1/u1",
                                              "/services/api-toolsets/credentials/i1/u1", "/services/webSearch", "/services/smtp")],
    ("indexing", "/services/aiGateway/identityPolicy", True, False), ("indexing", "/services/redis", True, False),
    ("indexing", "/services/file_types/config", True, False), ("kv", "/services/file_types/config", False, False),
    *[("indexing", k, False, False) for k in ("/services/deployment", "/services/aiGateway/other", "/migrations/node_relation_v1",
                                              "/services/platform/other", "/services/someNewProvider")],
    ("kv", "/services/aiModels", True, False), ("kv", "/services/secretKeys", True, False),
    ("kv", "/services/aiGateway/identityPolicy", True, False), ("kv", "/services/metricsCollection", True, False),
    ("kv", "/migrations/etcd_to_redis", True, False),
    # the spend guard: the install secret is created if absent and read by indexing and by parsing and extraction (kv); the limits are indexing's
    ("indexing", "/services/indexing/spendGuard", True, False), ("indexing", "/services/indexing/spendGuard/hmacKey", True, True),
    ("kv", "/services/indexing/spendGuard/hmacKey", True, True), ("kv", "/services/indexing/spendGuard", False, False), ("kv", "/services/redis", True, False),
    ("kv", "/services/indexing/spendGuard/hmacKeyx", False, False), ("indexing", "/services/indexing/other", False, False),
    # the agent harness's vault, key ring and control-plane credentials: written by connectors and query (platform_0012), the
    # repository cache and stored revocation list by the harness worker on the connectors login; indexing and kv neither read nor write any harness key
    *[(r, k, True, True) for r in ("connectors", "query") for k in ("/services/agentHarness/credentials/o1/acct",
                                                                    "/services/agentHarness/credentialKeys",
                                                                    "/services/controlPlane/credentials/o1/i1/u1")],
    *[(r, k, True, r == "connectors") for r in ("connectors", "query") for k in ("/services/agentHarness/repositoryCache",
                                                                                "/services/harness/revokedReleaseKeys")],
    ("connectors", "/services/harness/revokedReleaseKeysx", True, False),
    *[(r, k, True, False) for r in ("connectors", "query") for k in ("/services/agentHarness/workerCredential",
                                                                     "/services/agentHarness/approvals", "/services/controlPlane/bindings/o1/b1",
                                                                     "/services/agentHarness/credentialKeysx")],
    *[(r, k, False, False) for r in ("indexing", "kv") for k in ("/services/agentHarness/credentials/o1/acct", "/services/agentHarness/credentialKeys",
                                                                 "/services/agentHarness/workerCredential", "/services/agentHarness/roleCredentials/scrape",
                                                                 "/services/agentHarness/components/egressProxy", "/services/agentHarness/approvals",
                                                                 "/services/controlPlane/credentials/o1/i1/u1", "/services/controlPlane/bindings/o1/b1")],
    # the record index (platform_0021): the catalog is written by connectors and read by query and indexing; the backfill
    # checkpoints are indexing's; kv touches neither
    ("connectors", "/services/recordIndex/catalog/o1/jira-1", True, True), ("query", "/services/recordIndex/catalog/o1/jira-1", True, False),
    ("indexing", "/services/recordIndex/catalog/o1/jira-1", True, False), ("indexing", "/services/recordIndex/backfill/o1/jira-1", True, True),
    ("connectors", "/services/recordIndex/backfill/o1/jira-1", True, True),           # the org purge deletes the checkpoints
    ("indexing", "/services/recordIndex/catalogx", False, False),
    ("connectors", "/services/recordIndex/catalog/o1/jira-1/00000", True, True), ("query", "/services/recordIndex/catalog/o1/jira-1/00000", True, False),
    *[("kv", k, False, False) for k in ("/services/recordIndex/catalog/o1/jira-1", "/services/recordIndex/backfill/o1/jira-1")],
    # the class admission's live numbers: indexing reads them; kv never does
    ("indexing", "/services/indexing/parseAdmission", True, False), ("kv", "/services/indexing/parseAdmission", False, False),
    ("indexing", "/services/indexing/parseAdmissionx", False, False),
    # the AI mode's probed endpoint capacities (platform_0022): query's health route writes them; every service that resolves an
    # org's AI mode reads them; only the exact key
    ("query", "/services/aiEndpointCaps", True, True), ("connectors", "/services/aiEndpointCaps", True, False),
    *[(r, "/services/aiEndpointCaps", True, False) for r in ("indexing", "kv")],
    *[(r, "/services/aiEndpointCapsx", False, False) for r in ("indexing", "kv")], ("query", "/services/aiEndpointCapsx", True, False),
    # a record delete's conversation redaction intent (platform_0023): indexing records one for a delete it gave up on, connectors'
    # janitor settles it; indexing reaches no other janitor key, kv none
    *[(r, "/services/janitor/conversationRecordRedaction/pending/o1/c1/k1", True, True) for r in ("indexing", "connectors")],
    ("query", "/services/janitor/conversationRecordRedaction/pending/o1/c1/k1", True, False),
    ("kv", "/services/janitor/conversationRecordRedaction/pending/o1/c1/k1", False, False),
    ("indexing", "/services/janitor/conversationRecordRedaction/state", False, False),
    # a chat upload's marker (platform_0031): query writes it, connectors' janitor settles it; query writes no other janitor key
    *[(r, "/services/janitor/chatCancelledUploads/uploads/o1/m1", True, True) for r in ("query", "connectors")],
    *[(r, "/services/janitor/chatCancelledUploads/uploads/o1/m1", False, False) for r in ("indexing", "kv")],
    *[("query", k, True, False) for k in ("/services/janitor/chatCancelledUploads/state", "/services/janitor/chatCancelledUploads/uploads",
                                          "/services/janitor/chatCancelledUploads/uploadsx/o1/m1",
                                          "/services/janitor/orgPurge/requested/o1", "/services/janitor/orgPurge/results/o1")],
    # the memory index's projection watermarks (platform_0024): the projector (hosted by indexing) reads and writes them, the org purge
    # (connectors) deletes an erased org's; an embedding model change (query) resets an org's (platform_0032); kv never; only that directory
    *[(r, "/services/memory_index/watermark/o1/memory/person/u1", True, True) for r in ("indexing", "connectors", "query")],
    ("query", "/services/memory_index/watermarkx", True, False), ("query", "/services/memory_index/other", True, False),
    ("kv", "/services/memory_index/watermark/o1/memory/person/u1", False, False),
    ("indexing", "/services/memory_index/watermarkx", False, False), ("indexing", "/services/memory_index/other", False, False),
    # the attribute catalog's generations and pointers (platform_0027): written by connectors, read by query too (and by indexing, below); kv never
    ("connectors", "/services/attributeCatalog/v2/o1/jira-1/pointer", True, True), ("query", "/services/attributeCatalog/v2/o1/jira-1/pointer", True, False),
    ("kv", "/services/attributeCatalog/v2/o1/jira-1/pointer", False, False),
    ("connectors", "/services/attributeCatalogx", True, False),
    # each connector's attribute coverage (platform_0029): written by connectors, read by query too (indexing, below); kv never
    ("connectors", "/services/attributeCoverage/v1/o1/c1", True, True), ("query", "/services/attributeCoverage/v1/o1/c1", True, False),
    ("kv", "/services/attributeCoverage/v1/o1/c1", False, False),
    ("connectors", "/services/attributeCoveragex", True, False),
    # the record index projector in indexing (platform_0030): it reads the catalog, reads and writes the coverage and its own state; connectors'
    # org purge deletes that state; kv touches none of it
    ("indexing", "/services/attributeCatalog/v2/o1/jira-1/pointer", True, False), ("indexing", "/services/attributeCoverage/v1/o1/c1", True, True),
    # the record index backfill loads the catalog as indexing through GenerationalCatalogStore: the v2 pages, the v1 pages of a
    # scope not yet saved and the v1 seal it lists; connectors deletes the v1 pages and writes the seal; neither name's near miss
    ("indexing", "/services/attributeCatalog/v2/o1/jira-1/g/1798159484999-30fb0c01/00000", True, False),
    ("indexing", "/services/recordIndex/catalog/o1/jira-1/v2", True, False), ("connectors", "/services/recordIndex/catalog/o1/jira-1/v2", True, True),
    ("indexing", "/services/attributeCatalogx", False, False),
    *[(r, "/services/recordIndex/projector/o1/projEpoch", True, True) for r in ("indexing", "connectors")],
    ("query", "/services/recordIndex/projector/o1/projEpoch", True, False), ("kv", "/services/recordIndex/projector/o1/projEpoch", False, False),
    ("indexing", "/services/recordIndex/projectorx", False, False),
    *[("kv", k, False, False) for k in ("/services/connectors/c1/config", "/services/oauth/jira", "/services/toolset-instances",
                                        "/services/mcp/credentials/i1/u1", "/services/webSearch", "/services/smtp", "crawl:reconcile:c1",
                                        "state:lock:x:leader", "/services/connectors/c1/metadataSchemas/latest",
                                        "/services/endpoints", "/services/platform/settings")],
]
UPSERT = ("INSERT INTO platform.kv_entries (key, value) VALUES (%s, 'w') "
          "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = now() RETURNING true")


@pytest.fixture
def kv_db(db):
    cluster, name = db
    assert run_migrate(cluster.url(name, MIGRATE)).returncode == 0
    with connect(cluster, name) as c:
        for k in sorted({k for _, k, _, _ in KV_MATRIX}):
            c.execute("INSERT INTO platform.kv_entries (key, value) VALUES (%s, 'secret-value')", (k,))
    return cluster, name


def _as(cluster, name, role):
    c = connect(cluster, name, f"pipeshub_{role}_login")
    c.autocommit = False
    c.execute("SELECT set_config('role', %s, false)", (f"pipeshub_{role}",))
    c.commit()                                                              # a session setting survives the rollbacks below
    return c


def _set_mode(cluster, name, enforce):
    with connect(cluster, name) as c:
        c.execute("UPDATE platform.kv_access SET enforce = %s", (enforce,))


def test_in_enforce_each_service_role_reads_and_writes_only_its_prefixes(kv_db):
    cluster, name = kv_db
    _set_mode(cluster, name, True)
    wrong = []
    for role, key, may_read, may_write in KV_MATRIX:
        with _as(cluster, name, role) as c:
            seen = c.execute("SELECT value FROM platform.kv_entries WHERE key = %s", (key,)).fetchone() is not None
            listed = key in {k for (k,) in c.execute("SELECT key FROM platform.kv_entries WHERE starts_with(key, %s)", (key[:3],))}
            try:
                c.execute(UPSERT, (key,))
                wrote = True
            except psycopg.errors.InsufficientPrivilege:
                wrote = False
            c.rollback()
            changed = c.execute("UPDATE platform.kv_entries SET value = 'u' WHERE key = %s RETURNING true", (key,)).fetchone() is not None
            removed = c.execute("DELETE FROM platform.kv_entries WHERE key = %s RETURNING true", (key,)).fetchone() is not None
            c.rollback()
            if (seen, listed, wrote, changed, removed) != (may_read, may_read, may_write, may_write, may_write):
                wrong.append((role, key, seen, listed, wrote, changed, removed))
    assert wrong == []


PREFIXED_PATH = ("CREATE OR REPLACE FUNCTION platform.kv_access_path(p_key text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE AS "
                 "$$ SELECT CASE WHEN pg_catalog.starts_with(p_key, 'ns1/') THEN pg_catalog.substr(p_key, 5) ELSE p_key END $$")


def _prefixed_access(cluster, name):
    """(role, key, read, wrote) for every row of KV_MATRIX, the key stored under the prefix ns1/."""
    out = []
    for role, key, _, _ in KV_MATRIX:
        with _as(cluster, name, role) as c:
            seen = c.execute("SELECT value FROM platform.kv_entries WHERE key = %s", ("ns1/" + key,)).fetchone() is not None
            try:
                c.execute(UPSERT, ("ns1/" + key,))
                wrote = True
            except psycopg.errors.InsufficientPrivilege:
                wrote = False
            c.rollback()
            out.append((role, key, seen, wrote))
    return out


def test_in_enforce_the_matrix_checks_the_path_kv_access_path_gives(kv_db):
    """By default the path is the key, so a key under a prefix is judged as that whole key (the allow-list roles see none of
    them). A replaced body (as an extra migration location may install) makes the matrix check the path after the prefix: each role then
    reads and writes the prefixed keys exactly as it does the plain ones, and the policies and the catalog stay as registered."""
    cluster, name = kv_db
    _set_mode(cluster, name, True)
    with connect(cluster, name) as c:
        for k in sorted({k for _, k, _, _ in KV_MATRIX}):
            c.execute("INSERT INTO platform.kv_entries (key, value) VALUES (%s, 'secret-value')", ("ns1/" + k,))
    expected = {(role, key): (may_read, may_write) for role, key, may_read, may_write in KV_MATRIX}
    default = _prefixed_access(cluster, name)
    # the allow-list roles see no prefixed key, and the deny-list ones read admin-only keys under it: the prefix changes the answer
    assert all((seen, wrote) == (False, False) for role, _k, seen, wrote in default if role in ("indexing", "kv"))
    assert [x for x in default if (x[2], x[3]) != expected[(x[0], x[1])]] != []
    with connect(cluster, name) as c, c.transaction():
        c.execute("SET LOCAL ROLE pipeshub_owner")
        c.execute(PREFIXED_PATH)
    assert [x for x in _prefixed_access(cluster, name) if (x[2], x[3]) != expected[(x[0], x[1])]] == []
    with connect(cluster, name) as c:
        assert [r for r in c.execute("SELECT rule, object FROM kernel.rls_violations") if "kv_" in r[0] or "kv_entries" in r[1]] == []


def test_platform_0015_downgrades_to_the_policies_on_the_key_and_upgrades_again(kv_db):
    cluster, name = kv_db
    url = cluster.url(name, MIGRATE)
    assert run_migrate(url, "downgrade", "platform_0014", PG_MIGRATE_ALLOW_DOWNGRADE="1").returncode == 0
    with connect(cluster, name) as c:
        assert c.execute("SELECT to_regprocedure('platform.kv_access_path(text)')").fetchone()[0] is None
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
    assert run_migrate(url).returncode == 0


def test_in_enforce_a_new_key_outside_the_prefixes_is_refused_and_a_dead_row_is_purged_only_where_the_writer_can_read(kv_db):
    cluster, name = kv_db
    _set_mode(cluster, name, True)
    with _as(cluster, name, "query") as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"):
            c.execute("INSERT INTO platform.kv_entries (key, value) VALUES ('/services/secretKeys2', 'x')")
    with _as(cluster, name, "indexing") as c:                                   # an upsert onto a key it may only read
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(UPSERT, ("/services/secretKeys",))
    with connect(cluster, name) as c:
        c.execute("UPDATE platform.kv_entries SET expires_at = now() - interval '1 second' WHERE key IN "
                  "('/services/agents/parked-turns/c1', '/services/smtp')")
    with _as(cluster, name, "connectors") as c:          # the stores' purge: a dead row it can read is removed, one it cannot read is not
        c.execute("DELETE FROM platform.kv_entries WHERE key IN (SELECT key FROM platform.kv_entries WHERE expires_at <= now() LIMIT 1000)")
        c.commit()
    with connect(cluster, name) as c:
        left = {k for (k,) in c.execute("SELECT key FROM platform.kv_entries WHERE expires_at IS NOT NULL")}
    assert left == {"/services/smtp"}
    with _as(cluster, name, "node") as c:                # the node role reads every key, so its purge takes the rest
        c.execute("DELETE FROM platform.kv_entries WHERE key IN (SELECT key FROM platform.kv_entries WHERE expires_at <= now() LIMIT 1000)")
        c.commit()
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*) FROM platform.kv_entries WHERE expires_at IS NOT NULL").fetchone()[0] == 0


def test_in_shadow_every_access_is_admitted_and_one_outside_the_prefixes_is_logged_without_its_value(kv_db):
    cluster, name = kv_db
    _set_mode(cluster, name, False)
    for role, key, may_read, may_write in KV_MATRIX:
        notes = []
        with _as(cluster, name, role) as c:
            c.add_notice_handler(lambda d, notes=notes: notes.append(d.message_primary))
            c.execute("SET client_min_messages = log")                             # the server log line, shown to this session too
            assert c.execute("SELECT value FROM platform.kv_entries WHERE key = %s", (key,)).fetchone() is not None
            c.execute(UPSERT, (key,))
            c.rollback()
        outside = [n for n in notes if "outside the role's prefixes (shadow)" in n]
        assert bool(outside) is not (may_read and may_write), (role, key, notes)
        assert all(f"role pipeshub_{role}" in n and "secret-value" not in n and n.count("/") <= 3 for n in outside), outside


def _python_constant(rel_path, name):
    import ast
    tree = ast.parse((BACKEND / "python" / rel_path).read_text(encoding="utf-8"))
    return next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign) and any(getattr(t, "id", None) == name for t in n.targets))


@pytest.mark.parametrize("plan", ["", "SET enable_indexscan = off; SET enable_bitmapscan = off",
                                  "SET enable_hashjoin = off; SET enable_mergejoin = off", "SET enable_seqscan = off"])
def test_in_shadow_the_expired_row_purge_logs_no_live_row_it_does_not_delete(kv_db, plan):
    """The services' purge (postgres_store._PURGE) removes expired rows only: in shadow it must not report the live rows it passes over
    as accesses outside the role's prefixes, whatever plan runs it, or every purge (once a minute per process) floods the log."""
    cluster, name = kv_db
    _set_mode(cluster, name, False)
    purge = _python_constant("app/config/providers/postgres_store.py", "_PURGE")
    with connect(cluster, name) as c:
        c.execute("UPDATE platform.kv_entries SET expires_at = now() - interval '1 second' WHERE key = '/services/agents/parked-turns/c1'")
    for role in ("connectors", "query", "indexing", "kv"):
        notes = []
        with _as(cluster, name, role) as c:
            c.add_notice_handler(lambda d, notes=notes: notes.append(d.message_primary))
            c.execute("SET client_min_messages = log")
            for s in filter(None, plan.split("; ")):
                c.execute(s)
            c.execute(purge)
            logged = [n for n in notes if "outside the role's prefixes" in n]
            gone = c.execute("SELECT count(*) FROM platform.kv_entries WHERE key = '/services/agents/parked-turns/c1'").fetchone()[0] == 0
            live = c.execute("SELECT count(*) FROM platform.kv_entries").fetchone()[0]
            c.rollback()
        assert logged == [], (role, plan, logged)
        assert gone and live == len({k for _, k, _, _ in KV_MATRIX}) - 1, (role, live)    # the dead row is removed, every live one kept


def test_in_enforce_connectors_writes_the_epoch_keys_of_a_cleanup_and_no_pin_or_other_vector_key(kv_db):
    """The search-index cleanup (connectors) begins a reset: a pointer set, then the issuing and live keys of the new token created."""
    cluster, name = kv_db
    _set_mode(cluster, name, True)
    base = "/services/vectordb/embedding_epoch/records"
    with _as(cluster, name, "connectors") as c:
        c.execute(UPSERT, (f"{base}/current",))
        for state in ("issuing", "live"):
            c.execute("INSERT INTO platform.kv_entries (key, value) VALUES (%s, 'w') ON CONFLICT DO NOTHING RETURNING true",
                      (f"{base}/tokens/r2/{state}",))
        c.commit()
        # The refusal itself is the proof: other roles write these keys elsewhere in this database, so their
        # presence afterwards says nothing about this role.
        for key in ("/services/vectordb/embedding_pin/records", "/services/vectordb/embedding_pin/records/o1",
                    "/services/vectordb/collection_manifest", "/services/vectordb/collection_manifest/records",
                    "/services/vectordb/embedding_epochs/records"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute(UPSERT, (key,))
            c.rollback()
    wrote = (f"{base}/current", f"{base}/tokens/r2/issuing", f"{base}/tokens/r2/live")
    with connect(cluster, name) as c:   # the exact keys, not a count: the role matrix above writes under the same prefix
        present = {k for (k,) in c.execute("SELECT key FROM platform.kv_entries WHERE key = ANY(%s)", (list(wrote),))}
        assert present == set(wrote)


def test_platform_0010_downgrades_to_the_matrix_of_platform_0008_and_upgrades_again(kv_db):
    cluster, name = kv_db
    url = cluster.url(name, MIGRATE)
    assert run_migrate(url, "downgrade", "platform_0009", PG_MIGRATE_ALLOW_DOWNGRADE="1").returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "connectors") as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(UPSERT, ("/services/vectordb/embedding_epoch/records/current",))
    with _as(cluster, name, "indexing") as c:                                   # platform_0007's spend guard grants are kept
        assert c.execute("SELECT 1 FROM platform.kv_entries WHERE key = '/services/indexing/spendGuard/hmacKey'").fetchone() is not None
    _set_mode(cluster, name, False)
    assert run_migrate(url).returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "connectors") as c:
        c.execute(UPSERT, ("/services/vectordb/embedding_epoch/records/current",))
        c.rollback()


def test_platform_0011_downgrades_to_the_matrix_of_platform_0010_and_upgrades_again(kv_db):
    cluster, name = kv_db
    url = cluster.url(name, MIGRATE)
    key = "/services/sandbox/alerts/org/o1/critical"
    assert run_migrate(url, "downgrade", "platform_0010", PG_MIGRATE_ALLOW_DOWNGRADE="1").returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "query") as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(UPSERT, (key,))
    with _as(cluster, name, "connectors") as c:                                 # platform_0010's epoch keys are kept
        c.execute(UPSERT, ("/services/vectordb/embedding_epoch/records/current",))
        c.rollback()
    _set_mode(cluster, name, False)
    assert run_migrate(url).returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "query") as c:
        c.execute(UPSERT, (key,))
        c.rollback()


def test_platform_0012_downgrades_to_the_matrix_of_platform_0011_and_the_guard_of_platform_0006_and_upgrades_again(kv_db):
    cluster, name = kv_db
    url = cluster.url(name, MIGRATE)
    vault, guarded = "/services/agentHarness/credentials/o1/acct", "/services/agentHarness/workerCredential"
    assert run_migrate(url, "downgrade", "platform_0011", PG_MIGRATE_ALLOW_DOWNGRADE="1").returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "query") as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(UPSERT, (vault,))
    with _as(cluster, name, "query") as c:                                       # platform_0011's sandbox alert claims are kept
        c.execute(UPSERT, ("/services/sandbox/alerts/org/o1/critical",))
        c.rollback()
    with _as(cluster, name, "connectors") as c:                                  # platform_0010's epoch grant is kept
        c.execute(UPSERT, ("/services/vectordb/embedding_epoch/records/current",))
        c.rollback()
    with connect(cluster, name) as c:
        assert c.execute("SELECT platform.kv_admin_or_credential(%s)", (guarded,)).fetchone()[0] is False
    _set_mode(cluster, name, False)
    assert run_migrate(url).returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "query") as c:
        c.execute(UPSERT, (vault,))
        c.rollback()
    with connect(cluster, name) as c:
        assert c.execute("SELECT platform.kv_admin_or_credential(%s)", (guarded,)).fetchone()[0] is True


def test_platform_0014_turns_enforce_on_for_an_upgraded_install_unless_the_operator_keeps_shadow(kv_db):
    cluster, name = kv_db
    url = cluster.url(name, MIGRATE)

    def mode():
        with connect(cluster, name) as c:
            return c.execute("SELECT enforce FROM platform.kv_access").fetchone()[0]

    assert run_migrate(url, "downgrade", "platform_0013", PG_MIGRATE_ALLOW_DOWNGRADE="1").returncode == 0 and mode() is False
    assert run_migrate(url).returncode == 0 and mode() is True                     # an install upgraded with nothing set: enforce
    with _as(cluster, name, "query") as c:                                       # refused outside the prefixes, not only logged
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(UPSERT, ("/services/smtp",))
    assert run_migrate(url, "downgrade", "platform_0013", PG_MIGRATE_ALLOW_DOWNGRADE="1").returncode == 0
    r = run_migrate(url, PG_KV_ACCESS="shadow")                                  # the escape hatch is applied after the upgrade
    assert r.returncode == 0 and mode() is False and "WARNING key-value access by prefix is in shadow mode" in r.stdout, r.stdout


def test_platform_0021_downgrades_to_the_matrix_of_platform_0020_and_upgrades_again(kv_db):
    cluster, name = kv_db
    url = cluster.url(name, MIGRATE)
    page, checkpoint = "/services/recordIndex/catalog/o1/jira-1/00000", "/services/recordIndex/backfill/o1/jira-1"
    assert run_migrate(url, "downgrade", "platform_0020", PG_MIGRATE_ALLOW_DOWNGRADE="1").returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "connectors") as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(UPSERT, (page,))
    with _as(cluster, name, "indexing") as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(UPSERT, (checkpoint,))
    with _as(cluster, name, "indexing") as c:                                    # platform_0013's, 0016's and 0018's grants are kept
        c.execute(UPSERT, ("/migrations/pdf_page_limit_audit",))
        c.rollback()
        c.execute(UPSERT, ("/services/vectorStorage/autotune/rebuildClaim",))
        c.rollback()
        c.execute(UPSERT, ("/services/indexing/pointsRepair/o1",))
        c.rollback()
    with _as(cluster, name, "connectors") as c:                                  # platform_0017's, 0019's and 0020's
        c.execute(UPSERT, ("/services/janitor/heartbeat/state",))
        c.rollback()
        c.execute(UPSERT, ("/services/licence/affected",))
        c.rollback()
        c.execute(UPSERT, ("/services/licence/connectors",))
        c.rollback()
    _set_mode(cluster, name, False)
    assert run_migrate(url).returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "connectors") as c:
        c.execute(UPSERT, (page,))
        c.rollback()
    with _as(cluster, name, "indexing") as c:
        c.execute(UPSERT, (checkpoint,))
        c.rollback()


def test_platform_0022_downgrades_to_the_matrix_of_platform_0021_and_upgrades_again(kv_db):
    cluster, name = kv_db
    url = cluster.url(name, MIGRATE)
    caps = "/services/aiEndpointCaps"
    read = "SELECT value FROM platform.kv_entries WHERE key = %s"
    assert run_migrate(url, "downgrade", "platform_0021", PG_MIGRATE_ALLOW_DOWNGRADE="1").returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "query") as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(UPSERT, (caps,))
    for role in ("indexing", "kv"):
        with _as(cluster, name, role) as c:
            assert c.execute(read, (caps,)).fetchone() is None
    with _as(cluster, name, "connectors") as c:                                  # platform_0021's grants are kept
        c.execute(UPSERT, ("/services/recordIndex/catalog/o1/jira-1/00000",))
        c.rollback()
    _set_mode(cluster, name, False)
    assert run_migrate(url).returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "query") as c:
        c.execute(UPSERT, (caps,))
        c.rollback()
    for role in ("indexing", "kv"):
        with _as(cluster, name, role) as c:
            assert c.execute(read, (caps,)).fetchone() is not None


def test_platform_0023_downgrades_to_the_matrix_of_platform_0022_and_upgrades_again(kv_db):
    cluster, name = kv_db
    url = cluster.url(name, MIGRATE)
    intent = "/services/janitor/conversationRecordRedaction/pending/o1/c1/k2"
    assert run_migrate(url, "downgrade", "platform_0022", PG_MIGRATE_ALLOW_DOWNGRADE="1").returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "indexing") as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(UPSERT, (intent,))
    with _as(cluster, name, "query") as c:                                       # platform_0022's grants are kept
        c.execute(UPSERT, ("/services/aiEndpointCaps",))
        c.rollback()
    _set_mode(cluster, name, False)
    assert run_migrate(url).returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "indexing") as c:
        c.execute(UPSERT, (intent,))
        c.rollback()


def test_platform_0024_downgrades_to_the_matrix_of_platform_0023_and_upgrades_again(kv_db):
    cluster, name = kv_db
    url = cluster.url(name, MIGRATE)
    fence = "/services/keyFence"
    vault = "/services/agentHarness/credentials/o1/acct"
    metrics = "/services/metricsCollection"
    claim = "/services/vectorStorage/autotune/rebuildClaim"
    assert run_migrate(url, "downgrade", "platform_0023", PG_MIGRATE_ALLOW_DOWNGRADE="1").returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "query") as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(UPSERT, (fence,))
    with _as(cluster, name, "indexing") as c:                                   # platform_0023's redaction intents are kept
        c.execute(UPSERT, ("/services/janitor/conversationRecordRedaction/pending/o1/c1/k2",))
        c.rollback()
    with _as(cluster, name, "query") as c:                                      # platform_0022's endpoint capacities are kept
        c.execute(UPSERT, ("/services/aiEndpointCaps",))
        c.rollback()
    with _as(cluster, name, "connectors") as c:                                 # and platform_0021's record index catalog
        c.execute(UPSERT, ("/services/recordIndex/catalog/o1/jira-1/00000",))
        c.rollback()
    with _as(cluster, name, "query") as c:                                      # and platform_0020's matrix (the harness vault)
        c.execute(UPSERT, (vault,))
        c.rollback()
    with _as(cluster, name, "indexing") as c:                                   # and the autotuner's rebuild claim
        c.execute(UPSERT, (claim,))
        c.rollback()
    with _as(cluster, name, "indexing") as c:                                   # and points repair's state (platform_0018)
        c.execute(UPSERT, ("/services/indexing/pointsRepair/o1",))
        c.rollback()
    with _as(cluster, name, "connectors") as c:                                 # nor re-encrypts the legacy metrics settings
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(UPSERT, (metrics,))
    _set_mode(cluster, name, False)
    assert run_migrate(url).returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "connectors") as c:                                 # only connectors creates the fence
        c.execute(UPSERT, (fence,))
        c.rollback()
    with _as(cluster, name, "connectors") as c:                                 # and re-encrypts the legacy metrics settings
        c.execute(UPSERT, (metrics,))
        c.rollback()
    with _as(cluster, name, "query") as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(UPSERT, (fence,))


def test_platform_0026_downgrades_to_the_matrix_of_platform_0024_and_upgrades_again(kv_db):
    cluster, name = kv_db
    url = cluster.url(name, MIGRATE)
    mark = "/services/memory_index/watermark/o1/memory/person/u2"
    assert run_migrate(url, "downgrade", "platform_0025", PG_MIGRATE_ALLOW_DOWNGRADE="1").returncode == 0
    _set_mode(cluster, name, True)
    for role in ("indexing", "connectors", "query"):                            # query since platform_0032
        with _as(cluster, name, role) as c:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute(UPSERT, (mark,))
    with _as(cluster, name, "connectors") as c:                                 # platform_0024's key fence is kept
        c.execute(UPSERT, ("/services/keyFence",))
        c.rollback()
    with _as(cluster, name, "indexing") as c:                                   # and platform_0023's redaction intents
        c.execute(UPSERT, ("/services/janitor/conversationRecordRedaction/pending/o1/c1/k3",))
        c.rollback()
    _set_mode(cluster, name, False)
    assert run_migrate(url).returncode == 0
    _set_mode(cluster, name, True)
    for role in ("indexing", "connectors", "query"):
        with _as(cluster, name, role) as c:
            c.execute(UPSERT, (mark,))
            c.rollback()
    with _as(cluster, name, "connectors") as c:                                 # and the key fence still
        c.execute(UPSERT, ("/services/keyFence",))
        c.rollback()


def test_platform_0027_downgrades_to_the_matrix_of_platform_0026_and_upgrades_again(kv_db):
    cluster, name = kv_db
    url = cluster.url(name, MIGRATE)
    pointer = "/services/attributeCatalog/v2/o1/jira-1/pointer2"
    assert run_migrate(url, "downgrade", "platform_0026", PG_MIGRATE_ALLOW_DOWNGRADE="1").returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "connectors") as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(UPSERT, (pointer,))
    with _as(cluster, name, "connectors") as c:                                  # platform_0024's key fence is kept
        c.execute(UPSERT, ("/services/keyFence",))
        c.rollback()
    with _as(cluster, name, "indexing") as c:                                    # and platform_0026's memory watermarks
        c.execute(UPSERT, ("/services/memory_index/watermark/o1/memory/person/u3",))
        c.rollback()
    _set_mode(cluster, name, False)
    assert run_migrate(url).returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "connectors") as c:
        c.execute(UPSERT, (pointer,))
        c.rollback()


def test_platform_0029_downgrades_to_the_matrix_of_platform_0027_and_upgrades_again(kv_db):
    cluster, name = kv_db
    url = cluster.url(name, MIGRATE)
    coverage = "/services/attributeCoverage/v1/o1/c2"
    # platform_0028 does not touch platform.kv_may, so its matrix is platform_0027's
    assert run_migrate(url, "downgrade", "platform_0028", PG_MIGRATE_ALLOW_DOWNGRADE="1").returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "connectors") as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(UPSERT, (coverage,))
    with _as(cluster, name, "connectors") as c:                                  # platform_0027's grants are kept
        c.execute(UPSERT, ("/services/attributeCatalog/v2/o1/jira-1/pointer3",))
        c.rollback()
    with _as(cluster, name, "indexing") as c:                                    # and platform_0026's memory watermarks
        c.execute(UPSERT, ("/services/memory_index/watermark/o1/memory/person/u4",))
        c.rollback()
    _set_mode(cluster, name, False)
    assert run_migrate(url).returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "connectors") as c:
        c.execute(UPSERT, (coverage,))
        c.rollback()


def test_platform_0030_downgrades_to_the_matrix_of_platform_0029_and_upgrades_again(kv_db):
    cluster, name = kv_db
    url = cluster.url(name, MIGRATE)
    state = "/services/recordIndex/projector/o1/projEpoch2"
    assert run_migrate(url, "downgrade", "platform_0029", PG_MIGRATE_ALLOW_DOWNGRADE="1").returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "indexing") as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(UPSERT, (state,))
    with _as(cluster, name, "connectors") as c:                                  # platform_0029's grants are kept
        c.execute(UPSERT, ("/services/attributeCoverage/v1/o1/c3",))
        c.rollback()
    _set_mode(cluster, name, False)
    assert run_migrate(url).returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "indexing") as c:
        c.execute(UPSERT, (state,))
        c.rollback()


def test_platform_0031_downgrades_to_the_matrix_of_platform_0030_and_upgrades_again(kv_db):
    cluster, name = kv_db
    url = cluster.url(name, MIGRATE)
    marker = "/services/janitor/chatCancelledUploads/uploads/o1/m2"                # not seeded: the upload creates it
    kept = {"query": "/services/keyFence/live/5f5342e2/query-h-1",                  # platform_0024's leases
            "indexing": "/services/recordIndex/projector/o1/projEpoch2",             # platform_0030's projector state
            "connectors": "/services/attributeCoverage/v1/o1/c3"}                 # and platform_0029's coverage

    def keeps_the_earlier_grants():
        for role, key in kept.items():
            with _as(cluster, name, role) as c:
                c.execute(UPSERT, (key,))
                c.rollback()

    assert run_migrate(url, "downgrade", "platform_0030", PG_MIGRATE_ALLOW_DOWNGRADE="1").returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "query") as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(UPSERT, (marker,))
    keeps_the_earlier_grants()
    _set_mode(cluster, name, False)
    assert run_migrate(url).returncode == 0
    _set_mode(cluster, name, True)
    keeps_the_earlier_grants()
    with _as(cluster, name, "query") as c:                                      # an upload's own steps: create, compare-and-set, delete
        assert c.execute(UPSERT, (marker,)).fetchone() is not None
        assert c.execute("UPDATE platform.kv_entries SET value = 'w2' WHERE key = %s AND value = 'w' RETURNING true",
                         (marker,)).fetchone() is not None
        assert c.execute("DELETE FROM platform.kv_entries WHERE key = %s RETURNING true", (marker,)).fetchone() is not None
        c.rollback()


def test_platform_0032_downgrades_to_the_matrix_of_platform_0031_and_upgrades_again(kv_db):
    cluster, name = kv_db
    url = cluster.url(name, MIGRATE)
    generation = "/services/memory_index/watermark/o1/memory/generation"
    kept = {"query": "/services/janitor/chatCancelledUploads/uploads/o1/m2",        # platform_0031's upload marker
            "indexing": "/services/memory_index/watermark/o1/memory/person/u5",     # platform_0026's watermarks
            "connectors": "/services/attributeCoverage/v1/o1/c3"}                 # platform_0029's coverage

    def keeps_the_earlier_grants():
        for role, key in kept.items():
            with _as(cluster, name, role) as c:
                c.execute(UPSERT, (key,))
                c.rollback()

    assert run_migrate(url, "downgrade", "platform_0031", PG_MIGRATE_ALLOW_DOWNGRADE="1").returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "query") as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(UPSERT, (generation,))
    keeps_the_earlier_grants()
    _set_mode(cluster, name, False)
    assert run_migrate(url).returncode == 0
    _set_mode(cluster, name, True)
    keeps_the_earlier_grants()
    with _as(cluster, name, "query") as c:                                      # a reset's own steps: a new generation, and each mark deleted
        assert c.execute(UPSERT, (generation,)).fetchone() is not None
        assert c.execute("UPDATE platform.kv_entries SET value = 'w2' WHERE key = %s AND value = 'w' RETURNING true",
                         (generation,)).fetchone() is not None
        assert c.execute("DELETE FROM platform.kv_entries WHERE key = %s RETURNING true",
                         ("/services/memory_index/watermark/o1/memory/person/u1",)).fetchone() is not None
        c.rollback()


def test_platform_0033_downgrades_to_the_matrix_of_platform_0032_and_upgrades_again(kv_db):
    cluster, name = kv_db
    url = cluster.url(name, MIGRATE)
    entry = "/services/vectordb/collection_manifest/memory"
    kept = {"query": "/services/memory_index/watermark/o1/memory/generation",      # platform_0032's reset
            "connectors": "/services/vectordb/embedding_epoch/memory/current"}     # platform_0010's epochs

    def keeps_the_earlier_grants():
        for role, key in kept.items():
            with _as(cluster, name, role) as c:
                c.execute(UPSERT, (key,))
                c.rollback()

    assert run_migrate(url, "downgrade", "platform_0032", PG_MIGRATE_ALLOW_DOWNGRADE="1").returncode == 0
    _set_mode(cluster, name, True)
    with _as(cluster, name, "connectors") as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(UPSERT, (entry,))
    keeps_the_earlier_grants()
    _set_mode(cluster, name, False)
    assert run_migrate(url).returncode == 0
    _set_mode(cluster, name, True)
    keeps_the_earlier_grants()
    with _as(cluster, name, "connectors") as c:                                 # the entry's first write and its later change
        assert c.execute(UPSERT, (entry,)).fetchone() is not None
        assert c.execute("UPDATE platform.kv_entries SET value = 'w2' WHERE key = %s AND value = 'w' RETURNING true", (entry,)).fetchone() is not None
        c.rollback()


def test_a_service_role_cannot_create_anything_a_policy_function_could_resolve_to(kv_db):
    """kv_may has no search_path of its own (so it is inlined): its names must not be shadowable by a caller."""
    cluster, name = kv_db
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*) FROM pg_namespace n, (VALUES ('pipeshub_node'), ('pipeshub_connectors'), ('pipeshub_indexing'), "
                         "('pipeshub_query'), ('pipeshub_kv')) r(role) WHERE has_schema_privilege(r.role, n.oid, 'CREATE')").fetchone()[0] == 0


def test_platform_0006_downgrades_and_upgrades_again(kv_db):
    cluster, name = kv_db
    url = cluster.url(name, MIGRATE)
    assert run_migrate(url, "downgrade", "platform_0005", PG_MIGRATE_ALLOW_DOWNGRADE="1").returncode == 0
    with connect(cluster, name) as c:
        assert c.execute("SELECT relrowsecurity FROM pg_class WHERE oid = 'platform.kv_entries'::regclass").fetchone()[0] is False
        # the platform tables' policies are gone; another branch's own (migration.capture_heartbeat) stay with their tables
        assert c.execute("SELECT count(*) FROM kernel.internal_policies WHERE rel::text LIKE 'platform.%'").fetchone()[0] == 0
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
    assert run_migrate(url).returncode == 0


def test_pg_kv_access_is_applied_when_the_database_is_ahead_and_compatible(db):
    """An older build against a newer, compatible schema migrates nothing, but the requested key-value access mode still applies."""
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    assert run_migrate(url).returncode == 0
    _as_newer_build(cluster, name)
    with connect(cluster, name) as c:
        assert c.execute("SELECT enforce FROM platform.kv_access").fetchone()[0] is True
    r = run_migrate(url, PG_KV_ACCESS="shadow")
    assert r.returncode == 0 and "database is ahead of this build" in r.stdout and "shadow mode" in r.stdout, r.stdout
    with connect(cluster, name) as c:
        assert c.execute("SELECT enforce FROM platform.kv_access").fetchone()[0] is False
    assert run_migrate(url, PG_KV_ACCESS="enforce").returncode == 0
    with connect(cluster, name) as c:
        assert c.execute("SELECT enforce FROM platform.kv_access").fetchone()[0] is True


def test_moving_an_internal_policy_expression_between_using_and_with_check_is_detected(db):
    """The registration fingerprint keeps each field in its place: the same text moved from USING to WITH CHECK is a different policy."""
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    assert run_migrate(url).returncode == 0
    with connect(cluster, name) as c:
        c.execute("SET ROLE pipeshub_owner")
        c.execute("CREATE POLICY probe ON platform.queue_groups FOR ALL TO pipeshub_query USING (group_id = 'a')")
        c.execute("SELECT kernel.register_internal_policy('platform.queue_groups', 'probe')")
        c.execute("DROP POLICY probe ON platform.queue_groups")                         # the read restriction is gone ...
        c.execute("CREATE POLICY probe ON platform.queue_groups FOR ALL TO pipeshub_query WITH CHECK (group_id = 'a')")  # ... same text, on writes only
    r = run_migrate(url, PG_MIGRATE_SURFACE_CHECK="skip")
    assert r.returncode == 4 and "141 internal policy differs from its registration: probe" in r.stdout, r.stdout
