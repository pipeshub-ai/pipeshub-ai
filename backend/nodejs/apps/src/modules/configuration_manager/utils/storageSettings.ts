import { BadRequestError } from '../../../libs/errors/http.errors';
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
        | { kind: 'connectionString'; connectionString: string };
    }
  | {
      storageType: 'local';
      local: { mountName?: string; baseUrl?: string };
    };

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
      // Saved from `azureBlobConnectionString`: the value is the connection string itself.
      return {
        storageType: 'azureBlob',
        azureBlob: { kind: 'connectionString', connectionString: decrypted },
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

/**
 * A save that sends `CONFIG_SECRET_PLACEHOLDER` for a secret keeps the stored one. The S3
 * pair is kept whole (both fields the placeholder), or the secret alone for the same access
 * key ID; an Azure key only for the same account. So an old secret is never paired with a
 * new key, and a placeholder with nothing to restore is refused. `loadStored` is called only when a placeholder is sent.
 */
export async function restoreStorageSecretPlaceholders(
  body: Record<string, unknown>,
  loadStored: () => Promise<StoredStorageSettings | null>,
): Promise<Record<string, unknown>> {
  const storageType = body.storageType;
  const placeholderFields = [
    's3AccessKeyId',
    's3SecretAccessKey',
    'accountKey',
    'azureBlobConnectionString',
  ].filter((field) => body[field] === CONFIG_SECRET_PLACEHOLDER);
  if (placeholderFields.length === 0) return body;

  const stored = await loadStored();
  const restored: Record<string, unknown> = { ...body };

  const storedS3 =
    stored?.storageType === 's3' &&
    resolveS3Credentials(stored.s3).kind === 'explicit'
      ? stored.s3
      : null;
  if (
    storageType === storageTypes.S3 &&
    restored.s3AccessKeyId === CONFIG_SECRET_PLACEHOLDER
  ) {
    if (restored.s3SecretAccessKey !== CONFIG_SECRET_PLACEHOLDER) {
      throw new BadRequestError(S3_PARTIAL_CREDENTIALS_MESSAGE);
    }
    if (!storedS3) throw new BadRequestError(S3_KEYS_NOT_STORED_MESSAGE);
    restored.s3AccessKeyId = storedS3.accessKeyId;
    restored.s3SecretAccessKey = storedS3.secretAccessKey;
  }

  if (
    storageType === storageTypes.S3 &&
    restored.s3SecretAccessKey === CONFIG_SECRET_PLACEHOLDER
  ) {
    const accessKeyId = str(body.s3AccessKeyId)?.trim();
    const secret =
      stored?.storageType === 's3' &&
      accessKeyId &&
      stored.s3.accessKeyId?.trim() === accessKeyId
        ? stored.s3.secretAccessKey
        : undefined;
    if (!secret) throw new BadRequestError(S3_SECRET_NOT_STORED_MESSAGE);
    restored.s3SecretAccessKey = secret;
  }

  if (
    storageType === storageTypes.AZURE_BLOB &&
    restored.accountKey === CONFIG_SECRET_PLACEHOLDER
  ) {
    const accountName = str(body.accountName)?.trim();
    const azure = stored?.storageType === 'azureBlob' ? stored.azureBlob : null;
    const key =
      azure?.kind === 'params' &&
      accountName &&
      azure.accountName?.trim() === accountName
        ? azure.accountKey
        : undefined;
    if (!key) throw new BadRequestError(AZURE_ACCOUNT_KEY_NOT_STORED_MESSAGE);
    restored.accountKey = key;
  }

  if (
    storageType === storageTypes.AZURE_BLOB &&
    restored.azureBlobConnectionString === CONFIG_SECRET_PLACEHOLDER
  ) {
    const azure = stored?.storageType === 'azureBlob' ? stored.azureBlob : null;
    if (azure?.kind !== 'connectionString') {
      throw new BadRequestError(AZURE_CONNECTION_STRING_NOT_STORED_MESSAGE);
    }
    restored.azureBlobConnectionString = azure.connectionString;
  }

  // A placeholder for a field of another storage type is never a value to store.
  return Object.fromEntries(
    Object.entries(restored).filter(
      ([, value]) => value !== CONFIG_SECRET_PLACEHOLDER,
    ),
  );
}
