-- A memory point's partition (metadata.partitionKey), owner (metadata.ownerId), item (metadata.itemId) and status (metadata.status) on its row,
-- as vrid and block_id are for a record's point: every memory index call pins the partition, its searches filter on the status, and it reconciles
-- and deletes an owner's points by owner and item. A vector search reads the point row alone, so a key it filters on must be here (or probed).
ALTER TABLE retrieval.points ADD COLUMN IF NOT EXISTS partition_key text;      -- added online by db.migrate (ONLINE_COLUMNS) on an existing install
ALTER TABLE retrieval.points ADD COLUMN IF NOT EXISTS owner_id text;
ALTER TABLE retrieval.points ADD COLUMN IF NOT EXISTS item_id text;
ALTER TABLE retrieval.points ADD COLUMN IF NOT EXISTS item_status text;
-- STORAGE MAIN like the other short columns: a row with a 1024-dimension halfvec is past the 2 KB TOAST target, and the default would move them
-- out of line. A catalog change only; new leaves copy it (CREATE TABLE ... LIKE ... INCLUDING ALL).
ALTER TABLE retrieval.points ALTER COLUMN partition_key SET STORAGE MAIN, ALTER COLUMN owner_id SET STORAGE MAIN,
  ALTER COLUMN item_id SET STORAGE MAIN, ALTER COLUMN item_status SET STORAGE MAIN;
