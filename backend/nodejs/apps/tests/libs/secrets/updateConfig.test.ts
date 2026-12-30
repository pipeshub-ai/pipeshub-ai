import { expect } from 'chai';
import crypto from 'crypto';
import { EncryptionService } from '../../../src/libs/encryptor/encryptor';
import { ConfigConflict, SecretUnavailable } from '../../../src/libs/errors/encryption.errors';
import { NO_CHANGE, RawKv, readConfig, updateConfig } from '../../../src/libs/secrets/updateConfig';

class MemoryKv implements RawKv {
  data = new Map<string, string>();
  failNext = 0;
  async get<T>(key: string): Promise<T | null> { return (this.data.get(key) as unknown as T) ?? null; }
  async compareAndSet<T>(key: string, expected: T | null, next: T): Promise<boolean> {
    if (this.failNext > 0) { this.failNext--; return false; }
    const current = this.data.get(key) ?? null;
    if (current !== (expected as unknown as string | null)) return false;
    this.data.set(key, next as unknown as string);
    return true;
  }
}
const cipher = (seed: string) => EncryptionService.getInstance('aes-256-gcm', crypto.createHash('sha256').update(seed).digest('hex'));
const other = (seed: string) => new (EncryptionService as any)('aes-256-gcm', crypto.createHash('sha256').update(seed).digest('hex')) as EncryptionService;

describe('updateConfig (the one write path for a secret-bearing key)', () => {
  const KEY = '/services/smtp';
  const right = cipher('right');

  it('creates an absent key (compare-and-set on absent) and then changes it against the bytes it read', async () => {
    const kv = new MemoryKv();
    await updateConfig<{ n: number }>(kv, right, KEY, (c) => ({ n: (c?.n ?? 0) + 1 }));
    await updateConfig<{ n: number }>(kv, right, KEY, (c) => ({ n: (c?.n ?? 0) + 1 }));
    expect((await readConfig<{ n: number }>(kv, right, KEY)).value).to.deep.equal({ n: 2 });
  });

  it('raises SecretUnavailable for a value it cannot decrypt, and writes nothing', async () => {
    const kv = new MemoryKv();
    kv.data.set(KEY, other('wrong').encrypt('{"host":"h"}'));
    const before = kv.data.get(KEY);
    let thrown: unknown;
    try { await updateConfig(kv, right, KEY, () => ({ host: 'new' })); } catch (e) { thrown = e; }
    expect(thrown).to.be.instanceOf(SecretUnavailable);
    expect(kv.data.get(KEY)).to.equal(before);
  });

  it('raises reason "plaintext" for plain JSON under an encrypted key, except the one legacy key', async () => {
    const kv = new MemoryKv();
    kv.data.set(KEY, '{"host":"planted"}');
    let thrown: any;
    try { await readConfig(kv, right, KEY); } catch (e) { thrown = e; }
    expect(thrown).to.be.instanceOf(SecretUnavailable);
    expect(thrown.reason).to.equal('plaintext');
    kv.data.set('/services/metricsCollection', '{"enableMetricCollection":"true"}');
    expect((await readConfig<any>(kv, right, '/services/metricsCollection')).value.enableMetricCollection).to.equal('true');
  });

  it('retries a lost race, then answers ConfigConflict (409) without writing', async () => {
    const kv = new MemoryKv();
    await updateConfig(kv, right, KEY, () => ({ n: 0 }));
    kv.failNext = 2;
    await updateConfig<{ n: number }>(kv, right, KEY, (c) => ({ n: (c?.n ?? 0) + 1 }));
    expect((await readConfig<{ n: number }>(kv, right, KEY)).value?.n).to.equal(1);
    kv.failNext = 99;
    let thrown: unknown;
    try { await updateConfig(kv, right, KEY, () => ({ n: 9 }), { maxAttempts: 3 }); } catch (e) { thrown = e; }
    expect(thrown).to.be.instanceOf(ConfigConflict);
    expect((thrown as ConfigConflict).statusCode).to.equal(409);
  });

  it('writes nothing when the mutator answers NO_CHANGE, and reads Python-quoted ciphertext', async () => {
    const kv = new MemoryKv();
    kv.data.set(KEY, JSON.stringify(right.encrypt('{"a":1}')));
    const before = kv.data.get(KEY);
    await updateConfig(kv, right, KEY, () => NO_CHANGE);
    expect(kv.data.get(KEY)).to.equal(before);
    expect((await readConfig<any>(kv, right, KEY)).value).to.deep.equal({ a: 1 });
  });
});
