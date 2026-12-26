"""A managed PostgreSQL: the administrator the platform hands out is not a superuser. It can create roles and databases (CREATEROLE,
CREATEDB), owns the database, and the platform's own superuser installs the allow-listed extensions. The role bootstrap and the
migration run with it, and the catalog and surface checks accept it as the bootstrap administrator, as they accept the superuser:
on PostgreSQL 16 and later it holds ADMIN (without INHERIT or SET) on every role it created. Nothing is relaxed for any other role,
and an owner that also holds an attribute reaching around row security is not the administrator."""
import contextlib
import textwrap

import psycopg
import pytest
from psycopg import sql

from db import bootstrap_roles, lint, surface

from .conftest import (
    EXTENSIONS,
    MANAGED_EXTENSIONS,
    VETTED,
    _drop_roles,
    fresh_database,
    managed_admin_problems,
    run_migrate,
)

pytestmark = pytest.mark.postgres
ADMIN = "platform_admin"
DB = "t_managed_admin"
ADMIN_ATTRS = "LOGIN CREATEROLE CREATEDB NOSUPERUSER NOBYPASSRLS"
PROBES = ("probe_actor", "probe_provider_admin", "platform_admin extra", "platform_admin login=x")


def _ident(name: str) -> sql.Composable:
    return sql.Identifier(name)


@contextlib.contextmanager
def _managed(cluster, admin: str = ADMIN, attrs: str = ADMIN_ATTRS):
    """A database owned by ``admin`` (``attrs``), bootstrapped by it; the platform's superuser installs the extensions."""
    def clean(su) -> None:
        su.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
        _drop_roles(su)
        for r in (*PROBES, admin):
            su.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(_ident(r)))

    with cluster.admin() as su:
        clean(su)
        su.execute(sql.SQL("CREATE ROLE {} " + attrs).format(_ident(admin)))
        su.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(_ident(DB), _ident(admin)))
    try:
        with psycopg.connect(host="127.0.0.1", port=cluster.port, user=admin, dbname=DB, autocommit=True) as c:
            bootstrap_roles.bootstrap(c, VETTED)
        with cluster.admin(DB) as su:  # the platform's extension step: the allow-listed extensions, in the layout's schema
            su.execute("CREATE SCHEMA IF NOT EXISTS ext AUTHORIZATION pipeshub_owner")
            for e in EXTENSIONS:
                su.execute(f"CREATE EXTENSION IF NOT EXISTS {e} WITH SCHEMA ext")
        yield cluster, DB
    finally:
        with cluster.admin() as su:
            clean(su)


@pytest.fixture
def managed(cluster):
    with _managed(cluster) as m:
        yield m


def _migrate(cluster, name):
    return run_migrate(cluster.url(name, "pipeshub_migrate"))


def _violations(cluster, name):
    with cluster.admin(name) as c:
        return [tuple(r) for r in c.execute("SELECT rule, object FROM kernel.rls_violations ORDER BY 1, 2")] + surface.violations(c)


def test_a_non_superuser_administrator_bootstraps_and_migrates_with_every_check_passing(managed):
    cluster, name = managed
    with cluster.admin(name) as c:
        assert c.execute(f"SELECT rolsuper FROM pg_roles WHERE rolname = '{ADMIN}'").fetchone()[0] is False
        if cluster.major >= 16:  # the implicit grants this test is about
            assert c.execute(f"SELECT count(*) FROM pg_auth_members WHERE member = '{ADMIN}'::regrole AND admin_option").fetchone()[0] > 0
    r = _migrate(cluster, name)
    assert r.returncode == 0, r.stdout
    assert _violations(cluster, name) == []
    with cluster.admin(name) as c:  # the large-object functions belong to the platform's superuser: a warning, not a failure
        assert c.execute("SELECT count(*) FROM kernel.rls_warnings").fetchone()[0] > 0


