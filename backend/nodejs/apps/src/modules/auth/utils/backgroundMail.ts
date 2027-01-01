import axios from 'axios';

/** The pauses before the second and the third attempt. */
export const BACKGROUND_MAIL_RETRY_DELAYS_MS: readonly number[] = [
  2_000, 5_000,
];

/** The mail route's 503: a temporary refusal, a lost connection or settings it could not read just then. */
const isTemporaryMailFailure = (error: unknown): boolean =>
  axios.isAxiosError(error) && error.response?.status === 503;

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
