import { InternalServerError } from '../../../libs/errors/http.errors';
import {
  getConversationRepository,
  type ChatSessionDto,
  type MessageDto,
} from '../../../libs/repositories/conversation';
import type { Tx } from '../../../libs/repositories/uow';
import {
  withFailedTries,
  type StoredAnswer,
} from '../../agent-harness/domain/started-actions';
import { CONVERSATION_STATUS } from '../constants/constants';
import { isAskUserQuestionAnswer, isToolApprovalAnswer } from './card-answers';
import { asksAnew, CARD_TURN_ROWS } from './question-card-turn';

const PAGE = 200;

/** Where the question a Compare branch answers stands in its chat. */
export const fromSeqOf = (branch: ChatSessionDto): number => {
  const meta = branch.metadata;
  const value =
    meta instanceof Map ? meta.get('compareFromSeq') : meta?.compareFromSeq;
  if (typeof value !== 'number') {
    throw new InternalServerError('Compare branch is missing its start point');
  }
  return value;
};

/** The answers a chat stores from its `skip`th row on, each with what failed tries to generate it again did. */
export async function* answersFrom(
  chat: ChatSessionDto,
  skip: number,
  tx?: Tx,
): AsyncGenerator<StoredAnswer> {
  for (;;) {
    const rows = await getConversationRepository().listMessages(
      chat._id,
      { orgId: chat.orgId, skip, limit: PAGE },
      tx,
    );
    for (const { dto } of rows) {
      if (dto.messageType === 'bot_response' || dto.messageType === 'error') {
        yield withFailedTries(dto, chat.conversationErrors);
      }
    }
    if (rows.length < PAGE) return;
    skip += PAGE;
  }
}

/** Same window reserveRun uses to tell a live run from a dead one. */
const ACTIVE_RUN_WINDOW_MS = 10 * 60 * 1000;
export const isLive = (b: ChatSessionDto): boolean =>
  b.status === CONVERSATION_STATUS.INPROGRESS &&
  (b.lastActivityAt ?? 0) > Date.now() - ACTIVE_RUN_WINDOW_MS;

/** Enough to tell one question from several; what answers a card is left out of them. */
const QUESTIONS_READ = 50;

/**
 * The questions that stand in the chat from the one `branch` compares on, up to `maxSeq`. Told by place and not by id: a
 * durable run that generates an answer again writes its question as a new row further down.
 */
const questionsSince = async (
  chat: ChatSessionDto,
  branch: ChatSessionDto,
  maxSeq?: number,
  tx?: Tx,
): Promise<MessageDto[]> => {
  const repo = getConversationRepository();
  const rows = await repo.listMessages(
    chat._id,
    {
      orgId: chat.orgId,
      messageTypes: ['user_query'],
      afterSeq: fromSeqOf(branch) - 1,
      ...(maxSeq !== undefined && { maxSeq }),
      limit: QUESTIONS_READ,
    },
    tx,
  );
  const questions: MessageDto[] = [];
  for (const { dto } of rows) {
    if (isToolApprovalAnswer(dto.content)) continue;
    if (isAskUserQuestionAnswer(dto.content)) {
      // Text alone does not make card answers: a reader can begin a question with the same words.
      const older = await repo.listMessages(
        chat._id,
        {
          orgId: chat.orgId,
          maxSeq: dto.seq - 1,
          order: 'desc',
          limit: CARD_TURN_ROWS,
        },
        tx,
      );
      const before = older.map((row) => row.dto);
      if (!asksAnew(dto, before)) continue;
    }
    questions.push(dto);
  }
  return questions;
};

/**
 * Whether `branch` compares the turn that the row at `seq` belongs to. Once the next question is asked it is of an
 * earlier turn, and has no say in the later ones.
 */
export const comparesTurnOf = async (
  chat: ChatSessionDto,
  branch: ChatSessionDto,
  seq: number,
  tx?: Tx,
): Promise<boolean> =>
  fromSeqOf(branch) <= seq &&
  (await questionsSince(chat, branch, seq, tx)).length <= 1;

/** The question `branch` compares, as it stands in the chat now. */
export const comparedQuestionOf = async (
  chat: ChatSessionDto,
  branch: ChatSessionDto,
): Promise<string | undefined> => {
  const asked = await questionsSince(chat, branch);
  return asked.length === 1 ? asked[0]?._id : branch.compareFromMessageId;
};

/**
 * What the other models of a comparison answered to the turn of the answer at `answerSeq`, or whether one is at it
 * still: generating that answer again would carry out what one of them did.
 */
export async function comparedAnswers(
  chat: ChatSessionDto,
  answerSeq: number,
  tx?: Tx,
): Promise<Pick<StoredAnswer, 'compared' | 'comparing'>> {
  const repo = getConversationRepository();
  const compared: StoredAnswer[] = [];
  let comparing = false;
  // Whoever started them: the chat may have another owner since.
  for (const branch of await repo.listBranches(
    chat.orgId,
    chat._id,
    undefined,
    tx,
  )) {
    if (!(await comparesTurnOf(chat, branch, answerSeq, tx))) continue;
    comparing ||= isLive(branch);
    // The branch begins with a copy of what came before the question.
    const copied = await repo.countMessages(chat._id, chat.orgId, {
      maxSeq: fromSeqOf(branch) - 1,
    });
    for await (const answer of answersFrom(branch, copied, tx))
      compared.push(answer);
  }
  return {
    ...(compared.length > 0 && { compared }),
    ...(comparing && { comparing }),
  };
}
