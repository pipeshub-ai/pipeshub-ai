/* pipeshub:kernel.login_check */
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
