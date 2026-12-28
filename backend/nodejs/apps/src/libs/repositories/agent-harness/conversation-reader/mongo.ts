import { HarnessRun } from '../../../../modules/agent-harness/domain/execution';
import { ConversationReader } from '../../../../modules/agent-harness/ports/conversation-reader';
import { ChatSession } from '../../../../modules/enterprise_search/schema/chat.session.schema';
import { getMessages } from '../../../../modules/enterprise_search/utils/utils';
import { withoutHandOvers } from '../../conversation/chat-files';
import { finishedTurn } from './turn';

/** The conversation a durable run's final `RUN_FINISHED` carries (`finishedTurn`). */
export class HarnessConversationReader implements ConversationReader {
  async finishedConversation(
    run: Pick<HarnessRun, 'orgId' | 'sessionId' | 'actorId' | 'agentKey'>,
  ): Promise<Record<string, unknown> | null> {
    const conversation = await ChatSession.findOne({
      _id: run.sessionId,
      orgId: run.orgId,
      isDeleted: false,
    });
    if (!conversation) return null;
    const newest = (await getMessages(run.sessionId, {
      orgId: run.orgId,
      sort: -1,
      limit: 20,
      populateCitations: true,
    })) as Array<{ toObject?: () => unknown }>;
    return finishedTurn(
      withoutHandOvers(conversation.toObject()),
      newest.map(
        (m) =>
          (m.toObject !== undefined ? m.toObject() : m) as Record<
            string,
            unknown
          >,
      ),
    );
  }
}
