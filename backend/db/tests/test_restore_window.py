"""A restore happens only in maintenance mode, for one org, and the migrator sets the sequences."""
import csv
import subprocess
import sys
import time
import uuid

import psycopg
import pytest
from psycopg import errors as pg

from db import restore_window

from .conftest import BACKEND
from .rls_fixture import ORG_A, ORG_B

NEW_ORG = "d" * 24
PASSWORD = "window-secret"


@pytest.fixture
def conns(org_db):
    admin = org_db.admin()
    migrate = psycopg.connect(host="127.0.0.1", port=org_db.cluster.port, user="pipeshub_migrate", dbname=org_db.name, autocommit=True)
    backup = psycopg.connect(host="127.0.0.1", port=org_db.cluster.port, user="pipeshub_backup", dbname=org_db.name, autocommit=True)
    yield org_db, admin, migrate, backup
    try:
        restore_window.close_window(admin, migrate, abandon=True)
        admin.execute("DELETE FROM kt.docs WHERE org_id = ANY(%s)", ([NEW_ORG],))
        admin.execute("DELETE FROM kt.events WHERE org_id = ANY(%s)", ([NEW_ORG],))
    finally:
        for c in (admin, migrate, backup):
            c.close()


def backup_body(admin, body: str) -> None:
    """What an extra migration location's run does: the owner replaces the body of the backup read rule."""
    admin.execute("SET ROLE pipeshub_owner")
    admin.execute(f"CREATE OR REPLACE FUNCTION kernel.backup_allows(p_org text) RETURNS boolean LANGUAGE sql STABLE AS $fn$ {body} $fn$")
    admin.execute("RESET ROLE")


def deny_global_reads(admin, deny: bool) -> None:
    """Deny (or give back) the backup login's reads of the global tables, then secure every global table again."""
    admin.execute("SET ROLE pipeshub_owner")
    admin.execute("UPDATE kernel.settings SET backup_reads_global = %s", (not deny,))
    admin.execute("SELECT kernel.apply_rls(rel, 'global', jobs_access, vetted_read, '5s', vetted_write) FROM kernel.rls_registry WHERE class = 'global'")
    admin.execute("RESET ROLE")


def wait_until_pooled(org_db):
    """PgBouncer remembers a failed server login for server_login_retry seconds."""
    for _ in range(50):
        try:
            return org_db.pooled(autocommit=True).execute("SELECT 1")
        except psycopg.Error:
            time.sleep(0.2)
    raise AssertionError("applications cannot connect after the window closed")


def as_restore(org_db):
    return psycopg.connect(host="127.0.0.1", port=org_db.cluster.port, user="pipeshub_restore", dbname=org_db.name, password=PASSWORD, autocommit=True)


def test_window_refuses_an_org_that_already_has_rows(conns):
    org_db, admin, migrate, backup = conns
    with pytest.raises(restore_window.Refused, match="already has rows"):
        restore_window.open_window(admin, migrate, backup, ORG_A, PASSWORD)
    assert migrate.execute("SELECT count(*) FROM kernel.restore_window").fetchone()[0] == 0
    assert admin.execute("SELECT rolcanlogin FROM pg_roles WHERE rolname = 'pipeshub_node_login'").fetchone()[0] is True   # logins restored
    assert admin.execute("SELECT rolcanlogin FROM pg_roles WHERE rolname = 'pipeshub_restore'").fetchone()[0] is False
    with pytest.raises(restore_window.Refused, match="not an org id"):
        restore_window.open_window(admin, migrate, backup, "org_x", PASSWORD)


def test_open_and_export_refuse_when_the_backup_login_may_not_read_the_org(conns, tmp_path):
    """The emptiness check and the export read as the backup login: where kernel.backup_allows does not admit the org (a body an
    extra migration location may plant), they would see nothing and pass or export nothing, so both refuse instead."""
    org_db, admin, migrate, backup = conns
    backup_body(admin, "SELECT false")
    # a direct application session: PgBouncer would hide a terminated server connection behind a new one
    app = psycopg.connect(host="127.0.0.1", port=org_db.cluster.port, user="pipeshub_node_login", dbname=org_db.name, autocommit=True)
    try:
        with pytest.raises(restore_window.Refused, match="backup login may not read"):
            restore_window.open_window(admin, migrate, backup, ORG_A, PASSWORD)
        assert app.execute("SELECT 1").fetchone() == (1,)                            # the refusal threw no session off
        assert migrate.execute("SELECT count(*) FROM kernel.restore_window").fetchone()[0] == 0
        assert admin.execute("SELECT rolcanlogin FROM pg_roles WHERE rolname = 'pipeshub_node_login'").fetchone()[0] is True
        with pytest.raises(restore_window.Refused, match="backup login may not read"):
            restore_window.export_org(migrate, backup, ORG_B, tmp_path)
        assert not list(tmp_path.iterdir())
    finally:
        app.close()
        backup_body(admin, "SELECT true")


@pytest.mark.parametrize("deny_after", [1, 2])
def test_open_reads_its_check_and_the_emptiness_in_one_snapshot(conns, monkeypatch, deny_after):
    """A replacement body may read a table. A denial committed after the check that comes before the emptiness reads would make a
    populated org look empty, so open checks again after the sessions are gone and reads that check and every emptiness probe in one
    snapshot: whichever check the denial follows, open refuses."""
    org_db, admin, migrate, backup = conns
    admin.execute("CREATE TABLE public.backup_read_denials (org text PRIMARY KEY)")
    admin.execute("GRANT SELECT ON public.backup_read_denials TO pipeshub_backup")
    backup_body(admin, "SELECT NOT EXISTS (SELECT 1 FROM public.backup_read_denials d WHERE d.org = p_org)")
    calls = []
    check = restore_window._backup_may_read

    def check_then_deny(conn, org):
        check(conn, org)
        calls.append(org)
        if len(calls) == deny_after:     # committed by another session, between this check and what follows it
            admin.execute("INSERT INTO public.backup_read_denials VALUES (%s)", (org,))

    monkeypatch.setattr(restore_window, "_backup_may_read", check_then_deny)
    try:
        with pytest.raises(restore_window.Refused, match="backup login may not read|already has rows"):
            restore_window.open_window(admin, migrate, backup, ORG_A, PASSWORD)
        assert migrate.execute("SELECT count(*) FROM kernel.restore_window").fetchone()[0] == 0
    finally:
        backup_body(admin, "SELECT true")
        admin.execute("DROP TABLE public.backup_read_denials")


