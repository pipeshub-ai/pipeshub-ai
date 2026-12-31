import { getOrgAuthConfigRepository } from '../../../libs/repositories/org-auth-config';
import { currentOrgContext } from '../../../libs/context/orgContext';
import { getSignInGate } from '../../../libs/edition/sign-in-gate';
import type { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import type { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { configCipher } from '../../../libs/secrets/configCipher';
import { decodeStored } from '../../../libs/secrets/updateConfig';
import {
  everyStepPassable,
  signInStepsNow,
  type SignInSettings,
  judgingFailsClosed,
  readingFailsClosed,
} from '../../auth/utils/signInMethodsThatWork';
import {
  signInNeedsMail,
  SIGN_IN_PASSWORD_NEEDS_MAIL,
} from '../../auth/utils/signInChanges';
import { anAdminHasPassword } from '../../auth/utils/adminPassword';
import { withoutRemovedSignInMethods } from '../../auth/utils/removedSignInMethods';
import { AuthMethodType } from '../../auth/types/auth-method';
import { configPaths } from '../paths/paths';
import { readMicrosoftSettings } from './microsoftSettings';

const PROVIDER_PATHS = {
  google: configPaths.auth.google,
  samlSso: configPaths.auth.sso,
};

/** The check for `PUT /smtpConfig/enabled`, whose validated body says which way it switches. */
export const whenTurningMailOff =
  (check: (req: AuthenticatedUserRequest) => Promise<void>) =>
  async (req: AuthenticatedUserRequest): Promise<void> => {
    if (!(req.body as { enabled: boolean }).enabled) await check(req);
  };

/**
 * Refuses a request that deletes the mail settings or turns mail off when people can sign in now and could not without
 * mail. A workspace that already cannot sign in loses nothing, so it is never refused and stays repairable.
 */
export const assertSignInWithoutMail =
  (keyValueStoreService: KeyValueStoreService) =>
  (_req: AuthenticatedUserRequest): Promise<void> =>
    judgingFailsClosed(async () => {
      const policy = await getOrgAuthConfigRepository().get(
        String(currentOrgContext().orgId),
      );
      if (policy === null) return;
      const unavailable = await getSignInGate().unavailable({ strict: true });
      const { steps, heldSteps } = withoutRemovedSignInMethods(
        policy.authSteps,
        unavailable,
      );
      const uses = (method: string): boolean =>
        steps.some((step) =>
          step.allowedMethods.some((m) => m.type === method),
        );
      const codes = uses(AuthMethodType.OTP);
      const orgId = String(currentOrgContext().orgId);
      // With an administrator who has a password, mail matters only to those who sign in by emailed code. A step that
      // lost a method may come to offer password, so it is looked at below.
      if (
        !codes &&
        heldSteps.length === 0 &&
        (!uses(AuthMethodType.PASSWORD) || (await anAdminHasPassword(orgId)))
      ) {
        return;
      }

      const store = readingFailsClosed(keyValueStoreService);
      const read = async (
        path: string,
      ): Promise<Record<string, unknown> | null> => {
        const stored = await store.get<string>(path);
        return stored === null || stored === ''
          ? null
          : decodeStored<Record<string, unknown>>(path, stored, configCipher());
      };
      // Judged on the steps as sign-in would offer them with those mail settings.
      const withMail = async (
        mail: () => Promise<Record<string, unknown> | null>,
      ): Promise<boolean> => {
        const settings: SignInSettings = {
          mail,
          provider: async (method) =>
            (method === 'microsoft'
              ? (await readMicrosoftSettings(read)).config
              : await read(PROVIDER_PATHS[method])) ?? {},
          adminHasPassword: () => anAdminHasPassword(orgId),
        };
        return everyStepPassable(
          await signInStepsNow(policy.authSteps, unavailable, settings),
          settings,
        );
      };
      if (
        (await withMail(() => read(configPaths.smtp))) &&
        !(await withMail(() => Promise.resolve(null)))
      ) {
        throw signInNeedsMail(codes ? undefined : SIGN_IN_PASSWORD_NEEDS_MAIL);
      }
    });
