// auth.middleware.ts
import { Response, NextFunction, Request, RequestHandler } from 'express';
import jwt from 'jsonwebtoken';
import {
  ForbiddenError,
  InternalServerError,
  UnauthorizedError,
} from '../errors/http.errors';
import { orgLifecycle } from '../org-lifecycle';
import { Logger } from '../services/logger.service';
import { AuthenticatedServiceRequest, AuthenticatedUserRequest } from './types';
import {
  AuthTokenService,
  unverifiedClaims,
} from '../services/authtoken.service';
import { inject, injectable } from 'inversify';
import {
  getActivityRepository,
  type ActivityDto,
} from '../repositories/activity';
import { getUserRepository } from '../repositories/user';
import { findSessionRefusal } from '../utils/user-session.utils';
import { resetLinkRefusal } from '../utils/reset-link-account';
import { TokenScopes } from '../enums/token-scopes.enum';
import { ingestAllowanceOf } from './ingest-token';
import { SERVICE_AUTHORIZATION_HEADER } from './rate-limit.middleware';
import { OAuthTokenService } from '../../modules/oauth_provider/services/oauth_token.service';
import { parseScopeString } from '../../modules/oauth_provider/services/scope.validator.service';
import {
  AdminOnlyScopes,
  withoutRetiredScopes,
} from '../../modules/oauth_provider/config/scopes.config';
import { getOrgRepository } from '../repositories/org';
import {
  getOAuthAppRepository,
  NO_APP_CREATOR,
} from '../repositories/oauth-app';
import { assertDelegationStillHolds } from '../../modules/oauth_provider/services/delegation-guard';
import { resolveOAuthTokenService } from '../services/oauth-token-service.provider';
import {
  hasEditableKnowledgeLimit,
  isPatClientId,
  PAT_TOKEN_PREFIX,
  SERVICE_TOKEN_PREFIX,
  stripTokenDisplayPrefix,
} from '../../modules/oauth_provider/constants/constants';
import {
  type AuthAttemptMethod,
  refusalOutcome,
} from '../utils/auth-attempt.utils';
import { emitPlatformEvent } from '../platform-events';
import { oauthPrincipalKind } from '../../modules/oauth_provider/utils/principal-kind';
import { makeOrgContext, runWithOrgContext } from '../context/orgContext';
import {
  setContextIdentity,
  setContextKnowledgeLimit,
} from '../context/request-context';
import { recordAgentCall } from './agent-call-hooks';
import { admitRequest } from '../../edition';
import { MCP_PATH } from './rate-limit.middleware';
import {
  auditAuthRefusal,
  authRefusal,
  type AuthRefusalEvent,
} from '../../modules/auth/utils/sign-in-audit';

/** The user-held tokens whose refusal is an auth decision; S2S scopes are not audited. */
const AUDITED_SCOPES: Readonly<Record<string, AuthRefusalEvent>> = {
  [TokenScopes.TOKEN_REFRESH]: 'auth.session.refresh',
  [TokenScopes.PASSWORD_RESET]: 'auth.password_reset.complete',
  [TokenScopes.VALIDATE_EMAIL]: 'auth.email.change',
  // EE mounts these (org email verification at signup); OSS has no route for them.
  [TokenScopes.ORG_EMAIL_VERIFY]: 'auth.email.verify',
  [TokenScopes.EMAIL_VERIFIED]: 'auth.email.verify',
};

const CLIENT_NAME_HEADER = 'client-name';
const WEB_CLIENT_NAME = 'pipeshub-ai';
export const TOKEN_CLIENT_NAME = 'api';

export type OAuthTokenServiceFactory = () => OAuthTokenService | null;

/** What kind of bearer the header carries, read before `extractToken` strips its display prefix. */
function bearerMethod(header: string | undefined): AuthAttemptMethod {
  const token = header?.split(' ')[1] ?? '';
  if (token.startsWith(PAT_TOKEN_PREFIX)) return 'pat';
  if (token.startsWith(SERVICE_TOKEN_PREFIX)) return 'service_token';
  return 'session';
}

// Delay in milliseconds between password change activity and token generation

@injectable()
export class AuthMiddleware {
  constructor(
    @inject('Logger') private logger: Logger,
    @inject('AuthTokenService') private tokenService: AuthTokenService,
    private oauthTokenServiceFactory: OAuthTokenServiceFactory = resolveOAuthTokenService,
  ) {
    this.authenticate = this.authenticate.bind(this);
  }