def test_sequences_refuse_when_the_backup_login_may_not_read_the_window_org(conns):
    """The restored maxima of the org tables are read as the backup login. Where kernel.backup_allows no longer admits the
    window's org (a body that reads a table can change its answer after the load), those reads would see no rows and leave the
    sequences behind the restored ids, so `sequences` refuses and leaves the window unfinished: `close` still refuses."""
    org_db, admin, migrate, backup = conns
    restore_window.open_window(admin, migrate, backup, NEW_ORG, PASSWORD, hours=1)
    with as_restore(org_db) as r:
        r.execute("INSERT INTO kt.events (org_id, id, created_at) OVERRIDING SYSTEM VALUE VALUES (%s, 900, '2026-02-01')", (NEW_ORG,))
    backup_body(admin, f"SELECT p_org <> '{NEW_ORG}'")
    try:
        with pytest.raises(restore_window.Refused, match="backup login may not read"):
            restore_window.restore_sequences(migrate, backup)
        assert migrate.execute("SELECT sequences_restored FROM kernel.restore_window").fetchone()[0] is False
        with pytest.raises(restore_window.Refused, match="sequences"):
            restore_window.close_window(admin, migrate)
    finally:
        backup_body(admin, "SELECT true")


def test_sequences_never_lower_an_uncalled_sequence(conns):
    """An uncalled sequence hands out last_value next. Above the restored maximum it is left alone (it may cover rows the
    backup login cannot see); at the maximum it is set, so the next id is past it."""
    org_db, admin, migrate, backup = conns
    admin.execute("SET ROLE pipeshub_owner")
    admin.execute("CREATE TABLE kt.counters (id bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY)")
    admin.execute("SELECT kernel.apply_rls('kt.counters', 'global')")
    admin.execute("RESET ROLE")
    admin.execute("INSERT INTO kt.counters (id) VALUES (5)")
    seq = "kt.counters_id_seq"
    try:
        admin.execute("ALTER TABLE kt.counters ALTER COLUMN id RESTART WITH 1000")
        restore_window.open_window(admin, migrate, backup, NEW_ORG, PASSWORD, hours=1)
        assert seq not in restore_window.restore_sequences(migrate, backup)
        assert admin.execute(f"SELECT last_value, is_called FROM {seq}").fetchone() == (1000, False)
        admin.execute("ALTER TABLE kt.counters ALTER COLUMN id RESTART WITH 5")
        assert seq in restore_window.restore_sequences(migrate, backup)
        assert admin.execute(f"SELECT last_value, is_called FROM {seq}").fetchone() == (5, True)
        restore_window.close_window(admin, migrate)
    finally:
        admin.execute("DELETE FROM kernel.rls_registry WHERE rel = 'kt.counters'::regclass")
        admin.execute("DROP TABLE kt.counters")


def test_sequences_are_set_when_the_backup_login_may_not_read_global_tables(conns):
    """The backup login may be denied the global tables. Their maxima are read by the migrator (they have no row security, so it
    reads every row), so `sequences` still sets them and `close` is not refused. The table's name holds a quote character: the
    names are composed as identifiers."""
    org_db, admin, migrate, backup = conns
    rel = 'kt."se""rials"'                             # the table se"rials: a quote character in its name
    admin.execute("SET ROLE pipeshub_owner")
    admin.execute(f"CREATE TABLE {rel} (id bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, v text)")
    admin.execute("SELECT kernel.apply_rls(%s::regclass, 'global')", (rel,))
    admin.execute("RESET ROLE")
    admin.execute(f"INSERT INTO {rel} (id, v) VALUES (50, 'x')")
    deny_global_reads(admin, True)
    try:
        assert backup.execute("SELECT has_table_privilege(%s, 'SELECT')", (rel,)).fetchone()[0] is False
        restore_window.open_window(admin, migrate, backup, NEW_ORG, PASSWORD, hours=1)
        assert 'kt."se""rials_id_seq"' in restore_window.restore_sequences(migrate, backup)
        assert admin.execute("SELECT last_value FROM kt.\"se\"\"rials_id_seq\"").fetchone()[0] == 50
        restore_window.close_window(admin, migrate)
        assert admin.execute("SELECT rolcanlogin FROM pg_roles WHERE rolname = 'pipeshub_node_login'").fetchone()[0] is True
    finally:
        deny_global_reads(admin, False)
        admin.execute("DELETE FROM kernel.rls_registry WHERE rel = %s::regclass", (rel,))
        admin.execute(f"DROP TABLE {rel}")


def test_window_is_maintenance_mode_and_scoped_to_one_org(conns):
    org_db, admin, migrate, backup = conns
    app = org_db.pooled(autocommit=True)                                              # an application session is connected
    app.execute("SELECT 1")
    restore_window.open_window(admin, migrate, backup, NEW_ORG, PASSWORD, hours=1)
    # maintenance mode: the session was disconnected and no application login can connect
    with pytest.raises(psycopg.OperationalError):
        app.execute("SELECT 1")
    with pytest.raises(psycopg.OperationalError, match="not permitted to log in|server login has been failing"):
        org_db.pooled(autocommit=True).execute("SELECT 1")                            # the pooler accepts the client; PostgreSQL refuses the login (PgBouncer may answer for it while it retries)
    with pytest.raises(restore_window.Refused, match="already open"):
        restore_window.open_window(admin, migrate, backup, "e" * 24, PASSWORD)
    assert org_db.violations() == []                                                  # a declared window is not a violation
    with as_restore(org_db) as r:
        r.execute("INSERT INTO kt.docs (org_id, id, title) VALUES (%s, 'r1', 't')", (NEW_ORG,))
        r.execute("INSERT INTO kt.events (org_id, id, created_at) OVERRIDING SYSTEM VALUE VALUES (%s, 900, '2026-02-01')", (NEW_ORG,))
        for stmt, args in (("INSERT INTO kt.docs (org_id, id) VALUES (%s, 'x')", (ORG_A,)),          # another org: refused
                           ("INSERT INTO kt.cfg (org_id, k) VALUES (%s, 'x')", ("e" * 24,)),
                           ("INSERT INTO kt.tokens VALUES ('h', %s, 'u')", (NEW_ORG,))):             # a global table: no privilege
            with pytest.raises(pg.InsufficientPrivilege):
                r.execute(stmt, args)
        with pytest.raises(pg.InsufficientPrivilege):
            r.execute("SELECT setval('kt.events_id_seq', 1000)")                                    # sequences are the migrator's
        # the window expires by itself, even if close is forgotten
        admin.execute("UPDATE kernel.restore_window SET until = now() - interval '1 second'")
        with pytest.raises(pg.InsufficientPrivilege):
            r.execute("INSERT INTO kt.docs (org_id, id) VALUES (%s, 'late')", (NEW_ORG,))
    assert any(rule.startswith("28 restore window expired") for rule, _ in org_db.violations())
    admin.execute("UPDATE kernel.restore_window SET until = now() + interval '1 hour'")
    # close refuses until the migrator has set the sequences
    with pytest.raises(restore_window.Refused, match="sequences"):
        restore_window.close_window(admin, migrate)
    assert restore_window.restore_sequences(migrate, backup) == ["kt.events_id_seq"]
    assert admin.execute("SELECT last_value FROM kt.events_id_seq").fetchone()[0] == 900
    restore_window.close_window(admin, migrate)
    assert admin.execute("SELECT rolcanlogin FROM pg_roles WHERE rolname = 'pipeshub_restore'").fetchone()[0] is False
    assert admin.execute("SELECT rolcanlogin FROM pg_roles WHERE rolname = 'pipeshub_node_login'").fetchone()[0] is True
    wait_until_pooled(org_db)                                                         # applications can connect again
    with org_db.pooled() as c, c.transaction():                                        # and the next generated id is above the restored one
        c.execute("SELECT set_config('role', 'pipeshub_node', true), set_config('app.org_id', %s, true)", (NEW_ORG,))
        assert c.execute("INSERT INTO kt.events (org_id, created_at) VALUES (%s, '2026-02-02') RETURNING id", (NEW_ORG,)).fetchone()[0] > 900
    assert org_db.violations() == []
    with pytest.raises(psycopg.OperationalError):
        as_restore(org_db)                                                            # the login is gone (NOLOGIN, password cleared)
    admin.execute("DELETE FROM kt.docs WHERE org_id = %s", (NEW_ORG,))
    admin.execute("DELETE FROM kt.events WHERE org_id = %s", (NEW_ORG,))


