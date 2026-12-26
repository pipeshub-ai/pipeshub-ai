-- A message's content revision: moved by every write that changes its text (content, parts), and by nothing else, so a
-- reader can tell which version of a message it holds. NULL on a row never rewritten, which reads as revision 0: a row
-- written before this column is taken as found. Nullable with no default, so older code's inserts and updates keep working.
ALTER TABLE conversation.chat_messages
  ADD COLUMN content_rev int;
