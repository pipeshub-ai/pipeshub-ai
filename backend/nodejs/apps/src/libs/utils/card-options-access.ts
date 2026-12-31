/**
 * Question cards as a reader may see them. An option that names a record (`recordId`, set only on cards the server
 * builds) is shown only to a reader who can read that record, checked when the message is read, so an option whose
 * record became unreadable disappears, and a question left without options goes with it. A card reply (its
 * text and option ids, found by the card it answers) belongs to the conversation's owner: other readers see neither the card,
 * which `redactMessagesFor` already drops with every tool row of someone else's chat, nor the reply.
 *
 * No text taken from a record is kept with a card or a reply. A question whose options name records is stored and
 * shown as `RECORD_CHOICE_QUESTION`, its options as "Option N" and their ids, whatever the card it came from said;
 * a reply to it names the picked options by number, and one the reader cannot read as `CHOICE_MADE`. A card's summary
 * and call arguments are not sent where they could carry one.
 */

import { parseAnswerChoices } from './answer-choices';

type Obj = Record<string, unknown>;

const isObj = (v: unknown): v is Obj =>
  typeof v === 'object' && v !== null && !Array.isArray(v);

interface CardTool {
  toolName?: string;
  toolResult?: unknown;
}

export interface CardMessage {
  messageType?: string;
  content?: string;
  tools?: unknown[];
  parts?: unknown[];
  answers?: unknown;
  openCardReply?: unknown;
  answerChoices?: unknown;
}

const CARD_REPLY_PREFIX = 'User selections:';

/**
 * The words the app answers a card with: a question card's picks (`User selections:`), or an approval card's decision
 * (`Tool approval: allow` or `deny`). Python reads them after `str.lstrip()`, whose whitespace also covers \x1c-\x1f
 * and \x85.
 */
export const CARD_ANSWER_TEXT =
  // eslint-disable-next-line no-control-regex -- matching those characters is the point
  /^[\s\x1c-\x1f\x85]*(?:User selections:|Tool approval:[\s\x1c-\x1f\x85]*(?:allow|deny)[\s\x1c-\x1f\x85]*$)/u;

/**
 * Every field a writer sets on a stored user message to say it answers a card or a block of answer choices: the card it
 * was bound to (`answersCard`), the option ids that checked (`answers`), and whether text typed after an open card
 * answered it (`openCardReply`; false says the text is a request of its own). `answersACard` reads each one, and the
 * reader check's label read (`MESSAGE_LABEL_FIELDS`) reads them all.
 */
export const CARD_ANSWER_FIELDS = [
  'answersCard',
  'answers',
  'openCardReply',
] as const;

/**
 * Whether a stored user message answers a card or a block of answer choices, in any form it is stored in: by one of
 * `CARD_ANSWER_FIELDS` (bound to its card, the option ids it picked, or typed while the card was open), or in the
 * words the app answers a card with. The one test every view uses: the reader view, the model history and the stored
 * form all read a reply by it, so a form one of them knows is one all of them know.
 */
export const answersACard = (row: {
  messageType?: unknown;
  answersCard?: unknown;
  answers?: unknown;
  openCardReply?: unknown;
  content?: unknown;
}): boolean =>
  row.messageType === 'user_query' &&
  (row.answersCard != null ||
    (Array.isArray(row.answers) && row.answers.length > 0) ||
    row.openCardReply === true ||
    (typeof row.content === 'string' && CARD_ANSWER_TEXT.test(row.content)));

/** The one question a card of records asks, as it is stored and shown (the server's pre-run questions ask it). */
export const RECORD_CHOICE_QUESTION =
  'Several documents match. Which one should I use?';
/** An option of a card of records, by its place on the card as stored. */
export const recordOptionLabel = (number: number): string => `Option ${number}`;
/** What a reply says of a picked option the reader cannot read, or of a pick that cannot be checked. */
export const CHOICE_MADE = 'a choice was made';
/** What a model is told of a question call whose card it may not be shown. */
const CARD_WITHHELD = 'A question card was shown.';
const NO_PREFERENCE_ID = '__no_preference__';
const SOMETHING_ELSE_ID = '__something_else__';
const NO_PREFERENCE_TEXT = '[No preference]';
const NEUTRAL_LABEL = /^Option \d+$/;
const OPTION_KIND = /^[a-z][a-z0-9_]{0,31}$/;
const TIME = /^[\d\-T:.Z+]+$/;

const isCardTool = (tool: unknown): tool is CardTool =>
  isObj(tool) &&
  typeof tool.toolName === 'string' &&
  tool.toolName.includes('ask_user_question');

