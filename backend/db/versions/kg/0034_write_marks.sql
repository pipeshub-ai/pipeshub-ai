-- The write marks of the typed graph: every statement that changes rows of kg.records or kg.links adds, in the writer's own transaction, one row to kg.counts per org it
-- changed (app_sk 0, facet 0, n 1). Those rows are inserted only, never updated (no hot row for writers to contend on), and the fold replaces a batch of them with their sum
-- in one unit (kg/counts.py), as it folds the counters; nothing else deletes them (app_sk 0 is no connector: the seed, the drift check and the sweep of gone connectors never
-- name it). So their sum per org only grows, and two snapshots that read the same sum saw the same committed writes to both tables: the access check caches what it
-- derives from those rows by that sum (kg/read.py, the literals a class names). A restore (db.restore_window) adds no mark, as it adds no counter delta: the services start
-- again after one, with nothing cached.
CREATE FUNCTION kg.write_mark() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, kg, pg_temp AS $fn$
BEGIN
  IF current_user = 'pipeshub_restore' THEN
    RETURN NULL;
  END IF;
  IF TG_OP = 'DELETE' THEN
    INSERT INTO kg.counts (org_id, app_sk, facet, n) SELECT DISTINCT t.org_id, 0::bigint, 0::smallint, 1::bigint FROM oldtab t;
  ELSE
    INSERT INTO kg.counts (org_id, app_sk, facet, n) SELECT DISTINCT t.org_id, 0::bigint, 0::smallint, 1::bigint FROM newtab t;
  END IF;
  RETURN NULL;
END $fn$;

SELECT kernel.exempt_trigger('kg.write_mark()', 'inserts one write mark per org a statement changed into kg.counts as the writer of kg.records or kg.links (the vetted role), in its transaction, and reads nothing but its transition tables', 'security-review');

-- PostgreSQL refuses transition tables on a trigger of several events, so: one function, three triggers a table. A statement that touches no row adds no mark.
CREATE TRIGGER kg_records_mark_insert AFTER INSERT ON kg.records REFERENCING NEW TABLE AS newtab FOR EACH STATEMENT EXECUTE FUNCTION kg.write_mark();
CREATE TRIGGER kg_records_mark_update AFTER UPDATE ON kg.records REFERENCING OLD TABLE AS oldtab NEW TABLE AS newtab FOR EACH STATEMENT EXECUTE FUNCTION kg.write_mark();
CREATE TRIGGER kg_records_mark_delete AFTER DELETE ON kg.records REFERENCING OLD TABLE AS oldtab FOR EACH STATEMENT EXECUTE FUNCTION kg.write_mark();
CREATE TRIGGER kg_links_mark_insert AFTER INSERT ON kg.links REFERENCING NEW TABLE AS newtab FOR EACH STATEMENT EXECUTE FUNCTION kg.write_mark();
CREATE TRIGGER kg_links_mark_update AFTER UPDATE ON kg.links REFERENCING OLD TABLE AS oldtab NEW TABLE AS newtab FOR EACH STATEMENT EXECUTE FUNCTION kg.write_mark();
CREATE TRIGGER kg_links_mark_delete AFTER DELETE ON kg.links REFERENCING OLD TABLE AS oldtab FOR EACH STATEMENT EXECUTE FUNCTION kg.write_mark();
