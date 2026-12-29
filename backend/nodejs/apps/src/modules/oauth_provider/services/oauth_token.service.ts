import {
  carriesIngestScope,
  INGEST_SCOPE_REFUSAL_MESSAGE,
} from '../../../libs/utils/ingest-scope';
import type { IngestAllowance } from '../../../libs/middlewares/ingest-token';
import { injectable, inject } from 'inversify';
import jwt, { Algorithm, Secret } from 'jsonwebtoken';
import { randomUUID } from 'crypto';
import { Logger } from '../../../libs/services/logger.service';
import {
  forOrg,
  getCurrentOrgId,
  inAccountOrg,
  makeOrgContext,
  runWithOrgContext,
} from '../../../libs/context/orgContext';
import { docStore } from '../../../libs/repositories/store-select';
import {
  AgentRegistrationStatus,
  getOAuthTokenRepository,
  REFRESH_ROTATED,
  REFRESH_REUSE_DETECTED,
  type AccessTokenDto,
  type RefreshTokenDto,
} from '../../../libs/repositories/oauth-token';
import {
  getOAuthAppRepository,
  NO_APP_CREATOR,
  type OAuthAppDto,
} from '../../../libs/repositories/oauth-app';
import { getIdentityLookup } from '../../../libs/repositories/identity-lookup';
import { idOf } from '../../../libs/repositories/ids';
import {
  isKnowledgeLimitWithin,
  readStoredKnowledgeLimit,
  toKnowledgeLimit,
} from '../types/knowledge_limit';
import {
  InvalidGrantError,
  InvalidTokenError,
  ExpiredTokenError,
  InvalidScopeError,
  InvalidTargetError,
} from '../../../libs/errors/oauth.errors';
import {
  APP_WORKSPACE_MISMATCH_MESSAGE,
  isAppUsableInOrg,
  isInstanceApp,
} from './oauth.app.service';
import {
  OAuthTokenPayload,
  GeneratedTokens,
  KnowledgeLimit,
  GenerateTokensOptions,
  IntrospectResponse,
  TokenListItem,
} from '../types/oauth.types';
import { ServiceUnavailableError } from '../../../libs/errors/http.errors';
import { JwtConfig, getJwtKeyFromConfig } from '../../../libs/utils/jwtConfig';
import {
  FIRST_PARTY_DEVICE_CLIENT_ID,
  hasEditableKnowledgeLimit,
  PAT_APP_CLIENT_ID_PREFIX,
  SERVICE_TOKEN_APP_CLIENT_ID_PREFIX,
  stripTokenDisplayPrefix,
} from '../constants/constants';
import {
  ASSERTION_TTL_SECONDS,
  ASSERTION_TYP,
  REGISTRATION_ID_PREFIX,
} from '../constants/agent-auth.constants';
import { parseScopeString } from './scope.validator.service';
import { hashOpaqueToken } from '../../../libs/repositories/oauth-token/token-hash';
import { isValidId, newObjectId } from '../../../libs/repositories/ids';

/**
 * A grant is covered only when it asks for something and every requested
 * scope is still allowed. An empty list must not count: Array.every is
 * true for [], which would leave a scopeless token in place.
 */
export function isGrantCoveredBy(
  scopes: readonly string[],
  allowedScopes: readonly string[] | null | undefined,
): boolean {
  if (scopes.length === 0 || allowedScopes == null) {
    return false;
  }
  return scopes.every((scope) => allowedScopes.includes(scope));
}

/** `jwt.verify` throws the parser's SyntaxError, not its own error, for a payload that is not JSON. */
const isMalformedToken = (error: unknown): boolean =>
  error instanceof jwt.JsonWebTokenError || error instanceof SyntaxError;

/** What the personal-token views show; callers that need more pass their own. */
const DEFAULT_TOKEN_LIST_LIMIT = 100;

/** Runs the route's question under the organisation of the verified token, whose settings answer it. */
const asOrgOfToken = (
  orgId: string | undefined,
  ask: IngestAllowance,
): Promise<boolean> =>
  orgId
    ? runWithOrgContext(
        makeOrgContext({
          orgId,
          userId: null,
          kind: 'user',
          source: 'oauth',
        }),
        ask,
      )
    : ask();

/** How long after an app was saved a change of its account may still be revoking tokens, or being taken back. */
const ACCOUNT_CHANGE_SETTLES_MS = 60_000;

@injectable()
export class OAuthTokenService {
  private algorithm: Algorithm;
  private signingKey: Secret;
  private verifyKey: Secret;
  private keyId?: string;

  constructor(
    @inject('Logger') private logger: Logger,
    @inject('JwtConfig') private jwtConfig: JwtConfig,
    @inject('OAUTH_ISSUER') private issuer: string,
  ) {
    const keyConfig = getJwtKeyFromConfig(jwtConfig);
    this.algorithm = keyConfig.algorithm;
    this.signingKey = keyConfig.signingKey;
    this.verifyKey = keyConfig.verifyKey;
    this.keyId = keyConfig.keyId;
  }

  getAlgorithm(): Algorithm {
    return this.algorithm;
  }

  getKeyId(): string | undefined {
    return this.keyId;
  }

  getPublicKey(): string | undefined {
    return this.jwtConfig.publicKey;
  }

