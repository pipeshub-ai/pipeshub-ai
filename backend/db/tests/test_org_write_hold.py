"""The write hold (kernel_0027): every org table and partition carries three restrictive policies, for every role, that ask
kernel.org_write_allowed(org, role) about each row an INSERT, UPDATE or DELETE writes. Here the function answers true and is inlined,
so nothing changes and nothing is called. An extra migration location may replace its body to hold one org's writes, for example while
that org is restored; these tests plant such a body as that location would, in a transaction they roll back.

The install's one org (A) has rows. A second org id (B) is only a string: a session bound to it, or a body that names it, never a row."""
from contextlib import contextmanager
from datetime import datetime, timezone

import psycopg
import pytest

from db import maintain
from db.lib import partitions

from .conftest import VETTED, _drop_roles, fresh_database, run_migrate
from .test_integration import MIGRATE, connect

pytestmark = pytest.mark.postgres

A, B = "a" * 24, "b" * 24
DB = "t_write_hold"
FN = "kernel.org_write_allowed(text,name)"
DEFAULT = "SELECT true"
HOLD_A = f"SELECT p_org IS DISTINCT FROM '{A}'"
BINDINGS = pytest.mark.parametrize("org", [A, B, None], ids=["bound-to-the-row-org", "bound-to-another-org", "unbound"])
SPACES = "retrieval.org_spaces"            # an org table the jobs role writes, with no triggers; retrieval.space_checks cascades from it
SEED = f"INSERT INTO {SPACES} (org_id, space_id, dim, role) VALUES (%s, 1, 8, 'active'), (%s, 2, 8, 'shadow')"
NODE = "INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES (%s, 'records', %s, '{}')"     # a partitioned org table
ERASE_A = f"SELECT p_org = '{A}'"
R119 = "119 vetted role has another policy on a table that requires the per-org predicate: "


@pytest.fixture(scope="module")
def hdb(cluster):
    """One database migrated to the heads for the module; each test works in a transaction it rolls back (test 11 adds leaves)."""
    fresh_database(cluster, DB, VETTED)
    r = run_migrate(cluster.url(DB, MIGRATE))
    assert r.returncode == 0, r.stdout + r.stderr
    yield cluster
    with cluster.admin() as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
        _drop_roles(admin)


@contextmanager
def tx(cluster):
    """A transaction as the superuser that is rolled back: what a test plants or writes in it is gone afterwards."""
    with connect(cluster, DB) as c, c.transaction(force_rollback=True):
        yield c


def as_(c, role: str, org: str | None = None) -> None:
    c.execute("RESET ROLE")
    c.execute("SELECT set_config('app.org_id', %s, false)", (org or "",))
    c.execute(f"SET ROLE {role}")


def plant(c, body: str, *, lang: str = "sql", extra: str = "") -> None:
    """What an extra migration location's run does: the owner replaces the body (same signature, so every policy keeps asking it)."""
    c.execute("RESET ROLE")
    assert c.execute("SELECT to_regprocedure(%s)", (FN,)).fetchone()[0] is not None, f"{FN} is missing"
    c.execute("SET ROLE pipeshub_owner")
    c.execute(f"CREATE OR REPLACE FUNCTION kernel.org_write_allowed(p_org text, p_role name) RETURNS boolean LANGUAGE {lang} STABLE {extra} "
              f"AS $fn$ {body} $fn$")
    c.execute("RESET ROLE")


def plant_erase(c, body: str) -> None:
    c.execute("RESET ROLE")
    c.execute("SET ROLE pipeshub_owner")
    c.execute("CREATE OR REPLACE FUNCTION kernel.org_erase_allows(p_org text) RETURNS boolean LANGUAGE sql STABLE "
              f"SET search_path = pg_catalog, kernel, pg_temp AS $fn$ {body} $fn$")
    c.execute("RESET ROLE")


