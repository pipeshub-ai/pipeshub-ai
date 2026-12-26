-- What the backup login reads is two rules. Rows of org tables: kernel.backup_allows(org), which every org table's backup_read
-- policy asks; it is asked only as the backup login (a policy's expression runs with the rights of the user running the query, and
-- db.restore_window asks it on that login's connection), which alone may call it. Global tables (rows of no single org, no row
-- security): kernel.settings.backup_reads_global, which kernel.apply_rls reads when it secures one, granting or revoking the backup
-- login's SELECT. It is a setting rather than a question to the function because apply_rls runs as the migrator, and a body whose
-- answer depends on who asks would answer it differently. Here both admit everything, as before: the install's org and its global
-- tables. An extra migration location may replace the function's body (the security surface pins it), or change the setting and
-- then secure every global table again. The function has no SET clause, so the planner inlines this body and the policy costs
-- nothing per row (a SET clause stops inlining); the body names no object, so the search path cannot change it. A replacement body
-- must schema-qualify every relation it reads: it runs under the backup login's search_path. A SET clause also keeps it safe, but
-- costs a call per row.
ALTER TABLE kernel.settings ADD COLUMN backup_reads_global boolean NOT NULL DEFAULT true;
CREATE FUNCTION kernel.backup_allows(p_org text) RETURNS boolean
LANGUAGE sql STABLE AS $$ SELECT true $$;
REVOKE ALL ON FUNCTION kernel.backup_allows(text) FROM PUBLIC;
GRANT USAGE ON SCHEMA kernel TO pipeshub_backup;
GRANT EXECUTE ON FUNCTION kernel.backup_allows(text) TO pipeshub_backup;
UPDATE kernel.policy_template SET qual = 'kernel.backup_allows(org_id)' WHERE name = 'backup_read';

-- kernel_0021's _secure_rel, with backup_read asking kernel.backup_allows.
CREATE OR REPLACE FUNCTION kernel._secure_rel(p_part regclass, p_root regclass, p_class text, p_jobs boolean, p_vetted boolean,
                                              p_vetted_write boolean DEFAULT false)
RETURNS void LANGUAGE plpgsql SET search_path = pg_catalog, kernel, pg_temp AS $$
DECLARE s kernel.settings; v_vetted text; v_grantee text; is_root boolean := p_part = p_root;
BEGIN
  SELECT * INTO s FROM kernel.settings;
  v_vetted := s.vetted_prefix || (SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.oid = p_root);
  EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY', p_part);
  EXECUTE format('DROP POLICY IF EXISTS org_scope ON %s', p_part);
  EXECUTE format($p$CREATE POLICY org_scope ON %s TO %I
    USING (org_id = NULLIF(current_setting('app.org_id', true), ''))
    WITH CHECK (org_id = NULLIF(current_setting('app.org_id', true), ''))$p$, p_part, s.app_group);
  EXECUTE format('DROP POLICY IF EXISTS lineage_read ON %s', p_part);
  IF p_class = 'lineage' THEN
    EXECUTE format($p$CREATE POLICY lineage_read ON %s FOR SELECT TO %I
      USING (org_id = ANY (string_to_array(NULLIF(current_setting('app.org_lineage', true), ''), ',')))$p$, p_part, s.app_group);
  END IF;
  EXECUTE format('DROP POLICY IF EXISTS jobs_all ON %s', p_part);
  IF p_jobs THEN EXECUTE format('CREATE POLICY jobs_all ON %s TO %I USING (true) WITH CHECK (true)', p_part, s.jobs); END IF;
  EXECUTE format('DROP POLICY IF EXISTS vetted_read ON %s', p_part);
  IF p_vetted THEN
    EXECUTE format('CREATE POLICY vetted_read ON %s FOR SELECT TO %I USING (true)', p_part, v_vetted);
    IF is_root THEN EXECUTE format('GRANT SELECT ON %s TO %I', p_part, v_vetted); END IF;  -- functions read through the parent
  END IF;
  EXECUTE format('DROP POLICY IF EXISTS vetted_write ON %s', p_part);
  IF p_vetted_write THEN
    IF EXISTS (SELECT 1 FROM kernel.rls_registry WHERE rel = p_root AND vetted_org_policy) THEN
      PERFORM kernel._vetted_org_policy(p_part, p_root);
    ELSE
      EXECUTE format('CREATE POLICY vetted_write ON %s TO %I USING (true) WITH CHECK (true)', p_part, v_vetted);
    END IF;
    IF is_root THEN
      EXECUTE format('GRANT SELECT ON %s TO %I', p_part, v_vetted);
      IF EXISTS (SELECT 1 FROM kernel.rls_registry WHERE rel = p_root AND vetted_org_policy) THEN PERFORM kernel._sync_vetted_privs(p_root);
      ELSE EXECUTE format('GRANT INSERT, UPDATE ON %s TO %I', p_part, v_vetted); END IF;
    END IF;
  END IF;
  EXECUTE format('DROP POLICY IF EXISTS org_erase ON %s', p_part);
  EXECUTE format('CREATE POLICY org_erase ON %s TO %I USING (kernel.org_erase_allows(org_id)) WITH CHECK (kernel.org_erase_allows(org_id))', p_part, s.owner);
  -- backup reads the orgs kernel.backup_allows admits (SELECT only); restore inserts one org's rows inside a window (INSERT only).
  -- Neither can alter, delete or own anything, and neither bypasses RLS.
  EXECUTE format('DROP POLICY IF EXISTS backup_read ON %s', p_part);
  EXECUTE format('CREATE POLICY backup_read ON %s FOR SELECT TO %I USING (kernel.backup_allows(org_id))', p_part, s.backup);
  EXECUTE format('DROP POLICY IF EXISTS restore_insert ON %s', p_part);
  EXECUTE format('CREATE POLICY restore_insert ON %s FOR INSERT TO %I WITH CHECK (kernel.restore_allows(org_id))', p_part, s.restore);
  IF NOT is_root THEN  -- partitions: only the owner (plus the backup SELECT / restore INSERT that dumps address) holds privileges
    EXECUTE format('REVOKE ALL ON %s FROM PUBLIC', p_part);
    FOR v_grantee IN SELECT DISTINCT a.grantee::regrole::text FROM pg_class c, aclexplode(c.relacl) a
                     WHERE c.oid = p_part AND a.grantee <> 0 AND a.grantee <> c.relowner LOOP
      EXECUTE format('REVOKE ALL ON %s FROM %s', p_part, v_grantee);
    END LOOP;
  END IF;
  EXECUTE format('GRANT SELECT ON %s TO %I', p_part, s.backup);
  EXECUTE format('GRANT INSERT ON %s TO %I', p_part, s.restore);
  EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I, %I', (SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                                                         WHERE c.oid = p_part), s.backup, s.restore);
  IF is_root THEN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = p_part AND conname = 'org_id_not_empty') THEN
      EXECUTE format($c$ALTER TABLE %s ADD CONSTRAINT org_id_not_empty CHECK (org_id <> '')$c$, p_part);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = p_part AND conname = 'org_id_format') THEN
      EXECUTE format($c$ALTER TABLE %s ADD CONSTRAINT org_id_format CHECK (org_id ~ %L)$c$, p_part, s.org_id_pattern);
    END IF;
  END IF;