def test_restore_login_expires_with_valid_until(conns):
    org_db, admin, migrate, backup = conns
    restore_window.open_window(admin, migrate, backup, NEW_ORG, PASSWORD, hours=1)
    until = admin.execute("SELECT rolvaliduntil - now() FROM pg_roles WHERE rolname = 'pipeshub_restore'").fetchone()[0]
    assert 0 < until.total_seconds() <= 3600
    restore_window.close_window(admin, migrate, abandon=True)


def test_command_line(org_db, monkeypatch):
    env = {"PG_ADMIN_URL": f"postgresql://postgres@127.0.0.1:{org_db.cluster.port}/{org_db.name}",
           "PG_MIGRATE_URL": f"postgresql+psycopg://pipeshub_migrate@127.0.0.1:{org_db.cluster.port}/{org_db.name}",
           "PG_BACKUP_URL": f"postgresql://pipeshub_backup@127.0.0.1:{org_db.cluster.port}/{org_db.name}",
           "PG_RESTORE_PASSWORD": PASSWORD, "PYTHONPATH": str(BACKEND)}

    def run(*args):
        return subprocess.run([sys.executable, "-m", "db.restore_window", *args], env=env, capture_output=True, text=True)
    r = run("open", "--org", ORG_A)
    assert r.returncode == restore_window.EXIT_REFUSED and "already has rows" in r.stderr
    assert run("open", "--org", NEW_ORG, "2").returncode == 2                         # usage
    assert run("open", "--org", NEW_ORG, "--hours", "99").returncode == restore_window.EXIT_REFUSED
    assert run("open", "--org", NEW_ORG, "--hours", "1").returncode == 0
    assert run("sequences").returncode == 0
    assert run("close").returncode == 0 and org_db.violations() == []


def test_command_line_restores_one_org_end_to_end(conns, tmp_path):
    """open, load, sequences and close through the command line, on a dump of one org. `load` clears the sequences mark, so
    `close` would refuse until `sequences` runs."""
    org_db, admin, migrate, backup = conns
    at = f"127.0.0.1:{org_db.cluster.port}/{org_db.name}"
    env = {"PG_ADMIN_URL": f"postgresql://postgres@{at}", "PG_MIGRATE_URL": f"postgresql+psycopg://pipeshub_migrate@{at}",
           "PG_BACKUP_URL": f"postgresql://pipeshub_backup@{at}", "PG_RESTORE_URL": f"postgresql://pipeshub_restore:{PASSWORD}@{at}",
           "PG_RESTORE_PASSWORD": PASSWORD, "PYTHONPATH": str(BACKEND)}

    def run(*args):
        return subprocess.run([sys.executable, "-m", "db.restore_window", *args], env=env, capture_output=True, text=True)
    (tmp_path / "order.txt").write_text("kt.docs\n")
    (tmp_path / "kt.docs.csv").write_text(f"org_id,id,title\n{NEW_ORG},e1,t\n{NEW_ORG},e2,\\N\n")
    r = run("open", "--org", NEW_ORG, "--hours", "1")
    assert r.returncode == 0, r.stderr
    r = run("load", "--org", NEW_ORG, "--dir", str(tmp_path))
    assert r.returncode == 0 and "kt.docs=2" in r.stdout, r.stderr
    assert migrate.execute("SELECT sequences_restored FROM kernel.restore_window").fetchone() == (False,)
    assert run("close").returncode == restore_window.EXIT_REFUSED
    assert run("sequences").returncode == 0
    r = run("close")
    assert r.returncode == 0, r.stderr
    assert admin.execute("SELECT id, title FROM kt.docs WHERE org_id = %s ORDER BY id", (NEW_ORG,)).fetchall() == [("e1", "t"), ("e2", None)]


def test_a_batch_with_another_orgs_row_is_refused_loudly_and_inserts_nothing(conns):
    org_db, admin, migrate, backup = conns
    restore_window.open_window(admin, migrate, backup, NEW_ORG, PASSWORD, hours=1)
    cols = ["org_id", "id", "title"]
    with as_restore(org_db) as r:
        with pytest.raises(restore_window.Refused, match=r"1 row\(s\) belong to other orgs"):
            restore_window.restore_rows(r, migrate, NEW_ORG, "kt.docs", cols, [[NEW_ORG, "x1", "t"], [ORG_A, "x2", "t"]])
        assert admin.execute("SELECT count(*) FROM kt.docs WHERE id = 'x1'").fetchone()[0] == 0     # not silently half-loaded
        assert restore_window.restore_rows(r, migrate, NEW_ORG, "kt.docs", cols, [[NEW_ORG, "x1", "t"], [NEW_ORG, "x3", None]]) == 2
    assert admin.execute("SELECT count(*) FROM kt.docs WHERE org_id = %s", (NEW_ORG,)).fetchone()[0] == 2
    restore_window.close_window(admin, migrate, abandon=True)
    admin.execute("DELETE FROM kt.docs WHERE org_id = %s", (NEW_ORG,))


def test_a_load_after_sequences_makes_close_refuse_until_they_are_set_again(conns):
    """Rows loaded after `sequences` may hold ids above what it set, so a load clears its marker and `close` refuses until
    `sequences` runs again. A load with no window open is refused before anything is written."""
    org_db, admin, migrate, backup = conns
    cols = ["org_id", "id", "title"]
    with pytest.raises(restore_window.Refused, match="no restore window is open"):
        restore_window.restore_rows(admin, migrate, NEW_ORG, "kt.docs", cols, [[NEW_ORG, "s0", "t"]])
    assert admin.execute("SELECT count(*) FROM kt.docs WHERE org_id = %s", (NEW_ORG,)).fetchone()[0] == 0
    restore_window.open_window(admin, migrate, backup, NEW_ORG, PASSWORD, hours=1)
    with as_restore(org_db) as r:
        restore_window.restore_rows(r, migrate, NEW_ORG, "kt.docs", cols, [[NEW_ORG, "s1", "t"]])
        restore_window.restore_sequences(migrate, backup)
        restore_window.restore_rows(r, migrate, NEW_ORG, "kt.docs", cols, [[NEW_ORG, "s2", "t"]])
    with pytest.raises(restore_window.Refused, match="sequences have not been restored"):
        restore_window.close_window(admin, migrate)
    restore_window.restore_sequences(migrate, backup)
    restore_window.close_window(admin, migrate)