/** The card payload of a tool row, parsed when stored as JSON text; undefined when it is not one. */
const cardPayload = (result: unknown): Obj | undefined => {
  let value = result;
  if (typeof value === 'string') {
    try {
      value = JSON.parse(value);
    } catch {
      return undefined;
    }
  }
  return isObj(value) && Array.isArray(value.questions) ? value : undefined;
};

/** The time a card result (whole, or as a run's history withholds it) says it is answerable until, if it says one. */
const expiryOf = (result: unknown): string | undefined => {
  let value = result;
  if (typeof value === 'string') {
    try {
      value = JSON.parse(value);
    } catch {
      return undefined;
    }
  }
  const expiresAt = isObj(value) ? value.expiresAt : undefined;
  return typeof expiresAt === 'string' && TIME.test(expiresAt)
    ? expiresAt
    : undefined;
};

/**
 * What a run's history keeps of a card it may not show: the notice, with the time the card is answerable until, so
 * text typed after it is decided against the card's own expiry.
 */
const withheldCard = (
  payload: Obj | undefined,
): string | { withheld: string; expiresAt: string } => {
  const expiresAt = expiryOf(payload);
  return expiresAt === undefined
    ? CARD_WITHHELD
    : { withheld: CARD_WITHHELD, expiresAt };
};

/**
 * The record an option names: undefined when it names none. A `recordId` that is set but is not a non-empty string
 * cannot be checked, so it reads as `''`, which no reader can read.
 */
const optionRecordId = (option: unknown): string | undefined => {
  if (
    !isObj(option) ||
    !Object.prototype.hasOwnProperty.call(option, 'recordId')
  )
    return undefined;
  const id = option.recordId;
  if (id === undefined) return undefined;
  // Stored, a NaN (or anything else JSON cannot hold) is `null`: still set, so still a record, and unreadable.
  return typeof id === 'string' ? id : '';
};

/** A question whose options name a record: kept only in its neutral form. */
const isRecordQuestion = (question: unknown): boolean =>
  isObj(question) &&
  Array.isArray(question.options) &&
  question.options.some((option) => optionRecordId(option) !== undefined);

const holdsRecordQuestion = (payload: Obj | undefined): boolean =>
  payload !== undefined &&
  (payload.questions as unknown[]).some(isRecordQuestion);

const isCardPart = (part: unknown): part is Obj =>
  isObj(part) && part.type === 'tool_call' && isCardTool(part);

/**
 * Whether a saved call part's status says the call never ran: failed, blocked, or still waiting for approval. The
 * model history replays such a call as an error, and a question call that never ran showed no card.
 */
export const callDidNotRun = (status: unknown): boolean =>
  status === 'failed' || status === 'blocked' || status === 'awaiting_approval';

/** A question-call part whose card was put in front of the person: one that ran. */
const shownCardPart = (part: unknown): part is Obj =>
  isCardPart(part) && !callDidNotRun(part.status);

/** Every card a message holds: its card tool rows, and the card (and the call's arguments) of its question-call parts. */
const messageCards = (message: CardMessage): Obj[] => {
  const cards: Obj[] = [];
  for (const tool of message.tools ?? []) {
    const card = isCardTool(tool) ? cardPayload(tool.toolResult) : undefined;
    if (card !== undefined) cards.push(card);
  }
  for (const part of message.parts ?? []) {
    if (!isCardPart(part)) continue;
    for (const value of [part.resultPreview, part.args]) {
      const card = cardPayload(value);
      if (card !== undefined) cards.push(card);
    }
  }
  return cards;
};

/** A block of answer choices as the question it asks: its id, label and options (with their records). */
const blockQuestion = (message: CardMessage): Obj | undefined => {
  const block = parseAnswerChoices(message.answerChoices);
  return block === undefined
    ? undefined
    : { uuid: block.id, question: block.label, options: block.options };
};

/** Every question a message asked: those of its cards and the one its block of answer choices asks. */
const askedQuestions = (message: CardMessage): unknown[] => {
  const block = blockQuestion(message);
  return [
    ...messageCards(message).flatMap((card) => card.questions as unknown[]),
    ...(block === undefined ? [] : [block]),
  ];
};

/** Whether a message holds a card that cannot be read whole (a call's preview cut short): it may be of records. */
const holdsUnreadCard = (message: CardMessage): boolean =>
  (message.tools ?? []).some(
    (tool) =>
      isCardTool(tool) &&
      tool.toolResult !== undefined &&
      cardPayload(tool.toolResult) === undefined,
  ) ||
  (message.parts ?? []).some(
    (part) =>
      isCardPart(part) &&
      typeof part.resultPreview === 'string' &&
      part.resultPreview !== '' &&
      cardPayload(part.resultPreview) === undefined,
  );

