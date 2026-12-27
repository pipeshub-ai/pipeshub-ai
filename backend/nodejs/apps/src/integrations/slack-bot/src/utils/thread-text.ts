/**
 * How a question the bot sends carries what its Slack thread says. The server reads these marks too: such a question
 * repeats words whose sources nobody names.
 */

/** Before the lines of a thread its person is alone in with the bot. */
export const THREAD_LINES_OPEN = 'Slack thread context:';

// Plain-text markers, not an HTML-like tag: the XSS check rejects `<tag>` in a request body.
export const THREAD_CONTEXT_OPEN = '[BEGIN UNTRUSTED SLACK THREAD CONTEXT]';
export const THREAD_CONTEXT_CLOSE = '[END UNTRUSTED SLACK THREAD CONTEXT]';

/** Whether a question was sent with what its thread says. */
export const carriesThreadText = (query: unknown): boolean =>
  typeof query === 'string' &&
  [`${THREAD_LINES_OPEN}\n`, THREAD_CONTEXT_OPEN].some((mark) =>
    query.includes(mark),
  );
