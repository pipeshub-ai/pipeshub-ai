// The real AuthMiddleware and token service, with Mongo reads stubbed, and tokens of a push client.
import jwt from 'jsonwebtoken';
import { AuthMiddleware } from '../../../src/libs/middlewares/auth.middleware';
import { AuthTokenService } from '../../../src/libs/services/authtoken.service';
import { OAuthScopeNames } from '../../../src/libs/enums/oauth-scopes.enum';
import { OAuthTokenService } from '../../../src/modules/oauth_provider/services/oauth_token.service';
import { ScopeValidatorService } from '../../../src/modules/oauth_provider/services/scope.validator.service';
import { OAuthAuthMiddleware } from '../../../src/modules/oauth_provider/middlewares/oauth.auth.middleware';
import { Org } from '../../../src/modules/user_management/schema/org.schema';
import { Users } from '../../../src/modules/user_management/schema/users.schema';
import { createMockLogger } from '../../helpers/mock-logger';
import {
  ADMIN,
  ISSUER,
  JWT_SECRET,
  ORG,
  SCOPED_SECRET,
  stubAuthReads,
} from '../../helpers/session-only-http';

export const CLIENT = 'ingest-11111111-2222-3333-4444-555555555555';

/** A `client_credentials` token of a push client. `extra` adds scopes no real one could hold. */
export const pushToken = (extra: string[] = [], client = CLIENT): string =>
  jwt.sign(
    {
      userId: client,
      client_id: client,
      createdBy: ADMIN,
      orgId: ORG,
      iss: ISSUER,
      jti: 'push-1',
      tokenType: 'oauth',
      scope: ['connector:ingest', ...extra].join(' '),
    },
    JWT_SECRET,
    { expiresIn: '1h' },
  );

/** Every other scope there is, so that only the refusal stands between the token and a route. */
export const EVERY_OTHER_SCOPE = Object.values(OAuthScopeNames);

export const serviceCredential = (scopes = ['caller:role']): string =>
  `Bearer ${jwt.sign({ scopes }, SCOPED_SECRET, { expiresIn: '1m' })}`;

export function realAuth() {
  const logger = createMockLogger();
  const authTokenService = new AuthTokenService(JWT_SECRET, SCOPED_SECRET);
  const tokenService = new OAuthTokenService(
    logger as never,
    { secret: JWT_SECRET } as never,
    ISSUER,
  );
  return {
    authTokenService,
    tokenService,
    authMiddleware: new AuthMiddleware(
      logger as never,
      authTokenService,
      () => tokenService,
    ),
    oauthAuthMiddleware: new OAuthAuthMiddleware(
      logger as never,
      tokenService,
      new ScopeValidatorService(),
    ),
  };
}

export const stubStores = (): void =>
  stubAuthReads({ Users: Users as never, Org: Org as never });
