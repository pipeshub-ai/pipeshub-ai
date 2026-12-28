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
    sinon.stub(KVStoreMigrationService.prototype, 'redisNames').returns({
      prefix: 'pipeshub:kv:',
      key: (name: string) => `pipeshub:kv:${name}`,
    } as never);
    (
      sinon.stub(
        Application.prototype as never,
        'startupRedisProvider' as never,
      ) as sinon.SinonStub
    ).resolves();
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

  it('prints another code for another Redis, and the same one where a default is written out', () => {
    delete process.env.REDIS_PORT;
    delete process.env.REDIS_MODE;
    const code = emptyStartCode(process.env);
    expect(
      emptyStartCode({
        ...process.env,
        REDIS_PORT: '6379',
        REDIS_MODE: 'standalone',
      }),
    ).to.equal(code);
    for (const other of [
      { REDIS_PORT: '6380' },
      { REDIS_HOST: 'another' },
      { REDIS_DB: '7' },
      { REDIS_CLUSTER_ENDPOINTS: 'a:1,b:2' },
      { REDIS_MODE: 'cluster' },
    ])
      expect(emptyStartCode({ ...process.env, ...other })).not.to.equal(code);
  });

  it('waits for a replica that used the same code, rather than refuse', async () => {
    process.env.PIPESHUB_STORES_CHANGE = emptyStartCode(process.env);
    claimEmptyStart({ ...process.env });
    fs.writeFileSync(record(), 'format=1\nkey-value=redis\n');
    sinon.stub(OTHER_START_WAIT, 'ms').value(1);
    let reads = 0;
    settings.get = async (key: string) =>
      key === '/services/secretKeys' && ++reads > 3 ? 'theirs' : null;

    await new Application().preInitMigration();
  });

  it('waits where the code is used by another replica after it looked', async () => {
    process.env.PIPESHUB_STORES_CHANGE = emptyStartCode(process.env);
    fs.writeFileSync(record(), 'format=1\nkey-value=redis\n');
    sinon.stub(OTHER_START_WAIT, 'ms').value(1);
    let reads = 0;
    settings.get = async (key: string) => {
      if (key !== '/services/secretKeys') return null;
      if (++reads === 1) claimEmptyStart({ ...process.env });
      return reads > 3 ? 'theirs' : null;
    };

    await new Application().preInitMigration();
  });

  it('leaves the record on etcd while Redis lacks the entry, also with no organisation', async () => {
    (organisationsModule.countLiveOrganisations as sinon.SinonStub).resolves(0);

    await new Application().preInitMigration();

    expect(fs.readFileSync(record(), 'utf8')).to.equal(
      'format=1\nkey-value=etcd\n',
    );
  });

  it('writes, claims and marks nothing where the edition stamp refuses this build', async () => {
    fs.writeFileSync(record(), 'format=1\nkey-value=redis\n');
    const code = emptyStartCode(process.env);
    process.env.PIPESHUB_STORES_CHANGE = code;
    const marked = sinon
      .stub(KVStoreMigrationService.prototype, 'markCompleted')
      .resolves();
    settings.get = async (key: string) =>
      key === '/system/dataEdition' ? 'another' : null;

    const message = await new Application().preInitMigration().then(
      () => '',
      (error: Error) => error.message,
    );

    expect(message).to.contain('this build is the');
    expect(marked.called).to.be.false;
    expect(emptyStartCode(process.env)).to.equal(code);
  });

  // a stop after the flag and before the claim would leave a code that still counts and an etcd never copied
  it('uses the code before it marks the copy done', async () => {
    fs.writeFileSync(record(), 'format=1\nkey-value=redis\n');
    const code = emptyStartCode(process.env);
    process.env.PIPESHUB_STORES_CHANGE = code;
    let used = false;
    sinon
      .stub(KVStoreMigrationService.prototype, 'markCompleted')
      .callsFake(async () => {
        used = emptyStartCode(process.env) !== code;
      });

    await new Application().preInitMigration();

    expect(used).to.be.true;
  });

  it('marks nothing where another replica has just used the code', async () => {
    fs.writeFileSync(record(), 'format=1\nkey-value=redis\n');
    process.env.PIPESHUB_STORES_CHANGE = emptyStartCode(process.env);
    const marked = sinon
      .stub(KVStoreMigrationService.prototype, 'markCompleted')
      .resolves();
    let reads = 0;
    settings.get = async (key: string) => {
      if (key !== '/services/secretKeys') return null;
      if (++reads === 1) claimEmptyStart({ ...process.env });
      return reads > 3 ? 'theirs' : null;
    };
    sinon.stub(OTHER_START_WAIT, 'ms').value(1);

    await new Application().preInitMigration();

    expect(marked.called).to.be.false;
  });

  it('names the move code, not an empty start, for a part copied from a recorded etcd', async () => {
    (
      KVStoreMigrationService.prototype.isCopyUnfinished as sinon.SinonStub
    ).resolves(true);

    const message = await new Application().preInitMigration().then(
      () => '',
      (error: Error) => error.message,
    );

    expect(message).to.match(/PIPESHUB_STORES_CHANGE=move-[0-9a-f]{10}/);
    expect(message).not.to.contain('empty-');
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
