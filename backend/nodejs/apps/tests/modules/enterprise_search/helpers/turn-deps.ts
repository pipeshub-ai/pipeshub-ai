import { ConversationTurnDeps } from '../../../../src/modules/enterprise_search/services/conversation/turn/turn-deps'
import { RepositoryConversationHistory } from '../../../../src/modules/enterprise_search/services/conversation/persistence/message-history'

/** An agent authority that lets every caller run every agent; the access tests pass their own. */
export const allowEveryAgent = { authorizeRun: async () => ({}) as never }

/** The handlers' shared dependencies over the in-memory store. */
export function turnDeps(over: Partial<ConversationTurnDeps> = {}): ConversationTurnDeps {
  return {
    feed: new RepositoryConversationHistory(),
    users: { displayNames: async () => new Map(), findByIds: async () => [], searchOrgMembers: async () => [] },
    agentAccess: allowEveryAgent,
    ...over,
  }
}
