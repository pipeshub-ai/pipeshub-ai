import { shownTitle } from '../../../../../libs/utils/quoted-selection';
import {
  SHARED_CHAT_ARCHIVED,
  SHARED_CHAT_UNARCHIVED,
  notifyAccess,
} from '../../../../notification/registry/access-events';
import type { AuthenticatedUserRequest } from '../../../../../libs/middlewares/types';
import { conversationExtensions } from '../conversation-extensions';
import { conversationContextOf } from '../http/conversation-context';
import { sharedUserIds, type SharedChat } from './shared-chat-notices';
import { getCurrentOrgId } from '../../../../../libs/context/orgContext';

/** Tells the people a chat is shared with that it was archived or restored for all of them. Never throws. */
export function tellSharedUsersOfArchive(
  req: AuthenticatedUserRequest,
  chat: SharedChat | null | undefined,
  action: 'archive' | 'unarchive',
): void {
  try {
    if (!chat) return;
    const userId = `${req.user?.userId}`;
    const { archives } = conversationExtensions();
    // A write of its own means the chat was (un)archived for this member only.
    const own = archives.decide(
      conversationContextOf(req),
      chat as unknown as Parameters<typeof archives.decide>[1],
      userId,
      action,
    ) as {
      patch?: unknown;
      update?: unknown;
    };
    if (own.patch || own.update) return;
    notifyAccess(
      action === 'archive' ? SHARED_CHAT_ARCHIVED : SHARED_CHAT_UNARCHIVED,
      getCurrentOrgId(),
      sharedUserIds(chat),
      userId,
      { subjectId: chat._id.toString(), name: shownTitle(chat.title) },
    );
  } catch {
    // The archive is already saved.
  }
}
