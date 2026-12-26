import { injectable, inject } from 'inversify';
import crypto from 'crypto';
import { Request, Response, NextFunction } from 'express';
import { OAuthTokenService } from '../services/oauth_token.service';
import { ScopeValidatorService } from '../services/scope.validator.service';
import {
  OpenIDConfiguration,
  OAuthProtectedResourceMetadata,
  JWKS,
  JWK,
} from '../types/oauth.types';
import { AppConfig } from '../../tokens_manager/config/config';
import { getUserRepository } from '../../../libs/repositories/user';
import type { UserDto } from '../../../libs/repositories/user';
import {
  OAuthRequest,
  buildWwwAuthenticateHeader,
} from '../middlewares/oauth.auth.middleware';
import { FirstPartyDeviceAppService } from '../services/oauth.first_party_device.service';
import {
  agentAuthEnabled,
  AGENT_CLAIM_GRANT,
  JWT_BEARER_GRANT,
} from '../constants/agent-auth.constants';
import { AgentMcpScopes, mcpDiscoveryScopes } from '../config/scopes.config';
import {
  CLIENT_ASSERTION_ALGORITHMS,
  cimdEnabled,
} from '../services/client_metadata_document';
import { renderAuthMd } from '../utils/auth-md';
import {
  answerOAuthServerFailure,
  logOAuthRefusal,
} from '../utils/oauth-failure';
import { Logger } from '../../../libs/services/logger.service';

const logger = Logger.getInstance({ service: 'OAuth Provider' });

/**
 * OpenID Connect Provider Controller
 *
 * Handles OIDC-specific endpoints:
 * - /.well-known/openid-configuration (Discovery)
 * - /.well-known/jwks.json (JSON Web Key Set)
 * - /userinfo (User Info endpoint)
 *
 * @see https://openid.net/specs/openid-connect-discovery-1_0.html
 * @see https://openid.net/specs/openid-connect-core-1_0.html
 */
@injectable()
export class OIDCProviderController {
  constructor(
    @inject('OAuthTokenService') private oauthTokenService: OAuthTokenService,
    @inject('ScopeValidatorService')
    private scopeValidatorService: ScopeValidatorService,
    @inject('AppConfig') private appConfig: AppConfig,
    @inject('FirstPartyDeviceAppService')
    private firstPartyDeviceAppService: FirstPartyDeviceAppService,
    /** Whether this edition offers delegation; see `config.ts`. */
    @inject('DelegationAvailable') private delegationAvailable: boolean,
  ) {}

  /**
   * UserInfo endpoint - GET /oauth2/userinfo
   * Authentication and scope validation handled by OAuthAuthMiddleware
   * @see OpenID Connect Core 1.0 Section 5.3
   */
  async userInfo(
    req: OAuthRequest,
    res: Response,
    _next: NextFunction,
  ): Promise<void> {
    // OAuth data is attached by OAuthAuthMiddleware
    const { oauth } = req;
    const scopes = oauth!.scopes;
    const { userId, orgId } = oauth!.payload;

    // Read as the token's org (the middleware binds it); a token naming none answers no one.
    // Only a live, enabled account answers, as on the rest of the API: removing an account revokes
    // its tokens, but a code exchange already under way can still mint one after the sweep, and
    // disabling an account leaves the tokens it holds in place. The account must be in the token's org.
    // A failed read is our failure, answered as the bearer check on this route answers one (503, retry):
    // a 401 would tell the client to drop a token that may be fine, and Express 4 would leave a rejection unanswered.
    let user: UserDto | null;
    try {
      user = orgId ? await getUserRepository().getLiveById(userId) : null;
    } catch (error) {
      answerOAuthServerFailure(logger, res, error, 503);
      return;
    }
    const refusal =
      !user || user.orgId !== orgId
        ? 'User not found'
        : user.isDisabled
          ? 'This account is disabled'
          : undefined;
    if (!user || refusal !== undefined) {
      logOAuthRefusal(logger, 'invalid_token');
      res.setHeader(
        'WWW-Authenticate',
        buildWwwAuthenticateHeader('invalid_token', refusal),
      );
      res.status(401).json({
        error: 'invalid_token',
        error_description: refusal,
      });
      return;
    }

    // OIDC Core 5.3.2 requires `sub`; clients such as ChatGPT key the connected account on it.
    // `user_id` stays for the clients that read it since it replaced `sub` (#1509).
    const userInfo: Record<string, unknown> = {
      sub: user._id,
      user_id: user._id,
    };

    // Add claims based on scopes
    if (scopes.includes('profile')) {
      // Sign-up stores only fullName; it is not split into given/family names
      // because a split guess is wrong for many names.
      const givenName = user.firstName ?? '';
      const familyName = user.lastName ?? '';
      const joinedName = `${givenName} ${familyName}`.trim();
      userInfo.name =
        joinedName !== '' ? joinedName : (user.fullName ?? '').trim();
      if (givenName !== '') {
        userInfo.given_name = givenName;
      }
      if (familyName !== '') {
        userInfo.family_name = familyName;
      }
      const userDoc = user as unknown as { updatedAt?: Date };
      if (userDoc.updatedAt) {
        userInfo.updated_at = Math.floor(userDoc.updatedAt.getTime() / 1000);
      }
    }

    if (scopes.includes('email')) {
      userInfo.email = user.email;
      userInfo.email_verified = user.hasLoggedIn;
    }

    res.json(userInfo);
  }

