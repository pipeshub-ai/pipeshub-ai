-- What a turn stores beside its content: who asked a row (author_user_id on a question, requested_by on an answer, an
-- error or a tool call) and the question an answer replies to (in_reply_to), read by the reader check; the change stamp
-- each row write takes from its session's counter (chat_sessions.rev, chat_messages.change_rev); a removed row, kept
-- emptied as a marker (removed_at, removed_by), which every read skips; and who asked the run a failed session failed on
-- (failed_run_by). Nullable or with a constant default: existing rows read as their owner's, never removed, unstamped.
ALTER TABLE conversation.chat_sessions
  ADD COLUMN rev int NOT NULL DEFAULT 0,
  ADD COLUMN failed_run_by conversation.oid24;
ALTER TABLE conversation.chat_messages
  ADD COLUMN change_rev int,
  ADD COLUMN removed_at timestamptz,
  ADD COLUMN removed_by conversation.oid24,
  ADD COLUMN author_user_id conversation.oid24,
  ADD COLUMN requested_by conversation.oid24,
  ADD COLUMN in_reply_to conversation.oid24;
