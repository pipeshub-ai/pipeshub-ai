-- When a memory point's part was said (metadata.saidAt, epoch milliseconds UTC) on its row: a memory search filters on a closed-open range of
-- it, and a vector search reads the point row alone, so the key it filters on must be here rather than probed in the payload.
ALTER TABLE retrieval.points ADD COLUMN IF NOT EXISTS said_at bigint;          -- added online by db.migrate (ONLINE_COLUMNS) on an existing install