def test_sequences_that_overlap_a_load_are_refused_so_close_waits_for_a_later_run(conns, tmp_path, monkeypatch):
    """`sequences` started while a load's rows are in but not committed would set its mark from data without them. load,
    sequences and close take one lock on the migrate login's session, so the overlapping run is refused and `close` waits for
    a run that starts after the load. The overlapping run is made deterministic: it runs inside the load, after its insert."""
    org_db, admin, migrate, backup = conns
    (tmp_path / "order.txt").write_text("kt.docs\n")
    (tmp_path / "kt.docs.csv").write_text(f"org_id,id,title\n{NEW_ORG},o1,t\n")
    restore_window.open_window(admin, migrate, backup, NEW_ORG, PASSWORD, hours=1)
    real, overlapped = restore_window.restore_rows, []

    def mid_load(*args):
        n = real(*args)                                          # inserted, not committed
        with psycopg.connect(host="127.0.0.1", port=org_db.cluster.port, user="pipeshub_migrate", dbname=org_db.name, autocommit=True) as other:
            try:
                overlapped.append(restore_window.restore_sequences(other, backup))
            except restore_window.Refused as exc:
                overlapped.append(str(exc))
        return n
    monkeypatch.setattr(restore_window, "restore_rows", mid_load)
    with as_restore(org_db) as r:
        assert restore_window.load_org(r, migrate, NEW_ORG, tmp_path, {"kt.docs"}) == {"kt.docs": 1}
    with pytest.raises(restore_window.Refused, match="sequences have not been restored"):
        restore_window.close_window(admin, migrate)
    assert "another load, sequences or close" in overlapped[0]
    restore_window.restore_sequences(migrate, backup)
    restore_window.close_window(admin, migrate)


def test_a_load_keeps_the_window_lock_when_its_migrate_session_is_lost(conns, tmp_path, monkeypatch):
    """The load's lock lives in its restore transaction, so a migrate session that ends mid-load does not let a `sequences` run
    read the data before the load's rows commit. The migrate backend is terminated inside the load, after its insert."""
    org_db, admin, migrate, backup = conns
    (tmp_path / "order.txt").write_text("kt.docs\n")
    (tmp_path / "kt.docs.csv").write_text(f"org_id,id,title\n{NEW_ORG},k1,t\n")
    restore_window.open_window(admin, migrate, backup, NEW_ORG, PASSWORD, hours=1)
    real, overlapped, failed = restore_window.restore_rows, [], []
    lost = psycopg.connect(host="127.0.0.1", port=org_db.cluster.port, user="pipeshub_migrate", dbname=org_db.name, autocommit=True)

    def mid_load(*args):
        n = real(*args)                                          # inserted, not committed
        pid = lost.info.backend_pid
        admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
        for _ in range(100):                                     # gone, with every session lock it held
            if not admin.execute("SELECT 1 FROM pg_stat_activity WHERE pid = %s", (pid,)).fetchone():
                break
            time.sleep(0.05)
        try:
            overlapped.append(restore_window.restore_sequences(migrate, backup))
        except restore_window.Refused as exc:
            overlapped.append(str(exc))
        return n
    monkeypatch.setattr(restore_window, "restore_rows", mid_load)
    try:
        with as_restore(org_db) as r:
            restore_window.load_org(r, lost, NEW_ORG, tmp_path, {"kt.docs"})
    except psycopg.OperationalError as exc:                      # the lost session's own statements
        failed.append(exc)
    finally:
        lost.close()
    assert "another load, sequences or close" in str(overlapped[0])
    assert admin.execute("SELECT count(*) FROM kt.docs WHERE org_id = %s", (NEW_ORG,)).fetchone()[0] == 1 and not failed
    with pytest.raises(restore_window.Refused, match="sequences have not been restored"):
        restore_window.close_window(admin, migrate)
    restore_window.restore_sequences(migrate, backup)
    restore_window.close_window(admin, migrate)


def test_the_window_steps_refuse_a_pooled_migrate_connection(conns):
    """The steps' lock is a session lock, which a transaction pooler would not keep: through PgBouncer the server session is not
    the one the client was told about, so the step is refused."""
    org_db, admin, migrate, backup = conns
    with org_db.pooled_as("pipeshub_jobs", autocommit=True) as pooled:     # the fixture's pooler serves no migrate login; refused first
        for step in (lambda: restore_window.restore_sequences(pooled, backup), lambda: restore_window.close_window(admin, pooled)):
            with pytest.raises(restore_window.Refused, match="connection pooler"):
                step()


def test_export_and_load_move_one_org_without_losing_a_row(conns, tmp_path):
    org_db, admin, migrate, backup = conns
    admin.execute("INSERT INTO kt.cfg (org_id, k, v) VALUES (%s, 'empty', ''), (%s, 'null', NULL)", (ORG_B, ORG_B))
    try:
        order = restore_window.export_org(migrate, backup, ORG_B, tmp_path)
        assert "kt.docs" in order and (tmp_path / "kt.cfg.csv").is_file()
        assert ORG_A not in "".join(p.read_text() for p in tmp_path.glob("*.csv"))                  # one org only
        admin.execute("DELETE FROM kt.docs WHERE org_id = %s", (ORG_B,))
        admin.execute("DELETE FROM kt.events WHERE org_id = %s", (ORG_B,))
        admin.execute("DELETE FROM kt.cfg WHERE org_id = %s", (ORG_B,))
        admin.execute("DELETE FROM kt.apps WHERE org_id = %s", (ORG_B,))
        before = dict.fromkeys(order, 0)
        registered = set(order)
        restore_window.open_window(admin, migrate, backup, ORG_B, PASSWORD, hours=1)
        with as_restore(org_db) as r:
            counts = restore_window.load_org(r, migrate, ORG_B, tmp_path, registered)
        assert counts["kt.docs"] == 5 and counts["kt.events"] == 3 and counts["kt.cfg"] == 3 and counts["kt.apps"] == 1 and before
        assert admin.execute("SELECT v FROM kt.cfg WHERE org_id = %s AND k IN ('empty', 'null') ORDER BY k", (ORG_B,)).fetchall() == [("",), (None,)]
        # a file that holds another org's row is refused before anything is inserted
        (tmp_path / "kt.cfg.csv").write_text("org_id,k,v\n" + f"{ORG_A},x,y\n")
        with as_restore(org_db) as r, pytest.raises(restore_window.Refused, match="other orgs"):
            restore_window.load_org(r, migrate, ORG_B, tmp_path, registered)
    finally:
        restore_window.close_window(admin, migrate, abandon=True)
        admin.execute("DELETE FROM kt.cfg WHERE k IN ('empty', 'null')")


