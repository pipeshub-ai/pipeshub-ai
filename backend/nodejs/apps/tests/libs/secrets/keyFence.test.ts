import fs from 'fs';
import os from 'os';
import path from 'path';
import { expect } from 'chai';
import {
  FENCE_KEY,
  KeyFenced,
  acceptedFingerprints,
  assertKeyFence,
  fingerprintOfSecret,
  keepKeyFenceLease,
  parseFence,
  processFingerprint,
  resetKeyFenceMemory,
} from '../../../src/libs/secrets/keyFence';
import { InMemoryKeyValueStore } from '../../../src/libs/keyValueStore/providers/InMemoryKeyValueStore';

/** The key fence in Node; Python's tests/unit/config/test_key_fence_and_recover.py checks the same vector and rules. */
describe('key fence', () => {
  const A = fingerprintOfSecret('key-A-random-enough');
  const B = fingerprintOfSecret('key-B-random-enough');
  const store = (fence: unknown) => async (key: string) => (key === FENCE_KEY ? fence : null);
  const outcome = async (p: Promise<unknown>) => p.then(() => undefined, (e) => e);
  beforeEach(() => resetKeyFenceMemory());

  it('computes the shared fingerprint vector', () => {
    expect(fingerprintOfSecret('pipeshub-fence-vector')).to.equal('dfe5876eac07b70a1f426f2ca9ab0128');
  });

  it('allows a write when the fence names this key, or when no fence was ever seen', async () => {
    expect(await outcome(assertKeyFence(store(null), [A]))).to.equal(undefined);
    // the fence as stored comes back as the write guard the store compares in the same operation
    expect(await assertKeyFence(store(JSON.stringify({ v: 1, fp: A })), [A])).to.deep.equal({
      key: FENCE_KEY,
      value: JSON.stringify({ v: 1, fp: A }),
    });
  });

  it('refuses when the fence names another key, cannot be read, or vanished after it was seen', async () => {
    expect(await outcome(assertKeyFence(store(JSON.stringify({ v: 1, fp: B })), [A]))).to.be.instanceOf(KeyFenced);
    expect(await outcome(assertKeyFence(store('{"v": 9}'), [A]))).to.be.instanceOf(KeyFenced);
    expect(await outcome(assertKeyFence(store('not json'), [A]))).to.be.instanceOf(KeyFenced);
    await assertKeyFence(store(JSON.stringify(JSON.stringify({ v: 1, fp: A }))), [A]); // Python's JSON-quoted record
    expect(await outcome(assertKeyFence(store(null), [A]))).to.be.instanceOf(KeyFenced);
  });

  it('answers 503 SECRET_KEY_MISMATCH', () => {
    const error = new KeyFenced('x');
    expect(error.statusCode).to.equal(503);
    expect(error.code).to.equal('SECRET_KEY_MISMATCH');
  });

  it('parses only a version-1 record with a 32-hex fingerprint', () => {
    expect(parseFence(null)).to.deep.equal({ state: 'absent' });
    expect(parseFence(JSON.stringify({ v: 1, fp: A }))).to.deep.equal({ state: 'ok', fp: A });
    expect(parseFence(JSON.stringify({ v: 1, fp: 'zz' })).state).to.equal('invalid');
  });

  it('keeps an expiring lease', async () => {
    const kv = new InMemoryKeyValueStore<string>();
    const saved = process.env.SECRET_KEY;
    process.env.SECRET_KEY = 'key-A-random-enough';
    try {
      const stop = keepKeyFenceLease((k, v, ttl) => kv.setWithExpiry(k, v, ttl), 'nodejs');
      await new Promise((r) => setTimeout(r, 10));
      stop();
      const keys = await kv.getAllKeys();
      expect(keys.some((k) => k.startsWith(`/services/keyFence/live/${A.slice(0, 8)}/nodejs-`))).to.equal(true);
      await kv.setWithExpiry('/services/keyFence/live/x/y', 'v', -1);
      expect(await kv.getKey('/services/keyFence/live/x/y')).to.equal(null);
    } finally {
      if (saved === undefined) delete process.env.SECRET_KEY;
      else process.env.SECRET_KEY = saved;
    }
  });

  describe('while SECRET_KEY is rotated (ADR-KEY-01)', () => {
    const names = ['SECRET_KEY', 'SECRET_KEY_FILE', 'SECRET_KEY_PREVIOUS', 'SECRET_KEY_NEXT'];
    let saved: Array<string | undefined>;
    beforeEach(() => {
      saved = names.map((name) => process.env[name]);
      names.forEach((name) => delete process.env[name]);
      resetKeyFenceMemory();
    });
    afterEach(() => {
      names.forEach((name, i) => {
        const value = saved[i];
        if (value === undefined) delete process.env[name];
        else process.env[name] = value;
      });
      resetKeyFenceMemory();
    });

    for (const other of ['SECRET_KEY_PREVIOUS', 'SECRET_KEY_NEXT']) {
      it(`a fence naming ${other} is accepted, a third key's is not`, async () => {
        process.env.SECRET_KEY = 'key-A-random-enough';
        process.env[other] = 'key-B-random-enough';
        expect(acceptedFingerprints()).to.deep.equal([A, B]);
        expect(await assertKeyFence(store(JSON.stringify({ v: 1, fp: B })))).to.have.property('key', FENCE_KEY);
        const third = fingerprintOfSecret('key-C-random-enough');
        expect(await outcome(assertKeyFence(store(JSON.stringify({ v: 1, fp: third }))))).to.be.instanceOf(KeyFenced);
      });
    }

    it('SECRET_KEY_FILE fences too: a key from a file is this process\'s key', async () => {
      const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'fence-')), 'key');
      fs.writeFileSync(file, 'key-A-random-enough\n', { mode: 0o400 });
      process.env.SECRET_KEY_FILE = file;
      expect(processFingerprint()).to.equal(A);
      expect(await outcome(assertKeyFence(store(JSON.stringify({ v: 1, fp: B }))))).to.be.instanceOf(KeyFenced);
    });
  });
});
