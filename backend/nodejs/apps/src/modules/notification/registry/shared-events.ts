import {
  NotificationEventRegistry,
  type NotificationEventDefinition,
} from './notification-event.registry';
import { notificationExtensions } from './extensions';
import { SECURITY_EVENTS } from './security-events';
import { ACCOUNT_EVENTS } from './account-events';

/** The built-in notification kinds. Add an entry here to add a trigger. */
export const SHARED_NOTIFICATION_EVENTS: readonly NotificationEventDefinition<any>[] =
  [...SECURITY_EVENTS, ...ACCOUNT_EVENTS];

/** The shared kinds plus the ones a host added with `useNotificationExtensions`. */
export function buildNotificationRegistry(
  events: readonly NotificationEventDefinition<any>[] = [
    ...SHARED_NOTIFICATION_EVENTS,
    ...notificationExtensions().events,
  ],
): NotificationEventRegistry {
  const registry = new NotificationEventRegistry();
  for (const event of events) registry.register(event);
  return registry;
}