def test_an_extension_the_service_installed_first_stands_for_the_one_the_migrations_create(cluster):
    """Where only the service's administrator may create extensions it installs btree_gin too; the migrations leave it in place."""
    with _managed(cluster) as (c, name):
        with c.admin(name) as su:                  # the service's own CREATE on the layout's schema, for its extension step only
            su.execute(f"GRANT CREATE ON SCHEMA ext TO {ADMIN}")
        with psycopg.connect(host="127.0.0.1", port=c.port, user=ADMIN, dbname=name, autocommit=True) as a:
            a.execute("CREATE EXTENSION btree_gin WITH SCHEMA ext")       # trusted: the database's owner may create it
        with c.admin(name) as su:
            su.execute(f"REVOKE CREATE ON SCHEMA ext FROM {ADMIN}")
            assert su.execute("SELECT extowner::regrole::text FROM pg_extension WHERE extname = 'btree_gin'").fetchone()[0] == ADMIN
        r = _migrate(c, name)
        assert r.returncode == 0, r.stdout
        assert _violations(c, name) == []


def test_without_a_managed_administrator_an_extension_the_migrations_did_not_create_is_reported(cluster):
    name = "t_ext_owner"
    fresh_database(cluster, name, VETTED)
    try:
        with cluster.admin(name) as su:
            su.execute("CREATE EXTENSION btree_gin WITH SCHEMA ext")
        r = _migrate(cluster, name)
        assert r.returncode == 4, r.stdout                                 # the surface check: the whole run rolls back
        assert f"('50 surface: unexpected', 'extension btree_gin schema=ext owner={surface.BOOTSTRAP_SUPERUSER}')" in r.stdout, r.stdout
    finally:
        with cluster.admin() as su:
            su.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            _drop_roles(su)


# Names that a pattern, a quoting rule or a token substitution could get wrong: '_' is a LIKE wildcard ('pipeshubx_admin' matched
# 'pipeshub_%'); a name that needs quoting; 'bootstrap' occurs in the superuser's token and 'owner' is a field label and a column;
# names that hold the separators and field labels of the surface lines; and names equal to a language, a schema, a table or a column
# the surface lines name. The surface of each must be exactly the superuser bootstrap's (the committed snapshot).
ADVERSARIAL = ["pipeshubx_admin", "Platform Admin", "bootstrap", "owner", "X login=true", "Platform default=Admin", "a,b", '"q"',
               "trailing ",
               # words of the surface lines themselves: languages, schemas, a table and a column, a superuser-like name
               # ("public" cannot be a role name: PostgreSQL reserves it, so a schema name stands in for it)
               "plpgsql", "c", "sql", "internal", "information_schema", "kernel", "ext", "settings", "postgresql"]


@pytest.mark.parametrize("admin", ADVERSARIAL)
def test_any_administrator_name_passes_and_hides_no_other_role(cluster, admin):
    """Each name is accepted as the administrator, and a role whose name extends it (as the role line renders it, then
    ' login=x') is still compared: no other role's line is ever left out with the administrator's."""
    with _managed(cluster, admin) as (c, name):
        r = _migrate(c, name)
        assert r.returncode == 0, r.stdout
        assert _violations(c, name) == []
        other = f"{admin} login=x"
        with c.admin() as su:
            su.execute(sql.SQL("CREATE ROLE {} LOGIN").format(_ident(other)))
            rendered = su.execute("SELECT quote_ident(%s)", (other,)).fetchone()[0]
        try:
            found = {v[1] for v in _violations(c, name) if v[0] == "50 surface: unexpected"}
            assert any(x.startswith(f"role {rendered} login=true ") for x in found), found
        finally:
            with c.admin() as su:
                su.execute(sql.SQL("DROP ROLE {}").format(_ident(other)))


def test_the_administrator_may_hold_a_role_of_the_platforms_own(managed):
    """A managed service's administrator is usually a member of the service's own administrative role (inherited); that role is
    not ours and holds nothing of ours, so it is the platform's business, as a superuser's memberships are."""
    cluster, name = managed
    with cluster.admin() as su:
        su.execute(f"CREATE ROLE probe_provider_admin NOLOGIN; GRANT probe_provider_admin TO {ADMIN}")
    r = _migrate(cluster, name)
    assert r.returncode == 0, r.stdout
    assert _violations(cluster, name) == []


