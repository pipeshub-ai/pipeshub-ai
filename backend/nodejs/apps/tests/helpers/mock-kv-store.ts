import sinon from 'sinon';

export interface MockKeyValueStoreService {
  connect: sinon.SinonStub;
  disconnect: sinon.SinonStub;
  isConnected: sinon.SinonStub;
  healthCheck: sinon.SinonStub;
  createKey: sinon.SinonStub;
  updateValue: sinon.SinonStub;
  getKey: sinon.SinonStub;
  deleteKey: sinon.SinonStub;
  getAllKeys: sinon.SinonStub;
  watchKey: sinon.SinonStub;
  listKeysInDirectory: sinon.SinonStub;
  compareAndSet: sinon.SinonStub;
  publishCacheInvalidation: sinon.SinonStub;
  get: sinon.SinonStub;
  set: sinon.SinonStub;
  delete: sinon.SinonStub;
}

export function createMockKeyValueStoreService(): MockKeyValueStoreService {
  return {
    connect: sinon.stub().resolves(),
    disconnect: sinon.stub().resolves(),
    isConnected: sinon.stub().returns(true),
    healthCheck: sinon.stub().resolves(true),
    createKey: sinon.stub().resolves(),
    updateValue: sinon.stub().resolves(),
    getKey: sinon.stub().resolves(null),
    deleteKey: sinon.stub().resolves(),
    getAllKeys: sinon.stub().resolves([]),
    watchKey: sinon.stub().resolves(),
    listKeysInDirectory: sinon.stub().resolves([]),
    compareAndSet: sinon.stub().resolves(true),
    publishCacheInvalidation: sinon.stub().resolves(),
    get: sinon.stub().resolves(null),
    set: sinon.stub().resolves(),
    delete: sinon.stub().resolves(),
  };
}

/**
 * Makes a key-value double behave like a store for the writes the code now makes through updateConfig: a successful
 * compareAndSet records the new value through the double's own set(), so a test that asserts "set was called with the
 * saved value" keeps its assertion. The compare itself is not modelled (it succeeds); tests of lost races stub
 * compareAndSet themselves.
 */
export function bridgeCas<T extends { set: sinon.SinonStub; compareAndSet?: sinon.SinonStub }>(kv: T): T {
  kv.compareAndSet = sinon.stub().callsFake(async (key: string, _expected: unknown, next: unknown) => {
    await kv.set(key, next);
    return true;
  });
  return kv;
}

/**
 * A compareAndSet for a double built from an object literal: it records the new value through the same object's set()
 * (so "set was called with the saved value" assertions keep holding) and succeeds. Use as `compareAndSet: casViaSet()`.
 */
export function casViaSet(): sinon.SinonStub {
  return sinon.stub().callsFake(async function (
    this: { set: (key: string, value: unknown) => Promise<unknown> },
    key: string,
    _expected: unknown,
    next: unknown,
  ) {
    await this.set(key, next);
    return true;
  });
}

/**
 * A get() answer for a double that returns one value whatever the key: the startup re-encryption's marker is absent
 * (it has not run), so a legacy plaintext value under /services/metricsCollection is still readable.
 */
export const flagAbsent =
  (value: unknown) =>
  async (key: string): Promise<unknown> =>
    key === '/migrations/legacy_plaintext_secret_reencrypt_v1' ? null : value;