def test_an_export_leaves_generated_columns_out_so_the_load_computes_them(conns, tmp_path):
    org_db, admin, migrate, backup = conns
    admin.execute("ALTER TABLE kt.cfg ADD COLUMN v_len int GENERATED ALWAYS AS (length(v)) STORED")
    try:
        want = admin.execute("SELECT k, v, v_len FROM kt.cfg WHERE org_id = %s ORDER BY k", (ORG_B,)).fetchall()
        order = restore_window.export_org(migrate, backup, ORG_B, tmp_path)
        assert "v_len" not in (tmp_path / "kt.cfg.csv").read_text().splitlines()[0].split(",")
        for t in reversed(order):
            admin.execute(f"DELETE FROM {t} WHERE org_id = %s", (ORG_B,))
        restore_window.open_window(admin, migrate, backup, ORG_B, PASSWORD, hours=1)
        with as_restore(org_db) as r:
            restore_window.load_org(r, migrate, ORG_B, tmp_path, set(order))
        assert admin.execute("SELECT k, v, v_len FROM kt.cfg WHERE org_id = %s ORDER BY k", (ORG_B,)).fetchall() == want
    finally:
        restore_window.close_window(admin, migrate, abandon=True)
        admin.execute("ALTER TABLE kt.cfg DROP COLUMN v_len")


def test_an_export_reads_every_table_in_one_snapshot(conns, tmp_path):
    """Derived rows (counters, frequencies, keys) must agree with the rows they derive from: a write that commits while the export runs
    is in every exported table or in none."""
    org_db, admin, migrate, backup = conns

    class Committing:
        """The backup connection, with another session committing a row of ORG_B's last-exported table right after the first table's copy."""

        def __init__(self, conn) -> None:
            self.conn, self.copies = conn, 0

        def __getattr__(self, name: str) -> object:
            return getattr(self.conn, name)

        def cursor(self, *a, **kw):
            self.copies += 1
            if self.copies == 2:
                admin.execute("INSERT INTO kt.events (org_id, created_at, note) VALUES (%s, '2026-01-15', 'late')", (ORG_B,))
            return self.conn.cursor(*a, **kw)

    try:
        order = restore_window.export_org(migrate, Committing(backup), ORG_B, tmp_path)
        assert order.index("kt.events") > 0
        assert "late" not in (tmp_path / "kt.events.csv").read_text()                # committed after the export's snapshot
    finally:
        admin.execute("DELETE FROM kt.events WHERE note = 'late'")


def test_closing_after_an_interrupted_open_brings_the_logins_back(conns):
    org_db, admin, migrate, backup = conns
    admin.execute("ALTER ROLE pipeshub_node_login NOLOGIN; ALTER ROLE pipeshub_jobs NOLOGIN")      # as if open died after switching off
    assert any(r.startswith("37 unexpected membership pipeshub_node_login") for r, _ in org_db.violations())   # doctor sees it
    restore_window.close_window(admin, migrate, abandon=True)
    assert org_db.violations() == []
    assert admin.execute("SELECT count(*) FROM pg_roles WHERE rolname IN ('pipeshub_node_login', 'pipeshub_jobs') AND rolcanlogin").fetchone()[0] == 2
    assert admin.execute("SELECT rolcanlogin FROM pg_roles WHERE rolname = 'pipeshub_restore'").fetchone()[0] is False


def test_load_is_one_transaction_and_never_runs_file_supplied_names(conns, tmp_path):
    org_db, admin, migrate, backup = conns
    order = restore_window.export_org(migrate, backup, ORG_B, tmp_path)
    for f in tmp_path.glob("*.csv"):                                      # retarget the export at a new, empty org
        f.write_text(f.read_text().replace(ORG_B, NEW_ORG))
    apps = list(csv.reader((tmp_path / "kt.apps.csv").read_text().splitlines()))
    apps[1][apps[0].index("client_id")] = str(uuid.uuid4())             # client_id is unique across orgs: the copy needs its own
    with (tmp_path / "kt.apps.csv").open("w", newline="") as f:
        csv.writer(f).writerows(apps)
    cfg = (tmp_path / "kt.cfg.csv").read_text().splitlines()
    (tmp_path / "kt.cfg.csv").write_text("\n".join([*cfg, cfg[1]]) + "\n")      # a duplicate key in a later table
    restore_window.open_window(admin, migrate, backup, NEW_ORG, PASSWORD, hours=1)
    try:
        with as_restore(org_db) as r:
            with pytest.raises(pg.UniqueViolation) as exc:
                restore_window.load_org(r, migrate, NEW_ORG, tmp_path, set(order))
            assert exc.value.diag.table_name == "cfg"                       # the duplicate key, not an earlier table
            assert admin.execute("SELECT count(*) FROM kt.apps WHERE org_id = %s", (NEW_ORG,)).fetchone()[0] == 0      # kt.apps loaded first and was rolled back
            assert admin.execute("SELECT count(*) FROM kt.docs WHERE org_id = %s", (NEW_ORG,)).fetchone()[0] == 0     # nothing is left behind
            (tmp_path / "order.txt").write_text("kt.docs\nkt.docs; DROP TABLE kt.cfg; --\n")
            with pytest.raises(restore_window.Refused, match="not a registered table"):
                restore_window.load_org(r, migrate, NEW_ORG, tmp_path, set(order))
        assert admin.execute("SELECT to_regclass('kt.cfg') IS NOT NULL").fetchone()[0]
    finally:
        restore_window.close_window(admin, migrate, abandon=True)


def test_the_surface_is_still_compared_while_a_window_is_open(conns):
    org_db, admin, migrate, backup = conns
    restore_window.open_window(admin, migrate, backup, NEW_ORG, PASSWORD, hours=1)
    try:
        assert org_db.violations() == []                                               # the window's own role changes are left out
        admin.execute("CREATE SCHEMA sneaky")
        assert any("schema sneaky" in line for _, line in org_db.violations())
        admin.execute("DROP SCHEMA sneaky")
    finally:
        restore_window.close_window(admin, migrate, abandon=True)
    assert org_db.violations() == []


def test_the_org_defaults_to_the_only_one_with_rows(conns, tmp_path):
    org_db, admin, migrate, backup = conns
    with pytest.raises(restore_window.Refused, match="more than one org"):                    # the fixture holds two
        restore_window.sole_org(admin, admin)
    order = restore_window.export_org(migrate, backup, ORG_B, tmp_path)
    assert restore_window.org_in_files(tmp_path) == ORG_B and order
    (tmp_path / "kt.cfg.csv").write_text("org_id,k,v\n" + f"{ORG_A},x,y\n{ORG_B},x,y\n")
    with pytest.raises(restore_window.Refused, match="2 orgs"):
        restore_window.org_in_files(tmp_path)
    (tmp_path / "kt.cfg.csv").write_text("org_id,k,v\n")
    for f in tmp_path.glob("*.csv"):
        f.write_text(f.read_text().splitlines()[0] + "\n")
    with pytest.raises(restore_window.Refused, match="no rows"):
        restore_window.org_in_files(tmp_path)
    with admin.transaction() as tx:                                                           # one org left: it is the default
        for t in ("kt.docs", "kt.events", "kt.cfg", "kt.apps"):
            admin.execute(f"DELETE FROM {t} WHERE org_id <> %s", (ORG_B,))
        assert restore_window.sole_org(migrate, admin) == ORG_B           # the rule is read outside this transaction
        raise psycopg.Rollback(tx)


