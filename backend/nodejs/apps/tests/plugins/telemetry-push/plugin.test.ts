import { expect } from 'chai';
import sinon from 'sinon';
import { COLLECTION_NEEDS_CONSENT } from '../../../src/edition';
import { emitPlatformEvent } from '../../../src/libs/platform-events';
import { PluginHost } from '../../../src/libs/plugins';
import * as capabilities from '../../../src/libs/plugins/capabilities';
import { KeyValueStoreService } from '../../../src/libs/services/keyValueStore.service';
import * as cmConfig from '../../../src/modules/configuration_manager/config/config';
import { plugins } from '../../../src/plugins.generated';
import telemetryPlugin from '../../../src/plugins/telemetry';
import { eventBuffer } from '../../../src/plugins/telemetry/event-buffer';
import { setCollectionConsent } from '../../../src/plugins/telemetry/flag';
import { metricsBackend } from '../../../src/plugins/telemetry/metrics-backend';
import * as refresh from '../../../src/plugins/telemetry/metrics.refresh.service';
import telemetryPushPlugin from '../../../src/plugins/telemetry-push';
import * as service from '../../../src/plugins/telemetry-push/telemetry.service';

describe('telemetry-push plug-in lifecycle', () => {
  let host: PluginHost;
  const saved = process.env.TELEMETRY_COLLECTION_FLAG;

  beforeEach(() => {
    host = new PluginHost();
    // The plug-ins ask the process's host; this test's host stands in for it.
    sinon.stub(capabilities, 'getCapability').callsFake((name) => host.getCapability(name) as never);
    sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns({} as never);
    sinon.stub(KeyValueStoreService, 'getInstance').returns({ kv: true } as never);
    sinon.stub(refresh, 'startOrgMetricsRefresh');
    sinon.stub(refresh, 'startInstallMetricsRefresh');
  });
  afterEach(() => {
    host.reset();
    sinon.restore();
    eventBuffer.drain();
    // An opt-out event withdraws the process-wide consent; give it back.
    setCollectionConsent(true);
    if (saved === undefined) delete process.env.TELEMETRY_COLLECTION_FLAG;
    else process.env.TELEMETRY_COLLECTION_FLAG = saved;
  });

  it('is named telemetry-push and loads cleanly after the telemetry plug-in', async () => {
    const report = await host.load([telemetryPlugin, telemetryPushPlugin]);
    expect(report).to.deep.equal({ loaded: ['telemetry', 'telemetry-push'], failed: [] });
  });

  it('starts the push service on start, not on register', async () => {
    const start = sinon.stub(service, 'startTelemetry');
    await host.load([telemetryPlugin, telemetryPushPlugin]);
    expect(start.called).to.equal(false);
    expect(await host.start()).to.deep.equal([]);
    expect(start.calledOnceWithExactly({ kv: true } as never)).to.equal(true);
  });

  it('leaves the stored Data Collection setting to the push loop', async () => {
    sinon.stub(service, 'startTelemetry');
    await host.load([telemetryPlugin, telemetryPushPlugin]);
    expect(host.getCapability('usage-push')).to.deep.equal({ appliesStoredSetting: true });
    // The store stub has no watchKey: a second watcher would fail the start.
    expect(await host.start()).to.deep.equal([]);
  });

  it('shuts the push service down on shutdown', async () => {
    sinon.stub(service, 'startTelemetry');
    const shutdown = sinon.stub().resolves();
    sinon.stub(service.TelemetryService, 'current').returns({ shutdown } as never);
    await host.load([telemetryPlugin, telemetryPushPlugin]);
    await host.start();
    expect(await host.shutdown()).to.deep.equal([]);
    expect(shutdown.calledOnce).to.equal(true);
  });

  it('acts on an organisation switching collection off, and not on switching it on', async () => {
    const flush = sinon.stub().resolves();
    const discardCollected = sinon.stub();
    sinon
      .stub(service.TelemetryService, 'current')
      .returns({ flush, discardCollected } as never);
    const reset = sinon.spy(metricsBackend, 'reset');
    await host.load([telemetryPlugin, telemetryPushPlugin]);
    emitPlatformEvent('org.data_collection_setting.changed', { orgId: 'o', enabled: true });
    expect(flush.called || discardCollected.called).to.equal(false);
    emitPlatformEvent('org.data_collection_setting.changed', { orgId: 'o', enabled: false });
    if (COLLECTION_NEEDS_CONSENT) {
      // Nothing is sent: the telemetry plug-in drops what was gathered, then the push drops what it holds.
      expect(flush.called).to.equal(false);
      expect(reset.calledBefore(discardCollected)).to.equal(true);
      expect(discardCollected.calledOnce).to.equal(true);
    } else {
      // The opt-out itself is shipped.
      expect(flush.calledOnce).to.equal(true);
      expect(discardCollected.called).to.equal(false);
    }
  });

  it('does nothing when the flag is off', async () => {
    process.env.TELEMETRY_COLLECTION_FLAG = 'false';
    const start = sinon.stub(service, 'startTelemetry');
    const current = sinon.stub(service.TelemetryService, 'current');
    await host.load([telemetryPlugin, telemetryPushPlugin]);
    await host.start();
    emitPlatformEvent('org.data_collection_setting.changed', { orgId: 'o', enabled: false });
    expect(start.called).to.equal(false);
    expect(current.called).to.equal(false);
    expect(await host.shutdown()).to.deep.equal([]);
  });

  it('is listed after the telemetry plug-in whenever a build has it', () => {
    const names = plugins.map((plugin) => plugin.name);
    if (!names.includes('telemetry-push')) return;
    expect(names.indexOf('telemetry')).to.be.lessThan(names.indexOf('telemetry-push'));
  });
});

describe('TelemetryService.shutdown', () => {
  const make = (enabled: boolean): { svc: any; flush: sinon.SinonStub } => {
    const svc: any = Object.create(service.TelemetryService.prototype);
    svc.pushInterval = setInterval(() => undefined, 60_000);
    svc.enableMetricCollection = enabled;
    svc.inFlight = new Set<AbortController>();
    const flush = sinon.stub(svc, 'flush').resolves();
    return { svc, flush };
  };
  afterEach(() => sinon.restore());

  it('stops the push loop and ships what is buffered while the install consents', async () => {
    const { svc, flush } = make(true);
    await svc.shutdown();
    expect(svc.pushInterval).to.equal(null);
    expect(flush.calledOnce).to.equal(true);
  });

  it('sends nothing on the way out when the install has opted out', async () => {
    const { svc, flush } = make(false);
    await svc.shutdown();
    expect(svc.pushInterval).to.equal(null);
    expect(flush.called).to.equal(false);
  });
});
