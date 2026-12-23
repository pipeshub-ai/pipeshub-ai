-- attrRev and changedAt of a record (app/services/graph_db/attr_rev.py): every write of a records row counts attrRev on from the stored
-- value and stamps changedAt with the store's clock (epoch ms), in the statement that writes, whichever process or method writes it. The stored
-- value is read from OLD, so a payload that carries an attrRev it read earlier cannot wind the counter back. A write of a record's type row
-- (tickets, files, ...) holds core fields of the record too, so it bumps the records row in the same statement.
-- Both fire only in a session where pipeshub.attr_rev_write is 'on': the release that adds them writes no such field (a strict validator of the
-- release before would refuse a record read and written back with it). The kernel sets it in every unit from the code's release switch
-- (app/core/db/uow.py) and refuses to start when a database or role default disagrees, so a session outside the kernel (a restore, psql)
-- bumps nothing.
CREATE FUNCTION graph.record_attr_rev() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
  NEW.doc := NEW.doc || jsonb_build_object(
    'attrRev', CASE WHEN TG_OP = 'UPDATE' AND jsonb_typeof(OLD.doc->'attrRev') = 'number' THEN (OLD.doc->>'attrRev')::bigint + 1 ELSE 1 END,
    'changedAt', (extract(epoch FROM clock_timestamp()) * 1000)::bigint);
  RETURN NEW;
END $fn$;
-- The type-row bump is one statement per writing statement, over its transition table: a row-level trigger ran a nested UPDATE per
-- type row, which made a batch upsert two to three times slower. A record this transaction already wrote is skipped: its own write
-- bumped it, so a record and its type row written together count once.
CREATE FUNCTION graph.record_type_rows_bump_records() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, graph, pg_temp AS $fn$
DECLARE
  typed text[] := ARRAY['artifacts', 'codeFiles', 'comments', 'deals', 'files', 'links', 'mails', 'meetings', 'messages', 'products',
                        'projects', 'prs', 'sqlColumns', 'sqlTables', 'sqlViews', 'tickets', 'webpages'];
BEGIN
  -- A statement trigger fires on every statement, of no rows too, and the update below fires it again: it stops where the
  -- statement wrote no type row.
  IF NOT EXISTS (SELECT 1 FROM newtab t WHERE t.coll = ANY (typed)) THEN
    RETURN NULL;
  END IF;
  UPDATE graph.nodes n SET doc = n.doc
    FROM (SELECT DISTINCT t.org_id, t.id FROM newtab t WHERE t.coll = ANY (typed)) w
    WHERE n.org_id = w.org_id AND n.coll = 'records' AND n.id = w.id AND n.xmin <> pg_current_xact_id()::xid;
  RETURN NULL;
END $fn$;
SELECT kernel.exempt_trigger('graph.record_type_rows_bump_records()', 'rewrites the records rows of the type rows a statement just wrote, unchanged, so record_attr_rev bumps them as the writer of graph.*, in its transaction', 'security-review');
CREATE TRIGGER record_attr_rev BEFORE INSERT OR UPDATE OF doc ON graph.nodes FOR EACH ROW
  WHEN (NEW.coll = 'records' AND current_setting('pipeshub.attr_rev_write', true) = 'on')
  EXECUTE FUNCTION graph.record_attr_rev();
-- A trigger with a transition table takes one event and no column list, hence two.
CREATE TRIGGER record_type_rows_bump_records_ins AFTER INSERT ON graph.nodes REFERENCING NEW TABLE AS newtab FOR EACH STATEMENT
  WHEN (current_setting('pipeshub.attr_rev_write', true) = 'on') EXECUTE FUNCTION graph.record_type_rows_bump_records();
CREATE TRIGGER record_type_rows_bump_records_upd AFTER UPDATE ON graph.nodes REFERENCING NEW TABLE AS newtab FOR EACH STATEMENT
  WHEN (current_setting('pipeshub.attr_rev_write', true) = 'on') EXECUTE FUNCTION graph.record_type_rows_bump_records();
-- They fire under session_replication_role = replica too, as the stats and change-capture triggers do: the setting above, which no
-- replication apply or restore session carries, is what keeps them out of those.
ALTER TABLE graph.nodes ENABLE ALWAYS TRIGGER record_attr_rev, ENABLE ALWAYS TRIGGER record_type_rows_bump_records_ins,
  ENABLE ALWAYS TRIGGER record_type_rows_bump_records_upd;
-- A trigger runs its function whatever the writer's privileges; no role calls them.
REVOKE EXECUTE ON FUNCTION graph.record_attr_rev(), graph.record_type_rows_bump_records() FROM PUBLIC;
