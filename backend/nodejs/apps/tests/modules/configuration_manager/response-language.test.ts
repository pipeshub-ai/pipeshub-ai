/**
 * The Labs "Response language": a language an admin saves is stored beside the flags, read back, kept by a save
 * that does not send it, and cleared by an empty one.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import * as cmConfig from '../../../src/modules/configuration_manager/config/config';
import * as encryptorModule from '../../../src/libs/encryptor/encryptor';
import {
  platformSettingsOf,
  savePlatformSettings,
  staleChoices,
} from '../../../src/modules/configuration_manager/utils/util';
import { platformSettingsSchema } from '../../../src/modules/configuration_manager/validator/validators';
import { configPaths } from '../../../src/modules/configuration_manager/paths/paths';

/** The settings key as a store with an atomic compare-and-set sees it. */
class CasStore {
  value: string | null = null;

  async get<T>(key: string): Promise<T | null> {
    expect(key).to.equal(configPaths.platform.settings);
    return this.value as T | null;
  }

  async compareAndSet<T>(_key: string, expected: T | null, next: T): Promise<boolean> {
    if (this.value !== expected) return false;
    this.value = next as unknown as string;
    return true;
  }

  document(): Record<string, unknown> {
    return this.value === null ? {} : JSON.parse(this.value.replace('encrypted:', ''));
  }

  store(document: Record<string, unknown>): void {
    this.value = `encrypted:${JSON.stringify(document)}`;
  }
}

describe('Labs response language', () => {
  let kv: CasStore;
  beforeEach(() => {
    kv = new CasStore();
    sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns({ algorithm: 'aes-256-gcm', secretKey: 'a'.repeat(64) } as never);
    sinon.stub(encryptorModule.EncryptionService, 'getInstance').returns({
      encrypt: (value: string) => `encrypted:${value}`,
      decrypt: (value: string) => value.replace('encrypted:', ''),
    } as never);
  });
  afterEach(() => sinon.restore());

  const save = (changes: Parameters<typeof savePlatformSettings>[1]) =>
    savePlatformSettings(kv as never, changes);

  describe('what is stored and read', () => {
    it('reads as empty when none was ever saved', () => {
      expect(platformSettingsOf({}).responseLanguage).to.equal('');
      expect(platformSettingsOf({ responseLanguage: 5 }).responseLanguage).to.equal('');
    });

    it('stores a saved language in the settings document, where the query service reads it', async () => {
      const settings = await save({ responseLanguage: 'Hindi' });
      expect(settings.responseLanguage).to.equal('Hindi');
      expect(kv.document().responseLanguage).to.equal('Hindi');
    });

    it('keeps it when a later save does not send it', async () => {
      await save({ responseLanguage: 'Hindi' });
      await save({ featureFlags: { ENABLE_MCP: false } });
      expect(kv.document().responseLanguage).to.equal('Hindi');
    });

    it('clears it when saved empty', async () => {
      await save({ responseLanguage: 'Hindi' });
      await save({ responseLanguage: '' });
      expect(kv.document().responseLanguage).to.equal('');
      expect(platformSettingsOf(kv.document()).responseLanguage).to.equal('');
    });

    it('does not disturb the upload limit or the flags it is saved with', async () => {
      kv.store({ fileUploadMaxSizeBytes: 12345, featureFlagsVersion: 2, featureFlags: { ENABLE_SKILLS: false } });
      await save({ responseLanguage: 'Spanish' });
      const settings = platformSettingsOf(kv.document());
      expect(settings.fileUploadMaxSizeBytes).to.equal(12345);
      expect(settings.featureFlags.ENABLE_SKILLS).to.equal(false);
      expect(settings.responseLanguage).to.equal('Spanish');
    });
  });

  describe('the save request', () => {
    const parse = (responseLanguage?: unknown) =>
      platformSettingsSchema.safeParse({ body: { responseLanguage } });

    it('may leave it out, which keeps the stored language', () => {
      const result = platformSettingsSchema.safeParse({ body: {} });
      expect(result.success).to.equal(true);
      if (result.success) expect(result.data.body.responseLanguage).to.equal(undefined);
    });

    it('keeps a language name, trimmed', () => {
      const result = parse('  Hindi ');
      expect(result.success).to.equal(true);
      if (result.success) expect(result.data.body.responseLanguage).to.equal('Hindi');
    });

    it('accepts the empty string that clears it', () => {
      expect(parse('').success).to.equal(true);
    });

    it('rejects a value over 64 characters', () => {
      expect(parse('x'.repeat(65)).success).to.equal(false);
    });

    it('rejects a value that is not a string', () => {
      expect(parse(5).success).to.equal(false);
    });
  });

  describe('a stale save', () => {
    const at = (responseLanguage: string) => platformSettingsOf({ responseLanguage });

    it('is refused when another admin changed the language since this one read it', () => {
      expect(staleChoices(at('German'), { responseLanguage: 'French', expected: { responseLanguage: 'Hindi' } })).to.deep.equal([
        'responseLanguage',
      ]);
    });

    it('goes through when nobody changed it, or it already holds the sent value', () => {
      expect(staleChoices(at('Hindi'), { responseLanguage: 'French', expected: { responseLanguage: 'Hindi' } })).to.deep.equal([]);
      expect(staleChoices(at('French'), { responseLanguage: 'French', expected: { responseLanguage: 'Hindi' } })).to.deep.equal([]);
    });

    it('is applied as before when the page sent no expected language', () => {
      expect(staleChoices(at('German'), { responseLanguage: 'French' })).to.deep.equal([]);
    });

    it('accepts an expected language in the request, empty included', () => {
      expect(platformSettingsSchema.safeParse({ body: { responseLanguage: 'French', expected: { responseLanguage: '' } } }).success).to.equal(true);
    });
  });
});
