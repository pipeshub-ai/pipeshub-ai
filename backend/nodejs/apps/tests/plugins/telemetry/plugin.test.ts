import { expect } from 'chai';
import sinon from 'sinon';
import { emitPlatformEvent } from '../../../src/libs/platform-events';
import { PluginHost } from '../../../src/libs/plugins';
import { KeyValueStoreService } from '../../../src/libs/services/keyValueStore.service';
import * as cmConfig from '../../../src/modules/configuration_manager/config/config';
import telemetryPlugin from '../../../src/plugins/telemetry';
import { eventBuffer } from '../../../src/plugins/telemetry/event-buffer';
import * as flag from '../../../src/plugins/telemetry/flag';
import * as refresh from '../../../src/plugins/telemetry/metrics.refresh.service';

describe('telemetry plug-in lifecycle', () => {
  let host: PluginHost;
  let kv: { get: sinon.SinonStub; watchKey: sinon.SinonStub };
  const saved = process.env.TELEMETRY_COLLECTION_FLAG;

  beforeEach(() => {
    host = new PluginHost();
    eventBuffer.drain();
    sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns({} as never);
    kv = { get: sinon.stub().resolves(null), watchKey: sinon.stub().resolves() };
    sinon.stub(KeyValueStoreService, 'getInstance').returns(kv as never);
  });
  afterEach(() => {
    host.reset();
    sinon.restore();
    eventBuffer.drain();
    if (saved === undefined) delete process.env.TELEMETRY_COLLECTION_FLAG;
    else process.env.TELEMETRY_COLLECTION_FLAG = saved;
  });

  it('is named telemetry and loads cleanly', async () => {
    const report = await host.load([telemetryPlugin]);
    expect(report).to.deep.equal({ loaded: ['telemetry'], failed: [] });
  });

  it('installs one HTTP middleware and says collection is active', async () => {
    await host.load([telemetryPlugin]);
    expect(host.httpMiddlewares()).to.have.length(1);
    expect(host.getCapability('data-collection')?.isActive()).to.equal(true);
  });

  it('starts the org and install refreshes on start, not on register', async () => {
    const startRefresh = sinon.stub(refresh, 'startOrgMetricsRefresh');
    const startInstall = sinon.stub(refresh, 'startInstallMetricsRefresh');
    await host.load([telemetryPlugin]);
    expect(startRefresh.called).to.equal(false);
    expect(startInstall.called).to.equal(false);
    expect(await host.start()).to.deep.equal([]);
    expect(startRefresh.calledOnce).to.equal(true);
    expect(startInstall.calledOnce).to.equal(true);
    expect(startInstall.firstCall.args[0]).to.equal(kv);
  });

  it('without a push plug-in, applies the stored Data Collection setting on start and watches it', async () => {
    sinon.stub(refresh, 'startOrgMetricsRefresh');
    sinon.stub(refresh, 'startInstallMetricsRefresh');
    // The process-wide consent is not this test's to change.
    const consent = sinon.stub(flag, 'setCollectionConsent');
    await host.load([telemetryPlugin]);
    expect(kv.get.called).to.equal(false);
    expect(await host.start()).to.deep.equal([]);
    await new Promise((resolve) => setImmediate(resolve));
    expect(consent.calledOnce).to.equal(true);
    expect(kv.get.calledOnceWith('/services/metricsCollection')).to.equal(true);
    expect(kv.watchKey.calledOnceWith('/services/metricsCollection')).to.equal(true);
  });

  it('stops both refreshes on shutdown', async () => {
    const orgTimer = setInterval(() => undefined, 60_000);
    const installTimer = setInterval(() => undefined, 60_000);
    const cleared = sinon.spy(global, 'clearInterval');
    sinon.stub(refresh, 'startOrgMetricsRefresh').returns(orgTimer);
    sinon.stub(refresh, 'startInstallMetricsRefresh').returns(installTimer);
    await host.load([telemetryPlugin]);
    await host.start();
    expect(await host.shutdown()).to.deep.equal([]);
    expect(cleared.calledWith(orgTimer)).to.equal(true);
    expect(cleared.calledWith(installTimer)).to.equal(true);
  });


  it('does nothing but report itself inactive when the flag is off', async () => {
    process.env.TELEMETRY_COLLECTION_FLAG = 'false';
    const start = sinon.stub(refresh, 'startInstallMetricsRefresh');
    await host.load([telemetryPlugin]);
    await host.start();
    emitPlatformEvent('user.signed_in', { firstSignIn: true, authMethod: 'password' });
    expect(host.httpMiddlewares()).to.have.length(0);
    expect(start.called).to.equal(false);
    expect(eventBuffer.size()).to.equal(0);
    expect(host.getCapability('data-collection')?.isActive()).to.equal(false);
    expect(await host.shutdown()).to.deep.equal([]);
  });
});
