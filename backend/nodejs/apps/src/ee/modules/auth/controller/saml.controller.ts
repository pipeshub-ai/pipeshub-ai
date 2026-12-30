// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import { randomBytes } from 'crypto';
import {
  MultiSamlStrategy,
  passport,
  SamlCacheProvider,
  SamlOptions as SamlConfig,
  SamlProfile as Profile,
  SamlVerifiedCallback as VerifiedCallback,
} from '../utils/passport.adapter';
import { Response, NextFunction, Request } from 'express';
import { AuthSessionRequest } from '../../../../modules/auth/middlewares/types';
import { AuthMethodType } from '../../../../modules/auth/types/auth-method';
import { Logger } from '../../../../libs/services/logger.service';
import {
  BadRequestError,
  ForbiddenError,
  InternalServerError,
  NotFoundError,
  UnauthorizedError,
} from '../../../../libs/errors/http.errors';
import { inject, injectable } from 'inversify';
import {
  ConfigurationManagerCommandOptions,
  ConfigurationManagerServiceCommand,
} from '../../../../libs/commands/configuration_manager/cm.service.command';
import { HttpMethod } from '../../../../libs/enums/http-methods.enum';
import { generateFetchConfigAuthToken } from '../../../../modules/auth/utils/generateAuthToken';
import { AppConfig } from '../../../../modules/tokens_manager/config/config';
import { SSO_AUTH_CONFIG_PATH } from '../../../../modules/auth/services/cm.service';
import { SessionService } from '../../../../modules/auth/services/session.service';
import { forOrg } from '../../../../libs/context/orgContext';
import { getOrgRepository } from '../../../../libs/repositories/org';
import { getOrgAuthConfigRepository } from '../../../../libs/repositories/org-auth-config';
import type {
  AuthStepDto,
  OrgAuthConfigDto,
} from '../../../../libs/repositories/org-auth-config/types';
import type { ICacheService } from '../../../../libs/services/cache/cacheService.interface';
import { assertMethodAllowedAtStep } from '../../../../modules/auth/utils/authMethodGuard';
import {
  isValidCodeChallenge,
  isValidDesktopState,
} from '../services/samlDesktopHandoff.service';

export const samlSsoCallbackUrl = 'api/v1/saml/signIn/callback';

/**
 * Where the identity provider posts its response (the ACS URL): on the public
 * URL, which the SAML settings page also shows the admin to register, so the
 * two always match. A single-host install serves the API on that origin.
 */
export const samlAcsUrl = (frontendUrl: string): string =>
  `${frontendUrl.replace(/\/+$/, '')}/${samlSsoCallbackUrl}`;

export const SAML_LOGOUT_UNSUPPORTED_MESSAGE =
  "Signing out through your identity provider isn't supported. To sign out, use Sign out in PipesHub.";

/** How long a started sign-in may take at the identity provider. */
export const SAML_REQUEST_TTL_SECONDS = 10 * 60;
/** An assertion is accepted at most this long after the identity provider issued it, and once. */
export const SAML_MAX_ASSERTION_AGE_MS = 5 * 60 * 1000;
/** Where a started sign-in's client, PKCE challenge and session are kept, under the AuthnRequest ID. */
export const SAML_REQUEST_NAMESPACE = 'saml_request';
/** node-saml's request IDs and the IDs of assertions already accepted. */
export const SAML_LIBRARY_NAMESPACE = 'saml_cache';

export const isValidEmail = (email: unknown): email is string =>
  typeof email === 'string' && /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email);

/** Whether some step of the policy allows SAML. A stored step may lack its methods. */
export const policyAllowsSaml = (
  steps: readonly Partial<AuthStepDto>[] | undefined,
): boolean =>
  (steps ?? []).some((step) =>
    step.allowedMethods?.some(
      (m) => m.type === (AuthMethodType.SAML_SSO as string),
    ),
  );

/** The organisation's live sign-in policy, read as that organisation. */
export const orgSignInPolicy = (
  orgId: string,
): Promise<OrgAuthConfigDto | null> =>
  forOrg(orgId, 'saml-sign-in', () =>
    getOrgAuthConfigRepository().getLive(orgId),
  );

