-- ADR-MEM-04: every memory whose deletion buried a tombstone. Accepting one of them on review never lifts it, so a
-- delete racing the acceptance keeps its tombstone, in any order and without a transaction, however many memories of
-- the same fact are deleted at once. Empty for a tombstone buried before they were recorded.
ALTER TABLE harness.memory_tombstones ADD COLUMN memory_ids text[] COLLATE "C" NOT NULL DEFAULT '{}';
