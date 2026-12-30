-- The deletion log: a hard delete of a record, record group or app leaves a row in the transaction that removes the node, so the change feed learns of
-- deletes, which leave no node to be found by. Filled by the trigger below, so every statement that deletes from graph.nodes is covered without its writer
-- knowing. A connector or org purge writes one row of its own scope in each of its transactions and sets pipeshub.deletion_scope there, which stops the per-node
-- rows: its reader drops the whole connector or org at once. One insert per statement, as the stats log (graph_0021). Rows are written only in a
-- session where pipeshub.attr_rev_write is 'on' (the release switch the kernel sets in every unit, graph_0046): the log is the delete half of the
-- change feed that switch starts. The connectors service trims rows past the retention, and an org's erase removes all of its rows.
CREATE TABLE graph.deletion_log (
  org_id text NOT NULL, id bigint GENERATED ALWAYS AS IDENTITY, scope text NOT NULL CHECK (scope IN ('node', 'connector', 'org')), coll text,
  connector_id text, node_id text, deleted_at bigint NOT NULL, PRIMARY KEY (org_id, id)
);
CREATE INDEX deletion_log_at ON graph.deletion_log (org_id, deleted_at, id);
ALTER TABLE graph.deletion_log SET (autovacuum_analyze_scale_factor = 0.02, autovacuum_analyze_threshold = 200, autovacuum_vacuum_scale_factor = 0.05);
SELECT kernel.apply_rls('graph.deletion_log', 'org');
-- every service that deletes graph nodes writes the log (the trigger runs as the writer); the connectors service also trims it
GRANT SELECT, INSERT, DELETE ON graph.deletion_log TO pipeshub_connectors;
GRANT SELECT, INSERT ON graph.deletion_log TO pipeshub_indexing, pipeshub_query;

CREATE FUNCTION graph.deletion_log_nodes() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, graph, pg_temp AS $fn$
BEGIN
  IF current_user = 'pipeshub_restore' OR current_setting('pipeshub.attr_rev_write', true) IS DISTINCT FROM 'on'
     OR coalesce(current_setting('pipeshub.deletion_scope', true), '') IN ('connector', 'org') THEN
    RETURN NULL;
  END IF;
  INSERT INTO graph.deletion_log (org_id, scope, coll, connector_id, node_id, deleted_at)
    SELECT o.org_id, 'node', o.coll, CASE o.coll WHEN 'apps' THEN o.id ELSE o.doc->>'connectorId' END, o.id,
           (extract(epoch FROM clock_timestamp()) * 1000)::bigint
    FROM oldtab o WHERE o.coll IN ('records', 'recordGroups', 'apps');
  RETURN NULL;
END
$fn$;
SELECT kernel.exempt_trigger('graph.deletion_log_nodes()', 'inserts a row per deleted record, record group or app into graph.deletion_log as the writer of graph.*, in its transaction; reads nothing but its transition table', 'security-review');
CREATE TRIGGER deletion_log_nodes AFTER DELETE ON graph.nodes REFERENCING OLD TABLE AS oldtab FOR EACH STATEMENT EXECUTE FUNCTION graph.deletion_log_nodes();

ALTER TABLE graph.nodes ENABLE ALWAYS TRIGGER deletion_log_nodes;
REVOKE EXECUTE ON FUNCTION graph.deletion_log_nodes() FROM PUBLIC;
