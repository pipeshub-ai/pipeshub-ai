import { injectable, inject } from 'inversify'
import { Logger } from '../../../libs/services/logger.service'
import { BadRequestError, ForbiddenError, ServiceUnavailableError } from '../../../libs/errors/http.errors'
import { InvalidClientError, InvalidScopeError } from '../../../libs/errors/oauth.errors';
import {
  DYNAMIC_ACCESS_TOKEN_LIFETIME,
  DYNAMIC_REFRESH_TOKEN_LIFETIME,
  OAuthAppService,
} from './oauth.app.service'
import { ScopeValidatorService } from './scope.validator.service'
import {
  AgentMcpScopes,
  McpToolScopes,
  mcpDiscoveryScopes,
  RETIRED_SCOPE_MESSAGE,
  RetiredTokenScopes,
  withoutRetiredScopes,
} from '../config/scopes.config';
import { AppConfig } from '../../tokens_manager/config/config'
import {
  getOAuthAppRepository,
  NO_APP_CREATOR,
  OAuthAppStatus,
  OAuthGrantType,
  type OAuthAppDto,
} from '../../../libs/repositories/oauth-app';
import {
  cimdEnabled,
  fetchClientMetadataDocument,
  isClientIdMetadataUrl,
} from './client_metadata_document';
import {
  ClientAssertionRequest,
  verifyClientAssertion,
} from './client_assertion';
import { dynamicClientOwnerOrg } from './dynamic-client-org';
import { forEnumeratedOrg } from '../../../libs/context/orgContext';
import { docStore } from '../../../libs/repositories/store-select';

/** Who consented to an authorization request. */
export interface Consenter {
  orgId: string;
  userId: string;
}

/** The client of an authorization request, and how to keep it once the person consents. */
export interface AuthorizeClient {
  app: OAuthAppDto;
  /** Stores a metadata document client seen for the first time, as the consenting person's; the app as it is otherwise. */
  store(consenter: Consenter): Promise<OAuthAppDto>;
}

type NewDynamicClient = Parameters<OAuthAppService['createDynamicClient']>[0];

const sameMembers = (a: readonly string[], b: readonly string[]): boolean =>
  a.length === b.length && a.every((x) => b.includes(x));

export interface DcrRequestBody {
  redirect_uris?: string[]
  token_endpoint_auth_method?: 'none' | 'client_secret_basic' | 'client_secret_post'
  grant_types?: string[]
  response_types?: string[]
  client_name?: string
  client_uri?: string
  logo_uri?: string
  scope?: string
  tos_uri?: string
  policy_uri?: string
}

export interface DcrResponse {
  client_id: string
  client_secret?: string
  client_id_issued_at: number
  client_secret_expires_at: number
  redirect_uris: string[]
  grant_types: string[]
  response_types: string[]
  token_endpoint_auth_method: string
  client_name: string
  scope: string
}

@injectable()
export class OAuthDcrService {
  constructor(
    @inject('Logger') private logger: Logger,
    @inject('OAuthAppService') private oauthAppService: OAuthAppService,
    @inject('ScopeValidatorService')
    private scopeValidatorService: ScopeValidatorService,
    @inject('AppConfig') private appConfig: AppConfig,
    /** Which organisation stores a dynamic client: `dynamicClientOrg` from `src/config.ts`. */
    private clientOrg: (
      consenter?: Consenter,
    ) => Promise<string | null> = dynamicClientOwnerOrg,
  ) {}