  /** Whether the request also carries a PipesHub service's own token for `scope`. */
  async hasServiceCredential(req: Request, scope: string): Promise<boolean> {
    const header = req.headers[SERVICE_AUTHORIZATION_HEADER];
    if (typeof header !== 'string' || !header.startsWith('Bearer ')) {
      return false;
    }
    try {
      await this.tokenService.verifyScopedToken(header.slice(7), scope);
      return true;
    } catch {
      return false;
    }
  }

  private isOAuthToken(decoded: Record<string, any> | null): boolean {
    return (
      decoded !== null &&
      decoded.tokenType === 'oauth' &&
      typeof decoded.client_id === 'string' &&
      typeof decoded.iss === 'string'
    );
  }

  async authenticate(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ) {
    let method = bearerMethod(req.headers.authorization);
    let presented = false;
    let accepted = false;
    try {
      const token = this.extractToken(req);
      if (!token) {
        throw new UnauthorizedError('No token provided');
      }
      presented = true;

      // A sign-in good for its own routes only (which verify it themselves) is
      // refused here, after checking it is genuine, so a forged one reads as any bad token.
      const limited = orgLifecycle().scopedTokenGuard(token);
      if (limited !== false) {
        await this.tokenService.verifyUserActionToken(token, limited.scope);
        throw new ForbiddenError(limited.message, {
          reasonCode: limited.reasonCode,
        });
      }

      // peek at the token payload to determine token type
      const rawDecoded = unverifiedClaims(token);

      if (!this.isOAuthToken(rawDecoded)) {
        // authenticate regular token
        await this.authenticateRegularToken(token, req);
      } else {
        if (method === 'session') method = 'oauth_token';
        if (!this.oauthTokenServiceFactory()) {
          throw new InternalServerError(
            'OAuth authentication is not configured',
          );
        }
        // authenticate oauth token
        await this.authenticateOAuthToken(token, req);
      }

      accepted = true;
      emitPlatformEvent('auth.attempted', { method, outcome: 'success' });
      recordAgentCall(req, res);

      // A build may refuse the request here, after its token is accepted and before it runs.
      const refusal = await admitRequest(req, this.logger);
      if (refusal) throw refusal;

      // Bind the verified token's org for the rest of the request (never a client field).
      const orgId = req.user?.orgId as string | undefined;
      if (orgId) {
        runWithOrgContext(
          makeOrgContext({
            orgId,
            userId: req.user?.userId ? String(req.user.userId) : null,
            kind: 'user',
            source: 'jwt',
          }),
          next,
        );
      } else {
        next();
      }
    } catch (error) {
      // A request with no credential is not an attempt; a handler's error after acceptance is not a refusal.
      if (presented && !accepted)
        emitPlatformEvent('auth.attempted', {
          method,
          outcome: refusalOutcome(error),
        });
      next(error);
    }
  }

  /**
   * The token is verified, so its organisation and user are the ones the account reads that follow run as. (They are
   * bound for the rest of the request once authentication has finished.)
   */
  private asVerified<T>(
    orgId: string | undefined,
    userId: string | undefined,
    source: string,
    fn: () => Promise<T>,
  ): Promise<T> {
    if (!orgId) return fn();
    return runWithOrgContext(
      makeOrgContext({ orgId, userId: userId || null, kind: 'user', source }),
      fn,
    );
  }

  /**
   * Authenticate using a regular token.
   */
  private async authenticateRegularToken(
    token: string,
    req: AuthenticatedUserRequest,
  ): Promise<void> {
    const decoded = await this.tokenService.verifyToken(token);
    req.user = decoded;
    // Context middleware runs before auth, so this is the first point the org is known. Bound before the session
    // check on purpose: the signature is valid, so a refused session's 401 still says whose it was.
    setContextIdentity({ orgId: decoded.orgId, userId: decoded.userId });

    const refusal = await findSessionRefusal(decoded, this.logger);
    if (refusal) {
      throw new UnauthorizedError(refusal);
    }

    this.logger.debug('User authenticated');
  }

