import { Router } from 'express';
import { Container } from 'inversify';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { requireScopes } from '../../../libs/middlewares/require-scopes.middleware';
import { ValidationMiddleware } from '../../../libs/middlewares/validation.middleware';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import { userAdminCheck } from '../../user_management/middlewares/userAdminCheck';
import {
  createPrompt,
  deletePrompt,
  listPrompts,
  publishPrompt,
  unpublishPrompt,
  updatePrompt,
} from '../controller/prompt.controller';
import {
  createPromptSchema,
  listPromptsSchema,
  promptIdSchema,
  updatePromptSchema,
} from '../validators/prompt.validators';
import { requirePromptLibraryEnabled } from '../utils/prompt-library-feature';

/** The prompt library. The container only has to provide `AuthMiddleware`. */
export function createPromptLibraryRouter(container: Container): Router {
  const router = Router();
  const authMiddleware = container.get<AuthMiddleware>('AuthMiddleware');
  const read = requireScopes(OAuthScopeNames.PROMPT_READ);
  const write = requireScopes(OAuthScopeNames.PROMPT_WRITE);

  router.get(
    '/',
    authMiddleware.authenticate,
    requirePromptLibraryEnabled,
    read,
    ValidationMiddleware.validate(listPromptsSchema),
    listPrompts,
  );

  router.post(
    '/',
    authMiddleware.authenticate,
    requirePromptLibraryEnabled,
    write,
    ValidationMiddleware.validate(createPromptSchema),
    createPrompt,
  );

  router.patch(
    '/:promptId',
    authMiddleware.authenticate,
    requirePromptLibraryEnabled,
    write,
    ValidationMiddleware.validate(updatePromptSchema),
    updatePrompt,
  );

  router.delete(
    '/:promptId',
    authMiddleware.authenticate,
    requirePromptLibraryEnabled,
    write,
    ValidationMiddleware.validate(promptIdSchema),
    deletePrompt,
  );

  router.post(
    '/:promptId/publish',
    authMiddleware.authenticate,
    requirePromptLibraryEnabled,
    write,
    userAdminCheck,
    ValidationMiddleware.validate(promptIdSchema),
    publishPrompt,
  );

  router.post(
    '/:promptId/unpublish',
    authMiddleware.authenticate,
    requirePromptLibraryEnabled,
    write,
    userAdminCheck,
    ValidationMiddleware.validate(promptIdSchema),
    unpublishPrompt,
  );

  return router;
}
