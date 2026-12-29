import { NextFunction, Response } from 'express';
import { SERVICE_TOKEN_APP_CLIENT_ID_PREFIX } from '../../modules/oauth_provider/constants/constants';
import { ForbiddenError } from '../errors/http.errors';
import { AuthenticatedUserRequest } from './types';

/**
 * Refuses a service token, and a token exchanged from one. They are read-only, which their scopes alone do not keep
 * on a route that changes something under `semantic:write`: they hold that scope to run searches. Must run after
 * `authMiddleware.authenticate`.
 */
export function refuseServiceTokens(
  req: AuthenticatedUserRequest,
  _res: Response,
  next: NextFunction,
): void {
  const clientId: unknown = req.user?.oauthClientId;
  const fromServiceToken =
    typeof clientId === 'string' &&
    clientId.startsWith(SERVICE_TOKEN_APP_CLIENT_ID_PREFIX);
  next(
    fromServiceToken
      ? new ForbiddenError('Service tokens are read-only')
      : undefined,
  );
}
