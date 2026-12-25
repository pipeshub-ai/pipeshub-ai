import { CONFIG_SECRET_PLACEHOLDER } from '@/lib/constants/config-secret-placeholder';
import { resolveS3Credentials } from './s3-credentials';
import type { GcsAuth, S3CredentialChoice, SavedStorage, StorageFormData, StorageProviderType } from './types';

/** What the API stores when a local save leaves the mount name blank (`createStorageConfig`). */
export const DEFAULT_LOCAL_MOUNT_NAME = 'PipesHub';
/** What the API stores when an Azure save leaves the endpoint suffix blank. */
export const DEFAULT_AZURE_ENDPOINT_SUFFIX = 'core.windows.net';

const trimmed = (value: string | undefined | null): string => value?.trim() ?? '';

/** The form for the saved settings. Credential fields always start blank: a stored credential is never put in the form. */
export function formFromSaved(
  saved: SavedStorage | null,
  fallbackProvider: StorageProviderType = 'local',
): StorageFormData {
  if (!saved) return { providerType: fallbackProvider || 'local' };
  return {
    providerType: saved.providerType,
    s3Credentials: saved.providerType === 's3' && saved.hasS3KeyPair ? 'stored' : undefined,
    s3AccessKeyId: '',
    s3SecretAccessKey: '',
    s3Region: saved.s3Region,
    s3BucketName: saved.s3BucketName,
    azureAuth: saved.usesAzureIdentity ? 'identity' : undefined,
    gcsBucketName: saved.gcsBucketName,
    gcsAuth: saved.gcsAuth,
    gcsServiceAccountKey: '',
    accountName: saved.accountName,
    accountKey: '',
    containerName: saved.containerName,
    endpointProtocol: saved.endpointProtocol,
    endpointSuffix: saved.endpointSuffix,
    mountName: saved.mountName,
    baseUrl: saved.baseUrl,
  };
}

/** Whether the saved settings hold an S3 key pair the form can keep (or replace, or drop for the IAM role). */
export function hasStoredS3KeyPair(saved: SavedStorage | null): boolean {
  return saved?.providerType === 's3' && saved.hasS3KeyPair;
}

/**
 * Whether the stored Azure account key can stand in for a blank key field: only for the
 * account, endpoint and container it was stored with, as the API requires.
 */
export function canKeepStoredAccountKey(form: StorageFormData, saved: SavedStorage | null): boolean {
  const accountName = trimmed(form.accountName);
  return (
    saved?.providerType === 'azureBlob' &&
    saved.hasAccountKey &&
    accountName !== '' &&
    trimmed(saved.accountName) === accountName &&
    trimmed(form.containerName) === trimmed(saved.containerName) &&
    (trimmed(form.endpointSuffix) || DEFAULT_AZURE_ENDPOINT_SUFFIX) ===
      (trimmed(saved.endpointSuffix) || DEFAULT_AZURE_ENDPOINT_SUFFIX) &&
    (form.endpointProtocol ?? 'https') === (saved.endpointProtocol ?? 'https')
  );
}

/** Whether the stored Google Cloud key can stand in for a blank key field: only for its own bucket, as the API requires. */
export function canKeepStoredGcsKey(form: StorageFormData, saved: SavedStorage | null): boolean {
  return (
    saved?.providerType === 'gcs' &&
    saved.hasGcsKey === true &&
    trimmed(form.gcsBucketName) === trimmed(saved.gcsBucketName)
  );
}

/** A key unless the admin chose the server's identity. */
export function gcsAuthChoice(form: StorageFormData): GcsAuth {
  return form.gcsAuth ?? 'serviceAccountKey';
}

/**
 * Whether the stored S3 key pair can be kept: only for the bucket and region it was saved
 * with, as the API requires, so a kept pair is never tried against another bucket.
 */
export function canKeepStoredS3KeyPair(form: StorageFormData, saved: SavedStorage | null): boolean {
  return (
    hasStoredS3KeyPair(saved) &&
    trimmed(form.s3BucketName) === trimmed(saved?.s3BucketName) &&
    trimmed(form.s3Region) === trimmed(saved?.s3Region)
  );
}

