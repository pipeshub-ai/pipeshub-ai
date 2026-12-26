"""Integration fixtures: a throwaway PostgreSQL cluster per major version, started from local binaries.

``MIGRATE_TEST_PG_EXTERNAL=host:port`` uses an already running server instead (a CI service container): superuser
``postgres`` with trust authentication; the tests create and drop their own databases and ``pipeshub_*`` roles.
``MIGRATE_TEST_PG_BINS`` is a comma-separated list of PostgreSQL ``bin`` directories (default: the one on PATH).
Without binaries the integration tests skip. ``MIGRATE_TEST_PG_PORT_BASE`` (default 62000, above the kernel's ephemeral range) is where the free-port
search starts. Each test gets its own database; the cluster is stopped and deleted afterwards.

``MIGRATE_TEST_MANAGED_ADMIN=<role>`` is the managed-service profile: every database the fixtures make is owned by that role, a login
with CREATEROLE and CREATEDB and nothing else (no superuser, no BYPASSRLS, no REPLICATION, memberships of predefined pg_* roles only),
which creates the roles as a managed service's administrator does; the server's superuser then only installs the extensions, as the
service does. The migrations run as ever as ``pipeshub_migrate``. The superuser stays the tests' own tool for setup and assertions.
"""
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from db import bootstrap_roles

from .rls_fixture import FIXTURE_SQL, SEED_SQL, OrgDb, start_pgbouncer

BACKEND = Path(__file__).resolve().parents[2]
VETTED: list[str] = ["retrieval"]
EXTENSIONS = ["vector", "pg_trgm"]      # pgvector (the retrieval module) and the baseline pg_trgm; the administrator installs them
# a managed service installs btree_gin too, which the migrations would otherwise create (Cloud SQL and AlloyDB let only it create extensions)
MANAGED_EXTENSIONS = [*EXTENSIONS, "btree_gin"]
MANAGED_ADMIN = os.environ.get("MIGRATE_TEST_MANAGED_ADMIN", "")
MANAGED_PREDEFINED = ("pg_monitor", "pg_signal_backend")       # the predefined roles the managed profile's administrator holds
SURFACE_DIR = Path(__file__).parent
UPDATE_SURFACE = os.environ.get("UPDATE_SURFACE") == "1"


def _bins() -> list[str]:
    if os.environ.get("MIGRATE_TEST_PG_EXTERNAL"):
        return ["external"]
    raw = os.environ.get("MIGRATE_TEST_PG_BINS")
    if raw:
        return [b for b in raw.split(",") if b]
    found = shutil.which("initdb")
    return [str(Path(found).parent)] if found else []


def _free_port(start: int) -> int:
    for port in range(start, start + 200):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))          # bind, not connect: a port held by an outgoing connection is not free
            except OSError:
                continue
            return port
    raise RuntimeError("no free port")


class Cluster:
    def __init__(self, bin_dir: str, root: Path, port: int) -> None:
        self.bin, self.root, self.port = bin_dir, root, port
        with self.admin() as c:
            self.major = c.execute("SELECT current_setting('server_version_num')::int / 10000").fetchone()[0]

    def admin(self, db: str = "postgres") -> psycopg.Connection:
        return psycopg.connect(host="127.0.0.1", port=self.port, user="postgres", dbname=db, autocommit=True)

    def url(self, db: str, user: str) -> str:
        return f"postgresql+psycopg://{user}@127.0.0.1:{self.port}/{db}"


def managed_admin_problems(conn: psycopg.Connection, role: str) -> list[str]:
    """What makes ``role`` more than a managed service's administrator: an attribute no service gives, or a membership of a role
    other than MANAGED_PREDEFINED (a predefined role such as pg_execute_server_program or pg_write_server_files reaches the server's
    programs and files, which no managed service hands out). The ADMIN-only grant (no INHERIT, no SET) PostgreSQL 16+ gives a role's
    creator is not one: a bootstrap that stopped before its clean-up leaves those, and they let it act as none of its roles."""
    row = conn.execute("SELECT rolsuper, rolbypassrls, rolreplication, rolcanlogin, rolcreaterole, rolcreatedb FROM pg_roles WHERE rolname = %s",
                       (role,)).fetchone()
    if row is None:
        return [f"no role {role}"]
    out = [a for a, v in zip(("SUPERUSER", "BYPASSRLS", "REPLICATION"), row[:3]) if v]
    out += [f"no {a}" for a, v in zip(("LOGIN", "CREATEROLE", "CREATEDB"), row[3:]) if not v]
    out += [f"member of {r}" for (r,) in conn.execute(
        "SELECT g.rolname FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid JOIN pg_roles r ON r.oid = m.member "
        "WHERE r.rolname = %s AND g.rolname <> ALL(%s) AND NOT (m.admin_option AND NOT m.inherit_option AND NOT m.set_option)",
        (role, list(MANAGED_PREDEFINED)))]
    return out


