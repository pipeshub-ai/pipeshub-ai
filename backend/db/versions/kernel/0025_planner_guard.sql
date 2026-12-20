-- The planner guard of a vetted function (db.lib.vetted PLANNER_GUARD): enable_seqscan = off, enable_indexscan = on and
-- enable_bitmapscan = on. A function-level SET overrides the caller's enable_* settings on entry, and the disabled scan types become
-- a last resort for the planner. That discourages a sequential scan; it does not forbid one: on PostgreSQL 17 and older a disabled
-- scan only costs more (1e10), so extreme cost settings can still choose it, and a table with no usable index is still read. Verify
-- the plan. The guard changes no predicate and no permission; a query whose LIMIT picks among several matching rows needs an
-- ORDER BY to return the same rows under any plan.
--
-- The opt-in is recorded in the function registry (planner_guard, set by the generated SQL from the manifest flag), so the catalog
-- check alone refuses a guard on a function that did not opt in, with no manifest at hand. A prologue cannot opt in.
ALTER TABLE kernel.function_registry ADD COLUMN planner_guard boolean NOT NULL DEFAULT false;
ALTER TABLE kernel.function_registry ADD CONSTRAINT function_registry_planner_guard_not_prologue
  CHECK (NOT planner_guard OR class <> 'prologue') NOT VALID;
ALTER TABLE kernel.function_registry VALIDATE CONSTRAINT function_registry_planner_guard_not_prologue;

CREATE FUNCTION kernel.set_planner_guard(p_proc regprocedure, p_on boolean) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, kernel, pg_temp AS $fn$
BEGIN
  UPDATE kernel.function_registry SET planner_guard = p_on WHERE proc = p_proc;
  IF NOT FOUND THEN RAISE EXCEPTION 'set_planner_guard: % is not registered', p_proc; END IF;
END $fn$;
REVOKE ALL ON FUNCTION kernel.set_planner_guard(regprocedure, boolean) FROM PUBLIC;

