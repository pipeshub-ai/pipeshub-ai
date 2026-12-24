/**
 * The Labs "Default screen language": the app's language for people who have not chosen their own. It is stored
 * beside the flags, kept by a save that does not send it, cleared by an empty one, limited to the app's languages,
 * and sent to every signed-in person with the effective flags.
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
import { SCREEN_LANGUAGES } from '../../../src/modules/configuration_manager/constants/constants';
import { getEffectivePlatformFeatureFlags } from '../../../src/modules/configuration_manager/controller/cm_controller';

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

describe('Labs default screen language', () => {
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
    it('reads as empty when none was ever saved, or the stored value is not a string', () => {
      expect(platformSettingsOf({}).defaultLanguage).to.equal('');
      expect(platformSettingsOf({ defaultLanguage: 5 }).defaultLanguage).to.equal('');
    });

    it('stores a saved language', async () => {
      const settings = await save({ defaultLanguage: 'hi-IN' });
      expect(settings.defaultLanguage).to.equal('hi-IN');
      expect(kv.document().defaultLanguage).to.equal('hi-IN');
    });

    it('keeps it when a later save does not send it, and clears it when saved empty', async () => {
      await save({ defaultLanguage: 'de-DE' });
      await save({ featureFlags: { ENABLE_MCP: false } });
      expect(kv.document().defaultLanguage).to.equal('de-DE');
      await save({ defaultLanguage: '' });
      expect(platformSettingsOf(kv.document()).defaultLanguage).to.equal('');
    });

    it('does not disturb the response language, the upload limit or the flags', async () => {
      kv.store({
        fileUploadMaxSizeBytes: 12345,
        featureFlagsVersion: 2,
        featureFlags: { ENABLE_SKILLS: false },
        responseLanguage: 'Hindi',
      });
      await save({ defaultLanguage: 'es-ES' });
      const settings = platformSettingsOf(kv.document());
      expect(settings.fileUploadMaxSizeBytes).to.equal(12345);
      expect(settings.featureFlags.ENABLE_SKILLS).to.equal(false);
      expect(settings.responseLanguage).to.equal('Hindi');
      expect(settings.defaultLanguage).to.equal('es-ES');
    });

    it('a response language save leaves it alone', async () => {
      await save({ defaultLanguage: 'ko-KR' });
      await save({ responseLanguage: 'Korean' });
      expect(kv.document().defaultLanguage).to.equal('ko-KR');
    });
  });

  describe('the save request', () => {
    const parse = (defaultLanguage?: unknown) =>
      platformSettingsSchema.safeParse({ body: { defaultLanguage } });

    it('may leave it out', () => {
      const result = platformSettingsSchema.safeParse({ body: {} });
      expect(result.success).to.equal(true);
      if (result.success) expect(result.data.body.defaultLanguage).to.equal(undefined);
    });

    it('accepts every screen language, and the empty string that clears it', () => {
      for (const language of SCREEN_LANGUAGES) expect(parse(language).success, language).to.equal(true);
      expect(parse('').success).to.equal(true);
    });

    it('rejects a language the app does not have, a name, or a non-string', () => {
      for (const value of ['ja-JP', 'Hindi', 'hi-in', ' hi-IN', 5]) {
        expect(parse(value).success, String(value)).to.equal(false);
      }
    });
  });

  describe('a stale save', () => {
    const at = (defaultLanguage: string) => platformSettingsOf({ defaultLanguage });

    it('is refused when another admin changed it since this one read it', () => {
      expect(
        staleChoices(at('de-DE'), { defaultLanguage: 'es-ES', expected: { defaultLanguage: 'hi-IN' } }),
      ).to.deep.equal(['defaultLanguage']);
    });

    it('goes through when nobody changed it, it already holds the sent value, or no expected value was sent', () => {
      expect(staleChoices(at('hi-IN'), { defaultLanguage: 'es-ES', expected: { defaultLanguage: 'hi-IN' } })).to.deep.equal([]);
      expect(staleChoices(at('es-ES'), { defaultLanguage: 'es-ES', expected: { defaultLanguage: 'hi-IN' } })).to.deep.equal([]);
      expect(staleChoices(at('de-DE'), { defaultLanguage: 'es-ES' })).to.deep.equal([]);
    });

    it('is judged apart from the response language', () => {
      const current = platformSettingsOf({ responseLanguage: 'German', defaultLanguage: 'de-DE' });
      expect(
        staleChoices(current, {
          responseLanguage: 'French',
          defaultLanguage: 'de-DE',
          expected: { responseLanguage: 'Hindi', defaultLanguage: 'de-DE' },
        }),
      ).to.deep.equal(['responseLanguage']);
    });
  });

  describe('every signed-in person reads it with the effective flags', () => {
    const effective = async (stored: Record<string, unknown> | null) => {
      const res: any = {};
      res.status = sinon.stub().returns(res);
      res.json = sinon.stub().returns(res);
      res.end = sinon.stub().returns(res);
      const next = sinon.spy();
      const store = { get: async () => (stored === null ? null : `encrypted:${JSON.stringify(stored)}`) };
      await getEffectivePlatformFeatureFlags(store as never, undefined, {
        AGENT_HARNESS_WORKER_ENABLED: 'false',
      })(
        { headers: {} } as never,
        res,
        next,
      );
      expect(next.called, String(next.firstCall?.args[0])).to.equal(false);
      return res.json.firstCall.args[0];
    };

    it('sends the saved language', async () => {
      expect((await effective({ defaultLanguage: 'zh-CN' })).defaultLanguage).to.equal('zh-CN');
    });

    it('sends empty when none was saved', async () => {
      expect((await effective(null)).defaultLanguage).to.equal('');
    });
  });
});