  /**
   * Generate access and refresh tokens
   */
  async generateTokens(
    app: OAuthAppDto,
    userId: string | null,
    orgId: string,
    scopes: string[],
    includeRefreshToken: boolean = true,
    fullName?: string,
    accountType?: string,
    opts?: GenerateTokensOptions,
  ): Promise<GeneratedTokens> {
    if (scopes.length === 0) {
      throw new InvalidScopeError('A token must carry at least one scope');
    }

    const jti = randomUUID();
    const now = Math.floor(Date.now() / 1000);
    // An instance app, or one no person created, acts as nobody: its tokens name no creator
    // (a dynamic client stored before NO_APP_CREATOR existed still holds a borrowed user).
    const actsAs = app.tokenIdentityUserId ?? app.createdBy;
    const creatorClaim =
      isInstanceApp(app) || actsAs === NO_APP_CREATOR
        ? {}
        : { createdBy: actsAs };
    // A personal access token names its own limit, and a user grant carries
    // the one its user agreed to. Every other token takes its app's.
    const knowledgeLimit =
      opts?.knowledgeLimit ??
      (opts?.grantedKnowledgeLimit === undefined
        ? toKnowledgeLimit(app.knowledgeLimit)
        : toKnowledgeLimit(opts.grantedKnowledgeLimit));
    const accessTokenLifetime =
      opts?.accessTokenLifetimeOverrideSeconds ?? app.accessTokenLifetime;

    // Generate access token
    const accessTokenPayload: OAuthTokenPayload = {
      userId: userId || app.clientId,
      orgId,
      iss: this.issuer,
      exp: now + accessTokenLifetime,
      iat: now,
      jti,
      scope: scopes.join(' '),
      client_id: app.clientId,
      tokenType: 'oauth',
      fullName,
      accountType,
      // The identity a client_credentials token acts as: the app's chosen one
      // when it has been pointed at a service account, its creator otherwise.
      // The Python services read this claim to decide whose documents a
      // request may reach, so it has to carry the answer rather than the
      // creator — baking the creator in and resolving it only in Node would
      // leave search and the connectors acting as the person while the Node
      // routes acted as the service account.
      //
      // Changing an app's identity revokes its outstanding tokens, so none
      // minted under the previous answer survives to be honoured.
      ...creatorClaim,
      // Only on a token with no caller of its own whose identity is the app's
      // chosen service account, so a reader can tell it from a person: an app
      // that falls back to its creator, or a user grant, never carries it.
      ...(!userId && app.tokenIdentityUserId && 'createdBy' in creatorClaim
        ? { actsAsServiceAccount: true as const }
        : {}),
      knowledgeLimit,
      ...(opts?.audience === undefined ? {} : { aud: opts.audience }),
      ...(opts?.agentRegistrationId
        ? { agent_registration_id: opts.agentRegistrationId }
        : {}),
    };

    // A delegated token speaks as the person named in `userId`, so every
    // claim that answers "who is this" has to agree on that person. Only
    // `act` dissents, and it is the one claim nothing authorises on.
    //
    // `createdBy` is overwritten rather than left as the app's identity
    // because what it carries by default — whichever administrator first
    // minted a service token for this org — is both wrong and dangerous here.
    // Today it is inert: Python substitutes it into `userId` only when
    // `userId === client_id` (`app/api/middlewares/auth.py:129`), which a
    // delegated token never satisfies. Leaving an administrator's id on a
    // token that acts as a member would make that guard the only thing
    // standing between delegation and silent privilege escalation.
    if (opts?.actorUserId !== undefined) {
      accessTokenPayload.act = { sub: opts.actorUserId };
      accessTokenPayload.createdBy = opts.actorUserId;
    }

    const signOptions: jwt.SignOptions = { algorithm: this.algorithm };
    if (this.keyId) {
      signOptions.keyid = this.keyId;
    }
    const accessToken = jwt.sign(
      accessTokenPayload,
      this.signingKey,
      signOptions,
    );

    // A refresh token if requested and user is present.
    //
    // Never for a delegated token, whatever the caller asked for. Its whole
    // safety argument is that it lasts minutes, and a refresh token would
    // turn it into a standing right to be that person — renewable long after
    // the allow-list entry behind it was withdrawn. The check belongs here
    // rather than at the call site so no future caller can opt back into it.
    const refreshScopes = opts?.refreshScopes ?? scopes;
    const issuesRefresh =
      includeRefreshToken &&
      opts?.actorUserId === undefined &&
      refreshScopes.includes('offline_access');
    // Kept with both tokens, so a replayed refresh token ends its own sign-in and no other.
    const signInId = issuesRefresh
      ? (opts?.signInId ?? newObjectId())
      : undefined;

    // Store access token hash for revocation lookup
    const accessTokenHash = this.hashToken(accessToken);
    const storedAccessToken = await getOAuthTokenRepository().issueAccess({
      tokenHash: accessTokenHash,
      clientId: app.clientId,
      userId: userId || undefined,
      orgId,
      scopes,
      expiresAt: new Date((now + accessTokenLifetime) * 1000),
      name: opts?.name,
      actorUserId: opts?.actorUserId,
      knowledgeLimit,
      ...(userId && signInId !== undefined ? { signInId } : {}),
    });

    const result: GeneratedTokens = {
      accessToken,
      jti,
      accessTokenId: storedAccessToken._id,
      tokenType: 'Bearer',
      expiresIn: accessTokenLifetime,
      scope: scopes.join(' '),
    };

    if (issuesRefresh && userId) {
      const refreshJti = randomUUID();
      const refreshTokenPayload: OAuthTokenPayload = {
        userId: userId,
        orgId,
        iss: this.issuer,
        exp: now + app.refreshTokenLifetime,
        iat: now,
        jti: refreshJti,
        scope: refreshScopes.join(' '),
        client_id: app.clientId,
        tokenType: 'oauth',
        isRefreshToken: true,
        fullName,
        accountType,
        // Same resolved identity as the access token above.
        ...creatorClaim,
        // Kept in the signed token, so a refresh keeps the audience with nothing stored.
        ...(opts?.audience === undefined ? {} : { resource: opts.audience }),
      };

      const refreshToken = jwt.sign(
        refreshTokenPayload,
        this.signingKey,
        signOptions,
      );

      // Store refresh token
      const refreshTokenHash = this.hashToken(refreshToken);
      await getOAuthTokenRepository().issueRefresh({
        tokenHash: refreshTokenHash,
        clientId: app.clientId,
        userId,
        orgId,
        scopes: refreshScopes,
        signInId,
        expiresAt: new Date((now + app.refreshTokenLifetime) * 1000),
        // Stored as null when there is none, so a refresh can tell "no
        // limit" from a token issued before the limit was stored here.
        knowledgeLimit: knowledgeLimit ?? null,
      });

      result.refreshToken = refreshToken;
    }

    if (opts?.recheckAppScopes) {
      await this.revokeIfAppChanged(
        app.clientId,
        app.clientSecretEncrypted,
        app.tokenIdentityUserId,
        [...new Set([...scopes, ...refreshScopes])],
        // A personal access token's own limit is not the app's to change.
        opts.knowledgeLimit === undefined ? { knowledgeLimit } : undefined,
        result,
      );
    }

    this.logger.info('OAuth tokens generated', {
      client_id: app.clientId,
      target_user_id: userId,
      scopes,
      refresh_issued: !!result.refreshToken,
    });

    return result;
  }

