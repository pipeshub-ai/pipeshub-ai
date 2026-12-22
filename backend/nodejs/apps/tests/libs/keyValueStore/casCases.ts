import { expect } from 'chai';
import type { DistributedKeyValueStore } from '../../../src/libs/keyValueStore/keyValueStore';

/**
 * The key fence's store contract (Python: tests/integration/kv/cas_cases.py has the same case): with
 * `guard = {key, value}` a compare-and-set or compare-and-delete lands only while the guard key holds exactly that
 * value, compared by the backend in the same operation as the write (a Lua script, an etcd transaction, one SQL
 * statement). A changed or missing guard key stops it, and nothing is written.
 */
export const checkAGuardedWriteNeedsTheGuardInTheSameOperation = async (
  store: DistributedKeyValueStore<string>,
  key: string,
  guardKey: string,
): Promise<void> => {
  expect(await store.compareAndSet(guardKey, null, '{"fp":"A"}')).to.equal(true);
  const guard = { key: guardKey, value: '{"fp":"A"}' };

  expect(await store.compareAndSet(key, null, 'n1', guard)).to.equal(true); // absent -> created under the guard
  expect(await store.compareAndSet(key, 'n1', 'n2', guard)).to.equal(true);

  expect(await store.compareAndSet(guardKey, '{"fp":"A"}', '{"fp":"B"}')).to.equal(true); // the fence moves
  expect(await store.compareAndSet(key, 'n2', 'n3', guard)).to.equal(false);
  expect(await store.compareAndDelete(key, 'n2', guard)).to.equal(false);
  expect(await store.compareAndSet(`${key}-new`, null, 'n1', guard)).to.equal(false);
  expect(await store.getKey(key)).to.equal('n2');
  expect(await store.getKey(`${key}-new`)).to.equal(null);

  const moved = { key: guardKey, value: '{"fp":"B"}' };
  expect(await store.compareAndDelete(key, 'stale', moved)).to.equal(false); // the value compare still applies
  expect(await store.compareAndDelete(key, 'n2', moved)).to.equal(true); // the current guard works
  expect(await store.getKey(key)).to.equal(null);
  expect(await store.compareAndDelete(key, 'n2', moved)).to.equal(false); // nothing left to delete

  expect(await store.compareAndDelete(guardKey, '{"fp":"B"}')).to.equal(true); // no guard key at all: refused
  expect(await store.compareAndSet(key, null, 'n4', moved)).to.equal(false);
  expect(await store.getKey(key)).to.equal(null);
};
