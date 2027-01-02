import { CONNECTOR_INGEST_SCOPE } from '../../../libs/utils/ingest-scope';
import { INGEST_APP_CLIENT_ID_PREFIX } from '../constants/constants';
import { injectable, inject } from 'inversify';
import { Request, Response, NextFunction } from 'express';
import { Logger } from '../../../libs/services/logger.service';
import { forOrg, getCurrentOrgId } from '../../../libs/context/orgContext';
import { getIdentityLookup } from '../../../libs/repositories/identity-lookup';
import { docStore } from '../../../libs/repositories/store-select';
import {
  OAuthAppService,
  APP_WORKSPACE_MISMATCH_MESSAGE,
  UNKNOWN_CLIENT_MESSAGE,
  isAppUsableInOrg,
} from '../services/oauth.app.service';
import { OAuthTokenService } from '../services/oauth_token.service';
import { AuthorizationCodeService } from '../services/authorization_code.service';
import { ScopeValidatorService } from '../services/scope.validator.service';
import {
  InvalidGrantError,
  InvalidClientError,
  InvalidRequestError,
  UnsupportedGrantTypeError,
  UnauthorizedClientError,
  InvalidScopeError,
  AccessDeniedError,
  InvalidRedirectUriError,
  DeviceGrantError,
} from '../../../libs/errors/oauth.errors';
import {
  BadRequestError,
  ForbiddenError,
  NotFoundError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import { BaseError } from '../../../libs/errors/base.error';
import {
  AuthorizeRequest,
  TokenRequest,
  TokenResponse,
  ConsentData,
} from '../types/oauth.types';
import {
  answerOAuthServerFailure,
  isOAuthRefusal,
  logOAuthRefusal,
  logOAuthServerFailure,
  OAUTH_SERVER_FAILURE,
  oauthErrorBody,
  oauthErrorCode,
} from '../utils/oauth-failure';
import { markRequestError } from '../../../libs/middlewares/access-log.middleware';
import { clientCredentials } from '../utils/client-credentials';
import { getUserRepository } from '../../../libs/repositories/user';
import { idOf, isValidId } from '../../../libs/repositories/ids';
import { getOrgRepository } from '../../../libs/repositories/org';
import {
  isKnowledgeLimitWithin,
  readStoredKnowledgeLimit,
  toKnowledgeLimit,
} from '../types/knowledge_limit';
import { OAuthDcrService } from '../services/oauth.dcr.service';
import {
  ClientMetadataUnavailableError,
  isClientIdMetadataUrl,
} from '../services/client_metadata_document';
import {
  ClientAssertionReplayStoreError,
  clientIdOfAssertion,
} from '../services/client_assertion';
import { OAuthDeviceService } from '../services/oauth.device.service';
import { AgentRegistrationService } from '../services/agent-registration.service';
import {
  AGENT_CLAIM_GRANT,
  JWT_BEARER_GRANT,
} from '../constants/agent-auth.constants';
import { TokenExchangeService } from '../services/token-exchange.service';
import { clientLogoDataUri } from '../services/client-logo';
import {
  CLIENT_CREDENTIALS_UNREADABLE_LIMIT_MESSAGE,
  clientCredentialsKnowledgeLimit,
} from '../services/client-credentials-knowledge-limit';
import { emitPlatformEvent } from '../../../libs/platform-events';
import { requestClient } from '../../../libs/utils/request-client.utils';

interface AuthenticatedRequest extends Request {
  user?: {
    userId: string;
    orgId: string;
    email: string;
    fullName?: string;
    accountType?: string;
  };
}

@injectable()
export class OAuthProviderController {
  constructor(
    @inject('Logger') private logger: Logger,
    @inject('OAuthAppService') private oauthAppService: OAuthAppService,
    @inject('OAuthTokenService') private oauthTokenService: OAuthTokenService,
    @inject('AuthorizationCodeService')
    private authorizationCodeService: AuthorizationCodeService,
    @inject('ScopeValidatorService')
    private scopeValidatorService: ScopeValidatorService,
    @inject('OAuthDcrService') private oauthDcrService: OAuthDcrService,
    @inject('OAuthDeviceService')
    private oauthDeviceService: OAuthDeviceService,
    @inject('TokenExchangeService')
    private tokenExchangeService: TokenExchangeService,
    @inject('AgentRegistrationService')
    private agentRegistrationService: AgentRegistrationService,
  ) {}

  /**
   * Authorization endpoint - GET /oauth/authorize
   * Initiates OAuth flow, shows consent page
   * @see RFC 6749 Section 4.1.1 - Authorization Request
   */
  async authorize(
    req: AuthenticatedRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    const query = req.query as unknown as AuthorizeRequest;

    // RFC 6749 Section 4.1.2.1: MUST validate client_id and redirect_uri
    // BEFORE redirecting any error. If invalid, show error directly.
    let app;
    let validatedRedirectUri: string | null = null;
    // Bound from the verified session by the middleware in front of this route.
    const callerOrgId = getCurrentOrgId() ?? '';

    try {
      // Looked up within the caller's workspace, before the redirect URI: a client of
      // another workspace must answer exactly as an unknown one, whatever URI is sent.
      ({ app } = await this.oauthDcrService.resolveAuthorizeClient(
        query.client_id,
        callerOrgId,
      ));
      if (!req.user || !callerOrgId || !isAppUsableInOrg(app, callerOrgId)) {
        throw new InvalidClientError(UNKNOWN_CLIENT_MESSAGE);
      }

      // Validate redirect URI - MUST be done before any error redirect
      this.oauthAppService.validateRedirectUriForApp(app, query.redirect_uri);
      validatedRedirectUri = query.redirect_uri;
    } catch (error) {
      // Only someone who also belongs to the owning workspace is told to switch to it,
      // and only when the build supplies the fields for that.
      if (error instanceof InvalidClientError && req.user && callerOrgId) {
        const details = await this.oauthAppService.workspaceSwitchDetails(
          query.client_id,
          {
            userId: req.user.userId,
            email: req.user.email,
            orgId: callerOrgId,
          },
        );
        if (details) {
          this.logger.debug('oauth.request.refused', {
            code: 'access_denied',
          });
          markRequestError(res, 'forbidden');
          res.status(403).json({
            ...details,
            error: 'access_denied',
            error_description: APP_WORKSPACE_MISMATCH_MESSAGE,
          });
          return;
        }
      }
      // RFC 6749 Section 4.1.2.1: If redirect_uri is invalid/missing or client_id is invalid,
      // MUST NOT redirect. Display error directly to user.
      if (
        error instanceof InvalidClientError ||
        error instanceof InvalidRedirectUriError
      ) {
        res.status(400).json({
          error:
            error instanceof InvalidClientError
              ? 'invalid_client'
              : 'invalid_request',
          error_description: error.message,
        });
        return;
      }
      next(error);
      return;
    }

    try {
      this.oauthTokenService.audienceFor(query.resource);

      // Parse and validate scopes. With none asked for, the consent page offers every scope the app may hold (for a
      // dynamically registered client, what it was given at registration), and the POST carries the ones left ticked.
      const scope = (query.scope ?? '').trim();
      const requestedScopes =
        scope !== ''
          ? this.scopeValidatorService.parseScopes(scope)
          : [...app.allowedScopes];
      const { granted, notGranted } =
        this.scopeValidatorService.resolveGrantedScopes(
          requestedScopes,
          app.allowedScopes,
        );
      // Scope left out and nothing to offer (the app may hold no scope, or only retired ones): refused here, since
      // such a consent page would have no scope to post for approve or deny. A request that names its scopes keeps its
      // consent page, whose Deny posts them back.
      if (scope === '' && granted.length === 0) {
        throw new InvalidScopeError('The app is not allowed any scope');
      }

      // RFC 9700: PKCE is REQUIRED for public clients
      if (!app.isConfidential && !query.code_challenge) {
        const redirectUrl = new URL(validatedRedirectUri);
        redirectUrl.searchParams.set('error', 'invalid_request');
        redirectUrl.searchParams.set(
          'error_description',
          'PKCE code_challenge is required for public clients',
        );
        if (query.state) {
          redirectUrl.searchParams.set('state', query.state);
        }
        res.json({ redirectUrl: redirectUrl.toString() });
        return;
      }

      // Build consent data
      const user = req.user;
      const toScopeInfo = (scopes: string[]): ConsentData['scopes'] =>
        this.scopeValidatorService.getScopeDefinitions(scopes).map((s) => ({
          name: s.name,
          description: s.description,
          category: s.category,
        }));
      const org = await getOrgRepository().getNames(user.orgId);
      const workspaceName = org?.shortName || org?.registeredName;
      // Any member may register an app under any name, so the consent page
      // says who did. A dynamically registered client has no such person.
      const registeredBy =
        app.isDynamic === true || !isValidId(idOf(app.createdBy))
          ? undefined
          : (
              await getUserRepository().listNamesByIds(user.orgId, [
                idOf(app.createdBy),
              ])
            )[0];
      const registeredByLabel = registeredBy?.fullName || registeredBy?.email;
      // Served inline, so a deployment's image policy cannot block the app's logo host.
      const logoUrl = await clientLogoDataUri(app.logoUrl);

      const consentData: ConsentData = {
        app: {
          name: app.name,
          description: app.description,
          logoUrl,
          homepageUrl: app.homepageUrl,
          privacyPolicyUrl: app.privacyPolicyUrl,
          isDynamic: app.isDynamic === true,
          ...(isClientIdMetadataUrl(app.clientId)
            ? { clientIdHost: new URL(app.clientId).host }
            : {}),
          ...(registeredByLabel ? { registeredBy: registeredByLabel } : {}),
          knowledgeLimit: toKnowledgeLimit(app.knowledgeLimit),
        },
        scopes: toScopeInfo(granted),
        notGrantedScopes: toScopeInfo(notGranted),
        user: {
          email: user.email,
          name: user.fullName,
        },
        workspace: workspaceName ? { name: workspaceName } : undefined,
        redirectUri: query.redirect_uri,
        state: query.state,
      };

      // Return consent data for frontend to display
      // The frontend will show a consent page and POST back to /authorize
      res.json({
        requiresConsent: true,
        consentData,
        // Include PKCE params for the POST request
        codeChallenge: query.code_challenge,
        codeChallengeMethod: query.code_challenge_method,
      });
    } catch (error) {
      // Now we can safely redirect errors since redirect_uri is validated
      const refused = isOAuthRefusal(error);
      if (refused) this.logRefusal(error);
      else logOAuthServerFailure(this.logger, res, error);
      const errorResponse = refused
        ? oauthErrorBody(error, query.state)
        : {
            error: 'server_error',
            error_description: OAUTH_SERVER_FAILURE,
            state: query.state,
          };
      const redirectUrl = new URL(validatedRedirectUri);
      redirectUrl.searchParams.set('error', errorResponse.error);
      if (errorResponse.error_description) {
        redirectUrl.searchParams.set(
          'error_description',
          errorResponse.error_description,
        );
      }
      if (errorResponse.state) {
        redirectUrl.searchParams.set('state', errorResponse.state);
      }
      res.json({ redirectUrl: redirectUrl.toString() });
    }
  }

  /**
   * Authorization consent submission - POST /oauth/authorize
   */
  async authorizeConsent(
    req: AuthenticatedRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const {
        client_id,
        redirect_uri,
        scope,
        state,
        code_challenge,
        code_challenge_method,
        consent, // 'granted' or 'denied'
      } = req.body;

      // Within the caller's workspace, before the redirect URI, as on the GET.
      const callerOrgId = getCurrentOrgId() ?? '';
      const client = await this.oauthDcrService.resolveAuthorizeClient(
        client_id,
        callerOrgId,
      );
      const { app } = client;
      if (!req.user || !callerOrgId || !isAppUsableInOrg(app, callerOrgId)) {
        throw new InvalidClientError(UNKNOWN_CLIENT_MESSAGE);
      }

      // Validate redirect URI
      this.oauthAppService.validateRedirectUriForApp(app, redirect_uri);

      // Check consent
      if (consent !== 'granted') {
        const redirectUrl = new URL(redirect_uri);
        redirectUrl.searchParams.set('error', 'access_denied');
        redirectUrl.searchParams.set(
          'error_description',
          'The user denied the authorization request',
        );
        redirectUrl.searchParams.set('state', state);
        res.json({ redirectUrl: redirectUrl.toString() });
        return;
      }

      const user = req.user;

      // The GET step already rejects this, but the POST is what issues the
      // code, so a caller that skips the GET must be stopped here too.
      if (!app.isConfidential && !code_challenge) {
        const redirectUrl = new URL(redirect_uri);
        redirectUrl.searchParams.set('error', 'invalid_request');
        redirectUrl.searchParams.set(
          'error_description',
          'PKCE code_challenge is required for public clients',
        );
        redirectUrl.searchParams.set('state', state);
        res.json({ redirectUrl: redirectUrl.toString() });
        return;
      }

      // Parse and validate scopes
      const requestedScopes = this.scopeValidatorService.parseScopes(scope);
      const { granted } = this.scopeValidatorService.resolveGrantedScopes(
        requestedScopes,
        app.allowedScopes,
      );

      // A metadata document client is stored only now, once the person has consented.
      await client.store({ orgId: user.orgId, userId: user.userId });

      // Generate authorization code
      const code = await this.authorizationCodeService.generateCode(
        client_id,
        user.userId,
        user.orgId,
        redirect_uri,
        granted,
        code_challenge,
        code_challenge_method,
        toKnowledgeLimit(app.knowledgeLimit),
      );

      // Build redirect URL with code
      const redirectUrl = new URL(redirect_uri);
      redirectUrl.searchParams.set('code', code);
      redirectUrl.searchParams.set('state', state);

      res.json({ redirectUrl: redirectUrl.toString() });
    } catch (error) {
      next(error);
    }
  }

  /**
   * Token endpoint - POST /oauth/token
   */
  async token(req: Request, res: Response, _next: NextFunction): Promise<void> {
    try {
      const tokenRequest: TokenRequest = req.body;

      const credentials = clientCredentials(req);
      let clientId = credentials.clientId ?? '';
      const clientSecret = credentials.clientSecret;

      // Token exchange is handled before the client_id requirement, and that
      // is not an oversight. Every other grant here is a registered client
      // proving who it is; this one authenticates with the service token it
      // presents, which already carries a verified identity and the scopes
      // that bound it. Demanding a client_id as well would mean handing the
      // service-token app's secret to every integration, which would be a
      // second credential with more reach than the first.
      if (
        tokenRequest.grant_type ===
        'urn:ietf:params:oauth:grant-type:token-exchange'
      ) {
        const exchanged = await this.tokenExchangeService.exchange({
          subjectToken: tokenRequest.subject_token ?? '',
          subjectTokenType: tokenRequest.subject_token_type,
          requestedSubject: tokenRequest.requested_subject,
          scope: tokenRequest.scope,
        });
        res.setHeader('Cache-Control', 'no-store');
        res.setHeader('Pragma', 'no-cache');
        res.json(exchanged);
        return;
      }

      // The agent grants, like token exchange, authenticate with the credential they present (claim_token, assertion): no client_id.
      if (
        tokenRequest.grant_type === AGENT_CLAIM_GRANT ||
        tokenRequest.grant_type === JWT_BEARER_GRANT
      ) {
        const issued =
          tokenRequest.grant_type === AGENT_CLAIM_GRANT
            ? await this.agentRegistrationService.claimGrant(
                tokenRequest.claim_token ?? '',
              )
            : await this.agentRegistrationService.jwtBearerGrant(
                tokenRequest.assertion ?? '',
              );
        res.setHeader('Cache-Control', 'no-store');
        res.setHeader('Pragma', 'no-cache');
        res.json(issued);
        return;
      }

      // A private_key_jwt client may send no client_id: its assertion names it (RFC 7521 section 4.2).
      // `client_id` is optional in the request body, whatever TokenRequest says.
      if (
        ((clientId as string | undefined) ?? '') === '' &&
        tokenRequest.client_assertion !== undefined
      ) {
        clientId = clientIdOfAssertion(tokenRequest.client_assertion) ?? '';
      }
      if (!clientId) {
        throw new InvalidClientError('client_id is required');
      }
      if (
        tokenRequest.client_assertion !== undefined &&
        clientIdOfAssertion(tokenRequest.client_assertion) !== clientId
      ) {
        throw new InvalidClientError(
          'client_assertion is for a different client',
        );
      }

      // Metadata document clients authenticate with what their document declares; other clients
      // are checked inside each grant, as before.
      if (
        tokenRequest.grant_type === 'authorization_code' ||
        tokenRequest.grant_type === 'refresh_token'
      ) {
        await this.oauthDcrService.authenticateMetadataClient(
          clientId,
          tokenRequest,
        );
      }

      const grant = async (): Promise<TokenResponse> => {
        switch (tokenRequest.grant_type) {
          case 'authorization_code':
            return await this.handleAuthorizationCodeGrant(
              clientId,
              clientSecret,
              tokenRequest,
            );

          case 'client_credentials':
            return await this.handleClientCredentialsGrant(
              clientId,
              clientSecret!,
              tokenRequest,
            );

          case 'refresh_token':
            return await this.handleRefreshTokenGrant(
              clientId,
              clientSecret,
              tokenRequest,
            );

          case 'urn:ietf:params:oauth:grant-type:device_code':
            return await this.oauthDeviceService.poll(
              clientId,
              clientSecret,
              tokenRequest.device_code || '',
            );

          case 'urn:ietf:params:oauth:grant-type:token-exchange': // answered above
          case AGENT_CLAIM_GRANT: // answered above
          case JWT_BEARER_GRANT: // answered above
          default:
            throw new UnsupportedGrantTypeError(
              `Unsupported grant_type: ${tokenRequest.grant_type}`,
            );
        }
      };

      // The endpoint has no session: on PostgreSQL the grant runs as the org that granted it (the org of the authorization code, the
      // refresh token or the device authorization).
      const tokenResponse = await this.runGrantInOrg(
        tokenRequest,
        clientId,
        grant,
      );

      // Set cache headers as per RFC 6749
      res.setHeader('Cache-Control', 'no-store');
      res.setHeader('Pragma', 'no-cache');

      res.json(tokenResponse);

      // A refresh renews a grant already counted, so only first issuance is recorded.
      if (tokenRequest.grant_type !== 'refresh_token') {
        emitPlatformEvent('oauth.token.issued', {
          grantType: tokenRequest.grant_type,
          clientId,
          ...requestClient(req.headers),
        });
      }
    } catch (error) {
      // RFC 6749 5.2: a client that authenticated with the Authorization header is told the scheme.
      this.challengeBasic(req, res, error);
      // Our failure while checking a service token is 503, as on /introspect: the caller keeps the token and retries.
      const exchange =
        (req.body as Partial<TokenRequest> | undefined)?.grant_type ===
        'urn:ietf:params:oauth:grant-type:token-exchange';
      this.answerFailure(res, error, exchange ? 503 : 500);
    }
  }

  /** Runs a grant as the org that granted it (PostgreSQL); Mongo needs no org. */
  private async runGrantInOrg(
    tokenRequest: {
      grant_type: string;
      code?: string;
      refresh_token?: string;
      device_code?: string;
    },
    clientId: string,
    grant: () => Promise<TokenResponse>,
  ): Promise<TokenResponse> {
    if (docStore() !== 'postgres') return grant();
    const lookup = getIdentityLookup();
    let orgId: string | null = null;
    if (tokenRequest.grant_type === 'authorization_code' && tokenRequest.code)
      orgId = await lookup.resolveCodeOrg(tokenRequest.code, clientId);
    else if (
      tokenRequest.grant_type === 'refresh_token' &&
      tokenRequest.refresh_token
    )
      orgId = await lookup.resolveRefreshOrg(tokenRequest.refresh_token);
    else if (tokenRequest.grant_type === 'client_credentials')
      orgId = (await lookup.resolveClient(clientId))?.orgId ?? null;
    else if (
      tokenRequest.grant_type ===
        'urn:ietf:params:oauth:grant-type:device_code' &&
      tokenRequest.device_code
    )
      orgId = await lookup.resolveDeviceOrg(tokenRequest.device_code, clientId);
    return orgId ? forOrg(orgId, 'oauth.token', grant) : grant();
  }

  /**
   * Token revocation endpoint - POST /oauth/revoke
   * @see RFC 7009 - OAuth 2.0 Token Revocation
   */
  async revoke(
    req: Request,
    res: Response,
    _next: NextFunction,
  ): Promise<void> {
    try {
      const { token, token_type_hint } = req.body as {
        token: string;
        token_type_hint?: 'refresh_token' | 'access_token';
      };

      // An agent's assertion or access token is its own credential: it has no client_id to authenticate.
      if (await this.oauthTokenService.revokeAgentToken(token)) {
        res.status(200).send();
        return;
      }
      const { clientId: client_id, clientSecret: client_secret } =
        clientCredentials(req);
      if (!client_id) {
        throw new InvalidClientError('client_id is required');
      }

      // RFC 7009: authenticate the client. A public client (the first-party
      // device app) has no secret and is identified by client_id alone, as the
      // token and refresh grants do; hashing its absent secret used to throw,
      // and the catch below answered 200 without revoking anything.
      const app = await this.oauthAppService.getAppByClientId(client_id);
      if (app.isConfidential) {
        if (typeof client_secret !== 'string' || client_secret === '') {
          throw new InvalidClientError(
            'client_secret required for confidential clients',
          );
        }
        await this.oauthAppService.verifyClientCredentials(
          client_id,
          client_secret,
        );
      }

      // RFC 7009: Revoke token with ownership verification
      // The revokeToken method now validates the token was issued to this client
      await this.oauthTokenService.revokeToken(
        token,
        client_id,
        token_type_hint,
      );

      // RFC 7009: Always return 200 OK, even if token was invalid/already revoked
      res.status(200).send();
    } catch (error) {
      if (
        error instanceof InvalidClientError ||
        error instanceof InvalidRequestError
      ) {
        this.challengeBasic(req, res, error);
        this.answerRefusal(res, error);
        return;
      }
      // RFC 7009 2.2: an invalid token is not an error. 2.2.1: when we could not
      // revoke, 503, so the client keeps treating the token as live and retries.
      if (isOAuthRefusal(error)) {
        res.status(200).send();
        return;
      }
      answerOAuthServerFailure(this.logger, res, error, 503);
    }
  }

  /**
   * Token introspection endpoint - POST /oauth/introspect
   * @see RFC 7662 - OAuth 2.0 Token Introspection
   */
  async introspect(
    req: Request,
    res: Response,
    _next: NextFunction,
  ): Promise<void> {
    try {
      const { token } = req.body;
      const { clientId: client_id, clientSecret: client_secret } =
        clientCredentials(req);
      if (!client_id) {
        throw new InvalidClientError('client_id is required');
      }

      // RFC 7662: authenticate the client. A public client (the first-party
      // agent app) has no secret and is identified by client_id alone, as in
      // revoke; introspectToken still answers only for its own tokens.
      const app = await this.oauthAppService.getAppByClientId(client_id);
      if (app.isConfidential) {
        await this.oauthAppService.verifyClientCredentials(
          client_id,
          client_secret as string,
        );
      }

      // RFC 7662: Introspect token with ownership verification
      // The introspectToken method now validates the token was issued to this client
      const result = await this.oauthTokenService.introspectToken(
        token,
        client_id,
      );

      res.json(result);
    } catch (error) {
      if (
        error instanceof InvalidClientError ||
        error instanceof InvalidRequestError
      ) {
        this.challengeBasic(req, res, error);
        this.answerRefusal(res, error);
        return;
      }
      // RFC 7662 2.3: an answer we could not compute is an error, never `active: false` (the caller would drop the token).
      if (!isOAuthRefusal(error)) {
        answerOAuthServerFailure(this.logger, res, error, 503);
        return;
      }
      // RFC 7662 2.2: a refused token is inactive, told apart from nothing else.
      res.json({ active: false });
    }
  }

  /**
   * RFC 7591 Dynamic Client Registration — POST /oauth2/register
   */
  async register(
    req: Request,
    res: Response,
    _next: NextFunction,
  ): Promise<void> {
    try {
      const created = await this.oauthDcrService.register(req.body);
      res.status(201).json(created);
    } catch (error) {
      if (error instanceof ForbiddenError) {
        res.status(403).json({
          error: 'access_denied',
          error_description: error.message,
        });
        return;
      }
      // RFC 7591 3.2.2
      if (
        error instanceof BadRequestError ||
        error instanceof InvalidScopeError ||
        error instanceof InvalidRedirectUriError
      ) {
        res.status(400).json({
          error:
            error instanceof InvalidRedirectUriError
              ? 'invalid_redirect_uri'
              : 'invalid_client_metadata',
          error_description: error.message,
        });
        return;
      }
      this.answerFailure(res, error);
    }
  }

  /**
   * RFC 8628 Device Authorization — POST /oauth2/device_authorization
   */
  async deviceAuthorization(
    req: Request,
    res: Response,
    _next: NextFunction,
  ): Promise<void> {
    try {
      const { client_id, scope } = req.body;
      const frontendUrl = (req as Request & { oauthFrontendUrl?: string })
        .oauthFrontendUrl;
      if (!frontendUrl) {
        // eslint-disable-next-line no-restricted-syntax -- our fault, not the caller's: answered as the 500 sentence
        throw new Error('frontendUrl is not configured');
      }
      const result = await this.oauthDeviceService.createAuthorization(
        client_id,
        scope,
        frontendUrl,
      );
      res.status(200).json(result);
    } catch (error) {
      this.answerFailure(res, error);
    }
  }

  /**
   * Authenticated lookup of a device user_code for the consent page.
   */
  async deviceVerify(
    req: AuthenticatedRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const user = req.user!;
      const consentData = await this.oauthDeviceService.getConsentData(
        req.body.user_code,
      );
      consentData.user = {
        email: user.email,
        name: user.fullName,
      };
      res.json({ requiresConsent: true, consentData });
    } catch (error) {
      if (error instanceof NotFoundError || error instanceof BadRequestError) {
        res.status(400).json({
          error: 'invalid_request',
          error_description: error.message,
        });
        return;
      }
      if (error instanceof DeviceGrantError) {
        res.status(400).json(oauthErrorBody(error));
        return;
      }
      next(error);
    }
  }

  async deviceConsent(
    req: AuthenticatedRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const user = req.user!;
      if (req.body.consent !== 'granted' && req.body.consent !== 'denied') {
        throw new BadRequestError('consent must be granted or denied');
      }
      const consent = req.body.consent;
      await this.oauthDeviceService.approve(
        req.body.user_code,
        user.userId,
        user.orgId,
        consent,
      );
      res.json({ ok: true, consent });
    } catch (error) {
      if (error instanceof NotFoundError || error instanceof BadRequestError) {
        res.status(400).json({
          error: 'invalid_request',
          error_description: error.message,
        });
        return;
      }
      if (error instanceof DeviceGrantError) {
        res.status(400).json(oauthErrorBody(error));
        return;
      }
      next(error);
    }
  }

  // Private helper methods

  private async handleAuthorizationCodeGrant(
    clientId: string,
    clientSecret: string | undefined,
    request: TokenRequest,
  ): Promise<TokenResponse> {
    if (!request.code) {
      throw new InvalidGrantError('code is required');
    }
    if (!request.redirect_uri) {
      throw new InvalidGrantError('redirect_uri is required');
    }
    // Checked before the code is spent, so a bad resource does not cost the client its code.
    const audience = this.oauthTokenService.audienceFor(request.resource);

    // Get app
    const app = await this.oauthAppService.getAppByClientId(clientId);

    // Verify grant type is allowed
    if (!this.oauthAppService.isGrantTypeAllowed(app, 'authorization_code')) {
      throw new UnauthorizedClientError(
        'authorization_code grant not allowed for this app',
      );
    }

    // Confidential clients must provide client_secret
    if (app.isConfidential) {
      if (!clientSecret) {
        throw new InvalidClientError(
          'client_secret required for confidential clients',
        );
      }
      await this.oauthAppService.verifyClientCredentials(
        clientId,
        clientSecret,
      );
    }

    // Exchange code for tokens
    const codeResult = await this.authorizationCodeService.exchangeCode(
      request.code,
      clientId,
      request.redirect_uri,
      request.code_verifier,
      app.isConfidential,
    );

    if (!isAppUsableInOrg(app, codeResult.orgId)) {
      throw new InvalidGrantError(APP_WORKSPACE_MISMATCH_MESSAGE);
    }

    // The user agreed to the limit the code was issued under, and its tokens
    // carry that limit. The app may have widened since; a narrowing revokes
    // tokens but cannot reach a code, so it is refused here.
    if (
      !isKnowledgeLimitWithin(codeResult.knowledgeLimit, app.knowledgeLimit)
    ) {
      throw new InvalidGrantError(
        "The application's permissions changed after you allowed it. Sign in again.",
      );
    }

    // Look up user details to embed in token
    let fullName: string | undefined;
    let accountType: string | undefined;
    if (codeResult.userId) {
      const user = await getUserRepository().getLiveFields(
        codeResult.orgId,
        codeResult.userId,
        ['fullName'],
      );
      if (user) {
        fullName = user.fullName;
      }

      const org = await getOrgRepository().getAccountType(codeResult.orgId);
      if (org) {
        accountType = org.accountType;
      }
    }

    // The code may predate an edit that removed scopes from the app; the
    // revocation that edit triggers cannot reach a token minted after it.
    const tokens = await this.oauthTokenService.generateTokens(
      app,
      codeResult.userId,
      codeResult.orgId,
      this.scopeValidatorService.getGrantedScopes(
        codeResult.scopes,
        app.allowedScopes,
      ),
      true,
      fullName,
      accountType,
      {
        recheckAppScopes: true,
        grantedKnowledgeLimit: codeResult.knowledgeLimit ?? null,
        audience,
      },
    );

    // A replay of this code that ran while the tokens were being minted could
    // not revoke them yet; it left a flag, so the winner takes its own pair back.
    if (
      await this.authorizationCodeService.wasReplayed(request.code, clientId)
    ) {
      await this.oauthTokenService.revokeToken(
        tokens.accessToken,
        clientId,
        'access_token',
      );
      if (tokens.refreshToken) {
        await this.oauthTokenService.revokeToken(
          tokens.refreshToken,
          clientId,
          'refresh_token',
        );
      }
      throw new InvalidGrantError('Authorization code has already been used');
    }

    return {
      access_token: tokens.accessToken,
      token_type: tokens.tokenType,
      expires_in: tokens.expiresIn,
      refresh_token: tokens.refreshToken,
      scope: tokens.scope,
    };
  }

  private async handleClientCredentialsGrant(
    clientId: string,
    clientSecret: string,
    request: TokenRequest,
  ): Promise<TokenResponse> {
    // Verify client credentials
    const app = await this.oauthAppService.verifyClientCredentials(
      clientId,
      clientSecret,
    );

    // Verify grant type is allowed
    if (!this.oauthAppService.isGrantTypeAllowed(app, 'client_credentials')) {
      throw new UnauthorizedClientError(
        'client_credentials grant not allowed for this app',
      );
    }

    // Parse requested scopes
    let scopes = app.allowedScopes;
    if (request.scope) {
      // A scope named twice is granted once.
      const requestedScopes = [
        ...new Set(this.scopeValidatorService.parseScopes(request.scope)),
      ];
      // A push client holds one scope that no other path may validate: it can name that one and nothing else.
      if (app.clientId.startsWith(INGEST_APP_CLIENT_ID_PREFIX)) {
        if (requestedScopes.some((s) => s !== CONNECTOR_INGEST_SCOPE)) {
          throw new InvalidScopeError('Scopes not allowed for this app');
        }
      } else {
        this.scopeValidatorService.validateScopesForApp(
          requestedScopes,
          app.allowedScopes,
        );
      }
      scopes = requestedScopes;
    }

    // Filter out user-specific scopes (openid, profile, email, offline_access)
    const filteredScopes = scopes.filter(
      (s) => !['openid', 'profile', 'email', 'offline_access'].includes(s),
    );

    let fullName: string | undefined;
    let accountType: string | undefined;

    // The identity these tokens will act as: the application's chosen service
    // account where one is set, its creator otherwise. Checked here rather
    // than only at mint time, because this grant hands out a bearer that
    // authenticates as that identity for as long as it lives.
    const identityId = app.tokenIdentityUserId ?? app.createdBy;
    if (identityId) {
      const identity = await getUserRepository().getLiveFields(
        app.orgId,
        identityId,
        ['fullName', 'isDisabled', 'restoreOpId'],
      );

      // Refused rather than issued against an identity that cannot be used.
      // A client_credentials token is stored without a userId, so it is not
      // reached by the revocation that runs when a service account is
      // deleted, disabled or restored — which means one issued now would
      // outlive those decisions instead of being cleaned up by them.
      if (!identity) {
        throw new UnauthorizedClientError(
          'The identity this application acts as no longer exists',
        );
      }
      if (identity.isDisabled === true) {
        throw new UnauthorizedClientError(
          'The identity this application acts as is disabled',
        );
      }
      if (identity.restoreOpId !== undefined && identity.restoreOpId !== null) {
        throw new ServiceUnavailableError(
          'The identity this application acts as is being restored. Try again once that has finished.',
        );
      }
      fullName = identity.fullName;
    }

    const org = await getOrgRepository().getAccountType(app.orgId);
    if (org) {
      accountType = org.accountType;
    }

    // Three empty lists mean nothing at all, not everything, so a stored
    // limit that names nothing (or cannot be read) gets no token instead of
    // falling back to one without a limit.
    const storedLimit = readStoredKnowledgeLimit(app.knowledgeLimit);
    if (storedLimit === 'unreadable') {
      throw new UnauthorizedClientError(
        CLIENT_CREDENTIALS_UNREADABLE_LIMIT_MESSAGE,
      );
    }

    // Generate tokens (no refresh token for client_credentials). The token
    // carries the limit the client_credentials policy gives it, not the app's.
    const tokens = await this.oauthTokenService.generateTokens(
      {
        ...app,
        knowledgeLimit:
          clientCredentialsKnowledgeLimit().tokenLimit(storedLimit),
      },
      null, // No user
      app.orgId,
      filteredScopes,
      false, // No refresh token
      fullName,
      accountType,
      { recheckAppScopes: true },
    );

    return {
      access_token: tokens.accessToken,
      token_type: tokens.tokenType,
      expires_in: tokens.expiresIn,
      scope: tokens.scope,
    };
  }

  private async handleRefreshTokenGrant(
    clientId: string,
    clientSecret: string | undefined,
    request: TokenRequest,
  ): Promise<TokenResponse> {
    if (!request.refresh_token) {
      throw new InvalidGrantError('refresh_token is required');
    }

    // Get app
    const app = await this.oauthAppService.getAppByClientId(clientId);

    // Verify grant type is allowed
    if (!this.oauthAppService.isGrantTypeAllowed(app, 'refresh_token')) {
      throw new UnauthorizedClientError(
        'refresh_token grant not allowed for this app',
      );
    }

    // RFC 6749 Section 6: Confidential clients MUST authenticate
    if (app.isConfidential) {
      if (!clientSecret) {
        throw new InvalidClientError(
          'client_secret required for confidential clients',
        );
      }
      await this.oauthAppService.verifyClientCredentials(
        clientId,
        clientSecret,
      );
    }

    // RFC 9700: For public clients, refresh tokens MUST be sender-constrained
    // or use rotation. We implement rotation in oauthTokenService.refreshTokens()
    // which revokes the old token before issuing new ones.

    // Parse requested scopes (can only reduce, not expand)
    const requestedScopes = request.scope
      ? this.scopeValidatorService.parseScopes(request.scope)
      : undefined;

    // Refresh tokens (implements token rotation per RFC 9700). The agent app's tokens are cut to the current
    // MCP_SCOPES as every other grant of it is: its stored list only ever grows.
    const tokens = await this.oauthTokenService.refreshTokens(
      { ...app, allowedScopes: this.oauthDeviceService.allowedScopesOf(app) },
      request.refresh_token,
      requestedScopes,
      this.oauthTokenService.audienceFor(request.resource),
    );

    return {
      access_token: tokens.accessToken,
      token_type: tokens.tokenType,
      expires_in: tokens.expiresIn,
      refresh_token: tokens.refreshToken,
      scope: tokens.scope,
    };
  }

  /** Answers a failed RFC 6749 endpoint: a refusal with its code, anything else as our failure. */
  private answerFailure(
    res: Response,
    error: unknown,
    ownFailureStatus: 500 | 503 = 500,
  ): void {
    // The client's host, or our replay store, being down is not the client's credentials being
    // wrong: retry, keep the tokens.
    if (
      error instanceof ClientMetadataUnavailableError ||
      error instanceof ClientAssertionReplayStoreError
    ) {
      answerOAuthServerFailure(this.logger, res, error, 503);
      return;
    }
    if (isOAuthRefusal(error)) {
      this.answerRefusal(res, error);
      return;
    }
    // A state that passes (an identity being restored, an instance not set up yet): the client retries, told why in
    // the error's own sentence, which is our wording (an HttpError), as the error middleware would show it.
    if (error instanceof ServiceUnavailableError) {
      answerOAuthServerFailure(this.logger, res, error, 503, error.message);
      return;
    }
    answerOAuthServerFailure(this.logger, res, error, ownFailureStatus);
  }

  private logRefusal(error: BaseError): void {
    logOAuthRefusal(this.logger, oauthErrorCode(error));
  }

  /** RFC 6749 §5.2: a client that failed client_secret_basic gets a Basic challenge. Not on a 503: a metadata host that could not answer refused no credentials. */
  private challengeBasic(req: Request, res: Response, error: unknown): void {
    if (
      error instanceof InvalidClientError &&
      !(error instanceof ClientMetadataUnavailableError) &&
      /^basic /i.test(req.headers?.authorization ?? '')
    )
      res.setHeader('WWW-Authenticate', 'Basic realm="pipeshub"');
  }

  private answerRefusal(res: Response, error: BaseError): void {
    this.logRefusal(error);
    // A submitted client credential that is wrong is the caller's bad request, not an expired session.
    if (error instanceof InvalidClientError)
      markRequestError(res, 'bad_request');
    if (res.headersSent) return;
    res.status(this.getErrorStatusCode(error)).json(oauthErrorBody(error));
  }

  private getErrorStatusCode(error: Error): number {
    if (error instanceof InvalidClientError) return 401;
    if (error instanceof AccessDeniedError) return 403;
    return 400;
  }
}
