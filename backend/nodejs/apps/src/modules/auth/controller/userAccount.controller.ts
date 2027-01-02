import { confirmSignInLock } from '../utils/signInChanges';
import bcrypt from 'bcryptjs';
import { randomBytes } from 'crypto';
import { Request, Response, NextFunction } from 'express';

import {
  entityUserWriteJwtGenerator,
  iamJwtGenerator,
  iamUserLookupJwtGenerator,
  jwtGeneratorForForgotPasswordLink,
  mailJwtGenerator,
  passwordResetLinkLifetime,
} from '../../../libs/utils/createJwt';
import {
  asAccount,
  forOrg,
  inAccountOrg,
} from '../../../libs/context/orgContext';
import { generateOtp } from '../utils/generateOtp';

import { passwordValidator } from '../utils/passwordValidator';
import { getBrandConfig } from '../../../libs/branding';

import { AuthMethodType } from '../types/auth-method';
import {
  ResetLinkStoreNotReadyError,
  hashResetLink,
} from '../../../libs/repositories/reset-link/types';
import { getResetLinkRepository } from '../../../libs/repositories/reset-link';
import {
  getOrgAuthConfigRepository,
  type AuthStepDto,
} from '../../../libs/repositories/org-auth-config';
import { getCredentialRepository } from '../../../libs/repositories/credential';
import {
  MAX_WRONG_CREDENTIAL_ATTEMPTS,
  type CredentialDto,
} from '../../../libs/repositories/credential';
import { getActivityRepository } from '../../../libs/repositories/activity';
import { getUserRepository } from '../../../libs/repositories/user';
import type { UserDto } from '../../../libs/repositories/user';
import { createUnitOfWork } from '../../../libs/repositories/doc-store';
import {
  activityEndsSession,
  hasSessionStart,
  userActivitiesType,
} from '../../../libs/utils/userActivities.utils';
import {
  AuthenticatedUserRequest,
  AuthenticatedServiceRequest,
} from '../../../libs/middlewares/types';

import { AuthSessionRequest } from '../middlewares/types';

import { SessionData, SessionService } from '../services/session.service';
import {
  MicrosoftSignInConfig,
  microsoftAccountIdentity,
  validateAzureAdUser,
} from '../utils/azureAdTokenValidation';
import {
  GOOGLE_SIGN_IN_FAILED,
  verifyGoogleIdToken,
} from '../utils/googleIdTokenValidation';
import { IamService } from '../services/iam.service';
import { MailService } from '../services/mail.service';

import {
  BadGatewayError,
  BadRequestError,
  ConflictError,
  ForbiddenError,
  InternalServerError,
  NotFoundError,
  ServiceUnavailableError,
  UnauthorizedError,
  WrongCredentialError,
} from '../../../libs/errors/http.errors';
import { BaseError, withCause } from '../../../libs/errors/base.error';
import { audit, refusalReason } from '../../../libs/services/audit';
import { setContextIdentity } from '../../../libs/context/request-context';
import { logLevelFor } from '../../../libs/utils/error.middleware.utils';
import { classifyError } from '../../../libs/utils/error-class';
import { auditAuthRefusal, authRefusal } from '../utils/sign-in-audit';
import axios from 'axios';
import {
  markClientSafe,
  serverFailureMessage,
} from '../../../libs/errors/reader-friendly';
import { inject, injectable } from 'inversify';
import { Logger } from '../../../libs/services/logger.service';
import {
  DISABLED_ACCOUNT_SIGN_IN_MESSAGE,
  generateAuthToken,
  SERVICE_ACCOUNT_SIGN_IN_MESSAGE,
} from '../utils/generateAuthToken';
import {
  adoptIntoCookieRequested,
  refreshRotationWanted,
  SESSION_DELIVERY_COOKIE,
  sessionCameFromCookie,
  setSessionCookie,
  signedOutSessionTokens,
  wantsCookieDelivery,
} from '../session-cookie';
import { SessionReuseDetected, SessionRotation } from '../session-rotation';
import { signInStart } from '../../../libs/utils/session-clock';
import { SESSION_EXPIRED_MESSAGE } from '../../../libs/utils/user-session.utils';
import {
  chainSessionReplayAudit,
  type SessionReplayAudit,
} from '../session-replay-audit';
import { orgLifecycle } from '../../../libs/org-lifecycle';
import { emitPlatformEvent } from '../../../libs/platform-events';
import {
  ConfigurationManagerService,
  GOOGLE_AUTH_CONFIG_PATH,
  MICROSOFT_AUTH_CONFIG_PATH,
  SSO_AUTH_CONFIG_PATH,
} from '../services/cm.service';
import {
  withoutRemovedSignInMethods,
  type StoredAuthStep,
} from '../utils/removedSignInMethods';
import {
  everyStepPassable,
  judgingFailsClosed,
  signInStepsNow,
  type SignInSettings,
} from '../utils/signInMethodsThatWork';
import { anAdminHasPassword } from '../utils/adminPassword';
import { getSignInGate } from '../../../libs/edition/sign-in-gate';
import { AppConfig } from '../../tokens_manager/config/config';
import { getOrgRepository } from '../../../libs/repositories/org';
import { assertSmtpReady } from '../../mail/utils/smtp-configured';
import { mailConfigInternalUrl } from '../../user_management/constants/constants';
import {
  EntitiesEventProducer,
  Event,
  EventType,
  UserUpdatedEvent,
} from '../../user_management/services/entity_events.service';
import { verifyTurnstileToken } from '../../../libs/utils/turnstile-verification';
import { JitProvisioningService } from '../services/jit-provisioning.service';
import {
  assertMethodAllowedAtStep,
  IOrgAuthConfigLike,
} from '../utils/authMethodGuard';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import {
  refusalOutcome,
  signInMethod,
} from '../../../libs/utils/auth-attempt.utils';
import {
  executeConnectorCommand,
  handleBackendError,
} from '../../tokens_manager/utils/connector.utils';
import {
  CONFIG_AUTH_METHOD_CHANGED,
  notifyConfigChanged,
} from '../../notification/registry/config-events';
import { signInStepsDiffer } from '../../notification/registry/settings-change';
import { oneSignInChangeAtATime } from '../utils/signInChanges';
import {
  AUTH_PASSWORD_CHANGED,
  AUTH_PASSWORD_RESET,
  AUTH_PASSWORD_SET,
  notifyEachMembership,
} from '../../notification/registry/security-events';

const {
  LOGIN,
  LOGOUT,
  OTP_GENERATE,
  WRONG_OTP,
  WRONG_PASSWORD,
  REFRESH_TOKEN,
  PASSWORD_CHANGED,
  ACCOUNT_BLOCKED,
  ACCOUNT_DELETED,
} = userActivitiesType;
export const SALT_ROUNDS = 10;
export const ACCOUNT_NO_LONGER_ACTIVE =
  'Your account is no longer active. Contact your admin.';

// The users service answers with a JSON user document; anything else means no account.
const isAccountRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);
const BLOCK_COOLDOWN_DURATION_MS = 24 * 60 * 60 * 1000;

/** An id from a stored record (string or ObjectId) as audit() takes it; nothing when there is none. */
const idOf = (value: unknown): string | undefined => {
  if (typeof value === 'string') return value === '' ? undefined : value;
  const id = value as { toHexString?: () => string } | null | undefined;
  return typeof id?.toHexString === 'function' ? id.toHexString() : undefined;
};
export const ACCOUNT_BLOCKED_NO_PASSWORD_CHANGE =
  "You can't change your password while your account is blocked after too many wrong sign-in attempts. Ask an admin to unblock you.";
export const RESET_LINK_ALREADY_USED =
  'This reset link has already been used. Request a new one from the sign-in page.';
export const RESET_LINK_NOT_CHECKED =
  "We couldn't reset your password just now, and nothing was changed. Please try again in a moment.";
// The longest-lived link (a new account's first password) lasts 48 hours.
const RESET_LINK_FALLBACK_LIFETIME_MS = 48 * 60 * 60 * 1000;

export const SIGN_IN_SESSION_EXPIRED =
  'Your sign-in session expired. Start again from the sign-in page.';
export const SESSION_NO_LONGER_VALID =
  'Your session is no longer valid. Please sign in again.';
export const OTP_SEND_FAILED =
  "We couldn't send your sign-in code. Wait a minute and try again, or use another sign-in method.";
export const OTP_ALREADY_USED =
  'That sign-in code has already been used. Request a new code and try again.';
export const EMAIL_MISMATCH =
  "You signed in with a different account than the email you entered. Sign in with the matching account, or go back and enter that account's email.";
export const PROVIDER_SHARED_NO_EMAIL =
  "Your sign-in provider didn't share an email address, so we couldn't sign you in. Ask your admin to allow the email permission for PipesHub.";
export const GOOGLE_ID_TOKEN_MISSING =
  "Sign-in with Google didn't include an ID token. Send the token as credentials, or as credentials.credential.";
export const ADMIN_ONLY_SIGN_IN_SETTINGS =
  'Only workspace admins can view or change sign-in settings.';
export const SIGN_IN_STEP_NOT_USABLE =
  'Nobody could sign in with these settings: a step has no sign-in method that is ready to use. First set up a method you chose. Password needs an administrator who has a password, or mail set up to send the link for one; Email OTP needs email set up and turned on in Mail settings; Google and Microsoft need their client ID.';
export const SIGN_IN_ACCOUNT_CHANGED =
  'This step was completed with a different account than the step before it. Start again from the sign-in page and use the same account for every step.';
export const WRONG_EMAIL_OR_PASSWORD =
  'The email or password is incorrect. Check both and try again, or use Forgot password to set a new password.';
export const WRONG_SIGN_IN_CODE =
  "That sign-in code isn't right. Check the most recent code in your email, or request a new one.";
/** The answer to every password-reset request, whether or not the address has an account. */
export const PASSWORD_RESET_REQUESTED = {
  data: 'If an account exists for this email, a password reset link has been sent.',
};
export const SIGN_IN_CODE_REQUESTED =
  'If that email can sign in with a code, one is being sent. It works for 10 minutes. If nothing arrives, check your spam folder or try again later.';

/** The Google ID token from either documented form of `credentials`: the token itself, or `{ credential }` as Google's button returns it. */
export const googleIdTokenOf = (credentials: unknown): string => {
  const idToken =
    typeof credentials === 'string'
      ? credentials
      : (credentials as { credential?: unknown } | null)?.credential;
  if (typeof idToken !== 'string' || idToken === '') {
    throw authRefusal(
      new BadRequestError(GOOGLE_ID_TOKEN_MISSING),
      'sso_token_invalid',
    );
  }
  return idToken;
};

let decoyHash: Promise<string> | undefined;

// Refusals that have no stored hash to check still pay for one bcrypt
// comparison, so an unknown email doesn't answer noticeably faster than a
// real account.
async function compareWithDecoyHash(candidate: unknown): Promise<void> {
  decoyHash ??= bcrypt.hash(randomBytes(16).toString('hex'), SALT_ROUNDS);
  const hash = await decoyHash;
  await bcrypt.compare(typeof candidate === 'string' ? candidate : '', hash);
}

