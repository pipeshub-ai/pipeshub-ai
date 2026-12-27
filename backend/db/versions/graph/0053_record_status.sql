-- graph.record_status holds of each record what a listing filtered by indexing status reads: its connector, its status and when it last changed as the listing orders it (kg/model.py listing_ts: the
-- source's time, else the platform's, else 0; one that is not a number is missing). In graph.nodes a status is one field of a document of a few kilobytes and no index answers it alone: the records of
-- one status of a connector, half a million of 1.6 million, were 2 GB of scattered pages, 15 s from a disk. Here they are one range of record_status_listed (80 MB, 0.2 s).
-- The writes of graph.nodes keep it, in their own transactions, so it is of the same commit as the documents in every snapshot. Not kg.records: the projection does not follow the status, which the
-- indexing pipeline changes several times a record. A row may outlive its record (one deleted while the records of before were read into the table, or given another id): what reads it joins it to the live rows of kg.
-- The records of before it are read into the table by app/services/graph_db/postgres/record_status.py, in pages of record ids: ``after`` is the last one read, ``done`` says all of them are. Until then
-- the listing asks graph.nodes.
CREATE TABLE graph.record_status (org_id text NOT NULL, id text NOT NULL, connector_id text, status text, updated_ms bigint, PRIMARY KEY (org_id, id));
-- Partial, so that no plan looks a record up by its id here: while the statistics know nothing of an organisation yet that costs as much as by the key, and it reads every record of the organisation.
CREATE INDEX record_status_listed ON graph.record_status (org_id, connector_id, status, updated_ms DESC NULLS LAST, id COLLATE "C") WHERE connector_id IS NOT NULL;
CREATE TABLE graph.record_status_sweeps (org_id text NOT NULL PRIMARY KEY, after text NOT NULL, done boolean NOT NULL DEFAULT false);
ALTER TABLE graph.record_status SET (autovacuum_analyze_scale_factor = 0.02, autovacuum_analyze_threshold = 200, autovacuum_vacuum_scale_factor = 0.05, autovacuum_vacuum_insert_scale_factor = 0.05);
SELECT kernel.apply_rls('graph.record_status', 'org');
SELECT kernel.apply_rls('graph.record_status_sweeps', 'org');
-- every service that writes the graph keeps the rows (the trigger runs as the writer)
GRANT SELECT, INSERT, UPDATE, DELETE ON graph.record_status TO pipeshub_connectors, pipeshub_indexing, pipeshub_query;
GRANT SELECT, INSERT, UPDATE, DELETE ON graph.record_status_sweeps TO pipeshub_connectors;
GRANT SELECT ON graph.record_status_sweeps TO pipeshub_indexing, pipeshub_query;

-- A statement's records at once, in the order of their ids. enable_nestloop and jit are off for kg_0004's reason, and the fields are written out for graph_0021's (a function per row costs ten times the
-- update). A status or a connector of more than 200 characters is none a listing asks for; whole, it could be too long for the index and would fail the write.
CREATE FUNCTION graph.record_status_keep() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, graph, pg_temp SET enable_nestloop = off SET jit = off AS $fn$
DECLARE gone record;
BEGIN
  IF current_user = 'pipeshub_restore' THEN      -- the backup holds the rows
    RETURN NULL;
  END IF;
  IF TG_OP = 'INSERT' THEN
    INSERT INTO graph.record_status AS s (org_id, id, connector_id, status, updated_ms)
      SELECT n.org_id, n.id, left(n.doc->>'connectorId', 200), left(n.doc->>'indexingStatus', 200),
          CASE WHEN jsonb_typeof(d.at) <> 'number' THEN NULL WHEN d.at::numeric >= -9223372036854775808 AND d.at::numeric < 9223372036854775808 THEN trunc(d.at::numeric)::bigint END
        FROM newtab n CROSS JOIN LATERAL (SELECT coalesce(nullif(n.doc->'sourceLastModifiedTimestamp', 'null'), nullif(n.doc->'updatedAtTimestamp', 'null'), '0') AS at) d
        WHERE n.coll = 'records' ORDER BY n.org_id, n.id
      ON CONFLICT (org_id, id) DO UPDATE SET connector_id = excluded.connector_id, status = excluded.status, updated_ms = excluded.updated_ms;
  ELSIF TG_OP = 'UPDATE' THEN
    INSERT INTO graph.record_status AS s (org_id, id, connector_id, status, updated_ms)
      SELECT n.org_id, n.id, left(n.doc->>'connectorId', 200), left(n.doc->>'indexingStatus', 200),
          CASE WHEN jsonb_typeof(d.at) <> 'number' THEN NULL WHEN d.at::numeric >= -9223372036854775808 AND d.at::numeric < 9223372036854775808 THEN trunc(d.at::numeric)::bigint END
        FROM newtab n LEFT JOIN oldtab o ON o.org_id = n.org_id AND o.coll = n.coll AND o.id = n.id
          CROSS JOIN LATERAL (SELECT coalesce(nullif(n.doc->'sourceLastModifiedTimestamp', 'null'), nullif(n.doc->'updatedAtTimestamp', 'null'), '0') AS at) d
        WHERE n.coll = 'records' AND (o.id IS NULL OR (n.doc->'indexingStatus', n.doc->'connectorId', d.at) IS DISTINCT FROM (o.doc->'indexingStatus', o.doc->'connectorId',
          coalesce(nullif(o.doc->'sourceLastModifiedTimestamp', 'null'), nullif(o.doc->'updatedAtTimestamp', 'null'), '0')))      -- no old row: the record's id changed
        ORDER BY n.org_id, n.id
      ON CONFLICT (org_id, id) DO UPDATE SET connector_id = excluded.connector_id, status = excluded.status, updated_ms = excluded.updated_ms;
  ELSE
    FOR gone IN SELECT o.org_id, array_agg(o.id) AS ids FROM oldtab o WHERE o.coll = 'records' GROUP BY o.org_id LOOP
      DELETE FROM graph.record_status s WHERE s.org_id = gone.org_id AND s.id = ANY(gone.ids);
    END LOOP;
  END IF;
  RETURN NULL;
END $fn$;
SELECT kernel.exempt_trigger('graph.record_status_keep()', 'keeps graph.record_status, the status of each record, as the writer of graph.nodes and in its transaction; reads nothing but its transition tables', 'security-review');
CREATE TRIGGER record_status_insert AFTER INSERT ON graph.nodes REFERENCING NEW TABLE AS newtab FOR EACH STATEMENT EXECUTE FUNCTION graph.record_status_keep();
CREATE TRIGGER record_status_update AFTER UPDATE ON graph.nodes REFERENCING OLD TABLE AS oldtab NEW TABLE AS newtab FOR EACH STATEMENT EXECUTE FUNCTION graph.record_status_keep();
CREATE TRIGGER record_status_delete AFTER DELETE ON graph.nodes REFERENCING OLD TABLE AS oldtab FOR EACH STATEMENT EXECUTE FUNCTION graph.record_status_keep();
ALTER TABLE graph.nodes ENABLE ALWAYS TRIGGER record_status_insert, ENABLE ALWAYS TRIGGER record_status_update, ENABLE ALWAYS TRIGGER record_status_delete;
-- As graph.stats_sweeps: a restored row is not kept, so a backup older than the table is read into it again.
CREATE TRIGGER graph_record_status_sweeps_restore BEFORE INSERT ON graph.record_status_sweeps FOR EACH ROW WHEN (current_user = 'pipeshub_restore') EXECUTE FUNCTION graph.stats_app_restored();
REVOKE EXECUTE ON FUNCTION graph.record_status_keep() FROM PUBLIC;
