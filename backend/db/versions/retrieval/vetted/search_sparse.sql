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
          -- GHSA-5m8p: the scope-filter stamps of the caller's established-read set, set as session-locals by the lexical leg (pgvector
          -- lexical.py) so the idf counts term rarity over the points the stamps let the caller read, not the collection. defer=false (the
          -- established read) always: these scope the idf ONLY; which rows are returned stays the arms here plus the leg's own stamp
          -- post-filter (the request's own defer) and graph check -- this never widens or narrows that.
          v_sf_on boolean; v_sf_cur text[]; v_sf_opn text[]; v_sf_grp text[]; v_sf_reach text[]; v_sf_exc text[]; v_sf_pen text[];
          v_sf_blk text[]; v_sf_ver text; v_sf_gen text;
  BEGIN
    IF cardinality(p_terms) < 1 OR cardinality(p_weights) <> cardinality(p_terms) THEN
      RAISE EXCEPTION 'search_sparse: invalid arguments' USING ERRCODE = '22023';
    END IF;
    SELECT o.space_id INTO v_space FROM retrieval.org_spaces o WHERE o.org_id = v_org AND o.role = 'active';
    IF v_space IS NULL THEN RETURN; END IF;
    SELECT EXISTS (SELECT 1 FROM retrieval.point_tombstones x WHERE x.org_id = v_org) INTO v_tomb;
    v_sf_on := coalesce(current_setting('pipeshub.sf_on', true) = 'true', false);       -- NULL (unset) means off, not an unknown that would null the estab flag
    IF v_sf_on THEN     -- the stamp lists are PostgreSQL array literals (set via set_config); version and generation are compared as text, so the body casts no text to a number (vetted check 67)
      v_sf_cur := current_setting('pipeshub.sf_cur', true)::text[]; v_sf_opn := current_setting('pipeshub.sf_opn', true)::text[];
      v_sf_grp := current_setting('pipeshub.sf_grp', true)::text[]; v_sf_reach := current_setting('pipeshub.sf_reach', true)::text[];
      v_sf_exc := current_setting('pipeshub.sf_exc', true)::text[]; v_sf_pen := current_setting('pipeshub.sf_pen', true)::text[];
      v_sf_blk := current_setting('pipeshub.sf_blk', true)::text[];
      v_sf_ver := current_setting('pipeshub.sf_ver', true); v_sf_gen := current_setting('pipeshub.sf_gen', true);
    END IF;
    IF NOT (p_apps IS NULL AND p_groups IS NULL AND p_roots IS NULL AND p_direct IS NULL AND p_must_vrids IS NULL) THEN
      -- GHSA-5m8p: a permission filter is in force, so term rarity (the idf) is counted over the admitted points ALONE -- the ones the
      -- arms, p_must_vrids and the tombstones let the caller read -- not the whole collection. The global collection_stats and lexical_df
      -- count every point, so a record the caller cannot open would otherwise shift the caller's own scores through the idf. v_n is the
      -- admitted points that bear any query term and a term's df its admitted postings, both read from the one scan of hits below; the
      -- admitted points are then scored in full and the top p_leg kept. The global-df WAND path is the unfiltered branch alone: it reads
      -- the whole collection's postings and prunes with the collection-wide df, which is correct only when the caller reads it all.
      RETURN QUERY
      WITH adm AS MATERIALIZED (
        SELECT p.point_sk AS sk, p.point_id AS pid,
               -- GHSA-5m8p: whether the group's stamp lets the caller read this point (the established read, defer=false); when a scope
               -- filter is in force the idf is counted over these points alone, so one the stamp hides does not shift a readable score. It
               -- does NOT drop the point from the answer: the arms above still score it and the leg's own stamp post-filter decides it.
               (NOT v_sf_on OR EXISTS (SELECT 1 FROM retrieval.point_groups sg
                   WHERE sg.org_id = v_org AND sg.collection_id = p_collection AND sg.group_key = p.group_key
                     AND sg.scope_version::text = v_sf_ver AND sg.scope_generation::text = v_sf_gen
                     AND cardinality(sg.connector_ids) > 0 AND sg.connector_ids <@ v_sf_cur
                     AND NOT coalesce(sg.path_ids && v_sf_pen, false)
                     AND ((sg.scope_stamp = 'container' AND NOT (sg.connector_ids && v_sf_blk)
                            AND (sg.record_group_ids && v_sf_grp OR sg.root_record_group_ids && v_sf_grp OR sg.connector_ids && v_sf_opn))
                          OR (sg.scope_stamp IN ('container', 'union', 'intersection', 'override') AND sg.acl_scope && v_sf_reach
                              AND (sg.scope_stamp <> 'container' OR NOT (sg.connector_ids && v_sf_blk)))
                          OR (sg.scope_stamp IN ('union', 'intersection') AND sg.path_ids && v_sf_reach AND NOT (sg.path_ids && v_sf_exc))))) AS estab
          FROM (
                 SELECT m.group_key FROM retrieval.group_members m
                  WHERE m.org_id = v_org AND m.collection_id = p_collection AND m.kind = 1 AND m.member_id = ANY(p_apps)
                 UNION SELECT m.group_key FROM retrieval.group_members m
                  WHERE m.org_id = v_org AND m.collection_id = p_collection AND m.kind = 2 AND m.member_id = ANY(p_groups)
                 UNION SELECT m.group_key FROM retrieval.group_members m
                  WHERE m.org_id = v_org AND m.collection_id = p_collection AND m.kind = 3 AND m.member_id = ANY(p_roots)
                 UNION SELECT unnest(p_direct)
                 UNION SELECT unnest(p_must_vrids)
                        WHERE p_apps IS NULL AND p_groups IS NULL AND p_roots IS NULL AND p_direct IS NULL) g
          JOIN retrieval.points p ON p.org_id = v_org AND p.collection_id = p_collection AND p.group_key = g.group_key
         WHERE p.space_id = v_space AND (p_must_vrids IS NULL OR p.group_key = ANY(p_must_vrids))
           AND NOT (v_tomb AND EXISTS (SELECT 1 FROM retrieval.point_tombstones tb WHERE tb.org_id = v_org AND tb.point_sk = p.point_sk))),
           q AS (SELECT CASE WHEN t.term > 2147483647 THEN t.term - 4294967296 ELSE t.term END AS term, t.qw
                   FROM unnest(p_terms, p_weights) AS t(term, qw) WHERE t.term IS NOT NULL AND t.qw IS NOT NULL),
           hits AS MATERIALIZED (       -- each admitted point probed for each query term by (term, point_sk): only admitted postings are read,
             SELECT dq.term, a.sk, a.pid, a.estab, x.w FROM adm a CROSS JOIN (SELECT DISTINCT term FROM q) dq      -- never the whole term's postings
               CROSS JOIN LATERAL (SELECT p.w FROM retrieval.postings p
                                    WHERE p.org_id = v_org AND p.collection_id = p_collection AND p.space_id = v_space
                                      AND p.term = dq.term AND p.point_sk = a.sk LIMIT 1) x),
           df AS (SELECT term, count(*) FILTER (WHERE estab) AS c FROM hits GROUP BY term)      -- a term's df over the established-read bearers; v_n likewise
      SELECT h.sk, sum(q.qw * (ln(greatest((SELECT count(DISTINCT sk) FROM hits WHERE estab), df.c) + 1) - ln(df.c + 0.5)) * h.w) AS sc
        FROM q JOIN df ON df.term = q.term JOIN hits h ON h.term = q.term
       GROUP BY h.sk, h.pid ORDER BY sc DESC, h.pid LIMIT p_leg;       -- every admitted point is scored; ties by point id, like the unfiltered path
      RETURN;
    ELSE
      SELECT coalesce((SELECT s.n_points FROM retrieval.collection_stats s
                        WHERE s.org_id = v_org AND s.collection_id = p_collection AND s.space_id = v_space), 0)
           + coalesce((SELECT sum(d.d) FROM retrieval.lexical_df_delta d
                        WHERE d.org_id = v_org AND d.collection_id = p_collection AND d.space_id = v_space AND d.term = -1), 0)
        INTO v_n;
      -- a term's frequency is kept (retrieval_0005: folded + deltas, in this statement's snapshot) unless the collection's postings
      -- predate it and recount has not run: then it is the number of the term's postings, counted, and its bound is not known
      SELECT NOT EXISTS (SELECT 1 FROM retrieval.lexical_df_pending x
                          WHERE x.org_id = v_org AND x.collection_id = p_collection AND x.space_id = v_space) INTO v_kept;
      -- the query terms, most common first and those whose bound is not known last: f = query weight x idf, c the frequency,
      -- ub = |f| x the largest |weight|; a bound is not known when the folded row or any delta of the term lacks it
      -- GHSA-5m8p: with a scope filter in force over the whole org, the idf counts term rarity over the caller's established-read points
      -- (the stamp-admitted set, defer=false) instead of the collection; se.c is a term's df over them and (SELECT count(DISTINCT sk) FROM eh)
      -- the bearer count. The GLOBAL df d.c (s.c -> v_df) is kept, so the pruning size (v_tot and v_big) and the whole-postings scan below are
      -- unchanged -- only the idf (f, ub) is scoped. Which rows are returned is unchanged too: the leg's own stamp post-filter decides them.
      WITH est AS MATERIALIZED (       -- the established-read points, driven from the stamp-admitted groups (empty, and skipped, when no scope filter is set)
             SELECT p.point_sk AS sk FROM retrieval.point_groups sg
               JOIN retrieval.points p ON p.org_id = v_org AND p.collection_id = p_collection AND p.group_key = sg.group_key AND p.space_id = v_space
              WHERE v_sf_on AND sg.org_id = v_org AND sg.collection_id = p_collection
                AND sg.scope_version::text = v_sf_ver AND sg.scope_generation::text = v_sf_gen
                AND cardinality(sg.connector_ids) > 0 AND sg.connector_ids <@ v_sf_cur
                AND NOT coalesce(sg.path_ids && v_sf_pen, false)
                AND ((sg.scope_stamp = 'container' AND NOT (sg.connector_ids && v_sf_blk)
                       AND (sg.record_group_ids && v_sf_grp OR sg.root_record_group_ids && v_sf_grp OR sg.connector_ids && v_sf_opn))
                     OR (sg.scope_stamp IN ('container', 'union', 'intersection', 'override') AND sg.acl_scope && v_sf_reach
                         AND (sg.scope_stamp <> 'container' OR NOT (sg.connector_ids && v_sf_blk)))
                     OR (sg.scope_stamp IN ('union', 'intersection') AND sg.path_ids && v_sf_reach AND NOT (sg.path_ids && v_sf_exc)))
                AND NOT (v_tomb AND EXISTS (SELECT 1 FROM retrieval.point_tombstones tb WHERE tb.org_id = v_org AND tb.point_sk = p.point_sk))),
           eh AS MATERIALIZED (        -- established-read bearers, probed per (term, point): only their postings are read, never the whole term's
             SELECT dq.term, e.sk FROM est e CROSS JOIN (SELECT DISTINCT CASE WHEN t.term > 2147483647 THEN t.term - 4294967296 ELSE t.term END AS term
                                                           FROM unnest(p_terms) AS t(term) WHERE t.term IS NOT NULL) dq
              WHERE EXISTS (SELECT 1 FROM retrieval.postings p WHERE p.org_id = v_org AND p.collection_id = p_collection AND p.space_id = v_space
                              AND p.term = dq.term AND p.point_sk = e.sk))
      SELECT coalesce(array_agg(s.term ORDER BY s.ub IS NULL, s.c DESC, s.o), '{}'), coalesce(array_agg(s.f ORDER BY s.ub IS NULL, s.c DESC, s.o), '{}'),
             coalesce(array_agg(s.ub ORDER BY s.ub IS NULL, s.c DESC, s.o), '{}'), coalesce(array_agg(s.c ORDER BY s.ub IS NULL, s.c DESC, s.o), '{}')
        INTO v_t, v_f, v_ub, v_df
        FROM (SELECT q.term, q.o, d.c,
                     q.qw * (ln(greatest(CASE WHEN v_sf_on THEN (SELECT count(DISTINCT sk) FROM eh) ELSE v_n END, coalesce(se.c, d.c)) + 1) - ln(coalesce(se.c, d.c) + 0.5)) AS f,
                     abs(q.qw * (ln(greatest(CASE WHEN v_sf_on THEN (SELECT count(DISTINCT sk) FROM eh) ELSE v_n END, coalesce(se.c, d.c)) + 1) - ln(coalesce(se.c, d.c) + 0.5))) * d.wmax AS ub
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
                LEFT JOIN LATERAL (SELECT count(*) AS c FROM eh WHERE eh.term = q.term) se ON v_sf_on       -- a term's established-read df, when a scope filter is set
               WHERE d.c > 0) s;
    END IF;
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
