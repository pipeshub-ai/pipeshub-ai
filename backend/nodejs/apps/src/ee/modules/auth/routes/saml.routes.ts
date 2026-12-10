// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import {
  CookieOptions,
  Router,
  Response,
  NextFunction,
  Request,
  RequestHandler,
} from 'express';
import { Container } from 'inversify';

import { passport, SamlProfile } from '../utils/passport.adapter';
import { z } from 'zod';
import { attachContainerMiddleware } from '../../../../modules/auth/middlewares/attachContainer.middleware';
import { AuthSessionRequest } from '../../../../modules/auth/middlewares/types';
import {
  BadRequestError,
  ForbiddenError,
  NotFoundError,
} from '../../../../libs/errors/http.errors';
import { SessionService } from '../../../../modules/auth/services/session.service';
import { SessionRotation } from '../../../../modules/auth/session-rotation';
import {
  SamlDesktopHandoffService,
  isValidCodeChallenge,
  isValidDesktopState,
} from '../services/samlDesktopHandoff.service';
import { ValidationMiddleware } from '../../../../libs/middlewares/validation.middleware';
import {
  SamlController,
  SamlRequestContext,
  SamlStartedRequest,
  isValidEmail,
  orgSignInPolicy,
  policyAllowsSaml,
  samlAcsUrl,
} from '../controller/saml.controller';
import { assertMethodAllowedAtStep } from '../../../../modules/auth/utils/authMethodGuard';
import { withoutRemovedSignInMethods } from '../../../../modules/auth/utils/removedSignInMethods';
import type { AuthStepDto } from '../../../../libs/repositories/org-auth-config/types';
import { Logger, isPipesHubId } from '../../../../libs/services/logger.service';
import {
  DISABLED_ACCOUNT_SIGN_IN_MESSAGE,
  SERVICE_ACCOUNT_SIGN_IN_MESSAGE,
  generateAuthToken,
} from '../../../../modules/auth/utils/generateAuthToken';
import { audit } from '../../../../libs/services/audit';
import {
  AuthAuditReason,
  auditAuthRefusal,
  authRefusal,
} from '../../../../modules/auth/utils/sign-in-audit';
import { AppConfig } from '../../../../modules/tokens_manager/config/config';
import { TokenScopes } from '../../../../libs/enums/token-scopes.enum';
import { OAuthScopeNames } from '../../../../libs/enums/oauth-scopes.enum';
import { AuthMiddleware } from '../../../../libs/middlewares/auth.middleware';
import { requireScopes } from '../../../../libs/middlewares/require-scopes.middleware';
import { requireSessionAuth } from '../../../../libs/middlewares/require-session-auth.middleware';
import { AuthenticatedUserRequest } from '../../../../libs/middlewares/types';
import { userAdminCheck } from '../../../../modules/user_management/middlewares/userAdminCheck';
import {
  ConfigurationManagerService,
  SSO_AUTH_CONFIG_PATH,
} from '../../../../modules/auth/services/cm.service';
import {
  JitProvisioningService,
  JitUserDetails,
} from '../../../../modules/auth/services/jit-provisioning.service';
import { AuthMethodType } from '../../../../modules/auth/types/auth-method';
import { getSignInGate } from '../../../../libs/edition/sign-in-gate';
import { forOrg } from '../../../../libs/context/orgContext';
import { getUserRepository } from '../../../../libs/repositories/user';
import type { UserDto } from '../../../../libs/repositories/user/types';
import { orgLifecycle } from '../../../../libs/org-lifecycle';
import { IamService } from '../../../../modules/auth/services/iam.service';
import {
  domainFromEmail,
  recordEvent,
} from '../../../../libs/services/telemetry/telemetry-impl';
import { KeyValueStoreService } from '../../../../libs/services/keyValueStore.service';
import { EncryptionService } from '../../../../libs/encryptor/encryptor';
import { loadConfigurationManagerConfig } from '../../../../modules/configuration_manager/config/config';
import { configPaths } from '../../../../modules/configuration_manager/paths/paths';
import { auditedConfigStore } from '../../../../modules/configuration_manager/utils/config-audit';
import { updateConfig } from '../../../../libs/secrets/updateConfig';
import { deriveNameFromEmail } from '../../../../utils/generic-functions';
import type { ICacheService } from '../../../../libs/services/cache/cacheService.interface';

export { isValidEmail };

