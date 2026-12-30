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
  // Claims whose release failed on the cache: taken again before the key is counted, or the retry would find them.
  const unreleased = new Set<string>();

  /** Which claim this send took: the shared one, only this process's, or none (already sent). */
  const claim = async (key: string): Promise<'shared' | 'local' | null> => {
    // This process's own claims are kept too, so the cache going or coming back between two sends cannot mail twice.
    if (local.get(key)) return null;
    local.set(key, true);
    const shared = cache();
    if (shared) {
      try {
        if (unreleased.has(key)) {
          await shared.delete(key);
          unreleased.delete(key);
        }
        if ((await shared.increment(key, { ttl: SENT_TTL_MS / 1000 })) <= 1)
          return 'shared';
        // Another process holds the claim and may still fail to send: a record here would turn its release into a lost mail.
        local.delete(key);
        return null;
      } catch {
        // Only this process's claim counts.
      }
    }
    return 'local';
  };

  const release = async (
    key: string,
    held: 'shared' | 'local',
  ): Promise<void> => {
    local.delete(key);
    // Without the shared claim, what the cache holds under this key is another process's.
    if (held === 'local') return;
    try {
      await cache()?.delete(key);
    } catch {
      unreleased.add(key);
    }
  };

  return async (message) => {
    const userIds = await resolve(
      message.orgId,
      message.recipientUserIds,
      message.recipientRoles,
    );
    let delivered = true;
    for (const userId of userIds) {
      const key = message.dedupeKey
        ? `email:v1:mail-only:${userId}:${message.dedupeKey}`
        : undefined;
      const held = key ? await claim(key) : 'local';
      if (!held) {
        continue;
      }
      const sent = await deps.dispatcher.dispatch({
        orgId: message.orgId,
        assignedTo: userId,
        dedupeKey: message.dedupeKey,
        redirectLink: message.redirectLink,
        emailIntent: message.emailIntent,
        notification: { id: '', type: message.type },
      } as unknown as EmailDispatchInput);
      if (sent === false) {
        delivered = false;
        if (key) await release(key, held);
      }
    }
    return delivered;
  };
}
