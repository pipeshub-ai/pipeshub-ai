export type StorageProviderType = 'local' | 's3' | 'azureBlob' | 'gcs' | '';

/** An account key, or the managed or workload identity of the server PipesHub runs on. */
export type AzureAuth = 'accountKey' | 'identity';

/** A service account key file, or the application default credentials of the server PipesHub runs on. */
export type GcsAuth = 'serviceAccountKey' | 'applicationDefault';

/** With a stored S3 key pair: keep it, replace it, or switch to the IAM role. */
export type S3CredentialChoice = 'stored' | 'new' | 'iamRole';

export interface StorageFormData {
  providerType: StorageProviderType;
  // Amazon S3
  s3Credentials?: S3CredentialChoice;
  s3AccessKeyId?: string;
  s3SecretAccessKey?: string;
  s3Region?: string;
  s3BucketName?: string;
  // Azure Blob
  azureAuth?: AzureAuth;
  accountName?: string;
  accountKey?: string;
  containerName?: string;
  endpointProtocol?: 'https' | 'http';
  endpointSuffix?: string;
  // Google Cloud Storage
  gcsBucketName?: string;
  gcsAuth?: GcsAuth;
  /** The text of the chosen key file. */
  gcsServiceAccountKey?: string;
  /** A chosen key file still being read, or that could not be read: nothing is saved until it is settled. */
  gcsKeyFile?: 'reading' | 'unreadable' | 'empty';
  // Local
  mountName?: string;
  baseUrl?: string;
}

/** GET /api/v1/configurationManager/storageConfig: a stored secret comes back as the placeholder. */
export interface StorageConfigResponse {
  storageType?: StorageProviderType;
  s3AccessKeyId?: string;
  s3SecretAccessKey?: string;
  s3Region?: string;
  s3BucketName?: string;
  useIamRole?: boolean;
  /** Nobody has chosen the storage yet: `storageType` is only the boot default. */
  confirmPending?: boolean;
  accountName?: string;
  accountKey?: string;
  azureBlobConnectionString?: string;
  azureAuthMethod?: AzureAuth;
  gcsBucketName?: string;
  gcsAuthMethod?: GcsAuth;
  gcsServiceAccountKey?: string;
  containerName?: string;
  endpointProtocol?: 'https' | 'http';
  endpointSuffix?: string;
  mountName?: string;
  baseUrl?: string;
}

/**
 * The storage settings as saved, without any credential. Credentials are write-only: the
 * `has*` flags say one is stored, and the form can keep it without ever holding it.
 */
export interface SavedStorage {
  providerType: Exclude<StorageProviderType, ''>;
  s3Region?: string;
  s3BucketName?: string;
  accountName?: string;
  containerName?: string;
  endpointProtocol?: 'https' | 'http';
  endpointSuffix?: string;
  mountName?: string;
  baseUrl?: string;
  /** An S3 access key pair is stored. Both keys are write-only, the access key ID too. */
  hasS3KeyPair: boolean;
  hasAccountKey: boolean;
  /** Azure Blob signs in with the server's identity: there is no key to store. */
  usesAzureIdentity?: boolean;
  gcsBucketName?: string;
  gcsAuth?: GcsAuth;
  hasGcsKey?: boolean;
  /** Saved as an Azure connection string, which this form cannot edit: it asks for the account fields instead. */
  usesAzureConnectionString: boolean;
  /** Nobody has chosen the storage yet: the stored `local` is the boot default, not a choice. */
  confirmPending?: boolean;
}
