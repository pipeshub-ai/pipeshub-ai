import {
  BlobServiceClient,
  StorageSharedKeyCredential,
} from '@azure/storage-blob';
import { Logger } from '../../../libs/services/logger.service';
import { storageCause } from '../providers/vendor-failure';

const logger = Logger.getInstance({ service: 'AzureBlobHealthCheck' });

const AZURE_CHECK_TIMEOUT_MS = 15_000;

export const AZURE_CHECK_FAILED_MESSAGE =
  'Azure Blob Storage did not accept these settings. Check the account name, account key, endpoint and container, then save again.';
export const AZURE_CHECK_UNAVAILABLE_MESSAGE =
  'Azure Blob Storage could not be reached to check these settings. Nothing was saved; try again.';

export type AzureBlobCheckSettings =
  | { azureBlobConnectionString: string; containerName: string }
  | {
      accountName: string;
      accountKey: string;
      endpointProtocol: string;
      endpointSuffix: string;
      containerName: string;
    };

/** `accepted`: Azure answered for these settings. `refused`: it answered no. `unavailable`: no answer came. */
export type AzureBlobCheckOutcome = 'accepted' | 'refused' | 'unavailable';

const vendorStatus = (error: unknown): number | undefined => {
  const status = (error as { statusCode?: unknown } | null)?.statusCode;
  return typeof status === 'number' ? status : undefined;
};

const isContainerNotFound = (error: unknown): boolean =>
  vendorStatus(error) === 404 &&
  (error as { details?: { errorCode?: unknown } } | null)?.details
    ?.errorCode === 'ContainerNotFound';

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
 */
export async function checkAzureBlobAccess(
  settings: AzureBlobCheckSettings,
): Promise<AzureBlobCheckOutcome> {
  let service: BlobServiceClient;
  try {
    service =
      'azureBlobConnectionString' in settings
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
    try {
      await service.getContainerClient(settings.containerName).getProperties({
        abortSignal: AbortSignal.timeout(AZURE_CHECK_TIMEOUT_MS),
      });
    } catch (error) {
      if (!isContainerNotFound(error)) throw error;
    }
    return 'accepted';
  } catch (error) {
    const outcome: AzureBlobCheckOutcome =
      vendorStatus(error) === undefined ? 'unavailable' : 'refused';
    logger.warn('Azure Blob Storage settings check failed', {
      outcome,
      ...storageCause(error),
    });
    return outcome;
  }
}
