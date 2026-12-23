import { injectable, inject } from 'inversify'
import crypto from 'crypto'
import { Logger } from '../../../libs/services/logger.service'
import { EncryptionService } from '../../../libs/encryptor/encryptor'
import { ConfigService } from '../../tokens_manager/services/cm.service'
import { OAuthTokenService } from './oauth_token.service'
import { ScopeValidatorService } from './scope.validator.service'
import {
  getOAuthAppRepository,
  OAuthAppStatus,
  type OAuthAppDto,
} from '../../../libs/repositories/oauth-app'
import { NotFoundError } from '../../../libs/errors/http.errors'
import { InvalidScopeError } from '../../../libs/errors/oauth.errors';
import {
  AdminPatListItem,
  CreatePatRequest,
  KnowledgeLimit,
  PaginatedResponse,
  PatListItem,
  PatWithSecret,
} from '../types/oauth.types'
import { PAT_TOKEN_PREFIX, PAT_APP_CLIENT_ID_PREFIX } from '../constants/constants'
import {
  OWNER_DEACTIVATED,
  OWNER_REMOVED,
} from '../../../libs/repositories/oauth-token';
import { getUserRepository } from '../../../libs/repositories/user'
import { knowledgeLimitSize } from '../types/knowledge_limit';
import {
  removedStockMcpScopes,
  getAllowedScopeNamesForRole,
} from '../config/scopes.config';
import { isUserOrgAdmin } from '../../user_management/services/user-admin.service';

const CLIENT_SECRET_BYTES = 32
const SECONDS_PER_DAY = 86400
// New tokens get 30 days unless the caller picks 7, 90 or 365; there is no
// non-expiring option. Tokens minted earlier with no expiry keep their
// stored expiresAt; verification never looks at these values.
export const DEFAULT_EXPIRY_DAYS = 30

/**
 * The reason a caller gave, as it is stored (without U+0000). The two values that keep a token listed are the server's to
 * set: from a caller they count as none.
 */
const callerReason = (reason?: string): string | undefined => {
  const stored = reason?.replaceAll('\u0000', '');
  return stored === OWNER_REMOVED || stored === OWNER_DEACTIVATED
    ? undefined
    : stored;
};

function patClientId(orgId: string): string {
  return `${PAT_APP_CLIENT_ID_PREFIX}${orgId}`
}

/**
 * Issues, lists, and revokes personal access tokens (PATs) — long-lived
 * credentials a user mints themselves for programmatic access (e.g. the
 * MCP server), as opposed to the 24h session JWT or an admin-managed
 * OAuth app.
 *
 * PATs are OAuth access tokens: every capability here (signing, hashing,
 * revocation, the `/mcp` auth path) is reused unchanged from
 * {@link OAuthTokenService} rather than parallel token machinery. The one
 * gap is that `OAuthTokenService.generateTokens` requires a real
 * `OAuthAppDto` (it reads `clientId`/`createdBy` off it), but a PAT isn't
 * issued to a third-party app — so each org gets one lazily-created,
 * synthetic "Personal Access Tokens" app that every PAT in that org is
 * minted against. That keeps `OAuthAccessToken.clientId` a real,
 * non-nullable value (unchanged for every other consumer of that schema)
 * instead of relaxing the field.
 */
@injectable()
export class PatService {
  constructor(
    @inject('Logger') private logger: Logger,
    @inject('EncryptionService') private encryptionService: EncryptionService,
    @inject('ConfigService') private configService: ConfigService,
    @inject('OAuthTokenService') private oauthTokenService: OAuthTokenService,
    @inject('ScopeValidatorService')
    private scopeValidatorService: ScopeValidatorService,
  ) {}

  /**
   * The scope set a new PAT defaults to — read from `MCP_SCOPES` (via
   * `ConfigService`) rather than hardcoded, so a deployment that
   * customizes that env var stays consistent with what the UI offers.
   */
  async getDefaultScopes(): Promise<string[]> {
    return this.configService.getMcpScopes()
  }

