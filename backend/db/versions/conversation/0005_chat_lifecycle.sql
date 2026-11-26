-- When a session was deleted and when the people it was shared with lost access to its attachments and artifacts (ms).
-- The purge removes a deleted session once the grace window after `deleted_at` has passed; a deleted session without
-- `deleted_at` was deleted before the column existed and waits for the backfill.
ALTER TABLE conversation.chat_sessions
  ADD COLUMN deleted_at bigint,
  ADD COLUMN access_revoked_at bigint;

-- Its indexes are built in the .py (ensure_index): the table exists before this revision.
