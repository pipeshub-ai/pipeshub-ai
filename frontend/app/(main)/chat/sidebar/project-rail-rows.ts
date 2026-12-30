import type { ProjectConversationRow } from '@/chat/project-api';
import type { Conversation } from '@/chat/types';
import { chatExtension } from '@/config';

/**
 * A row of `GET /projects/:id/conversations` as the rail's lists hold it. The route returns raw rows with no computed
 * `isOwner`: it is derived from the caller's id, the same signal `userId`/`initiator` carry elsewhere. `projectId` is
 * stamped back onto the row (the route omits it, since every row is already in this project), so `ChatSectionElement`'s
 * menu offers "Remove from project"; an agent chat gets its agent instead.
 */
export function projectRowToConversation(
  row: ProjectConversationRow,
  currentUserId: string | null,
  projectId: string,
): Conversation {
  return {
    id: row._id,
    title: chatExtension.formatConversationTitle(row.title) || '',
    createdAt: row.createdAt,
    updatedAt: row.updatedAt,
    isShared: row.isShared,
    sharedWith: [],
    lastActivityAt: row.lastActivityAt,
    status: row.status,
    isOwner: row.userId === currentUserId || row.initiator === currentUserId,
    projectId: row.sessionType === 'agent' ? undefined : projectId,
    agentKey: row.sessionType === 'agent' ? row.agentKey : undefined,
    projectVisibility: row.projectVisibility,
    ...chatExtension.conversationFields(row, { ownerFromAccess: true }),
  };
}