  /**
   * updateApp saves a reduced scope list or a narrowed knowledge limit and
   * then revokes the app's tokens. A grant that read the app before that save
   * can insert its tokens after the revocation. Reading the app again after
   * the insert closes the gap: if this read still sees the old values, the
   * save and its revocation come later and catch these tokens; if it sees the
   * new ones, they are revoked here. A limit that only widened keeps the
   * tokens, which reach no more than the user agreed to. A rotated client
   * secret revokes every token the same way: a grant that read the old
   * secret must not keep tokens stored after the rotation's revocation. So
   * does pointing the app at another service account, or taking it off one.
   */
  private async revokeIfAppChanged(
    clientId: string,
    secretAtGrant: string | undefined,
    identityAtGrant: string | undefined,
    scopes: string[],
    signed: { knowledgeLimit: KnowledgeLimit | undefined } | undefined,
    tokens: GeneratedTokens,
  ): Promise<void> {
    const current =
      await getOAuthAppRepository().findLiveAllowedScopes(clientId);
    if (
      current &&
      current.clientSecretEncrypted === secretAtGrant &&
      idOf(current.tokenIdentityUserId ?? '') === idOf(identityAtGrant ?? '') &&
      isGrantCoveredBy(scopes, current.allowedScopes) &&
      (signed === undefined ||
        isKnowledgeLimitWithin(signed.knowledgeLimit, current.knowledgeLimit))
    ) {
      return;
    }

    await getOAuthTokenRepository().revokeIssued(
      this.hashToken(tokens.accessToken),
      tokens.refreshToken ? this.hashToken(tokens.refreshToken) : undefined,
    );
    throw new InvalidGrantError(
      "The application's permissions changed during sign-in. Sign in again.",
    );
  }

  /**
   * Whether the app was pointed at another service account after this token was
   * issued. That change revokes the app's tokens, but the revocation can fail,
   * or the process stop before it runs. The claim says which account the app
   * acted as, so such a token is refused with nothing left over to finish.
   *
   * Only an app that has an account now: without one, a different claim may
   * just mean that the app passed to a new owner, which ends no sign-in.
   */
  private async predatesAccountChange(
    payload: OAuthTokenPayload,
  ): Promise<boolean> {
    const { client_id: clientId, createdBy } = payload;
    if (
      typeof createdBy !== 'string' ||
      typeof clientId !== 'string' ||
      clientId.startsWith(PAT_APP_CLIENT_ID_PREFIX) ||
      clientId.startsWith(SERVICE_TOKEN_APP_CLIENT_ID_PREFIX)
    ) {
      return false;
    }
    const app = await getOAuthAppRepository().findLiveIdentity(clientId);
    const account = app?.tokenIdentityUserId;
    return Boolean(account) && idOf(account) !== createdBy;
  }

  /**
   * Verify access token
   */
  /**
   * Revoke every live delegated token obtained by one service account.
   *
   * Delegated tokens are stored against the person they speak as, so the
   * ordinary "revoke everything this user holds" sweep cannot see them. They
   * expire in minutes on their own, but disabling or deleting a service
   * account is a decision that should take effect at once rather than after a
   * final few minutes of it still acting as people.
   */
  async revokeDelegatedTokensForActor(
    actorUserId: string,
    revokedBy?: string,
    reason = 'The service account behind this token was switched off',
  ): Promise<number> {
    return getOAuthTokenRepository().revokeDelegatedForActor(
      actorUserId,
      revokedBy,
      reason,
    );
  }

  /**
   * The identity assertion of an agent registration: a JWT only this service
   * verifies, signed with the key access tokens use. `typ` keeps it from
   * being read as an access token or the reverse.
   */
  signAgentAssertion(
    registrationId: string,
    orgId: string,
  ): {
    assertion: string;
    expiresAt: Date;
  } {
    const now = Math.floor(Date.now() / 1000);
    const exp = now + ASSERTION_TTL_SECONDS;
    const assertion = jwt.sign(
      {
        iss: this.issuer,
        aud: this.issuer,
        sub: registrationId,
        // The org that holds the registration: the grant and a revocation, which have no session, run as it.
        orgId,
        jti: randomUUID(),
        iat: now,
        exp,
      },
      this.signingKey,
      {
        algorithm: this.algorithm,
        header: { alg: this.algorithm, typ: ASSERTION_TYP },
        ...(this.keyId ? { keyid: this.keyId } : {}),
      },
    );
    return { assertion, expiresAt: new Date(exp * 1000) };
  }

  /**
   * Runs `fn` as the org that holds a credential when nothing is bound yet on PostgreSQL: the org a token this service signed
   * names, or one `orgId` looks up from a store (called only then). Otherwise (an org bound, MongoDB, no org) `fn` runs as it is.
   */
  async inCredentialOrg<T>(
    orgId:
      string | null | undefined | (() => Promise<string | null | undefined>),
    fn: () => Promise<T>,
    job = 'oauth.agent',
  ): Promise<T> {
    if (docStore() !== 'postgres' || getCurrentOrgId() !== undefined)
      return fn();
    const org = typeof orgId === 'function' ? await orgId() : orgId;
    return org ? forOrg(org, job, fn) : fn();
  }

