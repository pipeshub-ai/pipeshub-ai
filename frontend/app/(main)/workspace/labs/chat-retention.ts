import type { DataRetentionPayload } from './api';

/** The janitor task that deletes chats nobody has used, and the setting that says how long that is. */
export const CHAT_RETENTION_TASK = 'chatRetention';
export const CHAT_RETENTION_MIN_DAYS = 7;
export const CHAT_RETENTION_MAX_DAYS = 3650;
export const CHAT_RETENTION_DEFAULT_DAYS = 365;

export interface ChatRetentionForm {
  enabled: boolean;
  /** Only counts the chats that would go; deletes nothing. */
  dryRun: boolean;
  days: number;
}

/** What is saved: the task is off until an admin turns it on, and then deletes. */
export function readChatRetention(retention: DataRetentionPayload): ChatRetentionForm {
  const switches = retention.tasks?.[CHAT_RETENTION_TASK];
  const days = retention.chatRetentionDays;
  return {
    enabled: switches?.enabled ?? false,
    dryRun: switches?.dryRun ?? false,
    days: typeof days === 'number' && Number.isFinite(days) ? days : CHAT_RETENTION_DEFAULT_DAYS,
  };
}

/** A whole number of days in range, or null. */
export function parseChatRetentionDays(text: string): number | null {
  if (!/^\d{1,5}$/.test(text.trim())) return null;
  const days = Number(text.trim());
  return days >= CHAT_RETENTION_MIN_DAYS && days <= CHAT_RETENTION_MAX_DAYS ? days : null;
}

/** What to save: everything read, with only the chat retention fields changed and every other task's switches kept. */
export function withChatRetention(retention: DataRetentionPayload, form: ChatRetentionForm): DataRetentionPayload {
  return {
    ...retention,
    chatRetentionDays: form.days,
    tasks: { ...(retention.tasks ?? {}), [CHAT_RETENTION_TASK]: { enabled: form.enabled, dryRun: form.dryRun } },
  };
}

/** Whether saving this turns the task on (a preview or the real thing): asked about first, so no one does it by mistake. */
export function turnsOn(saved: ChatRetentionForm, next: ChatRetentionForm): boolean {
  return !saved.enabled && next.enabled;
}

/** Whether a save is asked about first: it turns the task on, or makes chats go that did not before. */
export function needsConfirmation(saved: ChatRetentionForm, next: ChatRetentionForm): boolean {
  return turnsOn(saved, next) || deletesMore(saved, next);
}

/** Whether saving this makes chats go that did not before. */
export function deletesMore(saved: ChatRetentionForm, next: ChatRetentionForm): boolean {
  if (!next.enabled || next.dryRun) return false;
  return !saved.enabled || saved.dryRun || next.days < saved.days;
}
