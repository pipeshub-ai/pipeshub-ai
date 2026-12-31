/**
 * Coding sessions routes
 *
 * Auth- and scope-gated proxy in front of the Python connectors service's
 * `/api/v1/coding-sessions` router, where the Claude Code plugin uploads a
 * person's own sessions.
 *
 * @module coding_sessions/routes
 */

import { Router } from 'express';
import { Container } from 'inversify';

import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { requireScopes } from '../../../libs/middlewares/require-scopes.middleware';
import { guardPathParams } from '../../../libs/middlewares/safe-path-params.middleware';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { requireFileSetup } from '../../enterprise_search/utils/default-chat-model';
import { AppConfig } from '../../tokens_manager/config/config';
import { uploadCodingSession } from '../controller/coding_sessions.controller';

export function createCodingSessionsRouter(container: Container): Router {
  const router = Router();
  guardPathParams(router, 'sessionId');
  const config = container.get<AppConfig>('AppConfig');
  // eslint-disable-next-line @typescript-eslint/unbound-method -- AuthMiddleware binds authenticate in its constructor
  const { authenticate } = container.get<AuthMiddleware>('AuthMiddleware');

  router.put(
    '/:sessionId',
    authenticate,
    requireScopes(OAuthScopeNames.KB_UPLOAD),
    requireFileSetup(
      container.isBound('KeyValueStoreService')
        ? container.get<KeyValueStoreService>('KeyValueStoreService')
        : undefined,
    ),
    uploadCodingSession(config),
  );

  return router;
}
