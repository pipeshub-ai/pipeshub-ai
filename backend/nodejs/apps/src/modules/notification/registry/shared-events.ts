import { CONFIG_EVENTS, SERVICE_ACCOUNT_EVENT } from './config-events';
import { GROUP_EVENTS } from './group-events';
import {
  NotificationEventRegistry,
  type NotificationEventDefinition,
} from './notification-event.registry';
import { notificationExtensions } from './extensions';
import { SECURITY_EVENTS } from './security-events';
import { PROJECT_EVENTS } from './project-events';
import { ACCOUNT_EVENTS } from './account-events';
import { ACCESS_EVENTS } from './access-events';
import { DASHBOARD_EVENTS } from './dashboard-events';
import { ORG_EVENTS } from './org-events';

/** The built-in notification kinds. Add an entry here to add a trigger. */
// eslint-disable-next-line @typescript-eslint/no-explicit-any -- each kind has its own data type
export const SHARED_NOTIFICATION_EVENTS: readonly NotificationEventDefinition<any>[] =
  [
    ...SECURITY_EVENTS,
    ...GROUP_EVENTS,
    ...CONFIG_EVENTS,
    SERVICE_ACCOUNT_EVENT,
    ...PROJECT_EVENTS,
    ...ACCOUNT_EVENTS,
    ...ACCESS_EVENTS,
    ...ORG_EVENTS,
    ...DASHBOARD_EVENTS,
  ];

/** The shared kinds plus the ones a host added with `useNotificationExtensions`. */
export function buildNotificationRegistry(
  // eslint-disable-next-line @typescript-eslint/no-explicit-any -- each kind has its own data type
  events: readonly NotificationEventDefinition<any>[] = [
    ...SHARED_NOTIFICATION_EVENTS,
    ...notificationExtensions().events,
  ],
): NotificationEventRegistry {
  const registry = new NotificationEventRegistry();
  for (const event of events) registry.register(event);
  return registry;
}