  /**
   * Authenticate using an OAuth access token.
   * Verifies the token, enforces scopes, and populates req.user.
   */
  private async authenticateOAuthToken(
    token: string,
    req: AuthenticatedUserRequest,
  ): Promise<void> {
    const oauthTokenService = this.oauthTokenServiceFactory()!;

    // verify the oauth token (checks signature, expiry, revocation status)
    const payload = await oauthTokenService.verifyAccessToken(
      token,
      ingestAllowanceOf(req),
    );

    // Audience-bound tokens (RFC 8707) are only issued for /mcp, so one works elsewhere only
    // as part of an /mcp tool call. That includes the role lookup a Python service makes for the
    // call, which forwards the relay header it was sent.
    const route = `${req.baseUrl}${req.path}`.replace(/\/$/, '');
    if (
      payload.aud !== undefined &&
      route !== MCP_PATH &&
      !this.tokenService.isMcpRelay(req)
    ) {
      throw new UnauthorizedError('This token is only valid at /mcp');
    }

    const tokenScopes = parseScopeString(payload.scope);
    if (tokenScopes.length === 0) {
      throw new UnauthorizedError('Token carries no scopes');
    }

    let userId = payload.userId;
    const orgId = payload.orgId;
    let { fullName, accountType } = payload;

    // A token is minted for an account of an org; one naming none is refused before anything is read for it.
    if (typeof orgId !== 'string' || orgId === '') {
      throw new UnauthorizedError('Token names no organization');
    }

    // for client_credentials tokens (userId === client_id), resolve the
    // identity the token acts as.
    //
    // Read from the app record every time, rather than trusting the
    // `createdBy` the token was minted with: the record is the authority on
    // whose documents these tokens reach.
    //
    // A token that disagrees with it is refused below rather than honoured
    // under the identity it was minted with. It is not re-pointed at the
    // current one — pointing an app at a different service account revokes
    // the tokens it has already issued, so a disagreeing claim should not
    // arrive at all.
    // Read from how the token was minted (see principal-kind.ts), the same
    // way the Python services read it.
    const principalKind = oauthPrincipalKind(payload);
    if (principalKind === 'unknown') {
      throw new UnauthorizedError('Token not recognised');
    }
    const isClientCredentials = principalKind === 'app';
    if (isClientCredentials) {
      // A failed read is no verdict on the token: it goes on as it is (the
      // store's 503/504, else a 500), never as a 401.
      const app = await getOAuthAppRepository().findLiveIdentity(
        payload.client_id,
      );
      if (app) {
        // Absent means the creator, which is how every app behaves until
        // someone points it at a service account.
        const resolved = app.tokenIdentityUserId ?? app.createdBy;
        // An app no person created has nobody for its client_credentials tokens to act as.
        if (resolved === NO_APP_CREATOR) {
          throw new UnauthorizedError(
            'This application does not act as a user',
          );
        }

        // The token carries the identity it was minted for. If the
        // application has been pointed somewhere else since, this token is
        // not one of its current credentials and is refused.
        //
        // Substituting the live identity instead would leave the two halves
        // of the product disagreeing: Node would authorise the request as
        // the new identity while the Python services, which read the claim
        // rather than the record, would go on reading as the previous one.
        // Refusing fails both closed, because their role check comes back
        // through here.
        //
        // Revoking on change does not make this unnecessary. A grant that
        // had already loaded the application can insert its row after the
        // revocation has run, and a revocation that throws leaves every
        // existing token carrying the old claim.
        if (
          typeof payload.createdBy === 'string' &&
          payload.createdBy !== resolved
        ) {
          throw new UnauthorizedError(
            'This token was issued for an identity the application no longer acts as',
          );
        }

        userId = resolved;
      } else {
        throw new UnauthorizedError('OAuth app not found or revoked');
      }
    }

    if (!userId) {
      throw new UnauthorizedError('OAuth token missing user identity');
    }

    // The organisation a token names must still exist. A personal access token or an OAuth app's token outlives the removal of
    // its organisation (the people and the tokens stay in place), and would go on reading its models and writing into it.
    if (
      !(await this.asVerified(orgId, userId, 'oauth', () =>
        getOrgRepository().isActive(orgId),
      ))
    ) {
      throw new UnauthorizedError('Organization not found or has been removed');
    }

    let email: string | undefined;
    let role: 'admin' | 'member' | undefined;
    const user = await this.asVerified(orgId, userId, 'oauth', () =>
      getUserRepository().getAuthSnapshot(orgId, userId),
    );

    // Unlike session auth, OAuth/PAT tokens can outlive the user by
    // months or years — a removed employee's token must stop working
    // the same way an expired session would, not just lose its email.
    if (!user) {
      throw new UnauthorizedError('User not found, please login again');
    }

    // Disabling an account has to reach the tokens already issued from it,
    // or it only stops the next sign-in and leaves every outstanding token
    // working. That matters most for a service account, whose whole purpose
    // is to be used by long-lived automation holding a long-lived token.
    if (user.isDisabled) {
      throw new UnauthorizedError('This account is disabled');
    }

    // A delegated token speaks as a person, and the rules that let it be
    // issued have to keep holding for as long as it works — not only at the
    // moment it was signed. Five minutes is plenty of time for a promotion or
    // a switched-off service account to matter, and nothing else here would
    // notice: every check below is about the person named in `userId`, who is
    // a colleague in good standing.
    //
    // These refuse the token outright rather than downgrading it. Clamping
    // `req.user.role` would fix Node and leave the Python services wrong,
    // because they ask `GET /api/v1/users/me/role`, which re-reads the user
    // document (`users.routes.ts:319`) instead of trusting the request. There
    // is no value to clamp that both halves would agree on, so the only
    // answer that fails closed is no token at all.
    const delegatedBy = payload.act?.sub;
    if (delegatedBy !== undefined) {
      // The rules live in one place because OAuthAuthMiddleware needs the
      // same ones for the OIDC endpoints; see delegation-guard.ts.
      await this.asVerified(orgId, userId, 'oauth', () =>
        assertDelegationStillHolds(delegatedBy, userId, orgId, user),
      );
    }

    email = user.email;
    if (!fullName) {
      fullName = user.fullName;
    }
    // Attach role so Node-side isUserAdmin matches session-JWT behavior
    // (OAuth access tokens do not carry a role claim).
    //
    // A service account is never an admin, whatever its record says. The
    // schema refuses to store that combination, so this is the backstop for a
    // row that predates the rule or was written straight to the database:
    // the guarantee is worth holding at the point the role is actually read,
    // not only at the points it is written.
    role =
      user.role === 'admin' && user.kind !== 'service' ? 'admin' : 'member';

    // A personal access token may carry every scope its owner's role allows, admin-only ones included, and it
    // outlives a demotion (which revokes none). So those count only while its owner is still an admin. Other
    // tokens are left alone: consent does not cap scopes by the consenting person's role, so a member may hold
    // team:write from an admin-registered app and use it on routes a member may call.
    // AdminOnlyScopes is read here, not copied, because a module may add to it at startup.
    const keepsAdminScopes =
      role === 'admin' || !isPatClientId(payload.client_id);
    const grantedScopes = withoutRetiredScopes(tokenScopes).filter(
      (scope) => keepsAdminScopes || !AdminOnlyScopes.has(scope),
    );
    if (
      grantedScopes.length === 0 &&
      tokenScopes.some((scope) => AdminOnlyScopes.has(scope)) &&
      !keepsAdminScopes
    ) {
      // Same answer as a token with no scope names: nothing it carries can be used. A token that only ever held
      // retired scopes keeps authenticating with none, as before.
      throw new UnauthorizedError(
        'Token carries no scopes this account may use',
      );
    }

    if (!accountType && isClientCredentials) {
      const org = await this.asVerified(orgId, userId, 'oauth', () =>
        getOrgRepository().getAccountType(orgId),
      );
      if (org) {
        accountType = org.accountType;
      }
    }

    // A decoded token's JSON may carry null where the type says absent.
    const signedLimit: unknown = payload.knowledgeLimit;
    const appLimitSigned = signedLimit !== undefined && signedLimit !== null;
    req.user = {
      userId,
      orgId,
      email,
      fullName,
      accountType,
      role,
      isOAuth: true,
      principalKind,
      tokenId: payload.tokenRowId,
      delegatedBy,
      oauthClientId: payload.client_id,
      // A token issued before config:write was retired keeps it in its claim; it no longer counts.
      oauthScopes: grantedScopes,
      oauthAudience: payload.aud,
      // The Python services take an editable limit (a personal access
      // token's) from here, via /api/v1/users/me/role, because it can change
      // after the token was signed. null: everything the owner can see.
      ...(hasEditableKnowledgeLimit(payload.client_id)
        ? { knowledgeLimit: payload.knowledgeLimit ?? null }
        : {}),
      // An OAuth app token keeps the limit its user agreed to, signed into the
      // token, which Python reads from the token itself. The harness still has
      // to see it: a durable run works later without the token and could not
      // hold to it, so a limited credential never starts one.
      ...(!isPatClientId(payload.client_id) && appLimitSigned
        ? { oauthAppKnowledgeLimit: payload.knowledgeLimit }
        : {}),
    };
    setContextIdentity({ orgId, userId });
    // What the token may reach: the reader check holds this request's reads to it, as the AI backend does.
    setContextKnowledgeLimit(payload.knowledgeLimit);
    // The web app's client name lets an agent run wait for a person to approve a tool call.
    // An OAuth or personal access token is a program, not the web app, so it can't claim it.
    if (
      String(req.headers[CLIENT_NAME_HEADER] ?? '').toLowerCase() ===
      WEB_CLIENT_NAME
    ) {
      req.headers[CLIENT_NAME_HEADER] = TOKEN_CLIENT_NAME;
    }

    this.logger.debug('OAuth user authenticated', {
      userId,
      orgId,
      clientId: payload.client_id,
      scopes: tokenScopes,
    });
  }

