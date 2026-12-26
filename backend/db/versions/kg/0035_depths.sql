-- The stored hierarchy depth of a row (kg/depth.py): kg.records.hdepth is the fewest hierarchy hops (a primary parent or a hierarchy link, kind 1, through any row,
-- a deleted one too, as kg.listing.HIER_CHILDREN walks them) from the row's connector, 0 where the walk from the connector does not reach the row, NULL until a recompute wrote it. A connector's
-- depths are read only while kg.projection_state.depth_ready is positive: a recompute writes a pending token (negative), its depths, then the token (positive). The
-- trigger below sets depth_ready to NULL, in the writer's transaction, for every connector at either end of a hierarchy edge a statement adds, removes or changes,
-- so a depth a listing reads is never older than the hierarchy in the same snapshot.
ALTER TABLE kg.records ADD COLUMN IF NOT EXISTS hdepth smallint;       -- added online by db.migrate (ONLINE_COLUMNS) on an existing install
ALTER TABLE kg.projection_state ADD COLUMN depth_ready bigint;

-- A row a statement adds to a connector whose depths are ready gets its depth in the same statement, as the walk from the connector would give it through its primary
-- parent: 1 under the connector itself, one more than its parent's, and 0 (not reached) when it has no parent, its parent is not reached, or its parent is not there
-- yet. One set-based update per level, so a parent the same statement adds gives its depth to its children in the next pass. A row with a hierarchy link already
-- naming it as the child, or under a parent of another connector or of no stored depth, gets none. Then the connectors whose stored depths the statement makes wrong
-- lose ready: an insert's rows that got no depth (and their parents' connectors, when another, and the parents of the hierarchy links naming them), and the connector
-- of each row that already names an added row as its primary parent or by a hierarchy link (dangling until now) unless that row's depth is still the fewest hops (the
-- added row is not reached, or the row is already as close). A delete: the connector of each row that names a deleted row as its parent or by a link (it dangles now);
-- a row with no such child changes no other row's depth. An update that changes a row's parent, kind or connector: both ends of its edges, its old and new parent's
-- and its children's connectors, unless it is a leaf moved inside its ready connector (its depth from its new parent); any other update changes no depth. A hierarchy link added, removed or changed: both ends. Returns at once, before any read of
-- kg.records, when no connector of the statement's orgs has depths ready or being computed: a sync of an org whose depths nobody computed costs one probe.
CREATE FUNCTION kg.depth_stale() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, kg, pg_temp AS $fn$
-- Every read is driven from the transition table, each kg row a lookup by the whole key of an index (a lateral kept apart by its LIMIT, or a SubPlan for several rows: a transition table has no
-- statistics, and as plain joins the planner read the org's kg.records rows once per transition row), and every write joins on unnested keys.
DECLARE v_orgs text[]; v_sks bigint[]; v_depths smallint[]; v_apps bigint[]; v_hot boolean; v_bulk boolean;
BEGIN
  IF current_user = 'pipeshub_restore' THEN
    RETURN NULL;
  END IF;
  IF TG_OP = 'DELETE' THEN
    IF NOT EXISTS (SELECT 1 FROM kg.projection_state s WHERE s.org_id IN (SELECT t.org_id FROM oldtab t) AND s.depth_ready IS NOT NULL) THEN
      RETURN NULL;
    END IF;
  ELSIF NOT EXISTS (SELECT 1 FROM kg.projection_state s WHERE s.org_id IN (SELECT t.org_id FROM newtab t) AND s.depth_ready IS NOT NULL) THEN
    RETURN NULL;
  END IF;
  IF TG_TABLE_NAME = 'records' AND TG_OP = 'INSERT' THEN
    -- whether a connector of the statement's own rows is ready or being computed: if none (a sync of a connector whose depths are not ready), nothing is derived or
    -- marked and no added row is read again
    v_hot := EXISTS (SELECT 1 FROM kg.projection_state s WHERE (s.org_id, s.app_sk) IN (SELECT t.org_id, t.app_sk FROM newtab t) AND s.depth_ready IS NOT NULL);
    -- a bulk insert (more than 1,000 rows in one statement: a first or a full sync) derives and marks nothing: rewriting each row once more would cost more than the
    -- connector's next recompute, which clearing ready asks for
    v_bulk := v_hot AND (SELECT count(*) FROM newtab) > 1000;
    IF v_hot AND NOT v_bulk AND EXISTS (SELECT 1 FROM kg.projection_state s WHERE (s.org_id, s.app_sk) IN (SELECT t.org_id, t.app_sk FROM newtab t) AND s.depth_ready > 0) THEN
      LOOP
        SELECT array_agg(t.org_id), array_agg(t.sk), array_agg(d.depth) INTO v_orgs, v_sks, v_depths FROM newtab t
          CROSS JOIN LATERAL (SELECT 1 FROM kg.projection_state s WHERE s.org_id = t.org_id AND s.app_sk = t.app_sk AND s.depth_ready > 0) s
          CROSS JOIN LATERAL (SELECT k.hdepth FROM kg.records k WHERE k.org_id = t.org_id AND k.sk = t.sk LIMIT 1) c
          LEFT JOIN LATERAL (SELECT k.sk, k.app_sk, k.kind, k.hdepth FROM kg.records k WHERE k.org_id = t.org_id AND k.sk = t.parent_sk LIMIT 1) p ON true
          CROSS JOIN LATERAL (SELECT CASE WHEN t.parent_sk IS NULL THEN 0 WHEN t.parent_sk = t.app_sk THEN 1 WHEN p.sk IS NULL THEN 0
              WHEN p.app_sk = t.app_sk AND p.kind IN (2, 3) AND p.hdepth = 0 THEN 0
              WHEN p.app_sk = t.app_sk AND p.kind IN (2, 3) AND p.hdepth BETWEEN 1 AND 32766 THEN p.hdepth + 1 END::smallint AS depth) d
          WHERE t.kind IN (2, 3) AND c.hdepth IS NULL AND d.depth IS NOT NULL AND NOT EXISTS (SELECT 1 FROM kg.links l WHERE l.org_id = t.org_id AND l.child_sk = t.sk AND l.kind = 1);
        EXIT WHEN v_sks IS NULL;
        UPDATE kg.records x SET hdepth = u.d FROM unnest(v_orgs, v_sks, v_depths) AS u(o, sk, d) WHERE x.org_id = u.o AND x.sk = u.sk;
      END LOOP;
    END IF;
    IF v_hot AND NOT v_bulk THEN
      -- a row added while a recompute runs (a pending token): -1, which the recompute's end derives from its parent before it sets ready (kg/depth.py); its clean-up
      -- pass leaves such rows alone. A row under a parent of another connector, or named by a hierarchy link, gets none: the connector loses its pending token below.
      SELECT array_agg(t.org_id), array_agg(t.sk) INTO v_orgs, v_sks FROM newtab t
        CROSS JOIN LATERAL (SELECT 1 FROM kg.projection_state s WHERE s.org_id = t.org_id AND s.app_sk = t.app_sk AND s.depth_ready < 0) s
        CROSS JOIN LATERAL (SELECT k.hdepth FROM kg.records k WHERE k.org_id = t.org_id AND k.sk = t.sk LIMIT 1) c
        LEFT JOIN LATERAL (SELECT k.app_sk FROM kg.records k WHERE k.org_id = t.org_id AND k.sk = t.parent_sk LIMIT 1) p ON true
        WHERE t.kind IN (2, 3) AND c.hdepth IS NULL AND NOT EXISTS (SELECT 1 FROM kg.links l WHERE l.org_id = t.org_id AND l.child_sk = t.sk AND l.kind = 1)
          AND (t.parent_sk IS NULL OR t.parent_sk = t.app_sk OR p.app_sk IS NOT DISTINCT FROM t.app_sk OR NOT EXISTS (SELECT 1 FROM kg.records k WHERE k.org_id = t.org_id AND k.sk = t.parent_sk LIMIT 1));
      IF v_sks IS NOT NULL THEN
        UPDATE kg.records x SET hdepth = -1 FROM unnest(v_orgs, v_sks) AS u(o, sk) WHERE x.org_id = u.o AND x.sk = u.sk;
      END IF;
    END IF;
    -- per added row, once: its own connector when it got no depth (one that is ready or being computed: the others hold no depth to lose), its parent's when that is
    -- another connector's row and the parents' of the hierarchy links naming it (a ready connector reaches no row of another, which keeps any later attachment under
    -- such a row that connector's own write), and the connectors of the rows already naming it as their primary parent or by a link whose depth it changes (it was
    -- missing: they were not reached through it)
    -- (the rows that touch anything are picked by probes first, and only those build the list: most added rows have a parent of their own connector and no child)
    SELECT array_agg(z.org_id), array_agg(z.app_sk) INTO v_orgs, v_apps FROM (SELECT DISTINCT t.org_id, a.app_sk FROM (
        SELECT t.org_id, t.sk, t.app_sk, t.kind, x.hdepth, p.app_sk AS parent_app FROM newtab t
          LEFT JOIN LATERAL (SELECT k.hdepth FROM kg.records k WHERE v_hot AND k.org_id = t.org_id AND k.sk = t.sk LIMIT 1) x ON true
          LEFT JOIN LATERAL (SELECT k.app_sk FROM kg.records k WHERE k.org_id = t.org_id AND k.sk = t.parent_sk LIMIT 1) p ON true
          WHERE (v_hot AND x.hdepth IS NULL AND t.kind IN (2, 3))
             OR (x.hdepth IS NULL AND p.app_sk IS DISTINCT FROM t.app_sk AND p.app_sk IS NOT NULL)
             OR EXISTS (SELECT 1 FROM kg.links l WHERE l.org_id = t.org_id AND l.child_sk = t.sk AND l.kind = 1)
             OR (x.hdepth IS DISTINCT FROM 0 AND (EXISTS (SELECT 1 FROM kg.records k WHERE k.org_id = t.org_id AND k.parent_sk = t.sk)
                                                 OR EXISTS (SELECT 1 FROM kg.links l WHERE l.org_id = t.org_id AND l.parent_sk = t.sk AND l.kind = 1)))) t
        CROSS JOIN LATERAL unnest(
          CASE WHEN v_hot AND t.hdepth IS NULL AND t.kind IN (2, 3) THEN ARRAY[t.app_sk] ELSE '{}'::bigint[] END
          || CASE WHEN t.hdepth IS NULL AND t.parent_app IS DISTINCT FROM t.app_sk THEN ARRAY[t.parent_app] ELSE '{}'::bigint[] END
          || ARRAY(SELECT (SELECT k.app_sk FROM kg.records k WHERE k.org_id = l.org_id AND k.sk = l.parent_sk LIMIT 1) FROM kg.links l
                   WHERE l.org_id = t.org_id AND l.child_sk = t.sk AND l.kind = 1)
          || CASE WHEN t.hdepth IS DISTINCT FROM 0 THEN
               ARRAY(SELECT k.app_sk FROM kg.records k WHERE k.org_id = t.org_id AND k.parent_sk = t.sk AND NOT coalesce(k.hdepth BETWEEN 1 AND t.hdepth + 1, false))
               || ARRAY(SELECT c.app_sk FROM kg.links l CROSS JOIN LATERAL (SELECT k.app_sk, k.hdepth FROM kg.records k WHERE k.org_id = l.org_id AND k.sk = l.child_sk LIMIT 1) c
                        WHERE l.org_id = t.org_id AND l.parent_sk = t.sk AND l.kind = 1 AND NOT coalesce(c.hdepth BETWEEN 1 AND t.hdepth + 1, false))
             ELSE '{}'::bigint[] END) AS a(app_sk)
        WHERE a.app_sk IS NOT NULL) z;
  ELSIF TG_TABLE_NAME = 'records' AND TG_OP = 'DELETE' THEN
    SELECT array_agg(z.org_id), array_agg(z.app_sk) INTO v_orgs, v_apps FROM (SELECT DISTINCT y.org_id, y.app_sk FROM (
        SELECT t.org_id, c.app_sk FROM oldtab t CROSS JOIN LATERAL unnest(ARRAY(SELECT k.app_sk FROM kg.records k WHERE k.org_id = t.org_id AND k.parent_sk = t.sk)) c(app_sk)
        UNION ALL SELECT t.org_id, c.app_sk FROM oldtab t CROSS JOIN LATERAL unnest(ARRAY(SELECT l.child_sk FROM kg.links l WHERE l.org_id = t.org_id AND l.parent_sk = t.sk AND l.kind = 1)) l(child_sk)
          CROSS JOIN LATERAL (SELECT k.app_sk FROM kg.records k WHERE k.org_id = t.org_id AND k.sk = l.child_sk LIMIT 1) c) y WHERE y.app_sk IS NOT NULL) z;
  ELSIF TG_TABLE_NAME = 'records' THEN
    -- the rows whose parent, kind or connector changed, old and new values side by side by grouping (a join of the two transition tables is planned as a loop).
    -- A leaf (no child by a primary parent or a link, no parent by a link) moved inside a ready connector takes its depth from its new parent, as an added row, and
    -- ready stays: no other row went through it.
    SELECT array_agg(m.org_id), array_agg(m.sk), array_agg(d.depth) INTO v_orgs, v_sks, v_depths FROM (SELECT z.org_id, z.sk, max(z.parent_sk) FILTER (WHERE z.side = 0) AS old_parent, max(z.parent_sk) FILTER (WHERE z.side = 1) AS new_parent,
            max(z.kind) FILTER (WHERE z.side = 0) AS old_kind, max(z.kind) FILTER (WHERE z.side = 1) AS new_kind,
            max(z.app_sk) FILTER (WHERE z.side = 0) AS old_app, max(z.app_sk) FILTER (WHERE z.side = 1) AS new_app
          FROM (SELECT o.org_id, o.sk, o.parent_sk, o.kind, o.app_sk, 0 AS side FROM oldtab o
                UNION ALL SELECT n.org_id, n.sk, n.parent_sk, n.kind, n.app_sk, 1 FROM newtab n) z GROUP BY z.org_id, z.sk) m
      CROSS JOIN LATERAL (SELECT 1 FROM kg.projection_state s WHERE s.org_id = m.org_id AND s.app_sk = m.new_app AND s.depth_ready > 0) s
      LEFT JOIN LATERAL (SELECT k.sk, k.app_sk, k.kind, k.hdepth FROM kg.records k WHERE k.org_id = m.org_id AND k.sk = m.new_parent LIMIT 1) p ON true
      CROSS JOIN LATERAL (SELECT CASE WHEN m.new_parent IS NULL THEN 0 WHEN m.new_parent = m.new_app THEN 1 WHEN p.sk IS NULL THEN 0
              WHEN p.app_sk = m.new_app AND p.kind IN (2, 3) AND p.hdepth = 0 THEN 0
              WHEN p.app_sk = m.new_app AND p.kind IN (2, 3) AND p.hdepth BETWEEN 1 AND 32766 THEN p.hdepth + 1 END::smallint AS depth) d
      WHERE m.old_parent IS DISTINCT FROM m.new_parent AND m.old_kind = m.new_kind AND m.new_kind IN (2, 3) AND m.old_app = m.new_app AND d.depth IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM kg.records k WHERE k.org_id = m.org_id AND k.parent_sk = m.sk) AND NOT EXISTS (SELECT 1 FROM kg.links l WHERE l.org_id = m.org_id AND l.parent_sk = m.sk AND l.kind = 1) AND NOT EXISTS (SELECT 1 FROM kg.links l WHERE l.org_id = m.org_id AND l.child_sk = m.sk AND l.kind = 1);
    IF v_sks IS NOT NULL THEN
      UPDATE kg.records x SET hdepth = u.d FROM unnest(v_orgs, v_sks, v_depths) AS u(o, sk, d) WHERE x.org_id = u.o AND x.sk = u.sk;
    END IF;
    -- every other such row: both ends of its edges (its old and new connector, its old and new parent's, its children's)
    SELECT array_agg(z.org_id), array_agg(z.app_sk) INTO v_orgs, v_apps FROM (SELECT DISTINCT y.org_id, y.app_sk FROM (
        SELECT c.org_id, c.app_sk FROM (SELECT m.* FROM (SELECT z.org_id, z.sk, max(z.parent_sk) FILTER (WHERE z.side = 0) AS old_parent, max(z.parent_sk) FILTER (WHERE z.side = 1) AS new_parent,
            max(z.kind) FILTER (WHERE z.side = 0) AS old_kind, max(z.kind) FILTER (WHERE z.side = 1) AS new_kind,
            max(z.app_sk) FILTER (WHERE z.side = 0) AS old_app, max(z.app_sk) FILTER (WHERE z.side = 1) AS new_app
          FROM (SELECT o.org_id, o.sk, o.parent_sk, o.kind, o.app_sk, 0 AS side FROM oldtab o
                UNION ALL SELECT n.org_id, n.sk, n.parent_sk, n.kind, n.app_sk, 1 FROM newtab n) z GROUP BY z.org_id, z.sk) m
            WHERE (m.old_parent IS DISTINCT FROM m.new_parent OR m.old_kind IS DISTINCT FROM m.new_kind OR m.old_app IS DISTINCT FROM m.new_app)
              AND NOT EXISTS (SELECT 1 FROM unnest(coalesce(v_orgs, '{}'), coalesce(v_sks, '{}')) AS u(o, sk) WHERE u.o = m.org_id AND u.sk = m.sk)) m
          CROSS JOIN LATERAL (
            SELECT m.org_id, m.old_app UNION ALL SELECT m.org_id, m.new_app
            UNION ALL SELECT m.org_id, p.app_sk FROM (SELECT k.app_sk FROM kg.records k WHERE k.org_id = m.org_id AND k.sk = m.old_parent LIMIT 1) p
            UNION ALL SELECT m.org_id, p.app_sk FROM (SELECT k.app_sk FROM kg.records k WHERE k.org_id = m.org_id AND k.sk = m.new_parent LIMIT 1) p
            UNION ALL SELECT m.org_id, c.app_sk FROM unnest(ARRAY(SELECT k.app_sk FROM kg.records k WHERE k.org_id = m.org_id AND k.parent_sk = m.sk)) c(app_sk)
            UNION ALL SELECT m.org_id, c.app_sk FROM unnest(ARRAY(SELECT l.child_sk FROM kg.links l WHERE l.org_id = m.org_id AND l.parent_sk = m.sk AND l.kind = 1)) l(child_sk) CROSS JOIN LATERAL (SELECT k.app_sk FROM kg.records k WHERE k.org_id = m.org_id AND k.sk = l.child_sk LIMIT 1) c
          ) c(org_id, app_sk)) y WHERE y.app_sk IS NOT NULL) z;
  ELSIF TG_OP = 'INSERT' THEN      -- a hierarchy link: both ends
    SELECT array_agg(z.org_id), array_agg(z.app_sk) INTO v_orgs, v_apps FROM (SELECT DISTINCT t.org_id, r.app_sk FROM newtab t
        CROSS JOIN LATERAL (SELECT t.child_sk UNION ALL SELECT t.parent_sk) e(sk) CROSS JOIN LATERAL (SELECT k.app_sk FROM kg.records k WHERE k.org_id = t.org_id AND k.sk = e.sk LIMIT 1) r
        WHERE t.kind = 1 AND r.app_sk IS NOT NULL) z;
  ELSIF TG_OP = 'DELETE' THEN
    SELECT array_agg(z.org_id), array_agg(z.app_sk) INTO v_orgs, v_apps FROM (SELECT DISTINCT t.org_id, r.app_sk FROM oldtab t
        CROSS JOIN LATERAL (SELECT t.child_sk UNION ALL SELECT t.parent_sk) e(sk) CROSS JOIN LATERAL (SELECT k.app_sk FROM kg.records k WHERE k.org_id = t.org_id AND k.sk = e.sk LIMIT 1) r
        WHERE t.kind = 1 AND r.app_sk IS NOT NULL) z;
  ELSE
    SELECT array_agg(z.org_id), array_agg(z.app_sk) INTO v_orgs, v_apps FROM (SELECT DISTINCT y.org_id, y.app_sk FROM (
        SELECT t.org_id, r.app_sk FROM oldtab t CROSS JOIN LATERAL (SELECT t.child_sk UNION ALL SELECT t.parent_sk) e(sk)
          CROSS JOIN LATERAL (SELECT k.app_sk FROM kg.records k WHERE k.org_id = t.org_id AND k.sk = e.sk LIMIT 1) r WHERE t.kind = 1
        UNION ALL SELECT t.org_id, r.app_sk FROM newtab t CROSS JOIN LATERAL (SELECT t.child_sk UNION ALL SELECT t.parent_sk) e(sk)
          CROSS JOIN LATERAL (SELECT k.app_sk FROM kg.records k WHERE k.org_id = t.org_id AND k.sk = e.sk LIMIT 1) r WHERE t.kind = 1) y WHERE y.app_sk IS NOT NULL) z;
  END IF;
  IF v_apps IS NOT NULL THEN
    UPDATE kg.projection_state s SET depth_ready = NULL FROM unnest(v_orgs, v_apps) AS u(o, a) WHERE s.org_id = u.o AND s.app_sk = u.a AND s.depth_ready IS NOT NULL;
  END IF;
  RETURN NULL;