@pytest.mark.parametrize(("plant", "rule"), [
    # any other role that can reach the administrator is an actor and holds what the administrator holds
    (f"CREATE ROLE probe_actor LOGIN; GRANT {ADMIN} TO probe_actor", "13 CREATE on database for app actor/PUBLIC"),
    # the administrator may hold our roles only with ADMIN: with INHERIT or SET it acts with an application role's privileges
    (f"GRANT pipeshub_query TO {ADMIN} WITH INHERIT TRUE", "37 bootstrap administrator holds an application role"),
    (f"GRANT pipeshub_owner TO {ADMIN} WITH SET TRUE", "37 bootstrap administrator holds an application role"),
    # only PUBLIC's access to the large-object functions is the platform's: a grant to one of ours is still check 43
    ("GRANT EXECUTE ON FUNCTION pg_catalog.lo_create(oid) TO pipeshub_query", "43 role can use large object function lo_create(oid)"),
])
def test_the_administrator_is_still_checked_where_it_meets_the_application(managed, plant, rule):
    cluster, name = managed
    assert _migrate(cluster, name).returncode == 0
    with cluster.admin(name) as su:
        su.execute(plant)
    found = _violations(cluster, name)
    assert [v for v in found if v[0].startswith(rule)], found


@pytest.mark.parametrize(("attrs", "violation"), [
    # REPLICATION reaches around row security (BYPASSRLS is check 22 already): such an owner stays an actor, and check 41 reports it
    (ADMIN_ATTRS + " REPLICATION", ("41 role holds REPLICATION", ADMIN)),
    # the administrator has both CREATEROLE and CREATEDB: an owner with CREATEROLE alone is not one
    ("LOGIN CREATEROLE NOCREATEDB NOSUPERUSER NOBYPASSRLS", ("41 role holds CREATEROLE", ADMIN)),
])
def test_an_owner_that_is_not_the_documented_administrator_stays_checked(cluster, attrs, violation):
    with _managed(cluster, ADMIN, attrs) as (c, name):
        r = _migrate(c, name)  # the failed check rolls the upgrade back: what it found is in its output
        assert r.returncode != 0 and f"VIOLATION {violation!r}" in r.stdout, r.stdout


def test_a_createrole_role_that_does_not_own_the_database_is_not_an_administrator(managed):
    cluster, name = managed
    assert _migrate(cluster, name).returncode == 0
    with cluster.admin() as su:
        su.execute("CREATE ROLE pipeshub_extra_admin_probe LOGIN CREATEROLE")
    try:
        assert ("41 role holds CREATEROLE", "pipeshub_extra_admin_probe") in _violations(cluster, name)
    finally:
        with cluster.admin() as su:
            su.execute("DROP ROLE pipeshub_extra_admin_probe")


def test_a_role_the_administrator_only_created_is_still_in_the_surface(managed):
    """Holding ADMIN on a role is what creating it gives; that role is not the platform's, and a new one is reviewed."""
    cluster, name = managed
    assert _migrate(cluster, name).returncode == 0
    with psycopg.connect(host="127.0.0.1", port=cluster.port, user=ADMIN, dbname=name, autocommit=True) as c:
        c.execute("CREATE ROLE probe_actor LOGIN")
    found = _violations(cluster, name)
    assert [v for v in found if v[0] == "50 surface: unexpected" and v[1].startswith("role probe_actor ")], found


def test_an_owner_that_cannot_log_in_is_not_the_administrator(managed):
    cluster, name = managed
    assert _migrate(cluster, name).returncode == 0
    with cluster.admin() as su:
        su.execute(f"ALTER ROLE {ADMIN} NOLOGIN")
    assert ("41 role holds CREATEROLE", ADMIN) in _violations(cluster, name)


@pytest.mark.parametrize("other", ["platform_admin extra", "platform_admin login=x"])
def test_a_role_whose_name_extends_the_administrators_is_still_in_the_surface(managed, other):
    cluster, name = managed
    assert _migrate(cluster, name).returncode == 0
    with psycopg.connect(host="127.0.0.1", port=cluster.port, user=ADMIN, dbname=name, autocommit=True) as c:
        c.execute(sql.SQL("CREATE ROLE {} LOGIN").format(_ident(other)))
        rendered = c.execute("SELECT quote_ident(%s)", (other,)).fetchone()[0]
    try:
        found = _violations(cluster, name)
        assert [v for v in found if v[0] == "50 surface: unexpected" and v[1].startswith(f"role {rendered} login=true ")], found
    finally:
        with cluster.admin() as su:
            su.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(_ident(other)))