  scopedTokenValidator = (scope: string, audience?: string): RequestHandler => {
    // A named const, so the route inventory lists it as `scopedTokenValidator`; an arrow keeps `this`.
    const scopedTokenValidator = async (
      req: AuthenticatedServiceRequest,
      _res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        const token = this.extractToken(req);

        if (!token) {
          throw authRefusal(
            new UnauthorizedError('No token provided'),
            'no_token',
          );
        }

        const decoded = await this.tokenService
          .verifyScopedToken(token, scope, audience)
          .catch((error: unknown) => {
            if (!(error instanceof UnauthorizedError)) throw error;
            const { cause } = error as { cause?: unknown };
            throw authRefusal(
              error,
              cause instanceof jwt.TokenExpiredError
                ? 'token_expired'
                : 'token_invalid',
            );
          });
        req.tokenPayload = decoded;
        req.verifiedToken = token;

        const userId = decoded?.userId as string | undefined;
        const orgId = decoded?.orgId as string | undefined;
        setContextIdentity({ orgId, userId });

        this.logger.debug('Scoped token verified', { scope });

        if (
          userId &&
          orgId &&
          (scope === TokenScopes.PASSWORD_RESET ||
            scope === TokenScopes.VALIDATE_EMAIL)
        ) {
          // A failed lookup propagates to next(error): treating it as no password
          // change would let a used reset link through.
          const userActivity: Pick<ActivityDto, 'createdAt'> | null =
            await this.asVerified(orgId, userId, 'scoped_jwt', () =>
              getActivityRepository().latestPasswordChange(userId, orgId),
            );

          if (userActivity) {
            const tokenIssuedAt = decoded.iat ? decoded.iat * 1000 : 0;
            const activityTimestamp = userActivity.createdAt?.getTime() || 0;
            if (activityTimestamp > tokenIssuedAt) {
              throw authRefusal(
                new UnauthorizedError(
                  scope === TokenScopes.VALIDATE_EMAIL
                    ? 'This email link was already used or has expired. Sign in, and if your email address has not changed, ask for the change again from your profile.'
                    : 'Password reset link expired, please request for a new link',
                ),
                'link_used',
              );
            }
          }
        }

        // A lookup error propagates: a removed account's link must not work while it fails.
        if (userId && orgId && scope === TokenScopes.PASSWORD_RESET) {
          const refusal = await this.asVerified(
            orgId,
            userId,
            'scoped_jwt',
            async () =>
              resetLinkRefusal(
                await getUserRepository().getLive(orgId, userId),
                userId,
                decoded.iat as number | undefined,
              ),
          );
          if (refusal) {
            throw authRefusal(
              new UnauthorizedError(
                'Password reset link expired, please request for a new link',
              ),
              refusal,
            );
          }
        }

        this.logger.debug('Scoped service token authenticated', {
          scope,
          audience: decoded.aud as unknown,
          workerId: decoded.workerId as unknown,
        });
        // Pre-org flows (login lookups, mail) mint scoped tokens without an orgId; they stay unbound.
        if (orgId) {
          runWithOrgContext(
            makeOrgContext({
              orgId,
              userId: userId || null,
              kind: 'service',
              source: 'scoped_jwt',
            }),
            next,
          );
        } else {
          next();
        }
      } catch (error) {
        const event = AUDITED_SCOPES[scope];
        if (event) auditAuthRefusal(event, error);
        next(error);
      }
    };
    return scopedTokenValidator;
  };

  extractToken(req: Request): string | null {
    const authHeader = req.headers.authorization;
    if (!authHeader) return null;

    const [bearer, token] = authHeader.split(' ');
    if (bearer !== 'Bearer' || !token) return null;

    // Personal access tokens and service tokens carry a display-only prefix
    // ahead of the underlying JWT. Strip it here, at the single entry point,
    // so the token-type peek in authenticate() and every downstream verifier
    // see a bare JWT — every other token type never has a prefix, so this is
    // a no-op for them.
    const bare = stripTokenDisplayPrefix(token);
    if (bare === token) return token;
    // Normalise the header too, not just the return value. Several controllers
    // forward req.headers.authorization verbatim to the Python services, which
    // have no notion of the prefix and fail JWT decode on it. Rewriting it here
    // keeps every downstream consumer on a bare JWT.
    req.headers.authorization = `Bearer ${bare}`;
    return bare;
  }
}
