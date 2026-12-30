import type { MessageDto } from '../../../libs/repositories/conversation';
import type { IMessage } from '../types/conversation.interfaces';
import { isAskUserQuestionAnswer, isToolApprovalAnswer } from './card-answers';
import { hasAskUserQuestionTool } from './utils';

/** Rows of a turn read back from its answer, or on from its question, to find the cards around it. */
export const CARD_TURN_ROWS = 50;

/** The question a turn was first asked, and what the turn saved after it, when it went through a question card. */
export interface CardTurnQuestion<Id = string> {
  question: IMessage & { _id: Id };
  /** Rows between that question and the turn's last answer: the card, its answers, earlier replies. */
  intermediateIds: Id[];
  /** Those of them that are `tool_call` rows. */
  toolRowIds: Id[];
  /** Whether the turn's answers each follow a stored question card. Text alone does not make a card turn. */
  hasCard: boolean;
}

/** Whether a row holds the questions of a card: stamped on a reply, or saved as a `tool_call` row. */
const rowHoldsQuestionCard = (row: IMessage): boolean =>
  hasAskUserQuestionTool(row) ||
  (row.parts ?? []).some(
    (part) =>
      part.type === 'tool_call' &&
      Boolean(part.toolName?.includes('ask_user_question')),
  );

/**
 * A card turn is saved as several rows: the question, a reply holding the card, the card's answers
 * (a `user_query` of their own) and the reply to them. The chat shows them as one question, so an
 * edit must reach the first row, not the answers.
 *
 * @param older the rows before the turn's last answer, newest first
 * @returns null when no question of the turn is found, or the turn answered an approval card
 */
export function findQuestionBehindCard<Id = string>(
  older: Array<IMessage & { _id: Id }>,
): CardTurnQuestion<Id> | null {
  const intermediateIds: Id[] = [];
  const toolRowIds: Id[] = [];
  let hasCard = false;
  for (const [i, row] of older.entries()) {
    if (row.messageType === 'user_query') {
      if (
        isAskUserQuestionAnswer(row.content) &&
        (answersCardBefore(older, i) || repeatsCardAnswers(older, i))
      ) {
        intermediateIds.push(row._id);
        hasCard = true;
        continue;
      }
      if (isToolApprovalAnswer(row.content)) return null;
      return { question: row, intermediateIds, toolRowIds, hasCard };
    }
    intermediateIds.push(row._id);
    if (row.messageType === 'tool_call') toolRowIds.push(row._id);
  }
  return null;
}

/**
 * Whether the row of answers at `older[i]` answers a card: the reply just before it holds one, or the
 * `tool_call` rows beside that reply do. A card an earlier turn asked does not make a question the
 * reader typed with the same first words into answers.
 */
function answersCardBefore(
  older: Array<IMessage & { _id: unknown }>,
  i: number,
): boolean {
  for (const row of older.slice(i + 1)) {
    if (rowHoldsQuestionCard(row)) return true;
    if (row.messageType !== 'tool_call') return false;
  }
  return false;
}

/**
 * The questions a row of card answers quotes, when the whole row is written the way the app
 * writes them (`User selections:` then `1. "question" → answer`, one line per question); empty
 * when any line is something else, so text typed around answers is never read as answers.
 */
function quotedCardQuestions(content: string | undefined | null): Set<string> {
  const questions = new Set<string>();
  const body = (content ?? '').trimStart().replace(/^User selections:\s*/, '');
  const lines = body.split('\n').filter((line) => line.trim() !== '');
  for (const [index, line] of lines.entries()) {
    const match = /^(\d+)\.\s+"(.+?)"\s+→/.exec(line.trim());
    const question = match?.[2]?.trim();
    if (!question || Number(match?.[1]) !== index + 1) return new Set<string>();
    questions.add(question);
  }
  return questions;
}

/**
 * Whether the row of answers at `older[i]` answers again a card the same turn already answered:
 * a card can be sent twice, and the second send follows a reply with no card next to it. No row
 * records which send made it, so the text decides: written as the app writes answers, and every
 * question it quotes answered earlier in the turn by answers that do follow a card. A question
 * the reader typed with the same first words, or that asks anything else, stays its own.
 */
function repeatsCardAnswers(
  older: Array<IMessage & { _id: unknown }>,
  i: number,
): boolean {
  const quoted = quotedCardQuestions(older[i]?.content);
  if (quoted.size === 0) return false;
  const answeredInTurn = new Set<string>();
  for (let j = i + 1; j < older.length; j += 1) {
    const row = older[j];
    if (row?.messageType !== 'user_query') continue;
    if (!isAskUserQuestionAnswer(row.content) || !answersCardBefore(older, j))
      break;
    for (const question of quotedCardQuestions(row.content)) {
      answeredInTurn.add(question);
    }
  }
  return [...quoted].every((question) => answeredInTurn.has(question));
}

/**
 * Whether the question `row` starts a turn of its own, though it begins with the words the app answers a question card
 * with: the rows before it (`older`, newest first) hold no card it answers. What the app itself writes stays an answer,
 * also where its card is not read: taken for a new question, the comparison of its turn would no longer count.
 */
export const asksAnew = (
  row: MessageDto & { answersCard?: string },
  older: MessageDto[],
): boolean => {
  if (row.answersCard != null || quotedCardQuestions(row.content).size > 0)
    return false;
  const turn = [row, ...older] as unknown as Array<IMessage & { _id: string }>;
  return findQuestionBehindCard(turn)?.question._id === row._id;
};
