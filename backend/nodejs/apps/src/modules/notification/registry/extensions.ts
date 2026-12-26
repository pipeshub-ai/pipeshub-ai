import type { ICacheService } from '../../../libs/services/cache/cacheService.interface';
import type { MailGate } from './notification-emitter';
import type { NotificationEventDefinition } from './notification-event.registry';

export interface NotificationExtensions {
  /** Kinds a host adds to the built-in ones. */
  // eslint-disable-next-line @typescript-eslint/no-explicit-any -- each kind has its own data type
  events: NotificationEventDefinition<any>[];
  /** Decides whether the email of a kind may go out; the default allows every one. */
  mailGate?: MailGate;
  /** Shared counter store, so two processes mailing the same change send one mail. */
  cache?: () => ICacheService | undefined;
}

const extensions: NotificationExtensions = { events: [] };

/** What a host adds before the first notification is emitted. Events accumulate; a gate or cache replaces. */
export function useNotificationExtensions(
  next: Partial<NotificationExtensions>,
): void {
  if (next.events) extensions.events.push(...next.events);
  if (next.mailGate) extensions.mailGate = next.mailGate;
  if (next.cache) extensions.cache = next.cache;
}

export const notificationExtensions = (): Readonly<NotificationExtensions> =>
  extensions;

/** For tests. */
export function resetNotificationExtensions(): void {
  extensions.events = [];
  extensions.mailGate = undefined;
  extensions.cache = undefined;
}