  async register(body: DcrRequestBody): Promise<DcrResponse> {
    if (process.env.PIPESHUB_ENABLE_DCR === 'false') {
      throw new ForbiddenError('dynamic client registration is disabled')
    }

    const grantTypes = this.parseGrantTypes(body.grant_types)
    if (grantTypes.includes(OAuthGrantType.CLIENT_CREDENTIALS)) {
      throw new BadRequestError(
        'client_credentials is not allowed for dynamically registered clients',
      )
    }

    const responseTypes = this.parseResponseTypes(
      body.response_types,
      grantTypes,
    )

    const redirectUris = body.redirect_uris ?? []
    const needsRedirect = grantTypes.includes(OAuthGrantType.AUTHORIZATION_CODE)
    if (needsRedirect && redirectUris.length < 1) {
      throw new BadRequestError(
        'redirect_uris is required when authorization_code is requested',
      )
    }

    const isConfidential =
      (body.token_endpoint_auth_method ?? 'none') !== 'none'
    const tokenEndpointAuthMethod = body.token_endpoint_auth_method ?? 'none'

    // Anyone may register, so no person did: the client is the instance's and names no creator.
    const orgId = await this.clientOrg()
    if (!orgId) {
      throw new ServiceUnavailableError('Instance is not initialized')
    }
    const allowedScopes = this.resolveScopes(body.scope)

    const created = await this.oauthAppService.createDynamicClient({
      orgId,
      createdBy: NO_APP_CREATOR,
      name: body.client_name || 'Dynamically registered client',
      redirectUris,
      allowedGrantTypes: grantTypes,
      allowedScopes,
      isConfidential,
      homepageUrl: body.client_uri,
      privacyPolicyUrl: body.policy_uri,
      termsOfServiceUrl: body.tos_uri,
      logoUrl: body.logo_uri,
    })

    const issuedAt = Math.floor(Date.now() / 1000)
    const response: DcrResponse = {
      client_id: created.clientId,
      client_id_issued_at: issuedAt,
      client_secret_expires_at: 0,
      redirect_uris: created.redirectUris,
      grant_types: created.allowedGrantTypes,
      response_types: responseTypes,
      token_endpoint_auth_method: tokenEndpointAuthMethod,
      client_name: created.name,
      scope: created.allowedScopes.join(' '),
    }
    if (isConfidential) {
      response.client_secret = created.clientSecret
    }
    return response
  }

  /**
   * Authenticates a metadata document client at the token endpoint. A `none` client is public and
   * proves nothing here (PKCE and the refresh token carry it, as for any public client); a
   * `private_key_jwt` client must send a `client_assertion` signed with one of its keys. Clients
   * whose id is not a document URL authenticate as before, with their stored secret if any. With
   * CIMD turned off (`PIPESHUB_ENABLE_CIMD=false`), a client whose id is a document URL is refused.
   *
   * The document is fetched for `none` clients too, so their code exchange and refresh depend on
   * the client's host. That is deliberate: the stored app does not record the method, and trusting
   * a stale record would let a client that moved to private_key_jwt be refreshed without its key.
   * A host that cannot answer is a `ClientMetadataUnavailableError`, which the token endpoint
   * answers 503 `temporarily_unavailable`, so the client retries and keeps its refresh token.
   */
  async authenticateMetadataClient(
    clientId: string,
    request: ClientAssertionRequest,
  ): Promise<void> {
    if (!isClientIdMetadataUrl(clientId)) return;
    // Turned off after such a client was stored: its document, and so the key it may require, is not
    // read, so the client is refused rather than let refresh without the proof it declared.
    if (!cimdEnabled()) {
      throw new InvalidClientError(
        'Client ID metadata document clients are turned off on this server',
      );
    }
    // Fetched again, not taken from the stored app: the document is the client's registration,
    // so a client that rotates keys or changes method is followed at once.
    const doc = await fetchClientMetadataDocument(clientId);
    if (doc.token_endpoint_auth_method !== 'private_key_jwt') return;
    const issuer = this.appConfig.oauthIssuer;
    await verifyClientAssertion(doc, request, [
      `${issuer}/api/v1/oauth2/token`,
      issuer,
    ]);
  }

