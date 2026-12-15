import {
  BadRequestError,
  ConflictError,
} from '../../../libs/errors/http.errors';
import { configPaths } from '../paths/paths';
import { storageTypes } from '../constants/constants';
import {
  resolveS3Credentials,
  S3_PARTIAL_CREDENTIALS_MESSAGE,
} from '../../storage/utils/s3-credentials.util';
import { CONFIG_SECRET_PLACEHOLDER } from './maskConfigSecrets';

/**
 * The storage settings under `/services/storage`, decrypted. The S3 and Azure parts are
 * stored encrypted; `local` is a JSON string.
 */
export type StoredStorageSettings =
  | {
      storageType: 's3';
      s3: {
        accessKeyId?: string;
        secretAccessKey?: string;
        region?: string;
        bucketName?: string;
      };
    }
  | {
      storageType: 'azureBlob';
      azureBlob:
        | {
            kind: 'params';
            endpointProtocol?: string;
            accountName?: string;
            accountKey?: string;
            endpointSuffix?: string;
            containerName?: string;
          }
        | {
            kind: 'connectionString';
            connectionString: string;
            containerName?: string;
          };
    }
  | {
      storageType: 'local';
      local: { mountName?: string; baseUrl?: string };
    };

export const STORAGE_SETTINGS_CHANGED =
  'The storage settings changed while this save was being checked. Reload the page and save again.';
export const S3_KEYS_NOT_STORED_MESSAGE =
  'No S3 access key pair is stored. Enter the access key ID and the secret access key.';
export const S3_SECRET_NOT_STORED_MESSAGE =
  'No secret access key is stored for this access key ID. Enter the secret access key.';
export const AZURE_ACCOUNT_KEY_NOT_STORED_MESSAGE =
  'No account key is stored for this account. Enter the account key.';
export const AZURE_CONNECTION_STRING_NOT_STORED_MESSAGE =
  'No connection string is stored. Enter the connection string.';

const parseObject = (text: string): Record<string, unknown> | null => {
  try {
    const value: unknown = JSON.parse(text);
    return value && typeof value === 'object' && !Array.isArray(value)
      ? (value as Record<string, unknown>)
      : null;
  } catch {
    // JSON.parse's message quotes the text, which can be a credential: never pass it on.
    return null;
  }
};

const str = (value: unknown): string | undefined =>
  typeof value === 'string' ? value : undefined;

/**
 * Decodes what `createStorageConfig` stored (already read with `parseKvObject`). Returns
 * null when nothing usable is stored for the stored type.
 */
export function decodeStoredStorageSettings(
  parsed: Record<string, unknown>,
  decrypt: (cipherText: string) => string,
): StoredStorageSettings | null {
  const storageType = parsed.storageType;

  if (storageType === storageTypes.S3) {
    const encrypted = str(parsed.s3);
    if (!encrypted) return null;
    const s3 = parseObject(decrypt(encrypted));
    if (!s3) return null;
    return {
      storageType: 's3',
      s3: {
        accessKeyId: str(s3.accessKeyId),
        secretAccessKey: str(s3.secretAccessKey),
        region: str(s3.region),
        bucketName: str(s3.bucketName),
      },
    };
  }

  if (storageType === storageTypes.AZURE_BLOB) {
    const encrypted = str(parsed.azureBlob);
    if (!encrypted) return null;
    const decrypted = decrypt(encrypted);
    const azure = parseObject(decrypted);
    if (!azure) {
      // Saved before the container was stored with it: the value is the connection string itself.
      return {
        storageType: 'azureBlob',
        azureBlob: { kind: 'connectionString', connectionString: decrypted },
      };
    }
    const connectionString = str(azure.azureBlobConnectionString);
    if (connectionString) {
      return {
        storageType: 'azureBlob',
        azureBlob: {
          kind: 'connectionString',
          connectionString,
          containerName: str(azure.containerName),
        },
      };
    }
    return {
      storageType: 'azureBlob',
      azureBlob: {
        kind: 'params',
        endpointProtocol: str(azure.endpointProtocol),
        accountName: str(azure.accountName),
        accountKey: str(azure.accountKey),
        endpointSuffix: str(azure.endpointSuffix),
        containerName: str(azure.containerName),
      },
    };
  }

  if (storageType === storageTypes.LOCAL) {
    const local =
      typeof parsed.local === 'string'
        ? parseObject(parsed.local)
        : parsed.local && typeof parsed.local === 'object'
          ? (parsed.local as Record<string, unknown>)
          : {};
    return {
      storageType: 'local',
      local: {
        mountName: str(local?.mountName),
        baseUrl: str(local?.baseUrl),
      },
    };
  }

  return null;
}

