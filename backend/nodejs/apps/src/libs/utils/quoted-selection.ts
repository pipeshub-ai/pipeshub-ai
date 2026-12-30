import { THREAD_OPENING, typedQuestion } from './thread-text';

// Keep equal to frontend/app/(main)/chat/utils/quoted-selection.ts
export const QUOTED_SELECTION_HEADER = 'Quoted excerpt:\n"""\n';
export const QUOTED_SELECTION_FOOTER = '\n"""\n\n';

/** Whether `text` ends with the closing mark, with or without the blank line after it. */
const endsWithMark = (text: string): boolean =>
  text.trimEnd().endsWith(QUOTED_SELECTION_FOOTER.trimEnd());

/**
 * A message that opens with a quoted excerpt, split as anyone but its author may read it: its own words are what
 * follows the last closing mark. An excerpt can hold the mark itself (a selected code block whose docstring closes
 * with it), so the first mark is not where the excerpt ends; a question that types the mark loses its start instead,
 * never the reverse. A quote that never closes has no words of its own, nor has a message that ends with the mark: a
 * message is stored trimmed, which takes the blank line after it. `quoted` is false for a message with no quote.
 * What a Slack thread says before a question of the bot's (`typedQuestion`) is left out alike.
 */
export const splitQuotedSelection = (
  text: string,
): { quoted: boolean; question: string } => {
  const raw = typeof text === 'string' ? text : '';
  const typed = typedQuestion(raw);
  if (typed !== raw)
    return { quoted: true, question: splitQuotedSelection(typed).question };
  if (!raw.startsWith(QUOTED_SELECTION_HEADER)) {
    return { quoted: false, question: raw };
  }
  const body = raw.slice(QUOTED_SELECTION_HEADER.length);
  const close = endsWithMark(body)
    ? -1
    : body.lastIndexOf(QUOTED_SELECTION_FOOTER);
  return {
    quoted: true,
    question:
      close < 0 ? '' : body.slice(close + QUOTED_SELECTION_FOOTER.length),
  };
};

/** The title of a chat whose first question has no words of its own. */
export const UNTITLED_CHAT = 'Untitled';

/**
 * The title a chat takes from its first question. Everyone the chat reaches reads it, so a question that opens with a
 * quoted excerpt is titled by its own words alone, and one with none leaves the chat untitled.
 */
export const conversationTitleFromQuery = (query: string): string => {
  const { quoted, question } = splitQuotedSelection(query);
  const title = question.replace(/\s+/g, ' ').trim().slice(0, 100);
  return quoted && title === '' ? UNTITLED_CHAT : title;
};

/** What the title of a copy opens with, before that of its original. */
export const FORK_TITLE_PREFIX = 'Fork of ';

/**
 * A stored title taken from a question sent with what its Slack thread says, or a copy's named after such a chat, as a
 * pattern both document stores read too: what a list searches and sorts by is what it shows.
 */
export const THREAD_TITLE = `^(${FORK_TITLE_PREFIX})*${THREAD_OPENING}`;
const IS_THREAD_TITLE = new RegExp(THREAD_TITLE);

/** A stored title as it is shown, to anyone: a thread's words are not the person's, so such a chat reads as untitled. */
export const shownTitle = <T extends string | null | undefined>(
  title: T,
): T | string =>
  typeof title === 'string' && IS_THREAD_TITLE.test(title)
    ? UNTITLED_CHAT
    : title;
