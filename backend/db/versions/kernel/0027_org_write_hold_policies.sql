-- A write hold on every org table: each org table and partition gets three restrictive policies, for every role (no TO list), on
-- INSERT, UPDATE and DELETE, that ask kernel.org_write_allowed(org, role) about the row written. Restrictive policies are ANDed with the
-- permissive ones, so they narrow every writer: the app roles, jobs, the vetted writers, the owner's org_erase and the restore login.
-- The role asked about is current_user, so a SECURITY DEFINER writer is judged as its owner, and a member login of a role is judged
-- as that role only after SET ROLE. Here the function answers true: it has no SET clause and names no object, so the planner inlines
-- it, the hold folds away and costs no call per row or per statement. An extra migration location may replace the body (same
-- signature) to hold one org's writes, for example while that org is restored; the README states what a replacement body must keep.
-- The first arm asks once per statement about the session's bound org (app.org_id): it is true only for a row of that org when the
-- function admits it, which is what the second arm would answer for that row, so a bound session pays one call per statement and
-- every other row still gets the question by its own org.
CREATE FUNCTION kernel.org_write_allowed(p_org text, p_role name) RETURNS boolean
LANGUAGE sql STABLE AS $$ SELECT true $$;     -- executable by PUBLIC, as every new function is (check 144 requires it)

-- Whether a relation carries the three hold policies exactly: restrictive, for PUBLIC, one per command, each expression as PostgreSQL
-- stores the text kernel._secure_rel writes (kernel is not on this search_path, so pg_get_expr spells the function with its schema).
CREATE FUNCTION kernel._org_hold_policies_ok(p_rel regclass) RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $f$
  SELECT count(*) = 3 FROM pg_policy p
  WHERE p.polrelid = p_rel AND NOT p.polpermissive AND p.polroles = '{0}'::oid[]
    AND (p.polname, p.polcmd) IN (('org_hold_ins', 'a'), ('org_hold_upd', 'w'), ('org_hold_del', 'd'))
    AND pg_get_expr(p.polqual, p.polrelid) IS NOT DISTINCT FROM CASE WHEN p.polcmd <> 'a' THEN '(((org_id = NULLIF(current_setting(''app.org_id''::text, true), ''''::text)) AND ( SELECT kernel.org_write_allowed(NULLIF(current_setting(''app.org_id''::text, true), ''''::text), CURRENT_USER) AS org_write_allowed)) OR kernel.org_write_allowed(org_id, CURRENT_USER))' END
    AND pg_get_expr(p.polwithcheck, p.polrelid) IS NOT DISTINCT FROM CASE WHEN p.polcmd <> 'd' THEN '(((org_id = NULLIF(current_setting(''app.org_id''::text, true), ''''::text)) AND ( SELECT kernel.org_write_allowed(NULLIF(current_setting(''app.org_id''::text, true), ''''::text), CURRENT_USER) AS org_write_allowed)) OR kernel.org_write_allowed(org_id, CURRENT_USER))' END $f$;
REVOKE ALL ON FUNCTION kernel._org_hold_policies_ok(regclass) FROM PUBLIC;

-- kernel_0026's _secure_rel, which also gives each relation the three hold policies: new tables and new leaves get them with the others.
CREATE OR REPLACE FUNCTION kernel._secure_rel(p_part regclass, p_root regclass, p_class text, p_jobs boolean, p_vetted boolean,
                                              p_vetted_write boolean DEFAULT false)