  /**
   * OpenID Configuration discovery endpoint
   * GET /.well-known/openid-configuration
   *
   * @see https://openid.net/specs/openid-connect-discovery-1_0.html
   * @see RFC 8414 - OAuth 2.0 Authorization Server Metadata
   */
  async openidConfiguration(
    _req: Request,
    res: Response,
    _next: NextFunction,
  ): Promise<void> {
    const backendUrl = this.appConfig.oauthIssuer;
    const baseUrl = `${backendUrl}/api/v1/oauth2`;
    const dcrEnabled = process.env.PIPESHUB_ENABLE_DCR !== 'false';
    const deviceEnabled = process.env.PIPESHUB_ENABLE_DEVICE_GRANT !== 'false';
    const deviceClientId = deviceEnabled
      ? await this.firstPartyDeviceAppService.getOrCreate()
      : null;

    // Registration follows first-party device login, and needs the app it signs in as.
    const agentAuth = agentAuthEnabled() && deviceClientId !== null;

    const config: OpenIDConfiguration = {
      issuer: this.appConfig.oauthIssuer,
      authorization_endpoint: `${baseUrl}/authorize`,
      token_endpoint: `${baseUrl}/token`,
      userinfo_endpoint: `${baseUrl}/userinfo`,
      revocation_endpoint: `${baseUrl}/revoke`,
      introspection_endpoint: `${baseUrl}/introspect`,
      jwks_uri: `${backendUrl}/.well-known/jwks.json`,
      ...(dcrEnabled ? { registration_endpoint: `${baseUrl}/register` } : {}),
      ...(cimdEnabled() ? { client_id_metadata_document_supported: true } : {}),
      ...(deviceEnabled
        ? { device_authorization_endpoint: `${baseUrl}/device_authorization` }
        : {}),
      ...(deviceClientId
        ? { pipeshub_device_client_id: deviceClientId }
        : {}),
      ...(agentAuth
        ? {
            agent_auth: {
              skill: `${backendUrl}/auth.md`,
              identity_endpoint: `${backendUrl}/api/v1/agent/identity`,
              claim_endpoint: `${backendUrl}/api/v1/agent/identity/claim`,
              identity_types_supported: ['service_auth'],
            },
          }
        : {}),
      scopes_supported: this.scopeValidatorService
        .getAllScopes()
        .map((s) => s.name),
      response_types_supported: ['code'],
      grant_types_supported: [
        'authorization_code',
        'client_credentials',
        'refresh_token',
        ...(deviceEnabled
          ? ['urn:ietf:params:oauth:grant-type:device_code']
          : []),
        ...(agentAuth ? [JWT_BEARER_GRANT, AGENT_CLAIM_GRANT] : []),
        // Service-account delegation, advertised only where it exists.
        // Listing a grant the token endpoint will always refuse would send
        // integrators down a road that ends in an error, and discovery is
        // precisely what they read to decide what to build against.
        ...(this.delegationAvailable
          ? ['urn:ietf:params:oauth:grant-type:token-exchange']
          : []),
      ],
      token_endpoint_auth_methods_supported: [
        'none',
        'client_secret_basic',
        'client_secret_post',
        // Only metadata document clients can use it: registration takes none or a secret.
        ...(cimdEnabled() ? ['private_key_jwt'] : []),
      ],
      ...(cimdEnabled()
        ? {
            token_endpoint_auth_signing_alg_values_supported: [
              ...CLIENT_ASSERTION_ALGORITHMS,
            ],
          }
        : {}),
      // A public client revokes or introspects with its client_id alone.
      revocation_endpoint_auth_methods_supported: [
        'none',
        'client_secret_basic',
        'client_secret_post',
      ],
      introspection_endpoint_auth_methods_supported: [
        'none',
        'client_secret_basic',
        'client_secret_post',
      ],
      subject_types_supported: ['public'],
      // No ID token is issued, but clients refuse a document without this field (the MCP SDK's schema requires it).
      id_token_signing_alg_values_supported: [
        this.oauthTokenService.getAlgorithm(),
      ],
      // The claims of the userinfo endpoint.
      claims_supported: [
        'sub',
        'user_id',
        'name',
        'given_name',
        'family_name',
        'updated_at',
        'email',
        'email_verified',
      ],
      code_challenge_methods_supported: ['S256'],
    };

    res.json(config);
  }

