import axios from 'axios';

import { SMTP_PROBLEM_MESSAGES } from '../../mail/types/mail-event.types';

/** The pauses before the second and the third attempt. */
export const BACKGROUND_MAIL_RETRY_DELAYS_MS: readonly number[] = [
  2_000, 5_000,
];

/**
 * The mail route's 503: a temporary refusal, a connection lost before the message was handed over, or settings it could
 * not read just then. Its 502 too, but only the one that says the mail server was not reached: that message never left.
 * Every other 502 (a refused login or message, a proxy's own) is final.
 */
const isTemporaryMailFailure = (error: unknown): boolean => {
  if (!axios.isAxiosError<{ error?: { message?: string } }>(error)) {
    return false;
  }
  const { status, data } = error.response ?? {};
  return (
    status === 503 ||
    (status === 502 &&
      data?.error?.message === SMTP_PROBLEM_MESSAGES.unreachable)
  );
};

/**
 * For a sign-in mail sent after the request was answered: nobody is told that it failed, so a temporary failure is tried
 * again here. Any other failure, and the last temporary one, is thrown for the caller to log. A 504 is not tried again:
 * the mail server may still deliver that message.
 *
 * `stillWanted` is asked before every further attempt: a mail whose content was replaced meanwhile (a newer sign-in code)
 * is not sent, since it would arrive last with a code that no longer works. The result is then undefined.
 */
export async function sendMailInBackground<T>(
  send: () => Promise<T>,
  stillWanted: () => Promise<boolean> = async () => true,
): Promise<T | undefined> {
  for (const delayMs of BACKGROUND_MAIL_RETRY_DELAYS_MS) {
    try {
      return await send();
    } catch (error) {
      if (!isTemporaryMailFailure(error)) throw error;
    }
    await new Promise((resolve) => setTimeout(resolve, delayMs));
    if (!(await stillWanted())) return undefined;
  }
  return send();
}
