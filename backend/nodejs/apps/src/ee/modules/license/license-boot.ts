// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import {
  Router,
  type NextFunction,
  type Request,
  type RequestHandler,
  type Response,
} from 'express';
import { z } from 'zod';
import type { Container } from 'inversify';
import {
  detachedInterval,
  spawnDetached,
  systemTick,
} from '../../../libs/context/orgContext';
import { EncryptionService } from '../../../libs/encryptor/encryptor';
import { NotFoundError } from '../../../libs/errors/http.errors';
import {
  noopEditionBoot,
  type EditionBoot,
} from '../../../libs/edition/edition-boot';
import type { SeatGuard } from '../../../libs/edition/seat-guard';
import type { DashboardSharing } from '../../../libs/edition/dashboard-sharing';
import type { SignInGate } from '../../../libs/edition/sign-in-gate';
import { mountSaml } from '../auth/routes/saml.routes';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import type { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { ValidationMiddleware } from '../../../libs/middlewares/validation.middleware';
import { requireScopes } from '../../../libs/middlewares/require-scopes.middleware';
import { getIdentityPort } from '../../../libs/repositories/identity';
import { inInstallOrg } from '../../../libs/repositories/identity/install-org';
import { getUserRepository } from '../../../libs/repositories/user';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { Logger } from '../../../libs/services/logger.service';
import { loadConfigurationManagerConfig } from '../../../modules/configuration_manager/config/config';
import { MailServiceContainer } from '../../../modules/mail/container/mailService.container';
import { EmailTemplateType } from '../../../modules/mail/middlewares/types';
import { MailSenderService } from '../../../modules/mail/services/mail.sender.service';
import type { AppConfig } from '../../../modules/tokens_manager/config/config';
import { userAdminCheck } from '../../../modules/user_management/middlewares/userAdminCheck';
import {
  findOrgAdminUserIds,
  isUserOrgAdmin,
} from '../../../modules/user_management/services/user-admin.service';
import type { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import {
  graceReminderSubject,
  keyEndKeyName,
  keyEndReminderSubject,
  reminderOutcome,
  sendGraceReminder,
  type GraceReminderDeps,
} from './license-grace-reminders';
import {
  licenseNotice,
  startupWarnings,
  upgradeGraceEndsAt,
} from './license-notice';
import {
  addInTurn,
  checkSeats,
  SEAT_REFUSAL_AT_SIGN_IN,
  seatRefusal,
  seatRoom,
  SERVICE_ACCOUNTS_HOLD_SEATS,
  type SeatLimit,
} from './license-seats';
import { LicenseError } from './license-codec';
import { DASHBOARD_SHARING_FEATURE, SSO_FEATURE } from './license-policy';
import {
  billingPortal,
  changeSeats,
  checkIn,
  collectPaidCheckouts,
  developmentKey,
  fetchSubscription,
  forgetCheckout,
  LICENSE_REVOKED,
  plans,
  pollCheckout,
  refreshSubscriptionIfDue,
  refusedWith,
  refuseTrialOnceLicensed,
  registrationToken,
  reportReturned,
  startCheckout,
  startEmailCheck,
  startTrial,
  verifyEmail,
  verifyTrial,
  type StoreUpdate,
} from './license-billing';
import {
  byServerClock,
  CLOCK_KEY,
  featureLicensed,
  licenseClockLead,
  installId,
  installLicense,
  licenseNow,
  updateLicenseKey,
  licenseStatus,
  type InstallResult,
  publishPermissionSync,
  type LicenseStatusView,
  type LicenseStore,
} from './license.service';

/**
 * How often the license is checked again. Expiry and grace end flip the
 * connectors' answer within this time, without a restart; the connectors read
 * it at most every 5 minutes as well.
 */
export const LICENSE_CHECK_INTERVAL_MS = 5 * 60 * 1000;
/** How often a new install looks for the connectors' first report, for its first LICENSE_CHECK_INTERVAL_MS at most. */
export const FIRST_REPORT_RECHECK_MS = 15 * 1000;

/** Values are encrypted like every other `/services` key, so the Python store can read them. */
export function encryptedLicenseStore(
  kv: Pick<KeyValueStoreService, 'get' | 'set' | 'compareAndSet'>,
  encryption: Pick<EncryptionService, 'encrypt' | 'decrypt'>,
): Required<LicenseStore> {
  const decoded = (stored: string | null): unknown =>
    stored === null || stored === ''
      ? null
      : (JSON.parse(encryption.decrypt(stored)) as unknown);
  const encoded = (value: unknown): string =>
    encryption.encrypt(JSON.stringify(value));
  // Compared against the ciphertext read, which the store keeps as written: another writer in between fails the swap.
  // A stored value that cannot be decrypted raises here, so it is never overwritten as if it were absent.
  const update: Required<LicenseStore>['update'] = async (key, next) => {
    for (let attempt = 0; attempt < 5; attempt += 1) {
      const stored = await kv.get<string>(key);
      const value = next(decoded(stored));
      if (value === undefined) return;
      if (await kv.compareAndSet<string>(key, stored, encoded(value))) return;
    }
    throw new Error(`${key} kept changing while it was being updated`);
  };
  return {
    read: async (key) => decoded(await kv.get<string>(key)),
    // The store refuses set() over an encrypted key, so a write is an update to the given value.
    write: (key, value) => update(key, () => value),
    update,
  };
}

let store: LicenseStore | null = null;
const configuredStore = (): LicenseStore => {
  if (!store) {
    const config = loadConfigurationManagerConfig();
    store = encryptedLicenseStore(
      KeyValueStoreService.getInstance(config),
      EncryptionService.getInstance(config.algorithm, config.secretKey),
    );
  }
  return store;
};
/** Replaces the configured store (tests); null opens the configured one again on next use. */
export const setLicenseStore = (replacement: LicenseStore | null): void => {
  store = replacement;
};
/** Opens the configured store on first use, so a store that cannot open fails one check, not start-up. */
export const defaultStore: LicenseStore = {
  read: (key) => configuredStore().read(key),
  write: (key, value) => configuredStore().write(key, value),
  update: (key, next) => updateLicenseKey(configuredStore(), key, next),
};

const logger = Logger.getInstance({ service: 'License' });

/** A grace reminder's once-only claim: the key is created only if absent, encrypted like the store's values. */
export function encryptedClaims(
  kv: Pick<KeyValueStoreService, 'compareAndSet' | 'delete'>,
  encryption: Pick<EncryptionService, 'encrypt'>,
): Pick<GraceReminderDeps, 'claim' | 'release'> {
  return {
    claim: (key, value) =>
      kv.compareAndSet<string>(
        key,
        null,
        encryption.encrypt(JSON.stringify(value)),
      ),
    release: (key) => kv.delete(key),
  };
}

/** How often a stored value is read again when another request changed it first. */
const UPDATE_TRIES = 5;

/**
 * Changes one encrypted value only if it is still exactly what was read.
 * Compared on the stored ciphertext: each encryption uses a new IV, so the
 * same JSON encrypted again would never match.
 */
export function encryptedUpdate(
  kv: Pick<KeyValueStoreService, 'get' | 'compareAndSet'>,
  encryption: Pick<EncryptionService, 'encrypt' | 'decrypt'>,
  tries: number = UPDATE_TRIES,
): StoreUpdate {
  return async (key, change) => {
    for (let attempt = 0; attempt < tries; attempt += 1) {
      const stored = await kv.get<string>(key);
      const current =
        stored === null || stored === ''
          ? null
          : (JSON.parse(encryption.decrypt(stored)) as unknown);
      const next = encryption.encrypt(JSON.stringify(change(current)));
      if (await kv.compareAndSet<string>(key, stored, next)) return true;
    }
    return false;
  };
}

let update: StoreUpdate | null = null;
/** The configured store's compare-and-set update, opened on first use like the store. */
const defaultUpdate: StoreUpdate = (key, change) => {
  if (!update) {
    const config = loadConfigurationManagerConfig();
    update = encryptedUpdate(
      KeyValueStoreService.getInstance(config),
      EncryptionService.getInstance(config.algorithm, config.secretKey),
    );
  }
  return update(key, change);
};

let claims: Pick<GraceReminderDeps, 'claim' | 'release'> | null = null;
const configuredClaims = (): Pick<GraceReminderDeps, 'claim' | 'release'> => {
  if (!claims) {
    const config = loadConfigurationManagerConfig();
    claims = encryptedClaims(
      KeyValueStoreService.getInstance(config),
      EncryptionService.getInstance(config.algorithm, config.secretKey),
    );
  }
  return claims;
};

const mailSender = (): MailSenderService =>
  MailServiceContainer.getInstance().get(MailSenderService);

/** The install's organization and its admins' addresses. */
async function installAdmins(): Promise<{
  orgId: string;
  emails: string[];
} | null> {
  const orgId = await getIdentityPort().oldestOrgId();
  if (orgId === null) return null;
  const emails = await inInstallOrg(
    'licence-grace-reminder',
    async () =>
      (
        await getUserRepository().listLiveByIds(
          orgId,
          await findOrgAdminUserIds(orgId),
        )
      )
        .map((user) => user.email)
        .filter((email) => typeof email === 'string' && email !== ''),
    [] as string[],
  );
  return { orgId, emails };
}

/** The reminders' mail, through the platform's SMTP settings; nothing when they are not set up. */
function graceReminderDeps(licenseStore: LicenseStore): GraceReminderDeps {
  return {
    store: licenseStore,
    claim: (key, value) => configuredClaims().claim(key, value),
    release: (key) => configuredClaims().release(key),
    admins: installAdmins,
    mailConfigured: async () => (await mailSender().getSmtpConfig()) !== null,
    async send({
      orgId,
      to,
      daysLeft,
      endsAt,
      key,
      keyDate,
      keyIncludesSync,
      keyEnd,
    }) {
      const sender = mailSender();
      const smtp = await sender.getSmtpConfig(orgId);
      if (smtp === null) return 'retry';
      const frontendUrl = MailServiceContainer.getInstance()
        .get<AppConfig>('AppConfig')
        .frontendUrl.replace(/\/+$/, '');
      const lead = await licenseClockLead(licenseStore);
      const onDate = (iso: string): string =>
        new Date(Date.parse(iso) - lead).toLocaleDateString('en-US', {
          dateStyle: 'long',
          timeZone: 'UTC',
        });
      const subject = keyEnd
        ? keyEndReminderSubject(keyEnd.keyType, keyEnd.keyEnded, daysLeft)
        : graceReminderSubject(key, keyIncludesSync, daysLeft);
      const result = await sender.send(
        {
          orgId,
          emailTemplateType: EmailTemplateType.LicenseGraceReminder,
          isAutoEmail: true,
          sendEmailTo: to,
          subject,
          templateData: {
            daysLeft,
            oneDay: daysLeft === 1,
            endsOn: onDate(endsAt),
            keyMissing: key === 'missing',
            keyStartsLater: key === 'startsLater',
            keyIncludesSync,
            keyEnded: key === 'ended',
            keyOn: keyDate === null ? '' : onDate(keyDate),
            // The key in force running out, not the upgrade grace.
            keyEnd: keyEnd !== undefined,
            keyEndEnded: keyEnd?.keyEnded ?? false,
            keyName: keyEnd ? keyEndKeyName(keyEnd.keyType) : '',
            keyBought: keyEnd?.keyType === 'pro',
            link: `${frontendUrl}/workspace/license/`,
          },
        },
        smtp,
        undefined,
        { 'Auto-Submitted': 'auto-generated' },
      );
      return reminderOutcome(result.status);
    },
    log: logger,
  };
}

/** Mails the admins the upgrade grace reminder due now, if any; a failure is logged, never thrown. */
async function remindAdmins(licenseStore: LicenseStore): Promise<void> {
  try {
    const sent = await sendGraceReminder(graceReminderDeps(licenseStore));
    if (sent !== null) {
      logger.info('Mailed admins the upgrade grace reminder', { days: sent });
    }
  } catch (error) {
    logger.warn('Could not send the upgrade grace reminder', {
      error: error instanceof Error ? error.message : String(error),
    });
  }
}

/** The people holding seats, counted in the oldest organization: an install has one, and a second cannot be created. */
async function countInstallPeople(): Promise<number> {
  const orgId = await getIdentityPort().oldestOrgId();
  return orgId === null
    ? 0
    : inInstallOrg(
        'licence-seats',
        () => getUserRepository().countLive(orgId, SERVICE_ACCOUNTS_HOLD_SEATS),
        0,
      );
}

/** The seat state of the install, stored as it changes. */
export const installSeats = (
  licenseStore: LicenseStore = defaultStore,
  now: Date = new Date(),
): Promise<SeatLimit | null> =>
  checkSeats(licenseStore, countInstallPeople, now);

/** The licence's seat limit, for the open code's `SeatGuard` seam. */
export const licenceSeatGuard: SeatGuard = {
  async check() {
    const limit = await installSeats();
    return {
      room: seatRoom(limit),
      refusal: {
        admin: limit ? seatRefusal(limit.seats) : '',
        signIn: SEAT_REFUSAL_AT_SIGN_IN,
      },
    };
  },
  oneAtATime: (add) => addInTurn(defaultStore, add),
  // Stores the new seat state after people were added or removed; the periodic check repairs a failure.
  async afterChange() {
    try {
      await installSeats();
    } catch (error) {
      logger.warn('Could not update the seat count after a user change', {
        error: error instanceof Error ? error.message : String(error),
      });
    }
  },
};

/** The sign-in methods a licence key must cover, and the feature that covers each. */
export const LICENSED_SIGN_IN_METHODS: Readonly<Record<string, string>> = {
  samlSso: SSO_FEATURE,
};

/**
 * Holds back each sign-in method the licence in force does not cover: no key,
 * one past its grace, one whose `features` leave it out, or more users than it
 * covers for too long. A store that
 * cannot be read holds them back too; password and email OTP are never held.
 */
export const licenceSignInGate = (
  licenseStore: LicenseStore = defaultStore,
): SignInGate => ({
  async unavailable() {
    const held: string[] = [];
    for (const [method, feature] of Object.entries(LICENSED_SIGN_IN_METHODS)) {
      try {
        if (!(await featureLicensed(licenseStore, feature))) held.push(method);
      } catch (error) {
        logger.warn('Could not read the licence for a sign-in method', {
          method,
          error: error instanceof Error ? error.message : String(error),
        });
        held.push(method);
      }
    }
    return held;
  },
});

/** Dashboards are shared while the licence in force covers it, by the same rules as a sign-in method. */
export const licenceDashboardSharing = (
  licenseStore: LicenseStore = defaultStore,
): DashboardSharing => ({
  async available() {
    try {
      return await featureLicensed(licenseStore, DASHBOARD_SHARING_FEATURE);
    } catch (error) {
      logger.warn('Could not read the licence for sharing dashboards', {
        error: error instanceof Error ? error.message : String(error),
      });
      return false;
    }
  },
});

export type LicenseStatusWithSeats = LicenseStatusView & {
  /** Null when nothing limits seats: no license in force, or `unlimited` seats. */
  seatLimit: SeatLimit | null;
  /** People who need a seat here, so the buy form can say how many; null when they could not be counted and nothing limits seats. */
  people: number | null;
  /** What support needs to move a subscription here; null until this install first talks to the billing service. */
  installId: string | null;
};

/** The licence view with its seats, dated by the server clock. Seats first: too many people for too long stop the paid features. */
const statusWithSeats = async (
  licenseStore: LicenseStore,
): Promise<LicenseStatusWithSeats> => {
  const seatLimit = await installSeats(licenseStore);
  return byServerClock(
    {
      ...(await licenseStatus(licenseStore)),
      seatLimit,
      people: seatLimit?.used ?? (await countInstallPeople().catch(() => null)),
      installId: await installId(licenseStore),
    },
    await licenseClockLead(licenseStore),
  );
};

/** The seat state for the admins' banner; null when it cannot be worked out, so the other notices still show. */
async function noticeSeats(
  licenseStore: LicenseStore,
): Promise<SeatLimit | null> {
  try {
    return await installSeats(licenseStore);
  } catch (error) {
    logger.warn('Could not work out the seat state for the licence notices', {
      error: error instanceof Error ? error.message : String(error),
    });
    return null;
  }
}

// The file is checked against its signature by the install, so it passes through as sent: only its presence and
// shape (a JSON object) are checked here.
const installBodySchema = z.object({
  body: z.object({
    license: z
      .unknown()
      .refine(
        (value) =>
          typeof value === 'object' && value !== null && !Array.isArray(value),
        'license must be the license file (a JSON object)',
      ),
  }),
});

/** Installs a key file and answers with the install result and seats; the key itself is never logged. */
async function installWithSeats(
  licenseStore: LicenseStore,
  license: unknown,
  from: string,
  precondition?: () => Promise<void>,
): Promise<InstallResult> {
  const result = await installLicense(
    licenseStore,
    license,
    new Date(),
    precondition,
  );
  if (result.installed) {
    logger.info('License installed', {
      from,
      // The file just verified and stored; the one in force may be another (a renewal installed ahead).
      licenseId: (
        license as { license?: { licenseId?: unknown } } | null | undefined
      )?.license?.licenseId,
      status: result.status.status,
      permissionSync: result.status.permissionSync,
    });
  }
  return { ...result, status: await statusWithSeats(licenseStore) };
}

/** Only an admin reads or installs the license; an OAuth app the admin authorised for something else is refused. */
export function createLicenseRouter(
  container: Container,
  licenseStore: LicenseStore = defaultStore,
  updateStored: StoreUpdate = defaultUpdate,
): Router {
  const router = Router();
  // Resolved per request, so mounting needs nothing from the container yet.
  const authenticate: RequestHandler = (req, res, next) =>
    void container
      .get<AuthMiddleware>('AuthMiddleware')
      .authenticate(req, res, next);
  const admin = [
    authenticate,
    requireScopes(OAuthScopeNames.ORG_ADMIN),
    userAdminCheck,
  ];
  // No sign-in: anyone who can reach the install may ask whether its upgrade grace runs, and until when.
  // Only the end of the grace (null when licensed, not started or ended); nothing about the licence or the org.
  router.get(
    '/grace',
    async (_req: Request, res: Response, next: NextFunction) => {
      try {
        const now = await licenseNow(licenseStore);
        const graceEndsAt = upgradeGraceEndsAt(
          await licenseStatus(licenseStore, now),
          now,
        );
        res.json(
          byServerClock({ graceEndsAt }, await licenseClockLead(licenseStore)),
        );
      } catch (error) {
        next(error);
      }
    },
  );
  router.get(
    '/',
    ...admin,
    async (_req: Request, res: Response, next: NextFunction) => {
      try {
        res.json(await statusWithSeats(licenseStore));
      } catch (error) {
        next(error);
      }
    },
  );
  // Any signed-in user: what the notices need, without the file, its signature or the licensee.
  router.get(
    '/notice',
    authenticate,
    requireScopes(OAuthScopeNames.ORG_READ),
    async (req: Request, res: Response, next: NextFunction) => {
      try {
        const user = (req as AuthenticatedUserRequest).user as
          { userId?: unknown; orgId?: unknown } | undefined;
        const userId = typeof user?.userId === 'string' ? user.userId : '';
        const orgId = typeof user?.orgId === 'string' ? user.orgId : '';
        if (userId === '' || orgId === '') {
          throw new NotFoundError('Account not found');
        }
        const isAdmin = await isUserOrgAdmin(userId, orgId);
        // Admins only: the seat banner. A member never gets the count.
        const seatLimit = isAdmin ? await noticeSeats(licenseStore) : null;
        const notice = await licenseNotice(licenseStore, {
          userId,
          orgId,
          isAdmin,
        });
        res.json(
          byServerClock(
            { ...notice, seatLimit },
            await licenseClockLead(licenseStore),
          ),
        );
      } catch (error) {
        next(error);
      }
    },
  );
  const install = (
    license: unknown,
    from: string,
    precondition?: () => Promise<void>,
  ): Promise<InstallResult> =>
    installWithSeats(licenseStore, license, from, precondition);
  /** Answers with what `handle` returns for the body; errors go to the error handler. */
  const respond =
    (handle: (body: unknown) => Promise<unknown>): RequestHandler =>
    async (req: Request, res: Response, next: NextFunction) => {
      try {
        res.json(await handle(req.body));
      } catch (error) {
        next(error);
      }
    };
  // Each route is written out with `...admin` so the admin-route inventory sees it.
  // Body: { license: <the license file's JSON> }. Installs it, or replaces the one in force with a newer one.
  router.post(
    '/',
    ...admin,
    ValidationMiddleware.validate(installBodySchema),
    respond(async (body) => {
      try {
        return await install(
          (body as { license?: unknown } | undefined)?.license,
          'paste',
        );
      } catch (error) {
        // A customer who reinstalled needs this install's ID to have the key moved here, so it gets one now. Never a
        // second one: with its registration lost, a new ID would stop every key bound to the ID it has.
        if (error instanceof LicenseError && error.reason === 'WRONG_INSTALL') {
          await installId(licenseStore)
            .then((id) => id ?? registrationToken(licenseStore, updateStored))
            .catch((failed: unknown) => {
              logger.warn('Could not register this installation', {
                error:
                  failed instanceof Error ? failed.message : String(failed),
              });
            });
        }
        throw error;
      }
    }),
  );
  // The billing service, server to server, only when an admin starts a trial, a development key or a purchase.
  router.post(
    '/trial/start',
    ...admin,
    respond((body) => startTrial(licenseStore, updateStored, body)),
  );
  router.post(
    '/trial/verify',
    ...admin,
    // Checked again as the key is written: a key installed while the service answered keeps the trial out.
    respond(async (body) =>
      install(await verifyTrial(licenseStore, body), 'trial', () =>
        refuseTrialOnceLicensed(licenseStore),
      ),
    ),
  );
  router.post(
    '/email/start',
    ...admin,
    respond((body) => startEmailCheck(licenseStore, updateStored, body)),
  );
  router.post(
    '/email/verify',
    ...admin,
    respond((body) => verifyEmail(licenseStore, body)),
  );
  router.post(
    '/development',
    ...admin,
    respond(async (body) =>
      install(
        await developmentKey(licenseStore, updateStored, body),
        'development',
      ),
    ),
  );
  router.get(
    '/plans',
    ...admin,
    respond(() => plans()),
  );
  router.post(
    '/checkout',
    ...admin,
    respond((body) =>
      startCheckout(licenseStore, updateStored, body, countInstallPeople),
    ),
  );
  router.post(
    '/checkout/poll',
    ...admin,
    respond(async (body) => {
      const answer = await pollCheckout(licenseStore, body);
      // `checkout`, not `status`: the install result's `status` is the licence view.
      if (answer.status !== 'paid') {
        return { checkout: answer.status, emailedTo: answer.emailedTo };
      }
      const result = await install(answer.key, 'purchase');
      void checkIn(licenseStore, answer.key);
      // The key is in: a checkout that could not be forgotten is only a stale entry, never a reason to answer an error.
      await forgetCheckout(updateStored, answer.checkoutId).catch(
        (error: unknown) => {
          logger.warn('Could not forget a paid checkout', {
            error: error instanceof Error ? error.message : String(error),
          });
        },
      );
      return { checkout: 'paid', emailedTo: answer.emailedTo, ...result };
    }),
  );
  router.post(
    '/checkout/returned',
    ...admin,
    respond((body) => reportReturned(licenseStore, body)),
  );
  // The purchased key's subscription: status (installing a newer key it brings), seats and the billing portal.
  router.get(
    '/subscription',
    ...admin,
    respond(async () => {
      let fetched;
      try {
        fetched = await fetchSubscription(licenseStore);
      } catch (error) {
        // Revoked: nothing new is installed; the key held runs out on its own.
        if (refusedWith(error, LICENSE_REVOKED))
          return { subscription: null, revoked: true, keyUpdated: false };
        throw error;
      }
      if (!fetched)
        return { subscription: null, revoked: false, keyUpdated: false };
      if (fetched.newer) {
        await install(fetched.key, 'renewal');
        void checkIn(licenseStore, fetched.key);
      }
      return {
        subscription: fetched.view,
        revoked: false,
        keyUpdated: fetched.newer,
      };
    }),
  );
  router.post(
    '/subscription/seats',
    ...admin,
    respond(async (body) => {
      const changed = await changeSeats(licenseStore, body, countInstallPeople);
      if ('paymentUrl' in changed) return changed;
      const result = await install(changed.key, 'seats');
      void checkIn(licenseStore, changed.key);
      return { subscription: changed.view, ...result };
    }),
  );
  router.post(
    '/subscription/portal',
    ...admin,
    respond(() => billingPortal(licenseStore)),
  );
  return router;
}

let timer: NodeJS.Timeout | null = null;
let firstReport: NodeJS.Timeout | null = null;
let lastAllowed: boolean | undefined;
let warnedAtStart = false;
let lastRefusing: boolean | undefined;

/** The daily refresh of a purchased key, in the background of the periodic check: it never holds a request up. */
export async function refreshPurchasedKey(
  licenseStore: LicenseStore,
  now: Date = new Date(),
): Promise<void> {
  const refreshed = await refreshSubscriptionIfDue(
    licenseStore,
    async (key) => {
      await installWithSeats(licenseStore, key, 'renewal');
      void checkIn(licenseStore, key);
    },
    now,
  );
  if (refreshed.outcome === 'failed') {
    logger.warn(
      'Could not refresh the purchased licence key; the key held keeps working',
      {
        error: refreshed.error,
      },
    );
  } else if (refreshed.outcome === 'revoked') {
    logger.warn(
      'The billing service revoked the purchased licence key; it runs out on its own',
    );
  }
}

/** Collects the key of a purchase whose buyer never came back to the licence page. Never throws. */
export async function collectPurchases(
  licenseStore: LicenseStore,
  now: Date = new Date(),
): Promise<void> {
  try {
    const errors = await collectPaidCheckouts(
      licenseStore,
      async (key) => {
        await installWithSeats(licenseStore, key, 'purchase');
        void checkIn(licenseStore, key);
      },
      now,
    );
    for (const error of errors)
      logger.warn('Could not collect a purchased licence key yet', { error });
  } catch (error) {
    logger.warn('Could not read the purchases started here', {
      error: error instanceof Error ? error.message : String(error),
    });
  }
}

async function checkLicense(licenseStore: LicenseStore): Promise<void> {
  void refreshPurchasedKey(licenseStore);
  void collectPurchases(licenseStore);
  try {
    const answer = await publishPermissionSync(licenseStore);
    const lead = await licenseClockLead(licenseStore);
    if (!warnedAtStart) {
      if (lead > 0) {
        logger.warn(
          'The licence was last checked at a later time than the server clock shows, so licences and grace periods end that much sooner. If the clock was wrong then, stop PipesHub, delete the stored value and start it again.',
          { storedValue: CLOCK_KEY, aheadHours: Math.round(lead / 3_600_000) },
        );
      }
      for (const { message, fields } of startupWarnings(
        byServerClock(await licenseStatus(licenseStore), lead),
        new Date(),
      )) {
        logger.warn(message, fields);
      }
      // Only once they are logged: a failed status read retries them at the next check.
      warnedAtStart = true;
    }
    if (answer.allowed !== lastAllowed) {
      if (answer.allowed) {
        logger.info('Permission sync is allowed', {
          ...byServerClock(answer, lead),
        });
      } else {
        logger.warn(
          'No license key in force allows permission sync: connectors stop copying access from their sources',
          { status: answer.status },
        );
      }
    }
    lastAllowed = answer.allowed;
    const seats = await installSeats(licenseStore);
    if (seats?.refusing && !lastRefusing) {
      logger.warn(
        'More users than the licence covers: new users are refused and the licence turns no paid feature on',
        { seats: seats.seats, used: seats.used },
      );
    }
    lastRefusing = seats?.refusing;
  } catch (error) {
    logger.error('License check failed', {
      error: error instanceof Error ? error.message : String(error),
    });
  }
  await remindAdmins(licenseStore);
}

/** Whether the connectors have not said yet if this install needs the upgrade grace: they start after this process. */
async function awaitingFirstReport(
  licenseStore: LicenseStore,
): Promise<boolean> {
  try {
    const { upgradeGrace } = await licenseStatus(licenseStore);
    // No record yet: the first check is still running, or failed.
    return upgradeGrace === null || upgradeGrace.affected === null;
  } catch {
    return true;
  }
}

/**
 * Checks at start-up and then every LICENSE_CHECK_INTERVAL_MS. A new install checks sooner until the connectors have
 * reported, so its first admin is not shown an upgrade grace it does not need, nor access copied without a licence.
 */
export function startLicenseCheck(
  licenseStore: LicenseStore = defaultStore,
): void {
  if (timer) return;
  const run = systemTick(
    (): void => void checkLicense(licenseStore),
    'license-check',
  );
  timer = spawnDetached(() => {
    run();
    return setInterval(run, LICENSE_CHECK_INTERVAL_MS);
  });
  timer.unref();
  let left = LICENSE_CHECK_INTERVAL_MS / FIRST_REPORT_RECHECK_MS;
  const mine = detachedInterval(
    () => {
      left -= 1;
      void awaitingFirstReport(licenseStore).then((waiting) => {
        if (firstReport !== mine) return; // Stopped while it was reading.
        if (waiting) void checkLicense(licenseStore);
        if (!waiting || left <= 0) stopFirstReportCheck();
      });
    },
    FIRST_REPORT_RECHECK_MS,
    { name: 'license-first-report' },
  );
  firstReport = mine;
}

function stopFirstReportCheck(): void {
  if (firstReport) clearInterval(firstReport);
  firstReport = null;
}

export function stopLicenseCheck(): void {
  if (timer) clearInterval(timer);
  timer = null;
  stopFirstReportCheck();
}

/** The open-source build's start-up hooks: the license routes and the periodic check. */
export const licenseEditionBoot: EditionBoot = {
  ...noopEditionBoot,
  seatGuard: licenceSeatGuard,
  signInGate: licenceSignInGate(),
  dashboardSharing: licenceDashboardSharing(),
  mountRoutes: (app, containers) => {
    if (containers.entityManager) {
      app.use('/api/v1/license', createLicenseRouter(containers.entityManager));
    }
    // SAML is mounted whatever the licence; its routes answer "not available" until a key covers SSO.
    if (containers.auth) mountSaml(app, containers.auth);
  },
  startWorkers: () => {
    startLicenseCheck();
  },
  stop: () => {
    stopLicenseCheck();
    return Promise.resolve();
  },
};
