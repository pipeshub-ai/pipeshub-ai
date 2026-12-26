import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import fs from 'fs';
import os from 'os';
import path from 'path';

import { Application } from '../../../src/app';
import {
  claimEmptyStart,
  emptyStartCode,
  OTHER_START_WAIT,
} from '../../../src/libs/config/empty-redis-guard';
import * as organisationsModule from '../../../src/libs/config/organisations';
import { KVStoreMigrationService } from '../../../src/libs/keyValueStore/migration/kvStoreMigration.service';
import { KeyValueStoreService } from '../../../src/libs/services/keyValueStore.service';
import * as cmConfigModule from '../../../src/modules/configuration_manager/config/config';
import { envGuard } from '../../helpers/env-guard';

// the start of an install the record says is on etcd, against an etcd and a Redis that agree and both lack the entry
describe('libs/config/empty-redis-guard at the hand-over from etcd', () => {
  const env = envGuard();
  let dir: string;
  let settings: {
    connect: () => Promise<void>;
    get: (key: string) => Promise<string | null>;
    listKeysInDirectory: () => Promise<string[]>;
  };
  const record = () => path.join(dir, 'stores.record');

  beforeEach(() => {
    env.snapshot();
    dir = fs.mkdtempSync(path.join(os.tmpdir(), 'kv-handover-'));
    Object.assign(process.env, {
      PIPESHUB_DATA_DIR: dir,
      KV_STORE_TYPE: 'redis',
      ETCD_URL: 'http://etcd:2379',
    });
    delete process.env.PIPESHUB_STORES_CHANGE;
    delete process.env.REDIS_KEY_NAMESPACE;
    fs.writeFileSync(record(), 'format=1\nkey-value=etcd\n');

    sinon.stub(cmConfigModule, 'loadConfigurationManagerConfig').returns({
      storeType: 'redis',
      storeConfig: { host: 'etcd', port: 2379 },
      redisConfig: { host: 'redis', port: 6379 },
    } as never);
    sinon
      .stub(Application.prototype as never, 'startupRedisProvider' as never)
      .resolves(undefined as never);
    settings = {
      connect: async () => {},
      get: async () => null as string | null,
      listKeysInDirectory: async () => [] as string[],
    };
    sinon.stub(KeyValueStoreService, 'getInstance').returns(settings as never);
    sinon.stub(organisationsModule, 'countLiveOrganisations').resolves(1);
    const migration = KVStoreMigrationService.prototype;
    sinon.stub(migration, 'isCopyUnfinished').resolves(false);
    sinon.stub(migration, 'isMigrationCompleted').resolves(true);
    sinon.stub(migration, 'differencesFromEtcd').resolves([]);
    sinon.stub(migration, 'isEtcdAvailable').resolves(true);
    sinon.stub(migration, 'migrate').resolves({
      success: true,
      migratedKeys: [],
      failedKeys: [],
      skippedKeys: [],
    });
  });

  afterEach(() => {
    sinon.restore();
    env.restore();
    fs.rmSync(dir, { recursive: true, force: true });
  });

  it('waits for a replica that used the same code, rather than refuse', async () => {
    process.env.PIPESHUB_STORES_CHANGE = emptyStartCode(process.env);
    claimEmptyStart(process.env);
    fs.writeFileSync(record(), 'format=1\nkey-value=redis\n');
    sinon.stub(OTHER_START_WAIT, 'ms').value(1);
    let reads = 0;
    settings.get = async (key: string) =>
      key === '/services/secretKeys' && ++reads > 3 ? 'theirs' : null;

    await new Application().preInitMigration();
  });

  it('notes the recovery records on a start that finds the entry, also after the copy brought it', async () => {
    let copied = false;
    const written: string[] = [];
    settings.get = async (key: string) =>
      copied && key === '/services/secretKeys' ? 'theirs' : null;
    Object.assign(settings, {
      set: async (key: string) => void written.push(key),
    });
    (KVStoreMigrationService.prototype.migrate as sinon.SinonStub).callsFake(
      async () => {
        copied = true;
        return {
          success: true,
          migratedKeys: ['/services/secretKeys'],
          failedKeys: [],
          skippedKeys: [],
        };
      },
    );
    (
      KVStoreMigrationService.prototype.isMigrationCompleted as sinon.SinonStub
    ).resolves(false);

    await new Application().preInitMigration().catch(() => undefined);

    expect(written).to.deep.equal(['/recovery/usedRegeneration']);
  });

  it('waits where the code is used by another replica after it looked', async () => {
    process.env.PIPESHUB_STORES_CHANGE = emptyStartCode(process.env);
    fs.writeFileSync(record(), 'format=1\nkey-value=redis\n');
    sinon.stub(OTHER_START_WAIT, 'ms').value(1);
    let reads = 0;
    settings.get = async (key: string) => {
      if (key !== '/services/secretKeys') return null;
      if (++reads === 1) claimEmptyStart(process.env);
      return reads > 3 ? 'theirs' : null;
    };

    await new Application().preInitMigration();
  });

  it('leaves the record on etcd, so that the entry can still be copied once etcd has it', async () => {
    const message = await new Application().preInitMigration().then(
      () => '',
      (error: Error) => error.message,
    );

    expect(message).to.contain('holds none of its settings');
    expect(fs.readFileSync(record(), 'utf8')).to.equal(
      'format=1\nkey-value=etcd\n',
    );
  });
});
