/**
 * A platform settings save keeps every stored field the request does not carry (softDeletePurge, dataRetention);
 * `dataRetention` in the body replaces the stored value as a whole (its `tasks` merge by task name) and is
 * validated against its bounds.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import * as cmConfig from '../../../src/modules/configuration_manager/config/config';
import * as encryptorModule from '../../../src/libs/encryptor/encryptor';
import {
  platformSettingsOf,
  savePlatformSettings,
} from '../../../src/modules/configuration_manager/utils/util';
import {
  dataRetentionSchema,
  platformSettingsSchema,
} from '../../../src/modules/configuration_manager/validator/validators';

class CasStore {
  value: string | null = null;

  async get<T>(): Promise<T | null> {
    return this.value as T | null;
  }

  async compareAndSet<T>(_key: string, expected: T | null, next: T): Promise<boolean> {
    if (this.value !== expected) return false;
    this.value = next as unknown as string;
    return true;
  }

  document(): Record<string, unknown> {
    return this.value === null ? {} : JSON.parse(this.value.replace('encrypted:', ''));
  }

  store(document: Record<string, unknown>): void {
    this.value = `encrypted:${JSON.stringify(document)}`;
  }
}

describe('platform settings save merges into the stored settings', () => {
  let kv: CasStore;
  beforeEach(() => {
    kv = new CasStore();
    sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns({ algorithm: 'aes-256-gcm', secretKey: 'a'.repeat(64) } as never);
    sinon.stub(encryptorModule.EncryptionService, 'getInstance').returns({
      encrypt: (value: string) => `encrypted:${value}`,
      decrypt: (value: string) => value.replace('encrypted:', ''),
    } as never);
  });
  afterEach(() => sinon.restore());

  const softDeletePurge = { enabled: true, minAgeDays: 3 };

  it('keeps softDeletePurge and dataRetention when the body carries neither', async () => {
    kv.store({ featureFlags: {}, softDeletePurge, dataRetention: { userActivitiesDays: 200 } });
    await savePlatformSettings(kv as never, { fileUploadMaxSizeBytes: 1024, featureFlags: {} });
    expect(kv.document()).to.deep.include({ softDeletePurge, dataRetention: { userActivitiesDays: 200 }, fileUploadMaxSizeBytes: 1024 });
  });

  it('replaces the stored dataRetention as a whole when the body carries it', async () => {
    kv.store({ softDeletePurge, dataRetention: { userActivitiesDays: 200, mailLogDays: 30 } });
    const settings = await savePlatformSettings(kv as never, { dataRetention: { tasks: { heartbeat: { dryRun: true } } } });
    expect(kv.document().dataRetention).to.deep.equal({ tasks: { heartbeat: { dryRun: true } } });
    expect(kv.document().softDeletePurge).to.deep.equal(softDeletePurge);
    expect(settings.dataRetention).to.deep.include({ userActivitiesDays: 180, mailLogDays: 90, tasks: { heartbeat: { dryRun: true } } });
  });

  it('keeps the stored task switches when the body sends dataRetention without tasks', async () => {
    kv.store({ dataRetention: { mailLogDays: 30, tasks: { mailLog: { enabled: false } } } });
    await savePlatformSettings(kv as never, { dataRetention: { mailLogDays: 60 } });
    expect(kv.document().dataRetention).to.deep.equal({ mailLogDays: 60, tasks: { mailLog: { enabled: false } } });
  });

  it("saving one task's dryRun keeps another task's stored override; a task sent as {} is back on its defaults", async () => {
    kv.store({ dataRetention: { tasks: { orphanGraphNodes: { dryRun: true }, mailLog: { enabled: false } } } });
    await savePlatformSettings(kv as never, { dataRetention: { tasks: { orphanCodeBlocks: { dryRun: false }, mailLog: {} } } });
    expect(kv.document().dataRetention).to.deep.equal({
      tasks: { orphanGraphNodes: { dryRun: true }, orphanCodeBlocks: { dryRun: false }, mailLog: {} },
    });
  });

  it('readers see every retention key with its default filled in', () => {
    expect(platformSettingsOf({ dataRetention: { userActivitiesDays: 200 } }).dataRetention).to.deep.include({
      userActivitiesDays: 200,
      softDeleteGraceDays: 30,
      fileVersionsKeep: 10,
      tasks: {},
    });
  });
});

describe('dataRetention validation', () => {
  const body = (dataRetention: unknown) => platformSettingsSchema.safeParse({ body: { dataRetention } });

  it('accepts values within the bounds and task switches', () => {
    expect(body({ userActivitiesDays: 200, tasks: { heartbeat: { dryRun: true, enabled: false } } }).success).to.equal(true);
    expect(platformSettingsSchema.safeParse({ body: {} }).success).to.equal(true);
  });

  it('refuses a value below its floor, naming the field', () => {
    const r = body({ userActivitiesDays: 5 });
    expect(r.success).to.equal(false);
    expect(JSON.stringify(r.error?.issues)).to.contain('userActivitiesDays');
  });

  it('refuses unknown keys, fractions, bad task names and unknown task switches', () => {
    expect(body({ foo: 1 }).success).to.equal(false);
    expect(body({ mailLogDays: 1.5 }).success).to.equal(false);
    expect(body({ tasks: { Bad_Name: { dryRun: true } } }).success).to.equal(false);
    expect(body({ tasks: { heartbeat: { now: true } } }).success).to.equal(false);
  });

  it('keeps edition-only keys out of the shared schema', () => {
    expect(dataRetentionSchema.safeParse({ aiUsageLedgerDays: 400 }).success).to.equal(false);
  });
});