END $$;

-- kernel_0003's apply_rls, with a global table's backup SELECT following kernel.settings.backup_reads_global.
CREATE OR REPLACE FUNCTION kernel.apply_rls(p_rel regclass, p_class text, p_jobs boolean DEFAULT false, p_vetted boolean DEFAULT false,
                                 p_lock_timeout text DEFAULT '5s', p_vetted_write boolean DEFAULT false)
RETURNS int LANGUAGE plpgsql SET search_path = pg_catalog, kernel, pg_temp AS $$
DECLARE part regclass; n int := 0; s kernel.settings; v_vetted text;
BEGIN
  SELECT * INTO s FROM kernel.settings;
  IF p_class = 'internal' THEN PERFORM kernel.register_internal(p_rel); RETURN 0; END IF;
  IF p_class <> 'global' AND NOT EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = p_rel AND a.attname = 'org_id'
                                         AND a.atttypid = 'text'::regtype AND a.attnotnull AND NOT a.attisdropped) THEN
    RAISE EXCEPTION 'apply_rls: % needs a column org_id text NOT NULL', p_rel;
  END IF;
  PERFORM set_config('lock_timeout', p_lock_timeout, true);
  INSERT INTO kernel.rls_registry(rel, class, jobs_access, vetted_read, vetted_write) VALUES (p_rel, p_class, p_jobs, p_vetted, p_vetted_write)
    ON CONFLICT (rel) DO UPDATE SET class = excluded.class, jobs_access = excluded.jobs_access, vetted_read = excluded.vetted_read,
      vetted_write = excluded.vetted_write;
  IF p_class = 'global' THEN
    v_vetted := s.vetted_prefix || (SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.oid = p_rel);
    EXECUTE format('REVOKE ALL ON %s FROM PUBLIC, %I', p_rel, s.app_group);
    -- restore gets nothing: global rows load through vetted import functions
    IF s.backup_reads_global THEN
      EXECUTE format('GRANT SELECT ON %s TO %I', p_rel, s.backup);
      EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', (SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                                                         WHERE c.oid = p_rel), s.backup);
    ELSE
      EXECUTE format('REVOKE SELECT ON %s FROM %I', p_rel, s.backup);
    END IF;
    IF p_vetted_write THEN EXECUTE format('GRANT SELECT, INSERT, UPDATE ON %s TO %I', p_rel, v_vetted);
    ELSIF p_vetted THEN EXECUTE format('GRANT SELECT ON %s TO %I', p_rel, v_vetted); END IF;
    RETURN 0;
  END IF;
  -- pg_partition_tree() returns no rows for a plain table, so add the relation itself.
  FOR part IN SELECT p_rel UNION SELECT relid FROM pg_partition_tree(p_rel) LOOP
    PERFORM kernel._secure_rel(part, p_rel, p_class, p_jobs, p_vetted, p_vetted_write);
    n := n + 1;
  END LOOP;
  RETURN n;
END $$;

-- Every org table and partition secured again with it (idempotent).
SELECT count(*) FROM (SELECT kernel.apply_rls_partition(t.relid, g.rel) FROM kernel.rls_registry g,
  LATERAL (SELECT g.rel AS relid UNION SELECT relid FROM pg_partition_tree(g.rel)) t WHERE g.class IN ('org', 'lineage')) x;