/** Every record a message's cards name through their options, in its tool rows and its question-call parts. */
export const cardOptionRecordIds = (message: CardMessage): string[] => {
  const ids: string[] = [];
  for (const card of messageCards(message)) {
    for (const question of card.questions as unknown[]) {
      const options = isObj(question) ? question.options : undefined;
      for (const option of Array.isArray(options) ? options : []) {
        const id = optionRecordId(option);
        if (id !== undefined) ids.push(id);
      }
    }
  }
  return ids;
};

/** `readable` that answers false for an empty id and when it throws. */
const failClosed =
  (readable: (recordId: string) => boolean) =>
  (recordId: string): boolean => {
    if (recordId === '') return false;
    try {
      // Typed boolean, but a caller's predicate may hand back anything: only `true` reads as readable.
      const answer: unknown = readable(recordId);
      return answer === true;
    } catch {
      return false;
    }
  };

/**
 * Set on a card a reader is shown when a question of records left it because the access check got no answer for its
 * options (failed or timed out): the card then reads as "can't be checked right now", never as nothing at all.
 */
export const ACCESS_UNCHECKED = 'accessUnchecked';

const NEVER_UNCHECKED = (): boolean => false;

/** The records a question's options name. */
const questionRecordIds = (question: Obj): string[] =>
  (Array.isArray(question.options) ? question.options : []).flatMap(
    (option: unknown) => {
      const id = optionRecordId(option);
      return id === undefined || id === '' ? [] : [id];
    },
  );

/**
 * The name a reader is shown for a record option: given by the access check of this render, only for a record it
 * found readable. Undefined shows the neutral name. Used by reader views only, never for a stored form or history.
 */
type NameOf = (recordId: string) => string | undefined;
const NO_NAMES: NameOf = () => undefined;

/** An option's neutral name: "Option N" by its place on the card as stored (a neutral card keeps its own). */
const neutralLabel = (option: Obj, index: number): string =>
  typeof option.label === 'string' && NEUTRAL_LABEL.test(option.label)
    ? option.label
    : recordOptionLabel(index + 1);

/**
 * A question of records as anyone may be shown it: the template question and, of its options the reader can read,
 * only their ids, record ids, neutral names and kinds. Nothing else the question or an option holds is kept, so a
 * field added to a card carries nothing through here. Undefined when no option is left.
 */
const neutralQuestion = (
  question: Obj,
  ok: (recordId: string) => boolean,
  nameOf: NameOf,
): Obj | undefined => {
  const options: Obj[] = [];
  (question.options as unknown[]).forEach((option, index) => {
    if (!isObj(option) || typeof option.id !== 'string') return;
    const recordId = optionRecordId(option);
    if (recordId !== undefined && !ok(recordId)) return;
    options.push({
      id: option.id,
      label:
        (recordId !== undefined ? nameOf(recordId) : undefined) ??
        neutralLabel(option, index),
      ...(recordId !== undefined ? { recordId } : {}),
      isUserInput: false,
      ...(typeof option.kind === 'string' && OPTION_KIND.test(option.kind)
        ? { kind: option.kind }
        : {}),
    });
  });
  if (options.length === 0) return undefined;
  return {
    ...(typeof question.uuid === 'string' ? { uuid: question.uuid } : {}),
    question: RECORD_CHOICE_QUESTION,
    multiSelect: question.multiSelect === true,
    options,
  };
};

/**
 * The one check every card goes through before it is stored, or a reader or a model sees it: each question of
 * records in its neutral form, with only the options the reader can read, and a question left without options
 * removed. The card itself keeps only its name and expiry. The same object when the card holds no question of
 * records; undefined when no question is left.
 */
const readableCard = (
  payload: Obj,
  readable: (recordId: string) => boolean,
  nameOf: NameOf = NO_NAMES,
  unchecked: (recordId: string) => boolean = NEVER_UNCHECKED,
): Obj | undefined => {
  if (!holdsRecordQuestion(payload)) return payload;
  const ok = failClosed(readable);
  const questions: unknown[] = [];
  let lostToOutage = false;
  for (const question of payload.questions as unknown[]) {
    if (!isRecordQuestion(question)) {
      questions.push(question);
      continue;
    }
    const neutral = neutralQuestion(question as Obj, ok, (id) =>
      ok(id) ? nameOf(id) : undefined,
    );
    if (neutral !== undefined) questions.push(neutral);
    else if (questionRecordIds(question as Obj).some(unchecked))
      lostToOutage = true;
  }
  // A card hidden by an outage is kept as the fact that something could not be checked; one hidden by refusals goes.
  if (questions.length === 0 && !lostToOutage) return undefined;
  const expiresAt = payload.expiresAt;
  return {
    name: 'ask_user_question',
    ...(typeof expiresAt === 'string' &&
    TIME.test(expiresAt) &&
    !Number.isNaN(Date.parse(expiresAt))
      ? { expiresAt }
      : {}),
    questions,
    ...(lostToOutage ? { [ACCESS_UNCHECKED]: true } : {}),
  };
};

