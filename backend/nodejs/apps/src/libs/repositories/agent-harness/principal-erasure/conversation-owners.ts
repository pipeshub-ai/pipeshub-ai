import { getConversationRepository } from '../../conversation';
import { inBoundOrgUnit } from '../pg-documents/ambient';
import type { ConversationOwners } from '../../../../modules/agent-harness/ports/principal-erasure';

/** A conversation's current owner, from the conversation store of either document backend. */
export const conversationOwners: ConversationOwners = {
  async ownerOf(orgId: string, sessionId: string): Promise<string | null> {
    const session = await inBoundOrgUnit(orgId, () =>
      getConversationRepository().findById(sessionId),
    );
    if (session === null || session.orgId !== orgId) return null;
    return session.isDeleted === true ? null : session.userId;
  },
};
