import { expect } from 'chai';
import axios from 'axios';
import axiosRetry from 'axios-retry';
import express from 'express';
import sinon from 'sinon';
import { readFileSync } from 'node:fs';
import http from 'node:http';
import type { AddressInfo } from 'node:net';
import { join } from 'node:path';
import * as yaml from 'js-yaml';
import {
  HEALTH_READY_PATH,
  LOCAL_SERVICE_CHECK_TIMEOUT_MS,
  LocalService,
  createReadinessGate,
  localServices,
  onThisHost,
  probeServiceHealth,
  readinessHandler,
} from '../../src/modules/tokens_manager/routes/health-ready.route';
import { Application } from '../../src/app';
import { RETRY_POLICY } from '../../src/libs/http/retry-policy';
import { Logger } from '../../src/libs/services/logger.service';
import type { AppConfig } from '../../src/modules/tokens_manager/config/config';

const SRC = join(__dirname, '../../src');

const ON_THIS_POD = {
  aiBackend: 'http://localhost:8000',
  connectorBackend: 'http://localhost:8088',
  indexingBackend: 'http://localhost:8091',
  khReadBackend: undefined,
};

const service = (name: string): LocalService => ({
  name,
  healthUrl: `http://localhost/${name}/health`,
});

/** A probe whose answer per service the test sets; counts the calls each service got. */
function scriptedProbe(healthy: Record<string, boolean>) {
  const calls: Record<string, number> = {};
  const probe = async (url: string): Promise<boolean> => {
    const name = url.split('/')[3]!;
    calls[name] = (calls[name] ?? 0) + 1;
    return healthy[name] === true;
  };
  return { probe, calls };
}

type Behaviour = 'healthy' | 'starting' | 'unhealthy-body' | 'hang';