/**
 * A card as it is stored: its questions of records in their neutral form (every option kept). Any other value,
 * and a card with no question of records, is returned as it is.
 */
export const storedCardForm = (result: unknown): unknown => {
  const payload = cardPayload(result);
  if (payload === undefined) return result;
  const kept = readableCard(payload, () => true);
  if (kept === payload) return result;
  const form = kept ?? { name: 'ask_user_question', questions: [] };
  return typeof result === 'string' ? JSON.stringify(form) : form;
};

/**
 * A question-call part as a reader may see it: its card through `readableCard`, and no summary or arguments when the
 * card holds a question of records or cannot be read whole (then only `CARD_WITHHELD` is shown).
 */
const readablePart = (
  part: unknown,
  readable: (recordId: string) => boolean,
  nameOf: NameOf = NO_NAMES,
  unchecked: (recordId: string) => boolean = NEVER_UNCHECKED,
): unknown => {
  if (!isCardPart(part)) return part;
  const preview = cardPayload(part.resultPreview);
  const fromArgs = cardPayload(part.args);
  const hasPreview =
    part.resultPreview !== undefined && part.resultPreview !== '';
  if (
    (preview !== undefined || !hasPreview) &&
    !holdsRecordQuestion(preview) &&
    !holdsRecordQuestion(fromArgs)
  )
    return part;
  const { resultSummary: _summary, args: _args, ...rest } = part;
  if (!hasPreview) return rest;
  const kept =
    preview === undefined
      ? undefined
      : readableCard(preview, readable, nameOf, unchecked);
  return {
    ...rest,
    resultPreview: kept === undefined ? CARD_WITHHELD : JSON.stringify(kept),
  };
};

/**
 * The message with every option the reader cannot read (`readable(recordId)` false, including a check that could
 * not answer) removed from its cards, in its tool rows and its question-call parts, and every question of records in
 * its neutral form. A message whose cards name no record is returned as it is. `unchecked`: the records the check got
 * no answer for, so a card they empty is kept, marked `ACCESS_UNCHECKED`, instead of dropped.
 */
export const withReadableCardOptions = <M extends CardMessage>(
  message: M,
  readable: (recordId: string) => boolean,
  nameOf: NameOf = NO_NAMES,
  unchecked: (recordId: string) => boolean = NEVER_UNCHECKED,
): M => {
  const parts = message.parts?.map((part) =>
    readablePart(part, readable, nameOf, unchecked),
  );
  const partsChanged =
    parts !== undefined && parts.some((part, i) => part !== message.parts?.[i]);
  const withParts = partsChanged ? { ...message, parts } : message;
  if (!messageCards(message).some(holdsRecordQuestion)) return withParts;
  const tools = (message.tools ?? []).flatMap((tool) => {
    if (!isCardTool(tool)) return [tool];
    const payload = cardPayload(tool.toolResult);
    if (payload === undefined) return [tool];
    const kept = readableCard(payload, readable, nameOf, unchecked);
    if (kept === undefined) return [];
    if (kept === payload) return [tool];
    return [
      {
        ...tool,
        toolResult:
          typeof tool.toolResult === 'string' ? JSON.stringify(kept) : kept,
      },
    ];
  });
  return message.tools === undefined ? withParts : { ...withParts, tools };
};

/**
 * Which records a history's reader may see card options of. Model history is never built without one: a live route
 * builds it from the access check it ran for the reader (`historyCardAccess`), and a history read with no reader
 * check (the durable import, which is journaled and read again by later runs) uses `NO_RECORD_OPTIONS`.
 */
export interface CardOptionAccess {
  readonly readable: (recordId: string) => boolean;
  /** The check got no answer for this record (it failed, timed out or threw): hidden as well, but not refused. */
  readonly unchecked: (recordId: string) => boolean;
}

/**
 * What a reader's access check said of one record. `unchecked` is an outage: the option is hidden, and the reader is
 * told something could not be checked. `refused` is hidden and says nothing. A boolean reads as readable or refused.
 */
export type RecordOptionAnswer = 'readable' | 'refused' | 'unchecked';