@contextmanager
def refused(c, policy: str):
    """The statement fails on the named restrictive policy (a permissive refusal names no policy), and only its savepoint is lost."""
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match=f'row-level security policy "{policy}"'):
        with c.transaction():
            yield


def seed(c) -> None:
    c.execute("RESET ROLE")
    c.execute(SEED, (A, A))


def count(c, sql: str, *args) -> int:
    c.execute("RESET ROLE")
    return c.execute(sql, args).fetchone()[0]


def violations(c) -> list[tuple[str, str]]:
    c.execute("RESET ROLE")
    return [tuple(r) for r in c.execute("SELECT rule, object FROM kernel.rls_violations")]


def org_rels(c) -> list[str]:
    return [r for (r,) in c.execute(
        "SELECT x.rel::regclass::text FROM (SELECT g.rel FROM kernel.rls_registry g WHERE g.class IN ('org', 'lineage') UNION "
        "SELECT t.relid FROM kernel.rls_registry g, LATERAL pg_partition_tree(g.rel) t WHERE g.class IN ('org', 'lineage')) x ORDER BY 1")]


# 1 -----------------------------------------------------------------------------------------------------------------------------------
@BINDINGS
def test_a_hold_refuses_every_write_of_the_jobs_role_to_the_held_org(hdb, org):
    with tx(hdb) as c:
        seed(c)
        plant(c, HOLD_A)
        as_(c, "pipeshub_jobs", org)
        assert c.execute(f"DELETE FROM {SPACES} WHERE org_id = %s", (A,)).rowcount == 0
        assert c.execute(f"UPDATE {SPACES} SET role = 'retiring' WHERE org_id = %s", (A,)).rowcount == 0
        with refused(c, "org_hold_ins"):
            c.execute(f"INSERT INTO {SPACES} (org_id, space_id, dim, role) VALUES (%s, 3, 8, 'active')", (A,))
        with refused(c, "org_hold_ins"):         # MERGE, the fourth write path
            c.execute(f"MERGE INTO {SPACES} t USING (VALUES (%s, 3::smallint)) s(o, i) ON t.org_id = s.o AND t.space_id = s.i "
                      "WHEN NOT MATCHED THEN INSERT (org_id, space_id, dim, role) VALUES (s.o, s.i, 8, 'active')", (A,))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):      # a MERGE that would update a held row fails rather than skip it
            with c.transaction():
                c.execute(f"MERGE INTO {SPACES} t USING (VALUES (%s, 1::smallint)) s(o, i) ON t.org_id = s.o AND t.space_id = s.i "
                          "WHEN MATCHED THEN UPDATE SET role = 'retiring'", (A,))
        assert count(c, f"SELECT count(*) FROM {SPACES} WHERE org_id = %s AND role <> 'retiring'", A) == 2
        plant(c, DEFAULT)                        # the default admits every write
        as_(c, "pipeshub_jobs", org)
        assert c.execute(f"UPDATE {SPACES} SET role = 'retiring' WHERE org_id = %s", (A,)).rowcount == 2
        c.execute(f"INSERT INTO {SPACES} (org_id, space_id, dim, role) VALUES (%s, 3, 8, 'active')", (A,))
        assert c.execute(f"DELETE FROM {SPACES} WHERE org_id = %s", (A,)).rowcount == 3


def test_a_hold_refuses_an_insert_routed_through_a_partitioned_root(hdb):
    with tx(hdb) as c:
        plant(c, HOLD_A)
        as_(c, "pipeshub_connectors", A)
        with refused(c, "org_hold_ins"):
            c.execute(NODE, (A, "held"))
        plant(c, DEFAULT)
        as_(c, "pipeshub_connectors", A)
        c.execute(NODE, (A, "kept"))
        assert count(c, "SELECT count(*) FROM graph.nodes WHERE org_id = %s AND id = 'kept'", A) == 1


