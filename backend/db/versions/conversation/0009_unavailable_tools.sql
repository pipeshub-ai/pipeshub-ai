-- The tools an answer ran without because its asker had not connected them, as the web app shows them to that asker.
-- A constant default: existing rows read as having none, and an older build's inserts and updates keep working.
ALTER TABLE conversation.chat_messages
  ADD COLUMN unavailable_tools jsonb NOT NULL DEFAULT '[]';