/**
 * What an admin's GET of the storage settings returns: every setting under the names the
 * save takes, with each stored credential (the S3 access key pair, the Azure account key or
 * connection string) replaced by `CONFIG_SECRET_PLACEHOLDER`. A secret is never revealed
 * here, whatever `HIDE_SECRET_CONFIG` says: the form only needs to know one is stored.
 */
export function storageSettingsForAdmin(
  stored: StoredStorageSettings,
): Record<string, unknown> {
  switch (stored.storageType) {
    case 's3': {
      const { accessKeyId, secretAccessKey, region, bucketName } = stored.s3;
      const explicit =
        resolveS3Credentials({ accessKeyId, secretAccessKey }).kind ===
        'explicit';
      return {
        storageType: storageTypes.S3,
        s3Region: region,
        s3BucketName: bucketName,
        useIamRole: !explicit,
        // The access key ID is masked too: with the bucket it names the AWS principal.
        ...(explicit
          ? {
              s3AccessKeyId: CONFIG_SECRET_PLACEHOLDER,
              s3SecretAccessKey: CONFIG_SECRET_PLACEHOLDER,
            }
          : {}),
      };
    }
    case 'azureBlob': {
      const azure = stored.azureBlob;
      if (azure.kind === 'connectionString') {
        return {
          storageType: storageTypes.AZURE_BLOB,
          azureBlobConnectionString: CONFIG_SECRET_PLACEHOLDER,
          containerName: azure.containerName,
        };
      }
      return {
        storageType: storageTypes.AZURE_BLOB,
        endpointProtocol: azure.endpointProtocol,
        accountName: azure.accountName,
        endpointSuffix: azure.endpointSuffix,
        containerName: azure.containerName,
        ...(azure.accountKey ? { accountKey: CONFIG_SECRET_PLACEHOLDER } : {}),
      };
    }
    case 'local':
      return {
        storageType: storageTypes.LOCAL,
        mountName: stored.local.mountName,
        baseUrl: stored.local.baseUrl,
      };
  }
}

/** What the storage service reads from `/internal/storageConfig` for Azure: the fields `AzureBlobStorageAdapter` takes. */
export function azureSettingsForService(
  azure: Extract<
    StoredStorageSettings,
    { storageType: 'azureBlob' }
  >['azureBlob'],
): Record<string, unknown> {
  if (azure.kind === 'connectionString') {
    return {
      storageType: storageTypes.AZURE_BLOB,
      azureBlobConnectionString: azure.connectionString,
      containerName: azure.containerName,
    };
  }
  return {
    storageType: storageTypes.AZURE_BLOB,
    endpointProtocol: azure.endpointProtocol,
    accountName: azure.accountName,
    accountKey: azure.accountKey,
    endpointSuffix: azure.endpointSuffix,
    containerName: azure.containerName,
  };
}

export const STORAGE_CREDENTIAL_FIELDS = [
  's3AccessKeyId',
  's3SecretAccessKey',
  'accountKey',
  'azureBlobConnectionString',
] as const;

export const STORAGE_PLACEHOLDER_NOT_A_VALUE_MESSAGE =
  'Only a stored key can be kept. Enter a value for each storage setting.';