END $fn$;

SELECT kernel.exempt_trigger('kg.depth_stale()', 'sets the stored depth of the rows a statement adds to kg.records from their parents'' rows, and kg.projection_state.depth_ready to NULL for the connectors whose depths a statement on kg.records or kg.links makes wrong, as the writer of those tables (the vetted role, whose pins give it both updates), in its transaction', 'security-review');

-- PostgreSQL refuses transition tables on a trigger of several events, so: one function, three triggers a table (as kg_0034).
CREATE TRIGGER kg_records_depth_insert AFTER INSERT ON kg.records REFERENCING NEW TABLE AS newtab FOR EACH STATEMENT EXECUTE FUNCTION kg.depth_stale();
CREATE TRIGGER kg_records_depth_update AFTER UPDATE ON kg.records REFERENCING OLD TABLE AS oldtab NEW TABLE AS newtab FOR EACH STATEMENT EXECUTE FUNCTION kg.depth_stale();
CREATE TRIGGER kg_records_depth_delete AFTER DELETE ON kg.records REFERENCING OLD TABLE AS oldtab FOR EACH STATEMENT EXECUTE FUNCTION kg.depth_stale();
CREATE TRIGGER kg_links_depth_insert AFTER INSERT ON kg.links REFERENCING NEW TABLE AS newtab FOR EACH STATEMENT EXECUTE FUNCTION kg.depth_stale();
CREATE TRIGGER kg_links_depth_update AFTER UPDATE ON kg.links REFERENCING OLD TABLE AS oldtab NEW TABLE AS newtab FOR EACH STATEMENT EXECUTE FUNCTION kg.depth_stale();
CREATE TRIGGER kg_links_depth_delete AFTER DELETE ON kg.links REFERENCING OLD TABLE AS oldtab FOR EACH STATEMENT EXECUTE FUNCTION kg.depth_stale();

-- A restore (db.restore_window) carries no depths a listing may trust: a restored connector's depths are computed again.
CREATE FUNCTION kg.depth_restored() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
  NEW.depth_ready := NULL;
  RETURN NEW;
END $fn$;
CREATE TRIGGER kg_projection_depth_restore BEFORE INSERT ON kg.projection_state FOR EACH ROW WHEN (current_user = 'pipeshub_restore') EXECUTE FUNCTION kg.depth_restored();