  /** False once the registration is revoked or gone; its row outlives every token it can issue. Read as the token's org. */
  private async isAgentRegistrationLive(
    registrationId: unknown,
    orgId: string,
  ): Promise<boolean> {
    if (
      typeof registrationId !== 'string' ||
      !registrationId.startsWith(REGISTRATION_ID_PREFIX)
    ) {
      return false;
    }
    const reg = await this.inCredentialOrg(orgId, () =>
      getOAuthTokenRepository().findAgentRegistrationById(
        registrationId.slice(REGISTRATION_ID_PREFIX.length),
      ),
    );
    return (
      reg?.status === AgentRegistrationStatus.CLAIMED ||
      reg?.status === AgentRegistrationStatus.CONSUMED
    );
  }

  /** The registration an assertion names, and the org it was signed for (absent on an older assertion); any defect is an invalid_grant. */
  verifyAgentAssertion(assertion: string): {
    registrationId: string;
    orgId?: string;
  } {
    try {
      const header = jwt.decode(assertion, { complete: true })?.header;
      if (header?.typ !== ASSERTION_TYP) {
        throw new InvalidGrantError('assertion has the wrong type');
      }
      const payload = jwt.verify(assertion, this.verifyKey, {
        algorithms: [this.algorithm],
        issuer: this.issuer,
        audience: this.issuer,
      }) as jwt.JwtPayload;
      if (
        typeof payload.sub !== 'string' ||
        !payload.sub.startsWith(REGISTRATION_ID_PREFIX)
      ) {
        throw new InvalidGrantError('assertion names no registration');
      }
      return {
        registrationId: payload.sub,
        ...(typeof payload.orgId === 'string' && payload.orgId !== ''
          ? { orgId: payload.orgId }
          : {}),
      };
    } catch (error) {
      if (error instanceof InvalidGrantError) throw error;
      throw new InvalidGrantError('assertion is invalid or expired');
    }
  }

  /**
   * `acceptsIngest` is what a route marked for the push scope passes
   * (`acceptsIngestToken`); without it a token carrying that scope is refused.
   */
  async verifyAccessToken(
    token: string,
    acceptsIngest?: IngestAllowance,
  ): Promise<OAuthTokenPayload> {
    try {
      // Personal access tokens and service tokens carry a display-only
      // prefix ahead of the underlying JWT so they're grep-able in
      // logs/files. Strip it before verifying/hashing — every other token
      // type never has a prefix, so this is a no-op for them.
      const rawToken = stripTokenDisplayPrefix(token);

      const payload = jwt.verify(rawToken, this.verifyKey, {
        algorithms: [this.algorithm],
      }) as OAuthTokenPayload;

      if (payload.isRefreshToken) {
        throw new InvalidTokenError('Invalid token type');
      }

      if (parseScopeString(payload.scope).length === 0) {
        throw new InvalidTokenError('Token carries no scopes');
      }

      if (
        carriesIngestScope(payload.scope) &&
        !(acceptsIngest && (await asOrgOfToken(payload.orgId, acceptsIngest)))
      ) {
        throw new InvalidTokenError(INGEST_SCOPE_REFUSAL_MESSAGE);
      }

      // Check if token is revoked
      const tokenHash = this.hashToken(rawToken);
      const storedToken = await getIdentityLookup().resolveToken(tokenHash);

      if (!storedToken) {
        throw new InvalidTokenError('Token has been revoked');
      }

      // An editable limit (a personal access token's) can change after the
      // token is signed, so the stored one is the limit. An OAuth app's token
      // keeps the limit its user agreed to, which is the one it was signed with.
      if (hasEditableKnowledgeLimit(payload.client_id)) {
        const stored = readStoredKnowledgeLimit(storedToken.knowledgeLimit);
        if (stored === 'unreadable') {
          throw new InvalidTokenError("Token's access limit could not be read");
        }
        if (stored) {
          payload.knowledgeLimit = stored;
        } else {
          delete payload.knowledgeLimit;
        }
      }

      // A registration's access tokens are not stored against it, so revoking the registration
      // (by its owner, or with the agent app) only reaches them here.
      if (
        payload.agent_registration_id !== undefined &&
        !(await this.isAgentRegistrationLive(
          payload.agent_registration_id,
          storedToken.orgId,
        ))
      ) {
        throw new InvalidTokenError('Token has been revoked');
      }

      // The app's own tokens (client_credentials) are checked where their account is resolved, in AuthMiddleware.
      if (
        payload.userId !== payload.client_id &&
        (await this.predatesAccountChange(payload))
      ) {
        throw new InvalidTokenError('Token has been revoked');
      }

      // Best-effort recency tracking for the token list UI — never blocks
      // or fails the request it's riding on.
      this.touchLastUsed(storedToken).catch((err: unknown) => {
        this.logger.warn('Failed to update token lastUsedAt', {
          error: err instanceof Error ? err.message : 'Unknown error',
        });
      });

      return { ...payload, tokenRowId: storedToken._id };
    } catch (error) {
      if (error instanceof jwt.TokenExpiredError) {
        throw new ExpiredTokenError('Access token has expired');
      }
      if (isMalformedToken(error)) {
        throw new InvalidTokenError('Invalid access token');
      }
      throw error;
    }
  }

  /**
   * Signature, type and expiry only. Refresh reuse must still see a rotated
   * row: identity lookup skips revoked tokens.
   */
  private readRefreshPayload(token: string): OAuthTokenPayload {
    try {
      const payload = jwt.verify(token, this.verifyKey, {
        algorithms: [this.algorithm],
      }) as OAuthTokenPayload;

      if (!payload.isRefreshToken) {
        throw new InvalidTokenError('Invalid token type');
      }

      return payload;
    } catch (error) {
      if (error instanceof jwt.TokenExpiredError) {
        throw new ExpiredTokenError('Refresh token has expired');
      }
      if (isMalformedToken(error)) {
        throw new InvalidTokenError('Invalid refresh token');
      }
      throw error;
    }
  }

  /**
   * Verify refresh token
   */
  async verifyRefreshToken(token: string): Promise<OAuthTokenPayload> {
    const payload = this.readRefreshPayload(token);
    const storedToken = await getIdentityLookup().resolveRefresh(
      this.hashToken(token),
    );

    if (!storedToken) {
      throw new InvalidTokenError('Refresh token has been revoked');
    }

    return payload;
  }

