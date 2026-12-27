import { shownTitle, THREAD_TITLE, UNTITLED_CHAT } from './quoted-selection';

/** A chat's title a notice names, at its start or in the quotes it stands in, when it is a Slack thread's words. */
const NAMED_TITLE = new RegExp(`^([^"]*")?${THREAD_TITLE.slice(1)}[\\s\\S]*$`);
const shownWords = (text: string): string =>
  text.replace(NAMED_TITLE, (_all, before?: string) =>
    before === undefined ? UNTITLED_CHAT : `${before}${UNTITLED_CHAT}".`,
  );

/** A stored notice as it leaves the server: the chat it names goes by the title the chat is shown with (`shownTitle`). */
export const shownNotice = <
  T extends {
    title?: string;
    message?: string;
    payload?: Record<string, unknown>;
  },
>(
  row: T,
): T => ({
  ...row,
  ...(typeof row.title === 'string' && { title: shownWords(row.title) }),
  ...(typeof row.message === 'string' && { message: shownWords(row.message) }),
  ...(row.payload && {
    payload: Object.fromEntries(
      Object.entries(row.payload).map(([key, value]) => [
        key,
        typeof value === 'string' ? shownTitle(value) : value,
      ]),
    ),
  }),
});
