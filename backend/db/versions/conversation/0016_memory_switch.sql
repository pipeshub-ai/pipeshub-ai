-- A conversation's own memory switch: false when its owner turned memory off for it, NULL (on) otherwise. Nullable with
-- no default, so a row from before reads as on and older code's inserts and updates keep working.
ALTER TABLE conversation.chat_sessions
  ADD COLUMN memory_on boolean;
