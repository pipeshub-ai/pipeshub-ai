import {
  idOf,
  rowAuthorOf,
} from '../../../../modules/enterprise_search/services/conversation/privacy/visibility';
import { comparedAnswers } from '../../../../modules/enterprise_search/utils/compared-answers';
import {
  withFailedTries,
  type StoredAnswer,
} from '../../../../modules/agent-harness/domain/started-actions';
import type { ConversationRef } from '../../../../modules/agent-harness/ports/conversation-writer';
import { getConversationRepository, type MessageDto } from '../../conversation';
import type { Tx } from '../../uow';

/**
 * The rows that stand as a turn's answer, which a regenerate may name: the
 * answer, or the error row a failed run left in its place. Try again on a
 * failed answer redoes it there, as today's loop does, and the new answer
 * replaces it.
 */
export const ANSWER_ROW_TYPES = ['bot_response', 'error'] as const;

/** Whether a row of this type stands as its turn's answer. */
export const isAnswerRow = (messageType: unknown): boolean =>
  (ANSWER_ROW_TYPES as readonly unknown[]).includes(messageType);

const namedOn = (row: MessageDto): string | undefined =>
  rowAuthorOf(row, idOf(row.senderId));

/**
 * `answer` with who asked for it: whom its row names, else (the row of a run that failed names nobody) whom its
 * question names. Neither names the chat's owner. Also with what failed tries to generate it again did,
 * and what other models answered to the same question.
 */
export const withAsker = async (
  ref: ConversationRef,
  answer: MessageDto,
  tx: Tx | undefined,
): Promise<StoredAnswer> => {
  let askedBy = namedOn(answer);
  if (askedBy === undefined) {
    const [question] = await getConversationRepository().listMessages(
      ref.sessionId,
      {
        orgId: ref.orgId,
        messageTypes: ['user_query'],
        maxSeq: answer.seq - 1,
        order: 'desc',
        limit: 1,
      },
      tx,
    );
    if (question !== undefined) askedBy = namedOn(question.dto);
  }
  // The reference does not say which kind of chat it is; an id is only ever of one.
  const repo = getConversationRepository();
  const chat =
    (await repo.findLive({ kind: 'chat' }, ref.sessionId, ref.orgId, tx)) ??
    (await repo.findLive({ kind: 'agent' }, ref.sessionId, ref.orgId, tx));
  const compared =
    chat === null ? [] : await comparedAnswers(chat, answer.seq, tx);
  return {
    ...withFailedTries(answer, chat?.conversationErrors),
    ...(askedBy !== undefined ? { askedBy } : {}),
    ...(compared.length > 0 ? { compared } : {}),
  };
};