  /**
   * The client an authorization request from a person of `orgId` names. A registered client of
   * another workspace is refused as an unknown client_id. A client id that is an https URL is a Client ID
   * Metadata Document: it is fetched on every authorization request, so the consent page and the
   * redirect check follow the document as it is now.
   *
   * A metadata client seen for the first time is not stored until the person consents:
   * `store()` stores it, so the token endpoints find it like any other client. A stored one gets
   * its scopes and grants re-derived from the document and the instance's limits each time,
   * so narrowing either takes effect at the next authorization and its refresh.
   * shortcut: the stored name and links keep their first fetch (they are overlaid from the
   * fresh document here); store them too if something reads them off the stored app.
   */
  async resolveAuthorizeClient(
    clientId: string,
    orgId: string,
  ): Promise<AuthorizeClient> {
    if (!cimdEnabled() || !isClientIdMetadataUrl(clientId)) {
      const app = await this.oauthAppService.getAppForOrg(clientId, orgId);
      return { app, store: () => Promise.resolve(app) };
    }
    const doc = await fetchClientMetadataDocument(clientId);
    // The redirect check compares against these, so they get the same checks as at registration.
    this.oauthAppService.validateDcrRedirectUris(doc.redirect_uris);
    const supported = new Set<string>([
      OAuthGrantType.AUTHORIZATION_CODE,
      OAuthGrantType.REFRESH_TOKEN,
    ]);
    // The same default as registration: without refresh_token, the refresh token offline_access issues could not be used.
    const allowedGrantTypes = (
      doc.grant_types ?? [
        OAuthGrantType.AUTHORIZATION_CODE,
        OAuthGrantType.REFRESH_TOKEN,
      ]
    ).filter((g): g is OAuthGrantType => supported.has(g));
    if (!allowedGrantTypes.includes(OAuthGrantType.AUTHORIZATION_CODE)) {
      throw new InvalidClientError(
        'The client metadata document must allow the authorization_code grant',
      );
    }
    // A metadata document rarely names a scope, and its client cannot register one, so it gets what the /mcp tools use (with offline_access, for a refresh token) and the identity scopes.
    // A published document cannot be corrected by its client on the spot, so a retired scope in it is dropped, not refused.
    const docScope = doc.scope
      ? withoutRetiredScopes(doc.scope.split(/\s+/).filter(Boolean)).join(' ')
      : '';
    // A document that names only retired scopes asked for nothing it can have; it does not get the default either.
    if (doc.scope?.trim() && !docScope) {
      throw new InvalidScopeError(RETIRED_SCOPE_MESSAGE);
    }
    const allowedScopes = docScope
      ? this.resolveScopes(docScope)
      : this.mcpToolScopes();
    const fresh = {
      name: (doc.client_name || new URL(clientId).host).slice(0, 100),
      redirectUris: doc.redirect_uris,
      homepageUrl: doc.client_uri,
      privacyPolicyUrl: doc.policy_uri,
      termsOfServiceUrl: doc.tos_uri,
      logoUrl: doc.logo_uri,
      allowedScopes,
      allowedGrantTypes,
    };

    if (await getOAuthAppRepository().findLiveByClientId(clientId)) {
      const stored = await this.oauthAppService.getAppByClientId(clientId);
      if (
        !sameMembers(stored.allowedScopes, allowedScopes) ||
        !sameMembers(stored.allowedGrantTypes, allowedGrantTypes)
      ) {
        await this.inClientOrg(stored.orgId, () =>
          getOAuthAppRepository().setDynamicGrant(stored.orgId, stored._id, {
            allowedScopes,
            allowedGrantTypes,
          }),
        );
      }
      const app = { ...stored, ...fresh };
      return { app, store: () => Promise.resolve(app) };
    }

    const now = new Date();
    const unsaved: OAuthAppDto = {
      _id: '',
      slug: '',
      clientId,
      clientSecretEncrypted: '',
      orgId: '',
      createdBy: '',
      status: OAuthAppStatus.ACTIVE,
      isConfidential: false,
      isDynamic: true,
      accessTokenLifetime: DYNAMIC_ACCESS_TOKEN_LIFETIME,
      refreshTokenLifetime: DYNAMIC_REFRESH_TOKEN_LIFETIME,
      isDeleted: false,
      createdAt: now,
      updatedAt: now,
      __v: 0,
      ...fresh,
    };
    return {
      app: unsaved,
      store: (consenter) => this.storeMetadataClient(clientId, fresh, consenter),
    };
  }

  private async storeMetadataClient(
    clientId: string,
    fresh: Omit<
      NewDynamicClient,
      'clientId' | 'orgId' | 'createdBy' | 'isConfidential'
    >,
    consenter: Consenter,
  ): Promise<OAuthAppDto> {
    const orgId = await this.clientOrg(consenter);
    if (!orgId) {
      throw new BadRequestError('Instance is not initialized');
    }
    try {
      await this.inClientOrg(orgId, () =>
        this.oauthAppService.createDynamicClient({
          ...fresh,
          clientId,
          orgId,
          createdBy: consenter.userId,
          isConfidential: false,
        }),
      );
      this.logger.info('Stored client from its metadata document', {
        client_id: clientId,
      });
    } catch (error) {
      // Two first consents at once: the other one stored it. Anything else is a real failure.
      if (!(await getOAuthAppRepository().findLiveByClientId(clientId))) {
        throw error;
      }
    }
    return this.oauthAppService.getAppByClientId(clientId);
  }

