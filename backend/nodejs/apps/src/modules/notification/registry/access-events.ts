import type { NotificationEventDefinition } from './notification-event.registry';
import { minuteBucket } from './audiences';
import { notify } from './notifier';

export const TEAM_MEMBER_ADDED = 'team.memberAdded';
export const TEAM_MEMBER_REMOVED = 'team.memberRemoved';
export const TEAM_ROLE_CHANGED = 'team.roleChanged';
export const TEAM_DELETED = 'team.deleted';

export interface AccessEventData {
  /** The team the access is to. */
  subjectId: string;
  /** Empty where the request does not carry the name. */
  name?: string;
  bucket: number;
}

const key = (type: string) => (d: AccessEventData) =>
  `${type}:${d.subjectId}:${d.bucket}`;
const named = (d: AccessEventData, kind: string): string =>
  d.name ? `the ${kind} "${d.name}"` : `a ${kind}`;

const event = (
  type: string,
  title: string,
  message: (d: AccessEventData) => string,
  mail = false,
): NotificationEventDefinition<AccessEventData> => ({
  type,
  severity: 'info',
  title: () => title,
  message,
  dedupeKey: key(type),
  ...(mail ? { mail: { template: type } } : {}),
});

export const ACCESS_EVENTS: readonly NotificationEventDefinition<AccessEventData>[] =
  [
    event(
      TEAM_MEMBER_ADDED,
      'You were added to a team',
      (d) => `You were added to ${named(d, 'team')}.`,
    ),
    event(
      TEAM_MEMBER_REMOVED,
      'You were removed from a team',
      (d) => `You were removed from ${named(d, 'team')}.`,
    ),
    event(
      TEAM_ROLE_CHANGED,
      'Your team role changed',
      (d) => `Your role in ${named(d, 'team')} changed.`,
    ),
    event(
      TEAM_DELETED,
      'A team was deleted',
      (d) =>
        `${d.name ? `The team "${d.name}"` : 'A team'} you were in was deleted.`,
    ),
  ];

/**
 * Tells these users about a change in what they can reach, except the person who made it. Ids come from request
 * bodies, so anything that is not a string is dropped. Never throws.
 */
export function notifyAccess(
  type: string,
  orgId: unknown,
  userIds: unknown,
  actorId: unknown,
  data: Omit<AccessEventData, 'bucket'>,
): void {
  if (!orgId || !Array.isArray(userIds)) return;
  const recipients = [...new Set(userIds)].filter(
    (id): id is string =>
      typeof id === 'string' && id !== '' && id !== String(actorId),
  );
  if (recipients.length === 0) return;
  void notify(type, {
    orgId: orgId as string,
    recipientUserIds: recipients,
    data: { ...data, bucket: minuteBucket() },
  });
}