@pytest.mark.parametrize("attrs", ["LOGIN", "NOLOGIN CREATEDB"])
def test_a_held_role_that_can_log_in_or_holds_an_attribute_is_still_in_the_surface(managed, attrs):
    """Only a NOLOGIN group with none of the attributes checks 22 and 41 report is the platform's: nothing else reports a login the
    administrator holds."""
    cluster, name = managed
    assert _migrate(cluster, name).returncode == 0
    with cluster.admin() as su:
        su.execute(f"CREATE ROLE probe_actor {attrs}; GRANT probe_actor TO {ADMIN} WITH INHERIT TRUE")
    found = {v[1] for v in _violations(cluster, name) if v[0] == "50 surface: unexpected"}
    assert any(x.startswith("role probe_actor login=") for x in found), found
    assert any(x.startswith(f"member {surface.BOOTSTRAP_SUPERUSER} -> probe_actor ") for x in found), found


def test_the_lint_knows_every_superuser_only_setting_of_the_server(cluster):
    """db.lint refuses a revision that sets one of these; a new PostgreSQL release that adds one fails here until the lint lists it."""
    with cluster.admin() as c:
        server = {n for (n,) in c.execute("SELECT name FROM pg_settings WHERE context = 'superuser'")}
    assert {n for n in server if n not in lint.SUPERUSER_SETTINGS and not n.startswith(lint._SUPERUSER_PREFIXES)} == set()


@pytest.mark.parametrize("attrs,grant,problem", [
    ("LOGIN CREATEROLE CREATEDB SUPERUSER", "", "SUPERUSER"), ("LOGIN CREATEROLE CREATEDB BYPASSRLS", "", "BYPASSRLS"),
    ("LOGIN CREATEROLE CREATEDB REPLICATION", "", "REPLICATION"), ("LOGIN CREATEDB", "", "no CREATEROLE"),
    ("LOGIN CREATEROLE CREATEDB", "probe_actor", "member of probe_actor"),
    ("LOGIN CREATEROLE CREATEDB", "pg_execute_server_program", "member of pg_execute_server_program"),   # predefined, and no service gives it
])
def test_the_managed_profile_refuses_an_administrator_no_managed_service_hands_out(cluster, attrs, grant, problem):
    """The CI job's MIGRATE_TEST_MANAGED_ADMIN must be what a managed service gives: the check that guards it, on planted roles."""
    with cluster.admin() as su:
        for r in ("probe_provider_admin", "probe_actor"):
            su.execute(f"DROP ROLE IF EXISTS {r}")
        su.execute("CREATE ROLE probe_actor NOLOGIN")
        try:
            su.execute(f"CREATE ROLE probe_provider_admin {attrs} IN ROLE pg_monitor")
            if grant:
                su.execute(f"GRANT {grant} TO probe_provider_admin")
            assert problem in managed_admin_problems(su, "probe_provider_admin")
            su.execute("DROP ROLE probe_provider_admin")
            su.execute("CREATE ROLE probe_provider_admin LOGIN CREATEROLE CREATEDB NOSUPERUSER NOBYPASSRLS IN ROLE pg_monitor, pg_signal_backend")
            assert managed_admin_problems(su, "probe_provider_admin") == []
        finally:
            su.execute("DROP ROLE IF EXISTS probe_provider_admin")
            su.execute("DROP ROLE probe_actor")