RETURNS void LANGUAGE plpgsql SET search_path = pg_catalog, kernel, pg_temp AS $$
DECLARE s kernel.settings; v_vetted text; v_grantee text; is_root boolean := p_part = p_root;
  v_hold constant text := $h$((org_id = NULLIF(current_setting('app.org_id', true), '') AND (SELECT kernel.org_write_allowed(NULLIF(current_setting('app.org_id', true), ''), current_user))) OR kernel.org_write_allowed(org_id, current_user))$h$;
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
  -- the write hold: restrictive, for every role, so it narrows each permissive policy above (see the header of kernel_0027)
  EXECUTE format('DROP POLICY IF EXISTS org_hold_ins ON %s', p_part);
  EXECUTE format('CREATE POLICY org_hold_ins ON %s AS RESTRICTIVE FOR INSERT WITH CHECK (%s)', p_part, v_hold);
  EXECUTE format('DROP POLICY IF EXISTS org_hold_upd ON %s', p_part);
  EXECUTE format('CREATE POLICY org_hold_upd ON %s AS RESTRICTIVE FOR UPDATE USING (%s) WITH CHECK (%s)', p_part, v_hold, v_hold);
  EXECUTE format('DROP POLICY IF EXISTS org_hold_del ON %s', p_part);
  EXECUTE format('CREATE POLICY org_hold_del ON %s AS RESTRICTIVE FOR DELETE USING (%s)', p_part, v_hold);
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

-- Every org table and partition secured again with it (what a new leaf gets; idempotent).
SELECT count(*) FROM (SELECT kernel.apply_rls_partition(t.relid, g.rel) FROM kernel.rls_registry g,
  LATERAL (SELECT g.rel AS relid UNION SELECT relid FROM pg_partition_tree(g.rel)) t WHERE g.class IN ('org', 'lineage')) x;

-- kernel_0024's wrapper, with checks 04 and 119 accepting the hold policies where they have exactly their shape, check 143 requiring
-- them everywhere and check 144 the function's EXECUTE for every role.
DROP VIEW kernel.rls_violations;
CREATE VIEW kernel.rls_violations WITH (security_invoker = true) AS
SELECT c.rule, c.object FROM kernel.rls_violations_core c
  WHERE NOT (c.rule = '42 vetted role pipeshub_vetted_kernel holds SELECT outside its schema' AND c.object IN (SELECT rel::text FROM kernel.vetted_extension_reads))
    AND NOT EXISTS (SELECT 1 FROM kernel.job_gate_grants j WHERE c.rule = '42 vetted role ' || j.owner || ' holds SELECT outside its schema' AND c.object = j.rel)
    AND NOT (c.rule = '05 policy differs from template vetted_write' AND c.object IN (
      SELECT x.oid::regclass::text FROM (SELECT r.rel AS oid FROM kernel.rls_registry r WHERE r.vetted_org_policy
                                         UNION SELECT t.relid FROM kernel.rls_registry r, LATERAL pg_partition_tree(r.rel) t WHERE r.vetted_org_policy) x))
    AND NOT EXISTS (SELECT 1 FROM kernel.internal_policies ip JOIN kernel.rls_registry g ON g.rel = ip.rel AND g.class = 'internal'
                    WHERE c.rule = '04 unexpected policy ' || ip.polname AND c.object = ip.rel::text)
    AND NOT (c.rule = '04 unexpected policy org_erase' AND kernel._org_erase_policy_ok(c.object::regclass))
    AND NOT (c.rule IN ('04 unexpected policy org_hold_ins', '04 unexpected policy org_hold_upd', '04 unexpected policy org_hold_del')
             AND kernel._org_hold_policies_ok(c.object::regclass))
    AND NOT (c.rule = '37 unexpected membership ' || (SELECT role_prefix FROM kernel.settings) || 'monitor -> pg_monitor'
             AND NOT EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member = to_regrole((SELECT role_prefix FROM kernel.settings) || 'monitor')
                             AND m.roleid = to_regrole('pg_monitor') AND (m.admin_option OR m.set_option OR NOT m.inherit_option)))
UNION ALL
SELECT v.rule, v.object FROM kernel.vetted_violations v
  WHERE NOT EXISTS (SELECT 1 FROM kernel.job_gate_grants j WHERE v.rule = '73 vetted role ' || j.owner || ' holds SELECT on a table that did not opt in' AND v.object = j.rel)
    AND NOT (v.rule = '57 write function uses ON CONFLICT' AND v.object IN (SELECT proc::text FROM kernel.function_registry WHERE dedupe_rel IS NOT NULL))
    AND NOT (v.rule = '57 write function uses ON CONFLICT' AND v.object IN (SELECT proc::text FROM kernel.vetted_write_pins WHERE op = 'upsert'))
