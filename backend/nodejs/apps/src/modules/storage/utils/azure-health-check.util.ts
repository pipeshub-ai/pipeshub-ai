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

export type AzureBlobCheckSettings =
  | { azureBlobConnectionString: string; containerName: string }
  | {
      accountName: string;
      accountKey: string;
      endpointProtocol: string;
      endpointSuffix: string;
      containerName: string;
    };

/**
 * Asks Azure whether the container exists, with the settings about to be saved, so a key
 * that does not work is refused before it replaces one that does. A missing container is
 * fine (the adapter creates it); a refused key or an unknown host is not. The vendor's
 * text is never returned or logged: only its status and code are.
 */
export async function checkAzureBlobAccess(
  settings: AzureBlobCheckSettings,
): Promise<boolean> {
  try {
    const service =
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
    await service
      .getContainerClient(settings.containerName)
      .exists({ abortSignal: AbortSignal.timeout(AZURE_CHECK_TIMEOUT_MS) });
    return true;
  } catch (error) {
    logger.warn('Azure Blob Storage settings check failed', {
      ...storageCause(error),
    });
    return false;
  }
}
