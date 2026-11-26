import { EncryptionService } from '../../../libs/encryptor/encryptor';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { parseKvObject } from '../../../libs/utils/kv-object.utils';
import { loadConfigurationManagerConfig } from '../../configuration_manager/config/config';
import { storageTypes } from '../../configuration_manager/constants/constants';
import { configPaths } from '../../configuration_manager/paths/paths';
import { StorageServiceAdapter } from '../adapter/base-storage.adapter';
import {
  AzureBlobStorageConfig,
  LocalStorageConfig,
  S3StorageConfig,
} from '../config/storage.config';
import { StorageService } from '../storage.service';

type VendorConfig = S3StorageConfig | AzureBlobStorageConfig | LocalStorageConfig;

function decrypt(value: string): Record<string, unknown> {
  const cm = loadConfigurationManagerConfig();
  return JSON.parse(
    EncryptionService.getInstance(cm.algorithm, cm.secretKey).decrypt(value),
  );
}

/** The configured vendor and its settings, decrypted as the configuration manager's internal route does. */
export function vendorConfigFromStored(raw: string): {
  storageType: string;
  config: VendorConfig;
} {
  const parsed = parseKvObject(raw || '{}');
  const storageType = parsed.storageType ?? storageTypes.LOCAL;
  if (storageType === storageTypes.S3) {
    if (!parsed.s3) throw new Error('S3 storage settings are missing');
    return { storageType, config: decrypt(parsed.s3) as unknown as S3StorageConfig };
  }
  if (storageType === storageTypes.AZURE_BLOB) {
    if (!parsed.azureBlob) throw new Error('Azure Blob storage settings are missing');
    return {
      storageType,
      config: decrypt(parsed.azureBlob) as unknown as AzureBlobStorageConfig,
    };
  }
  return {
    storageType,
    config: JSON.parse(parsed.local || '{}') as LocalStorageConfig,
  };
}

/**
 * A storage adapter for work outside a request (background tasks), from the stored storage settings. It is rebuilt
 * only when those settings change.
 */
export function storedStorageAdapter(
  kv: Pick<KeyValueStoreService, 'get'>,
): () => Promise<StorageServiceAdapter> {
  let cached: { raw: string; adapter: StorageServiceAdapter } | undefined;
  return async () => {
    const raw = (await kv.get<string>(configPaths.storageService)) || '{}';
    if (cached?.raw === raw) return cached.adapter;
    const { storageType, config } = vendorConfigFromStored(raw);
    const endpoints = parseKvObject(
      (await kv.get<string>(configPaths.endpoint)) || '{}',
    );
    const service = new StorageService(
      kv as KeyValueStoreService,
      config,
      {
        storageType,
        endpoint:
          endpoints?.storage?.endpoint ??
          `http://localhost:${process.env.PORT ?? 3000}`,
      },
      storageType,
    );
    await service.initialize();
    cached = { raw, adapter: service.getAdapter() };
    return cached.adapter;
  };
}