/** No option that names a record is readable: for a history built where no reader check runs. */
export const NO_RECORD_OPTIONS: CardOptionAccess = Object.freeze({
  readable: () => false,
  unchecked: () => false,
});

/**
 * Every option of a record, in the card's stored (neutral) form. Only for checking a reply's option ids against the card
 * it answers and writing the reply's neutral text, as `storedCardReply` reads the saved card: never for a history a
 * model or a reader is given.
 */
export const STORED_CARD_OPTIONS: CardOptionAccess = Object.freeze({
  readable: () => true,
  unchecked: () => false,
});

/**
 * Access from a reader check. Only `readable` (or `true`) is readable. An empty id is refused: it names no record to
 * ask about. An answer that throws, or is anything but the three answers or a boolean, is unchecked.
 */
export const recordOptionsReadableBy = (
  answer: (recordId: string) => RecordOptionAnswer | boolean,
): CardOptionAccess => {
  const of = (recordId: string): RecordOptionAnswer => {
    if (recordId === '') return 'refused';
    try {
      const said: unknown = answer(recordId);
      if (said === true || said === 'readable') return 'readable';
      if (said === false || said === 'refused') return 'refused';
      return 'unchecked';
    } catch {
      return 'unchecked';
    }
  };
  return Object.freeze({
    readable: (recordId: string) => of(recordId) === 'readable',
    unchecked: (recordId: string) => of(recordId) === 'unchecked',
  });
};

/**
 * A turn's tool rows as the model may be told them: the card of every question call goes through `readableCard`.
 * A question call whose card holds a question of records, or whose text is not a whole card (a preview cut short),
 * loses its summary and arguments, which could carry what the card held; a card it may not show is sent as
 * `CARD_WITHHELD`. Rows of other tools, and cards that name no record, are returned as they are.
 */
export const readableHistoryToolResults = <
  R extends {
    tool_name?: string;
    result?: unknown;
    result_summary?: string;
    args?: unknown;
  },
>(
  rows: readonly R[],
  access: CardOptionAccess,
): R[] =>
  rows.map((row) => {
    if (!isCardTool({ toolName: row.tool_name })) return row;
    const payload = cardPayload(row.result);
    if (
      payload !== undefined &&
      !holdsRecordQuestion(payload) &&
      !holdsRecordQuestion(cardPayload(row.args))
    )
      return row;
    const { result_summary: _summary, args: _args, ...rest } = row;
    const shown =
      (payload === undefined
        ? undefined
        : readableCard(payload, access.readable)) ?? withheldCard(payload);
    return {
      ...rest,
      result:
        typeof row.result === 'string' && typeof shown !== 'string'
          ? JSON.stringify(shown)
          : shown,
    } as unknown as R;
  });

interface ReplyAnswer {
  questionUuid: string;
  optionIds: string[];
  text?: string;
}

const replyAnswers = (value: unknown): ReplyAnswer[] =>
  Array.isArray(value)
    ? value.filter(
        (a): a is ReplyAnswer =>
          isObj(a) &&
          typeof a.questionUuid === 'string' &&
          Array.isArray(a.optionIds) &&
          a.optionIds.every((id) => typeof id === 'string'),
      )
    : [];

const oneLine = (text: string): string => text.replace(/\s+/g, ' ').trim();

/** What one answer picked, as its reply line says it: options of records by number, never by their text. */
const answerLine = (
  question: Obj | undefined,
  answer: ReplyAnswer,
  ok: (recordId: string) => boolean,
): string => {
  const options = (
    Array.isArray(question?.options) ? question.options : []
  ) as unknown[];
  const ofRecords = question === undefined || isRecordQuestion(question);
  const typed =
    typeof answer.text === 'string' ? oneLine(answer.text) : undefined;
  const said = answer.optionIds.flatMap((id): string[] => {
    if (id === NO_PREFERENCE_ID) return [NO_PREFERENCE_TEXT];
    // Typed words beside options of records may name one: the answer says only that a choice was made.
    if (id === SOMETHING_ELSE_ID) return !ofRecords && typed ? [typed] : [];
    const index = options.findIndex((o) => isObj(o) && o.id === id);
    const option = options[index];
    if (!isObj(option)) return ofRecords ? [CHOICE_MADE] : [];
    const recordId = optionRecordId(option);
    if (recordId !== undefined && !ok(recordId)) return [CHOICE_MADE];
    if (ofRecords) return [neutralLabel(option, index)];
    if (option.isUserInput === true && typed) return [typed];
    return typeof option.label === 'string' ? [oneLine(option.label)] : [];
  });
  const text = ofRecords
    ? RECORD_CHOICE_QUESTION
    : typeof question.question === 'string'
      ? oneLine(question.question)
      : '';
  // A plain question answered only in words keeps them; words beside a question of records never are.
  const shown =
    said.length > 0
      ? said
      : !ofRecords && typed !== undefined && typed !== ''
        ? [typed]
        : [CHOICE_MADE];
  return `"${text}" → ${[...new Set(shown)].join(', ')}`;
};

