import { Router } from 'express';
import { Container } from 'inversify';
import { AuthMiddleware } from '../../../config';
import { conversationExtensions } from '../../enterprise_search/services/conversation/conversation-extensions';
import { ValidationMiddleware } from '../../../libs/middlewares/validation.middleware';
import { requireScopes } from '../../../libs/middlewares/require-scopes.middleware';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import {
  INotificationContextResolver,
  listNotifications,
  NOTIFICATION_CONTEXT_RESOLVER,
  getNotificationStats,
  markAllRead,
  markRead,
  markUnread,
  archiveNotification,
  unarchiveNotification,
  deleteNotification,
} from '../controllers/notification.controller';
import {
  listNotificationsSchema,
  notificationStatsSchema,
  markAllReadSchema,
  markReadSchema,
  markUnreadSchema,
  archiveNotificationSchema,
  unarchiveNotificationSchema,
  deleteNotificationSchema,
} from '../validators/notification.validators';

export function createNotificationRouter(
  userManagerContainer: Container,
): Router {
  const router = Router();
  const authMiddleware =
    userManagerContainer.get<AuthMiddleware>('AuthMiddleware');
  const auth = authMiddleware.authenticate.bind(authMiddleware);
  const mayRead = requireScopes(OAuthScopeNames.NOTIFICATION_READ);
  const mayChange = requireScopes(OAuthScopeNames.NOTIFICATION_WRITE);
  conversationExtensions().routes.mountNotificationRoutes(
    router,
    userManagerContainer,
  );

  const context = userManagerContainer.isBound(NOTIFICATION_CONTEXT_RESOLVER)
    ? userManagerContainer.get<INotificationContextResolver>(
        NOTIFICATION_CONTEXT_RESOLVER,
      )
    : undefined;

  router.get(
    '/',
    auth,
    mayRead,
    ValidationMiddleware.validate(listNotificationsSchema),
    listNotifications(context),
  );

  router.get(
    '/stats',
    auth,
    mayRead,
    ValidationMiddleware.validate(notificationStatsSchema),
    getNotificationStats,
  );

  router.patch(
    '/read-all',
    auth,
    mayChange,
    ValidationMiddleware.validate(markAllReadSchema),
    markAllRead,
  );

  router.patch(
    '/:id/read',
    auth,
    mayChange,
    ValidationMiddleware.validate(markReadSchema),
    markRead(context),
  );

  router.patch(
    '/:id/unread',
    auth,
    mayChange,
    ValidationMiddleware.validate(markUnreadSchema),
    markUnread(context),
  );

  router.patch(
    '/:id/archive',
    auth,
    mayChange,
    ValidationMiddleware.validate(archiveNotificationSchema),
    archiveNotification(context),
  );

  router.patch(
    '/:id/unarchive',
    auth,
    mayChange,
    ValidationMiddleware.validate(unarchiveNotificationSchema),
    unarchiveNotification(context),
  );

  router.delete(
    '/:id',
    auth,
    mayChange,
    ValidationMiddleware.validate(deleteNotificationSchema),
    deleteNotification,
  );

  return router;
}