@injectable()
export class UserAccountController {
  constructor(
    @inject('AppConfig') protected config: AppConfig,
    @inject('IamService') protected iamService: IamService,
    @inject('MailService') protected mailService: MailService,
    @inject('SessionService') protected sessionService: SessionService,
    @inject('ConfigurationManagerService')
    protected configurationManagerService: ConfigurationManagerService,
    @inject('Logger') protected logger: Logger,
    @inject('JitProvisioningService')
    protected jitProvisioningService: JitProvisioningService,
    @inject('EntitiesEventProducer')
    protected eventService: EntitiesEventProducer,
  ) {}

  /** Refresh-token families (ADR-WEB-02 D9): started at sign-in, rotated on every refresh. */
  protected readonly sessions = new SessionRotation(
    () => this.config.scopedJwtSecret,
  );

  /** Where an ended sign-in is recorded: the org's audit chain. */
  protected sessionReplayAudit: SessionReplayAudit = chainSessionReplayAudit();

  /**
   * If the verified token contains an 'email' claim (e.g. the mail attribute in Entra ID)
   * that differs from the stored/session email (which may be the UPN), correct it.
   * When a userId is provided the DB record is updated; the in-memory object is always mutated.
   */
  protected async correctEmailFromToken(
    decodedToken: Record<string, any>,
    target: Record<string, any>,
    context: string,
    emailClaimTrusted: boolean,
  ): Promise<void> {
    const tokenEmail =
      typeof decodedToken.email === 'string' ? decodedToken.email : undefined;
    const targetEmail =
      typeof target.email === 'string' ? target.email.toLowerCase() : '';
    if (
      !emailClaimTrusted ||
      tokenEmail === undefined ||
      tokenEmail === '' ||
      tokenEmail.toLowerCase() === targetEmail
    ) {
      return;
    }
    // Only rename an account that this token signs in by its UPN; never move
    // another account's email.
    const signInNames = [decodedToken.preferred_username, decodedToken.upn]
      .filter((name): name is string => typeof name === 'string')
      .map((name) => name.toLowerCase());
    if (!signInNames.includes(targetEmail)) {
      return;
    }
    if (target._id) {
      try {
        // as the account's org: the sign-in that verified the token may have none bound yet
        await inAccountOrg(
          target.orgId ? String(target.orgId) : '',
          String(target._id),
          'sign-in',
          () =>
            getUserRepository().correctEmail(
              String(target._id),
              tokenEmail.toLowerCase(),
            ),
        );
        audit('auth.email.change', {
          actor: String(target._id),
          org: typeof target.orgId === 'string' ? target.orgId : undefined,
          outcome: 'success',
          reason: 'sso_mail_claim',
        });
      } catch (emailUpdateError) {
        // Email update may fail if another user already has this email (unique constraint).
        // Log and continue — the user can still log in with their current email.
        this.logger.warn('auth.email.correct_failed', {
          user_id: String(target._id),
          error_class: classifyError(emailUpdateError),
        });
        return;
      }
    } else {
      this.logger.debug(
        `${context}: using the email from the token instead of the sign-in email`,
      );
    }
    target.email = tokenEmail.toLowerCase();
  }

  // A later sign-in step must prove the account an earlier step already proved.
  protected assertSameAccountAsEarlierSteps(
    sessionInfo: SessionData,
    user: Record<string, unknown> | null | undefined,
  ): void {
    const userId = idOf(user?._id) ?? '';
    if (Number(sessionInfo.currentStep) > 0 && userId !== sessionInfo.userId) {
      throw authRefusal(
        new WrongCredentialError(SIGN_IN_ACCOUNT_CHANGED),
        'account_changed',
      );
    }
  }

  async generateHashedOTP() {
    const otp = generateOtp();
    const hashedOTP = await bcrypt.hash(otp, SALT_ROUNDS);

    return { otp, hashedOTP };
  }

  protected getBlockedUntilIso(
    userCredentials: CredentialDto,
  ): string | undefined {
    const blockExpiresAt = userCredentials.blockExpiresAt;
    if (!blockExpiresAt) {
      return undefined;
    }

    const blockedUntilDate = blockExpiresAt;
    if (Number.isNaN(blockedUntilDate.getTime())) {
      return undefined;
    }

    return blockedUntilDate.toISOString();
  }

  protected async ensureBlockStatus(
    userCredentials: CredentialDto,
  ): Promise<boolean> {
    if (!userCredentials.isBlocked) {
      return false;
    }

    const now = Date.now();
    const blockExpiresAtTime =
      userCredentials.blockExpiresAt?.getTime() ?? null;

    if (blockExpiresAtTime && blockExpiresAtTime <= now) {
      await getCredentialRepository().clearBlock(
        String(userCredentials.userId),
        userCredentials.orgId,
      );
      userCredentials.isBlocked = false;
      userCredentials.wrongCredentialCount = 0;
      userCredentials.blockExpiresAt = null;
      audit('auth.account.unlock', {
        target: String(userCredentials.userId),
        targetIsUser: true,
        org: userCredentials.orgId,
        outcome: 'success',
        reason: 'block_expired',
      });
      return false;
    }

    return true;
  }

  // Not awaited: waiting for the mail service would make the attempt that
  // locks an account slower than any other refusal, and a failed send must
  // not turn that refusal into a server error.
  protected notifyAccountLocked(
    email: string,
    userId: string,
    orgId: string,
  ): void {
    void (async () => {
      try {
        const org = await getOrgRepository().getLive(orgId);
        const user = await getUserRepository().getLive(orgId, userId);
        await this.mailService.sendMail({
          emailTemplateType: 'suspiciousLoginAttempt',
          initiator: {
            jwtAuthToken: mailJwtGenerator(email, this.config.scopedJwtSecret),
            orgId,
          },
          usersMails: [email],
          subject: 'Alert : Suspicious Login Attempt Detected',
          templateData: {
            orgName: org?.shortName || org?.registeredName,
            name: user?.fullName,
          },
        });
      } catch (error) {
        this.logger[logLevelFor(error)](
          "The account-locked email couldn't be sent",
          {
            user_id: userId,
            error,
          },
        );
      }
    })();
  }

  async verifyOTP(
    userId: string,
    orgId: string,
    inputOTP: any,
    email: string,
    ipAddress: string,
  ) {
    const userCredentials = await getCredentialRepository().find(userId, orgId);
    if (!userCredentials) {
      await compareWithDecoyHash(inputOTP);
      throw authRefusal(new WrongCredentialError(WRONG_SIGN_IN_CODE), 'no_otp');
    }
    // A locked account, a missing code and an expired code are all answered
    // like a wrong code, since an unknown email can only ever get that answer.
    // The owner learns about a lock from the email sent when it was applied.
    const locked = await this.ensureBlockStatus(userCredentials);
    if (
      locked ||
      !userCredentials.otpValidity ||
      !userCredentials.hashedOTP ||
      Date.now() > userCredentials.otpValidity
    ) {
      await compareWithDecoyHash(inputOTP);
      throw authRefusal(
        new WrongCredentialError(WRONG_SIGN_IN_CODE),
        locked
          ? 'locked'
          : userCredentials.otpValidity && userCredentials.hashedOTP
            ? 'otp_expired'
            : 'no_otp',
      );
    }

    // The attempt is counted before the code is compared. Counting it
    // afterwards lets every request already in flight be compared before the
    // first of them has raised the counter, so a burst gets past the limit.
    const attempt = await this.reserveCredentialAttempt(userId, orgId);
    if (!attempt?.hashedOTP) {
      await compareWithDecoyHash(inputOTP);
      throw authRefusal(new WrongCredentialError(WRONG_SIGN_IN_CODE), 'locked');
    }

    // Ensure OTP is a string for bcrypt.compare (bcrypt requires both arguments to be strings)
    const otpString = String(inputOTP);
    const isMatching = await bcrypt.compare(otpString, attempt.hashedOTP);
    if (!isMatching) {
      await getActivityRepository().record({
        email: email,
        activityType: WRONG_OTP,
        ipAddress: ipAddress,
        loginMode: 'OTP',
      });
      if (attempt.wrongCredentialCount >= MAX_WRONG_CREDENTIAL_ATTEMPTS) {
        attempt.isBlocked = true;
        attempt.blockExpiresAt = new Date(
          Date.now() + BLOCK_COOLDOWN_DURATION_MS,
        );
        await getCredentialRepository().setBlocked(
          userId,
          orgId,
          attempt.blockExpiresAt,
        );
        await getActivityRepository().record({
          userId: userId,
          orgId: orgId,
          email: email,
          activityType: ACCOUNT_BLOCKED,
          ipAddress: ipAddress,
          loginMode: 'OTP',
        });
        audit('auth.account.lock', {
          actor: userId,
          org: orgId,
          outcome: 'success',
          reason: 'too_many_attempts',
          authMethod: AuthMethodType.OTP,
        });

        this.notifyAccountLocked(email, userId, orgId);
      }
      throw authRefusal(
        new WrongCredentialError(WRONG_SIGN_IN_CODE),
        'bad_otp',
      );
    }

    // Clearing the code in the same write that matches it makes it single-use,
    // even when two requests race with the same code.
    const claimed = await getCredentialRepository().claimOtp(
      userId,
      orgId,
      attempt.hashedOTP,
    );
    if (!claimed) {
      throw authRefusal(
        new WrongCredentialError(OTP_ALREADY_USED),
        'otp_already_used',
      );
    }
    // After the claim, and separate from it: tying the claim to the counter
    // would let another request's reservation stop a correct code being used.
    await this.giveBackCredentialAttempt(
      userId,
      orgId,
      attempt.wrongCredentialCount,
    );

    return { statusCode: 200 };
  }

  async verifyPassword(password: string, hashedPassword: string) {
    return bcrypt.compare(password, hashedPassword);
  }

  // Shared by the code and the password sign-in. Null once the account is
  // locked or has no attempts left.
  async reserveCredentialAttempt(userId: string, orgId: string) {
    return getCredentialRepository().reserveAttempt(
      userId,
      orgId,
      MAX_WRONG_CREDENTIAL_ATTEMPTS,
    );
  }

  // Resets the counter after a successful sign-in, but only while it still
  // reads what this request's reservation left it at and the account is not
  // locked. Otherwise a success would wipe out attempts that other requests
  // reserved in the meantime.
  async releaseCredentialAttempt(
    userId: string,
    orgId: string,
    reservedCount: number,
  ) {
    await getCredentialRepository().releaseAttempt(
      userId,
      orgId,
      reservedCount,
    );
  }

  /**
   * After a correct credential: its own attempt is given back and the ones before it stay counted until the sign-in is
   * finished. Otherwise whoever holds the password could guess the emailed code without end, signing in with the
   * password in between.
   */
  private async giveBackCredentialAttempt(
    userId: string,
    orgId: string,
    reservedCount: number,
  ): Promise<void> {
    await getCredentialRepository().releaseAttempt(
      userId,
      orgId,
      reservedCount,
      reservedCount - 1,
    );
  }