/**
 * A reply's text after `messages[0..end)` (the saved messages; the turn it follows is their last) as it may be stored
 * and read.
 * After a card that asks a question of records (the turn's, or an earlier card the reply's ids name), a reply with
 * option ids is rebuilt from them (`answerLine`), and a `User selections:` reply without ids
 * says only that a choice was made: the words a client sent are never kept there. A card that cannot be read whole
 * may be of records, so a reply to it reads the same way. `idsFailed`: the client sent ids that did not check, so its
 * `User selections:` text cannot be read either. Any other reply, including words the person typed, is returned as it
 * is.
 */
const replyText = (
  content: string,
  answers: readonly ReplyAnswer[],
  messages: readonly CardMessage[],
  end: number,
  ok: (recordId: string) => boolean,
  idsFailed: boolean,
): string => {
  const { rows } = rowsBefore(messages, end);
  // A reply's ids may answer a card from an earlier turn: each is read against the question it names, wherever saved.
  // Only a reply with ids reads the earlier messages, so reading every reply of a chat stays linear in its length.
  const questions = new Map<string, Obj>();
  const earlier = answers.length > 0 ? messages.slice(0, end) : [];
  for (const question of earlier.flatMap(askedQuestions))
    if (isObj(question) && typeof question.uuid === 'string')
      questions.set(question.uuid, question);
  const ofRecords =
    rows.flatMap(askedQuestions).some(isRecordQuestion) ||
    answers.some((a) => isRecordQuestion(questions.get(a.questionUuid)));
  const unread = rows.some(holdsUnreadCard);
  const unknown = answers.some((a) => !questions.has(a.questionUuid));
  if (answers.length > 0 && (ofRecords || (unread && unknown))) {
    const lines = answers.map(
      (answer, i) =>
        `${i + 1}. ${answerLine(questions.get(answer.questionUuid), answer, ok)}`,
    );
    return `${CARD_REPLY_PREFIX}\n${lines.join('\n')}`;
  }
  if (
    answers.length === 0 &&
    (ofRecords || idsFailed || unread) &&
    content.trimStart().startsWith(CARD_REPLY_PREFIX)
  )
    return `${CARD_REPLY_PREFIX}\n1. "${RECORD_CHOICE_QUESTION}" → ${CHOICE_MADE}`;
  return content;
};

/**
 * The text to store for a reply sent after `messages` (the conversation as saved before it): `query` with the ids that
 * checked against its cards (`kept`). After a card of records it holds no word a client wrote about an option: the
 * template question and "Option N", or `CHOICE_MADE` for what the ids do not say.
 */
export const storedCardReply = (
  messages: readonly CardMessage[],
  query: string,
  kept: readonly unknown[] | undefined,
): string =>
  replyText(
    query,
    replyAnswers(kept),
    messages,
    messages.length,
    failClosed(() => true),
    false,
  );

/**
 * `messages[index]` as a reader may see it: a reply to a card of records is rebuilt from its ids for that reader, so
 * an option they cannot read is `CHOICE_MADE`, whatever text was stored. Any other message is returned as it is.
 */
export const readableCardReply = <M extends CardMessage>(
  messages: readonly M[],
  index: number,
  readable: (recordId: string) => boolean,
): M | undefined => {
  const message = messages[index];
  if (message?.messageType !== 'user_query') return message;
  const content = replyText(
    message.content ?? '',
    replyAnswers(message.answers),
    messages,
    index,
    failClosed(readable),
    false,
  );
  return content === (message.content ?? '')
    ? message
    : { ...message, content };
};

/**
 * Whether a message put a question in front of the person: a card in its tool rows (the `tool_call` row the live path
 * saves, or a regenerated answer's own copy), a card call among its `parts` (the answer of a card turn keeps only the
 * call there, when the call ran), or a block of answer choices (whatever its options).
 */
const holdsCard = (message: CardMessage | undefined): boolean =>
  (message?.tools ?? []).some(isCardTool) ||
  (message?.parts ?? []).some(shownCardPart) ||
  (message?.answerChoices !== undefined && message.answerChoices !== null);

/**
 * The rows saved before `messages[index]` back to the user message before it (that message not included): the turn a
 * user message follows, in stored order (question, card row, answer, …). `reachedStart` is true when no user message
 * was found before it, so the rows may not hold the whole turn.
 */
