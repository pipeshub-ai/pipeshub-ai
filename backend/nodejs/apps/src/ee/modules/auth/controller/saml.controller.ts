// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import {
  MultiSamlStrategy,
  passport,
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
import type { AuthStepDto } from '../../../../libs/repositories/org-auth-config/types';
import {
  isValidCodeChallenge,
  isValidDesktopState,
} from '../services/samlDesktopHandoff.service';

export const samlSsoCallbackUrl = 'api/v1/saml/signIn/callback';

export const SAML_LOGOUT_UNSUPPORTED_MESSAGE =
  "Signing out through your identity provider isn't supported. To sign out, use Sign out in PipesHub.";

export const isValidEmail = (email: string) => {
  return /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email);
};

/** Whether some step of the policy allows SAML. */
export const policyAllowsSaml = (
  steps: readonly AuthStepDto[] | undefined,
): boolean =>
  (steps ?? []).some((step) =>
    step.allowedMethods?.some((m) => m.type === AuthMethodType.SAML_SSO),
  );

/** The organisation's live sign-in policy, read as that organisation. */
export const orgSignInPolicy = (orgId: string) =>
  forOrg(orgId, 'saml-sign-in', () =>
    getOrgAuthConfigRepository().getLive(orgId),
  );

export interface SamlRelayState {
  orgId?: string;
  sessionToken?: string;
  client?: string;
  state?: string;
  codeChallenge?: string;
  spInitiated?: boolean;
}

/** In-memory map of orgId → SAML email attribute key, populated at startup. */
const orgIdToSamlEmailKey: Record<string, string> = {};

/** In-memory map of orgId → SAML IdP credentials, populated at startup. */
const orgSamlConfigs: Map<string, { entryPoint: string; cert: string }> =
  new Map();

@injectable()
export class SamlController {
  constructor(
    @inject('AppConfig') private config: AppConfig,
    @inject('Logger') private logger: Logger,
    @inject('SessionService') private sessionService: SessionService,
  ) {}

