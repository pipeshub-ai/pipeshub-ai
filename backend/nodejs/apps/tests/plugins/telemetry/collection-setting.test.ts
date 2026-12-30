import { expect } from 'chai';
import sinon from 'sinon';
import * as flagModule from '../../../src/plugins/telemetry/flag';
import {
  applyStoredCollectionSetting,
  watchStoredCollectionSetting,
} from '../../../src/plugins/telemetry/collection-setting';
import { SecretUnavailable } from '../../../src/libs/errors/encryption.errors';
import { METRICS_CONSENT_DEFAULT } from '../../../src/edition';
import type { KeyValueStoreService } from '../../../src/libs/services/keyValueStore.service';
import { configPaths } from '../../../src/modules/configuration_manager/paths/paths';
import type { Logger } from '../../../src/libs/services/logger.service';

// The setting is read through the cipher; the values below are plaintext, which is still read until the startup
// re-encryption's marker says it has run, so that marker is absent here.
const settingOnly =
  (get: () => Promise<string | null>) =>
  async (key: string): Promise<string | null> =>
    key === configPaths.metricsCollection ? get() : null;

const kvReturning = (get: () => Promise<string | null>): KeyValueStoreService =>
  ({ get: settingOnly(get) }) as unknown as KeyValueStoreService;

