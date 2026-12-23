-- Memory's own reverse index from a cited record to the memories whose citations name it (CIT-2): one row per memory and
-- record it cites, written by the memory store in the unit that writes the memory, and gone with the memory (ON DELETE
-- CASCADE). A btree on equality, so it serves the read under row security, which a containment test over the memory's
-- citations (`@>`, not leakproof) cannot.
CREATE TABLE harness.memory_cited_records (
  org_id text NOT NULL,
  record_id text COLLATE "C" NOT NULL,
  memory_id text COLLATE "C" NOT NULL,
  region text NOT NULL,
  PRIMARY KEY (org_id, record_id, memory_id),
  FOREIGN KEY (org_id, memory_id) REFERENCES harness.memories (org_id, memory_id) ON DELETE CASCADE
);
CREATE INDEX memory_cited_records_by_memory ON harness.memory_cited_records (org_id, memory_id);

SELECT kernel.apply_rls('harness.memory_cited_records', 'org', p_jobs => true);
GRANT SELECT, INSERT, UPDATE, DELETE ON harness.memory_cited_records TO pipeshub_node, pipeshub_jobs;