/** For a desktop sign-in, its deep-link state, which says where to report an error. Unsigned: it decides nothing. */
export interface SamlRelayState {
  client?: string;
  state?: string;
}

/** What `signInViaSAML` saved for the AuthnRequest it sent; the callback trusts this, never RelayState. */
export interface SamlStartedRequest {
  orgId: string;
  sessionToken: string;
  /** The address typed on the sign-in page: the response may only sign in that one. */
  email?: string;
  client?: 'web' | 'desktop';
  state?: string;
  codeChallenge?: string;
}

/** The IdP settings of an organisation, read from the configuration store on each request. */
export interface SamlIdpConfig {
  entryPoint: string;
  cert: string;
  emailKey: string;
}

/** Set on the request by `samlOptionsFor`: the organisation whose IdP checked this response. */
export interface SamlRequestContext {
  /** When the session of this sign-in begins: `signInStart()` from before the assertion was checked. */
  signInStart?: number;
  samlIdp?: { orgId: string; emailKey: string; responseSigned?: boolean };
  samlRequestId?: string;
}

/**
 * Whether the posted assertion says which request it answers. Read unverified, it
 * only picks how node-saml checks the response: such an assertion is held to its
 * request by its own signature, and any other response must be signed whole.
 */
export function assertionNamesRequest(samlResponse: unknown): boolean {
  if (typeof samlResponse !== 'string' || samlResponse === '') return false;
  const xml = Buffer.from(samlResponse, 'base64').toString('utf8');
  return /<(?:[A-Za-z_][\w.-]*:)?SubjectConfirmationData\b[^>]*\sInResponseTo\s*=/.test(
    xml,
  );
}

/** node-saml's cache on the API's shared cache (Redis, or PostgreSQL), so every API process sees one set of IDs. */
export function samlCacheProvider(cache: ICacheService): SamlCacheProvider {
  const namespace = SAML_LIBRARY_NAMESPACE;
  return {
    async saveAsync(key, value) {
      await cache.set(key, value, { namespace, ttl: SAML_REQUEST_TTL_SECONDS });
      return { value, createdAt: Date.now() };
    },
    getAsync: (key) => cache.get<string>(key, { namespace }),
    removeAsync: (key) =>
      key === null
        ? Promise.resolve(null)
        : cache.take<string>(key, { namespace }),
    consumeAsync: (key) => cache.take<string>(key, { namespace }),
    saveIfAbsentAsync: (key, value, expiresAtMs) =>
      cache.setIfAbsent(key, value, {
        namespace,
        ttl: Math.max(1, Math.ceil((expiresAtMs - Date.now()) / 1000)),
      }),
  };
}

@injectable()
export class SamlController {
  private readonly cacheProvider: SamlCacheProvider;

  constructor(
    @inject('AppConfig') private config: AppConfig,
    @inject('Logger') private logger: Logger,
    @inject('SessionService') private sessionService: SessionService,
    @inject('RedisService') private cache: ICacheService,
  ) {
    this.cacheProvider = samlCacheProvider(cache);
  }

  /**
   * The organisation's IdP settings from the configuration store, or null when
   * they are incomplete. Read for every request, so a save reaches every API
   * process at once.
   */
  async idpConfig(orgId: string): Promise<SamlIdpConfig | null> {
    const commandOptions: ConfigurationManagerCommandOptions = {
      uri: `${this.config.cmBackend}/${SSO_AUTH_CONFIG_PATH}`,
      method: HttpMethod.GET,
      headers: {
        Authorization: `Bearer ${await generateFetchConfigAuthToken(
          { orgId, _id: '' },
          this.config.scopedJwtSecret,
        )}`,
        'Content-Type': 'application/json',
      },
    };
    const response = await new ConfigurationManagerServiceCommand(
      commandOptions,
    ).execute();
    if (response.statusCode !== 200) {
      this.logger.warn(`SAML config fetch failed for org ${orgId}`, {
        statusCode: response.statusCode,
      });
      return null;
    }
    const { certificate, entryPoint, emailKey } = (response.data ??
      {}) as Record<string, unknown>;
    if (
      typeof certificate !== 'string' ||
      certificate === '' ||
      typeof entryPoint !== 'string' ||
      entryPoint === '' ||
      typeof emailKey !== 'string' ||
      emailKey === ''
    ) {
      return null;
    }
    return { entryPoint, cert: certificate, emailKey };
  }

