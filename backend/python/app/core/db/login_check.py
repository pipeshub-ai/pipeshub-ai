"""The start-up check of the login a process connects as.

A unit of work switches to its service role for one transaction, but that switch is no boundary: any statement can ``RESET ROLE``
back to the login, or ``SET ROLE`` into another role the login holds. A login that is a superuser, holds BYPASSRLS, REPLICATION or
CREATEROLE, reaches a managed service's administrator group, ``pg_read_all_data`` or the server-file roles, a role whose policies
are ``USING (true)`` (``pipeshub_backup``, ``pipeshub_import``, the ``pipeshub_vetted_*`` roles), an owner of a SECURITY DEFINER
function, or owns a table with row security, could therefore read around every org's row security. ``KernelDB.start`` runs :func:`run` once per pool (the main
and the jobs DSN, and the reserved database when it is another one) and refuses to start on any problem, whatever ``PG_STRICT``
says: this is security, not a capability. ``pipeshub_jobs`` (``USING (true)`` policies) is allowed on the jobs pool only.

The SQL lives in ``backend/db/lib/login_check.sql`` (``python -m db.doctor`` reads it there). The service images do not carry
``backend/db``, so the text is embedded here and a unit test keeps the two identical.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.core.db.errors import DbConfigError

if TYPE_CHECKING:
    from collections.abc import Mapping

    import asyncpg

CHECK_SQL = r"""/* pipeshub:kernel.login_check */
-- The login a process connects as, checked when the process starts (app.core.db.login_check embeds this text byte for byte).
-- The role switch of a unit of work is no boundary: any statement can RESET ROLE back to the login, or SET ROLE into a role the
-- login holds. So every role the login reaches must be plain: pg_has_role MEMBER is direct or indirect membership, with or without
-- INHERIT and SET, and the login itself. One row: problems (one 'key role' per role that is not plain, empty when the login is
-- fine), then this connection's TLS state as the server sees it (behind a pooler: the pooler's own connection to the server) and
-- io_method (NULL before PostgreSQL 18). Read-only, no parameters, readable by any login. Run it with search_path pinned to
-- pg_catalog, pg_temp (app.core.db.login_check.run): a schema listed before pg_catalog could otherwise shadow its names.
WITH denied (rolname, problem) AS (VALUES
  -- a managed service's administrator group: Aurora and RDS, Cloud SQL, AlloyDB, Azure Database for PostgreSQL
  ('rds_superuser', 'login_admin_member'), ('cloudsqlsuperuser', 'login_admin_member'),
  ('alloydbsuperuser', 'login_admin_member'), ('azure_pg_admin', 'login_admin_member'),
  -- every table without row security, and the server's files and programs
  ('pg_read_all_data', 'login_reads_all'), ('pg_write_all_data', 'login_writes_all'),
  ('pg_read_server_files', 'login_server_files'), ('pg_write_server_files', 'login_server_files'),
  ('pg_execute_server_program', 'login_server_files'),
  -- policies USING (true) on every org's rows (as are the pipeshub_vetted_* roles'). pipeshub_jobs is the jobs pool's own login:
  -- the service refuses it on every other pool
  ('pipeshub_backup', 'login_unscoped_role'), ('pipeshub_import', 'login_unscoped_role'), ('pipeshub_jobs', 'login_unscoped_role')),
me AS MATERIALIZED (SELECT r.rolsuper FROM pg_roles r WHERE r.rolname = session_user),
rls_owners AS MATERIALIZED (SELECT DISTINCT c.relowner FROM pg_class c WHERE c.relrowsecurity),
definers AS MATERIALIZED (   -- a SECURITY DEFINER function runs as its owner, whatever the caller's row security
  SELECT DISTINCT p.proowner FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
   WHERE p.prosecdef AND n.nspname NOT LIKE 'pg\_%' AND n.nspname <> 'information_schema'),