  /** The MCP endpoint: the one protected resource this server issues audience-bound tokens for. */
  get mcpResource(): string {
    return `${this.issuer}/mcp`;
  }

  /**
   * The audience for the RFC 8707 `resource` of a token request. A request that names none
   * gets a token without an audience, as before resource indicators were read, so clients that
   * do not send one keep working.
   */
  audienceFor(resource: string | string[] | undefined): string | undefined {
    const named = (Array.isArray(resource) ? resource : [resource]).filter(
      (r): r is string => typeof r === 'string' && r !== '',
    );
    if (named.length === 0) return undefined;
    if (named.every((r) => r.replace(/\/$/, '') === this.mcpResource)) {
      return this.mcpResource;
    }
    throw new InvalidTargetError(
      `Tokens are issued only for ${this.mcpResource}`,
    );
  }

  /**
   * Refresh tokens - rotates refresh token for security
   */
  async refreshTokens(
    app: OAuthAppDto,
    refreshToken: string,
    requestedScopes?: string[],
    requestedAudience?: string,
  ): Promise<GeneratedTokens> {
    const payload = this.readRefreshPayload(refreshToken);
    // RFC 8707 §2.2: a refresh may name the resource again, but not swap it for another.
    if (
      requestedAudience !== undefined &&
      payload.resource !== undefined &&
      requestedAudience !== payload.resource
    ) {
      throw new InvalidTargetError(
        'The refresh token was issued for another resource',
      );
    }
    const audience = payload.resource ?? requestedAudience;

    // Ends refresh tokens that an app got for another workspace before the check existed.
    if (!isAppUsableInOrg(app, payload.orgId)) {
      throw new InvalidGrantError(APP_WORKSPACE_MISMATCH_MESSAGE);
    }

    // Includes revoked rows: a token already rotated must still family-revoke.
    const tokenHash = this.hashToken(refreshToken);
    const storedToken =
      await getOAuthTokenRepository().findRefreshByHash(tokenHash);

    if (!storedToken) {
      throw new InvalidTokenError('Refresh token not found');
    }

    if (storedToken.clientId !== app.clientId) {
      this.logger.warn('Refresh token presented by a different client', {
        issued_to: storedToken.clientId,
        presented_by: app.clientId,
        user_id: storedToken.userId,
      });
      throw new InvalidGrantError(
        'Refresh token was not issued to this client',
      );
    }

    // The token endpoint has no session: the stored token's own writes run as the org it names (bound already on PostgreSQL).
    const asTokenOrg = <T>(fn: () => Promise<T>): Promise<T> =>
      inAccountOrg(storedToken.orgId, storedToken.userId, 'oauth.token', fn);

    if (this.isRotatedRefreshReplay(storedToken)) {
      await asTokenOrg(() => this.rejectRefreshReplay(storedToken));
    }

    if (storedToken.isRevoked) {
      throw new InvalidTokenError('Refresh token has been revoked');
    }

    // Before rotation, from the app as read for this request: see predatesAccountChange.
    if (
      app.tokenIdentityUserId &&
      typeof payload.createdBy === 'string' &&
      payload.createdBy !== idOf(app.tokenIdentityUserId)
    ) {
      // The change may still be putting the old account back (its revocation failed), and `invalid_grant` makes a
      // client throw away a token that then works again. The row is not revoked, so it is not known to have ended.
      if (
        Date.now() - new Date(app.updatedAt).getTime() <
        ACCOUNT_CHANGE_SETTLES_MS
      ) {
        throw new ServiceUnavailableError(
          'The application is being changed. Try again in a minute.',
        );
      }
      throw new InvalidGrantError(
        'The application acts as another account now. Sign in again.',
      );
    }

    // What the grant still carries: the app may have lost scopes since.
    const grantedScopes = storedToken.scopes.filter((s) =>
      app.allowedScopes.includes(s),
    );
    // The access token can ask for less, never for more; the new refresh token keeps the grant's.
    const scopes =
      requestedScopes && requestedScopes.length > 0
        ? requestedScopes.filter((s) => grantedScopes.includes(s))
        : grantedScopes;
    if (scopes.length === 0) {
      // Before rotation: a refresh that no longer overlaps the app must not
      // burn the client's still-valid refresh token.
      throw new InvalidScopeError(
        'None of the granted scopes are still allowed for this application',
      );
    }

    // Revoke old refresh token (rotation), atomically: of two refreshes
    // presenting the same token only one rotates it; the other has lost the
    // token and must not be issued a second pair.
    const repo = getOAuthTokenRepository();
    if (!(await asTokenOrg(() => repo.rotateRefresh(storedToken._id)))) {
      await asTokenOrg(() => this.rejectRefreshReplay(storedToken));
    }

    // Generate new tokens
    const newTokens = await this.generateTokens(
      app,
      payload.userId,
      payload.orgId,
      scopes,
      true, // Include new refresh token
      payload.fullName,
      payload.accountType,
      // The limit the user agreed to, not the app's: an app whose limit has
      // widened since reaches the new items once its user connects again.
      // A token stored without one takes the app's, which updateApp keeps
      // from widening under it.
      {
        recheckAppScopes: true,
        grantedKnowledgeLimit: storedToken.knowledgeLimit,
        audience,
        refreshScopes: grantedScopes,
        signInId: this.signInOf(storedToken),
      },
    );

    // A replay that ran while this pair was being minted left a flag; take
    // the new tokens back so the thief does not keep the winner's grant.
    const afterMint = await repo.findRefreshByHash(tokenHash);
    if (afterMint?.revokedReason === REFRESH_REUSE_DETECTED) {
      await repo.revokeIssued(
        this.hashToken(newTokens.accessToken),
        newTokens.refreshToken
          ? this.hashToken(newTokens.refreshToken)
          : undefined,
      );
      await this.endSignIn(storedToken);
      throw new InvalidGrantError('Refresh token has already been used');
    }

    this.logger.info('Tokens refreshed', {
      client_id: app.clientId,
      user_id: payload.userId,
      rotation_count: storedToken.rotationCount + 1,
    });

    return newTokens;
  }