export const S3_KEYS_KEPT_ONLY_FOR_SAME_BUCKET_MESSAGE =
  'A stored S3 key pair is kept only for the bucket and region it was saved with. Enter the access key ID and the secret access key again.';
export const AZURE_KEY_KEPT_ONLY_FOR_SAME_ENDPOINT_MESSAGE =
  'A stored Azure account key is kept only for the endpoint it was saved with. Enter the account key again.';

const DEFAULT_AZURE_ENDPOINT_SUFFIX = 'core.windows.net';
const DEFAULT_AZURE_ENDPOINT_PROTOCOL = 'https';

const normalized = (value: unknown, fallback: string): string => {
  const text = str(value)?.trim() ?? '';
  return text === '' ? fallback : text;
};

const same = (a: unknown, b: unknown, fallback = ''): boolean =>
  normalized(a, fallback) === normalized(b, fallback);

export interface RestoredStorageSave {
  /** The body with every placeholder replaced by the stored value it stands for. */
  config: Record<string, unknown>;
  /** A stored credential was kept: the save must not overwrite a change made since it was read. */
  keptStoredCredential: boolean;
  /** The raw value the kept credential was read from, for the save's compare-and-set. */
  storedRaw: string | null;
}

/**
 * A save that sends `CONFIG_SECRET_PLACEHOLDER` for a credential keeps the stored one, and
 * only for the identity and destination it was stored with:
 * - S3: the pair whole, or the secret alone for the same access key ID, and only for the
 *   same bucket and region, so a kept pair is never run against a bucket the caller picks;
 * - Azure: the account key for the same account, endpoint suffix and protocol, so the files
 *   are never sent to another host; a connection string as it is (it names its endpoint).
 * A placeholder with nothing to restore, or in a field that is not a credential, is refused.
 * `loadStored` is called only when a placeholder is sent.
 */
