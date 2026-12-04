-- Temporary chats stay out of history lists. A constant false default keeps
-- existing rows and older inserts unchanged. expires_at is the crash backstop.
-- Every statement is safe to run again. This step was first numbered 0007, a number the chat lifecycle step also took, so a
-- database may already hold its columns, and a database that took this one as 0007 never ran the chat lifecycle step: the
-- lifecycle columns are added here too, if they are missing (see 0007_chat_lifecycle.sql).
ALTER TABLE conversation.chat_sessions
  ADD COLUMN IF NOT EXISTS is_temporary boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS expires_at timestamptz,
  ADD COLUMN IF NOT EXISTS deleted_at bigint,
  ADD COLUMN IF NOT EXISTS access_revoked_at bigint;
