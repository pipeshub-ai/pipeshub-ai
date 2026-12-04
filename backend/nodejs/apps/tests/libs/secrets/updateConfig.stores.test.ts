import { expect } from 'chai';
import {
  LEGACY_REENCRYPT_FLAG,
  NO_CHANGE,
  NO_CIPHER,
  compareAndSetConfig,
  readConfig,
  replaceConfig,
  updateConfig,
  type Cipher,
} from '../../../src/libs/secrets/updateConfig';
import { createIfAbsent, setMigrationFlag } from '../../../src/libs/secrets/migrationFlag';
import { ConfigConflict, SecretUnavailable } from '../../../src/libs/errors/encryption.errors';

class Kv {
  values = new Map<string, string>();
  writes: Array<[string, string]> = [];
  conflicts = 0;
  async get<T>(key: string): Promise<T | null> {
    return (this.values.get(key) ?? null) as T | null;
  }
  async compareAndSet<T>(key: string, expected: T | null, next: T): Promise<boolean> {
    if (this.conflicts > 0) {
      this.conflicts--;
      return false;
    }
    if ((this.values.get(key) ?? null) !== expected) return false;
    this.writes.push([key, next as unknown as string]);
    this.values.set(key, next as unknown as string);
    return true;
  }
}

// A reversible stand-in for the cipher; "wrong" strings do not decrypt.
const cipher: Cipher = {
  encrypt: (t) => `aa:bb:${Buffer.from(t).toString('hex')}`,
  decrypt: (t) => {
    const m = /^aa:bb:([0-9a-f]+)$/.exec(t);
    if (!m) throw new SecretUnavailable('tag_failure');
    return Buffer.from(m[1]!, 'hex').toString();
  },
};
const seal = (v: unknown) => cipher.encrypt(JSON.stringify(v));

describe('updateConfig on every kind of key', () => {
  it('writes a key the stores do not encrypt as plain JSON, with a compare-and-set, never touching the cipher', async () => {
    const kv = new Kv();
    kv.values.set('/services/endpoints', JSON.stringify({ a: 1 }));
    await updateConfig<Record<string, number>>(kv, NO_CIPHER, '/services/endpoints', (c) => ({ ...c, b: 2 }));
    expect(kv.values.get('/services/endpoints')).to.equal(JSON.stringify({ a: 1, b: 2 }));
  });

  it('reads a plain key Python wrote JSON-quoted', async () => {
    const kv = new Kv();
    kv.values.set('/services/deployment', JSON.stringify(JSON.stringify({ dataStoreType: 'arangodb' })));
    const { value } = await readConfig<Record<string, string>>(kv, NO_CIPHER, '/services/deployment');
    expect(value).to.deep.equal({ dataStoreType: 'arangodb' });
  });

  it('a plain key that is not JSON is unreadable, not empty', async () => {
    const kv = new Kv();
    kv.values.set('/services/endpoints', 'not json');
    let thrown: unknown;
    try {
      await updateConfig(kv, NO_CIPHER, '/services/endpoints', () => ({}));
    } catch (e) {
      thrown = e;
    }
    expect(thrown).to.be.instanceOf(SecretUnavailable);
    expect(kv.writes).to.deep.equal([]);
  });

  it('ciphertext copied under a plain key reads as its stored text; only a migration flag goes through the cipher', async () => {
    const cipherThatWorks = { encrypt: (t: string) => `aa:bb:${Buffer.from(t).toString('hex')}`, decrypt: (t: string) => Buffer.from(t.split(':')[2]!, 'hex').toString() };
    const stolen = cipherThatWorks.encrypt(JSON.stringify({ password: 'TOP-SECRET' }));
    for (const key of ['/services/endpoints', 'org1/services/storage', '/services/deployment', '/migrations/qa_probe']) {
      const kv = new Kv();
      kv.values.set(key, JSON.stringify(stolen));
      const { value } = await readConfig<unknown>(kv, cipherThatWorks, key).catch(() => ({ value: 'refused' }));
      expect(JSON.stringify(value), key).to.not.include('TOP-SECRET');
    }
    const kv = new Kv();
    kv.values.set('/migrations/kb_apps_v1', JSON.stringify(cipherThatWorks.encrypt(JSON.stringify({ done: true }))));
    expect((await readConfig<unknown>(kv, cipherThatWorks, '/migrations/kb_apps_v1')).value).to.deep.equal({ done: true });
  });

  it('a first create is a compare-and-set on absent; a lost create is retried against what won', async () => {
    const kv = new Kv();
    kv.conflicts = 1;
    await replaceConfig(kv, cipher, '/services/smtp', { host: 'h' });
    expect(kv.values.get('/services/smtp')).to.equal(seal({ host: 'h' }));
  });

  it('replaceConfig refuses to replace a stored value it cannot read', async () => {
    const kv = new Kv();
    kv.values.set('/services/smtp', 'ab:cd:ef');
    let thrown: unknown;
    try {
      await replaceConfig(kv, cipher, '/services/smtp', { host: 'h' });
    } catch (e) {
      thrown = e;
    }
    expect(thrown).to.be.instanceOf(SecretUnavailable);
    expect(kv.values.get('/services/smtp')).to.equal('ab:cd:ef');
  });

  it('gives up with ConfigConflict (409) when every attempt loses', async () => {
    const kv = new Kv();
    kv.conflicts = 99;
    let thrown: unknown;
    try {
      await updateConfig(kv, cipher, '/services/smtp', () => ({ x: 1 }), { maxAttempts: 2 });
    } catch (e) {
      thrown = e;
    }
    expect(thrown).to.be.instanceOf(ConfigConflict);
    expect(thrown).to.have.property('statusCode', 409);
    expect(kv.writes).to.deep.equal([]);
  });

  it('writes nothing when the mutator answers NO_CHANGE', async () => {
    const kv = new Kv();
    kv.values.set('/services/smtp', seal({ a: 1 }));
    await updateConfig(kv, cipher, '/services/smtp', () => NO_CHANGE);
    expect(kv.writes).to.deep.equal([]);
  });

  it('compareAndSetConfig writes only against the bytes the caller read; otherwise 409', async () => {
    const kv = new Kv();
    const read = seal({ v: 1 });
    kv.values.set('/services/smtp', read);
    await compareAndSetConfig(kv, cipher, '/services/smtp', read, { v: 2 });
    expect(kv.values.get('/services/smtp')).to.equal(seal({ v: 2 }));
    let thrown: unknown;
    try {
      await compareAndSetConfig(kv, cipher, '/services/smtp', read, { v: 3 }); // stale
    } catch (e) {
      thrown = e;
    }
    expect(thrown).to.be.instanceOf(ConfigConflict);
    expect(kv.values.get('/services/smtp')).to.equal(seal({ v: 2 }));
  });
});

