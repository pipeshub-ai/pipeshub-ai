import {
  SOMETHING_ELSE_OPTION_ID,
  selectableOptions,
  type AskUserQuestionItem,
  type AskUserQuestionPayload,
} from './ask-user-format';
import {
  RECORD_CHOICE_QUESTION,
  recordOptionLabel,
} from '../../../../libs/utils/card-options-access';

/**
 * Turns a person's Slack reply to an open question card into the chat request's `User selections:` text and the
 * options they chose, by id. The ids come only from the card the bot saved when it posted the questions: a number
 * or a label in the reply is looked up there, and an id typed in the reply is never read as an id.
 */

/** One answer of the chat request's `answers` field. */
export interface CardAnswer {
  questionUuid: string;
  optionIds: string[];
  text?: string;
}

export interface CardReply {
  /** The reply as the chat request's `query`: `User selections:` then one `N. "question" → answer` line each. */
  text: string;
  answers: CardAnswer[];
}

// The limits of the chat request's `answers` field. A reply that would break one is sent without it.
const ANSWERS_MAX = 12;
const ANSWER_OPTIONS_MAX = 8;
const ANSWER_TEXT_MAX = 2000;
const QUESTION_UUID_MAX = 64;

const isRecordOption = (option: unknown): boolean =>
  typeof option === 'object' &&
  option !== null &&
  Object.prototype.hasOwnProperty.call(option, 'recordId') &&
  (option as { recordId?: unknown }).recordId !== undefined;

/** A question whose options are records is said as the template, and each option by its number: never by a title. */
const isRecordQuestion = (question: AskUserQuestionItem): boolean =>
  Array.isArray(question.options) && question.options.some(isRecordOption);

const normalizeLabel = (text: string): string =>
  text.toLowerCase().replace(/\s+/g, ' ').trim();

interface QuestionAnswer {
  /** What the reply line says for this question, as the `User selections:` line shows it. */
  shown: string;
  optionIds: string[];
  text?: string;
}

function labelMatches(
  options: ReturnType<typeof selectableOptions>,
  label: string,
): string[] {
  const wanted = normalizeLabel(label);
  if (!wanted) return [];
  return options
    .filter((o) => normalizeLabel(o.label) === wanted)
    .map((o) => o.id);
}

/** Numbers like `2` or `1, 3`; null when the reply is anything else. */
function parseNumbers(reply: string): number[] | null {
  if (!/^\d+(?:\s*(?:,|;|and|&|\s)\s*\d+)*$/i.test(reply)) return null;
  return (reply.match(/\d+/g) ?? []).map(Number);
}

function answerQuestion(
  question: AskUserQuestionItem,
  line: string,
): QuestionAnswer | null {
  const reply = line.trim();
  if (!reply) return null;
  const options = selectableOptions(question);
  const multi = Boolean(question.multiSelect);

  const typed = (): QuestionAnswer => {
    const offersOther =
      Array.isArray(question.options) &&
      question.options.some(
        (o) => Boolean(o) && o.id === SOMETHING_ELSE_OPTION_ID,
      );
    return offersOther
      ? {
          shown: reply,
          optionIds: [SOMETHING_ELSE_OPTION_ID],
          text: reply,
        }
      : { shown: reply, optionIds: [], text: reply };
  };
  const chosen = (ids: string[]): QuestionAnswer => {
    const unique = [...new Set(ids)];
    const labels = unique.map((id) => {
      const option = options.find((o) => o.id === id);
      if (option === undefined) return id;
      if (!isRecordOption(option)) return option.label.trim();
      return /^Option \d+$/.test(option.label.trim())
        ? option.label.trim()
        : recordOptionLabel(question.options.indexOf(option) + 1);
    });
    return { shown: labels.join(', '), optionIds: unique };
  };

  // Numbers: exact, whatever the labels are. One number picks one option; several only on a multi-select question.
  const numbers = parseNumbers(reply);
  if (numbers) {
    const inRange = numbers.every((n) => n >= 1 && n <= options.length);
    if (inRange && (multi || numbers.length === 1)) {
      return chosen(
        numbers.flatMap((n) => {
          const option = options.at(n - 1);
          return option ? [option.id] : [];
        }),
      );
    }
    return typed();
  }

  // The whole reply is one option's label; two options with the same label make it ambiguous (the person's words).
  const whole = labelMatches(options, reply);
  if (whole.length === 1) return chosen(whole);
  if (whole.length > 1) return typed();

  // Several labels on a multi-select question, each naming exactly one option.
  if (multi && /[,;]/.test(reply)) {
    const parts = reply.split(/[,;]/);
    const ids: string[] = [];
    for (const part of parts) {
      const found = labelMatches(options, part);
      const only = found.at(0);
      if (found.length !== 1 || only === undefined) return typed();
      ids.push(only);
    }
    return chosen(ids);
  }
  return typed();
}

