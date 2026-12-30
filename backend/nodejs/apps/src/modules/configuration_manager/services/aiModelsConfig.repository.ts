import { createHash } from 'crypto';
import { ConfigConflict } from '../../../libs/errors/encryption.errors';
import {
  decodeStored,
  type RawKv,
  readConfigForSave,
  updateConfig,
} from '../../../libs/secrets/updateConfig';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { CompareAndSetExhaustedError } from '../../../libs/errors/http.errors';
import { EncryptionService } from '../../../libs/encryptor/encryptor';
import { loadConfigurationManagerConfig } from '../config/config';
import { configPaths } from '../paths/paths';
import { AI_MODEL_TYPES, AIModelType } from '../constants/constants';
import { AIModelConfiguration, AIModelsConfig } from '../types/ai-models.types';

const MAX_CAS_RETRIES = 5;

/**
 * Writes `encrypted` only if the stored ciphertext is still `expected`;
 * false when another writer got there first.
 */
export type AiModelsCommit = (
  expected: string | null,
  encrypted: string,
  config: AIModelsConfig,
) => Promise<boolean>;

export const AI_MODELS_SETTINGS_CHANGED =
  'Someone else changed the AI model settings at the same time, so your change was not saved. Reload the page and save again.';

/**
 * Thrown when every compare-and-set attempt lost to a concurrent writer. The
 * caller's change was not applied and saving again will apply it, so it is a
 * 409, not a plain Error that the error middleware would answer as a 500.
 */
export class AiModelsConfigConflictError extends CompareAndSetExhaustedError {
  constructor() {
    super(AI_MODELS_SETTINGS_CHANGED, 'ai_models', MAX_CAS_RETRIES);
  }
}

/**
 * Thrown by a mutator to abandon the write. The repository does not retry
 * and does not persist the in-memory copy.
 */
export class AiModelsWriteAborted extends Error {
  constructor() {
    super('AI models write aborted');
    this.name = 'AiModelsWriteAborted';
  }
}

export function emptyAiModelsConfig(): AIModelsConfig {
  const config: AIModelsConfig = { modelRoles: {} };
  for (const modelType of AI_MODEL_TYPES) {
    config[modelType] = [];
  }
  return config;
}

/** Fill missing buckets without dropping unknown keys (legacy prompt fields). */
export function ensureAiModelBuckets(config: AIModelsConfig): AIModelsConfig {
  for (const modelType of AI_MODEL_TYPES) {
    if (!Array.isArray(config[modelType])) {
      config[modelType] = [];
    }
  }
  if (
    !config.modelRoles ||
    typeof config.modelRoles !== 'object' ||
    Array.isArray(config.modelRoles)
  ) {
    config.modelRoles = {};
  }
  return config;
}

export function findModelEntry(
  config: AIModelsConfig,
  modelKey: string,
): {
  modelType: AIModelType;
  index: number;
  model: AIModelConfiguration;
} | null {
  for (const modelType of AI_MODEL_TYPES) {
    const bucket = config[modelType];
    if (!Array.isArray(bucket)) continue;
    const index = bucket.findIndex(
      (entry) =>
        entry && typeof entry === 'object' && entry.modelKey === modelKey,
    );
    const model = bucket[index];
    if (index >= 0 && model) {
      return { modelType, index, model };
    }
  }
  return null;
}

/**
 * Thrown by {@link AiModelsConfigRepository.mutateIfDigest} when the stored
 * document is no longer the one the caller computed its change from.
 */
export class AiModelsDocumentChanged extends Error {
  constructor() {
    super('The AI models document changed since it was read');
    this.name = 'AiModelsDocumentChanged';
  }
}

/** Opaque name of a stored AI models document: sha256 of its ciphertext ("" when nothing is stored). */
export function aiModelsDocDigest(
  ciphertext: string | null | undefined,
): string {
  return `sha256:${createHash('sha256')
    .update(ciphertext ?? '', 'utf8')
    .digest('hex')}`;
}

/**
 * Encrypted read/write of `/services/aiModels`.
 *
 * Writes use compare-and-set. A mutator that loses the race is reapplied to
 * the latest document, so two adds cannot drop each other.
 */
export class AiModelsConfigRepository {
  private readonly commit: AiModelsCommit;

  constructor(
    private readonly keyValueStore: KeyValueStoreService,
    commit?: AiModelsCommit,
  ) {
    this.commit =
      commit ??
      ((expected, encrypted) =>
        keyValueStore.compareAndSet<string>(
          configPaths.aiModels,
          expected,
          encrypted,
        ));
  }

