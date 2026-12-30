import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import { isValidId } from '../../../libs/repositories/ids';
import { shownNotice } from '../../../libs/utils/shown-notice';
import type {
  NotificationRow,
  NotificationScope,
} from '../../../libs/repositories/notification/types';
import { hasKnowledgeLimit } from '../../oauth_provider/types/knowledge_limit';

export const NOTIFICATION_RETENTION_DAYS = 30;
export const DEFAULT_PAGE_SIZE = 20;
export const MAX_PAGE_SIZE = 50;

const RETENTION_SECONDS = NOTIFICATION_RETENTION_DAYS * 24 * 60 * 60;

export interface NotificationCursor {
  createdAt: Date;
  _id: string;
}

export interface PaginatedNotificationResult<T> {
  notifications: T[];
  hasMore: boolean;
  cursor: string | null;
}

export class InvalidNotificationCursorError extends Error {
  constructor(message = 'Invalid cursor') {
    super(message);
    this.name = 'InvalidNotificationCursorError';
  }
}

export function retentionCutoff(now: Date = new Date()): Date {
  return new Date(now.getTime() - RETENTION_SECONDS * 1000);
}

export interface NotificationAuthContext {
  userId: string;
  orgId: string;
}

// Narrows the untyped (Record<string, any>) req.user into validated ids so
// callers never pass unchecked values into a query.
export function resolveNotificationAuthContext(
  user: Record<string, unknown> | undefined,
): NotificationAuthContext | null {
  const userId = toIdString(user?.userId);
  const orgId = toIdString(user?.orgId);
  if (!userId || !orgId) {
    return null;
  }
  return { userId, orgId };
}

/**
 * `chat.*` notices quote chat titles and messages, so a token without `conversation:read` never sees
 * or changes one; other notices about a chat it sees through `rowForToken`. A token limited to certain
 * knowledge never sees, counts or changes a notice of an agent run, a workflow or a file made in one
 * (`RUN_NOTICE_TYPES`). Browser sessions carry no scopes and no limit, and see every notice.
 */
export function buildTokenScopeFilter(
  user: Record<string, unknown> | undefined,
): Pick<NotificationScope, 'hideChatNotices' | 'withoutRuns'> {
  const scopes = Array.isArray(user?.oauthScopes) ? user.oauthScopes : [];
  return {
    ...(user?.isOAuth === true &&
    !scopes.includes(OAuthScopeNames.CONVERSATION_READ)
      ? { hideChatNotices: true }
      : {}),
    ...(hasKnowledgeLimit(user) ? { withoutRuns: true } : {}),
  };
}

/** Kinds about a chat that keep its id only in their words and `dedupeKey`. */
const ABOUT_A_CHAT = /^sharedChat\./;
/** Kinds about a chat whose title is fixed words, not the chat's own title. */
const FIXED_TITLE = /^(sharedChat\.|chatShared$|AGENT_SCHEDULE_)/;
/** The payload fields that name neither the chat nor anything said in it. */
const NOT_THE_CHAT = new Set([
  'agentKey',
  'costCapIgnored',
  'cutShort',
  'deadlineAt',
  'finished',
  'runner',
  'scheduleId',
  'scheduleName',
  'sharedBy',
  'sharerName',
  'status',
]);

/**
 * The row as a token without `conversation:read` may see it: a notice that leads to a chat keeps what happened and when,
 * without the chat's title, id, link or text. Every other row, and every row for any other caller, is returned whole, as
 * it is shown (`shownNotice`).
 */
export function rowForToken(
  user: Record<string, unknown> | undefined,
  stored: NotificationRow,
): NotificationRow {
  const row = shownNotice(stored);
  if (buildTokenScopeFilter(user).hideChatNotices !== true) return row;
  const fields = Object.keys(row.payload ?? {});
  const aboutAChat =
    ABOUT_A_CHAT.test(row.type) ||
    fields.includes('conversationId') ||
    fields.includes('sessionId') ||
    fields.includes('chatTitle') ||
    row.redirectLink?.includes('conversationId=') === true;
  if (!aboutAChat) return row;
  const shown = { ...row };
  if (!FIXED_TITLE.test(row.type)) delete shown.title;
  // it quotes the chat's title or its answer
  delete shown.message;
  delete shown.redirectLink;
  // it holds the chat's id
  delete shown.dedupeKey;
  if (row.payload) {
    shown.payload = Object.fromEntries(
      Object.entries(row.payload).filter(([key]) => NOT_THE_CHAT.has(key)),
    );
  }
  return shown;
}

export function clampPageSize(raw: unknown): number {
  const parsed = typeof raw === 'string' ? parseInt(raw, 10) : Number(raw);
  if (!Number.isFinite(parsed) || parsed < 1) {
    return DEFAULT_PAGE_SIZE;
  }
  return Math.min(Math.floor(parsed), MAX_PAGE_SIZE);
}

export function encodeCursor(cursor: NotificationCursor): string {
  const payload = {
    c: cursor.createdAt.toISOString(),
    i: cursor._id,
  };
  return Buffer.from(JSON.stringify(payload)).toString('base64url');
}

export function decodeCursor(raw: string): NotificationCursor {
  if (!raw || typeof raw !== 'string') {
    throw new InvalidNotificationCursorError();
  }
  try {
    const decoded = Buffer.from(raw, 'base64url').toString('utf8');
    const payload = JSON.parse(decoded) as { c?: string; i?: string };
    if (!payload.c || !payload.i || !isValidId(payload.i)) {
      throw new InvalidNotificationCursorError();
    }
    const createdAt = new Date(payload.c);
    if (Number.isNaN(createdAt.getTime())) {
      throw new InvalidNotificationCursorError();
    }
    return { createdAt, _id: payload.i };
  } catch (err) {
    if (err instanceof InvalidNotificationCursorError) {
      throw err;
    }
    throw new InvalidNotificationCursorError();
  }
}

export function toIdString(value: unknown): string | null {
  if (
    value == null ||
    typeof (value as { toString?: () => string }).toString !== 'function'
  ) {
    return null;
  }
  const asString = String(value);
  return isValidId(asString) ? asString : null;
}

function toDate(value: unknown): Date | null {
  if (value instanceof Date && !Number.isNaN(value.getTime())) {
    return value;
  }
  if (typeof value === 'string' || typeof value === 'number') {
    const date = new Date(value);
    if (!Number.isNaN(date.getTime())) {
      return date;
    }
  }
  return null;
}

export function paginateResults<T>(
  rows: T[],
  limit: number,
): PaginatedNotificationResult<T> {
  const hasMore = rows.length > limit;
  const notifications = hasMore ? rows.slice(0, limit) : rows;
  const last = notifications[notifications.length - 1] as
    { createdAt?: unknown; _id?: unknown } | undefined;
  const createdAt = last ? toDate(last.createdAt) : null;
  const objectId = last ? toIdString(last._id) : null;
  const cursor =
    hasMore && createdAt && objectId
      ? encodeCursor({ createdAt, _id: objectId })
      : null;
  return { notifications, hasMore, cursor };
}
