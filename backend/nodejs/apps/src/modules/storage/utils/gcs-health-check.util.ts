import { randomUUID } from 'crypto';
import type { Storage } from '@google-cloud/storage';
import { Logger } from '../../../libs/services/logger.service';
import { isTemporaryStatus, storageCause } from '../providers/vendor-failure';
import {
  gcsClient,
  gcsFailure,
  GCS_APPLICATION_DEFAULT,
  GCS_KEY_INVALID_MESSAGE,
  temporarySigningStatus,
  writeGcsObject,
} from './gcs-client.util';

const logger = Logger.getInstance({ service: 'GcsHealthCheck' });

const GCS_CHECK_TIMEOUT_MS = 15_000;

export const GCS_CHECK_FAILED_MESSAGE =
  'Google Cloud Storage did not accept these settings. Check the bucket name and that the account has the Storage Object Admin role on the bucket, then save again.';
export const GCS_CHECK_NO_IDENTITY_MESSAGE =
  'This server has no Google Cloud identity. Attach a service account to the VM or Kubernetes workload, or choose "Service account key".';
export const GCS_CHECK_CANNOT_SIGN_MESSAGE =
  'The identity cannot sign download links. Grant the service account the Service Account Token Creator role on itself and enable the IAM Service Account Credentials API.';
export const GCS_CHECK_UNAVAILABLE_MESSAGE =
  'Google Cloud Storage could not be reached to check these settings. Nothing was saved; try again.';

export interface GcsCheckSettings {
  bucketName: string;
  authMethod: string;
  serviceAccountKey?: string;
}

export type GcsCheckOutcome =
  'accepted' | 'refused' | 'noIdentity' | 'cannotSign' | 'unavailable';

export const gcsCheckMessage: Record<
  Exclude<GcsCheckOutcome, 'accepted'>,
  string
> = {
  refused: GCS_CHECK_FAILED_MESSAGE,
  noIdentity: GCS_CHECK_NO_IDENTITY_MESSAGE,
  cannotSign: GCS_CHECK_CANNOT_SIGN_MESSAGE,
  unavailable: GCS_CHECK_UNAVAILABLE_MESSAGE,
};

const outcomeOf = (error: unknown, authMethod: string): GcsCheckOutcome => {
  const { name, message, code } = (error ?? {}) as {
    name?: string;
    message?: string;
    code?: unknown;
  };
  // The client could not be built from the saved key: nothing reached Google.
  if (message === GCS_KEY_INVALID_MESSAGE) return 'refused';
  if (name === 'SigningError') {
    return temporarySigningStatus(error) === undefined
      ? 'cannotSign'
      : 'unavailable';
  }
  if (
    authMethod === GCS_APPLICATION_DEFAULT &&
    (/could not load the default credentials|unable to detect a project id/i.test(
      message ?? '',
    ) ||
      // A VM with no service account attached: the metadata server has no account to give a token for.
      (code === 404 && /could not refresh access token/i.test(message ?? '')))
  ) {
    return 'noIdentity';
  }
  if (typeof code === 'number' && isTemporaryStatus(code)) return 'unavailable';
  // An HTTP status, or a refused token request: Google answered and said no.
  if (typeof code === 'number' || /invalid_grant/i.test(message ?? '')) {
    return 'refused';
  }
  return 'unavailable';
};

/**
 * Writes, signs a link to and removes one object with the settings about to be saved, so settings that do not work are
 * refused before they replace ones that do. The vendor's text is never returned or logged: only its status and code.
 */
export async function checkGcsAccess(
  settings: GcsCheckSettings,
  client?: Storage,
): Promise<GcsCheckOutcome> {
  let timer: NodeJS.Timeout | undefined;
  try {
    const file = (client ?? gcsClient(settings))
      .bucket(settings.bucketName)
      .file(`paid-results-conditional-probe/settings-${randomUUID()}`);
    const probe = async (): Promise<void> => {
      await writeGcsObject(file, Buffer.from('ok'), {
        resumable: false,
        contentType: 'text/plain',
      });
      try {
        await file.getSignedUrl({
          version: 'v4',
          action: 'read',
          expires: Date.now() + 60_000,
        });
      } catch (error) {
        // The signing failure is the answer; the object is only tidied away.
        await file.delete({ ignoreNotFound: true }).catch(() => undefined);
        throw error;
      }
      await file.delete({ ignoreNotFound: true });
    };
    const work = probe();
    work.catch(() => undefined);
    await Promise.race([
      work,
      new Promise<never>((_resolve, reject) => {
        timer = setTimeout(
          () => reject(new Error('Google Cloud Storage check timed out')),
          GCS_CHECK_TIMEOUT_MS,
        );
      }),
    ]);
    return 'accepted';
  } catch (error) {
    const outcome = outcomeOf(error, settings.authMethod);
    logger.warn('Google Cloud Storage settings check failed', {
      outcome,
      ...storageCause(gcsFailure(error)),
    });
    return outcome;
  } finally {
    clearTimeout(timer);
  }
}