def test_the_profile_check_reads_the_exact_role_name_and_accepts_only_a_creators_admin_grant(cluster):
    """A name in mixed case is that role, not its lower-case spelling; the ADMIN-only grant a role's creator holds (left by a bootstrap
    that stopped before its clean-up) is accepted, and a grant it can act through is not."""
    name = "Probe_Provider_Admin"
    with cluster.admin() as su:
        su.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(_ident(name)))
        su.execute("DROP ROLE IF EXISTS probe_actor")
        su.execute(sql.SQL("CREATE ROLE {} LOGIN CREATEROLE CREATEDB IN ROLE pg_monitor").format(_ident(name)))
        try:
            assert managed_admin_problems(su, name) == []
            su.execute(sql.SQL("SET ROLE {}").format(_ident(name)))
            su.execute("CREATE ROLE probe_actor NOLOGIN")                  # its creator holds ADMIN on it, without INHERIT or SET
            su.execute("RESET ROLE")
            assert managed_admin_problems(su, name) == []
            su.execute(sql.SQL("GRANT probe_actor TO {} WITH INHERIT TRUE").format(_ident(name)))
            assert managed_admin_problems(su, name) == ["member of probe_actor"]
        finally:
            su.execute("RESET ROLE")
            su.execute("DROP ROLE IF EXISTS probe_actor")
            su.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(_ident(name)))


# Each needs a superuser: a migration must fail where none exists, and db.lint must refuse it before it gets there.
NEEDS_SUPERUSER = [
    "SET session_replication_role = replica",
    "CREATE EXTENSION IF NOT EXISTS pg_stat_statements",
    "CREATE FUNCTION kernel.p_evt() RETURNS event_trigger LANGUAGE plpgsql AS $$ BEGIN END $$; "
    "CREATE EVENT TRIGGER p_evt ON ddl_command_end EXECUTE FUNCTION kernel.p_evt()",
    "ALTER ROLE pipeshub_jobs BYPASSRLS",
]


@pytest.mark.parametrize("plant", NEEDS_SUPERUSER)
def test_a_revision_that_needs_a_superuser_fails_the_lint_and_the_migration(managed, tmp_path, plant):
    cluster, name = managed
    d = tmp_path / "plant"
    d.mkdir()
    (d / "0001_plant.py").write_text(textwrap.dedent('''
        from db.lib.run_sql import run_sql
        revision = "plant_0001"
        down_revision = None
        branch_labels = ("plant",)
        depends_on = "kernel_0010"
        older_code_compatible = "a probe revision that never ships"
        def upgrade():
            run_sql(__file__)
        def downgrade():
            pass
    '''))
    (d / "0001_plant.sql").write_text(plant + ";\n")
    assert lint.main([str(d / "0001_plant.sql")]) == 1
    edition = tmp_path / "edition.py"
    edition.write_text(f"EXTRA_MIGRATION_LOCATIONS = {[str(d)]!r}\n")
    r = run_migrate(cluster.url(name, "pipeshub_migrate"), PIPESHUB_EDITION_FILE=str(edition), PG_MIGRATE_SURFACE_CHECK="skip")
    assert r.returncode == 1, r.stdout + r.stderr


def test_known_gap_an_administrator_that_holds_bypassrls_fails_the_catalog_check(cluster):
    """Azure Database for PostgreSQL 16 and later hands out an administrator that holds BYPASSRLS (only the platform's superuser can
    remove it) and is a member of the platform's NOLOGIN azure_pg_admin. The catalog check does not accept such an administrator
    yet: it is not kernel.bootstrap_admin(), so the migration's check reports it. When the check learns to accept it, this test fails
    and is replaced by the regression test of that change."""
    with cluster.admin() as su:
        made = su.execute("SELECT 1 FROM pg_roles WHERE rolname = 'azure_pg_admin'").fetchone() is None
        if made:
            su.execute("CREATE ROLE azure_pg_admin NOLOGIN")
    try:
        with _managed(cluster, ADMIN, "LOGIN CREATEROLE CREATEDB NOSUPERUSER BYPASSRLS IN ROLE azure_pg_admin") as (c, name):
            r = _migrate(c, name)
            assert r.returncode != 0, r.stdout
            for v in (("22 role can bypass RLS", ADMIN), ("41 role holds CREATEROLE", ADMIN),
                      (f"37 unexpected membership {ADMIN} -> azure_pg_admin", ADMIN)):
                assert f"VIOLATION {v!r}" in r.stdout, r.stdout
    finally:
        if made:
            with cluster.admin() as su:
                su.execute("DROP ROLE azure_pg_admin")