def test_export_and_load_take_the_org_from_the_data(conns, tmp_path):
    org_db, admin, migrate, backup = conns
    env = {"PG_ADMIN_URL": f"postgresql://postgres@127.0.0.1:{org_db.cluster.port}/{org_db.name}",
           "PG_MIGRATE_URL": f"postgresql+psycopg://pipeshub_migrate@127.0.0.1:{org_db.cluster.port}/{org_db.name}",
           "PG_BACKUP_URL": f"postgresql://pipeshub_backup@127.0.0.1:{org_db.cluster.port}/{org_db.name}", "PYTHONPATH": str(BACKEND)}
    r = subprocess.run([sys.executable, "-m", "db.restore_window", "export", "--dir", str(tmp_path)], env=env, capture_output=True, text=True)
    assert r.returncode == restore_window.EXIT_REFUSED and "pass --org" in r.stderr                  # two orgs have rows here
    r = subprocess.run([sys.executable, "-m", "db.restore_window", "export", "--dir", str(tmp_path), "--dir", str(tmp_path)], env=env, capture_output=True, text=True)
    assert r.returncode == 2                                                                         # an option given twice is usage


def test_bad_options_are_usage_errors_before_any_connection(tmp_path):
    env = {"PYTHONPATH": str(BACKEND), "PATH": "/usr/bin:/bin"}                        # no database credentials at all

    def code(*args):
        return subprocess.run([sys.executable, "-m", "db.restore_window", *args], env=env, capture_output=True, text=True).returncode
    d = str(tmp_path)
    for bad in (["export", "--dir", d, "--dir", d],                                    # an option twice
                ["export", "--foo", "x", "--dir", d],                                  # an unknown option
                ["export", "--org", "--dir", "--dir", d],                              # an option name where the org goes
                ["export", "--org", "", "--dir", d],                                   # an empty value
                ["load", "--org", ORG_B, "--dir", d, "--dir", d],
                ["sequences", "--unknown", "value"], ["close", "--unknown"],
                ["open", "--org", "--hours", "1"], ["open", "--org", NEW_ORG, "--hours", "soon"]):
        assert code(*bad) == 2, bad


def test_export_refuses_what_is_not_an_org_or_has_no_rows(conns, tmp_path):
    org_db, admin, migrate, backup = conns
    env = {"PG_MIGRATE_URL": f"postgresql+psycopg://pipeshub_migrate@127.0.0.1:{org_db.cluster.port}/{org_db.name}",
           "PG_BACKUP_URL": f"postgresql://pipeshub_backup@127.0.0.1:{org_db.cluster.port}/{org_db.name}", "PYTHONPATH": str(BACKEND)}

    def run(org):
        return subprocess.run([sys.executable, "-m", "db.restore_window", "export", "--org", org, "--dir", str(tmp_path)],
                              env=env, capture_output=True, text=True)
    r = run("not-an-org")
    assert r.returncode == restore_window.EXIT_REFUSED and "not an org id" in r.stderr
    r = run(NEW_ORG)                                                                   # well formed, but nothing to export
    assert r.returncode == restore_window.EXIT_REFUSED and "no rows" in r.stderr
    assert not list(tmp_path.glob("*.csv"))


def test_a_load_for_another_org_than_the_windows_leaves_its_sequences_mark(conns):
    """A load clears the mark of `sequences` only for the window it loads into: files of another org are refused before the mark is
    touched, so a finished window still closes."""
    org_db, admin, migrate, backup = conns
    cols = ["org_id", "id", "title"]
    restore_window.open_window(admin, migrate, backup, NEW_ORG, PASSWORD, hours=1)
    with as_restore(org_db) as r:
        restore_window.restore_rows(r, migrate, NEW_ORG, "kt.docs", cols, [[NEW_ORG, "m1", "t"]])
        restore_window.restore_sequences(migrate, backup)
        with pytest.raises(restore_window.Refused, match=f"no restore window is open for {ORG_B}"):
            restore_window.restore_rows(r, migrate, ORG_B, "kt.docs", cols, [[ORG_B, "m2", "t"]])
    assert migrate.execute("SELECT sequences_restored FROM kernel.restore_window").fetchone()[0] is True
    restore_window.close_window(admin, migrate)


def test_a_load_refuses_a_migrate_connection_inside_a_transaction(conns):
    """The mark is cleared before the rows commit, so it must be committed on its own: a migrate connection in a transaction could
    roll the clear back after the rows are in, and `close` would take the old mark."""
    org_db, admin, migrate, backup = conns
    restore_window.open_window(admin, migrate, backup, NEW_ORG, PASSWORD, hours=1)
    with as_restore(org_db) as r, psycopg.connect(host="127.0.0.1", port=org_db.cluster.port, user="pipeshub_migrate",
                                                   dbname=org_db.name) as in_tx:
        with pytest.raises(restore_window.Refused, match="outside a transaction"):
            restore_window.restore_rows(r, in_tx, NEW_ORG, "kt.docs", ["org_id", "id", "title"], [[NEW_ORG, "t1", "t"]])
    assert admin.execute("SELECT count(*) FROM kt.docs WHERE org_id = %s", (NEW_ORG,)).fetchone()[0] == 0


def test_a_volatile_backup_read_rule_is_refused(conns, tmp_path):
    """The checks read the rule once per snapshot and trust its answer for every read in it: a VOLATILE body may answer each
    statement differently, so the steps that read as the backup login refuse it."""
    org_db, admin, migrate, backup = conns
    admin.execute("SET ROLE pipeshub_owner")
    admin.execute("CREATE OR REPLACE FUNCTION kernel.backup_allows(p_org text) RETURNS boolean LANGUAGE sql VOLATILE AS $fn$ SELECT true $fn$")
    admin.execute("RESET ROLE")
    try:
        with pytest.raises(restore_window.Refused, match="VOLATILE"):
            restore_window.export_org(migrate, backup, ORG_A, tmp_path / "out")
        with pytest.raises(restore_window.Refused, match="VOLATILE"):
            restore_window.open_window(admin, migrate, backup, NEW_ORG, PASSWORD, hours=1)
    finally:
        backup_body(admin, "SELECT true")


ARMED = "UPDATE migration.capture_control SET state = 'armed', epoch = 1"      # intents are recorded only while capture is armed at their epoch
CAPTURE_OFF = "UPDATE migration.capture_control SET state = 'off', epoch = 0"


