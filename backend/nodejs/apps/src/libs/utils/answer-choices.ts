/**
 * Answer choices: a block of follow-up choices under a finished answer, supplied by the deployment's extension
 * (`{ id, label, options: [{ id, recordId? }] }`). The OSS default offers none.
 *
 * Stored as ids only: `label` is the text the extension supplied (`RECORD_CHOICES_LABEL` when an option names a record,
 * since that text could quote a record's title) and an option names a record by id, never by title,
 * so what a reader sees of an option is decided when the message is read, for that reader (`withReadableAnswerChoices`):
 * an option whose record the reader cannot read is dropped, the block with it when none is left, and a reader who does
 * not own the conversation gets no block and no field. The block is never part of the history sent to the model.
 *
 * Picking an option sends a normal follow-up carrying `answers: [{ questionUuid: <block id>, optionIds: [<option id>] }]`.
 * `resolveAnswerChoice` checks the ids against the block saved on a message of this conversation and resolves the
 * original question from the history, never from the client's text.
 */

type Obj = Record<string, unknown>;

const isObj = (v: unknown): v is Obj =>
  typeof v === 'object' && v !== null && !Array.isArray(v);

export const ANSWER_CHOICES_MAX_OPTIONS = 8;
const MAX_ID_CHARS = 128;
const MAX_BLOCK_ID_CHARS = 64;
const MAX_LABEL_CHARS = 200;
/** The label of a block whose options name a record, whatever the extension wrote (the Python side holds the same). */
export const RECORD_CHOICES_LABEL = 'Choose one to go on';

export interface AnswerChoiceOption {
  id: string;
  recordId?: string;
}

export interface AnswerChoices {
  id: string;
  label: string;
  options: AnswerChoiceOption[];
}

export interface AnswerChoicesMessage {
  _id?: unknown;
  messageType?: string;
  content?: string;
  answers?: unknown;
  answerChoices?: unknown;
}

const isId = (v: unknown, max: number): v is string =>
  typeof v === 'string' && v.length > 0 && v.length <= max;

/**
 * A block as the extension sent it, kept as ids and the label only; undefined when any field does not hold up (no
 * partial block).
 */
export const parseAnswerChoices = (raw: unknown): AnswerChoices | undefined => {
  if (!isObj(raw)) return undefined;
  const { id, label, options } = raw;
  if (!isId(id, MAX_BLOCK_ID_CHARS) || !isId(label, MAX_LABEL_CHARS))
    return undefined;
  if (
    !Array.isArray(options) ||
    options.length === 0 ||
    options.length > ANSWER_CHOICES_MAX_OPTIONS
  )
    return undefined;
  const kept: AnswerChoiceOption[] = [];
  for (const option of options) {
    if (!isObj(option) || !isId(option.id, MAX_ID_CHARS)) return undefined;
    if (option.recordId !== undefined && !isId(option.recordId, MAX_ID_CHARS))
      return undefined;
    kept.push({
      id: option.id,
      ...(option.recordId !== undefined ? { recordId: option.recordId } : {}),
    });
  }
  if (new Set(kept.map((o) => o.id)).size !== kept.length) return undefined;
  const ofRecords = kept.some((o) => o.recordId !== undefined);
  return { id, label: ofRecords ? RECORD_CHOICES_LABEL : label, options: kept };
};

/** The `answerChoices` field of an AI response, to spread into the bot message; nothing when absent or invalid. */
export const answerChoicesOf = (
  data: Record<string, unknown> | undefined,
): { answerChoices?: AnswerChoices } => {
  const block = parseAnswerChoices(data?.answerChoices);
  return block === undefined ? {} : { answerChoices: block };
};

/** Every record a message's block names through its options. */
export const answerChoiceRecordIds = (
  message: AnswerChoicesMessage,
): string[] =>
  (parseAnswerChoices(message.answerChoices)?.options ?? []).flatMap((o) =>
    o.recordId === undefined ? [] : [o.recordId],
  );