@pytest.mark.parametrize("held", [(False, True), (True, False), (False, False)], ids=["set only", "inherit only", "neither"])
def test_the_bootstrap_leaves_a_membership_the_administrator_already_had_as_it_was(cluster, held):
    """Creating in ``ext`` takes INHERIT as well as SET, and what the administrator granted itself before is not ours to remove."""
    row = ("SELECT inherit_option, set_option, admin_option FROM pg_auth_members WHERE roleid = 'pipeshub_owner'::regrole"
           " AND member = current_user::regrole AND grantor = current_user::regrole")
    with cluster.admin() as su:
        su.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
        _drop_roles(su)
        su.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(_ident(ADMIN)))
        su.execute(sql.SQL("CREATE ROLE {} " + ADMIN_ATTRS).format(_ident(ADMIN)))
        su.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(_ident(DB), _ident(ADMIN)))
    try:
        with psycopg.connect(host="127.0.0.1", port=cluster.port, user=ADMIN, dbname=DB, autocommit=True) as c:
            bootstrap_roles.bootstrap(c, VETTED)
            c.execute("GRANT pipeshub_owner TO CURRENT_USER WITH INHERIT {}, SET {}".format(*(str(o).upper() for o in held)))
            before = c.execute(row).fetchall()
            assert before == [(*held, False)]
            bootstrap_roles.bootstrap(c, VETTED, extensions=["pg_trgm"])
            assert c.execute(row).fetchall() == before
            assert c.execute("SELECT count(*) FROM pg_extension WHERE extname = 'pg_trgm'").fetchone()[0] == 1
    finally:
        with cluster.admin() as su:
            su.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
            _drop_roles(su)
            su.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(_ident(ADMIN)))


@pytest.fixture
def bare_admin(cluster):
    """A database owned by an administrator that is not a superuser; nothing bootstrapped yet."""
    def clean(su) -> None:
        su.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
        _drop_roles(su)
        for role in (ADMIN, "admins group"):
            su.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(_ident(role)))
    with cluster.admin() as su:
        clean(su)
        su.execute(sql.SQL("CREATE ROLE {} " + ADMIN_ATTRS).format(_ident(ADMIN)))
        su.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(_ident(DB), _ident(ADMIN)))
    yield {"host": "127.0.0.1", "port": cluster.port, "user": ADMIN, "dbname": DB, "autocommit": True}
    with cluster.admin() as su:
        clean(su)


MEMBERSHIPS = ("SELECT grantor::regrole::text, inherit_option, set_option, admin_option FROM pg_auth_members"
               " WHERE roleid = 'pipeshub_owner'::regrole AND member = current_user::regrole ORDER BY 1")


@pytest.mark.parametrize("own", [True, False], ids=["set only", "no membership of its own"])
def test_the_bootstrap_installs_extensions_with_an_inherited_admin_option(cluster, bare_admin, own):
    """The ADMIN option may come through a group: then the group is the grantor, and the administrator cannot name itself."""
    group = _ident("admins group")
    with psycopg.connect(**bare_admin) as c:
        bootstrap_roles.bootstrap(c, VETTED)
        with cluster.admin() as su:
            su.execute(sql.SQL("CREATE ROLE {}").format(group))
            su.execute(sql.SQL("GRANT pipeshub_owner TO {} WITH ADMIN TRUE, INHERIT FALSE, SET FALSE").format(group))
            su.execute(sql.SQL("GRANT {} TO {} WITH INHERIT TRUE").format(group, _ident(ADMIN)))
            su.execute(sql.SQL("REVOKE pipeshub_owner FROM {} CASCADE").format(_ident(ADMIN)))
            if own:
                su.execute(sql.SQL("GRANT pipeshub_owner TO {} WITH INHERIT FALSE, SET TRUE GRANTED BY {}").format(_ident(ADMIN), group))
        before = c.execute(MEMBERSHIPS).fetchall()
        assert before == ([('"admins group"', False, True, False)] if own else [])
        bootstrap_roles.bootstrap(c, VETTED, extensions=["pg_trgm"])
        assert c.execute(MEMBERSHIPS).fetchall() == before
        assert c.execute("SELECT count(*) FROM pg_extension WHERE extname = 'pg_trgm'").fetchone()[0] == 1


