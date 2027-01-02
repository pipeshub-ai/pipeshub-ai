import { injectable, inject } from 'inversify'
import crypto from 'crypto'
import { Logger } from '../../../libs/services/logger.service'
import { forOrg } from '../../../libs/context/orgContext';
import {
  DeviceGrantError,
  InvalidClientError,
  InvalidGrantError,
  UnsupportedGrantTypeError,
  UnauthorizedClientError,
} from '../../../libs/errors/oauth.errors'
import { NotFoundError, BadRequestError } from '../../../libs/errors/http.errors'
import {
  getOAuthTokenRepository,
  OAuthDeviceCodeStatus,
} from '../../../libs/repositories/oauth-token'
import { OAuthGrantType, type OAuthAppDto } from '../../../libs/repositories/oauth-app'
import { getIdentityLookup } from '../../../libs/repositories/identity-lookup';
import type { DeviceCodeDto } from '../../../libs/repositories/oauth-token';

type ClaimedApproval = DeviceCodeDto & { userId: string; orgId: string };
import {
  isKnowledgeLimitWithin,
  toKnowledgeLimit,
} from '../types/knowledge_limit';
import {
  OAuthAppService,
} from './oauth.app.service';
import { OAuthTokenService } from './oauth_token.service'
import { ScopeValidatorService } from './scope.validator.service'
import { getUserRepository } from '../../../libs/repositories/user'
import { getOrgRepository } from '../../../libs/repositories/org'
import { TokenResponse, ConsentData } from '../types/oauth.types'
import { FirstPartyDeviceAppService } from './oauth.first_party_device.service'
import { FIRST_PARTY_DEVICE_CLIENT_ID } from '../constants/constants'
import { clientLogoDataUri } from './client-logo';

const DEVICE_CODE_BYTES = 32
const USER_CODE_LENGTH = 8
const DEVICE_TTL_SECONDS = 600
const POLL_INTERVAL_SECONDS = 5
const USER_CODE_ALPHABET = 'ABCDEFGHJKMNPQRSTVWXYZ23456789'

/** The stored form of a normalized user code: a copy of the store must not hand out codes someone could approve. */
export const hashDeviceUserCode = (userCode: string): string =>
  crypto.createHash('sha256').update(userCode).digest('hex');

/** The device login a normalized user code names. */
export async function findDeviceByUserCode(
  userCode: string,
): Promise<DeviceCodeDto | null> {
  const repo = getOAuthTokenRepository();
  // A code issued before user codes were hashed is stored in plain text, until it expires DEVICE_TTL_SECONDS after issue.
  return (
    (await repo.findDeviceByUserCode(hashDeviceUserCode(userCode))) ??
    (await repo.findDeviceByUserCode(userCode))
  );
}

export interface DeviceAuthorizationResponse {
  device_code: string
  user_code: string
  verification_uri: string
  verification_uri_complete: string
  expires_in: number
  interval: number
}

@injectable()
export class OAuthDeviceService {
  constructor(
    @inject('Logger') private logger: Logger,
    @inject('OAuthAppService') private oauthAppService: OAuthAppService,
    @inject('OAuthTokenService') private oauthTokenService: OAuthTokenService,
    @inject('ScopeValidatorService')
    private scopeValidatorService: ScopeValidatorService,
    @inject('FirstPartyDeviceAppService')
    private firstPartyDeviceAppService: FirstPartyDeviceAppService,
  ) {}

