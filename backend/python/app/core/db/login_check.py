"""The start-up check of the login a process connects as.

A unit of work switches to its service role for one transaction, but that switch is no boundary: any statement can ``RESET ROLE``
back to the login, or ``SET ROLE`` into another role the login holds. A login that is a superuser, holds BYPASSRLS, REPLICATION or
CREATEROLE, reaches a managed service's administrator group, ``pg_read_all_data`` or the server-file roles, or owns a table with row
security, could therefore read around every org's row security. ``KernelDB.start`` runs :data:`CHECK_SQL` once per login (the main
and the jobs DSN) and refuses to start on any problem, whatever ``PG_STRICT`` says: this is security, not a capability.

The SQL lives in ``backend/db/lib/login_check.sql`` (``python -m db.doctor`` reads it there). The service images do not carry
``backend/db``, so the text is embedded here and a unit test keeps the two identical.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.core.db.errors import DbConfigError

if TYPE_CHECKING:
    from collections.abc import Mapping

CHECK_SQL = """/* pipeshub:kernel.login_check */
-- The login a process connects as, checked when the process starts (app.core.db.login_check embeds this text byte for byte).
-- The role switch of a unit of work is no boundary: any statement can RESET ROLE back to the login, or SET ROLE into a role the
-- login holds. So every role the login reaches must be plain: pg_has_role MEMBER is direct or indirect membership, with or without
-- INHERIT and SET, and the login itself. One row: problems (one 'key role' per role that is not plain, empty when the login is
-- fine), then this connection's TLS state as the server sees it (behind a pooler: the pooler's own connection to the server) and
-- io_method (NULL before PostgreSQL 18). Read-only, no parameters, readable by any login.
WITH denied (rolname, problem) AS (VALUES
  -- a managed service's administrator group: Aurora and RDS, Cloud SQL, AlloyDB, Azure Database for PostgreSQL
  ('rds_superuser', 'login_admin_member'), ('cloudsqlsuperuser', 'login_admin_member'),
  ('alloydbsuperuser', 'login_admin_member'), ('azure_pg_admin', 'login_admin_member'),
  -- every table without row security, and the server's files and programs
  ('pg_read_all_data', 'login_reads_all'), ('pg_write_all_data', 'login_reads_all'),
  ('pg_read_server_files', 'login_server_files'), ('pg_write_server_files', 'login_server_files'),
  ('pg_execute_server_program', 'login_server_files')),
me AS MATERIALIZED (SELECT r.rolsuper FROM pg_roles r WHERE r.rolname = session_user),
rls_owners AS MATERIALIZED (SELECT DISTINCT c.relowner FROM pg_class c WHERE c.relrowsecurity),
reach AS MATERIALIZED (   -- a superuser is a member of every role: the login alone is reported
  SELECT g.* FROM pg_roles g, me
   WHERE CASE WHEN me.rolsuper THEN g.rolname = session_user ELSE pg_has_role(session_user, g.oid, 'MEMBER') END)
SELECT ARRAY(
         SELECT CASE WHEN g.rolsuper THEN 'login_superuser'
                     WHEN g.rolbypassrls THEN 'login_bypassrls'
                     WHEN g.rolreplication THEN 'login_replication'
                     WHEN g.rolcreaterole THEN 'login_createrole'
                     ELSE coalesce(d.problem, 'login_owns_rls_table') END || ' ' || quote_ident(g.rolname)
           FROM reach g LEFT JOIN denied d ON d.rolname = g.rolname
          WHERE g.rolsuper OR g.rolbypassrls OR g.rolreplication OR g.rolcreaterole OR d.problem IS NOT NULL
             OR g.oid IN (SELECT relowner FROM rls_owners)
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


def refuse(check: LoginCheck, which: str) -> None:
    """Raise when the ``which`` login (``main`` or ``jobs``) reaches a role that is not plain. The message names roles, never a DSN."""
    if check.problems:
        raise DbConfigError(
            f"the {which} database login reaches roles that can bypass row security: {', '.join(check.problems)}. "
            "Connect with a login made by python -m db.bootstrap_roles (pipeshub_<service>_login, pipeshub_jobs), "
            "never an administrator or the migration login"
        )