  private warnedScopesVersion = false;

  /**
   * The scopes a PAT may carry: what an OAuth app registered in Developer
   * settings may carry for the same role (`AdminOnlyScopes` for admins only),
   * less any stock `DefaultMcpScopes` entry the operator left out of
   * `MCP_SCOPES`. Compose always sets `MCP_SCOPES`, so it cannot act as a plain
   * cap; removing a stock scope is how an operator narrows PATs.
   */
  async getAllowedScopes(isAdmin: boolean): Promise<string[]> {
    const mcpScopes = new Set(await this.configService.getMcpScopes());
    const removed = removedStockMcpScopes(
      mcpScopes,
      await this.configService.getMcpScopesVersion(),
      (raw) => {
        if (!this.warnedScopesVersion) {
          this.warnedScopesVersion = true;
          this.logger.warn(
            'MCP_SCOPES_VERSION is not a shipped version; every stock scope missing from MCP_SCOPES is treated as removed',
            { version: raw },
          );
        }
      },
    );
    return getAllowedScopeNamesForRole(isAdmin).filter((s) => !removed.has(s));
  }

  private async getOrCreatePatApp(
    orgId: string,
    actingUserId: string,
  ): Promise<OAuthAppDto> {
    const clientId = patClientId(orgId)
    const repo = getOAuthAppRepository()
    const existing = await repo.findByClientId(clientId)
    if (existing) {
      return existing
    }

    const clientSecret = crypto.randomBytes(CLIENT_SECRET_BYTES).toString('hex')

    try {
      return await repo.create({
        clientId,
        // Never used to authenticate anything — PATs don't go through the
        // /token endpoint's client-credential checks — but the schema
        // requires a value, so this is generated and immediately discarded.
        clientSecretEncrypted: this.encryptionService.encrypt(clientSecret),
        name: 'Personal Access Tokens',
        description:
          'Internal pseudo-client that owns user-issued personal access ' +
          'tokens for this org. Not a registered OAuth app: never used ' +
          'through the authorize or token-exchange endpoints.',
        orgId,
        createdBy: actingUserId,
        redirectUris: [],
        allowedGrantTypes: [],
        // Nothing checks a PAT against this (no refresh, no recheckAppScopes), so store the widest set any PAT can hold.
        allowedScopes: getAllowedScopeNamesForRole(true),
        isConfidential: true,
        status: OAuthAppStatus.ACTIVE,
      })
    } catch (error) {
      // Two users creating an org's first PAT concurrently can both pass
      // the findOne above; the unique clientId index fails the loser's
      // create() — fetch what the winner just inserted instead of erroring.
      const createdByWinner = await repo.findByClientId(clientId)
      if (createdByWinner) {
        return createdByWinner
      }
      throw error
    }
  }

  private resolveLifetimeSeconds(expiryDays: 7 | 30 | 90 | 365): number {
    return expiryDays * SECONDS_PER_DAY
  }

