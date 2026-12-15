import { CONFIG_SECRET_PLACEHOLDER } from '@/lib/constants/config-secret-placeholder';
import { resolveS3Credentials } from './s3-credentials';
import type { SavedStorage, StorageFormData, StorageProviderType } from './types';

/** What the API stores when a local save leaves the mount name blank (`createStorageConfig`). */
export const DEFAULT_LOCAL_MOUNT_NAME = 'PipesHub';
/** What the API stores when an Azure save leaves the endpoint suffix blank. */
export const DEFAULT_AZURE_ENDPOINT_SUFFIX = 'core.windows.net';

const trimmed = (value: string | undefined | null): string => value?.trim() ?? '';

/** The form for the saved settings. Secret fields always start blank: a stored secret is never put in the form. */
export function formFromSaved(
  saved: SavedStorage | null,
  fallbackProvider: StorageProviderType = 'local',
): StorageFormData {
  if (!saved) return { providerType: fallbackProvider || 'local' };
  return {
    providerType: saved.providerType,
    s3AccessKeyId: saved.s3AccessKeyId,
    s3SecretAccessKey: '',
    s3Region: saved.s3Region,
    s3BucketName: saved.s3BucketName,
    accountName: saved.accountName,
    accountKey: '',
    containerName: saved.containerName,
    endpointProtocol: saved.endpointProtocol,
    endpointSuffix: saved.endpointSuffix,
    mountName: saved.mountName,
    baseUrl: saved.baseUrl,
  };
}

/** Whether the stored S3 secret can stand in for a blank secret field: only for the access key ID it was stored with. */
export function canKeepStoredS3Secret(form: StorageFormData, saved: SavedStorage | null): boolean {
  const accessKeyId = trimmed(form.s3AccessKeyId);
  return (
    saved?.providerType === 's3' &&
    saved.hasS3SecretAccessKey &&
    accessKeyId !== '' &&
    trimmed(saved.s3AccessKeyId) === accessKeyId
  );
}

/** Whether the stored Azure account key can stand in for a blank key field: only for the account it was stored with. */
export function canKeepStoredAccountKey(form: StorageFormData, saved: SavedStorage | null): boolean {
  const accountName = trimmed(form.accountName);
  return (
    saved?.providerType === 'azureBlob' &&
    saved.hasAccountKey &&
    accountName !== '' &&
    trimmed(saved.accountName) === accountName
  );
}

export type S3CredentialMode = 'iamRole' | 'explicit' | 'keepStored' | 'partial';

/**
 * Both keys blank uses the IAM role of the pod or instance; both filled uses that key
 * pair; the stored access key ID with a blank secret keeps the stored secret. Anything
 * else is half a pair, which the API refuses.
 */
export function s3CredentialMode(form: StorageFormData, saved: SavedStorage | null): S3CredentialMode {
  if (trimmed(form.s3SecretAccessKey) === '' && canKeepStoredS3Secret(form, saved)) return 'keepStored';
  return resolveS3Credentials({
    accessKeyId: form.s3AccessKeyId,
    secretAccessKey: form.s3SecretAccessKey,
  }).kind;
}

export function isStorageFormValid(form: StorageFormData, saved: SavedStorage | null): boolean {
  switch (form.providerType) {
    case 'local':
      return true;
    case 's3':
      return (
        s3CredentialMode(form, saved) !== 'partial' &&
        trimmed(form.s3Region) !== '' &&
        trimmed(form.s3BucketName) !== ''
      );
    case 'azureBlob':
      return (
        trimmed(form.accountName) !== '' &&
        (trimmed(form.accountKey) !== '' || canKeepStoredAccountKey(form, saved)) &&
        trimmed(form.containerName) !== ''
      );
    default:
      return false;
  }
}

/** The body of POST /storageConfig. A kept secret is sent as the placeholder the API restores. */
export function storageConfigBody(form: StorageFormData, saved: SavedStorage | null): Record<string, unknown> {
  const body: Record<string, unknown> = { storageType: form.providerType };

  if (form.providerType === 's3') {
    const mode = s3CredentialMode(form, saved);
    if (mode === 'keepStored') {
      body.s3AccessKeyId = trimmed(form.s3AccessKeyId);
      body.s3SecretAccessKey = CONFIG_SECRET_PLACEHOLDER;
    } else if (mode !== 'iamRole') {
      // Half a pair is still sent so the API refuses it instead of silently switching to the IAM role.
      body.s3AccessKeyId = trimmed(form.s3AccessKeyId);
      body.s3SecretAccessKey = trimmed(form.s3SecretAccessKey);
    }
    body.s3Region = form.s3Region;
    body.s3BucketName = form.s3BucketName;
  } else if (form.providerType === 'azureBlob') {
    body.accountName = form.accountName;
    body.accountKey =
      trimmed(form.accountKey) === '' && canKeepStoredAccountKey(form, saved)
        ? CONFIG_SECRET_PLACEHOLDER
        : form.accountKey;
    body.containerName = form.containerName;
    if (form.endpointProtocol) body.endpointProtocol = form.endpointProtocol;
    if (form.endpointSuffix) body.endpointSuffix = form.endpointSuffix;
  } else {
    if (form.mountName) body.mountName = form.mountName;
    if (form.baseUrl) body.baseUrl = form.baseUrl;
  }
  return body;
}

/**
 * Whether saving the form would send new files somewhere other than the saved storage
 * (another provider, bucket, region, account, container or mount). Files already stored
 * are not moved, so the page warns first.
 */
export function storageLocationChanged(saved: SavedStorage | null, form: StorageFormData): boolean {
  if (!saved) return false;
  if (form.providerType !== saved.providerType) return true;
  switch (form.providerType) {
    case 's3':
      return (
        trimmed(form.s3BucketName) !== trimmed(saved.s3BucketName) ||
        trimmed(form.s3Region) !== trimmed(saved.s3Region)
      );
    case 'azureBlob':
      return (
        saved.usesAzureConnectionString ||
        trimmed(form.accountName) !== trimmed(saved.accountName) ||
        trimmed(form.containerName) !== trimmed(saved.containerName) ||
        (trimmed(form.endpointSuffix) || DEFAULT_AZURE_ENDPOINT_SUFFIX) !==
          (trimmed(saved.endpointSuffix) || DEFAULT_AZURE_ENDPOINT_SUFFIX)
      );
    case 'local':
      return (
        (trimmed(form.mountName) || DEFAULT_LOCAL_MOUNT_NAME) !==
        (trimmed(saved.mountName) || DEFAULT_LOCAL_MOUNT_NAME)
      );
    default:
      return true;
  }
}