def _managed_admin(cluster: "Cluster") -> None:
    """Create the managed profile's administrator if missing (as a managed service hands one out) and refuse to run with anything more."""
    with cluster.admin() as su:
        if su.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (MANAGED_ADMIN,)).fetchone() is None:
            su.execute(sql.SQL("CREATE ROLE {} LOGIN CREATEROLE CREATEDB NOSUPERUSER NOBYPASSRLS NOREPLICATION").format(
                sql.Identifier(MANAGED_ADMIN)))
            su.execute(sql.SQL("GRANT {} TO {}").format(sql.SQL(", ").join(map(sql.Identifier, MANAGED_PREDEFINED)),
                                                         sql.Identifier(MANAGED_ADMIN)))
        if problems := managed_admin_problems(su, MANAGED_ADMIN):
            pytest.fail(f"MIGRATE_TEST_MANAGED_ADMIN={MANAGED_ADMIN} is not a managed service's administrator: {problems}")


def fresh_database(cluster: "Cluster", name: str, vetted: list[str] | None = None) -> None:
    """Drop ``name`` and every pipeshub_ role, create the database, and (unless ``vetted`` is None) run the administrator's bootstrap with
    those vetted schemas and the extensions: as the superuser, or under the managed profile as its administrator."""
    with cluster.admin() as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        _drop_roles(admin)
        owner = sql.SQL(" OWNER {}").format(sql.Identifier(MANAGED_ADMIN)) if MANAGED_ADMIN else sql.SQL("")
        admin.execute(sql.SQL("CREATE DATABASE {}{}").format(sql.Identifier(name), owner))
    if vetted is not None:
        bootstrap_database(cluster, name, vetted)


def bootstrap_database(cluster: "Cluster", name: str, vetted: list[str]) -> None:
    if not MANAGED_ADMIN:
        with cluster.admin(name) as admin:
            bootstrap_roles.bootstrap(admin, vetted, extensions=EXTENSIONS)
        return
    with psycopg.connect(host="127.0.0.1", port=cluster.port, user=MANAGED_ADMIN, dbname=name, autocommit=True) as c:
        bootstrap_roles.bootstrap(c, vetted)
    with cluster.admin(name) as su:                       # the service's step: the extensions, in the layout's schema
        su.execute("CREATE SCHEMA IF NOT EXISTS ext AUTHORIZATION pipeshub_owner")
        for e in MANAGED_EXTENSIONS:
            su.execute(f"CREATE EXTENSION IF NOT EXISTS {e} WITH SCHEMA ext")


@pytest.fixture(scope="session", params=_bins() or [None], ids=lambda b: Path(b).parent.name if b and b != "external" else (b or "no-postgres"))
def cluster(request, tmp_path_factory):
    if request.param is None:
        pytest.skip("no PostgreSQL binaries (set MIGRATE_TEST_PG_BINS)")
    if request.param == "external":
        host, port = os.environ["MIGRATE_TEST_PG_EXTERNAL"].rsplit(":", 1)
        if host not in ("127.0.0.1", "localhost"):  # the fixtures drop databases and roles, and always connect to 127.0.0.1
            pytest.fail(f"MIGRATE_TEST_PG_EXTERNAL host {host!r} is not supported: the fixtures connect to 127.0.0.1")
        c = Cluster("", Path("."), int(port))
        if MANAGED_ADMIN:
            _managed_admin(c)
        yield c
        return
    root = tmp_path_factory.mktemp("pg")
    port = _free_port(int(os.environ.get("MIGRATE_TEST_PG_PORT_BASE", "62000")))
    b = request.param
    subprocess.run([f"{b}/initdb", "-D", str(root / "data"), "-U", "postgres", "--auth=trust", "-E", "UTF8"],
                   check=True, capture_output=True)
    # jit=off as CI's server (db-migrations.yml) and migrate.py's catalog check run it: the catalog views' estimates cross the
    # JIT thresholds, and compiling one such plan costs about 20 s of CPU per read of kernel.rls_violations
    subprocess.run([f"{b}/pg_ctl", "-D", str(root / "data"), "-w", "-l", str(root / "log"), "-o",
                    f"-p {port} -k {root} -c listen_addresses=127.0.0.1 -c jit=off -c max_prepared_transactions=8", "start"], check=True, capture_output=True)
    try:
        c = Cluster(b, root, port)
        if MANAGED_ADMIN:
            _managed_admin(c)
        yield c
    finally:
        subprocess.run([f"{b}/pg_ctl", "-D", str(root / "data"), "-m", "fast", "stop"], capture_output=True)
        shutil.rmtree(root, ignore_errors=True)