  /**
   * Mint a new personal access token for *userId*. Returns the raw token
   * once — callers must not attempt to retrieve it again (only the hash
   * is stored, matching every other OAuth access token).
   */
  async createToken(
    orgId: string,
    userId: string,
    fullName: string | undefined,
    request: CreatePatRequest,
  ): Promise<PatWithSecret> {
    // The role is read from the store, never from the request.
    const allowedScopes = await this.getAllowedScopes(
      await isUserOrgAdmin(userId, orgId),
    );
    const scopes =
      request.scopes && request.scopes.length > 0
        ? request.scopes
        : // The default stays the MCP set, cut to what this role may hold.
          (await this.getDefaultScopes()).filter((s) =>
            allowedScopes.includes(s),
          );
    if (scopes.length === 0) {
      throw new InvalidScopeError(
        'No scopes this personal access token may carry',
      );
    }
    this.scopeValidatorService.validateScopesForApp(scopes, allowedScopes)

    const app = await this.getOrCreatePatApp(orgId, userId)
    const lifetimeSeconds = this.resolveLifetimeSeconds(
      request.expiryDays ?? DEFAULT_EXPIRY_DAYS,
    )

    const tokens = await this.oauthTokenService.generateTokens(
      app,
      userId,
      orgId,
      scopes,
      false, // PATs are the long-lived credential themselves — no refresh token
      fullName,
      undefined,
      {
        accessTokenLifetimeOverrideSeconds: lifetimeSeconds,
        name: request.name,
        knowledgeLimit: request.knowledgeLimit,
      },
    )

    this.logger.info('Personal access token created', {
      org_id: orgId,
      user_id: userId,
      scopes,
      expiry_days: request.expiryDays ?? DEFAULT_EXPIRY_DAYS,
    })

    return {
      id: tokens.accessTokenId,
      name: request.name,
      scopes,
      createdAt: new Date(),
      expiresAt: new Date(Date.now() + lifetimeSeconds * 1000),
      // Prefixed so the raw token is grep-able / recognizable to secret
      // scanners, unlike a bare JWT. verifyAccessToken strips this back
      // off before hashing/verifying, so it's display-only.
      accessToken: `${PAT_TOKEN_PREFIX}${tokens.accessToken}`,
      knowledgeLimit: request.knowledgeLimit,
    }
  }

  /**
   * List *userId*'s own active (non-revoked, unexpired) personal access
   * tokens. Returns an empty list without creating the org's PAT app if
   * the user has never minted one.
   */
  async listTokens(orgId: string, userId: string): Promise<PatListItem[]> {
    const clientId = patClientId(orgId)
    const app = await getOAuthAppRepository().findByClientId(clientId)
    if (!app) {
      return []
    }

    const tokens = await this.oauthTokenService.listAccessTokensForUser(
      clientId,
      userId,
    )
    return tokens.map((t) => ({
      id: t.id,
      name: t.name ?? '(unnamed token)',
      scopes: t.scopes,
      createdAt: t.createdAt,
      expiresAt: t.expiresAt,
      lastUsedAt: t.lastUsedAt,
      knowledgeLimit: t.knowledgeLimit,
    }))
  }

  /**
   * Revoke one of *userId*'s own personal access tokens by id.
   * @throws NotFoundError if the org has no PAT app yet, or the token
   *   doesn't exist / isn't owned by *userId* / is already revoked.
   */
  async revokeToken(
    orgId: string,
    userId: string,
    tokenId: string,
    reason?: string,
  ): Promise<void> {
    const clientId = patClientId(orgId)
    const app = await getOAuthAppRepository().findByClientId(clientId)
    if (!app) {
      throw new NotFoundError('Personal access token not found')
    }

    const revoked = await this.oauthTokenService.revokeAccessTokenById(
      tokenId,
      clientId,
      userId,
      userId,
      callerReason(reason) ?? 'Revoked by owner',
    )
    if (!revoked) {
      throw new NotFoundError('Personal access token not found')
    }

    this.logger.info('Personal access token revoked', {
      org_id: orgId,
      user_id: userId,
      pat_id: tokenId,
    })
  }

  /**
   * Change what one of *userId*'s own personal access tokens may see; null
   * lets it see everything its owner can. The token and its secret stay the
   * same: the limit is read from storage on every request it makes.
   * @throws NotFoundError if the org has no PAT app yet, or the token
   *   doesn't exist / isn't owned by *userId* / is revoked or expired.
   */
  async updateKnowledgeLimit(
    orgId: string,
    userId: string,
    tokenId: string,
    knowledgeLimit: KnowledgeLimit | null,
  ): Promise<PatListItem> {
    const clientId = patClientId(orgId);
    const app = await getOAuthAppRepository().findByClientId(clientId);
    if (!app) {
      throw new NotFoundError('Personal access token not found');
    }

    const t = await this.oauthTokenService.setAccessTokenKnowledgeLimit(
      tokenId,
      clientId,
      userId,
      knowledgeLimit,
    );
    if (!t) {
      throw new NotFoundError('Personal access token not found');
    }

    this.logger.info('Personal access token knowledge limit changed', {
      org_id: orgId,
      user_id: userId,
      pat_id: tokenId,
      limited: knowledgeLimit !== null,
      item_count: knowledgeLimitSize(knowledgeLimit),
    });

    return {
      id: t.id,
      name: t.name ?? '(unnamed token)',
      scopes: t.scopes,
      createdAt: t.createdAt,
      expiresAt: t.expiresAt,
      lastUsedAt: t.lastUsedAt,
      knowledgeLimit: t.knowledgeLimit,
    };
  }