describe('plaintext under /services/metricsCollection follows the startup re-encryption flag (Node side of the legacy migration)', () => {
  const KEY = '/services/metricsCollection';
  const plain = JSON.stringify({ enableMetricCollection: 'true' });

  it('is readable until the flag is set', async () => {
    const kv = new Kv();
    kv.values.set(KEY, plain);
    const { value } = await readConfig<Record<string, string>>(kv, cipher, KEY);
    expect(value).to.deep.equal({ enableMetricCollection: 'true' });
  });

  it('is refused once the migration flag says it ran', async () => {
    const kv = new Kv();
    kv.values.set(KEY, plain);
    kv.values.set(LEGACY_REENCRYPT_FLAG, seal({ done: true, counts: {} }));
    let thrown: unknown;
    try {
      await readConfig(kv, cipher, KEY);
    } catch (e) {
      thrown = e;
    }
    expect(thrown).to.be.instanceOf(SecretUnavailable);
    expect(thrown).to.have.property('reason', 'plaintext');
  });

  it('a flag that is present but not done keeps the tolerance', async () => {
    const kv = new Kv();
    kv.values.set(KEY, plain);
    kv.values.set(LEGACY_REENCRYPT_FLAG, seal({ done: false }));
    expect((await readConfig(kv, cipher, KEY)).value).to.deep.equal({ enableMetricCollection: 'true' });
  });

  it('an unreadable flag is an error (fail closed), not "not done"', async () => {
    const kv = new Kv();
    kv.values.set(KEY, plain);
    kv.values.set(LEGACY_REENCRYPT_FLAG, 'ab:cd:ef');
    let thrown: unknown;
    try {
      await readConfig(kv, cipher, KEY);
    } catch (e) {
      thrown = e;
    }
    expect(thrown).to.be.instanceOf(SecretUnavailable);
  });

  it('an encrypted value is read the same with or without the flag, and plaintext under any other key is always refused', async () => {
    const kv = new Kv();
    kv.values.set(KEY, seal({ ok: true }));
    expect((await readConfig(kv, cipher, KEY)).value).to.deep.equal({ ok: true });
    kv.values.set('/services/smtp', JSON.stringify({ host: 'h' }));
    let thrown: unknown;
    try {
      await readConfig(kv, cipher, '/services/smtp');
    } catch (e) {
      thrown = e;
    }
    expect(thrown).to.be.instanceOf(SecretUnavailable);
  });
});

describe('migration markers', () => {
  it('are created by compare-and-set on absent, and left alone when already set', async () => {
    const kv = new Kv();
    await setMigrationFlag(kv, '/migrations/x_v1', 'true');
    await setMigrationFlag(kv, '/migrations/x_v1', 'true');
    expect(kv.writes).to.deep.equal([['/migrations/x_v1', 'true']]);
  });

  it('createIfAbsent never overwrites what is there', async () => {
    const kv = new Kv();
    kv.values.set('/k', 'old');
    expect(await createIfAbsent(kv, '/k', 'new')).to.equal(false);
    expect(kv.values.get('/k')).to.equal('old');
    expect(await createIfAbsent(kv, '/k2', 'new')).to.equal(true);
  });
});