  /** The organisation a SAML request is for: the install's own, whose SAML settings these are. */
  private async requestOrgId(): Promise<string | null> {
    // The SAML settings are saved once for the install, so they belong to its
    // organisation. RelayState is unsigned and never chooses the organisation.
    const org = await getOrgRepository().getFirstLive();
    return org ? org._id : null;
  }

  /** The options node-saml checks this request with, from the IdP settings saved now. */
  async samlOptionsFor(req: Request & SamlRequestContext): Promise<SamlConfig> {
    const orgId = await this.requestOrgId();
    if (!orgId)
      throw new InternalServerError('No organisation for this SAML request');
    const idp = await this.idpConfig(orgId);
    if (!idp)
      throw new InternalServerError(
        `SAML is not configured for organization ${orgId}`,
      );
    // A response whose assertion names no request is IdP-initiated, which needs the
    // whole Response signed; node-saml refuses it otherwise.
    const responseSigned = !assertionNamesRequest(
      (req.body as { SAMLResponse?: unknown } | undefined)?.SAMLResponse,
    );
    req.samlIdp = { orgId, emailKey: idp.emailKey, responseSigned };
    const requestId = req.samlRequestId;
    return {
      entryPoint: idp.entryPoint,
      idpCert: idp.cert,
      callbackUrl: samlAcsUrl(this.config.frontendUrl),
      issuer: this.config.samlIssuer,
      identifierFormat: null,
      // The assertion is always signed; the Response too unless the assertion names its request.
      wantAuthnResponseSigned: responseSigned,
      wantAssertionsSigned: true,
      disableRequestedAuthnContext: true,
      // An Okta tile sends no InResponseTo; anything that names a request must answer one sent from here.
      validateInResponseTo: 'ifPresent',
      rejectReplayedAssertions: true,
      maxAssertionAgeMs: SAML_MAX_ASSERTION_AGE_MS,
      requestIdExpirationPeriodMs: SAML_REQUEST_TTL_SECONDS * 1000,
      cacheProvider: this.cacheProvider,
      ...(requestId ? { generateUniqueId: () => requestId } : {}),
    };
  }

  /**
   * Registers the one MultiSamlStrategy. It holds no settings of its own: each
   * request reads the organisation's IdP settings and the shared cache.
   */
  registerSamlStrategy(): void {
    passport.use(
      new MultiSamlStrategy(
        {
          passReqToCallback: true,
          getSamlOptions: (
            req: Request,
            done: (err: Error | null, options?: SamlConfig) => void,
          ) => {
            this.samlOptionsFor(req).then(
              (options) => done(null, options),
              (err: unknown) =>
                done(err instanceof Error ? err : new Error(String(err))),
            );
          },
        },
        (req: Request, profile: Profile, done: VerifiedCallback) => {
          try {
            // The organisation whose IdP certificate verified the assertion, not what RelayState claims.
            profile.orgId = (req as Request & SamlRequestContext).samlIdp
              ?.orgId;
            return done(null, profile);
          } catch (err) {
            return done(err as Error);
          }
        },
        (_req: Request, _profile: Profile, done: VerifiedCallback) => {
          // Failing here makes passport-saml report one error before it would
          // build a logout response and call req.logout(), which needs a
          // session this app does not keep.
          done(new Error(SAML_LOGOUT_UNSUPPORTED_MESSAGE));
        },
      ),
    );

    this.logger.info('MultiSamlStrategy registered');
  }

  b64DecodeUnicode(str: string): string {
    return decodeURIComponent(
      atob(str)
        .split('')
        .map(function (c) {
          return '%' + ('00' + c.charCodeAt(0).toString(16)).slice(-2);
        })
        .join(''),
    );
  }

