-- ADR-MEM-03 D4: a memory a person deleted, as a SHA-256 of its owner, scope, conversation and normalised words,
-- never the text. A later proposal with the same id waits for the person's review instead of being kept at once.
-- Erased with the person, the conversation (session scope) and the org.
CREATE TABLE harness.memory_tombstones (
  org_id text NOT NULL,
  tombstone_id text COLLATE "C" NOT NULL,
  owner_id text COLLATE "C" NOT NULL,
  scope text NOT NULL CHECK (scope IN ('user', 'session')),
  session_id text COLLATE "C",
  buried_at bigint NOT NULL,
  region text NOT NULL,
  PRIMARY KEY (org_id, tombstone_id)
);
CREATE INDEX memory_tombstones_by_owner ON harness.memory_tombstones (org_id, owner_id);
CREATE INDEX memory_tombstones_by_session ON harness.memory_tombstones (org_id, session_id) WHERE session_id IS NOT NULL;

SELECT kernel.apply_rls('harness.memory_tombstones', 'org', p_jobs => true);
GRANT SELECT, INSERT, UPDATE, DELETE ON harness.memory_tombstones TO pipeshub_node, pipeshub_jobs;
