import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import * as cmConfig from '../../../../src/modules/configuration_manager/config/config';
import * as encryptorModule from '../../../../src/libs/encryptor/encryptor';
import { configPaths } from '../../../../src/modules/configuration_manager/paths/paths';
import {
  AI_MODELS_SETTINGS_CHANGED,
  AiModelsConfigConflictError,
  AiModelsConfigRepository,
  AiModelsDocumentChanged,
  aiModelsDocDigest,
} from '../../../../src/modules/configuration_manager/services/aiModelsConfig.repository';
import { ConflictError } from '../../../../src/libs/errors/http.errors';
import { SecretUnavailable } from '../../../../src/libs/errors/encryption.errors';
import { AIModelsConfig } from '../../../../src/modules/configuration_manager/types/ai-models.types';

function identityCipher() {
  return {
    encrypt: (value: string) => `encrypted:${value}`,
    decrypt: (value: string) => value.replace(/^encrypted:/, ''),
  };
}

/**
 * Compare-and-set store that yields inside the write so two callers can
 * both observe the same document before either commits.
 */
function racingStore() {
  let stored: string | null = null;
  return {
    stored: () => stored,
    async get<T>(): Promise<T | null> {
      return stored as T | null;
    },
    async compareAndSet<T>(
      _key: string,
      expected: T | null,
      next: T,
    ): Promise<boolean> {
      await Promise.resolve();
      const current = stored as T | null;
      if (current !== expected) return false;
      stored = next as string;
      return true;
    },
  };
}

describe('AiModelsConfigRepository', () => {
  beforeEach(() => {
    sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns({
      algorithm: 'aes-256-gcm',
      secretKey: 'a'.repeat(64),
    } as any);
    sinon.stub(encryptorModule.EncryptionService, 'getInstance').returns(identityCipher() as any);
  });

  afterEach(() => {
    sinon.restore();
  });

  it('keeps both models when two adds commit against the same snapshot', async () => {
    const store = racingStore();
    const repo = new AiModelsConfigRepository(store as any);

    const add = (model: string) =>
      repo.mutate((config) => {
        config.llm!.push({
          provider: 'openAI',
          configuration: { model, apiKey: 'sk-test' },
          modelKey: model,
          isMultimodal: false,
          isDefault: config.llm!.length === 0,
          isReasoning: false,
        });
      });

    await Promise.all([add('gpt-a'), add('gpt-b')]);

    const saved = JSON.parse(store.stored()!.replace(/^encrypted:/, '')) as AIModelsConfig;
    const names = (saved.llm ?? []).map((entry) => entry.configuration.model).sort();
    expect(names).to.deep.equal(['gpt-a', 'gpt-b']);
  });

  it('throws when compare-and-set keeps failing', async () => {
    const store = {
      async get() {
        return null;
      },
      async compareAndSet() {
        return false;
      },
    };
    const repo = new AiModelsConfigRepository(store as any);
    try {
      await repo.mutate(() => undefined);
      expect.fail('expected a conflict');
    } catch (error) {
      expect(error).to.be.instanceOf(AiModelsConfigConflictError);
      // A 409 the error middleware answers with the sentence, not a plain Error it would answer as a 500.
      expect(error).to.be.instanceOf(ConflictError);
      expect((error as Error).message).to.equal(AI_MODELS_SETTINGS_CHANGED);
    }
  });

  it('mutateIfDigest writes when the stored ciphertext is the one named', async () => {
    const store = racingStore();
    const repo = new AiModelsConfigRepository(store as any);
    await repo.mutate((config) => {
      config.modelRoles = { indexing: { modelType: 'llm', modelKey: 'a' } };
    });
    const { digest, config } = await repo.readWithDigest();
    expect(digest).to.equal(aiModelsDocDigest(store.stored()));
    expect(config?.modelRoles).to.deep.equal({ indexing: { modelType: 'llm', modelKey: 'a' } });
    await repo.mutateIfDigest(digest, (doc) => {
      doc.modelRoles = {};
    });
    expect(store.stored()).to.include('"modelRoles":{}');
  });

  it('mutateIfDigest names an empty store by the digest of the empty string', async () => {
    const store = racingStore();
    const repo = new AiModelsConfigRepository(store as any);
    expect((await repo.readWithDigest()).digest).to.equal(
      'sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
    );
    await repo.mutateIfDigest(aiModelsDocDigest(null), () => undefined);
    expect(store.stored()).to.be.a('string');
  });

  it('mutateIfDigest throws, before decrypting or calling the mutator, when the document changed', async () => {
    const store = racingStore();
    const repo = new AiModelsConfigRepository(store as any);
    const before = (await repo.readWithDigest()).digest;
    await repo.mutate(() => undefined);
    const stored = store.stored();
    const mutator = sinon.spy();
    try {
      await repo.mutateIfDigest(before, mutator);
      expect.fail('expected the change to be refused');
    } catch (error) {
      expect(error).to.be.instanceOf(AiModelsDocumentChanged);
    }
    expect(mutator.called).to.equal(false);
    expect(store.stored()).to.equal(stored);
  });

  it('mutateIfDigest does not retry onto a document a concurrent writer changed', async () => {
    let stored: string | null = 'encrypted:{"llm":[]}';
    let attempts = 0;
    const store = {
      async get() {
        return stored;
      },
      async compareAndSet(_key: string, expected: string | null, next: string) {
        attempts += 1;
        if (attempts === 1) {
          stored = 'encrypted:{"llm":[{"modelKey":"other"}]}';
          return false;
        }
        if (stored !== expected) return false;
        stored = next;
        return true;
      },
    };
    const repo = new AiModelsConfigRepository(store as any);
    const digest = aiModelsDocDigest(stored);
    try {
      await repo.mutateIfDigest(digest, (doc) => {
        doc.modelRoles = {};
      });
      expect.fail('expected the change to be refused');
    } catch (error) {
      expect(error).to.be.instanceOf(AiModelsDocumentChanged);
    }
    expect(attempts).to.equal(1);
    expect(stored).to.include('"modelKey":"other"');
    expect(configPaths.aiModels).to.equal('/services/aiModels');
  });

  it('has no whole-document replace: a writer that rebuilt the document would drop the stored mode', () => {
    expect((AiModelsConfigRepository.prototype as unknown as Record<string, unknown>).replace).to.equal(undefined);
  });

  // JSON.parse's message quotes the start of the decrypted settings: the error that leaves the repository must not.
  for (const [name, call] of [
    ['read', (repo: AiModelsConfigRepository) => repo.read()],
    ['readWithDigest', (repo: AiModelsConfigRepository) => repo.readWithDigest()],
    ['mutate', (repo: AiModelsConfigRepository) => repo.mutate(() => undefined)],
  ] as const) {
    it(`${name} fails unreadable stored settings with wording that does not quote them`, async () => {
      const store = { get: async () => 'encrypted:{"apiKey":"sk-stored-secret"', compareAndSet: async () => true };
      const error = await call(new AiModelsConfigRepository(store as any)).then(
        () => expect.fail('an unreadable document must fail the call'),
        (e: unknown) => e as Error & { cause?: unknown },
      );
      // Unreadable is reported as unreadable (503), never as absent settings a save could overwrite.
      expect(error).to.be.instanceOf(SecretUnavailable);
      expect((error as SecretUnavailable).key).to.equal(configPaths.aiModels);
      for (const text of [error.message, String(error.stack), JSON.stringify(error)]) {
        expect(text).to.not.contain('sk-stored-secret');
      }
    });
  }
});
