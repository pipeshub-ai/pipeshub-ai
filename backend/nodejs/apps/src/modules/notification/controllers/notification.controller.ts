import { Response, NextFunction } from 'express';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import {
  getNotificationRepository,
  type NotificationRow,
  type NotificationScope,
} from '../../../libs/repositories/notification';
import { connectionLimitOf } from '../../enterprise_search/utils/viewer-redaction';
import {
  buildTokenScopeFilter,
  clampPageSize,
  decodeCursor,
  InvalidNotificationCursorError,
  type NotificationAuthContext,
  paginateResults,
  resolveNotificationAuthContext,
  rowForToken,
} from '../utils/notification-api.utils';

/** Container key of an `INotificationContextResolver`; unbound, rows are returned as stored. */
export const NOTIFICATION_CONTEXT_RESOLVER = Symbol.for(
  'notification.ContextResolver',
);

/** Adds display context to notification rows, keyed by row index. Never throws. */
export interface INotificationContextResolver {
  resolve(
    req: AuthenticatedUserRequest,
    rows: readonly { type: string; payload?: Record<string, unknown> }[],
  ): Promise<ReadonlyMap<number, object>>;
  /** The same rows, in order, without the parts of a payload their reader may not see now. Unset, as stored. */
  shown?<T extends { type: string; payload?: Record<string, unknown> }>(
    req: AuthenticatedUserRequest,
    rows: readonly T[],
  ): Promise<readonly T[]>;
}

const shownRows = async (
  req: AuthenticatedUserRequest,
  rows: readonly NotificationRow[],
  context?: INotificationContextResolver,
): Promise<readonly NotificationRow[]> =>
  context?.shown ? context.shown(req, rows) : rows;

/**
 * The caller's own notices, less those its token does not reach: about chats without `conversation:read`, and about a
 * connector or collection that the token's knowledge limit does not name.
 */
const noticesFor = (
  ids: NotificationAuthContext,
  user: AuthenticatedUserRequest['user'],
): NotificationScope => {
  const limit = connectionLimitOf(user);
  return {
    ...ids,
    ...buildTokenScopeFilter(user),
    ...(limit && { onlySources: limit.apps }),
  };
};

/** Without a context resolver the response is the stored rows, as `rowForToken` gives them to this caller. */
export const listNotifications =
  (context?: INotificationContextResolver) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const authContext = resolveNotificationAuthContext(req.user);
      if (!authContext) {
        res.status(401).json({ message: 'Unauthorized' });
        return;
      }
      const scope = noticesFor(authContext, req.user);

      const notificationStatus =
        typeof req.query.status === 'string' ? req.query.status : null;
      const limit = clampPageSize(req.query.limit);

      let cursor: { createdAt: Date; id: string } | undefined;
      const rawCursor = req.query.cursor;
      if (rawCursor !== undefined && rawCursor !== '') {
        try {
          const decoded = decodeCursor(rawCursor as string);
          cursor = { createdAt: decoded.createdAt, id: decoded._id };
        } catch (err) {
          if (err instanceof InvalidNotificationCursorError) {
            res.status(400).json({ message: 'Invalid cursor' });
            return;
          }
          throw err;
        }
      }

      const rows = await getNotificationRepository().list(scope, {
        status: notificationStatus,
        cursor,
        limit,
      });

      const page = paginateResults(rows, limit);
      const rowsShown = page.notifications.map((row) =>
        rowForToken(req.user, row),
      );
      const contexts = context
        ? await context.resolve(req, rowsShown)
        : new Map<number, object>();
      const shown = await shownRows(req, rowsShown, context);
      const notifications =
        contexts.size === 0
          ? shown
          : shown.map((row, index) => {
              const ctx = contexts.get(index);
              return ctx ? { ...row, context: ctx } : row;
            });
      res.json({
        notifications,
        cursor: page.cursor,
        hasMore: page.hasMore,
      });
    } catch (err) {
      next(err);
    }
  };

export async function getNotificationStats(
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
): Promise<void> {
  try {
    const authContext = resolveNotificationAuthContext(req.user);
    if (!authContext) {
      res.status(401).json({ message: 'Unauthorized' });
      return;
    }
    const scope = noticesFor(authContext, req.user);
    const {
      unread: unreadCount,
      read: readCount,
      archived: archivedCount,
    } = await getNotificationRepository().counts(scope);
    res.json({ unreadCount, readCount, archivedCount });
  } catch (err) {
    next(err);
  }
}

export async function markAllRead(
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
): Promise<void> {
  try {
    const authContext = resolveNotificationAuthContext(req.user);
    if (!authContext) {
      res.status(401).json({ message: 'Unauthorized' });
      return;
    }
    const scope = noticesFor(authContext, req.user);
    const modifiedCount = await getNotificationRepository().markAllRead(scope);
    res.json({ success: true, modifiedCount });
  } catch (err) {
    next(err);
  }
}

/** Answers with the one notification `change` wrote, as its reader may see it now. */
const changeNotification =
  (
    change: (
      scope: NotificationScope,
      id: string,
    ) => Promise<NotificationRow | null>,
  ) =>
  (context?: INotificationContextResolver) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const authContext = resolveNotificationAuthContext(req.user);
      if (!authContext) {
        res.status(401).json({ message: 'Unauthorized' });
        return;
      }
      const scope = noticesFor(authContext, req.user);
      const doc = await change(scope, req.params.id as string);
      if (!doc) {
        res.status(404).json({ message: 'Notification not found' });
        return;
      }
      const [notification] = await shownRows(
        req,
        [rowForToken(req.user, doc)],
        context,
      );
      res.json({ notification });
    } catch (err) {
      next(err);
    }
  };

export const markRead = changeNotification((scope, id) =>
  getNotificationRepository().setStatus(scope, id, 'read'),
);

export const markUnread = changeNotification((scope, id) =>
  getNotificationRepository().setStatus(scope, id, 'unread'),
);

export const archiveNotification = changeNotification((scope, id) =>
  getNotificationRepository().setStatus(scope, id, 'archived'),
);

export const unarchiveNotification = changeNotification((scope, id) =>
  getNotificationRepository().unarchive(scope, id),
);

export async function deleteNotification(
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
): Promise<void> {
  try {
    const authContext = resolveNotificationAuthContext(req.user);
    if (!authContext) {
      res.status(401).json({ message: 'Unauthorized' });
      return;
    }
    const scope = noticesFor(authContext, req.user);
    const doc = await getNotificationRepository().softDelete(
      scope,
      req.params.id as string,
    );
    if (!doc) {
      res.status(404).json({ message: 'Notification not found' });
      return;
    }
    res.json({ success: true });
  } catch (err) {
    next(err);
  }
}
