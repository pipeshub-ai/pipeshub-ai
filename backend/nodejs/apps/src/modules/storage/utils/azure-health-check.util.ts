import { randomUUID } from 'crypto';
import {
  BlobServiceClient,
  StorageSharedKeyCredential,
} from '@azure/storage-blob';
import { Logger } from '../../../libs/services/logger.service';
import { isTemporaryStatus, storageCause } from '../providers/vendor-failure';
import {
  createIdentityBlobServiceClient,
  isAzureCredentialUnavailable,
  isAzureIdentityEndpoint,
  isTemporaryIdentityFailure,
  SignInNotes,
  signInNotes,
} from './azure-identity.util';

const logger = Logger.getInstance({ service: 'AzureBlobHealthCheck' });

const AZURE_CHECK_TIMEOUT_MS = 15_000;

export const AZURE_CHECK_FAILED_MESSAGE =
  'Azure Blob Storage did not accept these settings. Check the account name, account key, endpoint and container, then save again.';
export const AZURE_CHECK_UNAVAILABLE_MESSAGE =
  'Azure Blob Storage could not be reached to check these settings. Nothing was saved; try again.';

export const AZURE_IDENTITY_CHECK_FAILED_MESSAGE =
  "Azure Blob Storage refused this server's identity. Check the account name and container, that the storage account is in the identity's Microsoft Entra tenant, and that the identity has the Storage Blob Data Contributor role on the storage account (role changes can take a few minutes).";
export const AZURE_IDENTITY_UNAVAILABLE_MESSAGE =
  'This server has no Azure identity to sign in with. Set up a managed identity or workload identity for it, or use an account key.';

export const AZURE_SIGN_IN_BLOCKED_MESSAGE =
  'This server cannot reach Microsoft sign-in: a certificate was not trusted, or the proxy asked for a password. Check the proxy and certificate authority (CA) settings.';

export type AzureBlobCheckSettings =
  | {
      authMethod: 'identity';
      accountName: string;
      endpointProtocol: string;
      endpointSuffix: string;
      containerName: string;
    }
  | { azureBlobConnectionString: string; containerName: string }
  | {
      accountName: string;
      accountKey: string;
      endpointProtocol: string;
      endpointSuffix: string;
      containerName: string;
    };

/**
 * `accepted`: Azure answered for these settings. `refused`: it answered no. `noIdentity`: this server could not get a
 * token at all. `signInBlocked`: a certificate or the proxy kept it from Microsoft sign-in. `unavailable`: no answer
 * came.
 */
export type AzureBlobCheckOutcome =
  'accepted' | 'refused' | 'noIdentity' | 'signInBlocked' | 'unavailable';

const vendorStatus = (error: unknown): number | undefined => {
  const status = (error as { statusCode?: unknown } | null)?.statusCode;
  return typeof status === 'number' ? status : undefined;
};

/** No answer at all, or one that only says to try again. */
const isUnanswered = (status: number | undefined): boolean =>
  status === undefined || isTemporaryStatus(status);

const isContainerNotFound = (error: unknown): boolean =>
  vendorStatus(error) === 404 &&
  (error as { details?: { errorCode?: unknown } } | null)?.details
    ?.errorCode === 'ContainerNotFound';

/**
 * A role that only reads answers both the container read and the delegation key, so writing is tried: the same calls
 * an upload and a delete make. A missing container is created first, as the adapter would on the first upload.
 */
async function probeWrite(
  service: BlobServiceClient,
  containerName: string,
  containerMissing: boolean,
): Promise<void> {
  const container = service.getContainerClient(containerName);
  const options = (): { abortSignal: AbortSignal } => ({
    abortSignal: AbortSignal.timeout(AZURE_CHECK_TIMEOUT_MS),
  });
  if (containerMissing) await container.createIfNotExists(options());
  const blob = container.getBlockBlobClient(
    `paid-results-conditional-probe/settings-${randomUUID()}`,
  );
  await blob.uploadData(Buffer.from('ok'), options());
  await blob.deleteIfExists(options());
}

/**
 * Reads the container's properties with the settings about to be saved, so settings that do
 * not work are refused before they replace ones that do. Only Azure's `ContainerNotFound`
 * counts as a missing container, which is fine (the adapter creates it): any other answer
 * that is not a success, a 404 from another path included, is a refusal. No answer at all (a
 * timeout, a connection that failed) is `unavailable`, so the admin is not told to fix
 * settings that may be right. The vendor's text is never returned or logged: only its
 * status and code are.
 *
 * A connection string can name any blob endpoint, so this calls a host the caller chose. The
 * outcome says no more than whether it answered, as the storage service would call the same
 * host on the first upload anyway: keep it that small, so the check never tells the caller
 * more about that host.
 *
 * With the server's identity it also writes and deletes one blob and asks for a delegation key: the role decides what
 * that identity may do, while an account key may do everything.
 */
export function checkAzureBlobAccess(
  settings: AzureBlobCheckSettings,
): Promise<AzureBlobCheckOutcome> {
  // Whether sign-in was blocked is this check's own, not what an earlier request of the process met.
  const notes: SignInNotes = { blocked: false };
  return signInNotes.run(notes, () => checkWith(settings, notes));
}

async function checkWith(
  settings: AzureBlobCheckSettings,
  notes: SignInNotes,
): Promise<AzureBlobCheckOutcome> {
  let service: BlobServiceClient;
  const usesIdentity = 'authMethod' in settings;
  // The token goes to the host the settings name: only Azure's.
  if (usesIdentity && !isAzureIdentityEndpoint(settings)) return 'refused';
  try {
    service = usesIdentity
      ? createIdentityBlobServiceClient(
          `https://${settings.accountName}.blob.${settings.endpointSuffix}`,
        )
      : 'azureBlobConnectionString' in settings
        ? BlobServiceClient.fromConnectionString(
            settings.azureBlobConnectionString,
          )
        : new BlobServiceClient(
            `${settings.endpointProtocol}://${settings.accountName}.blob.${settings.endpointSuffix}`,
            new StorageSharedKeyCredential(
              settings.accountName,
              settings.accountKey,
            ),
          );
  } catch (error) {
    // Settings the SDK cannot even build a client from (a malformed connection string).
    logger.warn('Azure Blob Storage settings check failed', {
      outcome: 'refused',
      ...storageCause(error),
    });
    return 'refused';
  }
  try {
    let containerMissing = false;
    try {
      await service.getContainerClient(settings.containerName).getProperties({
        abortSignal: AbortSignal.timeout(AZURE_CHECK_TIMEOUT_MS),
      });
    } catch (error) {
      if (!isContainerNotFound(error)) throw error;
      containerMissing = true;
    }
    if (usesIdentity) {
      await probeWrite(service, settings.containerName, containerMissing);
      // Download links are signed with a delegation key, which needs its own permission.
      const now = Date.now();
      await service.getUserDelegationKey(
        new Date(now - 60_000),
        new Date(now + 60_000),
        { abortSignal: AbortSignal.timeout(AZURE_CHECK_TIMEOUT_MS) },
      );
    }
    return 'accepted';
  } catch (error) {
    const noToken = usesIdentity && isAzureCredentialUnavailable(error);
    const outcome: AzureBlobCheckOutcome =
      noToken && notes.blocked
        ? 'signInBlocked'
        : noToken && !isTemporaryIdentityFailure(error)
          ? 'noIdentity'
          : isUnanswered(vendorStatus(error))
            ? 'unavailable'
            : 'refused';
    logger.warn('Azure Blob Storage settings check failed', {
      outcome,
      ...storageCause(error),
    });
    return outcome;
  }
}
