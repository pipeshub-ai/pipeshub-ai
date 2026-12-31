import { shownTitle } from '../../../../../libs/utils/quoted-selection';
import { AsyncResource } from 'node:async_hooks';
import { getCurrentOrgId } from '../../../../../libs/context/orgContext';
import {
  SHARED_CHAT_ACCESS_REMOVED,
  SHARED_CHAT_DELETED,
  notifyAccess,
} from '../../../../notification/registry/access-events';

/** What these notices read of a chat. */
export interface SharedChat {
  _id: { toString(): string };
  userId?: { toString(): string } | null;
  title?: string;
  sharedWith?: unknown;
}

/** The users a chat is shared with by name; rows without a user (such as team rows) are left out. */
export const sharedUserIds = (chat: Pick<SharedChat, 'sharedWith'>): string[] =>
  (
    (chat.sharedWith ?? []) as Array<{
      userId?: { toString(): string } | null;
    } | null>
  ).flatMap((row) => (row?.userId ? [row.userId.toString()] : []));

/** `chat` is as it was before the unshare, so only people who really had access are told. */
export function tellRemovedFromChat(
  chat: SharedChat,
  identity: { orgId: string; userId: string },
  userIds: readonly string[],
): void {
  const lost = sharedUserIds(chat).filter((id) =>
    userIds.includes(id.toLowerCase()),
  );
  notifyAccess(
    SHARED_CHAT_ACCESS_REMOVED,
    identity.orgId,
    lost,
    identity.userId,
    {
      subjectId: chat._id.toString(),
      name: shownTitle(chat.title),
    },
  );
}

/** Called inside the delete, so the notice waits for the response: a delete that fails tells nobody. */
export function tellSharedUsersOnceDeleted(
  req: {
    res?: {
      statusCode: number;
      once?: (event: 'finish', listener: () => void) => unknown;
    };
    user?: Record<string, unknown>;
  },
  chat: SharedChat,
): void {
  const res = req.res;
  const shared = sharedUserIds(chat);
  if (shared.length === 0) return;
  const owner = chat.userId?.toString();
  res?.once?.(
    'finish',
    AsyncResource.bind(() => {
      if (res.statusCode >= 300) return;
      notifyAccess(
        SHARED_CHAT_DELETED,
        getCurrentOrgId(),
        owner ? [owner, ...shared] : shared,
        req.user?.userId,
        { subjectId: chat._id.toString(), name: shownTitle(chat.title) },
      );
    }),
  );
}
