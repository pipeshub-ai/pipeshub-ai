-- A record's resolved values (app/services/graph_db/attr_rev.py, RESOLVED_VALUES_COLUMN): the typed values the record index holds for it,
-- kept beside the record so the graph can filter and aggregate on them. A column of its own, outside doc: record_attr_rev (graph_0043) fires
-- on UPDATE OF doc, so writing them moves neither attrRev nor changedAt (they are an output of the index projection, never an input). A
-- whole-record write sets doc only, so it keeps them, and they go with the row. Nullable and unindexed: nothing writes them in this release,
-- and a read evaluates them on the records it has already admitted.
-- On an existing install db.migrate adds it before this transaction (ONLINE_COLUMNS). ALTER TABLE takes the table's exclusive lock even when IF NOT EXISTS
-- finds the column, and keeps it until this transaction commits, so the statement runs only where the column is missing (a new install).
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'graph.nodes'::regclass AND attname = 'rv' AND NOT attisdropped) THEN
    ALTER TABLE graph.nodes ADD COLUMN rv jsonb;
  END IF;
END $$;
