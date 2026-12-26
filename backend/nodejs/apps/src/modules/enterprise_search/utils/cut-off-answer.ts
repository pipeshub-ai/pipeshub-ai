/**
 * Error answers whose `answer` is text the model wrote: a cut-off answer (`answer_cut_off`, `answer_cut_off_cpu`) keeps
 * what the model had shown before it stopped. Only the message row may hold that text, because only the row is checked
 * per record for each reader; anything else (the session's failure record, a Slack post) uses the fixed reason.
 */
const CUT_OFF_ANSWER_CODES: ReadonlySet<string> = new Set([
  'answer_cut_off',
  'answer_cut_off_cpu',
]);

export const CUT_OFF_FAIL_REASON =
  'The AI model stopped responding partway through, so the answer was cut off. Try again, or ask a shorter question.';

export const isCutOffAnswer = (errorCode: unknown): boolean =>
  typeof errorCode === 'string' && CUT_OFF_ANSWER_CODES.has(errorCode);
