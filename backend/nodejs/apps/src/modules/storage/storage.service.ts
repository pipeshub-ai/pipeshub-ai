import { inject, injectable } from 'inversify';
import {
  S3StorageConfig,
  AzureBlobStorageConfig,
  LocalStorageConfig,
  GcsStorageConfig,
} from './config/storage.config';
import AmazonS3Adapter from './providers/s3.provider';
import LocalStorageAdapter from './providers/local-storage.provider';
import { KeyValueStoreService } from '../../libs/services/keyValueStore.service';
import { storageEtcdPaths } from './constants/constants';
import { storageTypes } from '../configuration_manager/constants/constants';
import { Logger } from '../../libs/services/logger.service';
import { parseKvObject } from '../../libs/utils/kv-object.utils';
import AzureBlobStorageAdapter from './providers/azure.provider';
import GoogleCloudStorageAdapter from './providers/gcs.provider';
import { StorageServiceAdapter } from './adapter/base-storage.adapter';
import { DefaultStorageConfig } from '../tokens_manager/services/cm.service';
const logger = Logger.getInstance({ service: 'StorageService' });
@injectable()
export class StorageService {
  private adapter!: StorageServiceAdapter;
  private isInitialized: boolean = false;

  constructor(
    @inject('KeyValueStoreService')
    private readonly keyValueStoreService: KeyValueStoreService,
    private readonly config:
      | S3StorageConfig
      | AzureBlobStorageConfig
      | GcsStorageConfig
      | LocalStorageConfig,
    private readonly defaultConfig: DefaultStorageConfig,
    // A caller that has already resolved the storage type passes it, so the
    // adapter matches what that caller resolved instead of a second read.
    private readonly storageType?: string,
  ) {}

  public async initialize(): Promise<void> {
    if (!this.isInitialized) {
      let storageType = this.storageType;
      if (!storageType) {
        const storageConfig =
          (await this.keyValueStoreService.get<string>(storageEtcdPaths)) ||
          '{}';
        ({ storageType } = parseKvObject(storageConfig));
      }
      // No saved type means local, the documented default.
      this.adapter = await this.initializeStorageAdapter(
        storageType || storageTypes.LOCAL,
      );
      this.isInitialized = true;
    }
  }

  private async initializeStorageAdapter(storageType: string) {
    switch (storageType) {
      case 's3':
        return new StorageServiceAdapter(
          new AmazonS3Adapter(this.extractS3Credentials()),
        );
      case 'azureBlob':
        return new StorageServiceAdapter(
          new AzureBlobStorageAdapter(this.extractAzureBlobCredentials()),
        );
      case 'gcs':
        return new StorageServiceAdapter(
          new GoogleCloudStorageAdapter(this.extractGcsCredentials()),
        );
      case 'local': {
        const local = new LocalStorageAdapter(
          this.extractLocalStorageCredentials(),
        );
        await local.ensureReady();
        return new StorageServiceAdapter(local);
      }
      default:
        throw new Error(`Unsupported storage type: ${storageType}`);
    }
  }

  private extractLocalStorageCredentials() {
    const configuration = this.config as LocalStorageConfig;
    return {
      mountName: configuration.mountName || 'PipesHub',
      baseUrl: configuration.baseUrl || this.defaultConfig.endpoint,
    };
  }

  private extractS3Credentials() {
    const configuration = this.config as S3StorageConfig;
    return {
      accessKeyId: configuration.accessKeyId,
      secretAccessKey: configuration.secretAccessKey,
      region: configuration.region,
      bucket: configuration.bucketName,
    };
  }

  private extractAzureBlobCredentials() {
    const configuration = this.config as Partial<AzureBlobStorageConfig>;
    return {
      azureBlobConnectionString: configuration.azureBlobConnectionString,
      accountName: configuration.accountName,
      accountKey: configuration.accountKey,
      containerName: configuration.containerName,
      endpointProtocol: configuration.endpointProtocol,
      endpointSuffix: configuration.endpointSuffix,
      authMethod: configuration.authMethod,
    };
  }

  private extractGcsCredentials(): Partial<GcsStorageConfig> {
    const configuration = this.config as Partial<GcsStorageConfig>;
    return {
      bucketName: configuration.bucketName,
      authMethod: configuration.authMethod,
      serviceAccountKey: configuration.serviceAccountKey,
    };
  }

  public getAdapter(): StorageServiceAdapter {
    return this.adapter;
  }

  public isConnected(): boolean {
    return this.isInitialized;
  }

  public async disconnect(): Promise<void> {
    try {
      this.isInitialized = false;
      logger.info('Storage service disconnected successfully');
    } catch (error) {
      logger.error('Error disconnecting storage service', {
        error: error instanceof Error ? error.message : 'Unknown error',
      });
      throw error;
    }
  }
}
