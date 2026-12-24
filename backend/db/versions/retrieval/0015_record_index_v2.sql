-- The record index (app/services/vector_db/pgvector/record_index.py): one row per record, keyed by org and record id.
-- The attribute part (fence, doc_hash, the keyword terms, the keys present, the typed values and the rest of the closed
-- attribute field set in `part`) is replaced by one conditional statement when the new fence is higher; the scope part
-- (`scope`) is written when the row is inserted and by the scope writers only. A deleted record keeps its row as a
-- tombstone at the highest fence, so no late attribute write brings it back; the tombstone collector removes it later.
-- An attribute field the projector wrote as null stays null (a tombstone holds no keyword list), so readers test
-- `tombstone IS NOT TRUE` and an overlap with a null list matches nothing.
-- Not partitioned by org: the GIN posting lists of keys every org holds are shared (a cost to read, not a leak: row
-- security still decides which rows a statement sees).
CREATE TABLE retrieval.record_index_v2 (
  org_id        text    NOT NULL,
  record_id     text    NOT NULL,
  connector_id  text    NOT NULL,
  fence         bigint  NOT NULL,
  doc_hash      text,
  tombstone     boolean,
  deleted_at    bigint,
  attr_kw       text[],
  attr_present  text[],
  attrs         jsonb   NOT NULL DEFAULT '{}',
  part          jsonb   NOT NULL DEFAULT '{}',
  scope         jsonb   NOT NULL DEFAULT '{}',
  PRIMARY KEY (org_id, record_id)
);
-- The writer reads a connector's rows by record id (reconcile) and removes them (purge); the collector finds old tombstones.
CREATE INDEX record_index_v2_connector ON retrieval.record_index_v2 (org_id, connector_id, record_id);
CREATE INDEX record_index_v2_tombstones ON retrieval.record_index_v2 (org_id, connector_id, deleted_at) WHERE tombstone;
-- Every keyword equality and terms filter compiles to `attr_kw && $terms`. fastupdate off: a pending list that large
-- writes fill is merged by the next reader, which then waits on it.
CREATE INDEX record_index_v2_attr_kw ON retrieval.record_index_v2 USING gin (attr_kw) WITH (fastupdate = off);
CREATE INDEX record_index_v2_attr_present ON retrieval.record_index_v2 USING gin (attr_present) WITH (fastupdate = off);

SELECT kernel.apply_rls('retrieval.record_index_v2', 'org', p_jobs => true);

-- The indexing service projects records into it. The connectors service removes an org's or a connector's rows when it
-- purges them. The query service reads it once a reader exists.
GRANT SELECT, INSERT, UPDATE, DELETE ON retrieval.record_index_v2 TO pipeshub_indexing, pipeshub_jobs;
GRANT SELECT, DELETE ON retrieval.record_index_v2 TO pipeshub_connectors;
GRANT SELECT ON retrieval.record_index_v2 TO pipeshub_query;