  async createAuthorization(
    clientId: string,
    scope: string | undefined,
    frontendUrl: string,
  ): Promise<DeviceAuthorizationResponse> {
    if (process.env.PIPESHUB_ENABLE_DEVICE_GRANT === 'false') {
      throw new UnsupportedGrantTypeError('device grant is disabled')
    }

    if (clientId === FIRST_PARTY_DEVICE_CLIENT_ID) {
      const ensured = await this.firstPartyDeviceAppService.getOrCreate()
      if (!ensured) {
        throw new InvalidClientError('Invalid client_id')
      }
    }

    const app = await this.oauthAppService.getAppByClientId(clientId)
    if (!this.oauthAppService.isGrantTypeAllowed(app, OAuthGrantType.DEVICE_CODE)) {
      throw new UnauthorizedClientError(
        'device_code grant not allowed for this app',
      )
    }

    const allowedScopes = this.allowedScopesOf(app);
    const requested = scope
      ? this.scopeValidatorService.parseScopes(scope)
      : allowedScopes
    const { granted } = this.scopeValidatorService.resolveGrantedScopes(
      requested,
      allowedScopes,
    )

    const deviceCode = crypto.randomBytes(DEVICE_CODE_BYTES).toString('hex')
    const expiresAt = new Date(Date.now() + DEVICE_TTL_SECONDS * 1000)

    const userCode = this.generateUserCode()
    await getOAuthTokenRepository().createDevice({
      deviceCodeHash: this.hashDeviceCode(deviceCode),
      userCode: hashDeviceUserCode(userCode),
      clientId,
      scopes: granted,
      knowledgeLimit: toKnowledgeLimit(app.knowledgeLimit),
      interval: POLL_INTERVAL_SECONDS,
      expiresAt,
    })

    const verificationUri = new URL('/oauth/device', frontendUrl).toString()
    const displayCode = `${userCode.slice(0, 4)}-${userCode.slice(4)}`

    this.logger.info('Device authorization created', { client_id: clientId })

    return {
      device_code: deviceCode,
      user_code: displayCode,
      verification_uri: verificationUri,
      verification_uri_complete: `${verificationUri}?user_code=${displayCode}`,
      expires_in: DEVICE_TTL_SECONDS,
      interval: POLL_INTERVAL_SECONDS,
    }
  }

  async getConsentData(userCodeRaw: string): Promise<ConsentData> {
    const record = await this.findPendingByUserCode(userCodeRaw)
    const app = await this.oauthAppService.getAppByClientId(record.clientId)
    const scopeDefinitions = this.scopeValidatorService.getScopeDefinitions(
      record.scopes,
    )
    return {
      app: {
        name: app.name,
        description: app.description,
        // Served inline, so a deployment's image policy cannot block the app's logo host.
        logoUrl: await clientLogoDataUri(app.logoUrl),
        homepageUrl: app.homepageUrl,
        privacyPolicyUrl: app.privacyPolicyUrl,
        isDynamic: app.isDynamic === true,
        knowledgeLimit: toKnowledgeLimit(record.knowledgeLimit),
      },
      scopes: scopeDefinitions,
      user: { email: '', name: undefined },
      redirectUri: '',
      state: '',
    }
  }

  async approve(
    userCodeRaw: string,
    userId: string,
    orgId: string,
    consent: 'granted' | 'denied',
  ): Promise<void> {
    const record = await this.findPendingByUserCode(userCodeRaw)
    if (consent !== 'granted') {
      await getOAuthTokenRepository().decideDevice(record._id, {
        status: OAuthDeviceCodeStatus.DENIED,
      })
      this.logger.info('Device authorization denied', {
        client_id: record.clientId,
        user_id: userId,
      })
      return
    }
    // The consent screen showed the limit stored on the code, and the tokens
    // carry it. A narrowing since then voids it; a widening does not.
    const app = await this.oauthAppService.getAppByClientId(record.clientId);
    if (!isKnowledgeLimitWithin(record.knowledgeLimit, app.knowledgeLimit)) {
      throw new InvalidGrantError(
        "The application's permissions changed after this login started. Start it again.",
      );
    }
    await getOAuthTokenRepository().decideDevice(record._id, {
      status: OAuthDeviceCodeStatus.APPROVED,
      userId,
      orgId,
    })
    this.logger.info('Device authorization approved', {
      client_id: record.clientId,
      user_id: userId,
      org_id: orgId,
    })
  }

  async poll(
    clientId: string,
    clientSecret: string | undefined,
    deviceCode: string,
  ): Promise<TokenResponse> {
    if (!deviceCode) {
      throw new InvalidGrantError('device_code is required')
    }

    const app = await this.oauthAppService.getAppByClientId(clientId)
    if (!this.oauthAppService.isGrantTypeAllowed(app, OAuthGrantType.DEVICE_CODE)) {
      throw new UnauthorizedClientError(
        'device_code grant not allowed for this app',
      )
    }
    if (app.isConfidential) {
      if (!clientSecret) {
        throw new InvalidClientError('client_secret required for confidential clients')
      }
      await this.oauthAppService.verifyClientCredentials(clientId, clientSecret)
    }

    const tokenRepo = getOAuthTokenRepository()
    const deviceCodeHash = this.hashDeviceCode(deviceCode)
    const record = await tokenRepo.findDeviceByHash(deviceCodeHash, app.clientId)
    if (!record || record.expiresAt.getTime() <= Date.now()) {
      throw new DeviceGrantError('expired_token', 'device_code has expired')
    }

    if (record.status === OAuthDeviceCodeStatus.DENIED) {
      throw new DeviceGrantError('access_denied', 'the user denied the request')
    }

    if (record.status === OAuthDeviceCodeStatus.PENDING) {
      const now = Date.now()
      if (
        record.lastPolledAt &&
        now - record.lastPolledAt.getTime() < record.interval * 1000
      ) {
        throw new DeviceGrantError(
          'slow_down',
          'polling too frequently',
        )
      }
      await tokenRepo.recordDevicePoll(record._id, new Date(now))
      throw new DeviceGrantError(
        'authorization_pending',
        'authorization is still pending',
      )
    }

    if (record.status !== OAuthDeviceCodeStatus.APPROVED) {
      throw new InvalidGrantError('device_code is not approved')
    }


    // Claim before minting so two concurrent polls cannot both issue tokens.
    const claimed = await tokenRepo.claimApprovedDevice(record._id)
    if (!claimed || !claimed.userId || !claimed.orgId) {
      throw new InvalidGrantError('device_code has already been used')
    }

    // The approving person's organisation: what the grant reads and writes from here on belongs to it.
    return forOrg(claimed.orgId, 'oauth.device', () =>
      this.issueForApproval(app, claimed as ClaimedApproval),
    );
  }