/** `saml_error` when SAML proves a different account than an earlier sign-in step. */
const SAML_ERROR_ACCOUNT_CHANGED = 'account_changed';

/** The only `saml_error` values a redirect carries; the web app describes each. */
export const SAML_ERROR_CODES: readonly string[] = [
  'jit_disabled',
  'saml_sso_disabled',
  'auth_failed',
  'sign_in_restart',
  'sign_in_next_step',
  'missing_org_context',
  SAML_ERROR_ACCOUNT_CHANGED,
  'logout_unsupported',
  'response_unsigned',
  'unknown',
];

/** A code from the fixed set; anything else (a library message, an IdP status) reads as `unknown`. */
export const samlErrorCode = (code: string): string =>
  SAML_ERROR_CODES.includes(code) ? code : 'unknown';

/** What every SAML route answers while the licence key does not cover SSO. */
export const SAML_NOT_AVAILABLE =
  'SAML single sign-on is not available: the licence key here does not cover SSO. Sign in another way, or ask an admin to enter a licence key that covers it.';

/** Refuses the request while the edition's sign-in gate holds SAML back; the saved settings stay as they are. */
export const requireSamlAvailable = async (
  _req: Request,
  _res: Response,
  next: NextFunction,
): Promise<void> => {
  try {
    const unavailable = await getSignInGate().unavailable();
    next(
      unavailable.includes(AuthMethodType.SAML_SSO)
        ? new ForbiddenError(SAML_NOT_AVAILABLE)
        : undefined,
    );
  } catch (error) {
    next(error);
  }
};

/**
 * The org id as an audit line may show it, or undefined. A value from unsigned
 * RelayState is never trusted: one that is not an id PipesHub issues would turn
 * the line's reason into `invalid_id`, so it is left off.
 */
const shownOrgId = (value: unknown): string | undefined => {
  if (typeof value !== 'string') return undefined;
  const id = /^[A-Fa-f0-9]{24}$/.test(value) ? value.toLowerCase() : value;
  return isPipesHubId(id) ? id : undefined;
};

const SAML_CLAIM_GIVENNAME =
  'http://schemas.xmlsoap.org/ws/2005/05/identity/claims/givenname';
const SAML_OID_GIVENNAME = 'urn:oid:2.5.4.42';
const SAML_CLAIM_SURNAME =
  'http://schemas.xmlsoap.org/ws/2005/05/identity/claims/surname';
const SAML_OID_SURNAME = 'urn:oid:2.5.4.4';
const SAML_CLAIM_NAME =
  'http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name';
const SAML_OID_DISPLAYNAME = 'urn:oid:2.16.840.1.113730.3.1.241';

/** The first value that is a non-empty string. */
function firstText(...values: unknown[]): string | undefined {
  for (const value of values) {
    if (typeof value === 'string' && value !== '') return value;
  }
  return undefined;
}

/** Name attributes from a SAML assertion, across the formats IdPs send. */
export function extractSamlUserDetails(
  samlUser: Record<string, unknown> | null | undefined,
  email: string,
): JitUserDetails {
  const user = samlUser ?? {};
  const fromEmail = deriveNameFromEmail(email);
  const firstName =
    firstText(
      user.firstName,
      user.givenName,
      user[SAML_CLAIM_GIVENNAME],
      user[SAML_OID_GIVENNAME],
    ) ?? firstText(fromEmail.firstName);
  const lastName =
    firstText(
      user.lastName,
      user.surname,
      user.sn,
      user[SAML_CLAIM_SURNAME],
      user[SAML_OID_SURNAME],
    ) ?? firstText(fromEmail.lastName);
  const fullName =
    firstText(
      user.displayName,
      user.name,
      user.fullName,
      user[SAML_CLAIM_NAME],
      user[SAML_OID_DISPLAYNAME],
    ) ?? fromEmail.fullName;
  return { firstName, lastName, fullName };
}

const exchangeValidationSchema = z.object({
  body: z.object({
    code: z.string().min(1).optional(),
    codeVerifier: z.string().min(1).optional(),
  }),
  query: z.object({}),
  params: z.object({}),
  headers: z.object({}),
});

/** The one-time code of a browser sign-in: HttpOnly, sent back only to the exchange route, for as long as the code lasts. */
export const SAML_HANDOFF_COOKIE = 'pipeshub_saml_handoff';
export const SAML_HANDOFF_COOKIE_PATH = '/api/v1/saml/exchange';
const SAML_HANDOFF_COOKIE_MAX_AGE_MS = 120 * 1000;

