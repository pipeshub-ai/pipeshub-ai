import { NextFunction, Response, Router } from 'express';
import { Container } from 'inversify';
import { z } from 'zod';
import { currentOrgContext } from '../../../libs/context/orgContext';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { requireScopes } from '../../../libs/middlewares/require-scopes.middleware';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { ValidationMiddleware } from '../../../libs/middlewares/validation.middleware';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import {
  ChatPanelPreference,
  readChatPanelPreference,
  writeChatPanelPreference,
} from '../services/chat-panel-preference';

// The intro, once seen, is never unseen.
export const chatPanelPreferenceSchema = z.object({
  body: z
    .object({
      openByDefault: z.boolean().optional(),
      introSeen: z.literal(true).optional(),
    })
    .strict()
    .refine((b) => b.openByDefault !== undefined || b.introSeen !== undefined, {
      message: 'openByDefault or introSeen is required',
    }),
  query: z.object({}),
  params: z.object({}),
  headers: z.object({}),
});

/**
 * GET and PATCH `/me/chat-panel`: the caller's own chat context-panel choices, never anyone else's. Every edition's
 * user router adds them, before its `/:id` routes.
 */
export function addChatPanelRoutes(router: Router, container: Container): void {
  // eslint-disable-next-line @typescript-eslint/unbound-method -- AuthMiddleware binds authenticate in its constructor
  const { authenticate } = container.get<AuthMiddleware>('AuthMiddleware');
  const answer =
    (
      work: (
        kv: KeyValueStoreService,
        orgId: string,
        userId: string,
        body: unknown,
      ) => Promise<ChatPanelPreference>,
    ) =>
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        const kv = container.get<KeyValueStoreService>('KeyValueStoreService');
        res
          .status(200)
          .json(
            await work(
              kv,
              String(currentOrgContext().orgId),
              String(req.user?.userId),
              req.body,
            ),
          );
      } catch (error) {
        next(error);
      }
    };

  router.get(
    '/me/chat-panel',
    authenticate,
    requireScopes(OAuthScopeNames.USER_READ),
    answer((kv, orgId, userId) => readChatPanelPreference(kv, orgId, userId)),
  );

  router.patch(
    '/me/chat-panel',
    authenticate,
    requireScopes(OAuthScopeNames.USER_WRITE),
    ValidationMiddleware.validate(chatPanelPreferenceSchema),
    answer((kv, orgId, userId, body) =>
      writeChatPanelPreference(
        kv,
        orgId,
        userId,
        body as Partial<ChatPanelPreference>,
      ),
    ),
  );
}
