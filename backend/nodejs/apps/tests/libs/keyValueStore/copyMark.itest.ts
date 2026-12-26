/// <reference types="mocha" />
import 'reflect-metadata';
import { expect } from 'chai';
import { randomBytes } from 'node:crypto';
import { Redis } from 'ioredis';
import { SET_COPYING } from '../../../src/libs/keyValueStore/migration/kvStoreMigration.service';

/**
 * The script that writes the mark of an etcd copy, on a real Redis: the unit tests' fakes only imitate it. Run with
 * `npm run test:kv-cas`; it fails, not skips, without Redis (KV_IT_REDIS_HOST/PORT, 127.0.0.1:6389).
 */
describe('the mark of an etcd copy, on a real Redis', () => {
  const key = `copy-mark-it:${randomBytes(6).toString('hex')}`;
  let redis: Redis;

  before(() => {
    redis = new Redis({
      host: process.env.KV_IT_REDIS_HOST ?? '127.0.0.1',
      port: Number(process.env.KV_IT_REDIS_PORT ?? 6389),
      maxRetriesPerRequest: 1,
    });
  });
  afterEach(async () => {
    await redis.del(key);
  });
  after(async () => {
    await redis.quit();
  });

  const mark = () => redis.eval(SET_COPYING, 1, key);

  it('writes copying where there is no flag, and again over it', async () => {
    expect([await mark(), await redis.get(key)]).to.deep.equal([1, 'copying']);
    expect([await mark(), await redis.get(key)]).to.deep.equal([1, 'copying']);
  });

  it('never replaces true', async () => {
    await redis.set(key, 'true');
    expect([await mark(), await redis.get(key)]).to.deep.equal([0, 'true']);
  });

  it('writes copying over any other value', async () => {
    await redis.set(key, 'false');
    expect([await mark(), await redis.get(key)]).to.deep.equal([1, 'copying']);
  });
});