@pytest.mark.parametrize("admin", ADVERSARIAL)
def test_an_administrator_of_any_name_installs_extensions(cluster, admin):
    # hstore: trusted, and not one that _managed installs, or there would be nothing left to do
    with _managed(cluster, admin) as (_, name), \
            psycopg.connect(host="127.0.0.1", port=cluster.port, user=admin, dbname=name, autocommit=True) as c:
        bootstrap_roles.bootstrap(c, VETTED, extensions=["hstore"])
        assert c.execute("SELECT count(*) FROM pg_extension WHERE extname = 'hstore'").fetchone()[0] == 1
        assert not c.execute("SELECT pg_has_role('pipeshub_owner', 'USAGE')").fetchone()[0]


def test_the_extension_step_leaves_the_migrators_membership_as_it_finds_it(cluster, bare_admin):
    """An operator may take it away after the grants of this run and before the extensions; the lock must not bring it back."""
    class Interrupted(psycopg.Connection):
        def transaction(self, *args, **kwargs):
            with cluster.admin() as su:
                su.execute(sql.SQL("REVOKE pipeshub_owner FROM pipeshub_migrate GRANTED BY {}").format(_ident(ADMIN)))
            return super().transaction(*args, **kwargs)

    with Interrupted.connect(**bare_admin) as c:
        bootstrap_roles.bootstrap(c, VETTED, extensions=["pg_trgm"])
        assert not c.execute("SELECT pg_has_role('pipeshub_migrate', 'pipeshub_owner', 'MEMBER')").fetchone()[0]


@pytest.mark.parametrize("held", [None, "INHERIT TRUE, SET FALSE", "INHERIT FALSE, SET TRUE", "INHERIT TRUE, SET TRUE"])
def test_extensions_do_not_go_into_a_schema_of_another_owner(cluster, bare_admin, held):
    """Refused, and the commands of the message are enough for this administrator, and leave its memberships as they were."""
    rows = "SELECT grantor, admin_option, inherit_option, set_option FROM pg_auth_members" \
           " WHERE roleid = 'pipeshub_owner'::regrole AND member = 'platform_admin'::regrole ORDER BY grantor"
    with psycopg.connect(**bare_admin) as c:
        bootstrap_roles.bootstrap(c, VETTED)
        if held:
            c.execute(f"GRANT pipeshub_owner TO CURRENT_USER WITH {held}")
        before = c.execute(rows).fetchall()
        c.execute("CREATE SCHEMA ext")
        with pytest.raises(ValueError, match="schema ext belongs to platform_admin") as refused:
            bootstrap_roles.bootstrap(c, VETTED, extensions=["pg_trgm"])
        assert c.execute("SELECT count(*) FROM pg_extension WHERE extname = 'pg_trgm'").fetchone()[0] == 0
        for command in str(refused.value).split("Run: ")[1].rstrip(";").split("; "):
            c.execute(command)
        assert c.execute(rows).fetchall() == before
        bootstrap_roles.bootstrap(c, VETTED, extensions=["pg_trgm"])
        assert c.execute("SELECT count(*) FROM pg_extension WHERE extname = 'pg_trgm'").fetchone()[0] == 1
        assert c.execute(rows).fetchall() == before


def test_a_schema_of_a_third_role_needs_a_superuser(cluster, bare_admin):
    with cluster.admin(DB) as su:
        su.execute("CREATE SCHEMA ext AUTHORIZATION pg_monitor")
    with psycopg.connect(**bare_admin) as c, \
            pytest.raises(ValueError, match="belongs to pg_monitor.*As a superuser: ALTER SCHEMA ext OWNER TO pipeshub_owner;$"):
        bootstrap_roles.bootstrap(c, VETTED, extensions=["pg_trgm"])


