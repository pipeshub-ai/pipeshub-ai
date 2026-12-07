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
DECLARE v_done text[] := '{}';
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
  IF TG_TABLE_NAME = 'records' THEN
    IF TG_OP = 'INSERT' THEN
      IF EXISTS (SELECT 1 FROM kg.projection_state s WHERE s.org_id IN (SELECT t.org_id FROM newtab t) AND s.depth_ready > 0) THEN
        LOOP
          UPDATE kg.records x SET hdepth = d.depth FROM (
            SELECT t.org_id, t.sk, CASE WHEN t.parent_sk IS NULL THEN 0 WHEN t.parent_sk = t.app_sk THEN 1 WHEN p.sk IS NULL THEN 0
                WHEN p.app_sk = t.app_sk AND p.kind IN (2, 3) AND p.hdepth = 0 THEN 0
                WHEN p.app_sk = t.app_sk AND p.kind IN (2, 3) AND p.hdepth BETWEEN 1 AND 32766 THEN p.hdepth + 1 END AS depth
            FROM newtab t JOIN kg.projection_state s ON s.org_id = t.org_id AND s.app_sk = t.app_sk AND s.depth_ready > 0
            JOIN kg.records c ON c.org_id = t.org_id AND c.sk = t.sk AND c.hdepth IS NULL
            LEFT JOIN kg.records p ON p.org_id = t.org_id AND p.sk = t.parent_sk
            WHERE t.kind IN (2, 3) AND NOT EXISTS (SELECT 1 FROM kg.links l WHERE l.org_id = t.org_id AND l.child_sk = t.sk AND l.kind = 1)) d
          WHERE x.org_id = d.org_id AND x.sk = d.sk AND d.depth IS NOT NULL;
          EXIT WHEN NOT FOUND;
        END LOOP;
      END IF;
      -- a row added while a recompute runs (a pending token): -1, which the recompute's end derives from its parent before it sets ready (kg/depth.py); its clean-up
      -- pass leaves such rows alone. A row under a parent of another connector, or named by a hierarchy link, gets none: the connector loses its pending token below.
      UPDATE kg.records x SET hdepth = -1 FROM newtab t JOIN kg.projection_state s ON s.org_id = t.org_id AND s.app_sk = t.app_sk AND s.depth_ready < 0
        WHERE x.org_id = t.org_id AND x.sk = t.sk AND x.hdepth IS NULL AND t.kind IN (2, 3)
          AND NOT EXISTS (SELECT 1 FROM kg.links l WHERE l.org_id = t.org_id AND l.child_sk = t.sk AND l.kind = 1)
          AND NOT EXISTS (SELECT 1 FROM kg.records p WHERE p.org_id = t.org_id AND p.sk = t.parent_sk AND p.sk <> t.app_sk AND p.app_sk IS DISTINCT FROM t.app_sk);
      UPDATE kg.projection_state s SET depth_ready = NULL WHERE s.depth_ready IS NOT NULL AND (s.org_id, s.app_sk) IN (
        SELECT t.org_id, t.app_sk FROM newtab t JOIN kg.records x ON x.org_id = t.org_id AND x.sk = t.sk WHERE x.hdepth IS NULL AND t.kind IN (2, 3)
        UNION SELECT t.org_id, p.app_sk FROM newtab t JOIN kg.records x ON x.org_id = t.org_id AND x.sk = t.sk JOIN kg.records p ON p.org_id = t.org_id AND p.sk = t.parent_sk
          WHERE x.hdepth IS NULL AND p.app_sk IS DISTINCT FROM t.app_sk
        UNION SELECT t.org_id, p.app_sk FROM newtab t JOIN kg.links l ON l.org_id = t.org_id AND l.child_sk = t.sk AND l.kind = 1
          JOIN kg.records p ON p.org_id = l.org_id AND p.sk = l.parent_sk
        UNION SELECT t.org_id, c.app_sk FROM newtab t JOIN kg.records x ON x.org_id = t.org_id AND x.sk = t.sk JOIN kg.records c ON c.org_id = t.org_id AND c.parent_sk = t.sk
          WHERE x.hdepth IS DISTINCT FROM 0 AND NOT coalesce(c.hdepth BETWEEN 1 AND x.hdepth + 1, false)
        UNION SELECT t.org_id, c.app_sk FROM newtab t JOIN kg.records x ON x.org_id = t.org_id AND x.sk = t.sk JOIN kg.links l ON l.org_id = t.org_id AND l.parent_sk = t.sk AND l.kind = 1
          JOIN kg.records c ON c.org_id = l.org_id AND c.sk = l.child_sk WHERE x.hdepth IS DISTINCT FROM 0 AND NOT coalesce(c.hdepth BETWEEN 1 AND x.hdepth + 1, false));
    ELSIF TG_OP = 'DELETE' THEN
      UPDATE kg.projection_state s SET depth_ready = NULL WHERE s.depth_ready IS NOT NULL AND (s.org_id, s.app_sk) IN (
        SELECT t.org_id, c.app_sk FROM oldtab t JOIN kg.records c ON c.org_id = t.org_id AND c.parent_sk = t.sk
        UNION SELECT t.org_id, c.app_sk FROM oldtab t JOIN kg.links l ON l.org_id = t.org_id AND l.parent_sk = t.sk AND l.kind = 1
          JOIN kg.records c ON c.org_id = l.org_id AND c.sk = l.child_sk);
    ELSE
      -- a leaf (no child by a primary parent or a link, no parent by a link) moved inside a ready connector: its depth from its new parent, as an insert's, and ready
      -- stays (no other row went through it)
      WITH u AS (UPDATE kg.records x SET hdepth = d.depth FROM (
          SELECT n.org_id, n.sk, CASE WHEN n.parent_sk IS NULL THEN 0 WHEN n.parent_sk = n.app_sk THEN 1 WHEN p.sk IS NULL THEN 0
              WHEN p.app_sk = n.app_sk AND p.kind IN (2, 3) AND p.hdepth = 0 THEN 0
              WHEN p.app_sk = n.app_sk AND p.kind IN (2, 3) AND p.hdepth BETWEEN 1 AND 32766 THEN p.hdepth + 1 END AS depth
          FROM oldtab o JOIN newtab n ON n.org_id = o.org_id AND n.sk = o.sk
          JOIN kg.projection_state s ON s.org_id = n.org_id AND s.app_sk = n.app_sk AND s.depth_ready > 0
          LEFT JOIN kg.records p ON p.org_id = n.org_id AND p.sk = n.parent_sk
          WHERE o.parent_sk IS DISTINCT FROM n.parent_sk AND o.kind = n.kind AND n.kind IN (2, 3) AND o.app_sk = n.app_sk
            AND NOT EXISTS (SELECT 1 FROM kg.records c WHERE c.org_id = n.org_id AND c.parent_sk = n.sk)
            AND NOT EXISTS (SELECT 1 FROM kg.links l WHERE l.org_id = n.org_id AND l.parent_sk = n.sk AND l.kind = 1)
            AND NOT EXISTS (SELECT 1 FROM kg.links l WHERE l.org_id = n.org_id AND l.child_sk = n.sk AND l.kind = 1)) d
        WHERE x.org_id = d.org_id AND x.sk = d.sk AND d.depth IS NOT NULL RETURNING x.org_id, x.sk)
      SELECT coalesce(array_agg(u.org_id || ':' || u.sk), '{}') INTO v_done FROM u;
      UPDATE kg.projection_state s SET depth_ready = NULL WHERE s.depth_ready IS NOT NULL AND (s.org_id, s.app_sk) IN (
        WITH m AS (SELECT o.org_id, o.sk, o.app_sk AS old_app, n.app_sk AS new_app, o.parent_sk AS old_parent, n.parent_sk AS new_parent FROM oldtab o
            JOIN newtab n ON n.org_id = o.org_id AND n.sk = o.sk
            WHERE (o.parent_sk IS DISTINCT FROM n.parent_sk OR o.kind IS DISTINCT FROM n.kind OR o.app_sk IS DISTINCT FROM n.app_sk)
              AND NOT (o.org_id || ':' || o.sk) = ANY(v_done))
        SELECT m.org_id, m.old_app FROM m UNION SELECT m.org_id, m.new_app FROM m
        UNION SELECT m.org_id, p.app_sk FROM m JOIN kg.records p ON p.org_id = m.org_id AND p.sk IN (m.old_parent, m.new_parent)
        UNION SELECT m.org_id, c.app_sk FROM m JOIN kg.records c ON c.org_id = m.org_id AND c.parent_sk = m.sk
        UNION SELECT m.org_id, c.app_sk FROM m JOIN kg.links l ON l.org_id = m.org_id AND l.parent_sk = m.sk AND l.kind = 1
          JOIN kg.records c ON c.org_id = l.org_id AND c.sk = l.child_sk);
    END IF;
  ELSIF TG_OP = 'DELETE' THEN
    UPDATE kg.projection_state s SET depth_ready = NULL WHERE s.depth_ready IS NOT NULL AND (s.org_id, s.app_sk) IN (
      SELECT r.org_id, r.app_sk FROM oldtab t JOIN kg.records r ON r.org_id = t.org_id AND r.sk IN (t.child_sk, t.parent_sk) WHERE t.kind = 1);
  ELSIF TG_OP = 'INSERT' THEN
    UPDATE kg.projection_state s SET depth_ready = NULL WHERE s.depth_ready IS NOT NULL AND (s.org_id, s.app_sk) IN (
      SELECT r.org_id, r.app_sk FROM newtab t JOIN kg.records r ON r.org_id = t.org_id AND r.sk IN (t.child_sk, t.parent_sk) WHERE t.kind = 1);
  ELSE
    UPDATE kg.projection_state s SET depth_ready = NULL WHERE s.depth_ready IS NOT NULL AND (s.org_id, s.app_sk) IN (
      SELECT r.org_id, r.app_sk FROM oldtab t JOIN kg.records r ON r.org_id = t.org_id AND r.sk IN (t.child_sk, t.parent_sk) WHERE t.kind = 1
      UNION SELECT r.org_id, r.app_sk FROM newtab t JOIN kg.records r ON r.org_id = t.org_id AND r.sk IN (t.child_sk, t.parent_sk) WHERE t.kind = 1);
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
