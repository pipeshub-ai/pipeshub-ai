-- ADR-MEM-03 D4: the import role's access to harness.memory_tombstones, which the document-store copy writes from
-- agentMemoryTombstones with the people's data (as 0009 gives it harness.memories). Without it the copy's inserts are
-- refused, and a deleted fact said again would be kept at once on the PostgreSQL side.
SELECT kernel.grant_import_access('harness.memory_tombstones'::regclass);
GRANT SELECT, INSERT, UPDATE, DELETE ON harness.memory_tombstones TO pipeshub_import;
