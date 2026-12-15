import {
  getConversationRepository,
  type ListScope,
} from '../../../libs/repositories/conversation';
import { isValidId } from '../../../libs/repositories/ids';
import { conversationExtensions } from '../../enterprise_search/services/conversation/conversation-extensions';

/** What the artifacts gallery shows about an artifact's conversation. */
export interface ConversationSummary {
  title: string;
  /** Set for an agent chat, so the gallery can open it under its agent. */
  agentKey?: string;
  /** Set for a chat in a project the caller can view, so it opens inside that project. */
  projectId?: string;
  /** Set when the chat is archived; it then opens from the archived chats page. */
  conversationArchived?: true;
}

/** The caller's conversation list scope, as the conversation guards resolved it. */
export interface ConversationTitleScope {
  orgId: string;
  listScope: ListScope;
  userId: string;
  accessibleProjectIds: readonly string[];
}

/**
 * Display-only conversation titles for the artifacts gallery. The join never
 * grants access: a title is returned only for a conversation the caller's list
 * scope (the conversation guards') reaches.
 *
 * An archived chat is listed only where the archive can open it: for its
 * owner, and for people an assistant chat is shared with.
 */
export class ConversationTitleService {
  static async batchTitles(
    conversationIds: string[],
    scope: ConversationTitleScope,
  ): Promise<Map<string, ConversationSummary>> {
    const ids = [...new Set(conversationIds.filter(Boolean))].filter((id) =>
      isValidId(id),
    );
    if (!ids.length) {
      return new Map();
    }

    const sessions = await getConversationRepository().listVisibleSummaries(
      scope.orgId,
      scope.userId,
      ids,
      [...scope.accessibleProjectIds],
      scope.listScope,
    );

    const accessibleProjects = new Set(scope.accessibleProjectIds.map(String));
    return new Map(
      sessions.map((session) => [
        session._id,
        {
          title:
            conversationExtensions().views.displayTitle(
              session.title,
              session,
              scope.userId,
            ) ?? 'Untitled',
          ...(session.sessionType === 'agent' && session.agentKey
            ? { agentKey: session.agentKey }
            : {}),
          ...(session.projectId && accessibleProjects.has(session.projectId)
            ? { projectId: session.projectId }
            : {}),
          ...(session.isArchived
            ? { conversationArchived: true as const }
            : {}),
        },
      ]),
    );
  }
}
