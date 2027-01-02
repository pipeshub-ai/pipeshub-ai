import { Router } from 'express';
import { Container } from 'inversify';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { requireAppSession } from '../../../libs/middlewares/require-app-session.middleware';
import { requireScopes } from '../../../libs/middlewares/require-scopes.middleware';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import { ValidationMiddleware } from '../../../libs/middlewares/validation.middleware';
import { AppConfig } from '../../tokens_manager/config/config';
import { CONVERSATION_TYPES } from '../../enterprise_search/services/conversation/conversation.types';
import { IConversationGuards } from '../../enterprise_search/services/conversation/http/conversation-guards';
import {
  artifactIdParamsSchema,
  artifactShareSchema,
  listArtifactsSchema,
} from '../validators/artifacts.validators';
import {
  deleteArtifact,
  getArtifact,
  listArtifactMembers,
  listArtifactVersions,
  listArtifacts,
  shareArtifact,
  showReport,
  unshareArtifact,
} from '../controllers/artifacts.controller';

export function createArtifactsRouter(container: Container): Router {
  const router = Router();
  const authMiddleware = container.get<AuthMiddleware>('AuthMiddleware');
  const authenticate = authMiddleware.authenticate.bind(authMiddleware);
  const appConfig = container.get<AppConfig>('AppConfig');
  // Conversation titles are joined with the same read filter as the conversation lists.
  const guards = container.get<IConversationGuards>(
    CONVERSATION_TYPES.ConversationGuards,
  );

  router.get(
    '/',
    authenticate,
    requireScopes(OAuthScopeNames.KB_READ, OAuthScopeNames.CONNECTOR_READ),
    ValidationMiddleware.validate(listArtifactsSchema),
    guards.listScope('any'),
    listArtifacts(appConfig),
  );

  router.get(
    '/:artifactId/versions',
    authenticate,
    requireScopes(OAuthScopeNames.KB_READ, OAuthScopeNames.CONNECTOR_READ),
    ValidationMiddleware.validate(artifactIdParamsSchema),
    listArtifactVersions(appConfig),
  );

  router.get(
    '/:artifactId/permissions',
    authenticate,
    requireScopes(OAuthScopeNames.KB_READ, OAuthScopeNames.CONNECTOR_READ),
    ValidationMiddleware.validate(artifactIdParamsSchema),
    listArtifactMembers(appConfig),
  );

  router.post(
    '/:artifactId/share',
    authenticate,
    requireScopes(OAuthScopeNames.KB_WRITE, OAuthScopeNames.CONNECTOR_WRITE),
    ValidationMiddleware.validate(artifactShareSchema),
    shareArtifact(appConfig),
  );

  router.post(
    '/:artifactId/unshare',
    authenticate,
    requireScopes(OAuthScopeNames.KB_WRITE, OAuthScopeNames.CONNECTOR_WRITE),
    ValidationMiddleware.validate(artifactShareSchema),
    unshareArtifact(appConfig),
  );

  // Here and not beside the dashboards: a report stays readable where those are switched off.
  router.get(
    '/:artifactId/report',
    authenticate,
    requireAppSession,
    ValidationMiddleware.validate(artifactIdParamsSchema),
    showReport(appConfig),
  );

  router.get(
    '/:artifactId',
    authenticate,
    requireScopes(OAuthScopeNames.KB_READ, OAuthScopeNames.CONNECTOR_READ),
    ValidationMiddleware.validate(artifactIdParamsSchema),
    guards.listScope('any'),
    getArtifact(appConfig),
  );

  router.delete(
    '/:artifactId',
    authenticate,
    requireScopes(OAuthScopeNames.CONVERSATION_WRITE),
    ValidationMiddleware.validate(artifactIdParamsSchema),
    deleteArtifact(appConfig),
  );

  return router;
}
