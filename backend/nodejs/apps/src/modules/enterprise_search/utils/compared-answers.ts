import { InternalServerError } from '../../../libs/errors/http.errors';
import {
  getConversationRepository,
  type ChatSessionDto,
} from '../../../libs/repositories/conversation';
import type { Tx } from '../../../libs/repositories/uow';
import {
  withFailedTries,
  type StoredAnswer,
} from '../../agent-harness/domain/started-actions';
import { idOf } from '../services/conversation/privacy/visibility';
import { answersACard } from './card-answers';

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

/**
 * What the other models of a comparison answered to the turn that the answer at `answerSeq` belongs to: generating
 * that answer again would carry out what one of them did. A branch of an earlier turn has no say.
 */
export async function comparedAnswers(
  chat: ChatSessionDto,
  answerSeq: number,
  tx?: Tx,
): Promise<StoredAnswer[]> {
  const repo = getConversationRepository();
  const owner = idOf(chat.userId);
  if (owner === undefined) return [];
  const answers: StoredAnswer[] = [];
  for (const branch of await repo.listBranches(
    chat.orgId,
    chat._id,
    owner,
    tx,
  )) {
    const from = fromSeqOf(branch);
    if (from >= answerSeq) continue;
    const askedSince = await repo.listMessages(
      chat._id,
      {
        orgId: chat.orgId,
        messageTypes: ['user_query'],
        afterSeq: from,
        maxSeq: answerSeq - 1,
      },
      tx,
    );
    if (askedSince.some(({ dto }) => !answersACard(dto.content))) continue;
    // The branch begins with a copy of what came before the question.
    const copied = await repo.countMessages(chat._id, chat.orgId, {
      maxSeq: from - 1,
    });
    for await (const answer of answersFrom(branch, copied, tx))
      answers.push(answer);
  }
  return answers;
}