# 2 -----------------------------------------------------------------------------------------------------------------------------------
def test_a_hold_refuses_a_vetted_writer_of_the_held_org(hdb):
    """A vetted writer is SECURITY DEFINER: the hold judges it as its owner, and asks about the row it writes. Bound to the row's org
    only: the writer writes the bound org's rows, so a session bound to another org would write that org, not the held one."""
    with tx(hdb) as c:
        plant(c, HOLD_A)
        as_(c, "pipeshub_connectors", A)
        with refused(c, "org_hold_ins"):
            c.execute("SELECT kg.w_analyze_request(5)")
        plant(c, DEFAULT)
        as_(c, "pipeshub_connectors", A)
        assert c.execute("SELECT kg.w_analyze_request(5)").fetchone()[0] is True
        assert count(c, "SELECT count(*) FROM kg.analyze_requests WHERE org_id = %s", A) == 1


# 3 -----------------------------------------------------------------------------------------------------------------------------------
@BINDINGS
def test_the_owner_erases_an_org_only_when_the_hold_admits_it_too(hdb, org):
    """org_erase (permissive) and the hold (restrictive) must both admit a row: the erase rule alone is not enough."""
    with tx(hdb) as c:
        seed(c)
        plant_erase(c, ERASE_A)
        plant(c, HOLD_A)
        as_(c, "pipeshub_owner", org)
        assert c.execute(f"DELETE FROM {SPACES} WHERE org_id = %s", (A,)).rowcount == 0
        plant(c, f"{HOLD_A} OR p_role = 'pipeshub_owner'")
        as_(c, "pipeshub_owner", org)
        assert c.execute(f"DELETE FROM {SPACES} WHERE org_id = %s", (A,)).rowcount == 2


# 4 -----------------------------------------------------------------------------------------------------------------------------------
@BINDINGS
def test_the_hold_judges_the_current_role_so_a_restore_login_must_set_its_role(hdb, org):
    """The role argument is current_user, not the login: a member login of pipeshub_restore is refused until it sets that role, and then
    the restore triggers see pipeshub_restore and log nothing."""
    with tx(hdb) as c:
        c.execute("INSERT INTO kernel.restore_window (org, until) VALUES (%s, now() + interval '1 hour')", (A,))
        c.execute("CREATE ROLE owh_restorer LOGIN IN ROLE pipeshub_restore")
        plant(c, f"{HOLD_A} OR p_role = 'pipeshub_restore'")
        as_(c, "owh_restorer", org)
        with refused(c, "org_hold_ins"):
            c.execute(NODE, (A, "r1"))
        c.execute("SET ROLE pipeshub_restore")
        c.execute(NODE, (A, "r1"))
        assert count(c, "SELECT count(*) FROM graph.nodes WHERE org_id = %s AND id = 'r1'", A) == 1
        assert count(c, "SELECT count(*) FROM graph.stats_changes WHERE org_id = %s", A) == 0


# 5 -----------------------------------------------------------------------------------------------------------------------------------
def _writes(c) -> None:
    """Writes of every kind of writer, bound and unbound: the app role, the jobs role, a vetted writer and the owner."""
    seed(c)
    as_(c, "pipeshub_connectors", A)
    c.execute(NODE, (A, "n1"))
    c.execute("UPDATE graph.nodes SET doc = '{\"x\": 1}' WHERE id = 'n1'")
    c.execute("DELETE FROM graph.nodes WHERE id = 'n1'")
    c.execute("SELECT kg.w_analyze_request(5)")
    for org in (A, None):
        as_(c, "pipeshub_jobs", org)
        c.execute(f"UPDATE {SPACES} SET role = 'retiring' WHERE org_id = %s", (A,))
        c.execute(f"INSERT INTO {SPACES} (org_id, space_id, dim, role) VALUES (%s, 3, 8, 'active') ON CONFLICT (org_id, space_id) DO UPDATE SET dim = 8", (A,))
        c.execute(f"SELECT 1 FROM {SPACES} WHERE org_id = %s FOR UPDATE", (A,))
    as_(c, "pipeshub_owner", None)
    c.execute(f"DELETE FROM {SPACES} WHERE org_id = %s", (A,))
    c.execute("RESET ROLE")


