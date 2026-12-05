import { Router } from 'express';
import { Container } from 'inversify';
import { ValidationMiddleware } from '../../../libs/middlewares/validation.middleware';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { createOAuthClientRateLimiter } from '../../../libs/middlewares/rate-limit.middleware';
import { Logger } from '../../../libs/services/logger.service';
import { ServiceTokenController } from '../controller/service-token.controller';
import { AppConfig } from '../../tokens_manager/config/config';
import { userAdminCheck } from '../../user_management/middlewares/userAdminCheck';
import { requireScopes } from '../../../libs/middlewares/require-scopes.middleware';
import { requireSessionAuth } from '../../../libs/middlewares/require-session-auth.middleware';
import { guardPathParams } from '../../../libs/middlewares/safe-path-params.middleware';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import {
  createServiceTokenSchema,
  listServiceTokensQuerySchema,
  revokeServiceTokenSchema,
  updateServiceTokenKnowledgeLimitSchema,
  browseKnowledgeHubAsSchema,
  browseKnowledgeHubChildrenAsSchema,
} from '../validators/service-token.validators';
import { getKnowledgeHubNodes } from '../../knowledge_base/controllers/kb_controllers';
import {
  browseTokenMinter,
  unreachableLimitIdsVia,
} from '../utils/knowledge-limit-reach';

export function createServiceTokenRouter(container: Container): Router {
  const router = Router();
  const controller = container.get<ServiceTokenController>(
    'ServiceTokenController',
  );
  const authMiddleware = container.get<AuthMiddleware>('AuthMiddleware');
  const logger = container.get<Logger>('Logger');
  const appConfig = container.get<AppConfig>('AppConfig');

  const rateLimiter = createOAuthClientRateLimiter(
    logger,
    appConfig.maxOAuthClientRequestsPerMinute,
  );

  router.use(authMiddleware.authenticate.bind(authMiddleware));
  router.use(rateLimiter);
  // The browse-as routes paste these into the connector service's URL.
  guardPathParams(router, 'parentType', 'parentId');

  // Admin-only throughout. A service token grants a machine its own view of
  // the organisation's documents, so minting one is an act of granting access
  // — unlike a personal access token, which only ever hands someone what they
  // could already reach themselves.
  //
  // The scope checks on each route below are the other half of that, and they
  // are not redundant: requireScopes is a no-op for session JWTs and the only
  // thing enforced for OAuth tokens and personal access tokens. Without it an
  // administrator's narrowly scoped PAT could mint a credential with more
  // reach than the PAT itself has.
  router.use(userAdminCheck);

  // Browsing as a service account, with a two-minute token that only the
  // knowledge hub's browse routes take: how an administrator picks what a
  // token may see, and how a saved pick is held to the account's view.
  const mintBrowseToken = browseTokenMinter(appConfig);
  const findUnreachable = unreachableLimitIdsVia(
    appConfig.connectorBackend,
    mintBrowseToken,
  );

  router.get(
    '/',
    requireScopes(OAuthScopeNames.USER_READ),
    ValidationMiddleware.validate(listServiceTokensQuerySchema),
    (req, res, next) => controller.listTokens(req, res, next),
  );

  // Minting takes an interactive session: a token that could mint a service token
  // would outlive its own revocation. Listing and revoking stay open to tokens.
  router.post(
    '/',
    requireSessionAuth,
    requireScopes(OAuthScopeNames.USER_INVITE),
    ValidationMiddleware.validate(createServiceTokenSchema),
    (req, res, next) => controller.createToken(req, res, next, findUnreachable),
  );

  router.get(
    '/scopes',
    requireScopes(OAuthScopeNames.USER_READ),
    (req, res, next) => controller.listScopes(req, res, next),
  );

  // Picking what a token may see, from what its service account can see: the
  // knowledge hub's browse routes, answered as the account. In person only,
  // since it shows an administrator the account's view.
  const browse = getKnowledgeHubNodes(appConfig, { credential: 'service' });
  router.get(
    '/knowledge-hub/nodes',
    requireSessionAuth,
    requireScopes(OAuthScopeNames.USER_READ),
    ValidationMiddleware.validate(browseKnowledgeHubAsSchema),
    (req, res, next) =>
      controller.browseKnowledgeHubAs(req, res, next, mintBrowseToken, browse),
  );
  router.get(
    '/knowledge-hub/nodes/:parentType/:parentId',
    requireSessionAuth,
    requireScopes(OAuthScopeNames.USER_READ),
    ValidationMiddleware.validate(browseKnowledgeHubChildrenAsSchema),
    (req, res, next) =>
      controller.browseKnowledgeHubAs(req, res, next, mintBrowseToken, browse),
  );

  // Changing what a token can see may widen it, which is granting access the
  // same way minting is, so it takes the minting scope, and an interactive
  // session so that no token can widen another.
  router.patch(
    '/:tokenId',
    requireSessionAuth,
    requireScopes(OAuthScopeNames.USER_INVITE),
    ValidationMiddleware.validate(updateServiceTokenKnowledgeLimitSchema),
    (req, res, next) =>
      controller.updateKnowledgeLimit(req, res, next, findUnreachable),
  );

  router.delete(
    '/:tokenId',
    requireScopes(OAuthScopeNames.USER_DELETE),
    ValidationMiddleware.validate(revokeServiceTokenSchema),
    (req, res, next) => controller.revokeToken(req, res, next),
  );

  return router;
}
