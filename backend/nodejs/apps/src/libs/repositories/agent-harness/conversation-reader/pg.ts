import { getConversationRepository } from '../../conversation';
import type { HarnessRun } from '../../../../modules/agent-harness/domain/execution';
import type { ConversationReader } from '../../../../modules/agent-harness/ports/conversation-reader';
import { orgUnit } from '../pg-documents/pg';
import { finishedTurn } from './turn';

/**
 * The conversation a durable run's final `RUN_FINISHED` carries, as the MongoDB reader builds it, through the
 * conversation repository (`finishedTurn`).
 */
export class PgHarnessConversationReader implements ConversationReader {
  finishedConversation(
    run: Pick<HarnessRun, 'orgId' | 'sessionId' | 'actorId' | 'agentKey'>,
  ): Promise<Record<string, unknown> | null> {
    return orgUnit(undefined, run.orgId, { write: false }, async () => {
      const repo = getConversationRepository();
      const conversation = await repo.findById(run.sessionId);
      if (conversation === null || conversation.isDeleted === true) return null;
      const newest = await repo.listMessages(run.sessionId, {
        orgId: run.orgId,
        order: 'desc',
        limit: 20,
        withCitations: true,
      });
      return finishedTurn(
        conversation,
        newest.map((row) => row.dto as unknown as Record<string, unknown>),
      );
    });
  }
}