def _calls(c) -> int:
    c.execute("RESET ROLE")
    row = c.execute("SELECT calls FROM pg_stat_xact_user_functions WHERE funcid = to_regprocedure(%s)", (FN,)).fetchone()
    return row[0] if row else 0


def test_the_default_body_is_inlined_and_never_called(hdb):
    """track_functions counts calls of a function that runs; an inlined body is not one. The control (the same body with a SET
    clause, which stops inlining) shows that the probe sees calls."""
    with tx(hdb) as c:
        assert c.execute("SELECT prosrc, proconfig, prosecdef, provolatile FROM pg_proc WHERE oid = to_regprocedure(%s)", (FN,)).fetchone() \
            == (" SELECT true ", None, False, "s")
        c.execute("SET LOCAL track_functions = 'all'")
        plant_erase(c, ERASE_A)
        _writes(c)
        assert _calls(c) == 0
        for org in (A, None):                    # no hold left in the plan: no InitPlan, no filter that names the function
            as_(c, "pipeshub_jobs", org)
            for stmt in (f"UPDATE {SPACES} SET role = 'retiring' WHERE org_id = '{A}'", f"DELETE FROM {SPACES} WHERE org_id = '{A}'"):
                plan = "\n".join(r[0] for r in c.execute(f"EXPLAIN (VERBOSE) {stmt}"))
                assert "InitPlan" not in plan and "org_write_allowed" not in plan and "SubPlan" not in plan, plan
        plant(c, DEFAULT, extra="SET search_path = pg_catalog, pg_temp")
        _writes(c)
        assert _calls(c) > 0


# 6 -----------------------------------------------------------------------------------------------------------------------------------
@BINDINGS
def test_a_hold_leaves_plain_reads_and_hides_the_held_rows_from_locking_reads(hdb, org):
    with tx(hdb) as c:
        seed(c)
        plant(c, HOLD_A)
        as_(c, "pipeshub_jobs", org)
        assert c.execute(f"SELECT count(*) FROM {SPACES} WHERE org_id = %s", (A,)).fetchone()[0] == 2
        for lock in ("UPDATE", "NO KEY UPDATE", "SHARE", "KEY SHARE"):
            assert c.execute(f"SELECT * FROM {SPACES} WHERE org_id = %s FOR {lock}", (A,)).fetchall() == [], lock


def test_a_hold_hides_the_held_rows_from_the_app_roles_locking_reads(hdb):
    with tx(hdb) as c:
        c.execute(NODE, (A, "n1"))
        plant(c, HOLD_A)
        as_(c, "pipeshub_connectors", A)
        assert c.execute("SELECT count(*) FROM graph.nodes WHERE id = 'n1'").fetchone()[0] == 1
        assert c.execute("SELECT id FROM graph.nodes WHERE id = 'n1' FOR UPDATE").fetchall() == []


# 7 -----------------------------------------------------------------------------------------------------------------------------------
@BINDINGS
def test_a_hold_refuses_an_upsert_over_a_held_row(hdb, org):
    with tx(hdb) as c:
        seed(c)
        plant(c, HOLD_A)
        as_(c, "pipeshub_jobs", org)
        with refused(c, "org_hold_ins"):
            c.execute(f"INSERT INTO {SPACES} (org_id, space_id, dim, role) VALUES (%s, 1, 8, 'active') "
                      "ON CONFLICT (org_id, space_id) DO UPDATE SET role = 'retiring'", (A,))