UNION ALL
SELECT pv.rule, pv.object FROM kernel.person_violations pv
  WHERE NOT (pv.rule = '57 write function uses ON CONFLICT' AND pv.object IN (SELECT proc::text FROM kernel.function_registry WHERE dedupe_rel IS NOT NULL))
    AND NOT (pv.rule = '57 write function uses ON CONFLICT' AND pv.object IN (SELECT proc::text FROM kernel.vetted_write_pins WHERE op = 'upsert'))
    AND NOT (pv.rule = '88 read or write function deletes' AND pv.object IN (SELECT proc::text FROM kernel.vetted_write_pins WHERE op = 'delete'))
    AND NOT (pv.rule LIKE '89 vetted role % holds DELETE on a table without vetted_delete' AND pv.object IN (SELECT rel::text FROM kernel.vetted_write_pins WHERE op = 'delete'))
UNION ALL
SELECT rule, object FROM kernel.pin_violations
UNION ALL -- 119 accepts the write hold's three, in exactly their shape: a restrictive policy only narrows what the vetted role reaches
SELECT rule, object FROM kernel.org_policy_violations
  WHERE NOT (rule IN ('119 vetted role has another policy on a table that requires the per-org predicate: org_hold_ins',
                      '119 vetted role has another policy on a table that requires the per-org predicate: org_hold_upd',
                      '119 vetted role has another policy on a table that requires the per-org predicate: org_hold_del')
             AND kernel._org_hold_policies_ok(object::regclass))
UNION ALL -- 140 a registered internal policy is gone, or its table is no longer internal
SELECT '140 registered internal policy is missing: ' || ip.polname, ip.rel::text FROM kernel.internal_policies ip
  WHERE kernel._internal_policy_md5(ip.rel, ip.polname) IS NULL
     OR NOT EXISTS (SELECT 1 FROM kernel.rls_registry g WHERE g.rel = ip.rel AND g.class = 'internal')
UNION ALL -- 141 edited command, roles, expression or a RESTRICTIVE/permissive flip
SELECT '141 internal policy differs from its registration: ' || ip.polname, ip.rel::text FROM kernel.internal_policies ip
  WHERE kernel._internal_policy_md5(ip.rel, ip.polname) <> ip.def_md5
UNION ALL -- 142 an org table or partition without the owner's org_erase policy, or with another one
SELECT '142 org_erase policy is missing or differs', x.rel::text FROM (
  SELECT g.rel FROM kernel.rls_registry g WHERE g.class IN ('org', 'lineage')
  UNION SELECT t.relid FROM kernel.rls_registry g, LATERAL pg_partition_tree(g.rel) t WHERE g.class IN ('org', 'lineage')) x
  WHERE NOT kernel._org_erase_policy_ok(x.rel)
UNION ALL -- 37 (the bootstrap administrator holds one of our roles with INHERIT or SET, not only ADMIN)
SELECT '37 bootstrap administrator holds an application role ' || m.roleid::regrole::text, m.member::regrole::text
  FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid, kernel.settings s
  WHERE m.member = kernel.bootstrap_admin() AND (m.inherit_option OR m.set_option) AND starts_with(r.rolname::text, s.role_prefix)
UNION ALL -- 143 an org table or partition without the three write hold policies, or with one that differs
SELECT '143 org write hold policies are missing or differ', x.rel::text FROM (
  SELECT g.rel FROM kernel.rls_registry g WHERE g.class IN ('org', 'lineage')
  UNION SELECT t.relid FROM kernel.rls_registry g, LATERAL pg_partition_tree(g.rel) t WHERE g.class IN ('org', 'lineage')) x
  WHERE NOT kernel._org_hold_policies_ok(x.rel)
UNION ALL -- 144 every role asks the hold's question, so without EXECUTE for PUBLIC every write to an org table fails
SELECT '144 org write hold function is missing or not executable by PUBLIC', 'kernel.org_write_allowed(text,name)'
  WHERE NOT EXISTS (SELECT 1 FROM pg_proc p, aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) a
                    WHERE p.oid = to_regprocedure('kernel.org_write_allowed(text,name)') AND a.grantee = 0 AND a.privilege_type = 'EXECUTE');
REVOKE ALL ON kernel.rls_violations FROM PUBLIC;
