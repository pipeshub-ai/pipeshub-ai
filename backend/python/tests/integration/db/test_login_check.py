"""The start-up login check on a real server: a runtime refuses to start on a login that reaches around row security, for its main
and its jobs DSN, whatever ``PG_STRICT`` says. Each planted login can SET its service role, so a start without the check succeeds."""

from __future__ import annotations

import contextlib
import dataclasses
from typing import TYPE_CHECKING

import pytest

from app.core.db import DbConfig, DbConfigError, KernelDB, login_check

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from .conftest import Env

pytestmark = pytest.mark.integration

PLANT = "t_login_plant"


def _dsn(env: Env, user: str) -> str:
    return f"postgresql://{user}@127.0.0.1:{env.cluster.port}/{env.db}"


@contextlib.asynccontextmanager
async def _login(env: Env, *setup: str, user: str = PLANT) -> AsyncIterator[str]:
    """Run ``setup`` as the superuser (``{u}`` is the login), yield the login's DSN, then drop what it made (roles are cluster-wide)."""
    admin = await env.admin()
    try:
        for stmt in setup:
            await admin.execute(stmt.format(u=user, db=env.db))
        yield _dsn(env, user)
    finally:
        await admin.execute(f"ALTER DATABASE {env.db} OWNER TO postgres")
        for role in (user, f"{PLANT}_helper"):
            if role != "postgres" and await admin.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", role):
                await admin.execute(f"DROP OWNED BY {role}; DROP ROLE {role}")
        await admin.close()


async def _refused(cfg: DbConfig) -> str:
    db = KernelDB(cfg)
    with pytest.raises(DbConfigError) as e:
        await db.start()
    assert db._pool is None and db._jobs_pool is None and db._reserved_pool is None, "a refused start keeps no pool open"
    return str(e.value)


async def test_a_plain_service_login_starts_and_reports_the_server(make, env) -> None:
    db = await make("query", pooler="none")
    assert db.login is not None and db.login.problems == ()
    # read on the login's own session, before the role switch: under the service role pg_stat_ssl hides the row (None)
    assert db.login.server_tls is False
    admin = await env.admin()
    io_method = await admin.fetchval("SELECT current_setting('io_method', true)")  # the server's own: worker, io_uring or sync; NULL before 18
    await admin.close()
    assert db.login.summary() == f"server_tls=off io_method={io_method or ''}"


async def test_the_jobs_login_is_checked_and_a_plain_one_starts(env) -> None:
    # pipeshub_jobs itself reaches no listed role; its own USING (true) policies are the catalog check's (rule 18)
    db = KernelDB(DbConfig(service="query", dsn=env.dsn("query"), jobs_dsn=env.dsn("jobs"), pooler="none"))
    await db.start()
    await db.close()


@pytest.mark.parametrize(("setup", "problem"), [
    (("CREATE ROLE {u} LOGIN BYPASSRLS IN ROLE pipeshub_query",), "login_bypassrls t_login_plant"),
    # SET reaches an attribute that membership does not inherit
    ((f"CREATE ROLE {PLANT}_helper NOLOGIN BYPASSRLS", "CREATE ROLE {u} LOGIN IN ROLE pipeshub_query",
      f"GRANT {PLANT}_helper TO {{u}} WITH INHERIT FALSE, SET TRUE"), "login_bypassrls t_login_plant_helper"),
    (("CREATE ROLE {u} LOGIN REPLICATION IN ROLE pipeshub_query",), "login_replication t_login_plant"),
    (("CREATE ROLE {u} LOGIN IN ROLE pipeshub_query, pg_read_all_data",), "login_reads_all pg_read_all_data"),
    (("CREATE ROLE {u} LOGIN IN ROLE pipeshub_query, pg_write_all_data",), "login_writes_all pg_write_all_data"),
    (("CREATE ROLE {u} LOGIN IN ROLE pipeshub_query, pg_read_server_files",), "login_server_files pg_read_server_files"),
    (("CREATE ROLE {u} LOGIN IN ROLE pipeshub_query, pg_write_server_files",), "login_server_files pg_write_server_files"),
    (("CREATE ROLE {u} LOGIN IN ROLE pipeshub_query, pg_execute_server_program",), "login_server_files pg_execute_server_program"),
    # roles whose policies are USING (true), and the owners of SECURITY DEFINER functions: SET alone is enough to read every row
    *[(("CREATE ROLE {u} LOGIN IN ROLE pipeshub_query", f"GRANT {r} TO {{u}} WITH INHERIT FALSE, SET TRUE"), f"login_unscoped_role {r}")
      for r in ("pipeshub_vetted_identity", "pipeshub_vetted_retrieval", "pipeshub_backup", "pipeshub_import", "pipeshub_jobs")],
    ((f"CREATE ROLE {PLANT}_helper NOLOGIN", f"CREATE SCHEMA {PLANT}_s AUTHORIZATION {PLANT}_helper",
      f"CREATE FUNCTION {PLANT}_s.f() RETURNS int LANGUAGE sql SECURITY DEFINER AS 'SELECT 1'",
      f"ALTER FUNCTION {PLANT}_s.f() OWNER TO {PLANT}_helper",
      "CREATE ROLE {u} LOGIN IN ROLE pipeshub_query", f"GRANT {PLANT}_helper TO {{u}} WITH INHERIT FALSE, SET TRUE"),
     "login_owns_definer t_login_plant_helper"),
    # a managed service's administrator: CREATEROLE and CREATEDB, the database's owner
    (("CREATE ROLE {u} LOGIN CREATEROLE CREATEDB IN ROLE pipeshub_query", "ALTER DATABASE {db} OWNER TO {u}"), "login_createrole t_login_plant"),
])
async def test_a_login_that_reaches_around_row_security_refuses_to_start(env, setup, problem) -> None:
    async with _login(env, *setup) as dsn:
        cfg = DbConfig(service="query", dsn=dsn, pooler="none", strict=False)
        msg = await _refused(cfg)
        assert problem in msg and "main database login of service query (PG_CORE_URL or PGVECTOR_DSN)" in msg, msg