/** The handoff code in the request's cookies, or undefined. */
export function handoffCookieOf(req: Request): string | undefined {
  const header = req.headers.cookie;
  if (typeof header !== 'string') return undefined;
  for (const part of header.split(';')) {
    const at = part.indexOf('=');
    if (at > 0 && part.slice(0, at).trim() === SAML_HANDOFF_COOKIE) {
      const value = part.slice(at + 1).trim();
      return value === '' ? undefined : value;
    }
  }
  return undefined;
}

export function createSamlRouter(container: Container): Router {
  const router = Router();

  // Read on each request, so a settings reload reaches this router.
  const appConfig = (): AppConfig => container.get<AppConfig>('AppConfig');

  // Secure whenever the API is served over https; plain http (a local install) keeps working.
  const handoffCookieOptions = (req: Request): CookieOptions => ({
    httpOnly: true,
    secure: /^https:/i.test(appConfig().authBackend) || req.secure,
    sameSite: 'lax' as const,
    path: SAML_HANDOFF_COOKIE_PATH,
  });
  const samlController = (): SamlController =>
    container.get<SamlController>('SamlController');
  const sessionService = container.get<SessionService>('SessionService');
  const jitProvisioningService = container.get<JitProvisioningService>(
    'JitProvisioningService',
  );
  const configurationManagerService =
    container.get<ConfigurationManagerService>('ConfigurationManagerService');
  const samlDesktopHandoffService = container.get<SamlDesktopHandoffService>(
    'SamlDesktopHandoffService',
  );
  const sessions = new SessionRotation(() => appConfig().scopedJwtSecret);

  const logger = container.get<Logger>('Logger');

  /**
   * A desktop sign-in ran in the user's browser, so its errors go to the
   * success page, which forwards them to the app by deep link. RelayState only
   * says where to report: it decides nothing about the sign-in.
   */
  const desktopState = (req: AuthSessionRequest): string | null => {
    const relayState = samlController().parseRelayState(req);
    return relayState.client === 'desktop' &&
      isValidDesktopState(relayState.state)
      ? relayState.state
      : null;
  };
  const successUrl = (params: Record<string, string> = {}): string => {
    const query = new URLSearchParams(params).toString();
    return `${appConfig().frontendUrl}/auth/sign-in/samlSso/success${query ? `?${query}` : ''}`;
  };
  const samlErrorUrl = (req: AuthSessionRequest, code: string): string => {
    const shown = samlErrorCode(code);
    const state = desktopState(req);
    return state
      ? successUrl({ state, saml_error: shown })
      : `${appConfig().frontendUrl}/login?saml_error=${encodeURIComponent(shown)}`;
  };
  const redirectSamlError = (
    req: AuthSessionRequest,
    res: Response,
    code: string,
  ): void => res.redirect(samlErrorUrl(req, code));

  router.use(attachContainerMiddleware(container));
  router.use(requireSamlAvailable);
  // No server-side login session: sign-in state is kept under the AuthnRequest
  // ID and in the sign-in session, and the callback hands tokens over by one-time code.
  router.use(passport.initialize());
  samlController().registerSamlStrategy();

  router.get(
    '/signIn',
    async (req: AuthSessionRequest, res: Response, next: NextFunction) => {
      try {
        await samlController().signInViaSAML(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/signIn/callback',
    (req: AuthSessionRequest, res: Response, next: NextFunction) => {
      try {
        // Override next so that passport parse failures redirect to /login
        // rather than hitting the global error handler.
        const errorText = (err: unknown): string =>
          err instanceof Error && err.message ? err.message : String(err);
        const samlErrorNext = (err?: unknown): void => {
          if (res.headersSent) {
            logger.warn('SAML callback continued after its response was sent', {
              error: err ? errorText(err) : undefined,
            });
            return;
          }
          if (err) {
            logger.error('SAML passport middleware error', {
              error: errorText(err),
            });
            // The library's message stays in the log; the person sees a fixed code.
            const unsignedIdpInitiated =
              (req as AuthSessionRequest & SamlRequestContext).samlIdp
                ?.responseSigned === true &&
              err instanceof Error &&
              err.message === 'Invalid document signature';
            return redirectSamlError(
              req,
              res,
              unsignedIdpInitiated ? 'response_unsigned' : 'auth_failed',
            );
          }
          next();
        };
        const body = req.body as Record<string, unknown> | undefined;
        if (
          body?.SAMLRequest !== undefined ||
          req.query.SAMLRequest !== undefined
        ) {
          logger.warn(
            'Refused a SAML logout request sent to the sign-in callback',
          );
          redirectSamlError(req, res, 'logout_unsupported');
          return;
        }
        passport.authenticate('saml', {
          session: false,
          failureRedirect: samlErrorUrl(req, 'auth_failed'),
        })(req, res, samlErrorNext);
      } catch (error) {
        logger.error('SAML passport error', {
          error: error instanceof Error ? error.message : String(error),
        });
        return redirectSamlError(req, res, 'auth_failed');
      }
    },
    async (
      req: AuthSessionRequest & SamlRequestContext,
      res: Response,
      _next: NextFunction,
    ): Promise<void> => {
      // One audit line per decision, for the account and org once known.
      const who: { actor?: string; org?: string; authMethod: string } = {
        authMethod: AuthMethodType.SAML_SSO,
      };
      const refuse = (code: string, reason: AuthAuditReason): void => {
        audit('auth.sign_in', { ...who, outcome: 'failure', reason });
        redirectSamlError(req, res, code);
      };
      try {
        const samlProfile = req.user as SamlProfile | undefined;
        if (!samlProfile) throw new NotFoundError('SAML profile missing');

        // The organisation whose IdP certificate verified the assertion (set by the strategy).
        const orgId = samlProfile.orgId;
        const emailKey = req.samlIdp?.emailKey;
        if (!orgId || typeof orgId !== 'string' || !emailKey) {
          logger.error(
            'SAML callback: no verified organisation for the assertion',
          );
          return refuse('missing_org_context', 'no_session');
        }
        who.org = shownOrgId(orgId);

        // A response that answers a request sent from here (node-saml checked its
        // InResponseTo) is held to what was saved for that request: its session,
        // client and PKCE challenge. RelayState cannot take any of them away.
        // Only a request a signature confirms (node-saml sets nothing else); an id on the
        // unsigned Response could be any pending request, so such a response is IdP-initiated.
        const requestId = samlProfile.inResponseTo;
        let started: SamlStartedRequest | null = null;
        if (typeof requestId === 'string' && requestId !== '') {
          started = await samlController().takeStartedRequest(requestId);
          if (!started || started.orgId !== orgId) {
            return refuse('sign_in_restart', 'no_session');
          }
        } else {
          const claims = samlController().parseRelayState(req);
          // Names no request, yet RelayState says one was started here: not a real IdP-initiated sign-in.
          if (claims.client === 'web' || claims.client === 'desktop') {
            return refuse('sign_in_restart', 'no_session');
          }
          // IdP-initiated rests on a signed Response, which node-saml required for this one.
          if (req.samlIdp?.responseSigned !== true) {
            return refuse('response_unsigned', 'sso_token_invalid');
          }
        }

        // Every sign-in started here finishes with PKCE; only an IdP-initiated one (Okta tile) has no challenge.
        let handoff: { state?: string; codeChallenge?: string } = {};
        if (started) {
          const challenge = started.codeChallenge;
          const desktopOk =
            started.client === 'desktop' && isValidDesktopState(started.state);
          if (
            !isValidCodeChallenge(challenge) ||
            !(started.client === 'web' || desktopOk)
          ) {
            return refuse('sign_in_restart', 'no_session');
          }
          handoff = {
            codeChallenge: challenge,
            ...(desktopOk ? { state: started.state } : {}),
          };
        }

        const orgAuthConfig = await orgSignInPolicy(orgId);
        if (!policyAllowsSaml(orgAuthConfig?.authSteps)) {
          return refuse('saml_sso_disabled', 'method_not_allowed');
        }

        const verifiedEmail = samlController().getSamlEmail(
          samlProfile,
          emailKey,
        );
        if (!verifiedEmail) {
          throw authRefusal(
            new BadRequestError(
              'The SAML assertion has no valid email in the attribute this organisation configured',
            ),
            'sso_no_email',
          );
        }

        samlProfile.email = verifiedEmail;

        let samlSession = started
          ? await sessionService.getSession(started.sessionToken)
          : null;
        if (started && !samlSession) {
          return refuse('sign_in_restart', 'session_expired');
        }

        // The assertion was verified against this org's IdP only, so it cannot
        // finish a sign-in that was started for another org.
        if (samlSession && String(samlSession.orgId) !== orgId) {
          logger.warn(
            'SAML callback: session belongs to a different org than the RelayState',
          );
          return refuse('auth_failed', 'account_changed');
        }

        // Scoped to the org whose IdP signed the assertion: an email-only
        // lookup could sign into an account elsewhere.
        const orgMember = await forOrg(orgId, 'saml-sign-in', () =>
          getUserRepository().getLiveByEmail(
            orgId,
            verifiedEmail.trim().toLowerCase(),
          ),
        );
        let user: UserDto | null = orgMember;

        const cm = await configurationManagerService.getConfig(
          appConfig().cmBackend,
          SSO_AUTH_CONFIG_PATH,
          samlProfile,
          appConfig().scopedJwtSecret,
        );
        const userDetails = extractSamlUserDetails(samlProfile, verifiedEmail);
        const provision = (): Promise<UserDto> =>
          forOrg(orgId, 'jit-provision', () =>
            jitProvisioningService.provisionUser(
              verifiedEmail,
              userDetails,
              orgId,
              'saml',
            ),
          );

        if (!samlSession) {
          // IdP-initiated: SAML must be the first step of the policy, read as sign-in reads it.
          const steps = withoutRemovedSignInMethods(
            orgAuthConfig?.authSteps,
            await getSignInGate().unavailable(),
          ).steps;
          if (
            !steps[0]?.allowedMethods.some(
              (m) => m.type === (AuthMethodType.SAML_SSO as string),
            )
          ) {
            return refuse('saml_sso_disabled', 'method_not_allowed');
          }
          if (!user) {
            if (!(cm.data as { enableJit?: unknown } | undefined)?.enableJit) {
              return refuse('jit_disabled', 'no_account');
            }
            user = await provision();
          }

          samlSession = await sessionService.createSession({
            userId: user._id,
            email: user.email,
            orgId,
            authConfig: steps,
            currentStep: 0,
          });
        }

        // The same rule as password and OTP: SAML only at the step the session is on.
        const currentStep = Number(samlSession.currentStep ?? 0);
        try {
          assertMethodAllowedAtStep(
            samlSession.authConfig as AuthStepDto[] | undefined,
            currentStep,
            AuthMethodType.SAML_SSO,
          );
        } catch {
          return refuse('saml_sso_disabled', 'method_not_allowed');
        }

        // An earlier step already proved an account (session.userId); SAML must
        // prove the same one, and before any JIT create below.
        const samlAccountId = user?._id ?? '';
        if (currentStep > 0 && samlAccountId !== samlSession.userId) {
          logger.warn('SAML account differs from the earlier sign-in step');
          refuse(SAML_ERROR_ACCOUNT_CHANGED, 'account_changed');
          return;
        }

        if (samlSession.userId === 'NOT_FOUND' && !user) {
          const jitConfig = samlSession.jitConfig as
            Record<string, boolean> | undefined;
          if (!jitConfig?.saml) {
            return refuse('jit_disabled', 'no_account');
          }
          user = await provision();
        }

        if (!user) {
          throw authRefusal(new NotFoundError('User not found'), 'no_account');
        }
        who.actor = user._id;
        if (user.orgId !== orgId) {
          throw authRefusal(
            new ForbiddenError(
              'SAML account does not belong to this organisation',
            ),
            'account_changed',
          );
        }

        // More steps remain: record that SAML passed this one and issue nothing, as password and OTP do.
        const authConfig = (samlSession.authConfig ?? []) as unknown[];
        if (currentStep < authConfig.length - 1) {
          samlSession.userId = user._id;
          samlSession.currentStep = currentStep + 1;
          await sessionService.updateSession(samlSession);
          audit('auth.sign_in', { ...who, outcome: 'partial' });
          return redirectSamlError(req, res, 'sign_in_next_step');
        }

        await sessionService.completeAuthentication(samlSession);
        // Every credential is proven; only now may the lifecycle hook say why the account cannot sign in.
        const lifecycleRefusal =
          (await orgLifecycle().orgLifecycleHook?.signInRefusal(user._id, {
            frontendUrl: appConfig().frontendUrl,
            scopedJwtSecret: appConfig().scopedJwtSecret,
          })) ?? null;
        if (lifecycleRefusal !== null) {
          return redirectSamlError(req, res, 'unknown');
        }
        const accessToken = await generateAuthToken(
          user,
          appConfig().jwtSecret,
        ).catch((error: unknown) => {
          if (error instanceof Error) {
            if (error.message === SERVICE_ACCOUNT_SIGN_IN_MESSAGE) {
              throw authRefusal(error, 'service_account');
            }
            if (error.message === DISABLED_ACCOUNT_SIGN_IN_MESSAGE) {
              throw authRefusal(error, 'account_disabled');
            }
          }
          throw error;
        });
        const isFirstLogin = !user.hasLoggedIn;
        recordEvent('login', {
          orgId,
          userId: user._id,
          email: user.email,
          domain: domainFromEmail(user.email),
          first_login: isFirstLogin,
          auth_method: AuthMethodType.SAML_SSO,
        });
        if (isFirstLogin) {
          await container
            .get<IamService>('IamService')
            .updateUser(
              user._id,
              { hasLoggedIn: true, email: user.email },
              accessToken,
            );
        }
        const { refreshToken } = await sessions.start(user._id, orgId);

        const code = await samlDesktopHandoffService.issue(
          { accessToken, refreshToken },
          handoff.codeChallenge,
        );
        audit('auth.sign_in', { ...who, outcome: 'success' });
        if (handoff.state) {
          // The desktop app holds the PKCE verifier and gets the code by deep link.
          res.redirect(successUrl({ state: handoff.state, code }));
          return;
        }
        // A browser sign-in: the code goes only to this browser, in an HttpOnly
        // cookie the exchange route reads, never in the address.
        res.cookie(SAML_HANDOFF_COOKIE, code, {
          ...handoffCookieOptions(req),
          maxAge: SAML_HANDOFF_COOKIE_MAX_AGE_MS,
        });
        res.redirect(successUrl());
      } catch (error) {
        auditAuthRefusal('auth.sign_in', error, who);
        logger.error('SAML callback error', {
          error: error instanceof Error ? error.message : String(error),
        });
        return redirectSamlError(req, res, 'unknown');
      }
    },
  );

  // Unauthenticated by design: the code (in this browser's cookie, or a body code with its PKCE verifier) is the credential.
  const exchangeHandoffCode =
    (readCookie: boolean) =>
    async (
      req: AuthSessionRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        const { code, codeVerifier } = req.body as {
          code?: string;
          codeVerifier?: string;
        };
        const cookieCode = readCookie ? handoffCookieOf(req) : undefined;
        if (cookieCode) {
          // Spent by this request whatever the outcome, so the cookie goes too.
          res.clearCookie(SAML_HANDOFF_COOKIE, handoffCookieOptions(req));
        }
        const tokens = cookieCode
          ? await samlDesktopHandoffService.redeem(
              cookieCode,
              codeVerifier,
              true,
            )
          : await samlDesktopHandoffService.redeem(
              code ?? '',
              codeVerifier,
              false,
            );
        res.status(200).json(tokens);
      } catch (error) {
        next(error);
      }
    };
  router.post(
    '/exchange',
    ValidationMiddleware.validate(exchangeValidationSchema),
    exchangeHandoffCode(true),
  );
  // The desktop app redeems the code its deep link carried, always with the PKCE verifier.
  router.post(
    '/desktop/exchange',
    ValidationMiddleware.validate(exchangeValidationSchema),
    exchangeHandoffCode(false),
  );

  return router;
}

export const ssoConfigSchema = z.object({
  body: z.object({
    entryPoint: z.string().min(1, { message: 'SSO entry point is required' }),
    certificate: z.string().min(1, { message: 'SSO certificate is required' }),
    emailKey: z.string().min(1, { message: 'SSO Email Key is required' }),
    enableJit: z.boolean().optional().default(true),
    samlPlatform: z.string().optional(),
  }),
});

/** The certificate's base64 body: no PEM markers, line breaks or whitespace. */
export const cleanCertificate = (certificate: string): string =>
  certificate
    .replace(/\\n/g, '')
    .replace(/\s+/g, '')
    .replace(/\\/g, '')
    .replace(/-----BEGINCERTIFICATE-----/g, '')
    .replace(/-----ENDCERTIFICATE-----/g, '')
    .trim();

/**
 * The SAML settings: GET and POST /authConfig/sso for admins, and the
 * /internal/ read the sign-in code makes with a scoped token. Mounted under
 * /api/v1/configurationManager, before that router. The admin routes answer
 * "not available" while the licence does not cover SSO; what is saved stays.
 */
export function createSamlConfigRouter(container: Container): Router {
  const router = Router();
  const authMiddleware = container.get<AuthMiddleware>('AuthMiddleware');
  const serviceStore = container.get<KeyValueStoreService>(
    'KeyValueStoreService',
  );
  // Each saved setting is one audit line, as for the other sign-in settings.
  const adminStore = auditedConfigStore(serviceStore);
  const encryption = (): EncryptionService => {
    const config = loadConfigurationManagerConfig();
    return EncryptionService.getInstance(config.algorithm, config.secretKey);
  };

  const getSsoAuthConfig = async (
    _req: Request,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const encryptedSsoConfig = await serviceStore.get<string>(
        configPaths.auth.sso,
      );
      const spEntityId =
        process.env.SAML_SP_ENTITY_ID ||
        process.env.FRONTEND_PUBLIC_URL ||
        'pipeshub';
      // The address sign-in requests name, so the page shows exactly what to register.
      const acsUrl = samlAcsUrl(
        container.get<AppConfig>('AppConfig').frontendUrl,
      );
      if (encryptedSsoConfig) {
        const ssoConfig = JSON.parse(
          encryption().decrypt(encryptedSsoConfig),
        ) as Record<string, unknown>;
        res.status(200).json({ ...ssoConfig, spEntityId, acsUrl });
        return;
      }
      res.status(200).json({ spEntityId, acsUrl });
    } catch (error) {
      next(error);
    }
  };

  router.get(
    '/authConfig/sso',
    authMiddleware.authenticate.bind(authMiddleware),
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    requireSamlAvailable,
    getSsoAuthConfig,
  );
  router.get(
    '/internal/authConfig/sso',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),
    getSsoAuthConfig,
  );
  router.post(
    '/authConfig/sso',
    authMiddleware.authenticate.bind(authMiddleware),
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    requireSamlAvailable,
    ValidationMiddleware.validate(ssoConfigSchema),
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const body = req.body as z.input<typeof ssoConfigSchema>['body'];
        const { entryPoint, emailKey, enableJit, samlPlatform } = body;
        const certificate = cleanCertificate(body.certificate);
        // A stored value that cannot be read answers 503 instead of being replaced (an admin's explicit replace aside).
        await updateConfig(adminStore, encryption(), configPaths.auth.sso, () => ({
          certificate,
          entryPoint,
          emailKey,
          enableJit: enableJit ?? true,
          samlPlatform,
        }));
        // Every API process reads the settings per request, so nothing is reloaded here.
        res.status(200).json({ message: 'Sso config created successfully' });
      } catch (error) {
        next(error);
      }
    },
  );
  return router;
}