  /** Rotation (or a reuse flag) — not a user revoke, which must not kill a later grant. */
  private isRotatedRefreshReplay(token: RefreshTokenDto): boolean {
    return (
      token.isRevoked &&
      (token.revokedReason === REFRESH_ROTATED ||
        token.revokedReason === REFRESH_REUSE_DETECTED)
    );
  }

  /** The sign-in a refresh token belongs to; undefined for one issued before sign-ins were told apart. */
  private signInOf(token: RefreshTokenDto): string | undefined {
    const id = token.previousTokenHash;
    return id !== undefined && isValidId(id) ? id : undefined;
  }

  /**
   * Revokes every token of the sign-in a replayed refresh token belongs to. One that does not say which it is may
   * belong to any of them, so then all the user's sign-ins with that client end.
   */
  private async endSignIn(token: RefreshTokenDto): Promise<void> {
    const signIn = this.signInOf(token);
    const repo = getOAuthTokenRepository();
    if (signIn === undefined) {
      await repo.revokeAllForClientUserBecause(
        token.clientId,
        token.userId,
        REFRESH_REUSE_DETECTED,
      );
      return;
    }
    await repo.revokeSignInBecause(
      token.clientId,
      token.userId,
      signIn,
      REFRESH_REUSE_DETECTED,
    );
  }

  /**
   * A used refresh token presented again: revoke the grant (RFC 6819) and
   * refuse. Flag first so a winner still minting sees the replay after it
   * inserts its pair.
   */
  private async rejectRefreshReplay(token: RefreshTokenDto): Promise<never> {
    this.logger.warn(
      'Refresh token reuse detected. Revoking the tokens of its sign-in',
      { client_id: token.clientId, user_id: token.userId },
    );
    await getOAuthTokenRepository().flagRefreshReplayed(token._id);
    await this.endSignIn(token);
    throw new InvalidGrantError('Refresh token has already been used');
  }

  /**
   * Revoke token
   * @see RFC 7009 - OAuth 2.0 Token Revocation
   * @param token The token to revoke
   * @param clientId The client_id making the request (for ownership verification)
   * @param tokenType Optional hint about the token type
   */
  async revokeToken(
    token: string,
    clientId: string,
    tokenType?: 'access_token' | 'refresh_token',
  ): Promise<boolean> {
    const tokenHash = this.hashToken(token);
    const repo = getOAuthTokenRepository();

    // RFC 7009: The authorization server validates...that the token was issued to the client
    // We include clientId in the query to ensure the token belongs to this client

    const revokeAccess = async (): Promise<boolean> => {
      if (
        !(await this.inHolderOrg(tokenHash, 'access', () =>
          repo.revokeAccessByHash(tokenHash, clientId),
        ))
      ) {
        return false;
      }
      this.logger.info('Access token revoked', { client_id: clientId });
      return true;
    };
    const revokeRefresh = async (): Promise<boolean> => {
      if (
        !(await this.inHolderOrg(tokenHash, 'refresh', () =>
          repo.revokeRefreshByHash(tokenHash, clientId),
        ))
      ) {
        return false;
      }
      this.logger.info('Refresh token revoked', { client_id: clientId });
      return true;
    };

    // RFC 7009 §2.1: the hint only orders the lookup; a wrong hint must still revoke.
    return tokenType === 'refresh_token'
      ? (await revokeRefresh()) || (await revokeAccess())
      : (await revokeAccess()) || (await revokeRefresh());
  }

  /**
   * The revocation endpoint has no session: on PostgreSQL the revoke runs as the org that holds the live token. An org already
   * bound is kept, and an unknown token runs as before (it revokes nothing).
   */
  private inHolderOrg(
    tokenHash: string,
    kind: 'access' | 'refresh',
    revoke: () => Promise<boolean>,
  ): Promise<boolean> {
    return this.inCredentialOrg(
      async () => {
        const lookup = getIdentityLookup();
        const held =
          kind === 'access'
            ? await lookup.resolveToken(tokenHash)
            : await lookup.resolveRefresh(tokenHash);
        return held?.orgId;
      },
      revoke,
      'oauth.revoke',
    );
  }

  /**
   * RFC 7009 for the agent flow, where the token is the only credential (no client_id): an identity assertion, or an access token
   * issued under a registration, revokes that registration (and the access token itself). False for any other token.
   */
  async revokeAgentToken(token: string): Promise<boolean> {
    const repo = getOAuthTokenRepository();
    let registrationId: string | undefined;
    let orgId: string | undefined;
    try {
      ({ registrationId, orgId } = this.verifyAgentAssertion(token));
    } catch {
      // not an assertion: it may still be an access token
    }
    let accessClient: string | undefined;
    if (!registrationId) {
      try {
        // RFC 7009 revokes any token the holder has, expired ones included; the signature still has to be ours.
        const payload = jwt.verify(token, this.verifyKey, {
          algorithms: [this.algorithm],
          ignoreExpiration: true,
        }) as OAuthTokenPayload;
        if (typeof payload.agent_registration_id !== 'string') return false;
        registrationId = payload.agent_registration_id;
        accessClient = payload.client_id;
        orgId = payload.orgId;
      } catch {
        return false;
      }
    }
    if (!registrationId.startsWith(REGISTRATION_ID_PREFIX)) return false;
    const id = registrationId.slice(REGISTRATION_ID_PREFIX.length);
    // No session here: the revoke runs as the org the signed token names (an older assertion names none and runs as before).
    await this.inCredentialOrg(orgId, async () => {
      if (accessClient) {
        await repo.revokeAccessByHash(this.hashToken(token), accessClient);
      }
      await repo.revokeAgentRegistration(id);
    });
    this.logger.info('Agent registration revoked by token', {
      registration_id: registrationId,
    });
    return true;
  }