/** One line per question, in order; a line may start with its own number (`1. `, `2) `, `3: `). */
function replyLines(questionCount: number, reply: string): string[] | null {
  if (questionCount === 1) {
    const whole = reply.trim();
    return whole ? [whole] : null;
  }
  const lines = reply
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean);
  if (lines.length !== questionCount) return null;
  const prefix = /^(\d+)\s*[.):]\s+(.*)$/;
  const numbered = lines.map((l) => prefix.exec(l));
  if (numbered.every((m, i) => m && Number(m[1]) === i + 1)) {
    return numbered.map((m) => (m?.[2] ?? '').trim());
  }
  return lines;
}

const oneLine = (text: string): string => text.replace(/\s*\n\s*/g, ' ').trim();

/**
 * Reads `reply` against the saved `card`. Null when the reply picks nothing from it and offers nothing to send
 * by id (no option chosen and no "something else" on the card), or when the reply does not fit the card (a
 * different number of lines than questions, a value past a limit of the request): the caller then sends the reply
 * as it came, as before.
 */
export function resolveCardReply(
  card: AskUserQuestionPayload,
  reply: string,
): CardReply | null {
  const questions = Array.isArray(card.questions) ? card.questions : [];
  if (questions.length === 0 || questions.length > ANSWERS_MAX) return null;
  const lines = replyLines(questions.length, reply);
  if (!lines) return null;

  const answers: CardAnswer[] = [];
  const shownLines: string[] = [];
  for (const [index, question] of questions.entries()) {
    const answer = answerQuestion(question, lines.at(index) ?? '');
    if (!answer) return null;
    const asked = isRecordQuestion(question)
      ? RECORD_CHOICE_QUESTION
      : question.question;
    shownLines.push(`${index + 1}. "${asked}" → ${oneLine(answer.shown)}`);
    if (
      question.uuid.length > QUESTION_UUID_MAX ||
      answer.optionIds.length > ANSWER_OPTIONS_MAX ||
      (answer.text?.length ?? 0) > ANSWER_TEXT_MAX
    ) {
      return null;
    }
    answers.push({
      questionUuid: question.uuid,
      optionIds: answer.optionIds,
      ...(answer.text !== undefined ? { text: answer.text } : {}),
    });
  }
  // Words alone pick nothing by id: such a reply is sent as it came. Beside a pick they go with it, so none is lost.
  if (!answers.some((a) => a.optionIds.length > 0)) return null;
  return { text: `User selections:\n${shownLines.join('\n')}`, answers };
}

/**
 * The `query` and `answers` fields of the chat request for a reply: with an open card the reply resolves against, the
 * `User selections:` text and the chosen ids; otherwise the reply as it came, with no `answers`.
 */
export function cardReplyRequestFields(
  card: AskUserQuestionPayload | null,
  reply: string,
  query: string,
): { query: string; answers?: CardAnswer[] } {
  const resolved = card ? resolveCardReply(card, reply) : null;
  return resolved
    ? { query: resolved.text, answers: resolved.answers }
    : { query };
}

