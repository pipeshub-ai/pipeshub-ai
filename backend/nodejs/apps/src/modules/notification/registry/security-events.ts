import type { NotificationEventDefinition } from './notification-event.registry';
import { membershipsOf } from '../utils/memberships';
import { notify } from './notifier';

export const AUTH_PASSWORD_CHANGED = 'auth.passwordChanged';
export const AUTH_PASSWORD_RESET = 'auth.passwordReset';
export const AUTH_PASSWORD_SET = 'auth.passwordSet';
export const AUTH_ACCOUNT_UNLOCKED = 'auth.accountUnlocked';
export const USER_REMOVED = 'user.removed';

export interface SecurityEventData {
  userId: string;
  /** Minute of the change, so a repeated request is one mail. */
  bucket: number;
}

/**
 * Security mails: the person is told by email only, because an inbox row they may never open is no warning.
 * `NOTIFICATION_EVENTS_DISABLED` switches one off.
 */
export const SECURITY_EVENTS: readonly NotificationEventDefinition<SecurityEventData>[] =
  [
    {
      type: AUTH_PASSWORD_CHANGED,
      severity: 'warning',
      title: () => 'Your password was changed',
      message: () =>
        'The password of your account was just changed. If this was not you, reset your password and contact your admin.',
      dedupeKey: (d) => `${AUTH_PASSWORD_CHANGED}:${d.userId}:${d.bucket}`,
      mail: { template: AUTH_PASSWORD_CHANGED },
      inbox: false,
    },
    {
      type: AUTH_PASSWORD_RESET,
      severity: 'warning',
      title: () => 'Your password was reset',
      message: () =>
        'The password of your account was just reset with an emailed link. If this was not you, contact your admin at once.',
      dedupeKey: (d) => `${AUTH_PASSWORD_RESET}:${d.userId}:${d.bucket}`,
      mail: { template: AUTH_PASSWORD_RESET },
      inbox: false,
    },
    {
      type: AUTH_PASSWORD_SET,
      severity: 'info',
      title: () => 'Your password was set',
      message: () =>
        'A password was just set for your account with an emailed link. If this was not you, contact your admin at once.',
      dedupeKey: (d) => `${AUTH_PASSWORD_SET}:${d.userId}:${d.bucket}`,
      mail: { template: AUTH_PASSWORD_SET },
      inbox: false,
    },
    {
      type: AUTH_ACCOUNT_UNLOCKED,
      severity: 'info',
      title: () => 'Your account was unlocked',
      message: () => 'An admin unlocked your account. You can sign in again.',
      dedupeKey: (d) => `${AUTH_ACCOUNT_UNLOCKED}:${d.userId}:${d.bucket}`,
      mail: { template: AUTH_ACCOUNT_UNLOCKED },
      inbox: false,
    },
    {
      type: USER_REMOVED,
      severity: 'warning',
      title: () => 'Your access was removed',
      message: () =>
        'An admin removed your account from the workspace, so you can no longer sign in to it.',
      dedupeKey: (d) => `${USER_REMOVED}:${d.userId}:${d.bucket}`,
      mail: { template: USER_REMOVED },
      inbox: false,
    },
  ];

/**
 * Tells the person at this address, in every org they belong to. Never throws and never waits for the caller.
 * `account` is the one the change was made on: it is told even if its address has changed since.
 */
export function notifyEachMembership(
  email: string,
  type: string,
  account?: { orgId: string; userId: string },
): void {
  // One per saved change: two changes in a minute are two security mails.
  const bucket = String(Date.now());
  const tell = ({ orgId, userId }: { orgId: string; userId: string }): void => {
    void notify(type, {
      orgId,
      recipientUserIds: [userId],
      data: { userId, bucket },
    });
  };
  if (account) tell(account);
  membershipsOf(email).then(
    (memberships) => {
      memberships
        .filter(
          (m) => m.orgId !== account?.orgId || m.userId !== account.userId,
        )
        .forEach(tell);
    },
    () => undefined,
  );
}
