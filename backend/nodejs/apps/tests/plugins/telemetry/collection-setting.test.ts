import { expect } from 'chai';
import sinon from 'sinon';
import * as flagModule from '../../../src/plugins/telemetry/flag';
import { applyStoredCollectionSetting } from '../../../src/plugins/telemetry/collection-setting';
import { METRICS_CONSENT_DEFAULT } from '../../../src/edition';
import type { KeyValueStoreService } from '../../../src/libs/services/keyValueStore.service';

const kvReturning = (get: () => Promise<string | null>): KeyValueStoreService =>
  ({ get }) as unknown as KeyValueStoreService;

describe('The stored Data Collection setting, without a push plug-in', () => {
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
});
