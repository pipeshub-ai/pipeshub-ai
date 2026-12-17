import type { ICacheService } from '../../../libs/services/cache/cacheService.interface';
import { TtlCache } from '../../../libs/utils/ttl-cache';
import type { MailOnlySender } from './notification-emitter';
import type {
  EmailDispatchInput,
  INotificationEmailDispatcher,
} from '../service/notification-email.port';
import { resolveNotificationRecipientUserIds } from '../utils/notification-recipient.resolver';

const SENT_TTL_MS = 24 * 60 * 60 * 1000;

export interface MailOnlySenderDeps {
  /** Mails one recipient. The notification consumer is not involved, so nothing else keeps a repeat from going twice. */
  dispatcher: INotificationEmailDispatcher;
  cache?: () => ICacheService | undefined;
  resolveRecipients?: typeof resolveNotificationRecipientUserIds;
}

/**
 * Sends the email of an event that has no inbox notification. Each recipient is mailed once per dedupe key within a
 * day, counted on the shared cache so two processes handling the same change send one mail; without it a counter in
 * this process does the same for this process.
 */
export function createMailOnlySender(deps: MailOnlySenderDeps): MailOnlySender {
  const cache = deps.cache ?? (() => undefined);
  const resolve = deps.resolveRecipients ?? resolveNotificationRecipientUserIds;
  const local = new TtlCache<true>(SENT_TTL_MS, 10_000);

  const firstTime = async (
    userId: string,
    dedupeKey: string,
  ): Promise<boolean> => {
    const key = `email:v1:mail-only:${userId}:${dedupeKey}`;
    const shared = cache();
    if (shared) {
      try {
        return (await shared.increment(key, { ttl: SENT_TTL_MS / 1000 })) <= 1;
      } catch {
        // Fall through to the counter of this process.
      }
    }
    if (local.get(key)) return false;
    local.set(key, true);
    return true;
  };

  return async (message) => {
    const userIds = await resolve(
      message.orgId,
      message.recipientUserIds,
      message.recipientRoles,
    );
    for (const userId of userIds) {
      if (message.dedupeKey && !(await firstTime(userId, message.dedupeKey))) {
        continue;
      }
      await deps.dispatcher.dispatch({
        orgId: message.orgId,
        assignedTo: userId,
        dedupeKey: message.dedupeKey,
        redirectLink: message.redirectLink,
        emailIntent: message.emailIntent,
        notification: { id: '', type: message.type },
      } as unknown as EmailDispatchInput);
    }
  };
}