  /**
   * List every active personal access token in the org, and the unexpired
   * ones revoked because their owner was removed (`isRevoked: true`), across all
   * users — for org admins doing incident response (departed employee,
   * compromised laptop) on a credential only its owner could otherwise
   * see or revoke. Paginated (unlike the per-user `listTokens`) since an
   * org can have far more than a fixed-window cap's worth of active
   * PATs. Returns an empty page without creating the org's PAT app if
   * nobody has minted one yet.
   */
  async listAllTokens(
    orgId: string,
    page = 1,
    limit = 100,
  ): Promise<PaginatedResponse<AdminPatListItem>> {
    const clientId = patClientId(orgId)
    const app = await getOAuthAppRepository().findByClientId(clientId)
    if (!app) {
      return { data: [], pagination: { page, limit, total: 0, totalPages: 0 } }
    }

    const { tokens, total } =
      await this.oauthTokenService.listAccessTokensForClientPaginated(
        clientId,
        page,
        limit,
      )

    // Deliberately not filtered by isDeleted — a departed employee's
    // token is exactly the case this endpoint exists for, and it must
    // still show up (with ownerDeleted: true) rather than silently drop
    // the owner's name/email from the response.
    const owners = await getUserRepository().listFieldsByIds(
      tokens.map((t) => t.userId) as string[],
      ['_id', 'email', 'fullName', 'isDeleted'],
    )
    const ownersById = new Map(owners.map((u) => [u._id, u]))

    const data = tokens.map((t): AdminPatListItem => {
      const owner = t.userId ? ownersById.get(t.userId) : undefined
      return {
        id: t.id,
        name: t.name ?? '(unnamed token)',
        scopes: t.scopes,
        createdAt: t.createdAt,
        expiresAt: t.expiresAt,
        lastUsedAt: t.lastUsedAt,
        knowledgeLimit: t.knowledgeLimit,
        userId: t.userId ?? '',
        ownerEmail: owner?.email,
        ownerFullName: owner?.fullName,
        ownerDeleted: !owner || Boolean(owner.isDeleted),
        isRevoked: t.isRevoked,
      }
    })

    return {
      data,
      pagination: { page, limit, total, totalPages: Math.ceil(total / limit) },
    }
  }

  /**
   * Revoke any user's personal access token in the org by id — the
   * admin counterpart to {@link revokeToken}, not scoped to a single
   * owner. A token revoked because its owner was removed leaves the list.
   * @throws NotFoundError if the org has no PAT app yet, or the token
   *   doesn't exist in this org / is already revoked.
   */
  async adminRevokeToken(
    orgId: string,
    adminUserId: string,
    tokenId: string,
    reason?: string,
  ): Promise<void> {
    const clientId = patClientId(orgId)
    const app = await getOAuthAppRepository().findByClientId(clientId)
    if (!app) {
      throw new NotFoundError('Personal access token not found')
    }

    const revoked = await this.oauthTokenService.revokeAccessTokenByIdForClient(
      tokenId,
      clientId,
      adminUserId,
      callerReason(reason) ?? 'Revoked by org admin',
    )
    if (!revoked) {
      throw new NotFoundError('Personal access token not found')
    }

    this.logger.info('Personal access token revoked by admin', {
      org_id: orgId,
      user_id: adminUserId,
      pat_id: tokenId,
    })
  }
}