/** A loopback server answering /health as `behaviour` says. */
async function fakeService(behaviour: Behaviour): Promise<{ url: string; close: () => Promise<void> }> {
  const server = http.createServer((_req, res) => {
    if (behaviour === 'hang') return; // takes the connection, never answers
    if (behaviour === 'starting') {
      res.writeHead(503, { 'content-type': 'application/json' }).end('{"status":"fail"}');
      return;
    }
    const status = behaviour === 'healthy' ? 'healthy' : 'unhealthy';
    res.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify({ status }));
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address() as AddressInfo;
  return {
    url: `http://127.0.0.1:${port}`,
    close: () =>
      new Promise<void>((resolve) => {
        server.closeAllConnections();
        server.close(() => resolve());
      }),
  };
}

/** A loopback server answering every request with `handler`. */
async function serveWith(
  handler: http.RequestListener,
): Promise<{ url: string; close: () => Promise<void> }> {
  const server = http.createServer(handler);
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address() as AddressInfo;
  return {
    url: `http://127.0.0.1:${port}`,
    close: () =>
      new Promise<void>((resolve) => {
        server.closeAllConnections();
        server.close(() => resolve());
      }),
  };
}

const answering =
  (status: number, body: string, type = 'application/json'): http.RequestListener =>
  (_req, res) => {
    res.writeHead(status, { 'content-type': type }).end(body);
  };

async function closedPort(): Promise<string> {
  const server = http.createServer();
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address() as AddressInfo;
  await new Promise<void>((resolve) => server.close(() => resolve()));
  return `http://127.0.0.1:${port}`;
}

async function get(base: string, path: string): Promise<{ status: number; headers: http.IncomingHttpHeaders; body: any }> {
  return new Promise((resolve, reject) => {
    http
      .get(`${base}${path}`, (res) => {
        let text = '';
        res.setEncoding('utf8');
        res.on('data', (chunk: string) => (text += chunk));
        res.on('end', () => {
          let body: unknown = text;
          try {
            body = JSON.parse(text);
          } catch {
            // not JSON: kept as text
          }
          resolve({ status: res.statusCode!, headers: res.headers, body });
        });
      })
      .on('error', reject);
  });
}

describe('GET /api/v1/health/ready', () => {
  describe('which services the pod waits for', () => {
    it('waits for query, connector and indexing when they run on this host', () => {
      expect(localServices(ON_THIS_POD)).to.deep.equal([
        { name: 'query', healthUrl: 'http://localhost:8000/health' },
        { name: 'connector', healthUrl: 'http://localhost:8088/health' },
        { name: 'indexing', healthUrl: 'http://localhost:8091/health' },
      ]);
    });

    it('waits for the Knowledge Hub read service only when one is configured', () => {
      expect(localServices(ON_THIS_POD).map((s) => s.name)).to.not.include('kh_read');
      expect(localServices({ ...ON_THIS_POD, khReadBackend: 'http://localhost:8089/' })).to.deep.include({
        name: 'kh_read',
        healthUrl: 'http://localhost:8089/health',
      });
    });

    it('does not wait for a service that is disabled or runs on another host', () => {
      const names = localServices({
        aiBackend: 'http://query.pipeshub.svc:8000',
        connectorBackend: 'http://127.0.0.1:8088',
        indexingBackend: '',
        khReadBackend: 'http://kh-read:8089',
      }).map((s) => s.name);
      expect(names).to.deep.equal(['connector']);
    });

    it('treats only loopback addresses as this host', () => {
      for (const base of ['http://localhost:1', 'http://127.0.0.1:1', 'http://127.1.2.3:1', 'http://[::1]:1', 'http://LOCALHOST:1', 'http://localhost.:8000']) {
        expect(onThisHost(base), base).to.equal(true);
      }
      for (const base of ['http://localhost.example.com:1', 'http://localhost..:1', 'http://10.0.0.1:1', 'http://pipeshub:8000', 'not a url', '']) {
        expect(onThisHost(base), base).to.equal(false);
      }
    });
  });

  describe('the startup gate', () => {
    it('is not ready until every local service has answered healthy once', async () => {
      const healthy: Record<string, boolean> = { query: true, connector: false, indexing: false };
      const { probe } = scriptedProbe(healthy);
      const gate = createReadinessGate([service('query'), service('connector'), service('indexing')], probe);

      expect(await gate.check()).to.deep.equal({ ready: false, waitingFor: ['connector', 'indexing'] });
      healthy.connector = true;
      expect(await gate.check()).to.deep.equal({ ready: false, waitingFor: ['indexing'] });
      healthy.indexing = true;
      expect(await gate.check()).to.deep.equal({ ready: true, waitingFor: [] });
    });

    it('is ready at once when no service runs on this host', async () => {
      const { probe, calls } = scriptedProbe({});
      expect(await createReadinessGate([], probe).check()).to.deep.equal({ ready: true, waitingFor: [] });
      expect(calls).to.deep.equal({});
    });

    it('stays ready after every service answered once and never asks again, so a shared outage cannot drain every pod', async () => {
      const healthy: Record<string, boolean> = { query: true, connector: true };
      const { probe, calls } = scriptedProbe(healthy);
      const gate = createReadinessGate([service('query'), service('connector')], probe);
      expect((await gate.check()).ready).to.equal(true);

      healthy.query = false;
      healthy.connector = false;
      for (let i = 0; i < 3; i += 1) {
        expect(await gate.check()).to.deep.equal({ ready: true, waitingFor: [] });
      }
      expect(calls).to.deep.equal({ query: 1, connector: 1 });
    });

    it('does not ask again a service that already answered while another is still starting', async () => {
      const healthy: Record<string, boolean> = { query: true, indexing: false };
      const { probe, calls } = scriptedProbe(healthy);
      const gate = createReadinessGate([service('query'), service('indexing')], probe);
      await gate.check();
      healthy.query = false;
      await gate.check();
      healthy.indexing = true;
      expect((await gate.check()).ready).to.equal(true);
      expect(calls).to.deep.equal({ query: 1, indexing: 3 });
    });

    it('counts a probe that throws as not answered', async () => {
      const gate = createReadinessGate([service('query')], async () => {
        throw new Error('boom');
      });
      expect(await gate.check()).to.deep.equal({ ready: false, waitingFor: ['query'] });
    });

    it('shares one round between probes that overlap', async () => {
      let release: (value: boolean) => void = () => undefined;
      let calls = 0;
      const gate = createReadinessGate([service('query')], () => {
        calls += 1;
        return new Promise<boolean>((resolve) => (release = resolve));
      });
      const first = gate.check();
      const second = gate.check();
      await new Promise((resolve) => setImmediate(resolve));
      release(true);
      expect(await first).to.deep.equal({ ready: true, waitingFor: [] });
      expect(await second).to.deep.equal({ ready: true, waitingFor: [] });
      expect(calls).to.equal(1);
    });

    describe('a pod that stays not ready', () => {
      afterEach(() => sinon.restore());

      it('warns after 2 min that it is still waiting, then at most every 5 min, naming only the services not yet up', async () => {
        const clock = sinon.useFakeTimers({ toFake: ['performance'] });
        const warn = sinon.stub(Logger.prototype, 'warn');
        sinon.stub(Logger.prototype, 'info');
        const healthy: Record<string, boolean> = { query: true, indexing: false };
        const { probe } = scriptedProbe(healthy);
        const gate = createReadinessGate([service('query'), service('indexing')], probe);
        const stillWaiting = () => warn.getCalls().filter((call) => call.args[0] === 'health.ready.still_waiting');

        clock.tick(119_000);
        await gate.check();
        expect(stillWaiting()).to.have.length(0);

        clock.tick(1_000);
        await gate.check();
        await gate.check();
        expect(stillWaiting()).to.have.length(1);
        expect(stillWaiting()[0]!.args[1]).to.deep.equal({ waiting_for: 'indexing', waited_ms: 120_000 });
        expect(JSON.stringify(stillWaiting()[0]!.args)).not.to.match(/http|localhost|\/health/);

        clock.tick(299_000);
        await gate.check();
        expect(stillWaiting()).to.have.length(1);
        clock.tick(1_000);
        await gate.check();
        expect(stillWaiting()).to.have.length(2);
        expect(stillWaiting()[1]!.args[1]).to.deep.equal({ waiting_for: 'indexing', waited_ms: 420_000 });

        healthy.indexing = true;
        clock.tick(300_000);
        expect((await gate.check()).ready).to.equal(true);
        clock.tick(600_000);
        await gate.check();
        expect(stillWaiting()).to.have.length(2);
      });

      it('does not warn when the pod turns ready within the bound', async () => {
        const clock = sinon.useFakeTimers({ toFake: ['performance'] });
        const warn = sinon.stub(Logger.prototype, 'warn');
        sinon.stub(Logger.prototype, 'info');
        const { probe } = scriptedProbe({ query: true });
        const gate = createReadinessGate([service('query')], probe);
        clock.tick(110_000);
        expect((await gate.check()).ready).to.equal(true);
        clock.tick(600_000);
        await gate.check();
        // Only the gate's own warnings: another timer in the process may warn while this runs.
        expect(warn.getCalls().filter((call) => call.args[0].startsWith('health.ready.'))).to.have.length(0);
      });
    });
  });

  describe('asking a service', () => {
    const opened: Array<{ close: () => Promise<void> }> = [];
    afterEach(async () => {
      await Promise.all(opened.splice(0).map((s) => s.close()));
    });
    const start = async (behaviour: Behaviour) => {
      const s = await fakeService(behaviour);
      opened.push(s);
      return s.url;
    };

    it('is up on a 2xx whose status is healthy or degraded, as each service answers', async () => {
      expect(await probeServiceHealth(`${await start('healthy')}/health`, 1000)).to.equal(true);
      expect(await probeServiceHealth(`${await start('starting')}/health`, 1000)).to.equal(false);
      expect(await probeServiceHealth(`${await start('unhealthy-body')}/health`, 1000)).to.equal(false);
      expect(await probeServiceHealth(`${await closedPort()}/health`, 1000)).to.equal(false);
      const cases: Array<[number, string, string, boolean]> = [
        // The connectors service: an optional part down, still serving (200), or a required one down (503).
        [200, '{"status":"degraded","components":{"code_graph":{"state":"retrying","required":false}}}', 'application/json', true],
        [503, '{"status":"fail"}', 'application/json', false],
        [500, '{"status":"healthy"}', 'application/json', false],
        [200, '{"status":"fail"}', 'application/json', false],
        [200, '{}', 'application/json', false],
        [200, '"healthy"', 'application/json', false],
        [200, 'OK', 'text/plain', false],
        // Any 2xx, not only 200: the status in the body is the contract (backend/python/tests/unit/test_health_status_contract.py).
        [201, '{"status":"healthy"}', 'application/json', true],
        [299, '{"status":"degraded"}', 'application/json', true],
        [204, '', 'application/json', false],
        [300, '{"status":"healthy"}', 'application/json', false],
      ];
      for (const [status, body, type, up] of cases) {
        const service = await serveWith(answering(status, body, type));
        opened.push(service);
        expect(await probeServiceHealth(`${service.url}/health`, 1000), `${status} ${body}`).to.equal(up);
      }
    });

    it('is not up when its /health redirects, even to a page that answers healthy', async () => {
      const elsewhere = await serveWith(answering(200, '{"status":"healthy"}'));
      opened.push(elsewhere);
      const redirecting = await serveWith((_req, res) => {
        res.writeHead(302, { location: `${elsewhere.url}/health` }).end();
      });
      opened.push(redirecting);
      expect(await probeServiceHealth(`${redirecting.url}/health`, 1000)).to.equal(false);
    });

    it('asks the local service directly when the pod has a proxy set', async () => {
      const healthy = await start('healthy');
      const proxy = await serveWith(answering(403, '{"status":"fail"}'));
      opened.push(proxy);
      const saved = { HTTP_PROXY: process.env.HTTP_PROXY, http_proxy: process.env.http_proxy, NO_PROXY: process.env.NO_PROXY, no_proxy: process.env.no_proxy };
      try {
        process.env.HTTP_PROXY = proxy.url;
        process.env.http_proxy = proxy.url;
        delete process.env.NO_PROXY;
        delete process.env.no_proxy;
        expect(await probeServiceHealth(`${healthy}/health`, 1000)).to.equal(true);
      } finally {
        for (const [key, value] of Object.entries(saved)) {
          if (value === undefined) delete process.env[key];
          else process.env[key] = value;
        }
      }
    });

    it('turns ready when the connectors service answers 200 degraded, as the process monitor counts it', async () => {
      const connector = await serveWith(
        answering(200, '{"status":"degraded","components":{"code_graph":{"state":"retrying","required":false}}}'),
      );
      opened.push(connector);
      const app = express();
      app.get(HEALTH_READY_PATH, readinessHandler(createReadinessGate([{ name: 'connector', healthUrl: `${connector.url}/health` }])));
      const server = app.listen(0, '127.0.0.1');
      await new Promise<void>((resolve) => server.once('listening', () => resolve()));
      opened.push({ close: () => new Promise<void>((resolve) => server.close(() => resolve())) });
      const base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
      expect((await get(base, HEALTH_READY_PATH)).status).to.equal(200);
    });

    it('cuts off a service that keeps sending its body slowly, not only one that sends nothing', async () => {
      const timers: NodeJS.Timeout[] = [];
      const trickle = await serveWith((_req, res) => {
        res.writeHead(200, { 'content-type': 'application/json' });
        res.write('{"status":');
        const tick = setInterval(() => res.write(' '), 100);
        timers.push(tick);
        res.on('close', () => clearInterval(tick));
      });
      opened.push({
        close: async () => {
          timers.forEach(clearInterval);
          await trickle.close();
        },
      });
      const began = Date.now();
      expect(await probeServiceHealth(`${trickle.url}/health`, 500)).to.equal(false);
      expect(Date.now() - began).to.be.lessThan(1500);
    });

    it('does not retry on the default axios instance the app installs its retry policy on', async () => {
      // index.ts installs this on the default instance; a refused read would be retried with backoff.
      const retry = axiosRetry(axios, { ...RETRY_POLICY, retryDelay: () => 1500 }) as unknown as {
        requestInterceptorId: number;
        responseInterceptorId: number;
      };
      try {
        const began = Date.now();
        expect(await probeServiceHealth(`${await closedPort()}/health`, LOCAL_SERVICE_CHECK_TIMEOUT_MS)).to.equal(false);
        expect(Date.now() - began).to.be.lessThan(1000);
      } finally {
        axios.interceptors.request.eject(retry.requestInterceptorId);
        axios.interceptors.response.eject(retry.responseInterceptorId);
      }
    });

    it('gives up on a service that never answers within its timeout', async () => {
      const began = Date.now();
      expect(await probeServiceHealth(`${await start('hang')}/health`, 300)).to.equal(false);
      expect(Date.now() - began).to.be.lessThan(1500);
    });

    it('answers the probe within its 5 s timeout while a service hangs, then 200 once all have answered', async () => {
      const hung = await start('hang');
      const up = await start('healthy');
      const healthy: Record<string, boolean> = {};
      const gate = createReadinessGate(
        [
          { name: 'query', healthUrl: `${up}/health` },
          { name: 'indexing', healthUrl: `${hung}/health` },
        ],
        async (url, timeoutMs) =>
          url.startsWith(hung) && healthy.indexing ? true : probeServiceHealth(url, timeoutMs),
      );
      const app = express();
      app.get(HEALTH_READY_PATH, readinessHandler(gate));
      const server = app.listen(0, '127.0.0.1');
      await new Promise<void>((resolve) => server.once('listening', () => resolve()));
      opened.push({ close: () => new Promise<void>((resolve) => server.close(() => resolve())) });
      const base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;

      const began = Date.now();
      const starting = await get(base, HEALTH_READY_PATH);
      expect(Date.now() - began).to.be.lessThan(LOCAL_SERVICE_CHECK_TIMEOUT_MS + 1500);
      expect(starting.status).to.equal(503);
      expect(starting.body).to.deep.equal({ status: 'starting', waitingFor: ['indexing'] });
      expect(starting.headers['cache-control']).to.equal('no-store');

      healthy.indexing = true;
      const ready = await get(base, HEALTH_READY_PATH);
      expect(ready.status).to.equal(200);
      expect(ready.body).to.deep.equal({ status: 'ready' });
      expect(ready.headers['cache-control']).to.equal('no-store');
    });

    it('bounds each check inside the 5 s Helm probe timeout', () => {
      expect(LOCAL_SERVICE_CHECK_TIMEOUT_MS).to.be.at.most(2500);
    });
  });

  describe('behind the app\'s real middleware chain', () => {
    const opened: Array<{ close: () => Promise<void> }> = [];
    afterEach(async () => {
      sinon.restore();
      await Promise.all(opened.splice(0).map((s) => s.close()));
    });

    it('answers a caller with no token and is not rate limited, for the services configured on this host', async function () {
      this.timeout(20000);
      for (const level of ['error', 'warn', 'info', 'debug'] as const) sinon.stub(Logger.prototype, level);
      let up = false;
      const query = await serveWith((req, res) =>
        up ? answering(200, '{"status":"healthy"}')(req, res) : answering(503, '{"status":"fail"}')(req, res),
      );
      opened.push(query);
      const application = new Application() as unknown as {
        app: express.Express;
        logger: Logger;
        configureMiddleware(config: AppConfig): void;
      };
      // Set by initialize(), which this test does not run.
      application.logger = Logger.getInstance();
      application.configureMiddleware({
        trustProxy: { value: false },
        maxRequestsPerMinute: 1,
        scopedJwtSecret: 's'.repeat(32),
        connectorPublicUrl: 'http://localhost:3000',
        aiBackend: query.url,
        connectorBackend: 'http://connector.elsewhere:8088',
        indexingBackend: '',
      } as unknown as AppConfig);
      application.app.use((_req, res) => {
        res.status(404).json({ status: 'not found' });
      });
      const server = application.app.listen(0, '127.0.0.1');
      await new Promise<void>((resolve) => server.once('listening', () => resolve()));
      opened.push({
        close: () =>
          new Promise<void>((resolve) => {
            server.closeAllConnections();
            server.close(() => resolve());
          }),
      });
      const base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;

      // The limiter allows one request a minute here: it does throttle a route behind it.
      const other = [];
      for (let i = 0; i < 3; i += 1) other.push((await get(base, '/api/v1/not-a-route')).status);
      expect(other, 'the rate limiter is on').to.include(429);

      const starting = [];
      for (let i = 0; i < 3; i += 1) starting.push(await get(base, HEALTH_READY_PATH));
      expect(starting.map((r) => r.status)).to.deep.equal([503, 503, 503]);
      expect(starting[0]!.body).to.deep.equal({ status: 'starting', waitingFor: ['query'] });

      up = true;
      const ready = await get(base, HEALTH_READY_PATH);
      expect(ready.status).to.equal(200);
      expect(ready.body).to.deep.equal({ status: 'ready' });
    });
  });

  it('is documented', () => {
    const spec = yaml.load(readFileSync(join(SRC, 'modules/api-docs/pipeshub-openapi.yaml'), 'utf8')) as {
      servers: Array<{ url: string }>;
      paths: Record<string, { get?: { security?: unknown[]; tags?: string[]; operationId?: string; responses?: Record<string, unknown> } }>;
    };
    expect(spec.servers[0]!.url).to.match(/\/api\/v1$/);
    const op = spec.paths['/health/ready']?.get;
    expect(op, 'GET /health/ready').to.not.equal(undefined);
    expect(op!.security).to.deep.equal([]);
    expect(op!.tags).to.deep.equal(['Health']);
    expect(Object.keys(op!.responses ?? {}).sort()).to.deep.equal(['200', '503']);
  });
});