// ---------------------------------------------------------------------------
// The card a thread is waiting on
// ---------------------------------------------------------------------------

/** A card is read for a reply for this long after it was posted; a longer-parked turn has expired in the app too. */
const CARD_TTL_MS = 6 * 60 * 60 * 1000;
const CARD_STORE_MAX = 500;

interface SavedCard {
  card: AskUserQuestionPayload;
  savedAt: number;
}

const savedCards = new Map<string, SavedCard>();

/** One card per person, per bot, per Slack thread: only the person it asked can answer it. */
export function openCardKey(parts: {
  orgId: string;
  botId: string;
  threadId: string;
  slackUserId: string;
}): string {
  return JSON.stringify([
    parts.orgId,
    parts.botId,
    parts.threadId,
    parts.slackUserId,
  ]);
}

export function saveOpenCard(
  key: string,
  card: AskUserQuestionPayload,
  now: number = Date.now(),
): void {
  savedCards.delete(key);
  savedCards.set(key, { card, savedAt: now });
  while (savedCards.size > CARD_STORE_MAX) {
    const oldest = savedCards.keys().next().value;
    if (oldest === undefined) break;
    savedCards.delete(oldest);
  }
}

export function readOpenCard(
  key: string,
  now: number = Date.now(),
): AskUserQuestionPayload | null {
  const saved = savedCards.get(key);
  if (!saved) return null;
  if (now - saved.savedAt > CARD_TTL_MS || cardExpired(saved.card, now)) {
    savedCards.delete(key);
    return null;
  }
  return saved.card;
}

/**
 * Whether the card is past the time the server said it is answerable until (`expiresAt`). A card with none does not
 * expire; one whose time cannot be read counts as expired, so nothing is read against it.
 */
function cardExpired(card: AskUserQuestionPayload, now: number): boolean {
  if (card.expiresAt === undefined) return false;
  const until = Date.parse(card.expiresAt);
  return Number.isNaN(until) || until <= now;
}

/**
 * Puts a card's text in front of the person, then saves the card for a numbered reply (`save`): in place of the
 * activity message when there is one (`update`, true once Slack took it), else, or when that update did not land, as a
 * new message (`post`, which throws when Slack refuses it). A card is saved only once Slack took its text: a numbered
 * reply is never read against a card the person did not see.
 */
export async function showThenSaveCard(
  text: string,
  update: ((text: string) => Promise<boolean>) | undefined,
  post: (text: string) => Promise<void>,
  save: () => void,
): Promise<void> {
  if (update === undefined || !(await update(text))) await post(text);
  save();
}

export function closeOpenCard(key: string): void {
  savedCards.delete(key);
}

/** Failures that happen before a connection is made, so the server never saw the request. */
const NOT_CONNECTED = new Set(['ECONNREFUSED', 'ENOTFOUND', 'EAI_AGAIN']);

/**
 * The chat request for a reply read against `card` failed. When the failure says the server did not take the reply (no
 * connection was made, or it answered 4xx), the card is opened again, so the person's next reply is read against it.
 * When the server may have taken it (a reset, a timeout, a 5xx) the card stays closed; nothing is ever sent again on
 * the person's behalf. A card saved since is kept.
 */
export function reopenCardAfterFailedReply(
  key: string,
  card: AskUserQuestionPayload,
  error: unknown,
): void {
  const failure = error as {
    code?: unknown;
    response?: { status?: unknown };
  } | null;
  const status = failure?.response?.status;
  const notTaken =
    typeof status === 'number'
      ? status >= 400 && status < 500
      : typeof failure?.code === 'string' && NOT_CONNECTED.has(failure.code);
  if (notTaken && !savedCards.has(key)) saveOpenCard(key, card);
}

/** For tests. */
export function clearOpenCardsForTest(): void {
  savedCards.clear();
}