  private async issueForApproval(
    app: OAuthAppDto,
    claimed: ClaimedApproval,
  ): Promise<TokenResponse> {
    if (!isKnowledgeLimitWithin(claimed.knowledgeLimit, app.knowledgeLimit)) {
      throw new InvalidGrantError(
        "The application's permissions changed after you allowed it. Sign in again.",
      );
    }

    const userId = claimed.userId
    const orgId = claimed.orgId


    // The user approved earlier; they or their org may have been deleted since.
    const user = await getUserRepository().getLiveFields(orgId, userId, [
      'fullName',
    ])
    const org = await getOrgRepository().getAccountType(orgId)
    if (!user || !org) {
      throw new DeviceGrantError(
        'access_denied',
        'the account that approved this login no longer exists',
      )
    }
    const fullName: string | undefined = user.fullName
    const accountType = (org as { accountType?: string }).accountType

    // The approval may predate an edit that removed scopes from the app.
    const tokens = await this.oauthTokenService.generateTokens(
      app,
      userId,
      orgId,
      this.scopeValidatorService.getGrantedScopes(
        claimed.scopes,
        this.allowedScopesOf(app),
      ),
      true,
      fullName,
      accountType,
      {
        recheckAppScopes: true,
        grantedKnowledgeLimit: toKnowledgeLimit(claimed.knowledgeLimit) ?? null,
      },
    )

    return {
      access_token: tokens.accessToken,
      token_type: tokens.tokenType,
      expires_in: tokens.expiresIn,
      refresh_token: tokens.refreshToken,
      scope: tokens.scope,
    }
  }

  /** The scopes a grant of this app may carry now, both when a code is created and when its tokens are minted (`capScopes`). */
  allowedScopesOf(app: OAuthAppDto): string[] {
    return this.firstPartyDeviceAppService.capScopes(app);
  }

  private async findPendingByUserCode(userCodeRaw: string) {
    const userCode = this.normalizeUserCode(userCodeRaw)
    if (!userCode) {
      throw new BadRequestError('user_code is required')
    }
    // Runs in the signed-in person's org: a login stored in another org is brought into it first.
    await getIdentityLookup().adoptDevice(hashDeviceUserCode(userCode));
    const record = await findDeviceByUserCode(userCode);
    if (!record) {
      throw new NotFoundError('Unknown user_code')
    }
    if (record.expiresAt.getTime() <= Date.now()) {
      throw new DeviceGrantError('expired_token', 'user_code has expired')
    }
    if (record.status !== OAuthDeviceCodeStatus.PENDING) {
      throw new BadRequestError('user_code has already been used')
    }
    return record
  }

  private generateUserCode(): string {
    const alphabet = USER_CODE_ALPHABET
    const alphabetLen = alphabet.length
    const rejectAbove = Math.floor(256 / alphabetLen) * alphabetLen
    let code = ''
    while (code.length < USER_CODE_LENGTH) {
      const byte = crypto.randomBytes(1)[0]
      if (byte === undefined || byte >= rejectAbove) {
        continue
      }
      const char = alphabet[byte % alphabetLen]
      if (char === undefined) {
        continue
      }
      code += char
    }
    return code
  }

  normalizeUserCode(raw: string): string {
    return raw.replace(/[^A-Za-z0-9]/g, '').toUpperCase()
  }

  private hashDeviceCode(deviceCode: string): string {
    return crypto.createHash('sha256').update(deviceCode).digest('hex')
  }
}