/**
 * Binds the SAML services into the auth container and mounts the sign-in and
 * settings routes. The edition boot calls it; nothing else knows SAML exists.
 */
export function mountSaml(
  app: { use: (path: string, handler: RequestHandler) => unknown },
  container: Container,
): void {
  if (!container.isBound('SamlController')) {
    // Transient: each use reads the AppConfig bound now, so a settings reload reaches it.
    container
      .bind<SamlController>('SamlController')
      .toDynamicValue(
        () =>
          new SamlController(
            container.get<AppConfig>('AppConfig'),
            container.get<Logger>('Logger'),
            container.get<SessionService>('SessionService'),
            container.get<ICacheService>('RedisService'),
          ),
      );
  }
  if (!container.isBound('SamlDesktopHandoffService')) {
    container
      .bind<SamlDesktopHandoffService>('SamlDesktopHandoffService')
      .toDynamicValue(
        () => new SamlDesktopHandoffService(container.get('RedisService')),
      )
      .inSingletonScope();
  }
  // Built on the first request, so mounting needs nothing from the container yet.
  const lazy = (build: () => Router): RequestHandler => {
    let router: Router | undefined;
    return (req, res, next) => {
      try {
        router ??= build();
        void router(req, res, next);
      } catch (error) {
        next(error);
      }
    };
  };
  app.use(
    '/api/v1/saml',
    lazy(() => createSamlRouter(container)),
  );
  app.use(
    '/api/v1/configurationManager',
    lazy(() => createSamlConfigRouter(container)),
  );
}