  /**
   * Revoke all tokens for an app
   */
  async revokeAllTokensForApp(clientId: string): Promise<void> {
    await getOAuthTokenRepository().revokeAllForClient(clientId);
    // The agent app's assertions would mint fresh tokens, so they go with it.
    if (clientId === FIRST_PARTY_DEVICE_CLIENT_ID) {
      await getOAuthTokenRepository().revokeAllAgentRegistrations();
    }

    this.logger.info('All tokens revoked for app', { client_id: clientId });
  }

  /**
   * Revoke the app's refresh tokens stored before they kept the user's
   * knowledge limit. A refresh gives those the app's current limit, so they
   * cannot outlive a widening of it. Their access tokens keep the limit they
   * were signed with and run out on their own.
   */
  async revokeRefreshTokensWithoutKnowledgeLimit(
    clientId: string,
  ): Promise<void> {
    await getOAuthTokenRepository().revokeRefreshWithoutKnowledgeLimit(
      clientId,
    );

    this.logger.info('Refresh tokens without a stored limit revoked', {
      client_id: clientId,
    });
  }

  /**
   * Revoke all tokens for a user in an app
   */
  /**
   * Revoke every token held by a user, under every client.
   *
   * The per-client version below is for "this app no longer speaks for you".
   * This one is for "this identity is gone", where leaving a credential alive
   * because it was issued by a different client would defeat the point.
   */
  async revokeEveryTokenForUser(
    userId: string,
    reason?: string,
  ): Promise<void> {
    await getOAuthTokenRepository().revokeAllForUser(userId, reason);
    await getOAuthTokenRepository().revokeAgentRegistrationsForUser(userId);
  }

  async revokeAllTokensForUser(
    clientId: string,
    userId: string,
  ): Promise<void> {
    await getOAuthTokenRepository().revokeAllForClientUser(clientId, userId);
    if (clientId === FIRST_PARTY_DEVICE_CLIENT_ID) {
      await getOAuthTokenRepository().revokeAgentRegistrationsForUser(userId);
    }

    this.logger.info('All tokens revoked for user in app', {
      client_id: clientId,
      target_user_id: userId,
    });
  }

  /**
   * Token introspection (RFC 7662)
   * @see https://datatracker.ietf.org/doc/html/rfc7662
   * @param token The token to introspect
   * @param clientId The client_id making the request (for ownership verification)
   */
  async introspectToken(
    token: string,
    clientId: string,
  ): Promise<IntrospectResponse> {
    let payload: OAuthTokenPayload;
    try {
      payload = jwt.verify(token, this.verifyKey, {
        algorithms: [this.algorithm],
      }) as OAuthTokenPayload;
    } catch {
      // RFC 7662 2.2: a token that does not verify (malformed, expired, another key) is inactive.
      return { active: false };
    }
    // A store read that fails throws: RFC 7662 2.3, the caller is answered an error, not an inactive token.
    if (parseScopeString(payload.scope).length === 0) {
      return { active: false };
    }
    const tokenHash = this.hashToken(token);

    // RFC 7662: Validate that the token was issued to the requesting client
    // Or the requesting client is authorized to introspect tokens (resource server)
    // For now, we only allow the token's client to introspect it
    if (payload.client_id !== clientId) {
      // Return inactive rather than error to prevent information disclosure
      return { active: false };
    }

    // Check revocation
    const storedToken = !payload.isRefreshToken
      ? await getIdentityLookup().resolveToken(tokenHash)
      : await getIdentityLookup().resolveRefresh(tokenHash);

    if (!storedToken) {
      return { active: false };
    }

    // Same rule as verifyAccessToken: revoking a registration does not touch its tokens' rows.
    if (
      payload.agent_registration_id !== undefined &&
      !(await this.isAgentRegistrationLive(
        payload.agent_registration_id,
        storedToken.orgId,
      ))
    ) {
      return { active: false };
    }

    if (await this.predatesAccountChange(payload)) {
      return { active: false };
    }

    // Build introspection response per RFC 7662
    const response: IntrospectResponse = {
      active: true,
      scope: payload.scope,
      client_id: payload.client_id,
      token_type: !payload.isRefreshToken ? 'Bearer' : 'refresh_token',
      exp: payload.exp,
      iat: payload.iat,
      user_id: payload.userId,
      iss: payload.iss,
      jti: payload.jti,
    };

    // RFC 7662: Add username if available (for user tokens)
    if (storedToken.userId) {
      response.username = storedToken.userId;
    }

    return response;
  }

  /**
   * List active tokens for an app
   */
  async listTokensForApp(clientId: string): Promise<TokenListItem[]> {
    const { access: accessTokens, refresh: refreshTokens } =
      await getOAuthTokenRepository().listLiveForClient(clientId, 100);

    const tokens: TokenListItem[] = [
      ...accessTokens.map((t) => ({
        id: t._id,
        tokenType: 'access' as const,
        userId: t.userId,
        scopes: t.scopes,
        createdAt: t.createdAt,
        expiresAt: t.expiresAt,
        isRevoked: t.isRevoked,
        name: t.name,
        lastUsedAt: t.lastUsedAt,
      })),
      ...refreshTokens.map((t) => ({
        id: t._id,
        tokenType: 'refresh' as const,
        userId: t.userId,
        scopes: t.scopes,
        createdAt: t.createdAt,
        expiresAt: t.expiresAt,
        isRevoked: t.isRevoked,
      })),
    ];

    return tokens.sort((a, b) => b.createdAt.getTime() - a.createdAt.getTime());
  }

  /**
   * List a single user's active access tokens for a client — the
   * per-user counterpart to {@link listTokensForApp}, used by the
   * personal access token list view.
   *
   * `limit` exists because the answer is read for different reasons. A person
   * glancing at their own tokens is well served by the most recent hundred;
   * an administrator looking at a service account is trying to find every
   * credential it holds in order to revoke them, and a token they cannot see
   * is one they cannot revoke.
   */
  /** How many active access tokens a user holds for a client. */
  async countActiveAccessTokensForUser(
    clientId: string,
    userId: string,
  ): Promise<number> {
    return getOAuthTokenRepository().countLiveAccessForUser(clientId, userId);
  }

