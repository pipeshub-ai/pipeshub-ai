-- The reader check's closures of answer versions (answer_closures), keyed `rowId@ver` (id) and kept beside the rows: what a
-- reader must pass to see a version as an earlier answer of another. Server-only, never returned to a caller, and a cache: a
-- closure that is missing is made again from the labels on the next read. One goes with its chat (the foreign key cascades).
-- The folds and lists a closure holds (self, add, chain, folded, spans, pub, shares) are one document (payload).
CREATE TABLE conversation.answer_closures (
  org_id text NOT NULL,
  id text COLLATE "C" NOT NULL,
  session_id conversation.oid24 NOT NULL,
  row_id text COLLATE "C" NOT NULL,
  ver text NOT NULL,
  rev int NOT NULL,
  payload jsonb NOT NULL,
  size int NOT NULL,
  digest text NOT NULL,
  at timestamptz NOT NULL,
  PRIMARY KEY (org_id, id),
  FOREIGN KEY (org_id, session_id) REFERENCES conversation.chat_sessions (org_id, id) ON DELETE CASCADE
);
CREATE INDEX answer_closures_by_session ON conversation.answer_closures (org_id, session_id);

SELECT kernel.apply_rls('conversation.answer_closures', 'org', p_jobs => true);
GRANT SELECT, INSERT, UPDATE, DELETE ON conversation.answer_closures TO pipeshub_node, pipeshub_jobs;

-- The rows that carry a share, on their current version or an archived one, are read per chat (listShareMarks): built in the
-- .py (ensure_index), chat_messages exists before this revision.
