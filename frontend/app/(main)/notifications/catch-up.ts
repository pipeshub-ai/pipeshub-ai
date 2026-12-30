import { onSessionEnd } from '@/lib/api/session-cache';
import type { NotificationListItem, NotificationListResponse } from './api';

/**
 * Which notices arrived while the socket was down. The server keeps nothing for a socket that is not there: a push
 * sent then is lost, and only the stored row remains. So the client remembers the newest notice it has seen (by the
 * server's `createdAt`, never its own clock) and, on every reconnect, reads the newest unread page and treats what
 * is newer than that as missed. The first connect after a load only sets the mark: older notices are the inbox's.
 */
let newestSeenAt: number | null = null;
let primed = false;

/** How long after it came the first connect's page still says what was unread; what came since was pushed live. */
export const AT_START_FRESH_MS = 60_000;
let atStart: { page: Promise<NotificationListResponse | null>; until: number } | null = null;

const timeOf = (n: NotificationListItem): number | null => {
  const t = n.createdAt ? Date.parse(n.createdAt) : NaN;
  return Number.isNaN(t) ? null : t;
};

/** Whether a connect since the load or sign-in has set the mark; the next `takeMissed` is the first when not. */
export function isCatchUpPrimed(): boolean {
  return primed;
}

/** A notice the client has now seen, live or listed. */
export function noteSeen(n: NotificationListItem): void {
  const t = timeOf(n);
  if (t !== null && (newestSeenAt === null || t > newestSeenAt)) newestSeenAt = t;
}

/** The unread rows newer than anything seen before, oldest first; empty on the first connect. Marks them seen. */
export function takeMissed(unread: readonly NotificationListItem[]): NotificationListItem[] {
  const since = newestSeenAt;
  const first = !primed;
  primed = true;
  unread.forEach(noteSeen);
  if (first) return [];
  return unread
    .filter((n) => n.status === 'unread' && n._id)
    .filter((n) => {
      const t = timeOf(n);
      return t !== null && (since === null || t > since);
    })
    .sort((a, b) => (timeOf(a) ?? 0) - (timeOf(b) ?? 0));
}

/**
 * The page of unread notices the first connect reads. The chat the app opens on looks for its own notices among them
 * (`read-with-chat.ts`), so an opening asks for them once.
 */
export function keepUnreadAtStart(page: Promise<NotificationListResponse>): void {
  const kept = { page: page.catch(() => null), until: Infinity };
  atStart = kept;
  void kept.page.then(() => {
    kept.until = Date.now() + AT_START_FRESH_MS;
  });
}

/** That page, awaited while it is on its way, and given once; null when there is none to go by, or it failed. */
export async function takeUnreadAtStart(): Promise<NotificationListResponse | null> {
  const kept = atStart;
  atStart = null;
  return kept && Date.now() < kept.until ? kept.page : null;
}

/** The line dropped: a notice from then on is not in that page, and nobody is told of it. */
export function forgetUnreadAtStart(): void {
  atStart = null;
}

/** Another person signed in, or the tests start over. */
export function resetCatchUp(): void {
  newestSeenAt = null;
  primed = false;
  atStart = null;
}

// Another org with the app open: these are the last one's notices.
onSessionEnd(forgetUnreadAtStart);
