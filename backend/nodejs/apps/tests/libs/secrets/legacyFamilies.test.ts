import { expect } from 'chai';
import fs from 'fs';
import path from 'path';
import {
  LEGACY_ENCRYPTED_PLAIN,
  hasLegacyShape,
  mayHoldLegacyCiphertext,
} from '../../../src/libs/secrets/secretKeys';
import { readConfig, type Cipher } from '../../../src/libs/secrets/updateConfig';
import { SecretUnavailable } from '../../../src/libs/errors/encryption.errors';

/**
 * The legacy encrypted `/migrations/*` families (registry legacyEncryptedPlain: exact keys, a `*` segment matches one
 * path segment).
 * Python's tests/unit/config/test_legacy_migration_families.py reads the same vectors.
 */
const config = path.resolve(__dirname, '../../../../../config');
const CASES: Array<{ key: string; value: unknown; shaped: boolean }> = JSON.parse(
  fs.readFileSync(path.join(config, 'legacy_encrypted_plain_cases.json'), 'utf8'),
).cases;

const cipher: Cipher = {
  encrypt: (t) => `aa:bb:${Buffer.from(t).toString('hex')}`,
  decrypt: (t) => {
    const m = /^aa:bb:([0-9a-f]+)$/.exec(t);
    if (!m) throw new SecretUnavailable('tag_failure');
    return Buffer.from(m[1]!, 'hex').toString();
  },
};

const kvWith = (key: string, raw: string) => ({
  get: async <T>(k: string): Promise<T | null> => (k === key ? (raw as unknown as T) : null),
  compareAndSet: async (): Promise<boolean> => false,
});

describe('legacy encrypted /migrations/ families', () => {
  for (const c of CASES) {
    it(`${c.key} ${c.shaped ? 'has' : 'does not have'} its family's shape: ${JSON.stringify(c.value)}`, () => {
      expect(hasLegacyShape(c.key, c.value)).to.equal(c.shaped);
    });
  }

  it("reads the service-account kind document an earlier release staged encrypted (Node's own reader)", async () => {
    const key = '/migrations/service_account_kind_v1';
    const state = { version: 1, userIds: ['u1'], disabledUserIds: [], stampedUserIds: [], stagedAt: 1 };
    const { value } = await readConfig(kvWith(key, cipher.encrypt(JSON.stringify(state))), cipher, key);
    expect(value).to.deep.equal(state);
  });

  for (const key of [
    '/migrations/not_a_listed_flag',
    'org1/migrations/not_a_listed_flag',
    '/migrations/kb_apps_v1/extra',
    '/migrations/file_type_requeue_outbox/a/b',
  ]) {
    it(`never decrypts a flag-shaped secret copied under the unlisted key ${key}`, async () => {
      const stolen = cipher.encrypt(JSON.stringify({ done: true, password: 'TOP-SECRET' }));
      const { value } = await readConfig(kvWith(key, stolen), cipher, key);
      expect(value).to.equal(stolen);
    });
  }

  it('decrypts a flag-shaped value only under a listed key', async () => {
    const key = '/migrations/kb_apps_v1';
    const flag = { done: true, timestamp: 1 };
    const { value } = await readConfig(kvWith(key, cipher.encrypt(JSON.stringify(flag))), cipher, key);
    expect(value).to.deep.equal(flag);
  });

  for (const pattern of Object.keys(LEGACY_ENCRYPTED_PLAIN).filter((k) => k.split('/').includes('*'))) {
    it(`${pattern}: the * matches exactly one non-empty segment (Python's test of the same name)`, () => {
      expect(mayHoldLegacyCiphertext(pattern.replace('*', '9f2c'))).to.equal(true);
      expect(mayHoldLegacyCiphertext(`org1${pattern.replace('*', '9f2c')}`)).to.equal(true);
      for (const key of [
        pattern.replace('*', '9f2c/extra'),
        pattern.replace('*', 'a/b'),
        pattern.replace('*', ''),
        pattern.replace('/*', ''),
        pattern.replace('*', '9f2c/'),
      ]) {
        expect(mayHoldLegacyCiphertext(key), key).to.equal(false);
      }
    });
  }

  it('keeps ciphertext of another shape under a family key as stored text', async () => {
    const key = '/migrations/service_account_kind_v1';
    const stolen = cipher.encrypt(JSON.stringify({ host: 'smtp.example', password: 'TOP-SECRET' }));
    const { value } = await readConfig(kvWith(key, stolen), cipher, key);
    expect(value).to.equal(stolen);
  });
});
