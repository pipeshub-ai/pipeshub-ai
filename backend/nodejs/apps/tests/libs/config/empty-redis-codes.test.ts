import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import fs from 'fs';
import os from 'os';
import path from 'path';

import { Application } from '../../../src/app';
import {
  appStart,
  claimEmptyStart,
  emptyStartCode,
  OTHER_START_WAIT,
} from '../../../src/libs/config/empty-redis-guard';
import * as organisationsModule from '../../../src/libs/config/organisations';
import { pendingMoveCode } from '../../../src/libs/config/store-record';
import { EncryptionService } from '../../../src/libs/encryptor/encryptor';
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
    (
      sinon.stub(
        Application.prototype as never,
        'startupRedisProvider' as never,
      ) as sinon.SinonStub
    ).resolves();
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

  // only the app's start takes a code, so that no other process leaves a code used and the copy flag unset
  for (const [where, subdir] of [
    ['a data directory', '.'],
    ['no data directory', 'absent'],
  ] as const)
    it(`takes no code while loading, the entry gone since the start looked, with ${where}`, async () => {
      process.env.PIPESHUB_DATA_DIR = path.join(dir, subdir);
      const code = emptyStartCode(process.env);
      process.env.PIPESHUB_STORES_CHANGE = code;
      entry = 'there';
      await new Application().preInitMigration();
      entry = null;

      const message = await said(ConfigService.getInstance().getJwtSecret());

      expect(message).to.contain(`PIPESHUB_STORES_CHANGE=${code}`);
      expect(entry).to.equal(null);
      expect(emptyStartCode(process.env)).to.equal(code);
      expect(await start()).to.equal('');
      expect(entry).to.be.a('string');
    });

  it('asks again where the entry goes after a start that accepted the move', async () => {
    fs.writeFileSync(
      path.join(dir, 'stores.record'),
      'format=1\nkey-value=etcd\n',
    );
    const code = pendingMoveCode(process.env);
    process.env.PIPESHUB_STORES_CHANGE = code;
    entry = 'there';
    await new Application().preInitMigration();
    entry = null;

    const message = await said(ConfigService.getInstance().getJwtSecret());

    expect(message).to.contain(`PIPESHUB_STORES_CHANGE=${code}`);
    expect(entry).to.equal(null);
    expect(await start()).to.equal('');
    expect(entry).to.be.a('string');
  });

  it('gives a start nothing where another one uses the code first', async () => {
    const code = emptyStartCode(process.env);
    process.env.PIPESHUB_STORES_CHANGE = code;
    const flag = KVStoreMigrationService.prototype
      .markCompleted as unknown as sinon.SinonStub;
    // the other start uses the code after this one has looked at it
    (organisationsModule.countLiveOrganisations as sinon.SinonStub).resolves(1);
    let reads = 0;
    const store = KeyValueStoreService.getInstance({} as never);
    const get = store.get.bind(store);
    sinon.stub(store, 'get').callsFake(async (key: string) => {
      if (key === '/services/secretKeys' && ++reads === 2)
        claimEmptyStart({ ...process.env });
      return get(key) as never;
    });

    const message = await start();

    expect(reads).to.be.greaterThan(1);
    expect(flag.called).to.equal(false);
    expect(entry).to.equal(null);
    expect(message).to.contain('was already used by a start');
  });

  it('has a tool wait for the start that has just used the code', async () => {
    process.env.PIPESHUB_STORES_CHANGE = emptyStartCode(process.env);
    claimEmptyStart({ ...process.env });
    const theirs = EncryptionService.getInstance(
      'aes-256-gcm',
      'ab'.repeat(32),
    ).encrypt(
      JSON.stringify({
        jwtSecret: 'theirs',
        scopedJwtSecret: 'theirs-scoped',
        cookieSecret: 'theirs-cookie',
      }),
    );
    let reads = 0;
    (KeyValueStoreService.getInstance as sinon.SinonStub).returns({
      get: async () => (++reads > 3 ? theirs : null),
    });

    expect(await ConfigService.getInstance().getJwtSecret()).to.equal('theirs');
  });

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
          // the record says etcd: an empty- code must not get round the move
          if (keyValue === 'etcd' && set === 'the empty- code') {
            expect(message).not.to.equal('');
            expect(entry).to.equal(null);
          }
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