# 8 -----------------------------------------------------------------------------------------------------------------------------------
@BINDINGS
def test_a_hold_refuses_an_update_that_gives_a_row_the_held_org(hdb, org):
    with tx(hdb) as c:
        seed(c)
        plant(c, f"SELECT p_org IS DISTINCT FROM '{B}'")
        as_(c, "pipeshub_jobs", org)
        with refused(c, "org_hold_upd"):
            c.execute(f"UPDATE {SPACES} SET org_id = %s WHERE org_id = %s AND space_id = 1", (B, A))
        assert count(c, f"SELECT count(*) FROM {SPACES} WHERE org_id = %s", A) == 2


# 9 -----------------------------------------------------------------------------------------------------------------------------------
def test_check_143_reports_an_org_relation_whose_hold_policies_are_missing_or_changed(hdb):
    with tx(hdb) as c:
        leaf = c.execute("SELECT relid::regclass::text FROM pg_partition_tree('graph.nodes') WHERE isleaf ORDER BY 1 LIMIT 1").fetchone()[0]
        c.execute("DROP POLICY org_hold_del ON graph.edges")
        c.execute("ALTER POLICY org_hold_upd ON content.documents TO pipeshub_node")
        c.execute(f"DROP POLICY org_hold_ins ON {leaf}")
        c.execute("ALTER POLICY org_hold_del ON identity.users USING (true)")            # the tamper that would lift the hold silently
        c.execute(f"ALTER POLICY org_hold_ins ON {SPACES} WITH CHECK (true)")
        found = violations(c)
        rule = "143 org write hold policies are missing or differ"
        assert sorted(o for r, o in found if r == rule) == sorted(["graph.edges", "content.documents", leaf, "identity.users", SPACES]), found
        assert ("04 unexpected policy org_hold_upd", "content.documents") in found


# 10 ----------------------------------------------------------------------------------------------------------------------------------
def test_check_144_reports_the_function_not_executable_by_every_role(hdb):
    with tx(hdb) as c:
        seed(c)
        c.execute(f"REVOKE EXECUTE ON FUNCTION {FN} FROM PUBLIC")
        assert ("144 org write hold function is missing or not executable by PUBLIC", FN) in violations(c)
        as_(c, "pipeshub_jobs", A)
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="permission denied for function org_write_allowed"):
            with c.transaction():
                c.execute(f"DELETE FROM {SPACES} WHERE org_id = %s", (A,))


# 11 ----------------------------------------------------------------------------------------------------------------------------------
def test_every_org_relation_and_a_new_leaf_carry_the_hold_and_the_catalog_is_clean(hdb):
    created, blocked = maintain._owner_pass(hdb.url(DB, MIGRATE), lambda o: partitions.ensure_months(
        o, "mail_log", ahead=1, now=datetime(2020, 2, 10, tzinfo=timezone.utc)))
    assert created == ["platform.mail_log_y2020m01", "platform.mail_log_y2020m02", "platform.mail_log_y2020m03"] and blocked == []
    with tx(hdb) as c:
        rels = org_rels(c)
        assert set(created) <= set(rels)
        assert [r for r in rels if not c.execute("SELECT kernel._org_hold_policies_ok(%s::regclass)", (r,)).fetchone()[0]] == []
        assert violations(c) == []


# 12 ----------------------------------------------------------------------------------------------------------------------------------
@BINDINGS
def test_a_hold_keeps_the_children_a_parent_delete_would_cascade_to(hdb, org):
    """FK actions bypass row security, so a held parent must not be deleted at all: the hold refuses the parent row, and the cascade
    never runs. That holds because every FK between org tables leads with org_id (check 08), so a child is always the parent's org."""
    with tx(hdb) as c:
        fk = c.execute("SELECT a.attname FROM pg_constraint k JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = k.conkey[1] "
                       "WHERE k.conrelid = 'retrieval.space_checks'::regclass AND k.contype = 'f' AND k.confdeltype = 'c'").fetchall()
        assert fk == [("org_id",)]
        seed(c)
        c.execute("INSERT INTO retrieval.space_checks (org_id, space_id) VALUES (%s, 1), (%s, 2)", (A, A))
        plant(c, HOLD_A)
        as_(c, "pipeshub_jobs", org)
        assert c.execute(f"DELETE FROM {SPACES} WHERE org_id = %s", (A,)).rowcount == 0
        assert count(c, "SELECT count(*) FROM retrieval.space_checks WHERE org_id = %s", A) == 2
        plant(c, DEFAULT)
        as_(c, "pipeshub_jobs", org)
        assert c.execute(f"DELETE FROM {SPACES} WHERE org_id = %s", (A,)).rowcount == 2
        assert count(c, "SELECT count(*) FROM retrieval.space_checks WHERE org_id = %s", A) == 0