export const rowsBefore = <M extends CardMessage>(
  messages: readonly M[],
  index: number,
): { rows: M[]; reachedStart: boolean } => {
  const rows: M[] = [];
  for (let j = index - 1; j >= 0; j -= 1) {
    const row = messages[j];
    if (row?.messageType === 'user_query') return { rows, reachedStart: false };
    if (row !== undefined) rows.unshift(row);
  }
  return { rows, reachedStart: true };
};

/**
 * Whether a user message is a reply to a question card: any stored form `answersACard` knows, or a message sent after a
 * turn whose rows hold a card or a block (`earlier`: those rows, see `rowsBefore`; a single row is read as the turn),
 * unless it was stored as a request of its own (`openCardReply: false`, decided from the saved card when it was sent).
 */
export const isCardReply = (
  message: CardMessage,
  earlier?: CardMessage | readonly CardMessage[],
): boolean => {
  if (message.messageType !== 'user_query') return false;
  const rows =
    earlier === undefined ? [] : Array.isArray(earlier) ? earlier : [earlier];
  return (
    answersACard(message) ||
    (message.openCardReply !== false &&
      rows.some((row: CardMessage) => holdsCard(row)))
  );
};

/** How a tapped reply or an approval's answer starts, after the whitespace Python's `str.lstrip()` removes. */
// eslint-disable-next-line no-control-regex -- Python's str.lstrip() strips \x1c-\x1f too
const ANSWER_PREFIX = /^[\s\x1c-\x1f\x85]*(?:User selections:|Tool approval:)/u;
// eslint-disable-next-line no-control-regex -- Python's str.lstrip() strips \x1c-\x1f too
const TAPPED_REPLY = /^[\s\x1c-\x1f\x85]*User selections:/u;

/**
 * Whether option ids sent with `query` may be a card reply's: the tapped `User selections:` reply, or text typed while
 * the card it follows is open (`open`, as `openCardReply` decides it). Text typed once the card expired, or after a
 * turn that showed none, is a request of its own: ids beside it answer nothing. Python's `answers_a_card` with the
 * run's `open_card_reply` decides the same way.
 */
export const idsMayAnswerACard = (
  query: string,
  open: boolean | undefined,
): boolean => TAPPED_REPLY.test(query) || open === true;

/**
 * Whether `query`, typed after `rows` (the turn it follows, as `rowsBefore` gives it), answers the card that turn
 * showed, as of `nowMs`. Undefined when there is nothing to decide: no text, a tapped reply or an approval's answer, or
 * no card in the turn. True while a card of the turn is open (its expiry missing, unreadable or still to come); false
 * once every card has expired, so the text is a request of its own. Decided once, when the message is stored, and kept
 * with it (`openCardReply`): a later read never compares it with its own clock. Python's `is_open_card_reply` decides
 * the same way.
 */
export const openCardReply = (
  rows: readonly CardMessage[],
  query: string,
  nowMs: number,
): boolean | undefined => {
  if (query.trim() === '' || ANSWER_PREFIX.test(query)) return undefined;
  // A part's preview is bounded and may not parse: a row that saved its cards whole is read by those.
  const results = rows.flatMap((row) => {
    const whole = (row.tools ?? [])
      .filter(isCardTool)
      .map((tool) => tool.toolResult);
    return whole.length > 0
      ? whole
      : (row.parts ?? [])
          .filter(shownCardPart)
          .map((part) => part.resultPreview);
  });
  if (results.length === 0) return undefined;
  return results.some((result) => {
    const expiresAt = expiryOf(result);
    const at = expiresAt === undefined ? Number.NaN : Date.parse(expiresAt);
    return Number.isNaN(at) || at > nowMs;
  });
};

/**
 * `openCardReply` for a message sent after a history (`previousConversations` turns, as a run reads them): the turn it
 * follows is the history's last.
 */
export const historyOpenCardReply = (
  turns: ReadonlyArray<Record<string, unknown>>,
  query: string,
  nowMs: number,
): boolean | undefined => {
  const last = historyMessages(turns.slice(-1))[0];
  return last?.messageType === 'bot_response'
    ? openCardReply([last], query, nowMs)
    : undefined;
};

/** A card reply as a reader who does not own the conversation sees it: no text and no option ids. */
export const hiddenCardReply = <M extends CardMessage>(message: M): M => {
  const { answers: _answers, ...rest } = message;
  const hidden = { ...rest, content: '' };
  return hidden as M;
};

/** The card's own choices, which no option of the card names (the web card's ids for them). */
const CARD_OWN_OPTION_IDS: readonly string[] = [
  '__something_else__',
  '__no_preference__',
];

