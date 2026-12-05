/// <reference types="mocha" />
import 'reflect-metadata';
import { expect } from 'chai';
import * as cmController from '../../../src/modules/configuration_manager/controller/cm_controller';
import * as aiGatewayIdentity from '../../../src/modules/configuration_manager/controller/ai_gateway_identity.controller';
import {
  changedKeys,
  connectStore,
  forgetProcessSingletons,
  seed,
  sweepHandlers,
  unreadableWithRightKey,
} from './wrongKeyRestart.sweep';

/**
 * A restart with the wrong SECRET_KEY over a real Redis (KV_STORE_TYPE=redis, REDIS_HOST/PORT; by default the
 * service this job starts on 127.0.0.1:6389): every route handler that reads a stored secret answers 503 or 409, none
 * writes, and after a restart with the right key every value is intact. It fails, not skips, without Redis.
 */
describe('a restart with the wrong SECRET_KEY, over every configuration route', function () {
  this.timeout(600000);
  const env = { ...process.env };
  const RIGHT = 'wrong-key-restart-right-key';
  const WRONG = 'wrong-key-restart-other-key';

  before(() => {
    process.env.KV_STORE_TYPE = 'redis';
    process.env.REDIS_HOST = process.env.KV_IT_REDIS_HOST ?? process.env.REDIS_HOST ?? '127.0.0.1';
    process.env.REDIS_PORT = process.env.KV_IT_REDIS_PORT ?? process.env.REDIS_PORT ?? '6389';
    process.env.REDIS_KV_PREFIX = `wrong-key-it:${Date.now()}:`;
  });
  after(async () => {
    await forgetProcessSingletons();
    process.env = env;
  });

  it('refuses every read and write under the wrong key, and loses nothing', async () => {
    process.env.SECRET_KEY = RIGHT;
    await forgetProcessSingletons();
    const digests = await seed(await connectStore());
    expect(Object.keys(digests).length).to.be.greaterThan(20);

    process.env.SECRET_KEY = WRONG;
    await forgetProcessSingletons();
    const kv = await connectStore();
    const outcomes = await sweepHandlers(kv, { cm_controller: cmController, ai_gateway_identity: aiGatewayIdentity });
    const failures = outcomes.filter((o) => o.verdict === 'fail');
    expect(failures, JSON.stringify(failures, null, 1)).to.deep.equal([]);
    expect(outcomes.filter((o) => o.verdict === 'pass').length).to.be.greaterThan(30);
    expect(await changedKeys(kv, digests)).to.deep.equal([]);

    process.env.SECRET_KEY = RIGHT;
    await forgetProcessSingletons();
    const again = await connectStore();
    expect(await changedKeys(again, digests)).to.deep.equal([]);
    expect(await unreadableWithRightKey(again)).to.deep.equal([]);
  });
});