def test_an_org_export_leaves_the_graph_move_bookkeeping_out_and_sequences_still_pass_its_rows(conns, tmp_path):
    """Capture intents and rollback-log rows name keys to re-read from this install's source store: they are install state, not org data.
    The export lists no migration table and the emptiness check of `open` ignores them. The restore login can write none of them, and
    `sequences` still moves their sequences past every row present: no later intent or log row reuses a position."""
    org_db, admin, migrate, backup = conns
    seqs = ("migration.capture_seq", admin.execute("SELECT pg_get_serial_sequence('migration.graph_rollback_log', 'seq')").fetchone()[0])
    saved = [admin.execute(f"SELECT last_value, is_called FROM {s}").fetchone() for s in seqs]
    try:
        migrate.execute(ARMED)
        admin.execute("INSERT INTO kt.docs (org_id, id, title) VALUES (%s, 'g1', 't')", (NEW_ORG,))
        for key in ("r1", "r2"):                                          # two of each, so a sequence at 1 is behind them
            admin.execute("INSERT INTO migration.graph_capture (org_id, epoch, pod, op, coll, key) VALUES (%s, 1, 'p1', 'N', 'records', %s)", (NEW_ORG, key))
            admin.execute("INSERT INTO migration.graph_rollback_log (org_id, txid, epoch, kind, coll, keys, at) "
                          "VALUES (%s, txid_current(), 1, 'N', 'records', jsonb_build_array(%s::text), now())", (NEW_ORG, key))
        order = restore_window.export_org(migrate, backup, NEW_ORG, tmp_path)
        assert order == ["kt.docs"] and not list(tmp_path.glob("migration.*"))
        assert "migration." not in (tmp_path / "order.txt").read_text()
        admin.execute("DELETE FROM kt.docs WHERE org_id = %s", (NEW_ORG,))
        for s in seqs:                                                    # behind the rows, as in an install that handed out fewer
            admin.execute("SELECT setval(%s::regclass, 1)", (s,))
        restore_window.open_window(admin, migrate, backup, NEW_ORG, PASSWORD, hours=1)
        tops = [admin.execute(f"SELECT max(seq) FROM {t}").fetchone()[0] for t in ("migration.graph_capture", "migration.graph_rollback_log")]
        assert set(seqs) <= set(restore_window.restore_sequences(migrate, backup))
        assert [admin.execute(f"SELECT last_value FROM {s}").fetchone()[0] for s in seqs] == tops
        restore_window.close_window(admin, migrate)
        with admin.transaction():                                         # the next intent takes a position no row holds
            admin.execute("SET LOCAL ROLE pipeshub_connectors")
            admin.execute("SELECT set_config('app.org_id', %s, true)", (NEW_ORG,))
            assert admin.execute("INSERT INTO migration.graph_capture (org_id, epoch, pod, op, coll, key) VALUES (%s, 1, 'p1', 'N', 'records', 'r10') "
                                 "RETURNING seq", (NEW_ORG,)).fetchone()[0] > tops[0]
    finally:
        migrate.execute(CAPTURE_OFF)                                      # first: a failed close must not leave capture armed
        restore_window.close_window(admin, migrate, abandon=True)
        admin.execute("DELETE FROM migration.graph_capture WHERE org_id = %s", (NEW_ORG,))
        admin.execute("DELETE FROM migration.graph_rollback_log WHERE org_id = %s", (NEW_ORG,))
        for s, (last, called) in zip(seqs, saved, strict=True):
            admin.execute("SELECT setval(%s::regclass, %s, %s)", (s, last, called))


def test_the_restore_login_cannot_write_capture_or_rollback_log_rows(conns):
    """A restored position would come from the restore input, and the next writer would be handed positions after it: a seq near the
    top leaves none. So the restore login writes no intent, marker or log row, even inside its window and while capture is armed, and
    the database refuses it by rule, not by a grant that could be added later. Neither sequence moves, with or without a seq given."""
    org_db, admin, migrate, backup = conns
    seqs = ("migration.capture_seq", admin.execute("SELECT pg_get_serial_sequence('migration.graph_rollback_log', 'seq')").fetchone()[0])
    before = [admin.execute(f"SELECT last_value, is_called FROM {s}").fetchone() for s in seqs]
    top = 2**63 - 2
    try:
        migrate.execute(ARMED)
        restore_window.open_window(admin, migrate, backup, NEW_ORG, PASSWORD, hours=1)
        for stmt, args, refusal in (
            ("INSERT INTO migration.graph_capture (org_id, seq, epoch, pod, op, coll, key) VALUES (%s, %s, 1, 'p1', 'N', 'records', 'r9')",
             (NEW_ORG, top), "a restore writes none of its rows"),
            ("INSERT INTO migration.graph_rollback_log (org_id, seq, txid, epoch, kind, coll, keys, at) OVERRIDING SYSTEM VALUE "
             "VALUES (%s, %s, txid_current(), 1, 'N', 'records', '[\"r9\"]', now())", (NEW_ORG, top), "a restore writes none of its rows"),
            ("INSERT INTO migration.capture_marker (seq, epoch, pod, coll, reason) VALUES (%s, 1, 'p1', 'records', 'ddl')", (top,), "permission denied"),
            # no seq: a column default or identity is taken before a row trigger runs, so the refusal must come before any row is formed
            ("INSERT INTO migration.graph_capture (org_id, epoch, pod, op, coll, key) VALUES (%s, 1, 'p1', 'N', 'records', 'r9')",
             (NEW_ORG,), "a restore writes none of its rows"),
            ("INSERT INTO migration.graph_rollback_log (org_id, txid, epoch, kind, coll, keys, at) "
             "VALUES (%s, txid_current(), 1, 'N', 'records', '[\"r9\"]', now())", (NEW_ORG,), "a restore writes none of its rows"),
        ):
            with as_restore(org_db) as r, pytest.raises(psycopg.errors.InsufficientPrivilege, match=refusal):
                r.execute(stmt, args)
        assert [admin.execute(f"SELECT last_value, is_called FROM {s}").fetchone() for s in seqs] == before
        assert admin.execute("SELECT (SELECT count(*) FROM migration.graph_capture WHERE org_id = %s) "
                             "+ (SELECT count(*) FROM migration.graph_rollback_log WHERE org_id = %s)", (NEW_ORG, NEW_ORG)).fetchone()[0] == 0
    finally:
        migrate.execute(CAPTURE_OFF)                                      # first: a failed close must not leave capture armed
        restore_window.close_window(admin, migrate, abandon=True)
        admin.execute("DELETE FROM migration.graph_capture WHERE org_id = %s", (NEW_ORG,))
        admin.execute("DELETE FROM migration.graph_rollback_log WHERE org_id = %s", (NEW_ORG,))
        for s, (last, called) in zip(seqs, before, strict=True):
            admin.execute("SELECT setval(%s::regclass, %s, %s)", (s, last, called))


