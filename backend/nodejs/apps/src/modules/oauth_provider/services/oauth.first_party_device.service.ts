import { forEnumeratedOrg } from '../../../libs/context/orgContext';
import { injectable, inject } from 'inversify'
import crypto from 'crypto'
import { Logger } from '../../../libs/services/logger.service'
import { EncryptionService } from '../../../libs/encryptor/encryptor'
import {
  getOAuthAppRepository,
  NO_APP_CREATOR,
  OAuthAppStatus,
  OAuthGrantType,
  type OAuthAppDto,
} from '../../../libs/repositories/oauth-app'
import { dynamicClientOwnerOrg } from './dynamic-client-org'
import { AgentMcpScopes } from '../config/scopes.config'
import { ScopeValidatorService } from './scope.validator.service'
import { AppConfig } from '../../tokens_manager/config/config'
import { FIRST_PARTY_DEVICE_CLIENT_ID } from '../constants/constants'
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';

const CLIENT_SECRET_BYTES = 32

// A refresh token is minted only for offline_access, so without it a device
// login, refresh_token grant and all, would end with its one-hour access token.
const DEVICE_APP_SCOPES = [...AgentMcpScopes, OAuthScopeNames.OFFLINE_ACCESS];

/**
 * Ensures the official "PipesHub agent" OAuth app exists so coding agents
 * can start RFC 8628 device login without DCR and without an admin creating
 * an OAuth app. One public client_id per instance; many agents share it.
 * Tokens still carry the person who clicked Allow.
 *
 * Never grants `client_credentials`. Created lazily (first discovery or
 * first device_authorization with this client_id) so upgrades of existing
 * orgs get the app without re-running first-run.
 */
@injectable()
export class FirstPartyDeviceAppService {
  constructor(
    @inject('Logger') private logger: Logger,
    @inject('EncryptionService') private encryptionService: EncryptionService,
    @inject('ScopeValidatorService')
    private scopeValidatorService: ScopeValidatorService,
    @inject('AppConfig') private appConfig: AppConfig,
    /** Which organisation stores an instance client, this app included: `dynamicClientOrg` from `src/config.ts`. */
    private clientOrg: () => Promise<string | null> = () =>
      dynamicClientOwnerOrg(),
  ) {}

  /**
   * @returns the well-known client_id, or null when the instance has no org
   * yet or the agent preset cannot be granted under current MCP_SCOPES.
   */
  async getOrCreate(): Promise<string | null> {
    // The app is the instance's, not the caller's: read and stored under the organisation that stores instance clients,
    // so whoever asks first, the row and its client_id are the same.
    const orgId = await this.clientOrg();
    if (orgId === null) {
      return null;
    }
    // Discovery and the device endpoint arrive with no session: the server itself runs this as that organisation.
    return forEnumeratedOrg(orgId, 'oauth.first_party_device', () =>
      this.ensure(orgId),
    );
  }

  private async ensure(orgId: string): Promise<string | null> {
    const repo = getOAuthAppRepository()
    const existing = await repo.findByClientId(FIRST_PARTY_DEVICE_CLIENT_ID)
    if (existing) {
      await this.addNewPresetScopes(existing);
      return existing.clientId;
    }

    const allowedScopes = this.resolveScopes()
    if (allowedScopes.length === 0) {
      this.logger.warn(
        'First-party device app not created: agent preset is empty under MCP_SCOPES',
      )
      return null
    }

    try {
      const app = await this.createApp(orgId, allowedScopes)
      this.logger.info('First-party device app created', {
        client_id: app.clientId,
        org_id: orgId,
      })
      return app.clientId
    } catch (error) {
      const winner = await repo.findByClientId(FIRST_PARTY_DEVICE_CLIENT_ID)
      if (winner) {
        return winner.clientId
      }
      throw error
    }
  }

  private async createApp(
    orgId: string,
    allowedScopes: string[],
  ): Promise<OAuthAppDto> {
    const clientSecret = crypto.randomBytes(CLIENT_SECRET_BYTES).toString('hex')
    return getOAuthAppRepository().create({
      clientId: FIRST_PARTY_DEVICE_CLIENT_ID,
      // Public client: device poll uses token_endpoint_auth_method none.
      // Schema still requires a stored secret; it is never used to authenticate.
      clientSecretEncrypted: this.encryptionService.encrypt(clientSecret),
      name: 'PipesHub agent',
      description:
        'Official coding-agent device login for this instance. Public client; ' +
        'device_code and refresh_token only. Not a third-party app and not ' +
        'created through dynamic client registration.',
      orgId,
      // One app for the instance: no person created it.
      createdBy: NO_APP_CREATOR,
      redirectUris: [],
      allowedGrantTypes: [OAuthGrantType.DEVICE_CODE, OAuthGrantType.REFRESH_TOKEN],
      allowedScopes,
      isConfidential: false,
      isDynamic: false,
      status: OAuthAppStatus.ACTIVE,
    })
  }

  /**
   * The app is created once, so a scope added to the agent preset later never
   * reaches it on its own and device logins keep minting tokens without it.
   * Add what the preset grants now; never remove a scope, and leave tokens
   * already issued alone (the next consent picks the new scopes up).
   */
  private async addNewPresetScopes(app: OAuthAppDto): Promise<void> {
    const held = new Set(app.allowedScopes);
    const missing = this.resolveScopes().filter((scope) => !held.has(scope));
    if (missing.length === 0) {
      return;
    }
    try {
      // The scope top-up runs as the org the stored app names, as the store scopes its update.
      await forEnumeratedOrg(app.orgId, 'oauth.first_party_device', () =>
        getOAuthAppRepository().addAllowedScopes(app._id, missing),
      );
      this.logger.info('First-party device app gained new preset scopes', {
        client_id: app.clientId,
        scopes: missing,
      });
    } catch (error) {
      // Discovery must keep working; the next call retries the update.
      this.logger.warn('First-party device app scope update failed', {
        client_id: app.clientId,
        error: error instanceof Error ? error.message : String(error),
      });
    }
  }

  /**
   * The scopes a token of this app may carry now. The agent app's stored list only ever grows
   * (`addNewPresetScopes`), so a narrower MCP_SCOPES since it was created binds every grant here.
   */
  capScopes(app: OAuthAppDto): string[] {
    if (app.clientId !== FIRST_PARTY_DEVICE_CLIENT_ID) {
      return app.allowedScopes;
    }
    const cap = new Set(this.resolveScopes());
    return app.allowedScopes.filter((s) => cap.has(s));
  }

  /** The agent preset a member may hold, under the current MCP_SCOPES. */
  resolveScopes(): string[] {
    const mcp = new Set(this.appConfig.mcpScopes || [])
    const memberAllowed = new Set(
      this.scopeValidatorService.getAllowedScopeNamesForRole(false),
    )
    return DEVICE_APP_SCOPES.filter((scope) => {
      if (!memberAllowed.has(scope)) {
        return false
      }
      if (mcp.size > 0 && !mcp.has(scope)) {
        return false
      }
      return true
    })
  }
}
