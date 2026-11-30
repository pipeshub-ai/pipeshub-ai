-- ADR-MEM-04: which memory's deletion buried a tombstone last. Accepting that same memory on review never lifts it,
-- so a delete racing the acceptance keeps its tombstone (no transaction needed). Null for a tombstone buried before.
ALTER TABLE harness.memory_tombstones ADD COLUMN memory_id text COLLATE "C";
