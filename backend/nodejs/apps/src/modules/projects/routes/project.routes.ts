import { Router } from 'express';
import { Container } from 'inversify';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { requireScopes } from '../../../libs/middlewares/require-scopes.middleware';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import { TokenScopes } from '../../../libs/enums/token-scopes.enum';
import { ValidationMiddleware } from '../../../libs/middlewares/validation.middleware';
import { CONVERSATION_TYPES } from '../../enterprise_search/services/conversation/conversation.types';
import {
  IConversationGuards,
  ListScopeOptions,
} from '../../enterprise_search/services/conversation/http/conversation-guards';
import { conversationExtensions } from '../../enterprise_search/services/conversation/conversation-extensions';
import { AppConfig } from '../../tokens_manager/config/config';
import {
  createProjectSchema,
  listProjectConversationsQuerySchema,
  listProjectsQuerySchema,
  projectIdParamsSchema,
  purgeDeletedProjectsSchema,
  removeProjectMemberParamsSchema,
  updateProjectSchema,
  upsertProjectMembersSchema,
} from '../validators/project.validators';
import {
  archiveProject,
  createProject,
  deleteProject,
  ensureProjectKnowledgeBase,
  getProjectById,
  getProjectConversations,
  listProjectMembers,
  listProjects,
  pinProject,
  purgeDeletedProjectsInternal,
  removeProjectMember,
  unarchiveProject,
  unpinProject,
  updateProject,
  upsertProjectMembers,
} from '../controller/project.controller';
import { requireProjectsEnabled } from '../utils/projects-feature';

// The project list counts exactly the chats the project conversation list shows: plain chats only, as agent chats
// never go in a project (one left from before drops out).
const PROJECT_CONVERSATIONS_SCOPE: ListScopeOptions = {
  shareRows: 'extendedOnly',
  archived: 'exclude',
};

export function createProjectsRouter(container: Container): Router {
  const router = Router();
  const authMiddleware = container.get<AuthMiddleware>('AuthMiddleware');
  const appConfig = container.get<AppConfig>('AppConfig');
  const guards = container.get<IConversationGuards>(
    CONVERSATION_TYPES.ConversationGuards,
  );
  const settings = conversationExtensions().projects.settings(container);

  // Ahead of the /:projectId routes. Purging what was deleted does not depend on the Projects flag.
  router.post(
    '/internal/purge',
    authMiddleware.scopedTokenValidator(TokenScopes.PROJECT_PURGE),
    ValidationMiddleware.validate(purgeDeletedProjectsSchema),
    purgeDeletedProjectsInternal,
  );

  // The Projects check follows authenticate on every route: the flag can
  // belong to the signed-in workspace, which is known only once it has run.
  router.post(
    '/',
    authMiddleware.authenticate,
    requireProjectsEnabled,
    requireScopes(OAuthScopeNames.PROJECT_WRITE),
    ValidationMiddleware.validate(createProjectSchema),
    createProject,
  );

  router.get(
    '/',
    authMiddleware.authenticate,
    requireProjectsEnabled,
    requireScopes(OAuthScopeNames.PROJECT_READ),
    ValidationMiddleware.validate(listProjectsQuerySchema),
    guards.listScope('chat', PROJECT_CONVERSATIONS_SCOPE),
    listProjects(appConfig),
  );

  router.get(
    '/:projectId',
    authMiddleware.authenticate,
    requireProjectsEnabled,
    requireScopes(OAuthScopeNames.PROJECT_READ),
    ValidationMiddleware.validate(projectIdParamsSchema),
    getProjectById(appConfig),
  );

  router.patch(
    '/:projectId',
    authMiddleware.authenticate,
    requireProjectsEnabled,
    requireScopes(OAuthScopeNames.PROJECT_WRITE),
    ValidationMiddleware.validate(
      settings?.updateSchema ?? updateProjectSchema,
    ),
    updateProject(appConfig, settings),
  );

  router.delete(
    '/:projectId',
    authMiddleware.authenticate,
    requireProjectsEnabled,
    requireScopes(OAuthScopeNames.PROJECT_DELETE),
    ValidationMiddleware.validate(projectIdParamsSchema),
    deleteProject(appConfig),
  );

  router.post(
    '/:projectId/archive',
    authMiddleware.authenticate,
    requireProjectsEnabled,
    requireScopes(OAuthScopeNames.PROJECT_WRITE),
    ValidationMiddleware.validate(projectIdParamsSchema),
    archiveProject(appConfig),
  );

  router.post(
    '/:projectId/unarchive',
    authMiddleware.authenticate,
    requireProjectsEnabled,
    requireScopes(OAuthScopeNames.PROJECT_WRITE),
    ValidationMiddleware.validate(projectIdParamsSchema),
    unarchiveProject(appConfig),
  );

  // A pin changes only the caller's own list, so read access is enough.
  router.post(
    '/:projectId/pin',
    authMiddleware.authenticate,
    requireProjectsEnabled,
    requireScopes(OAuthScopeNames.PROJECT_READ, OAuthScopeNames.PROJECT_WRITE),
    ValidationMiddleware.validate(projectIdParamsSchema),
    pinProject(appConfig),
  );

  router.post(
    '/:projectId/unpin',
    authMiddleware.authenticate,
    requireProjectsEnabled,
    requireScopes(OAuthScopeNames.PROJECT_READ, OAuthScopeNames.PROJECT_WRITE),
    ValidationMiddleware.validate(projectIdParamsSchema),
    unpinProject(appConfig),
  );

  router.get(
    '/:projectId/conversations',
    authMiddleware.authenticate,
    requireProjectsEnabled,
    requireScopes(OAuthScopeNames.PROJECT_READ),
    ValidationMiddleware.validate(listProjectConversationsQuerySchema),
    guards.listScope('chat', PROJECT_CONVERSATIONS_SCOPE),
    getProjectConversations(appConfig),
  );

  router.get(
    '/:projectId/members',
    authMiddleware.authenticate,
    requireProjectsEnabled,
    requireScopes(OAuthScopeNames.PROJECT_READ),
    ValidationMiddleware.validate(projectIdParamsSchema),
    listProjectMembers(appConfig),
  );

  router.put(
    '/:projectId/members',
    authMiddleware.authenticate,
    requireProjectsEnabled,
    requireScopes(OAuthScopeNames.PROJECT_WRITE),
    ValidationMiddleware.validate(upsertProjectMembersSchema),
    upsertProjectMembers(appConfig),
  );

  router.delete(
    '/:projectId/members/:memberUserId',
    authMiddleware.authenticate,
    requireProjectsEnabled,
    requireScopes(OAuthScopeNames.PROJECT_WRITE),
    ValidationMiddleware.validate(removeProjectMemberParamsSchema),
    removeProjectMember(appConfig),
  );

  // The files collection is a Collection like any other, so an OAuth token
  // needs kb:write as well; asked for here so the refusal names both scopes.
  router.post(
    '/:projectId/knowledge-base',
    authMiddleware.authenticate,
    requireProjectsEnabled,
    requireScopes(OAuthScopeNames.PROJECT_WRITE),
    requireScopes(OAuthScopeNames.KB_WRITE),
    ValidationMiddleware.validate(projectIdParamsSchema),
    ensureProjectKnowledgeBase(appConfig),
  );

  return router;
}

export default createProjectsRouter;