  private cipher(): EncryptionService {
    const configManagerConfig = loadConfigurationManagerConfig();
    return EncryptionService.getInstance(
      configManagerConfig.algorithm,
      configManagerConfig.secretKey,
    );
  }

  /**
   * The store whose compare-and-set is `commit`, which names the document being written. With `expectedDigest`, every
   * read (one per attempt) checks the stored ciphertext's digest before it is decrypted, and a document changed since
   * the caller read it throws {@link AiModelsDocumentChanged} instead of being merged into.
   */
  private store(saving: () => AIModelsConfig, expectedDigest: string | null = null): RawKv {
    return {
      get: async <T>(key: string) => {
        const stored = await this.keyValueStore.get<T>(key);
        if (
          expectedDigest !== null &&
          aiModelsDocDigest((stored as string | null | undefined) ?? null) !== expectedDigest
        ) {
          throw new AiModelsDocumentChanged();
        }
        return stored;
      },
      compareAndSet: <T>(_key: string, expected: T | null, next: T) =>
        this.commit(expected as string | null, next as string, saving()),
    };
  }

  /** Parsed document, or null when nothing has been saved. A stored document that cannot be read raises SecretUnavailable. */
  async read(): Promise<AIModelsConfig | null> {
    const ciphertext = await this.keyValueStore.get<string>(
      configPaths.aiModels,
    );
    if (!ciphertext) return null;
    return decodeStored<AIModelsConfig>(
      configPaths.aiModels,
      ciphertext,
      this.cipher(),
    );
  }

  /**
   * `read` for a save that only needs the stored document to decide something (is an embedding model already active?).
   * Under an explicit replacement of an unreadable document (see libs/secrets/replaceUnreadable.ts) the stored document
   * counts as absent; the write itself still goes through `mutate`, which checks the replacement.
   */
  async readForSave(): Promise<AIModelsConfig | null> {
    const { value } = await readConfigForSave<AIModelsConfig>(
      this.keyValueStore,
      this.cipher(),
      configPaths.aiModels,
    );
    return value;
  }

  /**
   * The document (null when nothing has been saved) with the ciphertext it was read from and its digest. A stored
   * document that cannot be read raises SecretUnavailable.
   */
  async readWithDigest(): Promise<{
    config: AIModelsConfig | null;
    digest: string;
    ciphertext: string | null;
  }> {
    const ciphertext = await this.keyValueStore.get<string>(
      configPaths.aiModels,
    );
    return {
      config: ciphertext
        ? decodeStored<AIModelsConfig>(configPaths.aiModels, ciphertext, this.cipher())
        : null,
      digest: aiModelsDocDigest(ciphertext),
      ciphertext: ciphertext ?? null,
    };
  }

  /**
   * Apply `mutate` to a bucket-normalized copy of the latest document and
   * persist it. `mutate` may throw {@link AiModelsWriteAborted} to skip the write.
   */
  async mutate(
    mutate: (config: AIModelsConfig) => void,
  ): Promise<AIModelsConfig> {
    return this.write(null, mutate);
  }

  /**
   * {@link mutate}, but only while the stored ciphertext is the one named by
   * `expectedDigest` ({@link aiModelsDocDigest}). The digest is compared
   * before decrypting, on every attempt, so a write that lands between the
   * caller's read and this commit throws {@link AiModelsDocumentChanged}
   * instead of being merged into.
   */
  async mutateIfDigest(
    expectedDigest: string,
    mutate: (config: AIModelsConfig) => void,
  ): Promise<AIModelsConfig> {
    return this.write(expectedDigest, mutate);
  }

  private async write(
    expectedDigest: string | null,
    mutate: (config: AIModelsConfig) => void,
  ): Promise<AIModelsConfig> {
    let result: AIModelsConfig = emptyAiModelsConfig();
    try {
      await updateConfig<AIModelsConfig>(
        this.store(() => result, expectedDigest),
        this.cipher(),
        configPaths.aiModels,
        (current) => {
          const config = current ?? emptyAiModelsConfig();
          ensureAiModelBuckets(config);
          mutate(config);
          result = config;
          return config;
        },
        { maxAttempts: MAX_CAS_RETRIES },
      );
    } catch (error) {
      if (error instanceof ConfigConflict)
        throw new AiModelsConfigConflictError();
      throw error;
    }
    return result;
  }
}
