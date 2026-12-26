-- The journal's record index: which records a run's journal events hold text of, written in the append's unit, so a
-- deleted record's events are found without opening the org's sealed journal. One row per record, stream and run
-- (run_id '' for a session's own events); last_seq is the last event that named the record, so a redaction drops only
-- the refs of events it read.
CREATE TABLE harness.journal_record_refs (
  org_id text NOT NULL,
  record_id text COLLATE "C" NOT NULL,
  stream_id text COLLATE "C" NOT NULL,
  run_id text COLLATE "C" NOT NULL,
  session_id text COLLATE "C" NOT NULL,
  last_seq bigint NOT NULL CHECK (last_seq > 0),
  region text NOT NULL,
  PRIMARY KEY (org_id, record_id, stream_id, run_id)
);
CREATE INDEX journal_record_refs_by_session ON harness.journal_record_refs (org_id, session_id);

-- A stream begun before the index has its events indexed by the deleted-record sweep; a new stream is indexed from its
-- first append. NULL: not yet. db.migrate adds it before the upgrade's transaction (ONLINE_COLUMNS); a new install here.
ALTER TABLE harness.stream_counters ADD COLUMN IF NOT EXISTS refs_indexed boolean;
-- The last `rev` a redaction stamped on a run of the stream: a reader holding a rewritten run reads it again.
ALTER TABLE harness.stream_counters ADD COLUMN IF NOT EXISTS rev bigint;

SELECT kernel.apply_rls('harness.journal_record_refs', 'org', p_jobs => true);
GRANT SELECT, INSERT, UPDATE, DELETE ON harness.journal_record_refs TO pipeshub_node, pipeshub_jobs;
