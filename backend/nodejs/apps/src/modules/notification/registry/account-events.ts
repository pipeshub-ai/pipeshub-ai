import type { NotificationEventDefinition } from './notification-event.registry';
import { minuteBucket } from './audiences';
import { notify } from './notifier';

export const USER_ROLE_CHANGED = 'user.roleChanged';
export const USER_ROLE_CHANGED_ADMINS = 'user.roleChangedAdmins';

export interface AccountEventData {
  /** The record the notice is about: a user, a token or an app. */
  subjectId: string;
  bucket: number;
  role?: string;
  previousRole?: string;
  name?: string;
}

// The roles are part of the key: a change undone within the same minute is a second notice, not a repeat.
const key = (type: string) => (d: AccountEventData) =>
  [type, d.subjectId, d.bucket, d.previousRole, d.role]
    .filter((part) => part !== undefined)
    .join(':');

const event = (
  type: string,
  title: string,
  message: (d: AccountEventData) => string,
  mail: boolean,
): NotificationEventDefinition<AccountEventData> => ({
  type,
  severity: 'warning',
  title: () => title,
  message,
  dedupeKey: key(type),
  ...(mail ? { mail: { template: type } } : {}),
});

export const ACCOUNT_EVENTS: readonly NotificationEventDefinition<AccountEventData>[] =
  [
    event(
      USER_ROLE_CHANGED,
      'Your role changed',
      (d) =>
        `Your role in this workspace changed from ${d.previousRole} to ${d.role}.`,
      true,
    ),
    event(
      USER_ROLE_CHANGED_ADMINS,
      'A user role changed',
      (d) => `A user's role changed from ${d.previousRole} to ${d.role}.`,
      false,
    ),
  ];

/** Tells one person about a change to something of theirs. Never throws. */
export function notifyOwner(
  type: string,
  orgId: string,
  userId: string,
  data: Omit<AccountEventData, 'bucket'>,
): void {
  void notify(type, {
    orgId,
    recipientUserIds: [userId],
    data: { ...data, bucket: minuteBucket() },
  });
}
