import { shownTitle, THREAD_TITLE, UNTITLED_CHAT } from './quoted-selection';

/** The sentences that name a chat, as they stand before and after its name in quotes: what writes and what reads them. */
export const CHAT_NOTICES = {
  opened: ['You can now open ', '.'],
  openedShared: ['You can now open the chat ', '.'],
  removed: ['Your access to the chat ', ' was removed.'],
  archived: ['The owner archived the chat ', '.'],
  restored: ['The owner restored the chat ', '.'],
  deleted: ['The chat ', ' was deleted.'],
} as const;

export const chatNotice = (
  [before, after]: readonly [string, string],
  title: string,
): string => `${before}"${title}"${after}`;

/** A chat's title another notice names, at its start or in the quotes it stands in, when it is a Slack thread's words. */
const NAMED_TITLE = new RegExp(`^([^"]*")?${THREAD_TITLE.slice(1)}[\\s\\S]*$`);

/** Kinds that name something else than a chat. Every other kind may name one. */
const NAMES_NO_CHAT =
  /^((agent|collection|group|project|team)\.|projectAdded$)/;

/** `text` with the title of the chat it names as it is shown. A title can hold quotes: a known sentence is told by its own words. */
const shownWords = (text: string): string => {
  for (const [before, after] of Object.values(CHAT_NOTICES))
    if (text.startsWith(`${before}"`) && text.endsWith(`"${after}`)) {
      const title = text.slice(before.length + 1, -after.length - 1);
      return chatNotice([before, after], shownTitle(title));
    }
  return text.replace(NAMED_TITLE, (_all, before?: string) =>
    before === undefined ? UNTITLED_CHAT : `${before}${UNTITLED_CHAT}".`,
  );
};

/** A stored notice as it leaves the server: the chat it names goes by the title the chat is shown with (`shownTitle`). */
export const shownNotice = <
  T extends {
    type?: string;
    title?: string;
    message?: string;
    payload?: Record<string, unknown>;
  },
>(
  row: T,
): T =>
  NAMES_NO_CHAT.test(row.type ?? '')
    ? row
    : {
        ...row,
        ...(typeof row.title === 'string' && { title: shownWords(row.title) }),
        ...(typeof row.message === 'string' && {
          message: shownWords(row.message),
        }),
        ...(row.payload && {
          payload: Object.fromEntries(
            Object.entries(row.payload).map(([key, value]) => [
              key,
              typeof value === 'string' ? shownTitle(value) : value,
            ]),
          ),
        }),
      };