def test_a_superuser_does_not_install_into_a_schema_of_another_owner_either(cluster, bare_admin):
    with psycopg.connect(**bare_admin) as c:
        c.execute("CREATE SCHEMA ext")
    with cluster.admin(DB) as su:
        with pytest.raises(ValueError, match="schema ext belongs to platform_admin"):
            bootstrap_roles.bootstrap(su, VETTED, extensions=["pg_trgm"])
        assert su.execute("SELECT count(*) FROM pg_extension WHERE extname = 'pg_trgm'").fetchone()[0] == 0


def test_a_superuser_installs_without_locking_the_memberships(cluster, bare_admin):
    """Only borrowing needs the lock; without it a revocation does not wait for the extensions."""
    asked: list[str] = []

    class Recording(psycopg.Connection):
        def execute(self, query, *args, **kwargs):
            asked.append(str(query))
            return super().execute(query, *args, **kwargs)

    with cluster.admin(DB) as su, Recording.connect(su.info.dsn, autocommit=True) as c:
        bootstrap_roles.bootstrap(c, VETTED, extensions=["pg_trgm"])
        assert c.execute("SELECT count(*) FROM pg_extension WHERE extname = 'pg_trgm'").fetchone()[0] == 1
    assert not [q for q in asked if q.startswith("REVOKE pipeshub_owner")]


def test_nobody_revokes_the_membership_while_the_bootstrap_borrows_it(cluster, bare_admin):
    """A revocation that landed between the reading and the grant would be undone by the restoring."""
    tried = []

    class Interrupted(psycopg.Connection):
        def execute(self, query, *args, **kwargs):
            if isinstance(query, str) and query.startswith("GRANT pipeshub_owner TO CURRENT_USER"):
                with cluster.admin() as su:
                    su.execute("SET lock_timeout = '300ms'")
                    with pytest.raises(psycopg.errors.LockNotAvailable):
                        su.execute(sql.SQL("REVOKE pipeshub_owner FROM {0} GRANTED BY {0}").format(_ident(ADMIN)))
                tried.append(True)
            return super().execute(query, *args, **kwargs)

    with psycopg.connect(**bare_admin) as c:
        bootstrap_roles.bootstrap(c, VETTED)
        c.execute("GRANT pipeshub_owner TO CURRENT_USER WITH INHERIT FALSE, SET TRUE")
    with Interrupted.connect(**bare_admin) as c:
        bootstrap_roles.bootstrap(c, VETTED, extensions=["pg_trgm"])
    assert tried == [True]


def test_the_bootstrap_installs_extensions_as_an_administrator_that_is_not_a_superuser(cluster):
    """``PG_BOOTSTRAP_EXTENSIONS`` on a managed service: the administrator may create the extension but holds no SET on the
    schema's owner. The trusted extensions stand for every extension the service lets its administrator create."""
    with cluster.admin() as su:
        su.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
        _drop_roles(su)
        su.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(_ident(ADMIN)))
        su.execute(sql.SQL("CREATE ROLE {} " + ADMIN_ATTRS).format(_ident(ADMIN)))
        su.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(_ident(DB), _ident(ADMIN)))
    try:
        trusted = ["pg_trgm", "btree_gin"]
        with psycopg.connect(host="127.0.0.1", port=cluster.port, user=ADMIN, dbname=DB, autocommit=True) as c:
            bootstrap_roles.bootstrap(c, VETTED, extensions=trusted)
            with cluster.admin(DB) as su:          # vector is untrusted on a stock server: here the superuser stands for the service
                su.execute("CREATE EXTENSION vector WITH SCHEMA ext")
            bootstrap_roles.bootstrap(c, VETTED, extensions=MANAGED_EXTENSIONS)     # the next upgrade's run, everything in place
            assert c.execute("SELECT pg_has_role('pipeshub_owner', 'SET') OR pg_has_role('pipeshub_owner', 'USAGE')").fetchone()[0] is False
        with cluster.admin(DB) as su:
            assert su.execute("SELECT nspowner::regrole::text FROM pg_namespace WHERE nspname = 'ext'").fetchone()[0] == "pipeshub_owner"
        r = _migrate(cluster, DB)
        assert r.returncode == 0, r.stdout
        assert _violations(cluster, DB) == []
    finally:
        with cluster.admin() as su:
            su.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
            _drop_roles(su)
            su.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(_ident(ADMIN)))
