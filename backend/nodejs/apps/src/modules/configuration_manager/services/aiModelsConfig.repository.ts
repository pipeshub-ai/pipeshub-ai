import { createHash } from 'crypto';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import {
  CompareAndSetExhaustedError,
  InternalServerError,
} from '../../../libs/errors/http.errors';
import { withCause } from '../../../libs/errors/base.error';
import { safeCause } from '../../../libs/errors/backend-error';
import { EncryptionService } from '../../../libs/encryptor/encryptor';
import { loadConfigurationManagerConfig } from '../config/config';
import { configPaths } from '../paths/paths';
import {
  AI_MODEL_TYPES,
  AIModelType,
} from '../constants/constants';
import {
  AIModelConfiguration,
  AIModelsConfig,
} from '../types/ai-models.types';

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
  if (!config.modelRoles || typeof config.modelRoles !== 'object' || Array.isArray(config.modelRoles)) {
    config.modelRoles = {};
  }
  return config;
}

export function findModelEntry(
  config: AIModelsConfig,
  modelKey: string,
): { modelType: AIModelType; index: number; model: AIModelConfiguration } | null {
  for (const modelType of AI_MODEL_TYPES) {
    const bucket = config[modelType];
    if (!Array.isArray(bucket)) continue;
    const index = bucket.findIndex(
      (entry) => entry && typeof entry === 'object' && entry.modelKey === modelKey,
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

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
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

  /** The stored document, decrypted. JSON.parse's message quotes what it read (stored settings), so it never travels on. */
  private parse(ciphertext: string): AIModelsConfig {
    const plain = this.cipher().decrypt(ciphertext);
    try {
      return JSON.parse(plain) as AIModelsConfig;
    } catch (error) {
      throw withCause(
        new InternalServerError('The stored AI model settings could not be read.'),
        safeCause(error),
      );
    }
  }

  /** Parsed document, or null when nothing has been saved. Buckets are not filled in. */
  async read(): Promise<AIModelsConfig | null> {
    const ciphertext = await this.keyValueStore.get<string>(configPaths.aiModels);
    if (!ciphertext) return null;
    return this.parse(ciphertext);
  }

  /** The document (null when nothing has been saved) with the ciphertext it was read from and its digest. */
  async readWithDigest(): Promise<{
    config: AIModelsConfig | null;
    digest: string;
    ciphertext: string | null;
  }> {
    const ciphertext = await this.keyValueStore.get<string>(
      configPaths.aiModels,
    );
    return {
      config: ciphertext ? this.parse(ciphertext) : null,
      digest: aiModelsDocDigest(ciphertext),
      ciphertext: ciphertext ?? null,
    };
  }

  /**
   * Apply `mutate` to a bucket-normalized copy of the latest document and
   * persist it. `mutate` may throw {@link AiModelsWriteAborted} to skip the write.
   */
  async mutate(mutate: (config: AIModelsConfig) => void): Promise<AIModelsConfig> {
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
    for (let attempt = 0; attempt < MAX_CAS_RETRIES; attempt++) {
      const ciphertext = await this.keyValueStore.get<string>(configPaths.aiModels);
      if (
        expectedDigest !== null &&
        aiModelsDocDigest(ciphertext) !== expectedDigest
      ) {
        throw new AiModelsDocumentChanged();
      }
      const config = ciphertext
        ? this.parse(ciphertext)
        : emptyAiModelsConfig();
      ensureAiModelBuckets(config);
      mutate(config);
      const encrypted = this.cipher().encrypt(JSON.stringify(config));
      const wrote = await this.commit(ciphertext, encrypted, config);
      if (wrote) return config;
      await sleep(50 * (attempt + 1));
    }
    throw new AiModelsConfigConflictError();
  }
}