reach AS MATERIALIZED (   -- a superuser is a member of every role: the login alone is reported
  SELECT g.* FROM pg_roles g, me
   WHERE CASE WHEN me.rolsuper THEN g.rolname = session_user ELSE pg_has_role(session_user, g.oid, 'MEMBER') END)
SELECT ARRAY(
         SELECT k.problem || ' ' || quote_ident(k.rolname)
           FROM (SELECT g.rolname,
                        CASE WHEN g.rolsuper THEN 'login_superuser'
                             WHEN g.rolbypassrls THEN 'login_bypassrls'
                             WHEN g.rolreplication THEN 'login_replication'
                             WHEN g.rolcreaterole THEN 'login_createrole'
                             WHEN d.problem IS NOT NULL THEN d.problem
                             WHEN g.rolname LIKE 'pipeshub\_vetted\_%' THEN 'login_unscoped_role'
                             WHEN g.oid IN (SELECT proowner FROM definers) THEN 'login_owns_definer'
                             WHEN g.oid IN (SELECT relowner FROM rls_owners) THEN 'login_owns_rls_table' END AS problem
                   FROM reach g LEFT JOIN denied d ON d.rolname = g.rolname) k
          WHERE k.problem IS NOT NULL
          ORDER BY 1) AS problems,
       s.ssl AS server_tls, s.version AS tls_version, current_setting('io_method', true) AS io_method
  FROM (VALUES (1)) one (x) LEFT JOIN pg_stat_ssl s ON s.pid = pg_backend_pid()
"""


@dataclass(frozen=True, slots=True)
class LoginCheck:
    problems: tuple[str, ...]  # 'login_<key> <role>', one per role the login reaches that is not plain
    server_tls: bool | None  # this connection as the server sees it; behind a pooler, the pooler's own connection
    tls_version: str | None
    io_method: str | None  # NULL before PostgreSQL 18

    def summary(self) -> str:
        tls = f"on({self.tls_version})" if self.server_tls else "off"
        return f"server_tls={tls} io_method={self.io_method or ''}"


def evaluate(row: Mapping[str, Any]) -> LoginCheck:
    """Pure: the check's row in, the result out."""
    return LoginCheck(tuple(row["problems"] or ()), row["server_tls"], row["tls_version"], row["io_method"])


async def run(con: asyncpg.Connection) -> LoginCheck:
    """:data:`CHECK_SQL` on ``con``'s own login, in a transaction whose search_path lists pg_catalog only (and pg_temp after it):
    a login or DSN setting that puts another schema first could otherwise shadow a catalog name and hide every problem."""
    async with con.transaction():
        await con.execute("SET LOCAL search_path = pg_catalog, pg_temp")
        return evaluate(await con.fetchrow(CHECK_SQL))


# The variables an operator sets for each pool (process_monitor.sh hands a service its PG_CORE_<SERVICE>_URL as PG_CORE_URL).
VARIABLES = {"main": "PG_CORE_URL or PGVECTOR_DSN", "jobs": "PG_JOBS_URL or PGVECTOR_JOBS_DSN",
             "reserved": "PG_CORE_URL with PG_RESERVED_DATABASE"}
OWN_ROLE = {"jobs": "login_unscoped_role pipeshub_jobs"}  # the one role a pool may reach although it is not plain


def refuse(check: LoginCheck, which: str, service: str) -> None:
    """Raise when the ``which`` login (``main``, ``jobs`` or ``reserved``) reaches a role that is not plain, other than the pool's
    own (:data:`OWN_ROLE`). The message names roles and the variables to fix, never a DSN."""
    problems = [p for p in check.problems if p != OWN_ROLE.get(which)]
    if problems:
        raise DbConfigError(
            f"the {which} database login of service {service} ({VARIABLES[which]}) reaches roles that can read around row security: "
            f"{', '.join(problems)}. "
            "Connect with a login made by python -m db.bootstrap_roles (pipeshub_<service>_login, pipeshub_jobs), "
            "never an administrator or the migration login"
        )