/**
 * The message with every option the reader cannot read (`readable(recordId)` false, including a check that could not
 * answer) removed from its block, and the block removed when none is left. A stored block that does not parse is
 * removed too. A message with no block is returned as it is.
 */
export const withReadableAnswerChoices = <M extends AnswerChoicesMessage>(
  message: M,
  readable: (recordId: string) => boolean,
): M => {
  if (message.answerChoices === undefined) return message;
  const block = parseAnswerChoices(message.answerChoices);
  const options = (block?.options ?? []).filter(
    (o) => o.recordId === undefined || readable(o.recordId),
  );
  const { answerChoices: _stored, ...rest } = message;
  if (block === undefined || options.length === 0) return rest as M;
  const trimmed = { ...rest, answerChoices: { ...block, options } };
  return trimmed as M;
};

/** A message as a reader who does not own the conversation sees it: no block and no field. */
export const withoutAnswerChoices = <M extends AnswerChoicesMessage>(
  message: M,
): M => {
  if (!('answerChoices' in message)) return message;
  const { answerChoices: _stored, ...rest } = message;
  return rest as M;
};

export interface ChosenAnswerChoice {
  blockId: string;
  options: AnswerChoiceOption[];
  /** The question the block's answer was for, from the saved history. */
  question: string;
}

export type AnswerChoiceResolution =
  /** `answers` names no block of this conversation: not a pick (a card reply, or a reply that names nothing saved). */
  | { kind: 'none' }
  /** `answers` names a block but does not check against it: the structured answers are ignored. */
  | { kind: 'refused' }
  /** The block was already picked from: it runs once. */
  | { kind: 'already_chosen' }
  | { kind: 'chosen'; choice: ChosenAnswerChoice };

const blockIdsOf = (answers: unknown): string[] =>
  Array.isArray(answers)
    ? answers.flatMap((a) =>
        isObj(a) && typeof a.questionUuid === 'string' ? [a.questionUuid] : [],
      )
    : [];

/**
 * Whether the request's `answers` pick from an answer-choices block saved on `messages` (the conversation's stored
 * messages, oldest first). The ids are the client's; they count only when the answers name exactly one block, every
 * option id is one of that block's options and exactly one is picked. A block already picked from by an earlier
 * reply of the conversation is not run again. The question is the user message just before the answer that carries
 * the block.
 */
export const resolveAnswerChoice = (
  messages: readonly AnswerChoicesMessage[],
  answers: unknown,
): AnswerChoiceResolution => {
  const named = blockIdsOf(answers);
  if (named.length === 0) return { kind: 'none' };
  const blockAt = messages.findIndex(
    (m) =>
      m.messageType === 'bot_response' &&
      parseAnswerChoices(m.answerChoices)?.id === named[0],
  );
  if (blockAt < 0) return { kind: 'none' };
  const block = parseAnswerChoices(messages[blockAt]?.answerChoices);
  if (block === undefined || named.length !== 1 || !Array.isArray(answers))
    return { kind: 'refused' };
  const picked = (answers[0] as Obj).optionIds;
  if (!Array.isArray(picked) || picked.length !== 1) return { kind: 'refused' };
  const options = block.options.filter((o) => picked.includes(o.id));
  if (options.length !== 1) return { kind: 'refused' };
  const earlier = messages
    .slice(blockAt + 1)
    .some(
      (m) =>
        m.messageType === 'user_query' &&
        blockIdsOf(m.answers).includes(block.id),
    );
  if (earlier) return { kind: 'already_chosen' };
  const asked = messages
    .slice(0, blockAt)
    .reverse()
    .find(
      (m) =>
        m.messageType === 'user_query' &&
        !(m.content ?? '').trimStart().startsWith('User selections:') &&
        blockIdsOf(m.answers).length === 0,
    );
  if (typeof asked?.content !== 'string' || asked.content === '')
    return { kind: 'refused' };
  return {
    kind: 'chosen',
    choice: { blockId: block.id, options, question: asked.content },
  };
};