describe('The stored Data Collection setting, without a push plug-in', () => {
  const savedSecretKey = process.env.SECRET_KEY;
  before(() => {
    process.env.SECRET_KEY =
      savedSecretKey ?? 'b38198beda1f029bb69bcae4b605266eaff37f11f4192377c2e4b1bda4627edb';
  });
  after(() => {
    if (savedSecretKey === undefined) delete process.env.SECRET_KEY;
    else process.env.SECRET_KEY = savedSecretKey;
  });
  afterEach(() => sinon.restore());

  it('applies the stored switch as this process\'s consent', async () => {
    const consent = sinon.stub(flagModule, 'setCollectionConsent');
    await applyStoredCollectionSetting(
      kvReturning(async () => JSON.stringify({ enableMetricCollection: String(!METRICS_CONSENT_DEFAULT) })),
    );
    expect(consent.calledOnceWithExactly(!METRICS_CONSENT_DEFAULT)).to.equal(true);
  });

  it('takes the edition default when nothing is stored', async () => {
    const consent = sinon.stub(flagModule, 'setCollectionConsent');
    await applyStoredCollectionSetting(kvReturning(async () => null));
    expect(consent.calledOnceWithExactly(METRICS_CONSENT_DEFAULT)).to.equal(true);
  });

  it('a failed read throws and leaves the consent as it was', async () => {
    const consent = sinon.stub(flagModule, 'setCollectionConsent');
    let thrown: unknown;
    try {
      await applyStoredCollectionSetting(kvReturning(async () => Promise.reject(new Error('store down'))));
    } catch (e) {
      thrown = e;
    }
    expect(thrown).to.be.instanceOf(Error);
    expect(consent.called).to.equal(false);
  });

  for (const [what, stored] of [
    ['ciphertext no key here opens', `${'0a'.repeat(12)}:${'0b'.repeat(8)}:${'0c'.repeat(16)}`],
    ['a damaged value', '{"enableMetricCollection":'],
  ] as const) {
    it(`${what} throws and leaves the consent as it was, never the edition default`, async () => {
      const consent = sinon.stub(flagModule, 'setCollectionConsent');
      let thrown: unknown;
      try {
        await applyStoredCollectionSetting(kvReturning(async () => stored));
      } catch (e) {
        thrown = e;
      }
      expect(thrown).to.be.instanceOf(SecretUnavailable);
      expect(consent.called).to.equal(false);
    });
  }

  describe('watching it', () => {
    let clock: sinon.SinonFakeTimers;
    let timer: NodeJS.Timeout | undefined;
    beforeEach(() => {
      clock = sinon.useFakeTimers();
    });
    afterEach(() => {
      if (timer) clearInterval(timer);
      clock.restore();
    });

    const logger = () =>
      ({ warn: sinon.stub(), debug: sinon.stub() }) as unknown as Logger & {
        warn: sinon.SinonStub;
        debug: sinon.SinonStub;
      };

    it('re-reads it on a timer, so a change another process made is applied without a local write', async () => {
      let stored = String(METRICS_CONSENT_DEFAULT);
      const consent = sinon.stub(flagModule, 'setCollectionConsent');
      const kv = {
        get: settingOnly(async () => JSON.stringify({ enableMetricCollection: stored })),
        watchKey: async () => undefined,
      } as unknown as KeyValueStoreService;
      timer = watchStoredCollectionSetting(kv, logger(), 1_000);
      await clock.tickAsync(0);
      expect(consent.lastCall.args).to.deep.equal([METRICS_CONSENT_DEFAULT]);

      stored = String(!METRICS_CONSENT_DEFAULT);
      await clock.tickAsync(1_000);
      expect(consent.lastCall.args).to.deep.equal([!METRICS_CONSENT_DEFAULT]);
    });

    it('a read that completes after a newer one does not overwrite it', async () => {
      const consent = sinon.stub(flagModule, 'setCollectionConsent');
      const pending: ((value: string) => void)[] = [];
      const kv = {
        get: settingOnly(() => new Promise<string>((resolve) => pending.push(resolve))),
        watchKey: async () => undefined,
      } as unknown as KeyValueStoreService;
      timer = watchStoredCollectionSetting(kv, logger(), 1_000);
      await clock.tickAsync(1_000);
      expect(pending).to.have.length(2);
      const stored = (on: boolean) => JSON.stringify({ enableMetricCollection: String(on) });
      pending[1]!(stored(!METRICS_CONSENT_DEFAULT));
      await clock.tickAsync(0);
      pending[0]!(stored(METRICS_CONSENT_DEFAULT));
      await clock.tickAsync(0);
      expect(consent.callCount).to.equal(1);
      expect(consent.lastCall.args).to.deep.equal([!METRICS_CONSENT_DEFAULT]);
    });

    it('applies reads slower than the interval, in the order they complete', async () => {
      const consent = sinon.stub(flagModule, 'setCollectionConsent');
      const pending: ((value: string) => void)[] = [];
      const kv = {
        get: settingOnly(() => new Promise<string>((resolve) => pending.push(resolve))),
        watchKey: async () => undefined,
      } as unknown as KeyValueStoreService;
      timer = watchStoredCollectionSetting(kv, logger(), 1_000);
      await clock.tickAsync(2_000);
      expect(pending).to.have.length(3);
      const stored = (on: boolean) => JSON.stringify({ enableMetricCollection: String(on) });
      pending[0]!(stored(!METRICS_CONSENT_DEFAULT));
      await clock.tickAsync(0);
      expect(consent.lastCall.args).to.deep.equal([!METRICS_CONSENT_DEFAULT]);
      pending[1]!(stored(METRICS_CONSENT_DEFAULT));
      await clock.tickAsync(0);
      expect(consent.callCount).to.equal(2);
      expect(consent.lastCall.args).to.deep.equal([METRICS_CONSENT_DEFAULT]);
    });

    it('warns once per outage, without the error text, and again after a read succeeded', async () => {
      let down = true;
      sinon.stub(flagModule, 'setCollectionConsent');
      const kv = {
        get: async () => {
          if (down) throw new Error('store text');
          return null;
        },
        watchKey: async () => undefined,
      } as unknown as KeyValueStoreService;
      const log = logger();
      timer = watchStoredCollectionSetting(kv, log, 1_000);
      await clock.tickAsync(2_000);
      expect(log.warn.callCount).to.equal(1);
      expect(log.warn.firstCall.args).to.deep.equal([
        'telemetry.collection_setting.read_failed',
        { error_class: 'Error' },
      ]);
      expect(log.debug.callCount).to.equal(2);

      down = false;
      await clock.tickAsync(1_000);
      down = true;
      await clock.tickAsync(1_000);
      expect(log.warn.callCount).to.equal(2);
    });
  });
});