  async incrementWrongCredentialCount(userId: string, orgId: string) {
    return getCredentialRepository().incrementWrongCount(userId, orgId);
  }
  // The caller comes from the verified token on req.user, never from the request body.
  private callerIdentity(req: AuthSessionRequest): {
    userId: string;
    orgId: string;
  } {
    const userId = String(req.user?.userId ?? '');
    const orgId = String(req.user?.orgId ?? '');
    if (!userId || !orgId) {
      throw new UnauthorizedError(SESSION_NO_LONGER_VALID);
    }
    return { userId, orgId };
  }

  async getPasswordStatus(
    req: AuthSessionRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const { userId, orgId } = this.callerIdentity(req);
      const userCredentialData = await getCredentialRepository().find(
        userId,
        orgId,
      );
      res.json({ hasPassword: !!userCredentialData?.hashedPassword });
    } catch (error) {
      next(error);
    }
  }

  // Users who signed in only through SSO have no password. They set one through the
  // same emailed single-use link as a forgotten password, so the inbox is the proof.
  async sendPasswordSetupEmail(
    req: AuthSessionRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const { userId, orgId } = this.callerIdentity(req);
      const userCredentialData = await getCredentialRepository().find(
        userId,
        orgId,
      );
      if (userCredentialData?.hashedPassword) {
        throw new BadRequestError(
          'A password is already set. Use change password instead.',
        );
      }
      const userFindResult = await this.iamService.getUserById(
        userId,
        iamUserLookupJwtGenerator(userId, orgId, this.config.scopedJwtSecret),
      );
      if (userFindResult.statusCode !== 200) {
        throw new NotFoundError(SESSION_NO_LONGER_VALID);
      }
      await this.sendForgotPasswordEmail(
        userFindResult.data as Record<string, unknown>,
      );
      audit('auth.password_setup.request', { outcome: 'success' });
      res.status(200).send({ data: 'mail sent' });
    } catch (error) {
      next(error);
    }
  }

  async hasPasswordMethod(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = req.tokenPayload?.orgId as string;
      const orgAuthConfig = await getOrgAuthConfigRepository().get(orgId);
      // Read like sign-in does: a policy saved before 1.0 that named a removed
      // method already offers password, before the migration writes it.
      const isPasswordAuthEnabled =
        !!orgAuthConfig &&
        (
          await signInStepsNow(
            orgAuthConfig.authSteps,
            await getSignInGate().unavailable(),
            this.signInSettings(orgId),
          )
        ).some((step) =>
          step.allowedMethods.some((m) => m.type === 'password'),
        );
      res.json({
        isPasswordAuthEnabled,
      });
    } catch (error) {
      next(error);
    }
  }

  async initAuth(
    req: AuthSessionRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const email = req.body?.email || '';

      // the organisation was found by the server itself (the install's first), so its configuration is read as that organisation
      // With no live organisation, the lifecycle hook may still name one whose people can prove who they are.
      const org =
        (await getOrgRepository().getFirstLive({ hydrate: true })) ??
        (await orgLifecycle().orgLifecycleHook?.signInPageOrg()) ??
        null;
      const orgAuthConfig = org
        ? await forOrg(org._id, 'sign-in-page', () =>
            getOrgAuthConfigRepository().getLive(org._id),
          )
        : null;

      const newUser = { orgId: org?._id, email: '', _id: '' };

      // A policy saved before 1.0 may still name a removed method until the
      // startup migration rewrites it; one the edition holds back stays saved.
      const unavailable = await getSignInGate().unavailable();
      const stepsNow = (orgId: string): Promise<StoredAuthStep[]> =>
        signInStepsNow(
          orgAuthConfig?.authSteps,
          unavailable,
          this.signInSettings(orgId),
        );
      const authSteps = org
        ? await forOrg(org._id, 'sign-in-page', () => stepsNow(org._id))
        : await stepsNow('');
      const dbMethods = authSteps[0]?.allowedMethods.map((m) => m.type) ?? [];

      const allowedMethods: string[] = []; // Methods to show on frontend
      const jitEnabledMethods: string[] = []; // Only methods with JIT actually ON
      const authProviders: Record<string, any> = {};
      const jitConfig: Record<string, boolean> = {};

      const configMethodMap: Record<string, { path: string; key: string }> = {
        google: { path: GOOGLE_AUTH_CONFIG_PATH, key: 'google' },
        microsoft: { path: MICROSOFT_AUTH_CONFIG_PATH, key: 'microsoft' },
        samlSso: { path: SSO_AUTH_CONFIG_PATH, key: 'saml' },
      };

      if (orgAuthConfig) {
        for (const method of dbMethods) {
          // CASE 1: Static methods (otp, password)
          // These are allowed methods, but NEVER trigger jitEnabled flags
          if (method === 'otp' || method === 'password') {
            allowedMethods.push(method);
            continue;
          }

          // CASE 2: Config-based methods
          const mapping = configMethodMap[method];
          if (!mapping) continue;

          try {
            const configResponse =
              await this.configurationManagerService.getConfig(
                this.config.cmBackend,
                mapping.path,
                newUser,
                this.config.scopedJwtSecret,
              );

            const configData = configResponse.data;
            const samlData = configData as
              { entryPoint?: unknown; samlPlatform?: unknown } | undefined;
            // The SAML settings answer even when nothing is saved yet.
            if (method === 'samlSso' && !samlData?.entryPoint) continue;

            // Always add to allowed list if config exists
            allowedMethods.push(method);
            // SAML needs only the button's label; the rest stays on the server.
            authProviders[mapping.key] =
              method === 'samlSso'
                ? { samlPlatform: samlData?.samlPlatform }
                : configData;

            if (configData?.enableJit === true) {
              jitEnabledMethods.push(method);
              jitConfig[mapping.key] = true;
            }
          } catch (e) {
            this.logger.debug(
              `${method} config fetch failed, not adding to allowed methods`,
            );
          }
        }
      }

      // Final check: if no methods from DB were valid/found, fallback to password
      const finalMethods =
        allowedMethods.length > 0 ? allowedMethods : ['password'];

      const session = await this.sessionService.createSession({
        userId: 'NOT_FOUND',
        email: email,
        orgId: orgAuthConfig ? orgAuthConfig.orgId : '',
        authConfig: authSteps,
        currentStep: 0,

        jitConfig: jitEnabledMethods.length > 0 ? jitConfig : undefined,
      });

      if (session?.token) res.setHeader('x-session-token', session.token);

      res.json({
        currentStep: 0,
        allowedMethods: finalMethods,
        message: 'Authentication initialized',
        authProviders,
        jitEnabled: jitEnabledMethods.length > 0,
      });
    } catch (error) {
      next(error);
    }
  }

  async sendForgotPasswordEmail(user: Record<string, any>) {
    try {
      const { passwordResetToken, mailAuthToken } =
        jwtGeneratorForForgotPasswordLink(
          user.email,
          user._id,
          user.orgId,
          this.config.scopedJwtSecret,
        );
      const resetPasswordLink = `${this.config.frontendUrl}/reset-password#token=${passwordResetToken}`;
      const org = await asAccount(
        String(user.orgId),
        String(user._id),
        'address-lookup',
        () => getOrgRepository().getLive(String(user.orgId)),
      );
      await this.mailService.sendMail({
        emailTemplateType: 'resetPassword',
        initiator: {
          jwtAuthToken: mailAuthToken,
          orgId: user.orgId?.toString(),
        },
        usersMails: [user.email],
        subject: `${getBrandConfig().productName} | Reset your password!`,
        templateData: {
          orgName: org?.shortName || org?.registeredName,
          name: user.fullName,
          link: resetPasswordLink,
          linkLifetime: passwordResetLinkLifetime().description,
        },
      });

      return {
        statusCode: 200,
        data: 'mail sent',
      };
    } catch (error) {
      throw error;
    }
  }

  async isPasswordSame(newPassword: string, currentHashedPassword: string) {
    if (!newPassword || !currentHashedPassword) {
      throw new BadRequestError(
        'Both new password and current hashed password are required',
      );
    }
    // Use bcrypt.compare to check if the new password matches the current hash
    const isSame = await bcrypt.compare(newPassword, currentHashedPassword);

    return isSame;
  }

  async updatePassword(
    userId: string,
    orgId: string,
    newPassword: string,
    ipAddress: string,
    onPasswordSaved?: (saved: { hadPassword: boolean }) => void,
    beforeSave?: () => Promise<void>,
    // The single-use link proves the inbox, which wrong guesses by a stranger do not: it ends a lock.
    provenByMail = false,
  ) {
    try {
      const isPasswordValid = passwordValidator(newPassword);
      if (!isPasswordValid) {
        throw new BadRequestError(
          'Password should have minimum 8 characters with at least one uppercase, one lowercase, one number, and one special character, and be no longer than 72 bytes.',
        );
      }
      const userCredentialData = await getCredentialRepository().find(
        userId,
        orgId,
      );

      if (
        !provenByMail &&
        userCredentialData &&
        (await this.ensureBlockStatus(userCredentialData))
      ) {
        // Tagged there, not at the callers: locked means the same for all three.
        throw this.passwordChangeBlocked(userCredentialData);
      }

      if (
        userCredentialData?.hashedPassword &&
        (await this.isPasswordSame(
          newPassword,
          userCredentialData.hashedPassword,
        ))
      ) {
        throw new BadRequestError('Old and new password cannot be same');
      }

      const hashedPassword = await bcrypt.hash(newPassword, SALT_ROUNDS);
      // Whatever must still hold when the work is done and only the write is left (the caller's session, for a change by its owner).
      await beforeSave?.();

      await getCredentialRepository().savePassword(
        userId,
        orgId,
        hashedPassword,
        ipAddress,
      );
      onPasswordSaved?.({ hadPassword: !!userCredentialData?.hashedPassword });

      await getActivityRepository().record({
        orgId: orgId,
        userId: userId,
        activityType: PASSWORD_CHANGED,
        ipAddress: ipAddress,
      });
      // Last: the record above ends the earlier sessions, and the link is spent, so a failure here must not skip it.
      if (provenByMail)
        await getCredentialRepository().clearBlock(userId, orgId);

      return { statusCode: 200, data: 'password updated' };
    } catch (error) {
      throw error;
    }
  }

  /** The refusal of a password change on a locked account, with when the lock ends if that is known. */
  protected passwordChangeBlocked(
    credential: CredentialDto | null,
  ): BadRequestError {
    const blockedUntil = credential && this.getBlockedUntilIso(credential);
    return authRefusal(
      new BadRequestError(
        blockedUntil
          ? `${ACCOUNT_BLOCKED_NO_PASSWORD_CHANGE} [blockedUntil:${blockedUntil}]`
          : ACCOUNT_BLOCKED_NO_PASSWORD_CHANGE,
      ),
      'locked',
    );
  }

  forgotPasswordEmail = async (
    req: Request,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    // Always responds 200 with the same generic message regardless of whether
    // the email is registered, so the response cannot be used to enumerate
    // accounts. Validation and CAPTCHA failures still surface as errors.
    try {
      const { email, 'cf-turnstile-response': turnstileToken } = req.body;
      if (!email) {
        throw new BadRequestError('Email is required');
      }

      const turnstileSecretKey = process.env.TURNSTILE_SECRET_KEY;
      if (turnstileSecretKey) {
        const isValid = await verifyTurnstileToken(
          turnstileToken,
          turnstileSecretKey,
          req.ip,
          this.logger,
        );
        if (!isValid) {
          throw authRefusal(
            new WrongCredentialError(
              'Invalid CAPTCHA verification. Please try again.',
            ),
            'captcha_failed',
          );
        }
      }

      // Before any lookup, so every address gets the same answer.
      await this.assertSignInEmailReady();
      res.status(200).send(PASSWORD_RESET_REQUESTED);
      // Lookup and mail run after the reply so latency does not reveal whether the account exists.
      void this.sendResetIfAccountExists(email);
      return;
    } catch (error) {
      auditAuthRefusal('auth.password_reset.request', error);
      next(error);
    }
  };

  /**
   * A reset link or sign-in code goes out by email: with email not set up or turned off, say so
   * (400, `smtp_not_configured` or `email_turned_off`) rather than answer "sent" for a mail that
   * never comes. It is a fact about the install, not about any account. A failed read raises.
   */
  protected async assertSignInEmailReady(): Promise<void> {
    const org = await getOrgRepository().getFirstLive();
    if (!org) return;
    const response = await this.configurationManagerService.getConfig(
      this.config.cmBackend,
      mailConfigInternalUrl,
      { orgId: org._id, email: '', _id: '' },
      this.config.scopedJwtSecret,
    );
    assertSmtpReady(response.data as Record<string, unknown> | null);
  }

  private async sendResetIfAccountExists(email: string): Promise<void> {
    try {
      const authToken = iamJwtGenerator(email, this.config.scopedJwtSecret);
      const user = await this.iamService.getUserByEmail(email, authToken);

      const account = user.data as
        { _id?: unknown; orgId?: unknown; isDisabled?: unknown } | undefined;
      if (user.statusCode === 200 && account?.isDisabled === true) {
        audit('auth.password_reset.request', {
          actor: idOf(account._id),
          org: idOf(account.orgId),
          outcome: 'failure',
          reason: 'account_disabled',
        });
      } else if (user.statusCode === 200 && account) {
        await this.sendForgotPasswordEmail(account);
        audit('auth.password_reset.request', {
          actor: idOf(account._id),
          org: idOf(account.orgId),
          outcome: 'success',
        });
      } else {
        audit('auth.password_reset.request', {
          outcome: 'failure',
          reason: 'unknown_user',
        });
      }
    } catch (lookupOrSendError) {
      // The reply has gone; this line is the only record of the failure.
      this.logger[logLevelFor(lookupOrSendError)](
        "The password reset email couldn't be sent",
        { error: lookupOrSendError },
      );
    }
  }
  async setUpAuthConfig(req: AuthSessionRequest, res: Response): Promise<void> {
    try {
      // Check if an org auth config already exists (excluding deleted ones)
      if (await getOrgAuthConfigRepository().anyLive()) {
        res.status(200).json({ message: 'Org config already done' });
        return;
      }

      const {
        contactEmail,
        registeredName,
        adminFullName,
        sendEmail = false,
      } = req.body;

      // Create organization
      const orgData = {
        contactEmail,
        registeredName,
        adminFullName,
        sendEmail,
      };
      const result = await this.iamService.createOrg(orgData, '');

      if (!result?.data) {
        throw markClientSafe(
          new BadGatewayError(serverFailureMessage('create the organisation')),
        );
      }

      const { _id: orgId, domain } = result.data;

      // Transaction only when a replica set is available
      await forOrg(orgId as string, 'setup', () =>
        createUnitOfWork(this.config.rsAvailable === 'true').run((tx) =>
          getOrgAuthConfigRepository().createDefault(
            orgId as string,
            domain as string | undefined,
            tx,
          ),
        ),
      );

      res.status(201).json({ message: 'Org Auth Config created successfully' });
      return;
    } catch (error) {
      throw error;
    }
  }
  x509ToBase64(certString: string) {
    const buffer = Buffer.from(certString, 'utf-8'); // Convert string to Buffer
    return buffer.toString('base64'); // Convert to Base64
  }
  async getAuthMethod(
    req: AuthSessionRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      if (!req.user) {
        throw new BadRequestError('User not authenticated');
      }

      const orgId = req.user.orgId as string;
      const userId = req.user.userId as string;

      const adminCheckResult = await this.iamService.checkAdminUser(
        userId,
        iamUserLookupJwtGenerator(userId, orgId, this.config.scopedJwtSecret),
      );

      if (adminCheckResult.statusCode !== 200) {
        throw new NotFoundError(ADMIN_ONLY_SIGN_IN_SETTINGS);
      }

      if (!orgId) {
        throw new BadRequestError('OrgId are required');
      }

      // Fetch organization's authentication config
      const orgAuthConfig = await getOrgAuthConfigRepository().get(orgId);

      if (!orgAuthConfig) {
        throw new NotFoundError('Organisation config not found');
      }
      const unavailableMethods = await getSignInGate().unavailable();
      const authMethod = withoutRemovedSignInMethods(
        orgAuthConfig.authSteps,
        unavailableMethods,
      ).steps;

      // The page hides what is held back, so a save cannot turn it on.
      res.status(200).json({ authMethods: authMethod, unavailableMethods });
    } catch (error) {
      next(error);
    }
  }
  /**
   * Refuses a policy with a step nobody could pass, since that locks out everyone, the admin included.
   * A setting that can't be read raises: an outage is never taken for "not set up".
   */
  async assertEveryStepUsable(
    steps: readonly { allowedMethods: readonly { type: string }[] }[],
    orgId: string,
  ): Promise<void> {
    const passable = await everyStepPassable(steps, this.signInSettings(orgId));
    if (!passable) throw new BadRequestError(SIGN_IN_STEP_NOT_USABLE);
  }

  /** What `orgId`'s sign-in methods depend on, as sign-in reads it. */
  private signInSettings(orgId: string): SignInSettings {
    const read = async (path: string): Promise<Record<string, unknown>> => {
      const response = await this.configurationManagerService.getConfig(
        this.config.cmBackend,
        path,
        { orgId, email: '', _id: '' },
        this.config.scopedJwtSecret,
      );
      return (response.data ?? {}) as Record<string, unknown>;
    };
    const paths = {
      google: GOOGLE_AUTH_CONFIG_PATH,
      microsoft: MICROSOFT_AUTH_CONFIG_PATH,
      samlSso: SSO_AUTH_CONFIG_PATH,
    };
    return {
      mail: () => read(mailConfigInternalUrl),
      provider: (method) => read(paths[method]),
      adminHasPassword: () => anAdminHasPassword(orgId),
    };
  }

  /** `check` refuses the policy; it and the save are one turn, so nothing it read changes before the policy is stored. */
  async updateAuthMethod(
    req: AuthSessionRequest,
    res: Response,
    next: NextFunction,
    check: () => Promise<void> = () => Promise.resolve(),
  ): Promise<void> {
    try {
      const { authMethod } = req.body; // Get auth method and organization ID from request
      if (!req.user) {
        throw new UnauthorizedError('User not authenticated');
      }

      const orgId = req.user.orgId as string;
      const userId = req.user.userId as string;

      const adminCheckResult = await this.iamService
        .checkAdminUser(
          userId,
          iamUserLookupJwtGenerator(userId, orgId, this.config.scopedJwtSecret),
        )
        .catch((error: unknown) => {
          // IAM answers a member with 403, which its client throws.
          if (axios.isAxiosError(error) && error.response?.status === 403) {
            throw authRefusal(error, 'not_admin');
          }
          throw error;
        });

      if (adminCheckResult.statusCode !== 200) {
        throw authRefusal(
          new NotFoundError(ADMIN_ONLY_SIGN_IN_SETTINGS),
          'not_admin',
        );
      }

      if (!authMethod) {
        throw new BadRequestError('Auth method is required');
      }

      // Only what has to be ordered with a change to mail: whether the caller is an admin was asked before.
      const { before, updated } = await oneSignInChangeAtATime(async () => {
        await check();
        const repository = getOrgAuthConfigRepository();
        const stored = await judgingFailsClosed(() => repository.get(orgId));
        await confirmSignInLock();
        return {
          before: stored,
          updated: await repository.replaceSteps(
            orgId,
            authMethod as AuthStepDto[],
          ),
        };
      });

      if (!updated) {
        throw new NotFoundError('Organization config not found');
      }

      audit('auth.policy.update', { outcome: 'success' });
      if (signInStepsDiffer(before?.authSteps, updated.authSteps)) {
        void notifyConfigChanged(CONFIG_AUTH_METHOD_CHANGED, orgId, userId);
      }
      res.status(200).json({ message: 'Auth method updated', authMethod });
    } catch (error) {
      auditAuthRefusal('auth.policy.update', error);
      next(error);
    }
  }

  async resetPasswordViaEmailLink(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const { password } = req.body;
      if (!password) {
        throw new BadRequestError('password is required');
      }
      const orgId = req.tokenPayload?.orgId;
      const userId = req.tokenPayload?.userId;
      const linkHash = await this.claimResetLink(req);
      let passwordSaved = false;
      try {
        const userFindResult = await this.iamService.getUserById(
          userId,
          iamUserLookupJwtGenerator(userId, orgId, this.config.scopedJwtSecret),
        );

        if (userFindResult.statusCode !== 200) {
          throw authRefusal(
            new NotFoundError(SESSION_NO_LONGER_VALID),
            'unknown_user',
          );
        }
        const onSaved = (saved: { hadPassword: boolean }): void => {
          passwordSaved = true;
          // Once saved, the reset happened, even if recording it fails next.
          emitPlatformEvent('user.password_reset.completed', {
            orgId: String(orgId),
            userId: String(userId),
          });
          notifyEachMembership(
            (userFindResult.data as { email: string }).email,
            // The link of an invite sets the first password: that is not a reset.
            saved.hadPassword ? AUTH_PASSWORD_RESET : AUTH_PASSWORD_SET,
            { orgId: orgId as string, userId: userId as string },
          );
        };
        await this.updatePassword(
          userId,
          orgId,
          password,
          req.ip!,
          onSaved,
          undefined,
          true,
        );
        audit('auth.password_reset.complete', { outcome: 'success' });
      } catch (error) {
        // Until the new password is saved nothing has changed, so the link is
        // handed back for another attempt. Once it is saved the link is spent,
        // even if recording the change fails afterwards.
        if (!passwordSaved) {
          await this.releaseResetLink(linkHash);
        }
        throw error;
      }

      res.status(200).send({ data: 'password reset' });
      return;
    } catch (error) {
      auditAuthRefusal('auth.password_reset.complete', error);
      next(error);
    }
  }

  /**
   * Mark the link used before any reset work, so of two simultaneous requests
   * only one proceeds. The PASSWORD_CHANGED check in scopedTokenValidator stops
   * a later reuse, but that activity is written only when a reset finishes.
   */
  protected async claimResetLink(
    req: AuthenticatedServiceRequest,
  ): Promise<string> {
    // The token the middleware verified, not a re-parse of the header: two
    // spellings of one header must be one link.
    const token = req.verifiedToken ?? '';
    if (token === '') {
      throw new UnauthorizedError('No token provided');
    }
    const linkHash = hashResetLink(token);
    const exp: unknown = req.tokenPayload?.exp;
    const expiresAt = new Date(
      typeof exp === 'number'
        ? exp * 1000
        : Date.now() + RESET_LINK_FALLBACK_LIFETIME_MS,
    );

    try {
      const claimed = await getResetLinkRepository().claim({
        linkHash,
        userId: String(req.tokenPayload?.userId),
        orgId: String(req.tokenPayload?.orgId),
        expiresAt,
      });
      if (!claimed) {
        throw authRefusal(
          new UnauthorizedError(RESET_LINK_ALREADY_USED),
          'link_used',
        );
      }
    } catch (error) {
      if (error instanceof ResetLinkStoreNotReadyError) {
        this.logger.error('The used reset link index could not be built', {
          error,
        });
        throw new ServiceUnavailableError(RESET_LINK_NOT_CHECKED);
      }
      throw error;
    }
    return linkHash;
  }

  protected async releaseResetLink(linkHash: string): Promise<void> {
    try {
      await getResetLinkRepository().release(linkHash);
    } catch (error) {
      // The reset's own error is the one to report; this only costs the person
      // a fresh link.
      this.logger[logLevelFor(error)](
        'Could not hand back an unused reset link',
        {
          error,
        },
      );
    }
  }

  async resetPassword(
    req: AuthSessionRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const {
        newPassword,
        currentPassword,
        'cf-turnstile-response': turnstileToken,
      } = req.body;

      if (!currentPassword) {
        throw new BadRequestError('currentPassword is required');
      }
      if (!newPassword) {
        throw new BadRequestError('newPassword is required');
      }

      // Verify Turnstile token if secret key is configured
      const turnstileSecretKey = process.env.TURNSTILE_SECRET_KEY;
      if (turnstileSecretKey) {
        const isTurnstileValid = await verifyTurnstileToken(
          turnstileToken,
          turnstileSecretKey,
        );
        if (!isTurnstileValid) {
          throw authRefusal(
            new BadRequestError(
              'Invalid CAPTCHA verification. Please try again.',
            ),
            'captcha_failed',
          );
        }
      }

      const { userId, orgId } = this.callerIdentity(req);
      const userCredentialData = await getCredentialRepository().find(
        userId,
        orgId,
      );

      if (!userCredentialData) {
        throw new NotFoundError('Previous password not found');
      }
      if (currentPassword === newPassword) {
        throw new BadRequestError('Current and new password cannot be same');
      }
      if (await this.ensureBlockStatus(userCredentialData)) {
        throw this.passwordChangeBlocked(userCredentialData);
      }

      // Counted like a sign-in's, before the compare: an open session must not be a way to guess on without end.
      // An account with no password has nothing to guess, so nothing is counted.
      const attempt = userCredentialData.hashedPassword
        ? await this.reserveCredentialAttempt(userId, orgId)
        : userCredentialData;
      if (!attempt) {
        throw this.passwordChangeBlocked(null);
      }
      const isPasswordCorrect =
        !!attempt.hashedPassword &&
        (await bcrypt.compare(currentPassword, attempt.hashedPassword));
      if (!isPasswordCorrect) {
        if (attempt.hashedPassword) {
          await this.lockAfterLastAttempt(
            attempt,
            { userId, orgId, email: String(req.user?.email ?? '') },
            req.ip || ' ',
          );
        }
        throw authRefusal(
          new BadRequestError('Current password is incorrect.'),
          'bad_current_password',
        );
      }
      await this.releaseCredentialAttempt(
        userId,
        orgId,
        attempt.wrongCredentialCount,
      );
      // A sign-out, lock or removal that landed while the current password was being checked ends this session: it must not
      // change the password either, so the session is looked at again right before the change is saved.
      const sessionBefore = req.user as Record<string, unknown> | undefined;
      await this.refuseIfSessionEnded(
        sessionBefore?.userId as string | undefined,
        sessionBefore?.orgId as string | undefined,
        sessionBefore?.sst as number | undefined,
      );
      await this.updatePassword(
        req.user?.userId,
        req.user?.orgId,
        newPassword,
        req.ip || ' ',
        // Told as soon as the password is saved: what runs after the save can still fail the request.
        () =>
          notifyEachMembership(
            String(req.user?.email ?? ''),
            AUTH_PASSWORD_CHANGED,
            {
              orgId: String(sessionBefore?.orgId),
              userId: String(sessionBefore?.userId),
            },
          ),
        // Looked at again once the new password is hashed (the slow part), so a sign-out that lands meanwhile still stops the save.
        () =>
          this.refuseIfSessionEnded(
            sessionBefore?.userId as string | undefined,
            sessionBefore?.orgId as string | undefined,
            sessionBefore?.sst as number | undefined,
          ),
      );
      // The password is changed now, whatever happens to the new token below.
      audit('auth.password.change', { outcome: 'success' });
      const userFindResult = await this.iamService.getUserById(
        req.user?.userId,
        iamUserLookupJwtGenerator(
          req.user?.userId,
          req.user?.orgId,
          this.config.scopedJwtSecret,
        ),
      );

      if (userFindResult.statusCode !== 200) {
        throw new NotFoundError(SESSION_NO_LONGER_VALID);
      }

      const user = userFindResult.data;
      const session = req.user as Record<string, unknown> | undefined;
      await this.refuseIfSessionEndedBesidesOwnPasswordChange(
        session?.userId as string | undefined,
        session?.orgId as string | undefined,
        session?.sst as number | undefined,
      );
      const accessToken = await generateAuthToken(user, this.config.jwtSecret);
      // The new token's session starts after the account reads in generateAuthToken. A session ending recorded
      // between the check above and that start is earlier than the new token's start, so check once more. The new
      // password stays saved either way; a refused caller signs in again.
      await this.refuseIfSessionEndedBesidesOwnPasswordChange(
        session?.userId as string | undefined,
        session?.orgId as string | undefined,
        session?.sst as number | undefined,
      );

      res.status(200).send({
        data: 'password reset',
        accessToken,
      });
      return;
    } catch (error) {
      auditAuthRefusal('auth.password.change', error);
      next(error);
    }
  }

  getDomainFromEmail(email: string) {
    if (typeof email !== 'string' || email.trim() === '') {
      return null;
    }

    // Use a regular expression to match the domain part of the email
    const match = email.match(/@([^@]+)$/);

    // If a match is found, return the captured group (domain)
    // Otherwise, return null
    return match ? match[1]?.toLowerCase() : null;
  }

  async generateAndSendLoginOtp(
    userId: string,
    orgId: string,
    userFullName: string,
    email: string,
    ipAddress: string,
  ) {
    const userCredentialData = await getCredentialRepository().find(
      userId,
      orgId,
    );
    // The account's own org, never another; one that is not live is named only through the lifecycle hook.
    const org =
      (await getOrgRepository().getLive(orgId)) ??
      (await orgLifecycle().orgLifecycleHook?.notLiveOrgOf(orgId)) ??
      null;

    if (
      userCredentialData &&
      (await this.ensureBlockStatus(userCredentialData))
    ) {
      // Same hashing work as an unknown email, whose request always hashes once.
      await this.generateHashedOTP();
      const blockedUntil = this.getBlockedUntilIso(userCredentialData);
      throw authRefusal(
        new ForbiddenError(
          blockedUntil
            ? `OTP not sent. You have entered incorrect OTP/Password too many times. Your account has been disabled. [blockedUntil:${blockedUntil}]`
            : 'OTP not sent. You have entered incorrect OTP/Password too many times. Your account has been disabled.',
        ),
        'locked',
      );
    }

    const otpValidity = Date.now() + 10 * 60 * 1000;
    const { otp, hashedOTP } = await this.generateHashedOTP();

    await getCredentialRepository().saveOtp(userId, orgId, {
      hashedOTP,
      otpValidity,
      ipAddress,
    });
    // Not awaited: waiting for the mail service would make a real account's
    // answer slower than an unknown email's. The code is already stored, so it
    // works whenever the email arrives.
    const logSendFailure = (error: unknown): void => {
      this.logger[logLevelFor(error)](
        "The sign-in code email couldn't be sent",
        {
          user_id: userId,
          error,
        },
      );
    };
    this.mailService
      .sendMail({
        emailTemplateType: 'loginWithOTP',
        initiator: {
          jwtAuthToken: mailJwtGenerator(email, this.config.scopedJwtSecret),
          orgId: orgId,
        },
        usersMails: [email],
        subject: 'OTP for Login',
        templateData: {
          name: userFullName,
          orgName: org?.shortName || org?.registeredName,
          otp: otp,
        },
      })
      .then((result) => {
        if (result.statusCode !== 200) {
          this.logger.warn("The sign-in code email couldn't be sent", {
            user_id: userId,
            status: result.statusCode,
          });
        }
      })
      .catch(logSendFailure);
    return { statusCode: 200, data: 'OTP sent' };
  }

  getLoginOtp = async (
    req: AuthSessionRequest,
    res: Response,
  ): Promise<void> => {
    try {
      const { email } = req.body;

      if (!email) {
        throw new BadRequestError('Email is required');
      }

      await this.assertSignInEmailReady();
      await getActivityRepository().record({
        email: email,
        activityType: OTP_GENERATE,
        ipAddress: req.ip,
      });
      const authToken = iamJwtGenerator(email, this.config.scopedJwtSecret);
      const result = await this.iamService.getUserByEmail(email, authToken);
      if (result.statusCode === 404) {
        // Same answer, and the same code hashing, as for a real account.
        await this.generateHashedOTP();
        audit('auth.otp.send', {
          outcome: 'failure',
          reason: 'unknown_user',
          authMethod: AuthMethodType.OTP,
        });
        res.status(200).send(SIGN_IN_CODE_REQUESTED);
        return;
      }
      if (result.statusCode !== 200) {
        throw withCause(
          new InternalServerError(OTP_SEND_FAILED),
          new Error(`The account lookup answered ${result.statusCode}`),
        );
      }
      const user = result.data as {
        _id: string;
        orgId: string;
        fullName: string;
        isDisabled?: boolean;
      };

      // A locked or disabled account or a failed send gets the same answer as an unknown
      // email, so the answer never shows that the account exists.
      const who = {
        actor: idOf(user._id),
        org: idOf(user.orgId),
        authMethod: AuthMethodType.OTP,
      };
      if (user.isDisabled === true) {
        await this.generateHashedOTP();
        audit('auth.otp.send', {
          ...who,
          outcome: 'failure',
          reason: 'account_disabled',
        });
        res.status(200).send(SIGN_IN_CODE_REQUESTED);
        return;
      }
      try {
        await asAccount(user.orgId, user._id, 'address-lookup', () =>
          this.generateAndSendLoginOtp(
            user._id,
            user.orgId,
            user.fullName,
            email,
            req.ip || ' ',
          ),
        );
        audit('auth.otp.send', { ...who, outcome: 'success' });
      } catch (sendError) {
        if (refusalReason(sendError) !== undefined) {
          auditAuthRefusal('auth.otp.send', sendError, who);
        } else {
          this.logger[logLevelFor(sendError)]('No sign-in code was sent', {
            user_id: who.actor,
            error: sendError,
          });
        }
      }
      res.status(200).send(SIGN_IN_CODE_REQUESTED);
    } catch (error) {
      throw error;
    }
  };

  async getAccessTokenFromRefreshToken(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = req.tokenPayload?.orgId;
      const userId = req.tokenPayload?.userId;

      await this.refuseIfSessionEnded(
        userId,
        orgId,
        req.tokenPayload?.sst as number | undefined,
      );

      await getActivityRepository().record({
        orgId,
        userId,
        activityType: REFRESH_TOKEN,
        ipAddress: req.ip,
      });

      const user = await this.activeAccountForRefresh(userId, orgId);

      const userCredential = await getCredentialRepository().touchOnRefresh(
        userId,
        orgId,
        req.ip,
      );

      if (!userCredential) {
        throw authRefusal(
          new NotFoundError(SESSION_NO_LONGER_VALID),
          'no_credentials',
        );
      }

      if (await this.ensureBlockStatus(userCredential)) {
        const blockedUntil = this.getBlockedUntilIso(userCredential);
        const brand = getBrandConfig();
        const disabled = `Your account has been disabled. If it is a mistake, Please reach out to ${brand.accountContactEmail ?? brand.supportEmail} to get it restored.`;
        throw authRefusal(
          new BadRequestError(
            blockedUntil
              ? `${disabled} [blockedUntil:${blockedUntil}]`
              : disabled,
          ),
          'locked',
        );
      }

      // Again, right before minting: a deletion recorded while this refresh ran
      // would otherwise get a token newer than the deletion.
      await this.refuseIfSessionEnded(
        userId,
        orgId,
        req.tokenPayload?.sst as number | undefined,
      );
      const intoCookie =
        sessionCameFromCookie(res) || adoptIntoCookieRequested(res);
      if (!intoCookie && !refreshRotationWanted(req)) {
        // R51-COMPAT (ADR-OPS-07): a body-token client that did not ask for rotation keeps its token, as before D9;
        // a token its family already replaced is still judged a replay.
        await this.keepSession(req);
        const accessToken = await generateAuthToken(
          user,
          this.config.jwtSecret,
          req.tokenPayload?.sst as number | undefined,
        );
        res.status(200).json({ user: user, accessToken: accessToken });
        return;
      }
      // Before the refresh token is replaced: a failure here must leave the
      // caller with a token that still works.
      const accessToken = await generateAuthToken(
        user,
        this.config.jwtSecret,
        req.tokenPayload?.sst as number | undefined,
      );
      const session = await this.rotateSession(req);

      // The replacement goes where the presented token came from: the cookie (or into it, for the
      // localStorage move), else the body, which a bearer client must keep in place of the one it sent.
      if (intoCookie) {
        setSessionCookie(req, res, session);
        res.status(200).json({ user: user, accessToken: accessToken });
        return;
      }
      res
        .status(200)
        .json({ user: user, accessToken: accessToken, refreshToken: session });
      return;
    } catch (error) {
      auditAuthRefusal('auth.session.refresh', error);
      next(error);
    }
  }

  /** Checks the presented refresh token without replacing it; a replayed token ends its family, recorded here. */
  protected async keepSession(req: AuthenticatedServiceRequest): Promise<void> {
    const payload = req.tokenPayload ?? {};
    try {
      await this.sessions.keep(req.verifiedToken ?? '', {
        userId: String(payload.userId),
        orgId: String(payload.orgId),
        sid: payload.sid,
        jti: payload.jti,
        exp: payload.exp,
        sst: payload.sst,
      });
    } catch (error) {
      if (error instanceof SessionReuseDetected && error.endedNow) {
        await this.recordSessionReplay(req, error);
      }
      throw error;
    }
  }

  /** The refresh token that replaces the presented one; a replayed token ends its family, recorded here. */
  protected async rotateSession(
    req: AuthenticatedServiceRequest,
  ): Promise<string> {
    const payload = req.tokenPayload ?? {};
    try {
      const rotated = await this.sessions.rotate(req.verifiedToken ?? '', {
        userId: String(payload.userId),
        orgId: String(payload.orgId),
        sid: payload.sid,
        jti: payload.jti,
        exp: payload.exp,
        sst: payload.sst,
      });
      return rotated.refreshToken;
    } catch (error) {
      if (error instanceof SessionReuseDetected && error.endedNow) {
        await this.recordSessionReplay(req, error);
      }
      throw error;
    }
  }

  /**
   * A replaced refresh token came back: the person's sign-in on that device has been ended. Logged and recorded as
   * a security event of the account; never with the token.
   */
  protected async recordSessionReplay(
    req: AuthenticatedServiceRequest,
    error: SessionReuseDetected,
  ): Promise<void> {
    const orgId = req.tokenPayload?.orgId as string | undefined;
    const userId = req.tokenPayload?.userId as string | undefined;
    this.logger.warn('auth.session_replay_detected', {
      orgId,
      userId,
      familyId: error.familyId,
      ip: req.ip,
    });
    try {
      await this.sessionReplayAudit({
        orgId: String(orgId),
        userId: String(userId),
        familyId: error.familyId,
      });
    } catch (auditError) {
      this.logger.error('Recording a replayed session failed', {
        orgId,
        userId,
        error:
          auditError instanceof Error ? auditError.message : String(auditError),
      });
    }
  }

  /**
   * Refuses a refresh token issued before a sign-out, password change, role
   * change, lock or deletion (the same rule as the access-token middleware).
   */
  protected async refuseIfSessionEnded(
    userId: string | undefined,
    orgId: string | undefined,
    sessionStart: number | undefined,
  ): Promise<void> {
    if (!userId || !orgId) {
      return;
    }
    // A token that does not say when its session began is from before it did: it fails closed.
    if (!hasSessionStart(sessionStart)) {
      throw authRefusal(
        new UnauthorizedError('Session expired, please login again'),
        'session_ended',
      );
    }
    // A failed read propagates (the route answers with a server error and mints
    // nothing): treating it as no sign-out would hand a new access token to a
    // refresh token issued before the sign-out.
    const activity: { activityType?: string; createdAt?: Date } | null =
      await getActivityRepository().latestSessionEnding(userId, orgId);
    if (activity && activityEndsSession(activity, sessionStart)) {
      const deleted = activity.activityType === ACCOUNT_DELETED;
      throw authRefusal(
        new UnauthorizedError(
          deleted
            ? ACCOUNT_NO_LONGER_ACTIVE
            : 'Session expired, please login again',
        ),
        deleted ? 'account_inactive' : 'session_ended',
      );
    }
  }

  /**
   * Called after a password change, before and again after the answer's new session token is minted. The change ended the caller's session
   * (it is a session-ending event), and the new token starts a new one, which is right only when nothing else ended the
   * old one meanwhile: a sign-out, lock, role change or removal that landed during the change, or another password change.
   * Otherwise the new token would outlive it, so the caller is refused (the password stays changed; they sign in with it).
   */
  protected async refuseIfSessionEndedBesidesOwnPasswordChange(
    userId: string | undefined,
    orgId: string | undefined,
    sessionStart: number | undefined,
  ): Promise<void> {
    if (
      userId === undefined ||
      userId === '' ||
      orgId === undefined ||
      orgId === ''
    ) {
      return;
    }
    if (!hasSessionStart(sessionStart)) {
      throw authRefusal(
        new UnauthorizedError('Session expired, please login again'),
        'session_ended',
      );
    }
    const ending = (
      await getActivityRepository().listSessionEndingSince(
        [userId],
        new Date(sessionStart),
      )
    ).filter((a) => String(a.orgId) === orgId && String(a.userId) === userId);
    const own = ending.filter((a) => a.activityType === PASSWORD_CHANGED);
    if (ending.length !== own.length || own.length > 1) {
      throw authRefusal(
        new UnauthorizedError('Session expired, please login again'),
        'session_ended',
      );
    }
  }

  /**
   * The account a refresh token belongs to, refused when it has been deleted
   * or disabled. The IAM lookup answers a deleted account with statusCode 404.
   */
  protected async activeAccountForRefresh(
    userId: string,
    orgId: string,
  ): Promise<Record<string, unknown>> {
    let result: { statusCode: number; data?: unknown };
    try {
      result = await this.iamService.getUserById(
        userId,
        iamUserLookupJwtGenerator(userId, orgId, this.config.scopedJwtSecret),
      );
    } catch (error) {
      if (error instanceof BaseError) {
        throw error;
      }
      throw withCause(
        markClientSafe(
          new InternalServerError(serverFailureMessage('refresh your session')),
        ),
        error,
      );
    }

    const user = result.data;
    if (
      result.statusCode !== 200 ||
      !isAccountRecord(user) ||
      user.isDisabled === true
    ) {
      throw authRefusal(
        new UnauthorizedError(ACCOUNT_NO_LONGER_ACTIVE),
        'account_inactive',
      );
    }
    return user;
  }

  async logoutSession(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = req.user?.orgId;
      const userId = req.user?.userId;

      await getActivityRepository().record({
        orgId,
        userId,
        activityType: LOGOUT,
        ipAddress: req.ip,
      });
      if (orgId && userId)
        await this.sessions.endSignedOut(
          orgId,
          userId,
          signedOutSessionTokens(res),
        );
      // The session has ended; its tabs elsewhere would otherwise keep their live socket.
      // Loaded here: a static import closes a require cycle through config.ts.
      const { NotificationContainer } =
        await import('../../notification/container/notification.container');
      if (userId) {
        NotificationContainer.getNotificationService()?.emitForceLogout(
          String(userId),
          'signed_out',
        );
      }
      audit('auth.sign_out', { outcome: 'success' });

      res.status(200).end();
      return;
    } catch (error) {
      next(error);
    }
  }

  /** Locks the account when this wrong password was the last attempt it had, and tells its owner. */
  protected async lockAfterLastAttempt(
    attempt: CredentialDto,
    who: { userId: string; orgId: string; email: string },
    ip: string,
  ): Promise<void> {
    if (attempt.wrongCredentialCount < MAX_WRONG_CREDENTIAL_ATTEMPTS) return;
    const { userId, orgId, email } = who;
    attempt.isBlocked = true;
    attempt.blockExpiresAt = new Date(Date.now() + BLOCK_COOLDOWN_DURATION_MS);
    await getCredentialRepository().setBlocked(
      userId,
      orgId,
      attempt.blockExpiresAt,
    );
    await getActivityRepository().record({
      userId,
      orgId,
      email,
      activityType: ACCOUNT_BLOCKED,
      ipAddress: ip,
      loginMode: 'PASSWORD',
    });
    audit('auth.account.lock', {
      actor: userId,
      org: orgId,
      outcome: 'success',
      reason: 'too_many_attempts',
      authMethod: AuthMethodType.PASSWORD,
    });
    this.notifyAccountLocked(email, userId, orgId);
  }

  async authenticateWithPassword(
    user: Record<string, any>,
    password: unknown,
    ip: string,
  ) {
    const userId = user._id as string;
    const orgId = user.orgId as string;
    const email = user.email;

    const userCredentials = await getCredentialRepository().find(userId, orgId);

    // No password set, no password sent and a locked account are all answered
    // like a wrong password, since an unknown email can only ever get that
    // answer. The owner learns about a lock from the email sent when it was
    // applied.
    const locked =
      !!userCredentials && (await this.ensureBlockStatus(userCredentials));
    if (
      !userCredentials?.hashedPassword ||
      typeof password !== 'string' ||
      locked
    ) {
      await compareWithDecoyHash(password);
      throw authRefusal(
        new BadRequestError(WRONG_EMAIL_OR_PASSWORD),
        locked ? 'locked' : 'no_password',
      );
    }

    // Counted before the compare, for the same reason as a sign-in code.
    const attempt = await this.reserveCredentialAttempt(userId, orgId);
    if (!attempt?.hashedPassword) {
      await compareWithDecoyHash(password);
      throw authRefusal(new BadRequestError(WRONG_EMAIL_OR_PASSWORD), 'locked');
    }

    const isPasswordCorrect = await this.verifyPassword(
      password,
      attempt.hashedPassword,
    );

    if (!isPasswordCorrect) {
      // The account is known here: with its ids the row goes with the person's or the organisation's erasure.
      await getActivityRepository().record({
        userId: userId,
        orgId: orgId,
        email: email,
        activityType: WRONG_PASSWORD,
        ipAddress: ip,
        loginMode: 'PASSWORD',
      });
      await this.lockAfterLastAttempt(
        attempt,
        { userId, orgId, email: String(email) },
        ip,
      );
      throw authRefusal(
        new BadRequestError(WRONG_EMAIL_OR_PASSWORD),
        'bad_password',
      );
    }
    await this.giveBackCredentialAttempt(
      userId,
      orgId,
      attempt.wrongCredentialCount,
    );

    await getActivityRepository().record({
      orgId: orgId,
      userId,
      activityType: LOGIN,
      ipAddress: ip,
    });

    return {
      statusCode: 200,
    };
  }

  async authenticateWithOtp(
    user: Record<string, any>,
    otp: string,
    ip: string,
  ) {
    const result = await this.verifyOTP(
      user._id,
      user.orgId,
      otp,
      user.email,
      ip,
    );
    // verifyOTP answers 200 or throws a tagged refusal; this guards the contract.
    if (result.statusCode !== 200) {
      throw new BadRequestError(
        "We couldn't verify that code. Request a new code and try again.",
      );
    }

    const userId = user._id;
    const orgId = user.orgId;

    await getActivityRepository().record({
      orgId: orgId,
      userId,
      activityType: LOGIN,
      ipAddress: ip,
    });
  }

  async authenticateWithGoogle(
    user: Record<string, any>,
    credential: string,
    ip: string,
  ) {
    const configManagerResponse =
      await this.configurationManagerService.getConfig(
        this.config.cmBackend,
        GOOGLE_AUTH_CONFIG_PATH,
        user,
        this.config.scopedJwtSecret,
      );
    const { clientId } = configManagerResponse.data;

    const ticket = await verifyGoogleIdToken(clientId, credential);

    const payload = ticket.getPayload();
    if (!payload) {
      throw authRefusal(
        new WrongCredentialError(GOOGLE_SIGN_IN_FAILED),
        'sso_token_invalid',
      );
    }

    const email = payload?.email;
    if (email?.toLowerCase() !== user.email?.toLowerCase()) {
      throw authRefusal(
        new BadRequestError(EMAIL_MISMATCH),
        'sso_email_mismatch',
      );
    }
    await getActivityRepository().record({
      email: email,
      activityType: LOGIN,
      ipAddress: ip,
      loginMode: 'GOOGLE OAUTH',
    });
  }

  async authenticateWithMicrosoft(
    user: Record<string, any>,
    credentials: Record<string, string>,
    ip: string,
  ) {
    const configManagerResponse =
      await this.configurationManagerService.getConfig(
        this.config.cmBackend,
        MICROSOFT_AUTH_CONFIG_PATH,
        user,
        this.config.scopedJwtSecret,
      );
    const { clientId, tenantId } =
      configManagerResponse.data as MicrosoftSignInConfig;
    const decodedToken = await validateAzureAdUser(credentials, {
      clientId,
      tenantId,
    });
    const identity = microsoftAccountIdentity(decodedToken, tenantId);
    await this.correctEmailFromToken(
      decodedToken,
      user,
      'Microsoft auth',
      identity.emailClaimTrusted,
    );
    if (identity.email !== String(user.email ?? '').toLowerCase()) {
      throw authRefusal(
        new WrongCredentialError(
          "This Microsoft account doesn't match the account you're signing in to. Sign in with the Microsoft account linked to your PipesHub email.",
        ),
        'sso_email_mismatch',
      );
    }

    await getActivityRepository().record({
      email: user.email,
      activityType: LOGIN,
      ipAddress: ip,
      loginMode: 'MICROSOFT OAUTH',
    });
  }

  /** The last steps of a sign-in, once the account is known. */
  protected async completeSignIn(
    req: AuthSessionRequest,
    res: Response,
    user: Parameters<UserAccountController['authenticateWithPassword']>[0],
    method: AuthMethodType,
    credentials: AuthSessionRequest['body']['credentials'],
    sessionInfo: NonNullable<AuthSessionRequest['sessionInfo']>,
  ): Promise<void> {
    // eslint-disable-next-line @typescript-eslint/switch-exhaustiveness-check -- the other methods are refused by the default case
    switch (method) {
      case AuthMethodType.PASSWORD:
        await this.authenticateWithPassword(
          user,
          credentials.password,
          req.ip!,
        );
        break;
      case AuthMethodType.OTP:
        await this.authenticateWithOtp(user, credentials.otp, req.ip!);
        break;
      case AuthMethodType.GOOGLE:
        await this.authenticateWithGoogle(
          user,
          googleIdTokenOf(credentials),
          req.ip!,
        );
        break;
      case AuthMethodType.MICROSOFT:
        await this.authenticateWithMicrosoft(user, credentials, req.ip!);
        break;
      default:
        throw authRefusal(
          new BadRequestError('Unsupported authentication method'),
          'method_not_allowed',
        );
    }

    const who = {
      actor: idOf(user._id),
      org: idOf(user.orgId),
      authMethod: method,
    };

    // 4. MULTI-STEP HANDLING
    if (sessionInfo.currentStep < sessionInfo.authConfig.length - 1) {
      sessionInfo.userId = String(user._id);
      sessionInfo.currentStep++;
      await this.sessionService.updateSession(sessionInfo);
      // The step is passed once it is saved, even if the lookups below fail.
      audit('auth.sign_in', { ...who, outcome: 'partial' });

      const allowedMethods =
        sessionInfo.authConfig[sessionInfo.currentStep]?.allowedMethods.map(
          (m: any) => m.type,
        ) || [];
      const authProviders: Record<string, any> = {};

      if (allowedMethods.includes(AuthMethodType.GOOGLE)) {
        const cfg = await this.configurationManagerService.getConfig(
          this.config.cmBackend,
          GOOGLE_AUTH_CONFIG_PATH,
          user,
          this.config.scopedJwtSecret,
        );
        authProviders.google = cfg.data;
      }
      if (allowedMethods.includes(AuthMethodType.MICROSOFT)) {
        const cfg = await this.configurationManagerService.getConfig(
          this.config.cmBackend,
          MICROSOFT_AUTH_CONFIG_PATH,
          user,
          this.config.scopedJwtSecret,
        );
        authProviders.microsoft = cfg.data;
      }

      res.json({
        status: 'success',
        nextStep: sessionInfo.currentStep,
        allowedMethods,
        authProviders,
      });
    } else {
      // 5. FINAL SUCCESS
      await this.sessionService.completeAuthentication(sessionInfo, {
        userId: String(user._id),
        orgId: String(user.orgId),
      });
      // Every credential is proven; only now may the lifecycle hook say why the account cannot sign in.
      const refusal =
        (await orgLifecycle().orgLifecycleHook?.signInRefusal(
          String(user._id),
          {
            frontendUrl: this.config.frontendUrl,
            scopedJwtSecret: this.config.scopedJwtSecret,
          },
        )) ?? null;
      if (refusal !== null) {
        res.status(refusal.status).json(refusal.body);
        return;
      }
      // One start for both tokens.
      const sessionStart = sessionInfo.sst as number;
      const accessToken = await generateAuthToken(
        user,
        this.config.jwtSecret,
        sessionStart,
      ).catch((error: unknown) => {
        // Tagged here: the same refusals mean something else on refresh or password change.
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
      emitPlatformEvent('user.signed_in', {
        orgId: user.orgId?.toString(),
        userId: user._id?.toString(),
        email: user.email,
        firstSignIn: isFirstLogin,
        authMethod: method,
      });

      if (isFirstLogin) {
        await this.iamService.updateUser(
          user._id,
          { hasLoggedIn: true, email: user.email },
          accessToken,
        );
        emitPlatformEvent('user.account_setup.completed', {
          orgId: user.orgId?.toString(),
          userId: user._id?.toString(),
        });
      }

      const { refreshToken } = await this.sessions.start(
        String(user._id),
        String(user.orgId),
        sessionStart,
      );
      setContextIdentity({ orgId: who.org, userId: who.actor });
      audit('auth.sign_in', { ...who, outcome: 'success' });
      if (wantsCookieDelivery(req)) {
        setSessionCookie(req, res, refreshToken);
        res.status(200).json({
          message: 'Fully authenticated',
          accessToken,
          session: SESSION_DELIVERY_COOKIE,
        });
        return;
      }
      res.status(200).json({
        message: 'Fully authenticated',
        accessToken,
        refreshToken,
      });
    }
  }

  async authenticate(
    req: AuthSessionRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    const attempted = signInMethod(
      (req.body as { method?: unknown } | undefined)?.method,
    );
    // Read by the catch: a refusal is audited for the account it was for, when known.
    let user: Record<string, any> | undefined;
    try {
      const {
        method,
        credentials,
        'cf-turnstile-response': turnstileToken,
      } = req.body;
      const { sessionInfo } = req;
      let userFindResult;
      let userDetails:
        { firstName?: string; lastName?: string; fullName: string } | undefined;

      if (!method) throw new BadRequestError('method is required');
      if (!sessionInfo) throw new NotFoundError(SIGN_IN_SESSION_EXPIRED);

      if (sessionInfo && !sessionInfo.email) {
        sessionInfo.email = req.body.email || '';
      }

      // A sign-in started before the upgrade may still list a removed method.
      sessionInfo.authConfig = withoutRemovedSignInMethods(
        sessionInfo.authConfig,
      ).steps;
      try {
        assertMethodAllowedAtStep(
          sessionInfo.authConfig as IOrgAuthConfigLike['authSteps'] | undefined,
          Number(sessionInfo.currentStep),
          String(method),
        );
      } catch (error) {
        throw error instanceof Error
          ? authRefusal(error, 'method_not_allowed')
          : error;
      }

      // The session begins before the first credential is checked and before the account is read, and the later steps carry
      // that start: a sign-in that a role change, password change or sign-out overtakes is asked to start again.
      if (!hasSessionStart(sessionInfo.sst)) {
        // Its first step was before the upgrade that added the start, so nothing says when that was.
        if (Number(sessionInfo.currentStep) > 0) {
          throw authRefusal(
            new UnauthorizedError(SESSION_EXPIRED_MESSAGE),
            'session_ended',
          );
        }
        sessionInfo.sst = await signInStart();
      }

      // 1. Password Guard (Turnstile)
      if (method === AuthMethodType.PASSWORD) {
        const turnstileSecretKey = process.env.TURNSTILE_SECRET_KEY;
        if (turnstileSecretKey) {
          const isValid = await verifyTurnstileToken(
            turnstileToken,
            turnstileSecretKey,
            req.ip,
            this.logger,
          );
          if (!isValid)
            throw authRefusal(
              new WrongCredentialError(
                'Invalid CAPTCHA verification. Please try again.',
              ),
              'captcha_failed',
            );
        }
      }

      const orgId = sessionInfo.orgId;
      const jitConfig = sessionInfo?.jitConfig as
        Record<string, boolean> | undefined;

      // Identify if the method is an external provider following the Google Flow
      const isExternalProvider = [
        AuthMethodType.GOOGLE,
        AuthMethodType.MICROSOFT,
      ].includes(method as AuthMethodType);

      // 2. EXTERNAL PROVIDER FLOW (Extract Email -> Check JIT -> Provision/Verify)
      if (isExternalProvider) {
        const newUserMock = { orgId, email: sessionInfo?.email };
        let providerEmail: string | undefined;

        switch (method) {
          case AuthMethodType.GOOGLE: {
            const configManagerResponse =
              await this.configurationManagerService.getConfig(
                this.config.cmBackend,
                GOOGLE_AUTH_CONFIG_PATH,
                newUserMock,
                this.config.scopedJwtSecret,
              );
            const { clientId } = configManagerResponse.data;
            const ticket = await verifyGoogleIdToken(
              clientId,
              googleIdTokenOf(credentials),
            );
            const payload = ticket.getPayload();
            if (!payload?.email)
              throw authRefusal(
                new WrongCredentialError(PROVIDER_SHARED_NO_EMAIL),
                'sso_no_email',
              );
            providerEmail = payload.email;
            userDetails = this.jitProvisioningService.extractGoogleUserDetails(
              payload,
              providerEmail,
            );
            break;
          }

          case AuthMethodType.MICROSOFT: {
            const configManagerResponse =
              await this.configurationManagerService.getConfig(
                this.config.cmBackend,
                MICROSOFT_AUTH_CONFIG_PATH,
                newUserMock,
                this.config.scopedJwtSecret,
              );
            const { clientId, tenantId } =
              configManagerResponse.data as MicrosoftSignInConfig;
            const decodedToken = await validateAzureAdUser(credentials, {
              clientId,
              tenantId,
            });
            const identity = microsoftAccountIdentity(decodedToken, tenantId);
            providerEmail = identity.email;
            if (!providerEmail) {
              throw authRefusal(
                new WrongCredentialError(PROVIDER_SHARED_NO_EMAIL),
                'sso_no_email',
              );
            }
            sessionInfo.email = providerEmail;
            userDetails =
              this.jitProvisioningService.extractMicrosoftUserDetails(
                decodedToken,
                providerEmail,
              );
            break;
          }
        }

        if (providerEmail) {
          sessionInfo.email = providerEmail;
          const authToken = iamJwtGenerator(
            providerEmail,
            this.config.scopedJwtSecret,
          );
          userFindResult = await this.iamService.getUserByEmail(
            providerEmail,
            authToken,
          );
          user =
            userFindResult?.statusCode === 200
              ? userFindResult?.data
              : undefined;
          this.assertSameAccountAsEarlierSteps(sessionInfo, user);

          const methodKey =
            method === AuthMethodType.MICROSOFT ? 'microsoft' : 'google';

          if (!user) {
            if (jitConfig && jitConfig[methodKey] && userDetails) {
              const details = userDetails;
              user = await forOrg(String(orgId), 'jit-provision', () =>
                this.jitProvisioningService.provisionUser(
                  providerEmail,
                  details,
                  orgId,
                  methodKey,
                ),
              );
              await getActivityRepository().record({
                email: providerEmail,
                activityType: LOGIN,
                ipAddress: req.ip,
                loginMode:
                  method === AuthMethodType.MICROSOFT
                    ? 'MICROSOFT OAUTH'
                    : 'GOOGLE OAUTH',
              });
            } else {
              throw authRefusal(
                new BadRequestError(
                  'Account not found. Please contact your administrator.',
                ),
                'no_account',
              );
            }
          }
        }
      }

      // 3. FINAL CREDENTIAL VERIFICATION
      if (!user) {
        const authToken = iamJwtGenerator(
          sessionInfo.email || '',
          this.config.scopedJwtSecret,
        );
        userFindResult = await this.iamService.getUserByEmail(
          sessionInfo.email || '',
          authToken,
        );
        user =
          userFindResult?.statusCode === 200 ? userFindResult.data : undefined;
        if (!user) {
          // An unknown email gets the same refusal, after the same hash
          // comparison, as a real account given a wrong password or code.
          const submitted = (credentials ?? {}) as {
            password?: unknown;
            otp?: unknown;
          };
          if (method === AuthMethodType.OTP) {
            await compareWithDecoyHash(submitted.otp);
            throw authRefusal(
              new WrongCredentialError(WRONG_SIGN_IN_CODE),
              'unknown_user',
            );
          }
          await compareWithDecoyHash(submitted.password);
          throw authRefusal(
            new BadRequestError(WRONG_EMAIL_OR_PASSWORD),
            'unknown_user',
          );
        }
      }
      this.assertSameAccountAsEarlierSteps(sessionInfo, user);

      // The account is known: what follows runs as it (its credentials, activity and token are its own).
      const account = user;
      await asAccount(
        String(account.orgId),
        String(account._id),
        'sign-in',
        () =>
          this.completeSignIn(
            req,
            res,
            account,
            method as AuthMethodType,
            credentials,
            sessionInfo,
          ),
      );
      emitPlatformEvent('auth.attempted', {
        method: attempted,
        outcome: 'success',
      });
    } catch (error) {
      emitPlatformEvent('auth.attempted', {
        method: attempted,
        outcome: refusalOutcome(error),
      });
      const method: unknown = (req.body as { method?: unknown } | undefined)
        ?.method;
      auditAuthRefusal('auth.sign_in', error, {
        actor: idOf(user?._id),
        org: idOf(req.sessionInfo?.orgId),
        authMethod: typeof method === 'string' ? method : undefined,
      });
      next(error);
    }
  }

  userAccountSetup = async (
    req: AuthSessionRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { fullName, password } = req.body;
      const { email } = req.body;
      if (!fullName) {
        throw new BadRequestError('Full Name is required');
      }
      if (!password) {
        throw new BadRequestError('Password is required');
      }
      const userId = req.user?.userId;
      const orgId = req.user?.orgId;

      // Todo: check if password and user full name is already with token

      await this.updatePassword(userId, orgId, password, req.ip || '');

      const { firstName, lastName, designation } = req.body;
      // The update goes through the user API's session check, so it carries a session token like a sign-in's (role and
      // session start), minted after the password change that just ended the earlier sessions.
      const account = await getUserRepository().getLiveById(String(userId));
      if (!account) {
        throw new NotFoundError('User not found');
      }
      const updateUserResult = await this.iamService.updateUser(
        userId,
        {
          email,
          firstName,
          lastName,
          designation,
          fullName,
        },
        await generateAuthToken(account, this.config.jwtSecret),
      );

      if (updateUserResult.statusCode !== 200) {
        throw new InternalServerError(
          "We couldn't save your account details. Please try again.",
        );
      }
      const updatedUser = updateUserResult.data;
      audit('auth.account.setup', {
        outcome: 'success',
        authMethod: AuthMethodType.PASSWORD,
      });

      res.status(200).json(updatedUser);
      return;
    } catch (error) {
      next(error);
    }
  };

  async validateEmailChange(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const userId = req?.tokenPayload?.userId as string;
      const newEmail = req?.tokenPayload?.newEmail;
      const orgId = req?.tokenPayload?.orgId;
      // The link is minted for an account of an org; one naming none cannot be read as any org's.
      if (typeof orgId !== 'string' || orgId === '') {
        throw authRefusal(
          new UnauthorizedError('Invalid token'),
          'token_invalid',
        );
      }

      const email = String(newEmail).toLowerCase().trim();
      // This account excluded: opening the link again repeats the write and
      // the event, which is how a failed event write is retried.
      if (await getUserRepository().emailTakenElsewhere(email, userId)) {
        throw authRefusal(
          new BadRequestError('Email already in use'),
          'email_taken',
        );
      }
      const user = await getUserRepository().changeEmail(userId, email, {
        onlyLive: true,
      });
      if (!user) {
        throw new NotFoundError('User not found');
      }

      await getActivityRepository().record({
        orgId: orgId,
        userId: userId,
        activityType: PASSWORD_CHANGED,
        ipAddress: req.ip || '',
      });

      // A conflict means another login owns the address in the graph, so the
      // event must not write it onto this one. Any other graph failure still
      // publishes, so the event can carry the address, and then fails the
      // request so the link can be opened again.
      let graphFailure: Error | undefined;
      if (userId && orgId) {
        try {
          await this.syncVerifiedEmailToGraph(userId, orgId, email);
        } catch (syncError) {
          if (syncError instanceof ConflictError) {
            throw syncError;
          }
          graphFailure =
            syncError instanceof Error
              ? syncError
              : new Error(String(syncError));
        }
      }

      await this.publishEmailChanged(user);
      if (graphFailure) {
        throw graphFailure;
      }

      audit('auth.email.change', { outcome: 'success', reason: 'link' });
      res.status(200).json({ message: 'Email updated successfully' });
    } catch (err) {
      auditAuthRefusal('auth.email.change', err);
      next(err);
    }
  }

  /**
   * The graph copies a user's email from this event; without it the old
   * address stays there. A failed write throws, so the request fails and the
   * link can be opened again.
   */
  protected async publishEmailChanged(user: UserDto): Promise<void> {
    const event: Event = {
      eventType: EventType.UpdateUserEvent,
      timestamp: Date.now(),
      payload: {
        orgId: user.orgId,
        userId: user._id,
        fullName: user.fullName,
        ...(user.firstName && { firstName: user.firstName }),
        ...(user.lastName && { lastName: user.lastName }),
        ...(user.designation && { designation: user.designation }),
        email: user.email,
      } as UserUpdatedEvent,
    };
    await this.eventService.start();
    await this.eventService.publishEvent(event);
    await this.eventService.stop();
  }

  protected async syncVerifiedEmailToGraph(
    userId: string,
    orgId: string,
    email: string,
  ): Promise<void> {
    const token = entityUserWriteJwtGenerator(
      userId,
      orgId,
      this.config.scopedJwtSecret,
    );
    const response = await executeConnectorCommand(
      `${this.config.connectorBackend}/api/v1/entity/user/email`,
      HttpMethod.PATCH,
      { Authorization: `Bearer ${token}` },
      { email },
    );
    if (response?.statusCode === 404) {
      this.logger.warn('Graph user not found while syncing verified email', {
        userId,
      });
      return;
    }
    const statusCode = response?.statusCode;
    if (!statusCode || statusCode < 200 || statusCode >= 300) {
      throw handleBackendError(response, 'finish changing your email address', {
        credential: 'service',
      });
    }
  }
}
