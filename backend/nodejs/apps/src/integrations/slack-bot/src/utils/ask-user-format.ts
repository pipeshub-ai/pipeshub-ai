import { escapeSlackText } from './slack-escape';

export interface AskUserQuestionOption {
  id: string;
  label: string;
  isUserInput?: boolean;
  /** Set when the option is a record: its reply names it by number, never by its label. */
  recordId?: unknown;
}

/** The id a card gives its "something else" choice; the web card adds it on its own, a server-built card may list it. */
export const SOMETHING_ELSE_OPTION_ID = '__something_else__';

/** The most characters of an option id the chat request accepts. */
const OPTION_ID_MAX_LENGTH = 128;

/**
 * The options of a question a person can choose by number: those with an id and a label. The card message and the
 * reply reader both use this list, so number N means the same option in both. The "something else" choice is left
 * out: a reply that matches no option is the person's own words.
 */
export function selectableOptions(
  question: Pick<AskUserQuestionItem, 'options'>,
): AskUserQuestionOption[] {
  if (!Array.isArray(question.options)) return [];
  return question.options.filter(
    (o): o is AskUserQuestionOption =>
      Boolean(o) &&
      typeof o === 'object' &&
      typeof o.id === 'string' &&
      o.id.length > 0 &&
      o.id.length <= OPTION_ID_MAX_LENGTH &&
      o.id !== SOMETHING_ELSE_OPTION_ID &&
      typeof o.label === 'string' &&
      o.label.trim().length > 0,
  );
}

export interface AskUserQuestionItem {
  uuid: string;
  question: string;
  options: AskUserQuestionOption[];
  multiSelect?: boolean;
}

export interface AskUserQuestionPayload {
  name?: string;
  userIntent?: string;
  /** When the card stops being answerable (an ISO time the server set); a card with none does not expire. */
  expiresAt?: string;
  questions: AskUserQuestionItem[];
}

/**
 * Whether a Slack channel id is a direct message with the bot. Numbered options (which can name records) are posted
 * only there: a channel thread is read by people the question was not asked of.
 */
export const isDirectMessageChannel = (channel: string | undefined): boolean =>
  typeof channel === 'string' && channel.startsWith('D');

export interface AskUserQuestionEvent {
  status?: string;
  toolData?: AskUserQuestionPayload;
}

export function isAskUserQuestionToolName(toolName: string): boolean {
  const name = toolName.trim().toLowerCase();
  return (
    name === "ask_user_question" ||
    name.endsWith("__ask_user_question") ||
    name.endsWith("_ask_user_question") ||
    name.endsWith(".ask_user_question")
  );
}

function parseJsonObject(raw: unknown): Record<string, unknown> | null {
  let value = raw;
  if (typeof value === "string") {
    try {
      value = JSON.parse(value);
    } catch {
      return null;
    }
  }
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  return value as Record<string, unknown>;
}

function normalizeQuestions(raw: unknown): AskUserQuestionItem[] {
  if (!Array.isArray(raw)) return [];
  const questions: AskUserQuestionItem[] = [];
  for (const item of raw) {
    if (!item || typeof item !== "object") continue;
    const q = item as Record<string, unknown>;
    const question =
      typeof q.question === "string"
        ? q.question
        : typeof q.prompt === "string"
          ? q.prompt
          : "";
    if (!question.trim()) continue;
    const uuid =
      (typeof q.uuid === "string" && q.uuid) ||
      (typeof q.id === "string" && q.id) ||
      `q-${questions.length + 1}`;
    questions.push({
      uuid,
      question: question.trim(),
      options: Array.isArray(q.options)
        ? (q.options as AskUserQuestionOption[])
        : [],
      multiSelect: Boolean(q.multiSelect),
    });
  }
  return questions;
}

/**
 * Accepts CUSTOM `{status,toolData}`, raw tool result, or tool args and
 * returns a normalized ask-user event (or null when no questions exist).
 */
export function coerceAskUserQuestionEvent(
  raw: unknown,
): AskUserQuestionEvent | null {
  const obj = parseJsonObject(raw);
  if (!obj) return null;

  const toolDataRaw =
    obj.toolData && typeof obj.toolData === "object"
      ? (obj.toolData as Record<string, unknown>)
      : obj;

  const questions = normalizeQuestions(toolDataRaw.questions);
  if (questions.length === 0) return null;

  const userIntent =
    (typeof toolDataRaw.userIntent === "string" && toolDataRaw.userIntent) ||
    (typeof toolDataRaw.user_intent === "string" && toolDataRaw.user_intent) ||
    undefined;

  return {
    status: typeof obj.status === "string" ? obj.status : "success",
    toolData: {
      name:
        typeof toolDataRaw.name === "string"
          ? toolDataRaw.name
          : "ask_user_question",
      ...(userIntent ? { userIntent } : {}),
      ...(typeof toolDataRaw.expiresAt === 'string'
        ? { expiresAt: toolDataRaw.expiresAt }
        : {}),
      questions,
    },
  };
}

/**
 * Formats ask_user_question tool data as plain Slack mrkdwn. The numbered options are listed only with
 * `options: true` (a direct message); without it only the questions are posted, and the reply is the person's words.
 */
export function formatAskUserQuestionMrkdwn(
  event: AskUserQuestionEvent,
  { options: listOptions = false }: { options?: boolean } = {},
): string | null {
  const normalized = coerceAskUserQuestionEvent(event);
  const questions = normalized?.toolData?.questions;
  if (!questions || questions.length === 0) {
    return null;
  }

  const lines: string[] = ["*I need a bit more information:*"];

  const intent =
    typeof normalized.toolData?.userIntent === "string"
      ? normalized.toolData.userIntent.trim()
      : "";
  if (intent) {
    lines.push(`_${escapeSlackText(intent)}_`);
  }

  questions.forEach((q, index) => {
    lines.push("");
    lines.push(`${index + 1}. ${escapeSlackText(q.question)}`);
    const options = listOptions ? selectableOptions(q) : [];
    options.forEach((option, optionIndex) => {
      lines.push(
        `      ${optionIndex + 1}) ${escapeSlackText(option.label.trim())}`,
      );
    });
    if (options.length > 0 && q.multiSelect) {
      lines.push('      _Choose one or more, for example 1, 3._');
    }
  });
  const anyOptions =
    listOptions && questions.some((q) => selectableOptions(q).length > 0);

  lines.push("");
  lines.push(
    anyOptions
      ? '_Reply in this thread with the number of your choice, or in your own words. With several questions, put each answer on its own line._'
      : '_Reply in this thread with your answers._',
  );
  return lines.join("\n");
}
