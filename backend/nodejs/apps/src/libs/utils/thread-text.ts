/**
 * How a question the Slack bot sends carries what its thread says. The model of that turn reads all of it; what the
 * chat keeps and shows as the question, and what a later turn is given of it, are the person's own words (`typedQuestion`).
 * The worker splits it the same way (`harness_core/context/thread_text.py`); `contracts/harness/vectors/thread-text.json`
 * holds both to it.
 */

/** Before the lines of a thread its person is alone in with the bot. */
export const THREAD_LINES_OPEN = 'Slack thread context:';

// Plain-text markers, not an HTML-like tag: the XSS check rejects `<tag>` in a request body.
export const THREAD_CONTEXT_OPEN = '[BEGIN UNTRUSTED SLACK THREAD CONTEXT]';
export const THREAD_CONTEXT_CLOSE = '[END UNTRUSTED SLACK THREAD CONTEXT]';

/** What a question opens with when its thread has others in it. */
export const THREAD_BLOCK_INTRO = `The block between ${THREAD_CONTEXT_OPEN} and ${THREAD_CONTEXT_CLOSE} below is`;

/** Before the person's own words, after each of the two. */
export const TYPED_AFTER_LINES = 'Current slack message/query: ';
export const TYPED_AFTER_BLOCK = "Current user's message: ";

const FORMS = [
  [`${THREAD_LINES_OPEN}\n`, `\n\n${TYPED_AFTER_LINES}`],
  [THREAD_BLOCK_INTRO, `\n${THREAD_CONTEXT_CLOSE}\n\n${TYPED_AFTER_BLOCK}`],
] as const;

/** Whether a question was sent with what its thread says. */
export const carriesThreadText = (query: unknown): boolean =>
  typeof query === 'string' && FORMS.some(([open]) => query.startsWith(open));

/** How a text that opens with either reads as a pattern, its spaces folded or not: the same in both document stores. */
export const THREAD_OPENING = `[ \\t\\r\\n]*(${[
  THREAD_LINES_OPEN,
  `The block between ${THREAD_CONTEXT_OPEN}`,
]
  .map((open) => open.replace(/[[\]]/g, '\\$&').replace(/ /g, '[ \\t\\r\\n]+'))
  .join('|')})`;
const OPENS_WITH_THREAD = new RegExp(`^${THREAD_OPENING}`);

/** The same of a line cut from one, its spaces folded: what a reply keeps. A title's rule is `THREAD_TITLE`. */
export const opensWithThreadText = (line: string): boolean =>
  OPENS_WITH_THREAD.test(line);

/**
 * The words a person typed, without what their thread says. They follow the last mark: a thread can hold the mark
 * itself, so a question that types it loses its start, never the reverse. With no mark there are none.
 */
export const typedQuestion = (query: string): string => {
  const mark = FORMS.find(([open]) => query.startsWith(open))?.[1];
  if (mark === undefined) return query;
  const at = query.lastIndexOf(mark);
  return at < 0 ? '' : query.slice(at + mark.length);
};

const asPattern = (text: string): string => text.replace(/[[\].]/g, '\\$&');

/** Each form as patterns both document stores read: how its question opens, and the mark its typed words follow. */
export const THREAD_FORMS = FORMS.map(([open, mark]) => ({
  open: asPattern(open),
  mark: asPattern(mark),
}));

/** A stored row as it is read: of a question kept with what its thread said, the typed words alone, for anyone. */
export const asTyped = <T extends object>(row: T): T => {
  const { messageType, content } = row as {
    messageType?: unknown;
    content?: unknown;
  };
  return messageType === 'user_query' && carriesThreadText(content)
    ? { ...row, content: typedQuestion(content as string) }
    : row;
};

/**
 * Whether a stored row came with what a thread says: a question marked so (`carriedThread`) or still stored with the
 * words, or an answer whose run took in a message with them.
 */
export const cameWithThreadText = (row: {
  messageType?: unknown;
  content?: unknown;
  parts?: unknown;
  carriedThread?: unknown;
}): boolean => row.carriedThread === true || holdsThreadText(row);

/** Whether a stored row still holds what a thread says: a copy that loses it says nothing of it but by a mark. */
export const holdsThreadText = (row: {
  messageType?: unknown;
  content?: unknown;
  parts?: unknown;
}): boolean =>
  (row.messageType === 'user_query' &&
    typeof row.content === 'string' &&
    opensWithThreadText(row.content)) ||
  (Array.isArray(row.parts) &&
    (
      row.parts as ReadonlyArray<{
        type?: unknown;
        content?: unknown;
      } | null>
    ).some(
      (part) =>
        part?.type === 'user_input' &&
        typeof part.content === 'string' &&
        opensWithThreadText(part.content),
    ));
