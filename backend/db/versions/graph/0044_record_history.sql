-- A record's change history (app/modules/attributes/history.py): one document per record. The foreign key to the record's row deletes the
-- document in the statement that deletes the record, whichever statement that is, and makes an insert for a record whose delete is committing
-- wait and then fail, so no document outlives its record. graph.nodes is hash-partitioned, never by org, so no purge drops or detaches a
-- partition of it. hrev is the document's own counter: a writer names the value it read, and a write that lands in between refuses the other.
-- bytes is the encoded document's length, which bounds a read page before the documents are read.
CREATE TABLE graph.record_history (
  org_id text NOT NULL, coll text GENERATED ALWAYS AS ('records') STORED, record_id text NOT NULL, connector_id text NOT NULL,
  doc jsonb NOT NULL, hrev bigint NOT NULL, bytes integer NOT NULL,
  PRIMARY KEY (org_id, coll, record_id),
  FOREIGN KEY (org_id, coll, record_id) REFERENCES graph.nodes (org_id, coll, id) ON DELETE CASCADE
);
-- the walk of a connector's documents (a rewrite of every history it holds, a purge), in record order
CREATE INDEX record_history_connector ON graph.record_history (org_id, connector_id, record_id);
ALTER TABLE graph.record_history SET (autovacuum_analyze_scale_factor = 0.02, autovacuum_analyze_threshold = 200, autovacuum_vacuum_scale_factor = 0.05);
-- the daily sweep lists the orgs that hold documents across orgs (graph.system_record_history_orgs)
SELECT kernel.apply_rls('graph.record_history', 'org', p_vetted => true);
GRANT SELECT, INSERT, UPDATE, DELETE ON graph.record_history TO pipeshub_connectors, pipeshub_indexing;
GRANT SELECT ON graph.record_history TO pipeshub_query;
