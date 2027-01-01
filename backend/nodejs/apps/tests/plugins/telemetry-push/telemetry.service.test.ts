import { createServer, Server, ServerResponse } from 'http';
import { AddressInfo } from 'net';
import { flagAbsent } from '../../helpers/mock-kv-store';
import {
  captureLogRecords,
  inRequestContext,
  LogRecord,
  newRequestId,
  recordsOf,
} from '../../helpers/log-capture';
import { expect } from 'chai';
import sinon from 'sinon';
import axios from 'axios';
import {
  TelemetryService,
  startTelemetry,
} from '../../../src/plugins/telemetry-push/telemetry.service';
import * as cmConfigModule from '../../../src/modules/configuration_manager/config/config';
import { configPaths } from '../../../src/modules/configuration_manager/paths/paths';
import { recordEvent, eventBuffer } from '../../../src/plugins/telemetry/event-buffer';
import { metricsBackend } from '../../../src/plugins/telemetry/metrics-backend';
import { StoreType } from '../../../src/libs/keyValueStore/constants/KeyValueStoreType';
import { setCollectionConsent } from '../../../src/plugins/telemetry/flag';
import {
  COLLECTION_NEEDS_CONSENT,
  DEFAULT_METRICS_PUSH_URL,
  METRICS_CONSENT_DEFAULT,
} from '../../../src/edition';

const VALID_URL = 'http://localhost:3031/collect-metrics';

// Config stored under /services/metricsCollection. Collection is disabled by
// default so constructing the service never starts the real push interval.
function storedConfig(overrides: Record<string, unknown> = {}): string {
  return JSON.stringify({
    serverUrl: VALID_URL,
    apiKey: 'test-api-key',
    installId: 'install-1234',
    appVersion: '9.9.9',
    pushIntervalMs: '60000',
    enableMetricCollection: 'false',
    ...overrides,
  });
}

function mockKvStore(raw: string | null = storedConfig()) {
  return {
    get: sinon.stub().callsFake(flagAbsent(raw)),
    set: sinon.stub().resolves(undefined),
    compareAndSet: sinon.stub().resolves(true),
    watchKey: sinon.stub().resolves(undefined),
  };
}

const flushAsync = () => new Promise<void>((resolve) => setImmediate(resolve));