  /**
   * Writes a stored client's row as the organisation that stores it (`clientOrg`, or the row's own), which may not be the
   * consenting person's: PostgreSQL binds one organisation per unit of work. The server names it, never the request.
   */
  private inClientOrg<T>(orgId: string, fn: () => Promise<T>): Promise<T> {
    return docStore() === 'postgres'
      ? forEnumeratedOrg(orgId, 'oauth.dynamic_client', fn)
      : fn();
  }

  private mcpToolScopes(): string[] {
    const memberAllowed = new Set(
      this.scopeValidatorService.getAllowedScopeNamesForRole(false),
    );
    // The identity scopes too: a metadata client cannot register them, and a DCR client that names them gets them (ChatGPT asks for openid and email).
    const offered = new Set<string>([
      ...mcpDiscoveryScopes(this.appConfig.mcpScopes),
      'openid',
      'profile',
      'email',
    ]);
    const granted = this.appConfig.mcpScopes.filter(
      (s) => offered.has(s) && memberAllowed.has(s),
    );
    return granted.length > 0 ? granted : this.resolveScopes();
  }

  private parseGrantTypes(raw?: string[]): OAuthGrantType[] {
    if (!raw || raw.length === 0) {
      return [OAuthGrantType.AUTHORIZATION_CODE, OAuthGrantType.REFRESH_TOKEN]
    }
    const allowed = new Set<string>(Object.values(OAuthGrantType))
    const parsed: OAuthGrantType[] = []
    for (const g of raw) {
      if (!allowed.has(g)) {
        throw new BadRequestError(`unsupported grant_type: ${g}`)
      }
      parsed.push(g as OAuthGrantType)
    }
    return parsed
  }

  private parseResponseTypes(
    raw: string[] | undefined,
    grantTypes: OAuthGrantType[],
  ): string[] {
    const hasAuthCode = grantTypes.includes(OAuthGrantType.AUTHORIZATION_CODE)
    if (!raw || raw.length === 0) {
      return hasAuthCode ? ['code'] : []
    }
    for (const t of raw) {
      if (t !== 'code') {
        throw new BadRequestError(`unsupported response_type: ${t}`)
      }
    }
    if (!hasAuthCode) {
      throw new BadRequestError(
        'response_type code requires the authorization_code grant',
      )
    }
    return ['code']
  }

  private resolveScopes(scope?: string): string[] {
    const mcp = new Set(this.appConfig.mcpScopes || [])
    const memberAllowed = new Set(
      this.scopeValidatorService.getAllowedScopeNamesForRole(false),
    )
    // With no scope asked for (Cursor registers this way), the client gets the /mcp tool scopes discovery advertises in
    // scopes_supported, offline_access included, plus the agent preset. Otherwise its /authorize request for scopes_supported
    // is partly refused and it never gets a refresh token. Only what this instance's MCP_SCOPES enables and a member may
    // hold is offered (code:write, when not enabled, is left out); a scope asked for by name and not allowed is still refused.
    const requested = scope
      ? this.scopeValidatorService.parseScopes(scope)
      : [...new Set<string>([...McpToolScopes, ...AgentMcpScopes])].filter(
          (s) => memberAllowed.has(s) && (mcp.size === 0 || mcp.has(s)),
        );

    const granted: string[] = []
    for (const s of requested) {
      if (RetiredTokenScopes.has(s)) {
        throw new InvalidScopeError(RETIRED_SCOPE_MESSAGE);
      }
      if (!memberAllowed.has(s)) {
        throw new InvalidScopeError(`scope is not allowed: ${s}`)
      }
      if (mcp.size > 0 && !mcp.has(s)) {
        throw new InvalidScopeError(`scope is not in MCP_SCOPES: ${s}`)
      }
      granted.push(s)
    }
    if (granted.length === 0) {
      throw new InvalidScopeError('at least one scope is required')
    }
    return granted
  }
}