/**
 * The questions the saved messages asked, by uuid, each with the option ids a reply may name: the questions of every
 * card and the saved blocks of answer choices (a block is one question with its options).
 */
const savedQuestions = (
  messages: readonly CardMessage[],
): Map<string, { ids: Set<string>; ofRecords: boolean }> => {
  const out = new Map<string, { ids: Set<string>; ofRecords: boolean }>();
  for (const message of messages) {
    for (const tool of message.tools ?? []) {
      if (!isCardTool(tool)) continue;
      for (const question of (cardPayload(tool.toolResult)?.questions ??
        []) as unknown[]) {
        if (!isObj(question) || typeof question.uuid !== 'string') continue;
        const ids = new Set<string>(CARD_OWN_OPTION_IDS);
        for (const option of Array.isArray(question.options)
          ? question.options
          : []) {
          if (isObj(option) && typeof option.id === 'string')
            ids.add(option.id);
        }
        out.set(question.uuid, { ids, ofRecords: isRecordQuestion(question) });
      }
    }
    const block = parseAnswerChoices(message.answerChoices);
    if (block !== undefined)
      out.set(block.id, {
        ids: new Set(block.options.map((o) => o.id)),
        ofRecords: isRecordQuestion(block),
      });
  }
  return out;
};

/**
 * `answers` when every one names a question a saved message asked and only that question's options (or the card's own
 * "something else" / "no preference"), and no question twice; otherwise undefined, so none of them is kept (the reply
 * stays its text). Python's `parse_card_answers` refuses a question named twice, so a set Node kept with one would be
 * stored with ids the run never reads. An
 * id the client made up is never stored or passed on, nor are words typed for a question of records (they may name
 * one).
 */
export const checkedCardAnswers = <
  A extends { questionUuid: string; optionIds: string[] },
>(
  messages: readonly CardMessage[],
  answers: readonly A[] | undefined,
): A[] | undefined => {
  if (answers === undefined || answers.length === 0) return undefined;
  const questions = savedQuestions(messages);
  const named = new Set<string>();
  for (const answer of answers) {
    const allowed = questions.get(answer.questionUuid);
    if (
      allowed === undefined ||
      named.has(answer.questionUuid) ||
      !answer.optionIds.every((id) => allowed.ids.has(id))
    )
      return undefined;
    named.add(answer.questionUuid);
  }
  return answers.map((answer) => {
    if (questions.get(answer.questionUuid)?.ofRecords !== true) return answer;
    const { text: _typed, ...rest } = answer as A & { text?: unknown };
    return rest as A;
  });
};

/**
 * `answers` checked against the cards a history (`previousConversations` turns, as a run reads them) showed: each
 * answer's question is one a card asked in an answer's question call, and its ids are that question's options. Else
 * undefined, and the reply is read from its text. A failed call showed no card.
 */
export const checkedHistoryCardAnswers = <
  A extends { questionUuid: string; optionIds: string[] },
>(
  turns: ReadonlyArray<Record<string, unknown>>,
  answers: readonly A[] | undefined,
): A[] | undefined =>
  checkedCardAnswers(
    historyMessages(turns).filter((m) => m.messageType === 'bot_response'),
    answers,
  );

/** History turns (`previousConversations`) as the messages they came from, with the cards their calls showed. */
const historyMessages = (
  turns: ReadonlyArray<Record<string, unknown>>,
): CardMessage[] =>
  turns.map((turn) => ({
    messageType: typeof turn['role'] === 'string' ? turn['role'] : undefined,
    tools: (Array.isArray(turn['tool_results'])
      ? (turn['tool_results'] as unknown[])
      : []
    ).flatMap((row) =>
      isObj(row) &&
      typeof row['tool_name'] === 'string' &&
      row['status'] !== 'error'
        ? [{ toolName: row['tool_name'], toolResult: row['result'] }]
        : [],
    ),
  }));

/**
 * `storedCardReply` for a reply sent after a history (`previousConversations` turns, as a run reads them). The history a
 * run reads holds no option of a record, so a reply whose `sent` ids did not check may have answered one: its
 * `User selections:` text is not kept either.
 */
export const storedHistoryCardReply = (
  turns: ReadonlyArray<Record<string, unknown>>,
  query: string,
  sent: readonly unknown[] | undefined,
  kept: readonly unknown[] | undefined,
): string => {
  const messages = historyMessages(turns);
  return replyText(
    query,
    replyAnswers(kept),
    messages,
    messages.length,
    failClosed(() => true),
    (sent?.length ?? 0) > 0 && kept === undefined,
  );
};