  async listAccessTokensForUser(
    clientId: string,
    userId: string,
    limit: number = DEFAULT_TOKEN_LIST_LIMIT,
  ): Promise<TokenListItem[]> {
    const tokens = await getOAuthTokenRepository().listLiveAccessForUser(
      clientId,
      userId,
      limit,
    );

    // A caller that hits the ceiling is being shown less than it asked for,
    // and for a revocation screen that means credentials nobody can see to
    // revoke. Saying so is the difference between a cap and a silent one.
    if (tokens.length === limit) {
      this.logger.warn(
        'Token list reached its limit; older tokens are not shown',
        { client_id: clientId, target_user_id: userId, limit },
      );
    }

    return tokens.map((t) => ({
      id: t._id,
      tokenType: 'access' as const,
      userId: t.userId,
      scopes: t.scopes,
      createdAt: t.createdAt,
      expiresAt: t.expiresAt,
      isRevoked: t.isRevoked,
      name: t.name,
      lastUsedAt: t.lastUsedAt,
      knowledgeLimit: toKnowledgeLimit(t.knowledgeLimit),
    }));
  }

  /**
   * List a client's unexpired access tokens (live, or revoked because their
   * owner was removed) with real pagination — unlike
   * {@link listTokensForApp}, which caps at a fixed 100 rows. Used for
   * org-admin PAT listing, where silently dropping tokens past the
   * hundredth would defeat the point of a complete-visibility view.
   */
  async listAccessTokensForClientPaginated(
    clientId: string,
    page: number,
    limit: number,
  ): Promise<{ tokens: TokenListItem[]; total: number }> {
    const { rows: tokens, total } =
      await getOAuthTokenRepository().listAccessForClientPage(
        clientId,
        page,
        limit,
      );

    return {
      tokens: tokens.map((t) => ({
        id: t._id,
        tokenType: 'access' as const,
        userId: t.userId,
        scopes: t.scopes,
        createdAt: t.createdAt,
        expiresAt: t.expiresAt,
        isRevoked: t.isRevoked,
        name: t.name,
        lastUsedAt: t.lastUsedAt,
        knowledgeLimit: toKnowledgeLimit(t.knowledgeLimit),
      })),
      total,
    };
  }

  /**
   * Revoke a single access token by its document id, scoped to the owning
   * client and user so one user can't revoke another's token even if both
   * share a client (e.g. the shared per-org personal-access-token client).
   */
  async revokeAccessTokenById(
    id: string,
    clientId: string,
    userId: string,
    revokedBy: string,
    reason?: string,
  ): Promise<boolean> {
    const revoked = await getOAuthTokenRepository().revokeAccessById(
      id,
      clientId,
      userId,
      revokedBy,
      reason,
    );

    if (revoked) {
      this.logger.info('Access token revoked by id', {
        id,
        client_id: clientId,
        target_user_id: userId,
      });
      return true;
    }
    return false;
  }

  /**
   * Replace the knowledge limit stored on one live access token, scoped to the
   * owning client and user. Only an editable limit (hasEditableKnowledgeLimit) is read back
   * from storage on each request; every other token keeps the one it was
   * signed with. Returns the updated token, or null when there is none.
   */
  async setAccessTokenKnowledgeLimit(
    id: string,
    clientId: string,
    userId: string,
    knowledgeLimit: KnowledgeLimit | null,
  ): Promise<TokenListItem | null> {
    const t = await getOAuthTokenRepository().setAccessKnowledgeLimit(
      id,
      clientId,
      userId,
      knowledgeLimit,
    );
    if (!t) {
      return null;
    }
    return {
      id: t._id,
      tokenType: 'access' as const,
      userId: t.userId,
      scopes: t.scopes,
      createdAt: t.createdAt,
      expiresAt: t.expiresAt,
      isRevoked: t.isRevoked,
      name: t.name,
      lastUsedAt: t.lastUsedAt,
      knowledgeLimit: toKnowledgeLimit(t.knowledgeLimit),
    };
  }

  /**
   * Revoke a single access token by its document id, scoped only to the
   * owning client — not a specific user. For admin-initiated revocation
   * (e.g. a departed employee's personal access token), where the caller
   * legitimately needs to revoke a token they don't own themselves.
   */
  async revokeAccessTokenByIdForClient(
    id: string,
    clientId: string,
    revokedBy: string,
    reason?: string,
  ): Promise<boolean> {
    const revoked = await getOAuthTokenRepository().revokeAccessByIdForClient(
      id,
      clientId,
      revokedBy,
      reason,
    );

    if (revoked) {
      this.logger.info('Access token revoked by id (admin)', {
        id,
        client_id: clientId,
        user_id: revokedBy,
      });
      return true;
    }
    return false;
  }

  /**
   * Throttled recency update — skips the write if the token was already
   * touched within the last 5 minutes, so a hot token doesn't generate a
   * write on every authenticated request.
   */
  private async touchLastUsed(
    token: Pick<AccessTokenDto, '_id' | 'lastUsedAt' | 'orgId'>,
  ): Promise<void> {
    const staleThresholdMs = 5 * 60 * 1000;
    if (
      token.lastUsedAt &&
      Date.now() - token.lastUsedAt.getTime() < staleThresholdMs
    ) {
      return;
    }
    const touch = (): Promise<void> =>
      getOAuthTokenRepository().touchAccessLastUsed(token._id, new Date());
    // this runs after authentication, outside a request's org: the write runs as the token's (a token naming none is not stamped)
    if (token.orgId) await forOrg(token.orgId, 'oauth.touch', touch);
  }

  /**
   * Decode token without verification (for error handling)
   */
  decodeToken(token: string): OAuthTokenPayload | null {
    try {
      return jwt.decode(token) as OAuthTokenPayload | null;
    } catch {
      return null;
    }
  }

  /**
   * Hash token for storage
   */
  private hashToken(token: string): string {
    return hashOpaqueToken(token);
  }
}