# 13 ----------------------------------------------------------------------------------------------------------------------------------
def test_check_119_accepts_only_the_exact_hold_policies_on_a_table_that_requires_the_per_org_predicate(hdb):
    """A restrictive policy can only narrow what the vetted role reaches, so the hold's three are accepted there by name and shape; any
    other PUBLIC policy, even one named like them, is still reported."""
    with tx(hdb) as c:
        rel = "kg.analyze_requests"
        assert c.execute("SELECT kernel._org_hold_policies_ok(%s::regclass)", (rel,)).fetchone()[0] is True
        assert [v for v in violations(c) if v[1] == rel] == []
        component = "SELECT rule FROM kernel.org_policy_violations WHERE object = %s"      # the view the vetted pin tests read alone
        assert c.execute(component, (rel,)).fetchall() == []
        c.execute(f"CREATE POLICY org_hold_x ON {rel} USING (true) WITH CHECK (true)")
        found = violations(c)
        assert (R119 + "org_hold_x", rel) in found and ("04 unexpected policy org_hold_x", rel) in found, found
        assert c.execute(component, (rel,)).fetchall() == [(R119 + "org_hold_x",)]


# with the stored form that folds to one call per statement for a bound session, a body is asked once with no org by an unbound one
def test_a_replacement_body_is_asked_with_no_org_by_an_unbound_statement(hdb):
    """The body's contract: it must answer for a NULL org. A body that raises on one shows the unbound statement asks it."""
    with tx(hdb) as c:
        seed(c)
        plant(c, "BEGIN IF p_org IS NULL THEN RAISE EXCEPTION 'asked with no org'; END IF; RETURN true; END", lang="plpgsql")
        as_(c, "pipeshub_jobs", A)
        assert c.execute(f"UPDATE {SPACES} SET role = 'retiring' WHERE org_id = %s", (A,)).rowcount == 2
        as_(c, "pipeshub_jobs", None)
        with pytest.raises(psycopg.errors.RaiseException, match="asked with no org"):
            with c.transaction():
                c.execute(f"UPDATE {SPACES} SET role = 'active' WHERE org_id = %s", (A,))


# 14 (last: it migrates the module's database down and up again) ----------------------------------------------------------------------
def test_the_downgrade_removes_the_hold_and_the_database_migrates_again(hdb):
    url = hdb.url(DB, MIGRATE)
    r = run_migrate(url, "downgrade", "kernel_0026", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout + r.stderr
    with tx(hdb) as c:
        assert c.execute("SELECT count(*) FROM pg_policy WHERE polname IN ('org_hold_ins', 'org_hold_upd', 'org_hold_del')").fetchone()[0] == 0
        assert c.execute("SELECT to_regprocedure(%s), to_regprocedure('kernel._org_hold_policies_ok(regclass)')", (FN,)).fetchone() == (None, None)
        assert "org_hold" not in c.execute("SELECT prosrc FROM pg_proc WHERE oid = 'kernel._secure_rel'::regproc").fetchone()[0]
        assert violations(c) == []
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout + r.stderr
    with tx(hdb) as c:
        assert [r for r in org_rels(c) if not c.execute("SELECT kernel._org_hold_policies_ok(%s::regclass)", (r,)).fetchone()[0]] == []
