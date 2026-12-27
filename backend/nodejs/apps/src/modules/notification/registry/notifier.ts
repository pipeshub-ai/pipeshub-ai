import type { EmitInput, NotificationEmitter } from './notification-emitter';

let resolver: (() => NotificationEmitter) | undefined;

/** Called once at startup by the container that owns the notification producer. The first one wins. */
export function setNotifier(next: () => NotificationEmitter): void {
  resolver ??= next;
}

/** For tests: forget the notifier so the next `setNotifier` is used. */
export function resetNotifier(): void {
  resolver = undefined;
}

/**
 * The call a feature makes to notify: `notify('group.deleted', { orgId, recipientUserIds, data })`. It never throws
 * and does nothing where no notifier is wired, so a notice can never fail or change the action that caused it.
 */
export async function notify(type: string, input: EmitInput): Promise<boolean> {
  try {
    return resolver ? await resolver().emit(type, input) : false;
  } catch {
    return false;
  }
}

/** Every admin of the org: the notification consumer turns this role into the admins' user ids. */
export const ORG_ADMINS = ['admin'];