export async function restoreStorageSecretPlaceholders(
  body: Record<string, unknown>,
  loadStored: () => Promise<{
    raw: string | null;
    settings: StoredStorageSettings | null;
  }>,
): Promise<RestoredStorageSave> {
  const credentialFields: readonly string[] = STORAGE_CREDENTIAL_FIELDS;
  if (
    Object.entries(body).some(
      ([field, value]) =>
        value === CONFIG_SECRET_PLACEHOLDER &&
        !credentialFields.includes(field),
    )
  ) {
    throw new BadRequestError(STORAGE_PLACEHOLDER_NOT_A_VALUE_MESSAGE);
  }

  const restored: Record<string, unknown> = { ...body };
  const storageType = body.storageType;
  const connectionStringSent =
    typeof body.azureBlobConnectionString === 'string' &&
    body.azureBlobConnectionString !== CONFIG_SECRET_PLACEHOLDER;
  // A placeholder for a field the chosen storage does not use is never a value to store.
  const used =
    storageType === storageTypes.S3
      ? ['s3AccessKeyId', 's3SecretAccessKey']
      : storageType === storageTypes.AZURE_BLOB
        ? connectionStringSent
          ? []
          : ['accountKey', 'azureBlobConnectionString']
        : [];
  for (const field of STORAGE_CREDENTIAL_FIELDS) {
    if (
      restored[field] === CONFIG_SECRET_PLACEHOLDER &&
      !used.includes(field)
    ) {
      restored[field] = undefined;
    }
  }
  const kept = used.filter(
    (field) => restored[field] === CONFIG_SECRET_PLACEHOLDER,
  );
  if (kept.length === 0) {
    return { config: restored, keptStoredCredential: false, storedRaw: null };
  }

  const { raw, settings: stored } = await loadStored();

  if (storageType === storageTypes.S3) {
    const storedS3 =
      stored?.storageType === 's3' &&
      resolveS3Credentials(stored.s3).kind === 'explicit'
        ? stored.s3
        : null;
    if (restored.s3AccessKeyId === CONFIG_SECRET_PLACEHOLDER) {
      if (restored.s3SecretAccessKey !== CONFIG_SECRET_PLACEHOLDER) {
        throw new BadRequestError(S3_PARTIAL_CREDENTIALS_MESSAGE);
      }
      if (!storedS3) throw new BadRequestError(S3_KEYS_NOT_STORED_MESSAGE);
      restored.s3AccessKeyId = storedS3.accessKeyId;
      restored.s3SecretAccessKey = storedS3.secretAccessKey;
    } else {
      const accessKeyId = str(body.s3AccessKeyId)?.trim();
      if (
        !storedS3 ||
        !accessKeyId ||
        storedS3.accessKeyId?.trim() !== accessKeyId
      ) {
        throw new BadRequestError(S3_SECRET_NOT_STORED_MESSAGE);
      }
      restored.s3SecretAccessKey = storedS3.secretAccessKey;
    }
    if (
      !same(body.s3BucketName, storedS3.bucketName) ||
      !same(body.s3Region, storedS3.region)
    ) {
      throw new BadRequestError(S3_KEYS_KEPT_ONLY_FOR_SAME_BUCKET_MESSAGE);
    }
  }

  if (storageType === storageTypes.AZURE_BLOB) {
    const azure = stored?.storageType === 'azureBlob' ? stored.azureBlob : null;
    if (restored.accountKey === CONFIG_SECRET_PLACEHOLDER) {
      const accountName = str(body.accountName)?.trim();
      if (
        azure?.kind !== 'params' ||
        !azure.accountKey ||
        !accountName ||
        azure.accountName?.trim() !== accountName
      ) {
        throw new BadRequestError(AZURE_ACCOUNT_KEY_NOT_STORED_MESSAGE);
      }
      if (
        !same(
          body.endpointSuffix,
          azure.endpointSuffix,
          DEFAULT_AZURE_ENDPOINT_SUFFIX,
        ) ||
        !same(
          body.endpointProtocol,
          azure.endpointProtocol,
          DEFAULT_AZURE_ENDPOINT_PROTOCOL,
        )
      ) {
        throw new BadRequestError(
          AZURE_KEY_KEPT_ONLY_FOR_SAME_ENDPOINT_MESSAGE,
        );
      }
      restored.accountKey = azure.accountKey;
    }
    if (restored.azureBlobConnectionString === CONFIG_SECRET_PLACEHOLDER) {
      if (azure?.kind !== 'connectionString') {
        throw new BadRequestError(AZURE_CONNECTION_STRING_NOT_STORED_MESSAGE);
      }
      restored.azureBlobConnectionString = azure.connectionString;
    }
  }

  return { config: restored, keptStoredCredential: true, storedRaw: raw };
}

interface StorageWriter {
  set(key: string, value: unknown): Promise<void>;
  compareAndSet<T>(key: string, expected: T | null, next: T): Promise<boolean>;
}

/**
 * The store a save that kept a stored credential writes through. Its write to the storage
 * key lands only while the key still holds `storedRaw`, the value the credential was read
 * from, so a save made during the checks is never replaced by one with an older secret.
 * Every other member is the store's own.
 */
export function storeSwappingOnlyFrom<S extends StorageWriter>(
  store: S,
  storedRaw: string | null,
): S {
  return new Proxy(store, {
    get(target, prop, receiver) {
      if (prop === 'set') {
        return async (key: string, value: unknown): Promise<void> => {
          if (key !== configPaths.storageService) {
            await target.set(key, value);
            return;
          }
          if (!(await target.compareAndSet<unknown>(key, storedRaw, value))) {
            throw new ConflictError(STORAGE_SETTINGS_CHANGED);
          }
        };
      }
      if (prop === 'compareAndSet') {
        return (key: string, expected: unknown, next: unknown) =>
          target.compareAndSet<unknown>(
            key,
            key === configPaths.storageService ? storedRaw : expected,
            next,
          );
      }
      const member: unknown = Reflect.get(target, prop, receiver);
      return typeof member === 'function'
        ? (member as (...args: unknown[]) => unknown).bind(target)
        : member;
    },
  });
}
