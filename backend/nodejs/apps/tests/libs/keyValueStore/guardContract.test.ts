import { InMemoryKeyValueStore } from '../../../src/libs/keyValueStore/providers/InMemoryKeyValueStore';
import { checkAGuardedWriteNeedsTheGuardInTheSameOperation } from './casCases';

/** Redis, etcd and PostgreSQL run the same case against the real servers in cas.itest.ts (npm run test:kv-cas). */
describe('guarded compare-and-set on the in-memory store', () => {
  it('lands only while the guard key holds the guard value', async () => {
    await checkAGuardedWriteNeedsTheGuardInTheSameOperation(
      new InMemoryKeyValueStore<string>(),
      '/g/k',
      '/g/fence',
    );
  });
});
