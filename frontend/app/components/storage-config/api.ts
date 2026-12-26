import { apiClient } from '@/lib/api';
import { CONFIG_SECRET_PLACEHOLDER } from '@/lib/constants/config-secret-placeholder';
import { storageConfigBody } from './storage-form';
import type { SavedStorage, StorageConfigResponse, StorageFormData } from './types';

const STORAGE_CONFIG_URL = '/api/v1/configurationManager/storageConfig';

const PROVIDERS: ReadonlyArray<SavedStorage['providerType']> = ['local', 's3', 'azureBlob', 'gcs'];

const hasSecret = (value: string | undefined): boolean =>
  typeof value === 'string' && value.trim() !== '';

/**
 * GET /api/v1/configurationManager/storageConfig, without its credentials: a stored one
 * (the placeholder, or a value from an older server) becomes a `has*` flag and never
 * reaches the form. Null when the server names no storage type.
 */
export async function getStorageConfig(): Promise<SavedStorage | null> {
  const { data } = await apiClient.get<StorageConfigResponse>(STORAGE_CONFIG_URL);

  // Older API responses used accessKeyId/region/bucketName.
  const legacy = (data ?? {}) as StorageConfigResponse & {
    accessKeyId?: string;
    secretAccessKey?: string;
    region?: string;
    bucketName?: string;
  };
  const providerType = legacy.storageType;
  if (!providerType || !PROVIDERS.includes(providerType as SavedStorage['providerType'])) return null;

  return {
    providerType: providerType as SavedStorage['providerType'],
    s3Region: legacy.s3Region ?? legacy.region,
    s3BucketName: legacy.s3BucketName ?? legacy.bucketName,
    accountName: legacy.accountName,
    containerName: legacy.containerName,
    endpointProtocol: legacy.endpointProtocol,
    endpointSuffix: legacy.endpointSuffix,
    usesAzureIdentity: legacy.azureAuthMethod === 'identity',
    gcsBucketName: legacy.gcsBucketName,
    gcsAuth: legacy.gcsAuthMethod,
    hasGcsKey: hasSecret(legacy.gcsServiceAccountKey),
    mountName: legacy.mountName,
    baseUrl: legacy.baseUrl,
    hasS3KeyPair:
      hasSecret(legacy.s3AccessKeyId ?? legacy.accessKeyId) &&
      hasSecret(legacy.s3SecretAccessKey ?? legacy.secretAccessKey),
    hasAccountKey: hasSecret(legacy.accountKey),
    usesAzureConnectionString: legacy.azureBlobConnectionString === CONFIG_SECRET_PLACEHOLDER,
    confirmPending: legacy.confirmPending === true,
  };
}

/**
 * POST /api/v1/configurationManager/storageConfig. Session auth only: the route refuses
 * personal access tokens. `saved` is what the form was loaded from, so a credential the
 * form keeps is sent as the placeholder the API restores.
 */
export async function saveStorageConfig(
  form: StorageFormData,
  saved: SavedStorage | null,
): Promise<{ message?: string }> {
  const { data } = await apiClient.post<{ message?: string }>(
    STORAGE_CONFIG_URL,
    storageConfigBody(form, saved),
  );
  return data ?? {};
}