def test_an_export_lists_only_the_tables_that_hold_the_orgs_rows(conns, tmp_path):
    """A destination may lack a table the source has: an export that names only the tables holding the org's rows still loads there."""
    org_db, admin, migrate, backup = conns
    admin.execute("INSERT INTO kt.docs (org_id, id, title) VALUES (%s, 'o1', 't')", (NEW_ORG,))
    assert restore_window.export_org(migrate, backup, NEW_ORG, tmp_path) == ["kt.docs"]
    assert (tmp_path / "order.txt").read_text() == "kt.docs\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["kt.docs.csv", "order.txt"]
    # into a used directory, a file the new export does not list (a table now empty, an earlier org) would sit beside it: refused
    (tmp_path / "kt.cfg.csv").write_text(f"org_id,k,v\n{ORG_A},old,x\n")
    with pytest.raises(restore_window.Refused, match="not an empty directory"):
        restore_window.export_org(migrate, backup, NEW_ORG, tmp_path)
    assert (tmp_path / "kt.cfg.csv").read_text() == f"org_id,k,v\n{ORG_A},old,x\n"          # nothing it did not write is touched
    (tmp_path / "file").write_text("")
    with pytest.raises(restore_window.Refused, match="not an empty directory"):
        restore_window.export_org(migrate, backup, NEW_ORG, tmp_path / "file")
    assert restore_window.export_org(migrate, backup, NEW_ORG, tmp_path / "new" / "dir") == ["kt.docs"]


def test_a_destination_without_a_table_the_export_left_empty_loads_it_and_one_that_has_rows_is_refused(conns, tmp_path):
    """Exports from older builds list every org table, empty or not. A table this destination does not have is skipped while its file is
    empty and refused once it holds rows (migrate the destination first). A name the registry did not vouch for opens a file only when
    it is a plain schema.table name, and a listed file that is missing is refused, not a crash."""
    org_db, admin, migrate, backup = conns
    (tmp_path / "kt.docs.csv").write_text(f"org_id,id,title\n{NEW_ORG},u1,t\n")
    (tmp_path / "kt.gone.csv").write_text("org_id,id\n")
    (tmp_path / "kt.Gone.csv").write_text("org_id,id\n")
    restore_window.open_window(admin, migrate, backup, NEW_ORG, PASSWORD, hours=1)
    try:
        with as_restore(org_db) as r:
            for listed, refused in (("kt.Gone", "not a registered table"), ("kt.missing", "is missing")):
                (tmp_path / "order.txt").write_text(f"kt.docs\n{listed}\n")
                with pytest.raises(restore_window.Refused, match=refused):
                    restore_window.load_org(r, migrate, NEW_ORG, tmp_path, {"kt.docs"})
            (tmp_path / "order.txt").write_text("kt.docs\nkt.gone\n")
            (tmp_path / "kt.gone.csv").write_text(f"org_id,id\n{NEW_ORG},x\n")
            with pytest.raises(restore_window.Refused, match="not a registered table"):
                restore_window.load_org(r, migrate, NEW_ORG, tmp_path, {"kt.docs"})
            assert admin.execute("SELECT count(*) FROM kt.docs WHERE org_id = %s", (NEW_ORG,)).fetchone()[0] == 0
            (tmp_path / "kt.gone.csv").write_text("org_id,id\n")
            assert restore_window.load_org(r, migrate, NEW_ORG, tmp_path, {"kt.docs"}) == {"kt.docs": 1}
    finally:
        restore_window.close_window(admin, migrate, abandon=True)


def test_a_load_skips_the_graph_move_bookkeeping_an_older_export_holds(conns, tmp_path, capsys):
    """Older exports hold capture intents: keys in the exporting install's source store, which a copy here would re-read and find
    missing. No migration of this database makes them org data, so the load skips them, says so, and loads the rest."""
    org_db, admin, migrate, backup = conns
    (tmp_path / "kt.docs.csv").write_text(f"org_id,id,title\n{NEW_ORG},u1,t\n")
    (tmp_path / "migration.graph_capture.csv").write_text(f"org_id,seq,op,coll,key\n{NEW_ORG},7,N,records,r1\n")
    (tmp_path / "order.txt").write_text("migration.graph_capture\nmigration.graph_rollback_log\nkt.docs\n")      # its log file is gone too
    assert restore_window.org_in_files(tmp_path) == NEW_ORG
    restore_window.open_window(admin, migrate, backup, NEW_ORG, PASSWORD, hours=1)
    try:
        with as_restore(org_db) as r:
            assert restore_window.load_org(r, migrate, NEW_ORG, tmp_path, {r[0] for r in restore_window._org_tables(migrate)}) == {"kt.docs": 1}
        assert admin.execute("SELECT count(*) FROM migration.graph_capture WHERE org_id = %s", (NEW_ORG,)).fetchone()[0] == 0
        assert "skipped migration.graph_capture, migration.graph_rollback_log" in capsys.readouterr().err
    finally:
        restore_window.close_window(admin, migrate, abandon=True)


def test_a_load_without_org_refuses_a_missing_or_headless_file(tmp_path):
    """The org comes from the files before any connection opens: a missing order.txt or listed file, or one without a header naming
    org_id, is a refusal (exit 4), not a traceback. Quoted registered names stay valid there."""
    env = {"PYTHONPATH": str(BACKEND), "PATH": "/usr/bin:/bin"}                        # no database credentials at all

    def load():
        return subprocess.run([sys.executable, "-m", "db.restore_window", "load", "--dir", str(tmp_path)], env=env, capture_output=True, text=True)
    for order, files, refused in ((None, {}, "order.txt is missing"),
                                  ('kt.docs\nkt."se""rials"\n', {"kt.docs.csv": f"org_id,id\n{NEW_ORG},x\n"}, 'se""rials".csv is missing'),
                                  ("kt.docs\n", {"kt.docs.csv": ""}, "no header naming org_id"),
                                  ("kt.docs\n", {"kt.docs.csv": "id\nx\n"}, "no header naming org_id")):
        for p in tmp_path.iterdir():
            p.unlink()
        if order is not None:
            (tmp_path / "order.txt").write_text(order)
        for name, text in files.items():
            (tmp_path / name).write_text(text)
        r = load()
        assert r.returncode == restore_window.EXIT_REFUSED and refused in r.stderr, (refused, r.stderr)
    (tmp_path / 'kt."se""rials".csv').write_text(f"org_id,n\n{NEW_ORG},1\n")
    (tmp_path / "kt.docs.csv").write_text(f"org_id,id\n{NEW_ORG},x\n")
    (tmp_path / "order.txt").write_text('kt.docs\nkt."se""rials"\n')
    assert restore_window.org_in_files(tmp_path) == NEW_ORG
    for name, text, refused in (("kt.docs.csv", "", "no header naming org_id"), ("order.txt", "kt.docs\nkt.gone\n", "kt.gone.csv is missing")):
        (tmp_path / name).write_text(text)
        with pytest.raises(restore_window.Refused, match=refused):                     # the same checks when --org is given
            restore_window.load_org(None, None, NEW_ORG, tmp_path, {"kt.docs", 'kt."se""rials"'})
        (tmp_path / "kt.docs.csv").write_text(f"org_id,id\n{NEW_ORG},x\n")