  /**
   * Loads the install organisation's SAML IdP settings and registers a single
   * MultiSamlStrategy that dispatches to the IdP of the orgId carried in the
   * RelayState. Loaded whether or not the policy allows SAML yet, so turning
   * it on in the policy needs no reload; each sign-in checks the policy.
   */
  async updateSamlStrategiesWithCallback(): Promise<void> {
    const org = await getOrgRepository().getFirstLive();
    if (!org) {
      this.logger.warn(
        'No organisation yet — skipping SAML strategy registration',
      );
      return;
    }
    const orgId = String(org._id);

    const userContext = { orgId, _id: '' };
    try {
      const commandOptions: ConfigurationManagerCommandOptions = {
        uri: `${this.config.cmBackend}/${SSO_AUTH_CONFIG_PATH}`,
        method: HttpMethod.GET,
        headers: {
          Authorization: `Bearer ${await generateFetchConfigAuthToken(
            userContext,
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
        return;
      }

      const { certificate, entryPoint, emailKey } = response.data;

      if (!certificate || !entryPoint || !emailKey) {
        this.logger.info(`No complete SAML config for org ${orgId} — skipping`);
        return;
      }

      orgIdToSamlEmailKey[orgId] = emailKey;
      orgSamlConfigs.set(orgId, { entryPoint, cert: certificate });

      this.logger.info(`SAML strategy loaded for org ${orgId}`);
    } catch (e) {
      this.logger.warn(`SAML config load failed for org ${orgId}`, {
        error: e,
      });
      return;
    }

    this.registerMultiSamlStrategy();
  }

  /**
   * Registers a single MultiSamlStrategy with Passport. The strategy reads the
   * orgId from the RelayState on every request and dispatches to the correct IdP.
   */
  private registerMultiSamlStrategy(): void {
    passport.use(
      new MultiSamlStrategy(
        {
          passReqToCallback: true,
          getSamlOptions: (
            req: Request,
            done: (err: Error | null, options?: SamlConfig) => void,
          ) => {
            try {
              const relayState = this.parseRelayState(req);
              const orgId = relayState?.orgId;

              if (!orgId) {
                return done(new Error('Missing orgId in SAML RelayState'));
              }

              const samlCfg = orgSamlConfigs.get(orgId);
              if (!samlCfg) {
                return done(
                  new Error(`SAML is not configured for organization ${orgId}`),
                );
              }

              done(null, {
                entryPoint: samlCfg.entryPoint,
                idpCert: samlCfg.cert,
                callbackUrl: `${this.config.authBackend}/${samlSsoCallbackUrl}`,
                issuer: this.config.samlIssuer,
                identifierFormat: null,
                wantAuthnResponseSigned: false,
                disableRequestedAuthnContext: true,
              });
            } catch (err) {
              done(err as Error);
            }
          },
        },
        async (req: Request, profile: Profile, done: VerifiedCallback) => {
          try {
            const relayStateDecoded = this.parseRelayState(req);
            profile.orgId = relayStateDecoded.orgId;
            profile.sessionToken = relayStateDecoded.sessionToken;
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

  /** Update the in-memory orgId → emailKey mapping. */
  updateOrgIdToSamlEmailKey(orgId: string, samlEmailKey: string) {
    orgIdToSamlEmailKey[orgId] = samlEmailKey;
  }

  /** Return the configured email attribute key for the given org. */
  getSamlEmailKeyByOrgId(orgId: string) {
    const entry = orgIdToSamlEmailKey[orgId];
    return entry ? entry : 'email';
  }

  b64DecodeUnicode(str: string) {
    return decodeURIComponent(
      atob(str)
        .split('')
        .map(function (c) {
          return '%' + ('00' + c.charCodeAt(0).toString(16)).slice(-2);
        })
        .join(''),
    );
  }

  /**
   * Initiates the SAML SSO redirect. Requires a valid session token (created by
   * initAuth) to resolve the org deterministically. Verifies SAML is enabled for
   * the org before redirecting to the IdP.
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

      const orgId = session.orgId.toString();

      const orgAuthConfig = await orgSignInPolicy(orgId);

      if (!orgAuthConfig) {
        throw new NotFoundError('Organisation auth configuration not found');
      }

      if (!policyAllowsSaml(orgAuthConfig.authSteps)) {
        throw new ForbiddenError(
          'SAML SSO is not enabled for this organization',
        );
      }

      if (!orgSamlConfigs.has(orgId)) {
        throw new InternalServerError(
          'SAML is not configured for this organization. Contact your administrator.',
        );
      }

      const { state, code_challenge: codeChallenge } = req.query;
      const claimedClient = req.query.client;
      const relayStateObj: SamlRelayState = {
        orgId,
        sessionToken,
        spInitiated: true,
      };
      // Keep a claimed web/desktop client even without a valid challenge.
      // Dropping it would look like IdP-initiated and issue a code with no PKCE.
      if (claimedClient === 'web' || claimedClient === 'desktop') {
        relayStateObj.client = claimedClient;
        if (isValidCodeChallenge(codeChallenge)) {
          relayStateObj.codeChallenge = codeChallenge;
        }
        if (claimedClient === 'desktop' && isValidDesktopState(state)) {
          relayStateObj.state = state;
        }
      }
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
    const raw = (req.body?.RelayState || req.query?.RelayState) as string;
    if (!raw) return {};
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

  /** Extract a validated email from the SAML profile using the org's configured mapping. */
  getSamlEmail = (samlUser: any, orgId: string): string | null => {
    const configuredEmailKey = this.getSamlEmailKeyByOrgId(orgId);
    const primaryEmail = samlUser[configuredEmailKey];

    if (primaryEmail && isValidEmail(primaryEmail)) {
      return primaryEmail;
    }

    const fallbackKeys = [
      'email',
      'mail',
      'userPrincipalName',
      'primaryEmail',
      'contactEmail',
      'preferred_username',
      'mailPrimaryAddress',
      'nameID',
    ];

    for (const key of fallbackKeys) {
      const val = samlUser[key];
      if (val && isValidEmail(val)) {
        return val;
      }
    }

    return null;
  };
}