  /**
   * GET /auth.md and /.well-known/auth.md: how an agent gets a credential for
   * this instance and uses it (Markdown). Built from the same settings as
   * discovery, so the two never disagree.
   */
  async authMd(
    _req: Request,
    res: Response,
    next: NextFunction,
    extraSections: (origin: string) => string[],
  ): Promise<void> {
    try {
      const origin = this.appConfig.oauthIssuer;
      const deviceEnabled =
        process.env.PIPESHUB_ENABLE_DEVICE_GRANT !== 'false';
      const offered = new Set(this.appConfig.mcpScopes);
      const deviceClientId = deviceEnabled
        ? await this.firstPartyDeviceAppService.getOrCreate()
        : null;
      res.type('text/markdown; charset=utf-8').send(
        renderAuthMd({
          origin,
          deviceClientId,
          dcrEnabled: process.env.PIPESHUB_ENABLE_DCR !== 'false',
          // Same condition as the agent_auth block in discovery.
          agentSignup: agentAuthEnabled() && deviceClientId !== null,
          agentScopes: AgentMcpScopes.filter((s) => offered.has(s)),
          // The device app's preset adds offline_access where MCP_SCOPES allows it.
          deviceRefreshes: deviceEnabled && offered.has('offline_access'),
          extraSections: extraSections(origin),
        }),
      );
    } catch (error) {
      next(error);
    }
  }

  /**
   * OAuth Protected Resource Metadata endpoint
   * GET /.well-known/oauth-protected-resource
   *
   * @see RFC 9728 - OAuth 2.0 Protected Resource Metadata
   */
  async oauthProtectedResource(
    _req: Request,
    res: Response,
    _next: NextFunction,
  ): Promise<void> {
    const backendUrl = this.appConfig.oauthIssuer;
    const deviceEnabled = process.env.PIPESHUB_ENABLE_DEVICE_GRANT !== 'false';
    const deviceClientId = deviceEnabled
      ? await this.firstPartyDeviceAppService.getOrCreate()
      : null;

    const metadata: OAuthProtectedResourceMetadata = {
      resource: this.oauthTokenService.mcpResource,
      authorization_servers: [backendUrl],
      scopes_supported: mcpDiscoveryScopes(this.appConfig.mcpScopes),
      bearer_methods_supported: ['header'],
      resource_documentation: `${backendUrl}/api/v1/docs`,
      ...(deviceClientId
        ? { pipeshub_device_client_id: deviceClientId }
        : {}),
    };

    res.json(metadata);
  }

  /**
   * JWKS endpoint - GET /.well-known/jwks.json
   * JSON Web Key Set endpoint
   *
   * Returns the public keys used to verify JWT signatures.
   * Only available when using asymmetric algorithms (RS256).
   * For symmetric algorithms (HS256), returns an empty key set.
   *
   * @see https://datatracker.ietf.org/doc/html/rfc7517
   */
  async jwks(_req: Request, res: Response, _next: NextFunction): Promise<void> {
    const algorithm = this.oauthTokenService.getAlgorithm();

    if (algorithm === 'RS256') {
      const publicKey = this.oauthTokenService.getPublicKey();
      const keyId = this.oauthTokenService.getKeyId();

      if (publicKey && keyId) {
        const jwk = this.publicKeyToJWK(publicKey, keyId);
        const jwks: JWKS = { keys: [jwk] };
        res.json(jwks);
        return;
      }
    }

    // For HS256 or if no public key available, return empty JWKS
    res.json({ keys: [] });
  }

  /**
   * Convert PEM public key to JWK format
   */
  private publicKeyToJWK(publicKeyPem: string, kid: string): JWK {
    const publicKeyObject = crypto.createPublicKey(publicKeyPem);
    const jwkExport = publicKeyObject.export({ format: 'jwk' }) as {
      n: string;
      e: string;
    };

    return {
      kty: 'RSA',
      use: 'sig',
      alg: 'RS256',
      kid,
      n: jwkExport.n,
      e: jwkExport.e,
    };
  }
}
