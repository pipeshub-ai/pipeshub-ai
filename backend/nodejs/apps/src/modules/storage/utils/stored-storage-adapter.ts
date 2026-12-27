import type { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import type { StorageServiceAdapter } from '../adapter/base-storage.adapter';
import type { StorageController } from '../controllers/storage.controller';

/**
 * The storage adapter of one org, for work outside a request (background tasks). It reads the org's storage settings
 * the way the org's own requests do, so it removes files where that org keeps them.
 */
export async function orgStorageAdapter(
  orgId: string,
): Promise<StorageServiceAdapter> {
  // Loaded on use: the config module pulls in the whole storage module.
  const { StorageContainer } = await import('../../../config');
  return StorageContainer.getInstance()
    .get<StorageController>('StorageController')
    .initializeStorageAdapter({
      user: { orgId },
    } as unknown as AuthenticatedUserRequest);
}