@pytest.mark.parametrize("group", ["rds_superuser", "cloudsqlsuperuser", "alloydbsuperuser", "azure_pg_admin"])
async def test_a_member_of_a_platform_administrator_group_refuses_to_start(env, group) -> None:
    admin = await env.admin()
    made = not await admin.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", group)
    if made:
        await admin.execute(f"CREATE ROLE {group} NOLOGIN")
    await admin.close()
    try:
        async with _login(env, f"CREATE ROLE {{u}} LOGIN IN ROLE pipeshub_query, {group}") as dsn:
            msg = await _refused(DbConfig(service="query", dsn=dsn, pooler="none"))
            assert f"login_admin_member {group}" in msg, msg
    finally:
        if made:
            admin = await env.admin()
            await admin.execute(f"DROP ROLE {group}")
            await admin.close()


async def test_the_superuser_as_a_service_login_refuses_to_start_and_is_the_only_problem(env) -> None:
    msg = await _refused(DbConfig(service="query", dsn=_dsn(env, "postgres"), pooler="none"))
    assert "login_superuser postgres" in msg and "login_bypassrls" not in msg, msg


async def test_the_migration_login_as_a_service_login_refuses_to_start(env) -> None:
    # it owns the tables (through pipeshub_owner) and can turn their row security off; given SET on the service role it would start
    admin = await env.admin()
    await admin.execute("GRANT pipeshub_query TO pipeshub_migrate WITH INHERIT FALSE, SET TRUE")
    await admin.close()
    try:
        msg = await _refused(DbConfig(service="query", dsn=_dsn(env, "pipeshub_migrate"), pooler="none"))
        assert "login_owns_rls_table pipeshub_owner" in msg, msg
    finally:
        admin = await env.admin()
        await admin.execute("REVOKE pipeshub_query FROM pipeshub_migrate")
        await admin.close()


async def test_a_search_path_that_shadows_the_catalog_does_not_hide_a_problem(env) -> None:
    # an empty pg_roles earlier in the login's search_path would make the check see no login, so no problem at all
    mask = f"{PLANT}_mask"
    async with _login(env, "CREATE ROLE {u} LOGIN BYPASSRLS IN ROLE pipeshub_query", f"CREATE SCHEMA {mask}",
                      f"CREATE TABLE {mask}.pg_roles AS SELECT * FROM pg_catalog.pg_roles WITH NO DATA",
                      f"GRANT USAGE ON SCHEMA {mask} TO {{u}}", f"GRANT SELECT ON {mask}.pg_roles TO {{u}}",
                      f"ALTER ROLE {{u}} SET search_path = {mask}, pg_catalog") as dsn:
        msg = await _refused(DbConfig(service="query", dsn=dsn, pooler="none"))
        assert "login_bypassrls t_login_plant" in msg, msg


async def test_a_reserved_database_of_its_own_is_checked(env) -> None:
    # PG_RESERVED_DATABASE may name another database, whose catalog (tables with row security, their owners) is its own
    other = f"{env.db}_reserved"
    async with _login(env, "CREATE ROLE {u} LOGIN IN ROLE pipeshub_query") as dsn:
        env.cluster.psql("postgres", f"CREATE DATABASE {other}")
        try:
            env.cluster.psql(other, f"CREATE TABLE t (x int); ALTER TABLE t ENABLE ROW LEVEL SECURITY; ALTER TABLE t OWNER TO {PLANT}")
            cfg = DbConfig(service="query", dsn=dsn, pooler="none")
            db = KernelDB(cfg)  # no reserved database: the reserved pool shares the main one and its check
            await db.start()
            await db.close()
            msg = await _refused(dataclasses.replace(cfg, reserved_dsn=f"postgresql://{PLANT}@127.0.0.1:{env.cluster.port}/{other}"))
            assert "the reserved database login of service query (PG_CORE_URL with PG_RESERVED_DATABASE)" in msg, msg
            assert "login_owns_rls_table t_login_plant" in msg, msg
        finally:
            env.cluster.psql("postgres", f"DROP DATABASE {other} WITH (FORCE)")


async def test_a_jobs_login_with_bypassrls_refuses_to_start(env) -> None:
    async with _login(env, "CREATE ROLE {u} LOGIN BYPASSRLS IN ROLE pipeshub_jobs") as jobs:
        msg = await _refused(DbConfig(service="query", dsn=env.dsn("query"), jobs_dsn=jobs, pooler="none"))
        assert "jobs database login of service query (PG_JOBS_URL or PGVECTOR_JOBS_DSN)" in msg, msg
        assert "login_bypassrls t_login_plant" in msg, msg


async def test_a_check_that_cannot_run_refuses_to_start(env, monkeypatch) -> None:
    monkeypatch.setattr(login_check, "CHECK_SQL", "/* pipeshub:kernel.login_check */ SELECT * FROM no_such_view")
    db = KernelDB(DbConfig(service="query", dsn=env.dsn("query"), pooler="none"))
    with pytest.raises(Exception, match="no_such_view"):
        await db.start()
    assert db._pool is None