def _drop_roles(admin):
    for (r,) in admin.execute("SELECT rolname FROM pg_roles WHERE rolname LIKE 'pipeshub\\_%'").fetchall():
        admin.execute(f'DROP ROLE IF EXISTS "{r}"')


@pytest.fixture
def db(cluster, request):
    """A fresh database with the bootstrap roles in place; yields (cluster, name)."""
    name = f"t_{request.node.name.split('[')[0]}"[:50].lower()
    fresh_database(cluster, name, VETTED)
    yield cluster, name
    with cluster.admin() as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        _drop_roles(admin)


@pytest.fixture
def rdb(db):
    """A fresh database migrated to the heads; yields (cluster, name)."""
    cluster, name = db
    r = run_migrate(cluster.url(name, "pipeshub_migrate"))
    assert r.returncode == 0, r.stdout
    return cluster, name


@pytest.fixture
def bare_db(cluster, request):
    """A fresh database and no roles at all (the migration creates what it needs)."""
    name = f"t_{request.node.name.split('[')[0]}"[:50].lower()
    fresh_database(cluster, name)
    yield cluster, name
    with cluster.admin() as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        _drop_roles(admin)


# A full migration from an empty database runs every revision; on a loaded host that took over 120 s, and 563 s once at a load average near 45
MIGRATE_TIMEOUT_S = 900


def run_migrate(url: str, *args: str, timeout: int = MIGRATE_TIMEOUT_S, **env) -> subprocess.CompletedProcess:
    e = {**os.environ, "PYTHONPATH": str(BACKEND), "PG_MIGRATE_URL": url, "PG_MIGRATE_RETRY_BASE_S": "0.1", **env}
    return subprocess.run([sys.executable, "-m", "db.migrate", *args], env=e, capture_output=True, text=True, timeout=timeout)


def start_migrate(url: str, **env) -> subprocess.Popen:
    e = {**os.environ, "PYTHONPATH": str(BACKEND), "PG_MIGRATE_URL": url, **env}
    return subprocess.Popen([sys.executable, "-m", "db.migrate"], env=e, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)


@pytest.fixture(scope="module")
def org_db(cluster, tmp_path_factory):
    """Migrated to heads, fixture tables secured and seeded, PgBouncer (pool of 2) in front. One per cluster per module."""
    pgb = os.environ.get("MIGRATE_TEST_PGBOUNCER") or shutil.which("pgbouncer")
    if not pgb:
        pytest.skip("no pgbouncer (set MIGRATE_TEST_PGBOUNCER)")
    name = "t_rls"
    fresh_database(cluster, name, ["kt", *VETTED])                                        # the fixture schema has vetted functions
    r = run_migrate(cluster.url(name, "pipeshub_migrate"), PG_MIGRATE_SURFACE_FILES=str(SURFACE_DIR / "surface.kt-roles.txt"),
                    PG_MIGRATE_SURFACE_CHECK="skip" if UPDATE_SURFACE else "on")
    assert r.returncode == 0, r.stdout + r.stderr
    with cluster.admin(name) as admin:
        admin.execute(FIXTURE_SQL)
        admin.execute(SEED_SQL)
    proc = start_pgbouncer(pgb, cluster, name, tmp_path_factory.mktemp("pgb"), _free_port(cluster.port + 300))
    t = OrgDb(cluster, name, proc.port)
    yield t
    proc.kill()
    proc.wait(timeout=10)
    with cluster.admin() as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        _drop_roles(admin)
