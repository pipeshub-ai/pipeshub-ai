-- generated from the manifest by python -m db.lib.vetted render: edit the manifest, not this file
GRANT pipeshub_vetted_retrieval TO pipeshub_owner WITH SET TRUE;
GRANT USAGE ON SCHEMA retrieval TO pipeshub_vetted_retrieval;           -- the body names objects of its own schema
GRANT CREATE ON SCHEMA retrieval TO pipeshub_vetted_retrieval;
SET LOCAL ROLE pipeshub_vetted_retrieval;
CREATE FUNCTION retrieval.search_sparse(p_collection smallint, p_terms bigint[], p_weights real[], p_apps text[], p_groups text[], p_roots text[], p_direct text[], p_must_vrids text[], p_leg int)
RETURNS TABLE (point_sk bigint, score double precision) LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, retrieval, pg_temp
SET standard_conforming_strings = on
SET plan_cache_mode = force_custom_plan
AS $fn$
DECLARE v_org text := NULLIF(current_setting('app.org_id', true), '');
BEGIN
  IF p_collection IS NULL THEN RAISE EXCEPTION 'search_sparse: p_collection is required' USING ERRCODE = '22023'; END IF;
  IF p_collection NOT BETWEEN 1 AND 32767 THEN RAISE EXCEPTION 'search_sparse: p_collection must be 1..32767' USING ERRCODE = '22023'; END IF;
  IF p_terms IS NULL THEN RAISE EXCEPTION 'search_sparse: p_terms is required' USING ERRCODE = '22023'; END IF;
  IF cardinality(p_terms) > 20000 THEN RAISE EXCEPTION 'search_sparse: p_terms takes at most 20000 items' USING ERRCODE = '22023'; END IF;
  IF p_weights IS NULL THEN RAISE EXCEPTION 'search_sparse: p_weights is required' USING ERRCODE = '22023'; END IF;
  IF cardinality(p_weights) > 20000 THEN RAISE EXCEPTION 'search_sparse: p_weights takes at most 20000 items' USING ERRCODE = '22023'; END IF;
  IF p_apps IS NOT NULL AND cardinality(p_apps) > 10000 THEN RAISE EXCEPTION 'search_sparse: p_apps takes at most 10000 items' USING ERRCODE = '22023'; END IF;
  IF p_groups IS NOT NULL AND cardinality(p_groups) > 10000 THEN RAISE EXCEPTION 'search_sparse: p_groups takes at most 10000 items' USING ERRCODE = '22023'; END IF;
  IF p_roots IS NOT NULL AND cardinality(p_roots) > 10000 THEN RAISE EXCEPTION 'search_sparse: p_roots takes at most 10000 items' USING ERRCODE = '22023'; END IF;
  IF p_direct IS NOT NULL AND cardinality(p_direct) > 10000 THEN RAISE EXCEPTION 'search_sparse: p_direct takes at most 10000 items' USING ERRCODE = '22023'; END IF;
  IF p_must_vrids IS NOT NULL AND cardinality(p_must_vrids) > 100000 THEN RAISE EXCEPTION 'search_sparse: p_must_vrids takes at most 100000 items' USING ERRCODE = '22023'; END IF;
  IF p_leg IS NULL THEN RAISE EXCEPTION 'search_sparse: p_leg is required' USING ERRCODE = '22023'; END IF;
  IF p_leg NOT BETWEEN 1 AND 1000 THEN RAISE EXCEPTION 'search_sparse: p_leg must be 1..1000' USING ERRCODE = '22023'; END IF;
  IF v_org IS NULL THEN RETURN; END IF;       -- no org (or someone else's): no rows, the same answer
  DECLARE v_space smallint; v_n bigint; v_kept boolean; v_tomb boolean; v_big boolean; v_tot bigint; v_k int; v_t bigint[]; v_f double precision[];
          v_ub double precision[]; v_df bigint[]; v_nt int; v_j int; v_i int; v_pj double precision; v_sk bigint; v_sc double precision;
          v_bsk bigint[]; v_bsc double precision[]; v_nc int; v_w int; v_cut boolean; v_last double precision; v_sks bigint[];
          v_scs double precision[]; v_theta double precision; v_pids uuid[];
          -- the reader's scope that has no argument, set for the transaction by the lexical leg (lexical.py of the pgvector provider): the stamps of the
          -- groups (scope_filter.py, without its deferral) and the owner and partition the search pins. It decides the term rarity
          -- only; the leg applies the same conditions to the rows it is given
          v_own text[]; v_part text[]; v_sf_on boolean; v_sf_cur text[]; v_sf_opn text[]; v_sf_grp text[]; v_sf_reach text[]; v_sf_exc text[];
          v_sf_pen text[]; v_sf_blk text[]; v_sf_ver text; v_sf_gen text; v_scoped boolean; v_m int; v_sn bigint; v_st bigint[]; v_sdf bigint[];
          v_arms boolean; v_probe boolean; v_kinds int[]; v_mems text[]; v_keys text[]; v_from text; v_c int; v_pts bigint[];
  BEGIN
    IF cardinality(p_terms) < 1 OR cardinality(p_weights) <> cardinality(p_terms) THEN
      RAISE EXCEPTION 'search_sparse: invalid arguments' USING ERRCODE = '22023';
    END IF;
    SELECT o.space_id INTO v_space FROM retrieval.org_spaces o WHERE o.org_id = v_org AND o.role = 'active';
    IF v_space IS NULL THEN RETURN; END IF;
    SELECT coalesce((SELECT s.n_points FROM retrieval.collection_stats s
                      WHERE s.org_id = v_org AND s.collection_id = p_collection AND s.space_id = v_space), 0)
         + coalesce((SELECT sum(d.d) FROM retrieval.lexical_df_delta d
                      WHERE d.org_id = v_org AND d.collection_id = p_collection AND d.space_id = v_space AND d.term = -1), 0)
      INTO v_n;
    -- a search with a scope takes its term rarity from the points of that scope alone (v_sn points, v_sdf of them with the term of v_st), so
    -- its scores depend on nothing outside it; the collection's own counts then only size the work and order the terms.
    v_sf_on := coalesce(current_setting('pipeshub.sf_on', true), '') = 'true';
    v_own := nullif(current_setting('pipeshub.idf_own', true), '')::text[]; v_part := nullif(current_setting('pipeshub.idf_part', true), '')::text[];
    IF v_sf_on THEN     -- version and generation are compared as text: the body casts no text to a number (vetted check 67)
      v_sf_cur := nullif(current_setting('pipeshub.sf_cur', true), '')::text[]; v_sf_opn := nullif(current_setting('pipeshub.sf_opn', true), '')::text[];
      v_sf_grp := nullif(current_setting('pipeshub.sf_grp', true), '')::text[]; v_sf_reach := nullif(current_setting('pipeshub.sf_reach', true), '')::text[];
      v_sf_exc := nullif(current_setting('pipeshub.sf_exc', true), '')::text[]; v_sf_pen := nullif(current_setting('pipeshub.sf_pen', true), '')::text[];
      v_sf_blk := nullif(current_setting('pipeshub.sf_blk', true), '')::text[];
      v_sf_ver := current_setting('pipeshub.sf_ver', true); v_sf_gen := current_setting('pipeshub.sf_gen', true);
      IF num_nulls(v_sf_cur, v_sf_opn, v_sf_grp, v_sf_reach, v_sf_exc, v_sf_pen, v_sf_blk, v_sf_ver, v_sf_gen) > 0 THEN
        RAISE EXCEPTION 'search_sparse: an incomplete scope' USING ERRCODE = '22023';
      END IF;
    END IF;
    v_scoped := v_sf_on OR v_own IS NOT NULL OR v_part IS NOT NULL OR p_apps IS NOT NULL OR p_groups IS NOT NULL OR p_roots IS NOT NULL
                OR p_direct IS NOT NULL OR p_must_vrids IS NOT NULL;
    IF v_scoped THEN
      -- v_pts: the scope's points that have terms, the first v_m by group key and point id (a record id is random, so of a larger scope
      -- they are a sample of its records), whatever groups without such a point lie between them. A scope of at most v_m points is counted whole; the rates of a larger one's
      -- sample stand for it, so the cost does not grow with the scope. v_m depends on the query alone (about 25,000 probes)
      v_m := least(5000, greatest(200, div(25000, cardinality(p_terms))));
      v_arms := NOT (p_apps IS NULL AND p_groups IS NULL AND p_roots IS NULL AND p_direct IS NULL);
      -- the lists of groups to read (kind 0: a group's own key): the narrowing list, or the arms' members, or with stamps and wide arms
      -- (or none) the members the stamps admit, as a group they admit has one of them. The scope is the same whichever is read, since what is
      -- not read is tested on each group (v_probe: the arms are), so the choice sets the cost alone
      v_probe := v_arms AND p_must_vrids IS NOT NULL;
      IF p_must_vrids IS NOT NULL THEN
        SELECT array_agg(0), array_agg(s.m) INTO v_kinds, v_mems FROM (SELECT DISTINCT u.m FROM unnest(p_must_vrids) AS u(m) WHERE u.m IS NOT NULL) s;
      ELSE
        SELECT array_agg(s.kind), array_agg(s.m) INTO v_kinds, v_mems FROM (
          SELECT 1 AS kind, u.m FROM unnest(p_apps) AS u(m) UNION SELECT 2, u.m FROM unnest(p_groups) AS u(m)
          UNION SELECT 3, u.m FROM unnest(p_roots) AS u(m) UNION SELECT 0, u.m FROM unnest(p_direct) AS u(m)) s WHERE s.m IS NOT NULL;
        IF v_sf_on AND (NOT v_arms OR (SELECT count(*) > 10000 FROM (
             SELECT 1 FROM unnest(v_kinds, v_mems) AS s(kind, m) CROSS JOIN LATERAL (
               SELECT 1 FROM retrieval.group_members g WHERE g.org_id = v_org AND g.collection_id = p_collection
                  AND g.kind = s.kind AND g.member_id = s.m LIMIT 10001) x LIMIT 10001) c)) THEN
          v_probe := v_arms;
          SELECT array_agg(s.kind), array_agg(s.m) INTO v_kinds, v_mems FROM (
            SELECT 1 AS kind, u.m FROM unnest(v_sf_opn) AS u(m) UNION SELECT k.k, u.m FROM unnest(v_sf_grp) AS u(m), (VALUES (2), (3)) AS k(k)
            UNION SELECT k.k, u.m FROM unnest(v_sf_reach) AS u(m), (VALUES (4), (5)) AS k(k)) s WHERE s.m IS NOT NULL;
        END IF;
      END IF;
      v_pts := '{}'; v_from := ''; v_c := greatest(16, div(2 * v_m, greatest(cardinality(v_kinds), 1)));
      WHILE cardinality(v_kinds) > 0 LOOP
        -- a window of keys: the next v_c of each list, up to the first key at which a list was cut short, so no key is skipped
        WITH got AS MATERIALIZED (
               SELECT s.kind, s.m, x.group_key, x.i FROM unnest(v_kinds, v_mems) AS s(kind, m) CROSS JOIN LATERAL (
                 SELECT g.group_key, row_number() OVER (ORDER BY g.group_key) AS i FROM retrieval.group_members g
                  WHERE g.org_id = v_org AND g.collection_id = p_collection AND g.kind = s.kind AND g.member_id = s.m AND g.group_key > v_from
                  ORDER BY g.group_key LIMIT v_c) x WHERE s.kind > 0
               UNION ALL SELECT s.kind, s.m, s.m, 1 FROM unnest(v_kinds, v_mems) AS s(kind, m) WHERE s.kind = 0 AND s.m > v_from),
             cut AS (SELECT min(got.group_key) FILTER (WHERE got.i = v_c) AS k FROM got),
             win AS MATERIALIZED (SELECT DISTINCT got.group_key FROM got WHERE (SELECT cut.k FROM cut) IS NULL OR got.group_key <= (SELECT cut.k FROM cut)
                                   ORDER BY got.group_key)
        SELECT (SELECT cut.k FROM cut), ARRAY(
            SELECT k.group_key FROM win k
             WHERE (NOT v_probe OR k.group_key = ANY(p_direct)
                    OR EXISTS (SELECT 1 FROM retrieval.group_members m WHERE m.org_id = v_org AND m.collection_id = p_collection AND m.group_key = k.group_key
                                 AND ((m.kind = 1 AND m.member_id = ANY(p_apps)) OR (m.kind = 2 AND m.member_id = ANY(p_groups))
                                      OR (m.kind = 3 AND m.member_id = ANY(p_roots)))))
               AND (NOT v_sf_on OR EXISTS (SELECT 1 FROM retrieval.point_groups sg
                 WHERE sg.org_id = v_org AND sg.collection_id = p_collection AND sg.group_key = k.group_key
                   AND sg.scope_version::text = v_sf_ver AND sg.scope_generation::text = v_sf_gen
                   AND cardinality(sg.connector_ids) > 0 AND sg.connector_ids <@ v_sf_cur
                   -- a group's own lists are short and the reader's may be long: each of its ids is looked up (hashed), not list by list
                   AND NOT EXISTS (SELECT 1 FROM unnest(sg.path_ids) AS e(i) WHERE e.i = ANY(v_sf_pen))
                   AND ((sg.scope_stamp = 'container' AND NOT (sg.connector_ids && v_sf_blk)
                         AND (EXISTS (SELECT 1 FROM unnest(sg.record_group_ids || sg.root_record_group_ids) AS e(i) WHERE e.i = ANY(v_sf_grp))
                              OR sg.connector_ids && v_sf_opn))
                        OR (sg.scope_stamp IN ('container', 'union', 'intersection', 'override')
                            AND EXISTS (SELECT 1 FROM unnest(sg.acl_scope) AS e(i) WHERE e.i = ANY(v_sf_reach))
                            AND (sg.scope_stamp <> 'container' OR NOT (sg.connector_ids && v_sf_blk)))
                        OR (sg.scope_stamp IN ('union', 'intersection')
                            AND EXISTS (SELECT 1 FROM unnest(sg.path_ids) AS e(i) WHERE e.i = ANY(v_sf_reach))
                            AND NOT EXISTS (SELECT 1 FROM unnest(sg.path_ids) AS e(i) WHERE e.i = ANY(v_sf_exc))))))
             ORDER BY k.group_key LIMIT v_m),
               -- a list with no key left is not read again
               (SELECT array_agg(u.kind ORDER BY u.kind, u.m) FROM (SELECT DISTINCT got.kind, got.m FROM got) u),
               (SELECT array_agg(u.m ORDER BY u.kind, u.m) FROM (SELECT DISTINCT got.kind, got.m FROM got) u)
          INTO v_from, v_keys, v_kinds, v_mems;
        v_pts := v_pts || ARRAY(SELECT x.sk FROM unnest(v_keys) WITH ORDINALITY AS k(group_key, o) CROSS JOIN LATERAL (
                   SELECT p.point_sk AS sk, p.point_id AS pid FROM retrieval.points p
                    WHERE p.org_id = v_org AND p.collection_id = p_collection AND p.group_key = k.group_key AND p.space_id = v_space
                      AND p.lex_terms IS NOT NULL                          -- the points that have terms, as the collection's count
                      AND (v_own IS NULL OR p.owner_id = ANY(v_own)) AND (v_part IS NULL OR p.partition_key = ANY(v_part))
                      AND NOT (v_tomb AND EXISTS (SELECT 1 FROM retrieval.point_tombstones x WHERE x.org_id = v_org AND x.point_sk = p.point_sk))) x
                  ORDER BY k.o, x.pid LIMIT v_m - cardinality(v_pts));
        IF cardinality(v_keys) = v_m THEN v_from := v_keys[v_m]; END IF;            -- the window held more groups: go on from the last one read
        EXIT WHEN v_from IS NULL OR cardinality(v_pts) >= v_m;
        v_c := least(v_c * 4, 10000);
      END LOOP;
      IF NOT (v_arms OR v_sf_on OR p_must_vrids IS NOT NULL) THEN
        v_pts := ARRAY(SELECT p.point_sk FROM retrieval.points p
                        WHERE p.org_id = v_org AND p.collection_id = p_collection AND p.space_id = v_space AND p.lex_terms IS NOT NULL
                          AND (v_own IS NULL OR p.owner_id = ANY(v_own)) AND (v_part IS NULL OR p.partition_key = ANY(v_part))
                          AND NOT (v_tomb AND EXISTS (SELECT 1 FROM retrieval.point_tombstones x WHERE x.org_id = v_org AND x.point_sk = p.point_sk))
                        ORDER BY p.group_key, p.point_id LIMIT v_m);
      END IF;
      v_sn := cardinality(v_pts);
      SELECT array_agg(s.term), array_agg(s.c) INTO v_st, v_sdf FROM (
        SELECT q.term, count(*) AS c FROM (SELECT DISTINCT CASE WHEN t.term > 2147483647 THEN t.term - 4294967296 ELSE t.term END AS term
                                             FROM unnest(p_terms) AS t(term) WHERE t.term IS NOT NULL) q
          CROSS JOIN unnest(v_pts) AS s(sk) CROSS JOIN LATERAL (SELECT 1 FROM retrieval.postings p
                                              WHERE p.org_id = v_org AND p.collection_id = p_collection AND p.space_id = v_space
                                                AND p.term = q.term AND p.point_sk = s.sk LIMIT 1) x
         GROUP BY q.term) s;
    END IF;
    -- a term's frequency is kept (retrieval_0005: folded + deltas, in this statement's snapshot) unless the collection's postings
    -- predate it and recount has not run: then it is the number of the term's postings, counted, and its bound is not known
    SELECT NOT EXISTS (SELECT 1 FROM retrieval.lexical_df_pending x
                        WHERE x.org_id = v_org AND x.collection_id = p_collection AND x.space_id = v_space) INTO v_kept;
    SELECT EXISTS (SELECT 1 FROM retrieval.point_tombstones x WHERE x.org_id = v_org) INTO v_tomb;
    -- the query terms, most common first and those whose bound is not known last: f = query weight x idf, c the frequency,
    -- (the scope's for the idf when there is a scope), ub = |f| x the largest |weight|; a bound is not known when the folded row or any delta of the term lacks it
    SELECT coalesce(array_agg(s.term ORDER BY s.ub IS NULL, s.c DESC, s.o), '{}'), coalesce(array_agg(s.f ORDER BY s.ub IS NULL, s.c DESC, s.o), '{}'),
           coalesce(array_agg(s.ub ORDER BY s.ub IS NULL, s.c DESC, s.o), '{}'), coalesce(array_agg(s.c ORDER BY s.ub IS NULL, s.c DESC, s.o), '{}')
      INTO v_t, v_f, v_ub, v_df
      FROM (SELECT q.term, q.o, d.c, q.qw * i.idf AS f, abs(q.qw * i.idf) * d.wmax AS ub
              FROM (SELECT CASE WHEN t.term > 2147483647 THEN t.term - 4294967296 ELSE t.term END AS term, t.qw, t.o
                      FROM unnest(p_terms, p_weights) WITH ORDINALITY AS t(term, qw, o) WHERE t.term IS NOT NULL AND t.qw IS NOT NULL) q
              CROSS JOIN LATERAL (
                SELECT CASE WHEN v_kept THEN coalesce(f.df, 0) + coalesce(x.d, 0)
                            ELSE (SELECT count(*) FROM retrieval.postings p
                                   WHERE p.org_id = v_org AND p.collection_id = p_collection AND p.space_id = v_space AND p.term = q.term) END AS c,
                       CASE WHEN v_kept AND NOT coalesce(x.unknown, false) AND (f.term IS NULL OR f.wmax IS NOT NULL)
                            THEN greatest(f.wmax, x.wmax) END AS wmax
                  FROM (SELECT sum(t.d) AS d, max(t.wmax) AS wmax, bool_or(t.wmax IS NULL) AS unknown FROM retrieval.lexical_term_delta t
                         WHERE t.org_id = v_org AND t.collection_id = p_collection AND t.space_id = v_space AND t.term = q.term) x
                  LEFT JOIN retrieval.lexical_df f
                    ON f.org_id = v_org AND f.collection_id = p_collection AND f.space_id = v_space AND f.term = q.term
                 LIMIT 1) d       -- LIMIT keeps it from being pulled up: d.c is used three times and is read once per term
              LEFT JOIN unnest(v_st, v_sdf) AS z(term, c) ON z.term = q.term       -- none of the scope's points has it: 0
              CROSS JOIN LATERAL (SELECT ln(greatest(r.n, r.c) + 1) - ln(r.c + 0.5) AS idf
                                    FROM (SELECT CASE WHEN v_scoped THEN v_sn ELSE v_n END AS n,
                                                 CASE WHEN v_scoped THEN coalesce(z.c, 0) ELSE d.c END AS c) r) i
             WHERE d.c > 0) s;
    v_nt := cardinality(v_t);
    IF v_nt = 0 THEN RETURN; END IF;
    -- at most 200,000 postings in all: the exhaustive sum below (v_j = 0) is the cheapest way, unless the arms admit so few points
    -- (at most 100,000 divided by the number of terms, and at most twice as many probes as postings, each of which the sum would
    -- otherwise check) that scoring those points directly is cheaper
    -- (they are counted group by group, a duplicate twice, and only until there are more than v_k)
    v_k := div(100000, v_nt);
    v_tot := (SELECT sum(u) FROM unnest(v_df) u);
    v_big := v_tot > 200000;
    IF NOT (p_apps IS NULL AND p_groups IS NULL AND p_roots IS NULL AND p_direct IS NULL) THEN
      -- one statement per arm: under a UNION ALL of the arms the planner reads an arm's every key (a bitmap over all of an
      -- org-wide reader's groups) before the LIMIT can stop, where an index scan of one arm stops at the first v_k + 1 points
      v_nc := 0;
      FOR v_i IN 1..3 LOOP
        EXIT WHEN v_nc > v_k;
        SELECT v_nc + count(*) INTO v_nc FROM (SELECT 1 FROM retrieval.group_members m
               CROSS JOIN LATERAL (SELECT 1 FROM retrieval.points p
                                    WHERE p.org_id = v_org AND p.collection_id = p_collection AND p.group_key = m.group_key LIMIT v_k + 1) x
               WHERE m.org_id = v_org AND m.collection_id = p_collection AND m.kind = v_i
                 AND m.member_id = ANY(CASE v_i WHEN 1 THEN p_apps WHEN 2 THEN p_groups ELSE p_roots END)
               LIMIT v_k + 1) c;
      END LOOP;
      IF v_nc <= v_k THEN
        SELECT v_nc + count(*) INTO v_nc FROM (SELECT 1 FROM unnest(p_direct) AS g(group_key)
               CROSS JOIN LATERAL (SELECT 1 FROM retrieval.points p
                                    WHERE p.org_id = v_org AND p.collection_id = p_collection AND p.group_key = g.group_key LIMIT v_k + 1) x
               LIMIT v_k + 1) c;
      END IF;
    END IF;
    IF v_nc <= v_k AND (v_big OR v_nc * v_nt <= 2 * v_tot) THEN
      RETURN QUERY
        SELECT a.sk, sum(e.f * x.w) AS sc
          FROM (SELECT p.point_sk AS sk, p.point_id AS pid FROM (
                  SELECT m.group_key FROM retrieval.group_members m
                   WHERE m.org_id = v_org AND m.collection_id = p_collection AND m.kind = 1 AND m.member_id = ANY(p_apps)
                  UNION SELECT m.group_key FROM retrieval.group_members m
                   WHERE m.org_id = v_org AND m.collection_id = p_collection AND m.kind = 2 AND m.member_id = ANY(p_groups)
                  UNION SELECT m.group_key FROM retrieval.group_members m
                   WHERE m.org_id = v_org AND m.collection_id = p_collection AND m.kind = 3 AND m.member_id = ANY(p_roots)
                  UNION SELECT unnest(p_direct)) g
                JOIN retrieval.points p ON p.org_id = v_org AND p.collection_id = p_collection AND p.group_key = g.group_key
               WHERE p.space_id = v_space AND (p_must_vrids IS NULL OR p.group_key = ANY(p_must_vrids))
                 AND NOT (v_tomb AND EXISTS (SELECT 1 FROM retrieval.point_tombstones x WHERE x.org_id = v_org AND x.point_sk = p.point_sk))) a
         CROSS JOIN unnest(v_t, v_f) AS e(term, f)
         CROSS JOIN LATERAL (SELECT q.w FROM retrieval.postings q
                              WHERE q.org_id = v_org AND q.collection_id = p_collection AND q.space_id = v_space
                                AND q.term = e.term AND q.point_sk = a.sk LIMIT 1) x
         GROUP BY a.sk, a.pid ORDER BY sc DESC, a.pid LIMIT p_leg;
      RETURN;
    END IF;
    -- v_j: how many of the most common terms stay out of the candidates (v_pj: the sum of their bounds). First the terms with a bound
    -- whose postings are more than 5 percent of the points, at most 8 (each candidate is probed for each of them), keeping one term in
    v_j := CASE WHEN v_big THEN least(v_nt - 1, 8, (SELECT count(*) FROM unnest(v_ub, v_df) AS u(ub, c) WHERE u.ub IS NOT NULL AND u.c > v_n * 0.05)) ELSE 0 END;
    LOOP
      v_pj := coalesce((SELECT sum(u) FROM unnest(v_ub[1:v_j]) u), 0);
      -- the candidates by partial sum, best first, read as rows (the sort spills to disk, nothing is held here but a window): the best
      -- p_leg * 128 (a top-N sort), then, if they do not decide, all of them. A last row with no point flushes the window: a FOR
      -- query runs as a cursor, which never runs in parallel, so the arms of its UNION ALL come in order. The stream breaks ties by
      -- point_sk (the postings carry no point id) but never decides on it: equal scores are ranked by point id (the window reads it
      -- from the point row it checks anyway), a row is cut only when it scores below the answer, and a pass decides only when the
      -- rows it did not hold score below it too, so a tie wider than the first pass is read in full
      FOREACH v_k IN ARRAY ARRAY[p_leg * 128, NULL] LOOP
        v_sks := '{}'; v_scs := '{}'; v_pids := '{}'; v_theta := NULL; v_bsk := '{}'; v_bsc := '{}'; v_w := p_leg * 2; v_nc := 0; v_cut := false; v_last := NULL;
        FOR v_sk, v_sc IN
          SELECT a.sk, a.sc FROM (
            SELECT x.point_sk AS sk, sum(e.f * x.w) AS sc
              FROM unnest(v_t[v_j + 1:v_nt], v_f[v_j + 1:v_nt]) AS e(term, f) CROSS JOIN LATERAL (
                SELECT p.point_sk, p.w FROM retrieval.postings p
                 WHERE p.org_id = v_org AND p.collection_id = p_collection AND p.space_id = v_space AND p.term = e.term) x
             GROUP BY x.point_sk ORDER BY sc DESC, sk LIMIT v_k) a
          UNION ALL SELECT NULL, NULL
        LOOP
          IF v_sk IS NOT NULL THEN
            -- the rest score at most this partial sum plus v_pj (a margin of 1e-9 covers the rounding of the sums); with no term left
            -- out the partial sum is the score: the rest score at most this one, and one equal to the answer's last may still enter
            IF v_theta IS NOT NULL AND ((v_j = 0 AND v_sc < v_theta)
                                        OR (v_j > 0 AND v_sc + v_pj + 1e-9 * (abs(v_sc) + abs(v_pj) + abs(v_theta)) < v_theta)) THEN
              v_cut := true;
            ELSE
              v_bsk := v_bsk || v_sk; v_bsc := v_bsc || v_sc; v_nc := v_nc + 1; v_last := v_sc;
            END IF;
          END IF;
          IF cardinality(v_bsk) > 0 AND (v_sk IS NULL OR v_cut OR cardinality(v_bsk) >= v_w) THEN
            -- the window's points that pass (the point exists, carries no tombstone whatever the filter, passes the arms), scored on
            -- the left-out terms too, merged into the answer
            SELECT coalesce(array_agg(z.sk ORDER BY z.sc DESC, z.pid), '{}'), coalesce(array_agg(z.sc ORDER BY z.sc DESC, z.pid), '{}'),
                   coalesce(array_agg(z.pid ORDER BY z.sc DESC, z.pid), '{}')
              INTO v_sks, v_scs, v_pids
              FROM (SELECT y.sk, y.sc, y.pid FROM (
                      SELECT c.sk, m.pid, c.sc + coalesce((SELECT sum(n.f * x.w) FROM unnest(v_t[1:v_j], v_f[1:v_j]) AS n(term, f)
                                                      CROSS JOIN LATERAL (SELECT q.w FROM retrieval.postings q
                                                        WHERE q.org_id = v_org AND q.collection_id = p_collection AND q.space_id = v_space
                                                          AND q.term = n.term AND q.point_sk = c.sk LIMIT 1) x), 0) AS sc
                        FROM unnest(v_bsk, v_bsc) AS c(sk, sc) JOIN LATERAL (
                          SELECT p.point_id AS pid FROM retrieval.points p
                           WHERE p.org_id = v_org AND p.point_sk = c.sk
                             AND (p_must_vrids IS NULL OR p.group_key = ANY(p_must_vrids))
                             AND ((p_apps IS NULL AND p_groups IS NULL AND p_roots IS NULL AND p_direct IS NULL)
                                  OR p.group_key = ANY(p_direct)
                                  OR EXISTS (SELECT 1 FROM retrieval.group_members m
                                              WHERE m.org_id = v_org AND m.collection_id = p_collection AND m.group_key = p.group_key
                                                AND ((m.kind = 1 AND m.member_id = ANY(p_apps)) OR (m.kind = 2 AND m.member_id = ANY(p_groups))
                                                     OR (m.kind = 3 AND m.member_id = ANY(p_roots)))))
                             AND NOT (v_tomb AND EXISTS (SELECT 1 FROM retrieval.point_tombstones x WHERE x.org_id = v_org AND x.point_sk = p.point_sk))
                           LIMIT 1) m ON true
                      UNION ALL SELECT u.sk, u.pid, u.sc FROM unnest(v_sks, v_pids, v_scs) AS u(sk, pid, sc)) y
                    ORDER BY y.sc DESC, y.pid LIMIT p_leg) z;
            IF cardinality(v_sks) >= p_leg THEN v_theta := v_scs[p_leg]; END IF;
            v_bsk := '{}'; v_bsc := '{}'; v_w := least(v_w * 2, 4096);     -- windows grow, up to a fixed size: memory stays bounded
          END IF;
          EXIT WHEN v_cut;
        END LOOP;
        -- decided: the rest could not reach the answer, the pass held every candidate, or those it did not hold cannot reach it
        EXIT WHEN v_cut OR v_k IS NULL OR v_nc < v_k OR (v_theta IS NOT NULL
               AND ((v_j = 0 AND v_last < v_theta) OR (v_j > 0 AND v_last + v_pj + 1e-9 * (abs(v_last) + abs(v_pj) + abs(v_theta)) < v_theta)));
      END LOOP;
      -- exact when no term is left out, or when a point that has none of the candidates' terms (it scores at most v_pj) cannot enter
      IF v_j = 0 OR (v_theta IS NOT NULL AND v_pj + 1e-9 * (abs(v_pj) + abs(v_theta)) < v_theta) THEN
        RETURN QUERY SELECT u.sk, u.sc FROM unnest(v_sks, v_scs, v_pids) AS u(sk, sc, pid) ORDER BY u.sc DESC, u.pid;
        RETURN;
      END IF;
      -- the least common left-out terms join: with a full answer, until the bounds of the rest sum below its last score (the next pass
      -- then decides); without one, the next one
      v_i := v_j - 1;
      IF v_theta IS NOT NULL THEN
        WHILE v_i > 0 AND (SELECT sum(u) FROM unnest(v_ub[1:v_i]) u) * (1 + 1e-9) + 1e-9 * abs(v_theta) >= v_theta LOOP
          v_i := v_i - 1;
        END LOOP;
      END IF;
      v_j := v_i;
    END LOOP;
  END;
END $fn$;
REVOKE ALL ON FUNCTION retrieval.search_sparse(smallint, bigint[], real[], text[], text[], text[], text[], text[], int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION retrieval.search_sparse(smallint, bigint[], real[], text[], text[], text[], text[], text[], int) TO pipeshub_app;
SET LOCAL ROLE pipeshub_owner;
REVOKE CREATE ON SCHEMA retrieval FROM pipeshub_vetted_retrieval;
REVOKE pipeshub_vetted_retrieval FROM pipeshub_owner;
SELECT kernel.register_function('retrieval.search_sparse(smallint, bigint[], real[], text[], text[], text[], text[], text[], int)', 'read', NULL, 'org', false);
