import { getOrgAuthConfigRepository } from '../../../libs/repositories/org-auth-config';
import { currentOrgContext } from '../../../libs/context/orgContext';
import { getSignInGate } from '../../../libs/edition/sign-in-gate';
import type { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import type { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { configCipher } from '../../../libs/secrets/configCipher';
import { decodeStored } from '../../../libs/secrets/updateConfig';
import {
  everyStepPassable,
  judgingFailsClosed,
  readingFailsClosed,
} from '../../auth/utils/signInMethodsThatWork';
import { signInNeedsMail } from '../../auth/utils/signInChanges';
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
      const { steps } = withoutRemovedSignInMethods(
        policy.authSteps,
        await getSignInGate().unavailable(),
      );
      const otp: string = AuthMethodType.OTP;
      const usesMail = steps.some((step) =>
        step.allowedMethods.some((m) => m.type === otp),
      );
      if (!usesMail) return;

      const store = readingFailsClosed(keyValueStoreService);
      const read = async (
        path: string,
      ): Promise<Record<string, unknown> | null> => {
        const stored = await store.get<string>(path);
        return stored === null || stored === ''
          ? null
          : decodeStored<Record<string, unknown>>(path, stored, configCipher());
      };
      const withMail = (
        mail: () => Promise<Record<string, unknown> | null>,
      ): Promise<boolean> =>
        everyStepPassable(steps, {
          mail,
          provider: async (method) =>
            (method === 'microsoft'
              ? (await readMicrosoftSettings(read)).config
              : await read(PROVIDER_PATHS[method])) ?? {},
        });
      if (
        (await withMail(() => read(configPaths.smtp))) &&
        !(await withMail(() => Promise.resolve(null)))
      ) {
        throw signInNeedsMail();
      }
    });
