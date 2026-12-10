-- A collection marked deleting keeps its rows until the upkeep worker deletes them (python -m db.maintain collection-purge, and every
-- pass of `upkeep --watch`). deleting_since starts the grace that outlasts writers which resolved the collection before the mark;
-- purged_at says no row of it is left, and the jobs sweep then deletes the catalog row. A collection already marked when this runs
-- starts its grace now.
ALTER TABLE retrieval.collections ADD COLUMN deleting_since timestamptz, ADD COLUMN purged_at timestamptz;
UPDATE retrieval.collections SET deleting_since = now() WHERE status = 'deleting' AND deleting_since IS NULL;
SELECT kernel.allow_vetted_delete('retrieval.collections');

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM kernel.lock_keys WHERE class_id = 7367 AND name <> 'retrieval_collection_purge') THEN
    RAISE EXCEPTION 'advisory-lock class 7367 is already registered as %', (SELECT name FROM kernel.lock_keys WHERE class_id = 7367);
  END IF;
  INSERT INTO kernel.lock_keys VALUES (7367, 'retrieval_collection_purge', 'one purge of a deleted collection''s rows per org at a time')
    ON CONFLICT (class_id) DO NOTHING;
END $$;