/** The credential choice in effect: keeping the stored pair turns into entering a new one once the bucket or region changes. */
export function effectiveS3CredentialChoice(form: StorageFormData, saved: SavedStorage | null): S3CredentialChoice {
  const chosen = form.s3Credentials ?? 'stored';
  return chosen === 'stored' && !canKeepStoredS3KeyPair(form, saved) ? 'new' : chosen;
}

export type S3CredentialMode = 'iamRole' | 'explicit' | 'keepStored' | 'partial';

/**
 * With a stored key pair the admin chooses: keep it (same bucket and region only), enter a
 * new pair (both keys), or use the IAM role of the pod or instance. Without one, both keys
 * blank is the IAM role and both filled is that pair. Anything else is half a pair, which
 * the API refuses.
 */
export function s3CredentialMode(form: StorageFormData, saved: SavedStorage | null): S3CredentialMode {
  const typed = resolveS3Credentials({
    accessKeyId: form.s3AccessKeyId,
    secretAccessKey: form.s3SecretAccessKey,
  }).kind;
  if (!hasStoredS3KeyPair(saved)) return typed;
  switch (effectiveS3CredentialChoice(form, saved)) {
    case 'stored':
      return 'keepStored';
    case 'iamRole':
      return 'iamRole';
    default:
      return typed === 'iamRole' ? 'partial' : typed;
  }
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
        (form.azureAuth === 'identity' ||
          trimmed(form.accountKey) !== '' ||
          canKeepStoredAccountKey(form, saved)) &&
        trimmed(form.containerName) !== ''
      );
    case 'gcs':
      return (
        trimmed(form.gcsBucketName) !== '' &&
        (gcsAuthChoice(form) === 'applicationDefault' ||
          // While a chosen file is unread, a blank key would keep the stored one instead of it.
          (!form.gcsKeyFile &&
            (trimmed(form.gcsServiceAccountKey) !== '' || canKeepStoredGcsKey(form, saved))))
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
      body.s3AccessKeyId = CONFIG_SECRET_PLACEHOLDER;
      body.s3SecretAccessKey = CONFIG_SECRET_PLACEHOLDER;
    } else if (mode !== 'iamRole') {
      // Half a pair is still sent so the API refuses it instead of silently switching to the IAM role.
      body.s3AccessKeyId = trimmed(form.s3AccessKeyId);
      body.s3SecretAccessKey = trimmed(form.s3SecretAccessKey);
    }
    body.s3Region = trimmed(form.s3Region);
    body.s3BucketName = trimmed(form.s3BucketName);
  } else if (form.providerType === 'azureBlob') {
    // The values compared to keep a stored key are the values sent: trimmed.
    body.accountName = trimmed(form.accountName);
    if (form.azureAuth === 'identity') {
      // Nothing typed into the key field is sent: the API refuses a key beside an identity.
      body.azureAuthMethod = 'identity';
    } else {
      body.accountKey =
        trimmed(form.accountKey) === '' && canKeepStoredAccountKey(form, saved)
          ? CONFIG_SECRET_PLACEHOLDER
          : trimmed(form.accountKey);
    }
    body.containerName = trimmed(form.containerName);
    if (form.endpointProtocol) body.endpointProtocol = form.endpointProtocol;
    if (trimmed(form.endpointSuffix)) body.endpointSuffix = trimmed(form.endpointSuffix);
  } else if (form.providerType === 'gcs') {
    body.gcsBucketName = trimmed(form.gcsBucketName);
    body.gcsAuthMethod = gcsAuthChoice(form);
    if (gcsAuthChoice(form) === 'serviceAccountKey') {
      body.gcsServiceAccountKey =
        trimmed(form.gcsServiceAccountKey) === '' && canKeepStoredGcsKey(form, saved)
          ? CONFIG_SECRET_PLACEHOLDER
          : trimmed(form.gcsServiceAccountKey);
    }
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
    case 'gcs':
      return trimmed(form.gcsBucketName) !== trimmed(saved.gcsBucketName);
    case 'local':
      return (
        (trimmed(form.mountName) || DEFAULT_LOCAL_MOUNT_NAME) !==
        (trimmed(saved.mountName) || DEFAULT_LOCAL_MOUNT_NAME)
      );
    default:
      return true;
  }
}
