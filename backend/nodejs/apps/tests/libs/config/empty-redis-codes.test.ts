import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import fs from 'fs';
import os from 'os';
import path from 'path';

import { Application } from '../../../src/app';
import {
  appStart,
  emptyStartCode,
  OTHER_START_WAIT,
} from '../../../src/libs/config/empty-redis-guard';
import * as organisationsModule from '../../../src/libs/config/organisations';
import { KVStoreMigrationService } from '../../../src/libs/keyValueStore/migration/kvStoreMigration.service';
import { KeyValueStoreService } from '../../../src/libs/services/keyValueStore.service';
import { MongoService } from '../../../src/libs/services/mongo.service';
import * as redisFactory from '../../../src/libs/services/redis/connectionProviderFactory';
import * as cmConfigModule from '../../../src/modules/configuration_manager/config/config';
import { ConfigService } from '../../../src/modules/tokens_manager/services/cm.service';
import * as setPasswordLink from '../../../src/scripts/set-password-link';
import { envGuard } from '../../helpers/env-guard';

// Whatever the record says and whatever code is set, the code a refusal prints is one the next start accepts.
describe('libs/config/empty-redis-guard: the printed code, by record, code set and caller', () => {
  const env = envGuard();
  let dir: string;
  let entry: string | null;

  beforeEach(() => {
    env.snapshot();
    dir = fs.mkdtempSync(path.join(os.tmpdir(), 'kv-codes-'));
    Object.assign(process.env, {
      PIPESHUB_DATA_DIR: dir,
      KV_STORE_TYPE: 'redis',
      ETCD_URL: 'http://etcd:2379',
    });
    delete process.env.PIPESHUB_STORES_CHANGE;
    delete process.env.REDIS_KEY_NAMESPACE;
    entry = null;
    appStart.env = undefined;

    sinon.stub(cmConfigModule, 'loadConfigurationManagerConfig').returns({
      storeType: 'redis',
      storeConfig: { host: 'etcd', port: 2379 },
      redisConfig: { host: 'redis', port: 6379 },
      algorithm: 'aes-256-gcm',
      secretKey: 'ab'.repeat(32),
    } as never);
    sinon.stub(KeyValueStoreService, 'getInstance').returns({
      connect: async () => {},
      get: async (key: string) =>
        key === '/services/secretKeys' ? entry : null,
      compareAndSet: async (_key: string, _was: unknown, next: string) => {
        entry = next;
        return true;
      },
      listKeysInDirectory: async () => [],
    } as never);
    (ConfigService as unknown as { instance?: ConfigService }).instance =
      undefined;
    sinon.stub(organisationsModule, 'countLiveOrganisations').resolves(1);
    sinon.stub(OTHER_START_WAIT, 'ms').value(1);
    sinon.stub(redisFactory, 'getPreparedRedisProvider').resolves();
    // the script gets this far only where it was not refused
    sinon
      .stub(MongoService.prototype, 'initialize')
      .rejects(new Error('past the settings'));
    sinon
      .stub(Application.prototype as never, 'startupRedisProvider' as never)
      .resolves(undefined as never);
    const migration = KVStoreMigrationService.prototype;
    sinon.stub(migration, 'redisNames').returns({
      prefix: 'pipeshub:kv:',
      key: (name: string) => `pipeshub:kv:${name}`,
    } as never);
    sinon.stub(migration, 'markCompleted').resolves();
    sinon.stub(migration, 'isCopyUnfinished').resolves(false);
    sinon.stub(migration, 'isMigrationCompleted').resolves(true);
    sinon.stub(migration, 'differencesFromEtcd').resolves([]);
    sinon.stub(migration, 'isEtcdAvailable').resolves(true);
  });

  afterEach(() => {
    sinon.restore();
    env.restore();
    appStart.env = undefined;
    (ConfigService as unknown as { instance?: ConfigService }).instance =
      undefined;
    fs.rmSync(dir, { recursive: true, force: true });
  });

  const said = (work: Promise<unknown>): Promise<string> =>
    work.then(
      () => '',
      (error: Error) => error.message,
    );
  // each run of a caller is a process of its own
  const start = (): Promise<string> => {
    appStart.env = undefined;
    return said(
      new Application()
        .preInitMigration()
        .then(() => ConfigService.getInstance().getJwtSecret()),
    );
  };
  const script = (): Promise<string> => {
    appStart.env = undefined;
    return said(
      setPasswordLink.main(
        ['a@b.example'],
        () => {},
        () => {},
      ),
    );
  };

  const records = { none: null, redis: 'redis', etcd: 'etcd' };
  const codes = {
    'no code': () => undefined,
    'the empty- code': () => emptyStartCode(process.env),
    'a code of no use': () => 'move-0000000000',
  };
  for (const [record, keyValue] of Object.entries(records))
    for (const [set, code] of Object.entries(codes))
      for (const [who, caller] of Object.entries({ start, script }))
        it(`record ${record}, ${set}, ${who}`, async () => {
          if (keyValue)
            fs.writeFileSync(
              path.join(dir, 'stores.record'),
              `format=1\nkey-value=${keyValue}\n`,
            );
          const value = code();
          if (value) process.env.PIPESHUB_STORES_CHANGE = value;

          let message = await caller();
          if (who === 'script') {
            expect(message).to.contain('Start the app first');
            expect(entry).to.equal(null);
            message = await start();
          }
          if (message) {
            expect(entry).to.equal(null);
            const printed = /PIPESHUB_STORES_CHANGE=([a-z]+-[0-9a-f]{10})/.exec(
              message,
            )?.[1];
            expect(printed, message).to.be.a('string');
            process.env.PIPESHUB_STORES_CHANGE = printed;
            expect(await start()).to.equal('');
          }
          expect(entry).to.be.a('string');
        });
});