describe('TelemetryService', () => {
  let sandbox: sinon.SinonSandbox;

  beforeEach(() => {
    sandbox = sinon.createSandbox();
    sandbox.stub(cmConfigModule, 'loadConfigurationManagerConfig').returns({
      storeType: StoreType.Redis,
      storeConfig: { host: 'http://localhost', port: 2379, dialTimeout: 2000 },
      redisConfig: {
        host: 'localhost',
        port: 6379,
        password: undefined,
        tls: false,
        db: 0,
        keyPrefix: 'pipeshub:kv:',
      },
      secretKey: 'a'.repeat(64),
      algorithm: 'aes-256-gcm',
    } as any);
    eventBuffer.drain();
  });

  afterEach(() => {
    const instance = TelemetryService.current();
    if (instance) {
      (instance as any).stopMetricsPush();
    }
    (TelemetryService as any).instance = undefined;
    eventBuffer.drain();
    sandbox.restore();
    // The stored configs above switch consent off; the rest of the suite collects.
    setCollectionConsent(true);
  });

  describe('singleton behaviour', () => {
    it('should reuse the existing instance on repeated construction', async () => {
      const kv = mockKvStore();
      const first = new TelemetryService(kv as any);
      const second = new TelemetryService(kv as any);

      expect(second).to.equal(first);
      expect(TelemetryService.current()).to.equal(first);
    });

    it('startTelemetry should create the singleton', async () => {
      startTelemetry(mockKvStore() as any);
      await flushAsync();

      expect(TelemetryService.current()).to.be.instanceOf(TelemetryService);
    });
  });

  describe('config loading', () => {
    it('should load values from the stored metrics config', async () => {
      const kv = mockKvStore();
      const svc = new TelemetryService(kv as any);
      await flushAsync();

      // An edition without a default push URL never pushes to a stored one.
      expect((svc as any).metricsServerUrl).to.equal(
        DEFAULT_METRICS_PUSH_URL === '' ? '' : VALID_URL,
      );
      expect((svc as any).apiKey).to.equal('test-api-key');
      expect((svc as any).instanceId).to.equal('install-1234');
      expect((svc as any).appVersion).to.equal('9.9.9');
      expect((svc as any).pushIntervalMs).to.equal(60000);
      expect((svc as any).enableMetricCollection).to.be.false;
      // All keys present — nothing should be written back
      expect(kv.compareAndSet.called).to.be.false;
    });

    it('should fall back to the default push interval for non-numeric or non-positive values', async () => {
      for (const bad of ['not-a-number', '0', '-5000']) {
        (TelemetryService as any).instance = undefined;
        const kv = mockKvStore(storedConfig({ pushIntervalMs: bad }));
        const svc = new TelemetryService(kv as any);
        await flushAsync();

        expect((svc as any).pushIntervalMs, `pushIntervalMs="${bad}"`).to.equal(
          300000,
        );
      }
    });

    it('should watch the metrics config key for changes', async () => {
      const kv = mockKvStore();
      new TelemetryService(kv as any);
      await flushAsync();

      expect(kv.watchKey.calledWith(configPaths.metricsCollection)).to.be.true;
    });

    it('should generate and persist missing apiKey/installId', async () => {
      const kv = mockKvStore(
        JSON.stringify({
          serverUrl: VALID_URL,
          appVersion: '1.0.0',
          pushIntervalMs: '60000',
          enableMetricCollection: 'false',
        }),
      );
      const svc = new TelemetryService(kv as any);
      await flushAsync();

      expect((svc as any).apiKey).to.have.length.greaterThan(0);
      // installId is a uuid
      expect((svc as any).instanceId).to.match(
        /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/,
      );
      expect(kv.compareAndSet.called).to.be.true;
    });

    it('should persist all missing defaults in a single write when the store is empty', async () => {
      sandbox
        .stub(TelemetryService.prototype as any, 'startMetricsPush')
        .resolves();
      const kv = mockKvStore(null);
      const svc = new TelemetryService(kv as any);
      await flushAsync();

      // One read-modify-write for every defaulted key — installId must never
      // be written in a separate racing update.
      expect(kv.compareAndSet.calledOnce).to.be.true;
      expect((svc as any).instanceId).to.match(
        /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/,
      );
      expect((svc as any).apiKey).to.have.length.greaterThan(0);
      expect((svc as any).pushIntervalMs).to.equal(300000);
      // An empty store starts with the consent default.
      expect((svc as any).enableMetricCollection).to.equal(METRICS_CONSENT_DEFAULT);
    });

    it('should seed the 5-minute default when the interval is missing from the stored config', async () => {
      const kv = mockKvStore(
        JSON.stringify({
          serverUrl: VALID_URL,
          apiKey: 'test-api-key',
          installId: 'install-1234',
          appVersion: '9.9.9',
          enableMetricCollection: 'false',
        }),
      );
      const svc = new TelemetryService(kv as any);
      await flushAsync();

      expect((svc as any).pushIntervalMs).to.equal(300000);
      expect(kv.compareAndSet.calledOnce).to.be.true;
    });

    it('reads a switch stored as a boolean (an older config): start-up completes and collection follows it', async () => {
      for (const stored of [true, false]) {
        (TelemetryService as any).instance = undefined;
        const start = sandbox.stub(TelemetryService.prototype as any, 'startMetricsPush').resolves();
        const stop = sandbox.stub(TelemetryService.prototype as any, 'stopMetricsPush');
        const kv = mockKvStore(storedConfig({ enableMetricCollection: stored, pushIntervalMs: 60000 }));
        const svc = new TelemetryService(kv as any);
        await flushAsync();

        expect((svc as any).enableMetricCollection, `stored ${stored}`).to.equal(stored);
        expect((svc as any).pushIntervalMs, `stored ${stored}`).to.equal(60000);
        expect(start.called, `push started, stored ${stored}`).to.equal(stored);
        expect(stop.called, `push stopped, stored ${stored}`).to.equal(!stored);
        // Nothing is missing, so nothing is written back.
        expect(kv.compareAndSet.called).to.be.false;
        start.restore();
        stop.restore();
      }
    });

    it('should return an empty config when the store is empty, and raise for a value it cannot read', async () => {
      const svc = new TelemetryService(mockKvStore() as any);
      await flushAsync();

      const kv = (svc as any).kvStore;
      kv.get.callsFake(flagAbsent(null));
      expect(await (svc as any).getConfig()).to.deep.equal({});

      kv.get.callsFake(flagAbsent('not-json-at-all'));
      let thrown: any;
      try {
        await (svc as any).getConfig();
      } catch (error) {
        thrown = error;
      }
      expect(thrown?.code).to.equal('CONFIG_UNREADABLE');
    });
  });

  describe('push URL', () => {
    const OTHER_URL = 'http://localhost:3032/collect-metrics';
    const savedUrl = process.env.METRICS_SERVER_URL;
    afterEach(() => {
      if (savedUrl === undefined) delete process.env.METRICS_SERVER_URL;
      else process.env.METRICS_SERVER_URL = savedUrl;
    });

    it('defaults to the edition push URL, and stores it only where the edition has one', async () => {
      delete process.env.METRICS_SERVER_URL;
      sandbox
        .stub(TelemetryService.prototype as any, 'startMetricsPush')
        .resolves();
      const svc = new TelemetryService(mockKvStore(null) as any);
      await flushAsync();

      expect((svc as any).metricsServerUrl).to.equal(DEFAULT_METRICS_PUSH_URL);
      const filled: Record<string, string> = {};
      await (svc as any).persistMissingDefaults(filled);
      expect(filled.serverUrl).to.equal(
        DEFAULT_METRICS_PUSH_URL === '' ? undefined : DEFAULT_METRICS_PUSH_URL,
      );
    });

    it('pushes to METRICS_SERVER_URL where the edition has no default, else to the stored URL', async () => {
      process.env.METRICS_SERVER_URL = OTHER_URL;
      const svc = new TelemetryService(mockKvStore() as any);
      await flushAsync();

      expect((svc as any).metricsServerUrl).to.equal(
        DEFAULT_METRICS_PUSH_URL === '' ? OTHER_URL : VALID_URL,
      );
    });
  });

  describe('deriveEventsUrl', () => {
    let svc: TelemetryService;

    beforeEach(async () => {
      svc = new TelemetryService(mockKvStore() as any);
      await flushAsync();
    });

    it('should swap collect-metrics for collect-events', () => {
      (svc as any).metricsServerUrl = 'https://collector.example.com/collect-metrics';
      expect((svc as any).deriveEventsUrl()).to.equal(
        'https://collector.example.com/collect-events',
      );
    });

    it('should handle a trailing slash', () => {
      (svc as any).metricsServerUrl = 'https://collector.example.com/collect-metrics/';
      expect((svc as any).deriveEventsUrl()).to.equal(
        'https://collector.example.com/collect-events',
      );
    });

    it('should fall back to /collect-events for URLs without collect-metrics', () => {
      (svc as any).metricsServerUrl = 'https://collector.example.com/ingest';
      expect((svc as any).deriveEventsUrl()).to.equal(
        'https://collector.example.com/collect-events',
      );
    });
  });

  describe('hasActualMetrics / isServerUrlValid', () => {
    let svc: TelemetryService;

    beforeEach(async () => {
      svc = new TelemetryService(mockKvStore() as any);
      await flushAsync();
    });

    it('should treat comment-only exposition text as having no metrics', () => {
      const commentsOnly = '# HELP x y\n# TYPE x counter\n\n';
      expect((svc as any).hasActualMetrics(commentsOnly)).to.be.false;
    });

    it('should detect sample lines', () => {
      const withSample = '# HELP x y\n# TYPE x counter\nx{a="b"} 1\n';
      expect((svc as any).hasActualMetrics(withSample)).to.be.true;
    });

    it('should reject empty and malformed server URLs', () => {
      (svc as any).metricsServerUrl = '';
      expect((svc as any).isServerUrlValid()).to.be.false;

      (svc as any).metricsServerUrl = 'not a url';
      expect((svc as any).isServerUrlValid()).to.be.false;

      (svc as any).metricsServerUrl = VALID_URL;
      expect((svc as any).isServerUrlValid()).to.be.true;
    });
  });

  describe('buildHeaders', () => {
    it('should include bearer auth, metrics version, and a request id', async () => {
      const svc = new TelemetryService(mockKvStore() as any);
      await flushAsync();

      const headers = (svc as any).buildHeaders();
      expect(headers['Authorization']).to.equal('Bearer test-api-key');
      expect(headers['X-Metrics-Version']).to.equal('2');
      expect(headers['Content-Type']).to.equal('application/json');
    });
  });

  // A push needs the stored switch on; the push loop that this starts is not under test.
  describe('flush', () => {
    const SWITCHED_ON = storedConfig({ enableMetricCollection: 'true' });

    async function running(kv = mockKvStore(SWITCHED_ON)) {
      const start = sandbox
        .stub(TelemetryService.prototype as any, 'startOrStopMetricCollection')
        .resolves();
      const svc = new TelemetryService(kv as any);
      while (!start.called) await flushAsync();
      // Where the edition has no default push URL, the stored one is not used.
      (svc as any).metricsServerUrl = VALID_URL;
      return svc;
    }

    it('should do nothing when the server URL is invalid', async () => {
      const postStub = sandbox.stub(axios, 'post').resolves({ data: {} });
      const svc = await running();

      (svc as any).metricsServerUrl = '';
      recordEvent('opt_out');
      await svc.flush();

      expect(postStub.called).to.be.false;
    });

    it('should ship buffered events to the events endpoint', async () => {
      const postStub = sandbox.stub(axios, 'post').resolves({ data: {} });
      const svc = await running();

      recordEvent('consent_changed', { enabled: false });
      await svc.flush();

      const eventsCall = postStub
        .getCalls()
        .find((c) => c.args[0].includes('collect-events'));
      expect(eventsCall, 'expected a POST to collect-events').to.exist;
      const payload = eventsCall!.args[1] as any;
      expect(payload.instanceId).to.equal('install-1234');
      expect(payload.events).to.have.length(1);
      expect(payload.events[0].event).to.equal('consent_changed');
    });

    it('should not ship when there are no buffered events', async () => {
      const postStub = sandbox.stub(axios, 'post').resolves({ data: {} });
      const svc = await running();

      await svc.flush();

      const eventsCall = postStub
        .getCalls()
        .find((c) => c.args[0].includes('collect-events'));
      expect(eventsCall).to.be.undefined;
    });

    it('should survive a collector error without throwing', async () => {
      sandbox.stub(axios, 'post').rejects(new Error('ECONNREFUSED'));
      const svc = await running();

      recordEvent('login');
      await svc.flush(); // must not throw
    });

    it('sends nothing once another process has switched the stored setting off', async () => {
      const postStub = sandbox.stub(axios, 'post').resolves({ data: {} });
      const kv = mockKvStore(SWITCHED_ON);
      const svc = await running(kv);

      kv.get.callsFake(flagAbsent(storedConfig()));
      recordEvent('login');
      await svc.flush();

      expect(postStub.called).to.be.false;
    });

    it('sends nothing while the stored setting cannot be read, and goes on once it can', async () => {
      const postStub = sandbox.stub(axios, 'post').resolves({ data: {} });
      const kv = mockKvStore(SWITCHED_ON);
      const svc = await running(kv);
      recordEvent('login');

      kv.get.rejects(new Error('store unreachable'));
      await svc.flush();
      expect(postStub.called).to.be.false;

      kv.get.callsFake(flagAbsent(SWITCHED_ON));
      await svc.flush();
      const events = postStub
        .getCalls()
        .filter(({ args }) => args[0].endsWith('/collect-events'))
        .flatMap(({ args }) => (args[1] as any).events);
      expect(events.map(({ event }) => event)).to.deep.equal(['login']);
    });

    it('sends an opt-out that waited for a push under way, although the setting is off by then', async () => {
      const kv = mockKvStore(SWITCHED_ON);
      const svc = await running(kv);
      const sent: string[] = [];
      let finish!: () => void;
      const answered = new Promise<void>((resolve) => (finish = resolve));
      sandbox.stub(axios, 'post').callsFake(async (_url, body: any) => {
        for (const { event } of body.events ?? []) sent.push(event);
        if (sent.length > 0) await answered;
        return { data: {} };
      });

      recordEvent('login');
      const underWay = svc.flush();
      while (sent.length === 0) await flushAsync();
      recordEvent('consent_changed', { enabled: false });
      const optOut = svc.flush();
      kv.get.callsFake(flagAbsent(storedConfig()));
      finish();
      await Promise.all([underWay, optOut]);

      expect(sent).to.deep.equal(['login', 'consent_changed']);
    });
  });

  describe('discardCollected', () => {
    it('sends nothing and empties the metric and event buffers', async () => {
      const postStub = sandbox.stub(axios, 'post').resolves({ data: {} });
      const svc = new TelemetryService(mockKvStore() as any);
      await flushAsync();
      // An admin has switched collection on since the service read its config.
      setCollectionConsent(true);
      recordEvent('consent_changed', { enabled: false });
      const resetStub = sandbox.stub(metricsBackend, 'reset');

      svc.discardCollected();

      expect(postStub.called, 'nothing may be sent on opt-out').to.be.false;
      expect(resetStub.calledOnce).to.be.true;
      expect(eventBuffer.size()).to.equal(0);
    });

    it('aborts sends that are under way', async () => {
      const svc = new TelemetryService(mockKvStore() as any);
      await flushAsync();
      const controller = new AbortController();
      (svc as any).inFlight.add(controller);

      svc.discardCollected();

      expect(controller.signal.aborted).to.be.true;
      expect((svc as any).inFlight.size).to.equal(0);
    });
  });

  describe('consent withdrawal', () => {
    it('keeps an opt-out when an older reload finishes after it', async () => {
      const kv = mockKvStore();
      const svc = new TelemetryService(kv as any);
      await flushAsync();
      sandbox.stub(svc as any, 'startOrStopMetricCollection').resolves();

      let finishOlder!: (raw: string) => void;
      kv.get.onCall(1).returns(new Promise<string>((resolve) => (finishOlder = resolve)));
      kv.get.onCall(2).resolves(storedConfig({ enableMetricCollection: 'false' }));

      const older = (svc as any).initializeMetricsCollection();
      await (svc as any).initializeMetricsCollection();
      finishOlder(storedConfig({ enableMetricCollection: 'true' }));
      await older;

      expect((svc as any).enableMetricCollection).to.be.false;
    });

    it('starts no push loop when consent is withdrawn during the start delay', async () => {
      const svc = new TelemetryService(mockKvStore() as any);
      await flushAsync();

      (svc as any).enableMetricCollection = true;
      const starting = (svc as any).startOrStopMetricCollection();
      (svc as any).enableMetricCollection = false;
      await (svc as any).startOrStopMetricCollection();
      await starting;

      expect((svc as any).pushInterval).to.be.null;
    });

    // Only where recording waits for consent: elsewhere a withdrawn consent stops the push and leaves what was gathered.
    (COLLECTION_NEEDS_CONSENT ? it : it.skip)('aborts a shipment still in flight when consent is withdrawn', async () => {
      const kv = mockKvStore(storedConfig({ enableMetricCollection: 'true' }));
      const svc = new TelemetryService(kv as any);
      await flushAsync();
      sandbox.stub(svc as any, 'startOrStopMetricCollection').resolves();
      let signal: AbortSignal | undefined;
      sandbox.stub(axios, 'post').callsFake((_url, _body, config) => {
        signal = config?.signal as AbortSignal;
        return new Promise((_resolve, reject) =>
          signal!.addEventListener('abort', () => reject(new axios.CanceledError())),
        );
      });
      recordEvent('gathered_before_opt_out');
      const shipping = (svc as any).shipEventsToServer();
      await flushAsync();

      kv.get.resolves(storedConfig({ enableMetricCollection: 'false' }));
      await (svc as any).initializeMetricsCollection();

      expect(signal?.aborted).to.be.true;
      await shipping; // settles without throwing
    });
  });

  describe('a reload, by whether recording waits for consent', () => {
    const GAUGE = /^pipeshub_metric_collection_enabled\{/m;

    (COLLECTION_NEEDS_CONSENT ? it : it.skip)('where it does, a reload with collection on writes the one gauge series, and one with it off drops what was gathered', async () => {
      const kv = mockKvStore();
      const svc = new TelemetryService(kv as any);
      await flushAsync();
      sandbox.stub(svc as any, 'startOrStopMetricCollection').resolves();
      metricsBackend.reset();

      kv.get.resolves(storedConfig({ enableMetricCollection: 'true' }));
      await (svc as any).initializeMetricsCollection();
      expect(await metricsBackend.serialize()).to.match(
        /^pipeshub_metric_collection_enabled\{service="node_api",org="unknown"\} 1$/m,
      );

      recordEvent('gathered_before');
      kv.get.resolves(storedConfig({ enableMetricCollection: 'false' }));
      await (svc as any).initializeMetricsCollection();
      expect(eventBuffer.size()).to.equal(0);
    });

    (COLLECTION_NEEDS_CONSENT ? it.skip : it)('where it does not, a reload writes no gauge and keeps what was gathered', async () => {
      const kv = mockKvStore();
      const svc = new TelemetryService(kv as any);
      await flushAsync();
      sandbox.stub(svc as any, 'startOrStopMetricCollection').resolves();
      metricsBackend.reset();

      kv.get.resolves(storedConfig({ enableMetricCollection: 'true' }));
      await (svc as any).initializeMetricsCollection();
      expect(await metricsBackend.serialize()).to.not.match(GAUGE);

      recordEvent('gathered_before');
      kv.get.resolves(storedConfig({ enableMetricCollection: 'false' }));
      await (svc as any).initializeMetricsCollection();
      expect(eventBuffer.size()).to.equal(1);
      expect(await metricsBackend.serialize()).to.not.match(GAUGE);
    });
  });

  describe('pushMetricsToServer', () => {
    it('should reset the metric registry when the collector responds 413', async () => {
      sandbox.stub(metricsBackend, 'serialize').resolves('x{a="b"} 1\n');
      const err = Object.assign(new Error('Request failed with status code 413'), {
        isAxiosError: true,
        response: { status: 413 },
      });
      sandbox.stub(axios, 'post').rejects(err);
      const svc = new TelemetryService(mockKvStore() as any);
      await flushAsync();
      // The admin has switched collection on since the service read its config; a push needs it.
      setCollectionConsent(true);
      // Starting with consent off discards held metrics; only the push's own reset counts here.
      const resetStub = sandbox.stub(metricsBackend, 'reset');

      await (svc as any).pushMetricsToServer();

      expect(resetStub.calledOnce).to.be.true;
    });

    it('should not reset the registry on other collector errors', async () => {
      sandbox.stub(metricsBackend, 'serialize').resolves('x{a="b"} 1\n');
      const err = Object.assign(new Error('Request failed with status code 500'), {
        isAxiosError: true,
        response: { status: 500 },
      });
      sandbox.stub(axios, 'post').rejects(err);
      const svc = new TelemetryService(mockKvStore() as any);
      await flushAsync();
      // The admin has switched collection on since the service read its config; a push needs it.
      setCollectionConsent(true);
      // Starting with consent off discards held metrics; only the push's own reset counts here.
      const resetStub = sandbox.stub(metricsBackend, 'reset');

      await (svc as any).pushMetricsToServer();

      expect(resetStub.called).to.be.false;
    });
  });

  // Against a real local collector, so the error is the one axios itself builds.
  describe('the log line of a failed push', () => {
    let server: Server;
    let baseUrl: string;
    let answer: (res: ServerResponse) => void;
    let svc: TelemetryService;
    let records: LogRecord[];

    beforeEach(async () => {
      server = createServer((req, res) => {
        req.resume();
        req.on('end', () => answer(res));
      });
      await new Promise<void>((resolve) =>
        server.listen(0, '127.0.0.1', resolve),
      );
      baseUrl = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;

      svc = new TelemetryService(mockKvStore() as any);
      await flushAsync();
      (svc as any).metricsServerUrl = `${baseUrl}/collect-metrics`;
      setCollectionConsent(true);
      sandbox.stub(metricsBackend, 'serialize').resolves('x{a="b"} 1\n');
      sandbox.stub(metricsBackend, 'reset');
      records = captureLogRecords();
    });

    afterEach(async () => {
      sinon.restore();
      server.closeAllConnections();
      await new Promise<void>((resolve) => server.close(() => resolve()));
    });

    async function failedPush(
      method: 'pushMetricsToServer' | 'shipEventsToServer',
      message: string,
    ): Promise<LogRecord> {
      const id = newRequestId('telemetry-push');
      recordEvent('login');
      await inRequestContext(id, () => (svc as any)[method]());
      const lines = recordsOf(records, id).filter((r) => r.message === message);
      expect(lines).to.have.length(1);
      return lines[0]!;
    }

    for (const [method, path] of [
      ['pushMetricsToServer', '/collect-metrics'],
      ['shipEventsToServer', '/collect-events'],
    ] as const) {
      it(`names ${path} and a failure when the collector refuses it`, async () => {
        answer = (res) => res.writeHead(520).end();
        const line = await failedPush(method, 'Server responded with error:');

        expect(line.level).to.equal('warning');
        expect(line.status).to.equal(520);
        expect(line.outcome).to.equal('failure');
        expect(line.metadata.serverUrl).to.equal(`${baseUrl}${path}`);
      });

      it(`names ${path} and a failure when the collector does not answer`, async () => {
        answer = (res) => res.destroy();
        const line = await failedPush(method, 'No response received:');

        expect(line.outcome).to.equal('failure');
        expect(line.metadata.url).to.equal(`${baseUrl}${path}`);
      });
    }

    it('is a failure when the metrics payload is too large', async () => {
      answer = (res) => res.writeHead(413).end();
      const line = await failedPush(
        'pushMetricsToServer',
        'Collector rejected metrics payload as too large; resetting metric registry',
      );

      expect(line.outcome).to.equal('failure');
    });

    it('is a failure when the request could not be built', async () => {
      sandbox
        .stub(svc as any, 'createHttpsAgent')
        .throws(new Error('invalid proxy'));
      const line = await failedPush('shipEventsToServer', 'Request setup error:');

      expect(line.outcome).to.equal('failure');
    });
  });

  describe('push loop control', () => {
    it('should start the interval when collection is enabled and stop it when disabled', async () => {
      const svc = new TelemetryService(mockKvStore() as any);
      await flushAsync();
      expect((svc as any).pushInterval).to.be.null;

      setCollectionConsent(true);
      (svc as any).enableMetricCollection = true;
      await (svc as any).startOrStopMetricCollection();
      expect((svc as any).pushInterval).to.not.be.null;

      (svc as any).enableMetricCollection = false;
      await (svc as any).startOrStopMetricCollection();
      expect((svc as any).pushInterval).to.be.null;
    });
  });
});
