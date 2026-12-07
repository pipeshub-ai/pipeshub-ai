-- The stored hierarchy depth of a row (kg/depth.py): kg.records.hdepth is the fewest hierarchy hops (a primary parent or a hierarchy link, kind 1, through any row,
-- a deleted one too, as kg.listing.HIER_CHILDREN walks them) from the row's connector, 0 where the walk from the connector does not reach the row, NULL until a recompute wrote it. A connector's
-- depths are read only while kg.projection_state.depth_ready is positive: a recompute writes a pending token (negative), its depths, then the token (positive). The
-- trigger below sets depth_ready to NULL, in the writer's transaction, for every connector at either end of a hierarchy edge a statement adds, removes or changes,
-- so a depth a listing reads is never older than the hierarchy in the same snapshot.
ALTER TABLE kg.records ADD COLUMN IF NOT EXISTS hdepth smallint;       -- added online by db.migrate (ONLINE_COLUMNS) on an existing install
ALTER TABLE kg.projection_state ADD COLUMN depth_ready bigint;

-- The connectors whose depths a statement may change: the two ends of each hierarchy edge it adds, removes or changes. A row's edges are its own (its primary parent)
-- and those of the rows that name it as their primary parent or hierarchy link (they were dangling before an insert, they dangle after a delete); an update moves a
-- row's edges when its parent, kind or connector changes. A link is an edge of its own (hierarchy links only). Returns at once, before any read of kg.records, when no
-- connector of the statement's orgs has depths current or being computed: a sync of an org whose depths nobody computed costs one probe of kg.projection_state.
CREATE FUNCTION kg.depth_stale() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, kg, pg_temp AS $fn$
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
      UPDATE kg.projection_state s SET depth_ready = NULL WHERE s.depth_ready IS NOT NULL AND (s.org_id, s.app_sk) IN (
        SELECT t.org_id, t.app_sk FROM newtab t
        UNION SELECT t.org_id, p.app_sk FROM newtab t JOIN kg.records p ON p.org_id = t.org_id AND p.sk = t.parent_sk
        UNION SELECT t.org_id, c.app_sk FROM newtab t JOIN kg.records c ON c.org_id = t.org_id AND c.parent_sk = t.sk
        UNION SELECT t.org_id, c.app_sk FROM newtab t JOIN kg.links l ON l.org_id = t.org_id AND l.parent_sk = t.sk AND l.kind = 1
          JOIN kg.records c ON c.org_id = l.org_id AND c.sk = l.child_sk);
    ELSIF TG_OP = 'DELETE' THEN
      UPDATE kg.projection_state s SET depth_ready = NULL WHERE s.depth_ready IS NOT NULL AND (s.org_id, s.app_sk) IN (
        SELECT t.org_id, t.app_sk FROM oldtab t
        UNION SELECT t.org_id, p.app_sk FROM oldtab t JOIN kg.records p ON p.org_id = t.org_id AND p.sk = t.parent_sk
        UNION SELECT t.org_id, c.app_sk FROM oldtab t JOIN kg.records c ON c.org_id = t.org_id AND c.parent_sk = t.sk
        UNION SELECT t.org_id, c.app_sk FROM oldtab t JOIN kg.links l ON l.org_id = t.org_id AND l.parent_sk = t.sk AND l.kind = 1
          JOIN kg.records c ON c.org_id = l.org_id AND c.sk = l.child_sk);
    ELSE
      UPDATE kg.projection_state s SET depth_ready = NULL WHERE s.depth_ready IS NOT NULL AND (s.org_id, s.app_sk) IN (
        WITH m AS (SELECT o.org_id, o.sk, o.app_sk AS old_app, n.app_sk AS new_app, o.parent_sk AS old_parent, n.parent_sk AS new_parent FROM oldtab o
            JOIN newtab n ON n.org_id = o.org_id AND n.sk = o.sk
            WHERE o.parent_sk IS DISTINCT FROM n.parent_sk OR o.kind IS DISTINCT FROM n.kind OR o.app_sk IS DISTINCT FROM n.app_sk)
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

SELECT kernel.exempt_trigger('kg.depth_stale()', 'sets kg.projection_state.depth_ready to NULL for the connectors whose hierarchy a statement on kg.records or kg.links changed, as the writer of those tables (the vetted role, whose pins give it the update), in its transaction', 'security-review');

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