-- Check 99: a SECURITY DEFINER function sets only search_path, plan_cache_mode and standard_conforming_strings, plus the whole
-- planner guard (all three settings, exactly these values) when its registry row opted in. The manifest check (71) holds the
-- registry flag and the function's settings to the manifest's planner_guard flag.
-- kernel_0024's view, written out with those edits (the rest as pg_get_viewdef prints it), so the revision runs no dynamic SQL:
--   fn: g.planner_guard
--   WHERE (c.c !~ '^(search_path|plan_cache_mode|standard_conforming_strings)=')
--     AND NOT (fn.planner_guard AND c.c = ANY (<the guard>) AND fn.proconfig @> <the guard>)
CREATE OR REPLACE VIEW kernel.person_violations WITH (security_invoker = true) AS
WITH RECURSIVE s AS (
         SELECT settings.one,
            settings.owner,
            settings.migrate,
            settings.app_group,
            settings.jobs,
            settings.role_prefix,
            settings.vetted_prefix,
            settings.backup,
            settings.restore,
            settings.ro,
            settings.services,
            settings.admins,
            settings.extensions,
            settings.org_id_pattern
           FROM kernel.settings
        ), nsp AS (
         SELECT n.oid,
            n.nspname
           FROM pg_namespace n
          WHERE ((n.nspname <> ALL (ARRAY['pg_catalog'::name, 'information_schema'::name, 'pg_toast'::name])) AND (n.nspname !~~ 'pg_temp%'::text) AND (n.nspname !~~ 'pg_toast_temp%'::text))
        ), admin_roles AS (
         SELECT r.oid
           FROM pg_roles r,
            s
          WHERE (r.rolname = ANY (s.admins))
        ), trusted AS (
         SELECT r.oid
           FROM pg_roles r,
            s
          WHERE ((r.rolname = s.owner) OR (r.rolname = s.migrate) OR (r.rolname = s.backup) OR (r.rolname = s.restore) OR (r.rolname ~~ (s.vetted_prefix || '%'::text)))
        ), rall AS (
         SELECT r.oid
           FROM pg_roles r
          WHERE ((NOT r.rolsuper) AND (r.rolname !~~ 'pg\_%'::text) AND (r.oid IS DISTINCT FROM kernel.bootstrap_admin()))
        ), actors AS (
         SELECT rall.oid
           FROM rall
          WHERE ((NOT (rall.oid IN ( SELECT trusted.oid
                   FROM trusted))) AND (NOT (rall.oid IN ( SELECT admin_roles.oid
                   FROM admin_roles))))
        ), reach AS (
         WITH RECURSIVE t(actor, role) AS (
                 SELECT a.oid,
                    a.oid
                   FROM rall a
                UNION
                 SELECT t_1.actor,
                    m.roleid
                   FROM (t t_1
                     JOIN pg_auth_members m ON ((m.member = t_1.role)))
                )
         SELECT t.actor,
            t.role
           FROM t
        ), reach_roles AS (
         SELECT DISTINCT reach.role AS oid
           FROM reach
          WHERE (reach.actor IN ( SELECT actors.oid
                   FROM actors))
        ), vetted_roles AS (
         SELECT r.oid,
            r.rolname
           FROM pg_roles r,
            s
          WHERE (r.rolname ~~ (s.vetted_prefix || '%'::text))
        ), glob AS (
         SELECT c.oid,
            c.relname,
            n.nspname,
            g.person,
            g.vetted_delete,
            g.vetted_write
           FROM ((kernel.rls_registry g
             JOIN pg_class c ON ((c.oid = (g.rel)::oid)))
             JOIN pg_namespace n ON ((n.oid = c.relnamespace)))
          WHERE (g.class = 'global'::text)
        ), person_views AS (
         SELECT w.ev_class AS oid,
            d.refobjid AS base
           FROM (pg_depend d
             JOIN pg_rewrite w ON ((w.oid = d.objid)))
          WHERE ((d.classid = ('pg_rewrite'::regclass)::oid) AND (d.refclassid = ('pg_class'::regclass)::oid) AND (d.refobjid IN ( SELECT glob.oid
                   FROM glob
                  WHERE glob.person)) AND (w.ev_class <> d.refobjid))
        UNION
         SELECT w.ev_class,
            pv.base
           FROM ((person_views pv
             JOIN pg_depend d ON (((d.refobjid = pv.oid) AND (d.classid = ('pg_rewrite'::regclass)::oid) AND (d.refclassid = ('pg_class'::regclass)::oid))))
             JOIN pg_rewrite w ON ((w.oid = d.objid)))
          WHERE (w.ev_class <> pv.oid)
        ), inv AS (
         SELECT p.oid,
            ((p.oid)::regprocedure)::text AS name,
            kernel.src_text(p.prosrc) AS src,
            p.prosrc,
            COALESCE(p.proacl, acldefault('f'::"char", p.proowner)) AS acl
           FROM (pg_proc p
             JOIN nsp n ON ((n.oid = p.pronamespace)))
          WHERE ((NOT p.prosecdef) AND (p.prokind = ANY (ARRAY['f'::"char", 'p'::"char"])) AND (p.prolang IN ( SELECT pg_language.oid
                   FROM pg_language
                  WHERE (pg_language.lanname = ANY (ARRAY['sql'::name, 'plpgsql'::name])))))
        UNION
         SELECT p.oid,
            ((p.oid)::regprocedure)::text AS oid,
            kernel.src_text(p.prosrc) AS src_text,
            p.prosrc,
            acldefault('f'::"char", p.proowner) AS acldefault
           FROM (((pg_trigger t
             JOIN pg_proc p ON ((p.oid = t.tgfoid)))
             JOIN pg_class c ON ((c.oid = t.tgrelid)))
             JOIN nsp n ON ((n.oid = c.relnamespace)))
          WHERE ((NOT t.tgisinternal) AND (NOT p.prosecdef) AND (p.prolang IN ( SELECT pg_language.oid
                   FROM pg_language
                  WHERE (pg_language.lanname = ANY (ARRAY['sql'::name, 'plpgsql'::name])))))
        ), fn AS (
         SELECT p.oid,
            ((p.oid)::regprocedure)::text AS name,
            p.proname,
            p.proowner,
            p.prosrc,
            kernel.src_text(p.prosrc) AS src,
            kernel.src_text(p.prosrc, true) AS srck,
            n.nspname,
            g.class,
            g.scope,
            g.person_effect,
            g.dedupe_rel,
            g.planner_guard,
            p.proconfig,
            p.pronargs,
            p.proretset,
            p.prorettype,
            p.proargnames,
            p.proargmodes,
            COALESCE(p.proacl, acldefault('f'::"char", p.proowner)) AS acl
           FROM ((pg_proc p
             JOIN nsp n ON ((n.oid = p.pronamespace)))
             LEFT JOIN kernel.function_registry g ON (((g.proc)::oid = p.oid)))
          WHERE p.prosecdef
        ), chk AS (
         SELECT fn.name,
            fn.src,
            fn.prosrc
           FROM fn
        UNION ALL
         SELECT i.name,
            i.src,
            i.prosrc
           FROM inv i
          WHERE (EXISTS ( SELECT 1
                   FROM aclexplode(i.acl) x(grantor, grantee, privilege_type, is_grantable)
                  WHERE ((x.privilege_type = 'EXECUTE'::text) AND ((x.grantee = (0)::oid) OR (x.grantee IN ( SELECT vetted_roles.oid
                           FROM vetted_roles))))))
        ), can_exec AS (
         SELECT fn.oid AS fn,
            r.oid AS role
           FROM fn,
            ( SELECT actors.oid
                   FROM actors
                UNION
                 SELECT r2.oid
                   FROM pg_roles r2,
                    s
                  WHERE ((r2.rolname = s.backup) OR (r2.rolname = s.restore))) r
          WHERE (EXISTS ( SELECT 1
                   FROM aclexplode(fn.acl) x(grantor, grantee, privilege_type, is_grantable)
                  WHERE ((x.privilege_type = 'EXECUTE'::text) AND (x.grantee <> (0)::oid) AND (x.grantee IN ( SELECT reach.role
                           FROM reach
                          WHERE (reach.actor = r.oid))))))
        ), cat AS (
         SELECT '76 person table has an org_id column'::text AS rule,
            ((glob.oid)::regclass)::text AS object
           FROM glob
          WHERE (glob.person AND (EXISTS ( SELECT 1
                   FROM pg_attribute a
                  WHERE ((a.attrelid = glob.oid) AND (a.attname = 'org_id'::name) AND (NOT a.attisdropped)))))
        UNION ALL
         SELECT '77 person function is not global scope'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.person_effect IS NOT NULL) AND (fn.scope IS DISTINCT FROM 'global'::text))
        UNION ALL
         SELECT '78 person function does not read app.user_id'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.person_effect = ANY (ARRAY['read'::text, 'self'::text, 'admin'::text])) AND (fn.srck !~ 'app\.user_id'::text))
        UNION ALL
         SELECT '79 person function does not resolve the acting principal'::text AS text,
            fn.name
           FROM fn
          WHERE (((fn.person_effect = ANY (ARRAY['read'::text, 'self'::text])) AND (fn.src !~ 'v_actor'::text)) OR ((fn.person_effect = 'admin'::text) AND (fn.src !~ 'v_admin'::text)))
        UNION ALL
         SELECT '80 person write does not take the per-email advisory lock'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.person_effect = ANY (ARRAY['self'::text, 'admin'::text, 'preorg'::text])) AND ((fn.src !~* (('pg_advisory_xact_lock\s*\(\s*7350\s*,\s*hashtext\s*\(\s*('::text || COALESCE(array_to_string(fn.proargnames, '|'::text), '-'::text)) || ')\s*\)\s*\)'::text)) OR (fn.src ~* '\m(insert\s+into|update|delete\s+from)\M[\s\S]*pg_advisory_xact_lock'::text)))
        UNION ALL
         SELECT '81 person write has no membership proof'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.person_effect = ANY (ARRAY['self'::text, 'admin'::text])) AND (fn.src !~ 'v_member'::text))
        UNION ALL
         SELECT '82 admin effect writes no audit row'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.person_effect = 'admin'::text) AND (fn.src !~* 'insert\s+into\s+\S+\s*\(\s*org_id,\s*actor_id,\s*target_email,\s*effect\s*\)'::text))
        UNION ALL
         SELECT '83 admin effect is not in the closed list'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.person_effect = 'admin'::text) AND (fn.srck !~ '''(unblock|role_change|admin_signout|clear_if_last)'''::text))
        UNION ALL
         SELECT '84 pre-org person function returns a value'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.person_effect = 'preorg'::text) AND (fn.prorettype <> ('void'::regtype)::oid) AND (fn.proname <> 'consume_otp'::name))
        UNION ALL
         SELECT '84 pre-org person function runs with an org set'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.person_effect = 'preorg'::text) AND (fn.src !~ 'v_org IS NOT NULL'::text))
        UNION ALL
         SELECT ('85 person function takes a caller-chosen limit '::text || a.name),
            fn.name
           FROM fn,
            LATERAL unnest(fn.proargnames) WITH ORDINALITY a(name, i)
          WHERE ((fn.person_effect IS NOT NULL) AND (COALESCE(fn.proargmodes[a.i], 'i'::"char") = ANY (ARRAY['i'::"char", 'b'::"char", 'v'::"char"])) AND (a.name ~* '(^|_)(limit|threshold|cap|max|min|count|size|top|offset|page)($|_)'::text))
        UNION ALL
         SELECT '85 person read function has a LIMIT that is not a constant'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.person_effect = 'read'::text) AND fn.proretset AND (( SELECT count(*) AS count
                   FROM regexp_matches(fn.src, '\mlimit\M'::text, 'gi'::text) regexp_matches(regexp_matches)) <> ( SELECT count(*) AS count
                   FROM regexp_matches(fn.src, '\mlimit\s+\d+\s*(;|\)|offset\M)'::text, 'gi'::text) regexp_matches(regexp_matches))))
        UNION ALL
         SELECT (('31 jobs role can execute a '::text || COALESCE(fn.class, 'unregistered'::text)) || '-class function'::text),
            fn.name
           FROM (fn
             JOIN can_exec x ON ((x.fn = fn.oid))),
            s
          WHERE ((x.role = (to_regrole((s.jobs)::text))::oid) AND (x.role <> fn.proowner) AND (fn.class IS DISTINCT FROM 'jobs'::text) AND (fn.class IS DISTINCT FROM 'prologue'::text))
        UNION ALL
         SELECT '31 function of a global table''s vetted owner writes that table and is neither jobs nor write class'::text AS text,
            fn.name
           FROM fn,
            glob,
            s
          WHERE ((fn.proowner = (to_regrole((s.vetted_prefix || (glob.nspname)::text)))::oid) AND (fn.class IS DISTINCT FROM 'jobs'::text) AND (fn.class IS DISTINCT FROM 'write'::text) AND (fn.src ~* (((('\m(insert\s+into|update|delete\s+from)\s+('::text || (glob.nspname)::text) || '\.)?'::text) || (glob.relname)::text) || '\M'::text)))
        UNION ALL
         SELECT '31 jobs-class function that writes a person table or deletes is not named import_* (writes) or sweep_* (deletes)'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.class = 'jobs'::text) AND (NOT (( SELECT bool_or((fn.src ~* (((('\m(insert into|update)\s+('::text || (g.nspname)::text) || '\.)?'::text) || (g.relname)::text) || '\M'::text))) AS bool_or
                   FROM glob g
                  WHERE g.person) IS DISTINCT FROM true)) AND (NOT ((fn.proname ~ '^import_'::text) AND (fn.src !~* '\m(delete from|truncate)\M'::text))))
        UNION ALL
         SELECT '31 jobs-class function that deletes is not a sweep_* function'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.class = 'jobs'::text) AND (fn.src ~* '\m(delete from|truncate)\M'::text) AND (fn.proname !~ '^sweep_'::text))
        UNION ALL
         SELECT '31 sweep function writes a person table'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.class = 'jobs'::text) AND (fn.proname ~ '^sweep_'::text) AND (NOT (( SELECT bool_or((fn.src ~* (((('\m(insert into|update)\s+('::text || (g.nspname)::text) || '\.)?'::text) || (g.relname)::text) || '\M'::text))) AS bool_or
                   FROM glob g
                  WHERE g.person) IS DISTINCT FROM true)))
        UNION ALL
         SELECT '31 import function does not refuse unless a job is running'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.class = 'jobs'::text) AND (fn.proname ~ '^import_'::text) AND (fn.src !~* 'platform\.jobs'::text))
        UNION ALL
         SELECT '31 import function deletes'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.class = 'jobs'::text) AND (fn.proname ~ '^import_'::text) AND (fn.src ~* '\m(delete\s+from|truncate)\M'::text))
        UNION ALL
         SELECT '31 sweep function takes arguments or has no fixed expiry predicate'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.class = 'jobs'::text) AND (fn.proname ~ '^sweep_'::text) AND ((fn.pronargs > 0) OR (fn.src ~* '\mdelete\s+from\M[\s\S]*\mdelete\s+from\M'::text) OR (fn.src !~* '\mdelete\s+from\s+[a-z_][a-z0-9_.]*\s+where\s+[a-z_][a-z0-9_.]*\s*<=?\s*(now\s*\(\s*\)|current_timestamp)(\s*-\s*interval\s+'''')?\s*;'::text) OR (( SELECT count(*) AS count
                   FROM regexp_matches(fn.src, '\minterval\M'::text, 'gi'::text) regexp_matches(regexp_matches)) <> ( SELECT count(*) AS count
                   FROM regexp_matches(fn.srck, '\minterval\s+''[0-9]+\s+(second|minute|hour|day|week|month|year)s?'''::text, 'gi'::text) regexp_matches(regexp_matches))) OR (fn.src ~* '\m(insert\s+into|update|merge)\M'::text)))
        UNION ALL
         SELECT '88 read or write function deletes'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.class = ANY (ARRAY['read'::text, 'write'::text])) AND (fn.src ~* '\m(delete\s+from|truncate)\M'::text))
        UNION ALL
         SELECT (((('89 vetted role '::text || ((a.grantee)::regrole)::text) || ' holds '::text) || a.privilege_type) || ' on a table without vetted_delete'::text),
            ((c.oid)::regclass)::text AS oid
           FROM ((pg_class c
             JOIN nsp n ON ((n.oid = c.relnamespace)))
             JOIN kernel.rls_registry r ON (((r.rel)::oid = c.oid))),
            LATERAL aclexplode(c.relacl) a(grantor, grantee, privilege_type, is_grantable)
          WHERE ((a.grantee IN ( SELECT vetted_roles.oid
                   FROM vetted_roles)) AND (a.privilege_type = ANY (ARRAY['DELETE'::text, 'TRUNCATE'::text])) AND (NOT (r.vetted_delete AND (r.class = 'global'::text))))
        UNION ALL
         SELECT '90 dedupe table is not an external-issuer exemption'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.dedupe_rel IS NOT NULL) AND (NOT (EXISTS ( SELECT 1
                   FROM kernel.rls_exemptions e
                  WHERE (((e.rel)::oid = (fn.dedupe_rel)::oid) AND (e.value_source = 'external_issuer'::text))))))
        UNION ALL
         SELECT '90 dedupe table is not a global table without org data'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.dedupe_rel IS NOT NULL) AND ((NOT (EXISTS ( SELECT 1
                   FROM kernel.rls_registry g
                  WHERE (((g.rel)::oid = (fn.dedupe_rel)::oid) AND (g.class = 'global'::text))))) OR (EXISTS ( SELECT 1
                   FROM pg_attribute a
                  WHERE ((a.attrelid = (fn.dedupe_rel)::oid) AND (a.attname = 'org_id'::name) AND (NOT a.attisdropped))))))
        UNION ALL
         SELECT '90 dedupe function returns more than the answer'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.dedupe_rel IS NOT NULL) AND ((fn.prorettype <> ('boolean'::regtype)::oid) OR fn.proretset))
        UNION ALL
         SELECT '90 dedupe function writes a table other than its own'::text AS text,
            fn.name
           FROM fn,
            LATERAL regexp_matches(fn.src, '\m(?:insert\s+into|update|delete\s+from)\s+([a-z_][a-z0-9_.]*)'::text, 'gi'::text) m(g)
          WHERE ((fn.dedupe_rel IS NOT NULL) AND (m.g[1] !~* (((('^('::text || (fn.nspname)::text) || '\.)?'::text) || (( SELECT pg_class.relname
                   FROM pg_class
                  WHERE (pg_class.oid = (fn.dedupe_rel)::oid)))::text) || '$'::text)))
        UNION ALL
         SELECT '90 dedupe function updates on conflict'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.dedupe_rel IS NOT NULL) AND (fn.src ~* 'do\s+update'::text))
        UNION ALL
         SELECT '32 prologue function is not SECURITY DEFINER'::text AS text,
            ((p.oid)::regprocedure)::text AS oid
           FROM (pg_proc p
             JOIN kernel.function_registry g ON (((g.proc)::oid = p.oid)))
          WHERE ((g.class = 'prologue'::text) AND (NOT p.prosecdef))
        UNION ALL
         SELECT '32 prologue function takes no shared advisory barrier'::text AS text,
            ((p.oid)::regprocedure)::text AS oid
           FROM (pg_proc p
             JOIN kernel.function_registry g ON (((g.proc)::oid = p.oid)))
          WHERE ((g.class = 'prologue'::text) AND (kernel.src_text(p.prosrc) !~* 'pg_try_advisory_xact_lock_shared\s*\(\s*\d+\s*,\s*\d+\s*\)'::text))
        UNION ALL
         SELECT '32 prologue function does not refuse with 25006'::text AS text,
            ((p.oid)::regprocedure)::text AS oid
           FROM (pg_proc p
             JOIN kernel.function_registry g ON (((g.proc)::oid = p.oid)))
          WHERE ((g.class = 'prologue'::text) AND (kernel.src_text(p.prosrc, true) !~ '25006'::text))
        UNION ALL
         SELECT '32 application role can read a table the fence reads'::text AS text,
            (v.rel)::text AS rel
           FROM kernel.vetted_extension_reads v,
            pg_class c,
            LATERAL aclexplode(c.relacl) a(grantor, grantee, privilege_type, is_grantable)
          WHERE ((c.oid = (v.rel)::oid) AND ((a.grantee = (0)::oid) OR (a.grantee IN ( SELECT reach_roles.oid
                   FROM reach_roles))))
        UNION ALL
         SELECT ('94 function outside the person functions names the person table '::text || (glob.relname)::text),
            fn.name
           FROM fn,
            glob
          WHERE (glob.person AND (fn.person_effect IS NULL) AND (fn.class IS DISTINCT FROM 'jobs'::text) AND (fn.src ~* (((('\m('::text || (glob.nspname)::text) || '\.)?'::text) || (glob.relname)::text) || '\M'::text)))
        UNION ALL
         SELECT ('95 global or jobs function writes the org-scoped table '::text || (c.relname)::text),
            fn.name
           FROM fn,
            (kernel.rls_registry g
             JOIN pg_class c ON ((c.oid = (g.rel)::oid)))
          WHERE ((g.class = ANY (ARRAY['org'::text, 'lineage'::text])) AND ((fn.scope = 'global'::text) OR (fn.class = 'jobs'::text)) AND (fn.person_effect IS DISTINCT FROM 'self'::text) AND (fn.person_effect IS DISTINCT FROM 'admin'::text) AND (fn.src ~* (('\m(insert\s+into|update|delete\s+from)\s+([a-z_][a-z0-9_]*\.)?'::text || (c.relname)::text) || '\M'::text)))
        UNION ALL
         SELECT (('96 application role or PUBLIC holds '::text || a.privilege_type) || ' on the jobs table'::text),
            ((c.oid)::regclass)::text AS oid
           FROM (pg_class c
             JOIN pg_namespace n ON (((n.oid = c.relnamespace) AND (n.nspname = 'platform'::name) AND (c.relname = 'jobs'::name)))),
            LATERAL aclexplode(c.relacl) a(grantor, grantee, privilege_type, is_grantable)
          WHERE ((a.grantee = (0)::oid) OR (a.grantee IN ( SELECT reach_roles.oid
                   FROM reach_roles)))
        UNION ALL
         SELECT '97 routine owned by a vetted role is not SECURITY DEFINER'::text AS text,
            ((p.oid)::regprocedure)::text AS oid
           FROM (pg_proc p
             JOIN pg_namespace n ON ((n.oid = p.pronamespace)))
          WHERE ((p.proowner IN ( SELECT vetted_roles.oid
                   FROM vetted_roles)) AND (NOT p.prosecdef) AND (p.prokind = ANY (ARRAY['f'::"char", 'p'::"char"])))
        UNION ALL
         SELECT '97 invoker routine that writes can be called by a vetted role or PUBLIC'::text AS text,
            i.name
           FROM inv i
          WHERE ((i.src ~* '\m(insert into|update [a-z_][a-z0-9_.]*( as)?( [a-z_][a-z0-9_]*)? set|delete from|truncate|merge|execute|call|copy)\M'::text) AND (NOT (EXISTS ( SELECT 1
                   FROM kernel.trigger_exemptions te
                  WHERE (((te.proc)::oid = i.oid) AND (te.body_md5 = md5(i.prosrc)))))) AND (EXISTS ( SELECT 1
                   FROM aclexplode(i.acl) x(grantor, grantee, privilege_type, is_grantable)
                  WHERE ((x.privilege_type = 'EXECUTE'::text) AND ((x.grantee = (0)::oid) OR (x.grantee IN ( SELECT vetted_roles.oid
                           FROM vetted_roles)))))))
        UNION ALL
         SELECT ('97 invoker routine that can be called by a vetted role or PUBLIC names the person table '::text || (g.relname)::text),
            i.name
           FROM inv i,
            glob g
          WHERE (g.person AND (i.src ~* (((('\m('::text || (g.nspname)::text) || '\.)?'::text) || (g.relname)::text) || '\M'::text)) AND (EXISTS ( SELECT 1
                   FROM aclexplode(i.acl) x(grantor, grantee, privilege_type, is_grantable)
                  WHERE ((x.privilege_type = 'EXECUTE'::text) AND ((x.grantee = (0)::oid) OR (x.grantee IN ( SELECT vetted_roles.oid
                           FROM vetted_roles)))))))
        UNION ALL
         SELECT ('97 invoker routine that can be called by a vetted role or PUBLIC names the kernel table '::text || (c.relname)::text),
            i.name
           FROM inv i,
            (pg_class c
             JOIN pg_namespace n ON ((n.oid = c.relnamespace)))
          WHERE ((n.nspname = 'kernel'::name) AND (c.relkind = ANY (ARRAY['r'::"char", 'p'::"char", 'v'::"char"])) AND (i.src ~* (('\mkernel\.'::text || (c.relname)::text) || '\M'::text)) AND (EXISTS ( SELECT 1
                   FROM aclexplode(i.acl) x(grantor, grantee, privilege_type, is_grantable)
                  WHERE ((x.privilege_type = 'EXECUTE'::text) AND ((x.grantee = (0)::oid) OR (x.grantee IN ( SELECT vetted_roles.oid
                           FROM vetted_roles)))))))
        UNION ALL
         SELECT ('99 SECURITY DEFINER function sets '::text || split_part(c.c, '='::text, 1)),
            fn.name
           FROM fn,
            LATERAL unnest(fn.proconfig) c(c)
          WHERE ((c.c !~ '^(search_path|plan_cache_mode|standard_conforming_strings)='::text) AND (NOT (COALESCE(fn.planner_guard, false) AND (c.c = ANY (ARRAY['enable_seqscan=off'::text, 'enable_indexscan=on'::text, 'enable_bitmapscan=on'::text])) AND (fn.proconfig @> ARRAY['enable_seqscan=off'::text, 'enable_indexscan=on'::text, 'enable_bitmapscan=on'::text]))))
        UNION ALL
         SELECT '99 SECURITY DEFINER function does not set standard_conforming_strings = on'::text AS text,
            fn.name
           FROM fn
          WHERE (NOT ('standard_conforming_strings=on'::text = ANY (COALESCE(fn.proconfig, '{}'::text[]))))
        UNION ALL
         SELECT ('98 function body uses a construct the checks cannot classify: '::text || m.g[1]),
            chk.name
           FROM chk,
            LATERAL regexp_matches(chk.src, '(\m(?:merge|only|fetch|offset|call)\M|"|\mu&|\m(?:update|from|join|into)\s+[a-z_][a-z0-9_.]*\*)'::text, 'gi'::text) m(g)
        UNION ALL
         SELECT '98 function body uses a construct the checks cannot classify: dollar quote'::text AS text,
            chk.name
           FROM chk
          WHERE (chk.prosrc ~ '\$([^\x01-\x7f]|[A-Za-z_$])'::text)
        UNION ALL
         SELECT '98 function body uses a construct the checks cannot classify: E string'::text AS text,
            chk.name
           FROM chk
          WHERE (chk.prosrc ~* '(^|[^A-Za-z0-9_''.$])e'''::text)
        UNION ALL
         SELECT ('94 view over the person table '::text || (glob.relname)::text),
            ((pv.oid)::regclass)::text AS oid
           FROM (person_views pv
             JOIN glob ON ((glob.oid = pv.base)))
          WHERE glob.person
        UNION ALL
         SELECT '56 read/write/jobs function builds SQL dynamically'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.class = ANY (ARRAY['read'::text, 'write'::text, 'jobs'::text])) AND (fn.src ~* '\mexecute\M|\mformat\s*\(|\m(query|cursor|table|schema|database)_to_xml\w*'::text))
        UNION ALL
         SELECT '57 write function uses ON CONFLICT'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.class = 'write'::text) AND (fn.src ~* '\mon conflict\M'::text))
        UNION ALL
         SELECT '36 read-class function body has DML or dynamic SQL'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.class = 'read'::text) AND (fn.src ~* '\m(insert into|delete from|truncate|execute|copy|merge)\M|\mupdate [a-z_][a-z0-9_.]*( as)?( [a-z_][a-z0-9_]*)? set\M'::text))
        UNION ALL
         SELECT '61 global function matches by pattern, not by exact key'::text AS text,
            fn.name
           FROM fn
          WHERE ((fn.scope = 'global'::text) AND (fn.class = ANY (ARRAY['read'::text, 'write'::text])) AND (fn.src ~* '\m(i?like|similar to)\M|\s!?~\*?\s'::text))
        UNION ALL
         SELECT '91 text column takes its default from a shared sequence'::text AS text,
            ((((c.oid)::regclass)::text || '.'::text) || (a.attname)::text)
           FROM (((pg_attrdef d
             JOIN pg_attribute a ON (((a.attrelid = d.adrelid) AND (a.attnum = d.adnum))))
             JOIN pg_class c ON ((c.oid = d.adrelid)))
             JOIN nsp n ON ((n.oid = c.relnamespace)))
          WHERE ((a.atttypid = ANY (ARRAY[('text'::regtype)::oid, ('character varying'::regtype)::oid, ('character'::regtype)::oid])) AND (NOT a.attisdropped) AND (EXISTS ( SELECT 1
                   FROM (pg_depend dp
                     JOIN pg_class sq ON (((sq.oid = dp.refobjid) AND (sq.relkind = 'S'::"char"))))
                  WHERE ((dp.classid = ('pg_attrdef'::regclass)::oid) AND (dp.objid = d.oid) AND (dp.refclassid = ('pg_class'::regclass)::oid)))) AND (NOT (EXISTS ( SELECT 1
                   FROM kernel.sequence_waivers w
                  WHERE (((w.rel)::oid = c.oid) AND (w.attname = a.attname) AND (EXISTS ( SELECT 1
                           FROM pg_depend dp
                          WHERE ((dp.classid = ('pg_attrdef'::regclass)::oid) AND (dp.objid = d.oid) AND (dp.refobjid = (w.seq)::oid)))))))))
        UNION ALL
         SELECT '92 waived sequence no longer feeds its column'::text AS text,
            (w.seq)::text AS seq
           FROM kernel.sequence_waivers w
          WHERE (NOT (EXISTS ( SELECT 1
                   FROM ((pg_attrdef d
                     JOIN pg_attribute a ON (((a.attrelid = d.adrelid) AND (a.attnum = d.adnum))))
                     JOIN pg_depend dp ON (((dp.classid = ('pg_attrdef'::regclass)::oid) AND (dp.objid = d.oid) AND (dp.refobjid = (w.seq)::oid))))
                  WHERE ((d.adrelid = (w.rel)::oid) AND (a.attname = w.attname)))))
        UNION ALL
         SELECT '92 waived sequence feeds another column'::text AS text,
            (w.seq)::text AS seq
           FROM kernel.sequence_waivers w
          WHERE (EXISTS ( SELECT 1
                   FROM (pg_depend dp
                     JOIN pg_attrdef d ON (((d.oid = dp.objid) AND (dp.classid = ('pg_attrdef'::regclass)::oid))))
                  WHERE ((dp.refobjid = (w.seq)::oid) AND (NOT ((d.adrelid = (w.rel)::oid) AND (d.adnum = ( SELECT pg_attribute.attnum
                           FROM pg_attribute
                          WHERE ((pg_attribute.attrelid = (w.rel)::oid) AND (pg_attribute.attname = w.attname)))))))))
        UNION ALL
         SELECT '93 session-level advisory lock'::text AS text,
            fn.name
           FROM fn
          WHERE (fn.src ~* 'pg_(try_)?advisory_(lock|unlock)\w*\s*\('::text)
        UNION ALL
         SELECT '93 advisory lock key is not (registered class literal, object)'::text AS text,
            fn.name
           FROM fn,
            LATERAL regexp_matches(fn.src, 'pg_(?:try_)?advisory_xact_lock(?:_shared)?\s*\(\s*([^,)]{0,12}[,)]?)'::text, 'gi'::text) m(g)
          WHERE (m.g[1] !~ '^\d+,'::text)
        UNION ALL
         SELECT (('93 advisory lock class '::text || rtrim(m.g[1], ','::text)) || ' is not registered'::text),
            fn.name
           FROM fn,
            LATERAL regexp_matches(fn.src, 'pg_(?:try_)?advisory_xact_lock(?:_shared)?\s*\(\s*([^,)]{0,12}[,)]?)'::text, 'gi'::text) m(g)
          WHERE ((m.g[1] ~ '^\d+,'::text) AND (NOT (EXISTS ( SELECT 1
                   FROM kernel.lock_keys k
                  WHERE ((k.class_id)::text = rtrim(m.g[1], ','::text))))))
        )
 SELECT rule,
    object
   FROM cat;
