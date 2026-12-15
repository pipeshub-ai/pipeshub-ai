// gcs is not supported by the backend — only local, s3, azureBlob
export type StorageProviderType = 'local' | 's3' | 'azureBlob' | '';

export interface StorageFormData {
  providerType: StorageProviderType;
  // Amazon S3
  s3AccessKeyId?: string;
  s3SecretAccessKey?: string;
  s3Region?: string;
  s3BucketName?: string;
  // Azure Blob
  accountName?: string;
  accountKey?: string;
  containerName?: string;
  endpointProtocol?: 'https' | 'http';
  endpointSuffix?: string;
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
  accountName?: string;
  accountKey?: string;
  azureBlobConnectionString?: string;
  containerName?: string;
  endpointProtocol?: 'https' | 'http';
  endpointSuffix?: string;
  mountName?: string;
  baseUrl?: string;
}

/**
 * The storage settings as saved, without any secret. A secret is write-only: the
 * `has*` flags say one is stored, and the form keeps it by leaving its field blank.
 */
export interface SavedStorage {
  providerType: Exclude<StorageProviderType, ''>;
  s3AccessKeyId?: string;
  s3Region?: string;
  s3BucketName?: string;
  accountName?: string;
  containerName?: string;
  endpointProtocol?: 'https' | 'http';
  endpointSuffix?: string;
  mountName?: string;
  baseUrl?: string;
  hasS3SecretAccessKey: boolean;
  hasAccountKey: boolean;
  /** Saved as an Azure connection string, which this form cannot edit: it asks for the account fields instead. */
  usesAzureConnectionString: boolean;
}
