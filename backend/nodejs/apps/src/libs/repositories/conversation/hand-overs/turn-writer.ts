/**
 * Whose a failed run or a question card is that names no one: whoever its turn's question names (the nearest question
 * before it). When that names no one either, or there is none, it is the chat owner's of its time (`asOfItsOwner`) while
 * nobody ever wrote in the chat but whoever owned it then, and else nobody's.
 */
import { HANDED_OVER } from '../chat-files';

/** The writer of a row that is nobody's: an id no person has. */
export const NOBODY = '000000000000000000000000';

const RUN_ROWS = ['error', 'tool_call'];

/** A failed run or a question card that names no one, read with all three names. */
export function asksItsTurn(row: object): boolean {
  const { messageType, senderId, authorUserId, requestedBy } = row as Record<
    string,
    unknown
  >;
  return (
    RUN_ROWS.includes(messageType as string) &&
    senderId == null &&
    authorUserId == null &&
    requestedBy == null
  );
}

/** A failed run that names no one, as a condition on MongoDB. */
export const UNNAMED_FAILURE = {
  messageType: 'error',
  requestedBy: null,
  authorUserId: null,
  senderId: null,
};

/** `row`, which names no one, as `writer`'s; `withSender` as in `asOfItsOwner`. As it is when there is no writer. */
export const asItsWriters = <T extends object>(
  row: T,
  writer: string | null | undefined,
  withSender = false,
): T =>
  writer == null
    ? row
    : {
        ...row,
        requestedBy: writer,
        ...(withSender && { senderId: writer }),
      };

/** The same on PostgreSQL, of the row `m`: the writer, or NULL for every other row and for one that is its owner's. */
export const TURN_WRITER = `(CASE WHEN m.message_type IN ('error', 'tool_call')
    AND m.sender_id IS NULL AND m.author_user_id IS NULL AND m.requested_by IS NULL THEN COALESCE(
    (SELECT COALESCE(q.sender_id, q.author_user_id, q.requested_by) FROM conversation.chat_messages q
      WHERE q.org_id = m.org_id AND q.session_id = m.session_id AND q.message_type = 'user_query' AND q.seq < m.seq
      ORDER BY q.seq DESC LIMIT 1),
    (SELECT '${NOBODY}' FROM conversation.chat_sessions h
      WHERE h.org_id = m.org_id AND h.id = m.session_id
        AND EXISTS (SELECT 1 FROM conversation.chat_messages o, LATERAL (SELECT COALESCE((SELECT e->>'from'
              FROM jsonb_array_elements(h.metadata->'${HANDED_OVER}') WITH ORDINALITY AS t(e, i)
              WHERE (e->>'seq')::bigint >= o.seq ORDER BY i LIMIT 1), h.user_id) AS id) owner
          WHERE o.org_id = m.org_id AND o.session_id = m.session_id
            AND (o.sender_id <> owner.id OR o.author_user_id <> owner.id OR o.requested_by <> owner.id)))) END)`;