  /** Takes the started sign-in a response answers; each one is used once. */
  takeStartedRequest(requestId: string): Promise<SamlStartedRequest | null> {
    return this.cache.take<SamlStartedRequest>(requestId, {
      namespace: SAML_REQUEST_NAMESPACE,
    });
  }

  /**
   * Initiates the SAML SSO redirect. Requires a valid session token (created by
   * initAuth) to resolve the org deterministically, and SAML at the step the
   * session is on. The client, PKCE challenge and session are saved under the
   * AuthnRequest ID, so a response to this request is held to them whatever
   * RelayState comes back.
   */
  async signInViaSAML(
    req: AuthSessionRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const sessionToken = req.query.sessionToken as string;

      if (!sessionToken) {
        throw new BadRequestError('Session token is required for SAML sign-in');
      }

      const session = await this.sessionService.getSession(sessionToken);
      if (!session?.orgId) {
        throw new UnauthorizedError(
          'Invalid or expired session. Please re-authenticate.',
        );
      }

      const orgId = String(session.orgId);

      const orgAuthConfig = await orgSignInPolicy(orgId);

      if (!orgAuthConfig) {
        throw new NotFoundError('Organisation auth configuration not found');
      }

      if (!policyAllowsSaml(orgAuthConfig.authSteps)) {
        throw new ForbiddenError(
          'SAML SSO is not enabled for this organization',
        );
      }
      // The same rule as password and OTP: SAML only at the step the session is on.
      assertMethodAllowedAtStep(
        session.authConfig as AuthStepDto[] | undefined,
        Number(session.currentStep ?? 0),
        AuthMethodType.SAML_SSO,
      );

      if (!(await this.idpConfig(orgId))) {
        throw new InternalServerError(
          'SAML is not configured for this organization. Contact your administrator.',
        );
      }

      const { email, state, code_challenge: codeChallenge } = req.query;
      const claimedClient = req.query.client;
      const started: SamlStartedRequest = { orgId, sessionToken };
      if (typeof email === 'string' && email.trim() !== '') {
        started.email = email.trim();
      }
      const relayStateObj: SamlRelayState = {};
      if (claimedClient === 'web' || claimedClient === 'desktop') {
        started.client = claimedClient;
        relayStateObj.client = claimedClient;
        if (isValidCodeChallenge(codeChallenge)) {
          started.codeChallenge = codeChallenge;
        }
        if (claimedClient === 'desktop' && isValidDesktopState(state)) {
          started.state = state;
          relayStateObj.state = state;
        }
      }
      const requestId = `_${randomBytes(20).toString('hex')}`;
      await this.cache.set(requestId, started, {
        namespace: SAML_REQUEST_NAMESPACE,
        ttl: SAML_REQUEST_TTL_SECONDS,
      });
      (req as AuthSessionRequest & SamlRequestContext).samlRequestId =
        requestId;
      req.query.RelayState = Buffer.from(
        JSON.stringify(relayStateObj),
      ).toString('base64');

      passport.authenticate('saml', {
        session: false,
        failureRedirect: `${this.config.frontendUrl}/auth/sign-in`,
        successRedirect: '/',
      })(req, res, next);
    } catch (error) {
      next(error);
    }
  }

  parseRelayState = (req: Request): SamlRelayState => {
    const body = req.body as { RelayState?: unknown } | undefined;
    const raw = body?.RelayState || req.query.RelayState;
    if (typeof raw !== 'string' || !raw) return {};
    try {
      return JSON.parse(
        Buffer.from(raw, 'base64').toString('utf8'),
      ) as SamlRelayState;
    } catch (error) {
      this.logger.warn('Failed to parse RelayState', {
        error: error instanceof Error ? error.message : String(error),
      });
      return {};
    }
  };

  /**
   * The account's email: the attribute the admin configured, and nothing else.
   * Null when it is missing or not an email, so the sign-in is refused.
   */
  getSamlEmail = (
    samlUser: Record<string, unknown>,
    emailKey: string,
  ): string | null => {
    const raw = samlUser[emailKey];
    const value: unknown =
      Array.isArray(raw) && raw.length === 1 ? raw[0] : raw;
    return isValidEmail(value) ? value : null;
  };
}
