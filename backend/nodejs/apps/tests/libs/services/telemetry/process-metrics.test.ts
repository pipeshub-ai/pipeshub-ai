import { expect } from 'chai';
import type { AddressInfo } from 'net';
import {
  EVENT_LOOP_UTILIZATION_METRIC,
  createProcessMetricsRegistry,
  createProcessMetricsServer,
} from '../../../../src/libs/services/telemetry/process-metrics';

function busyFor(ms: number): void {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    // the event loop is busy on purpose
  }
}

function utilization(text: string): number {
  const line = text
    .split('\n')
    .find((l) => l.startsWith(`${EVENT_LOOP_UTILIZATION_METRIC} `));
  expect(line, text).to.be.a('string');
  return Number(line!.split(' ')[1]);
}

describe('process metrics (PERF-E autoscaling signal)', () => {
  it('reports the event loop busy share since the previous scrape', async () => {
    // A measured idle stretch on the real loop read 1 on a loaded runner, where other work in the process kept
    // the shared loop busy; the share since the previous scrape is checked on readings the test controls.
    let reading = { idle: 0, active: 0, utilization: 0 };
    const registry = createProcessMetricsRegistry(() => reading);
    await registry.metrics();
    reading = { idle: 20, active: 80, utilization: 0.8 };
    expect(utilization(await registry.metrics())).to.be.closeTo(0.8, 1e-9);
    reading = { idle: 170, active: 130, utilization: 0.43 };
    expect(utilization(await registry.metrics())).to.be.closeTo(0.25, 1e-9);
    expect(utilization(await registry.metrics())).to.equal(0);
  });

  it('reads the real event loop busy while it is blocked', async () => {
    const registry = createProcessMetricsRegistry();
    await registry.metrics();
    busyFor(120);
    expect(utilization(await registry.metrics())).to.be.greaterThan(0.6);
  });

  it('serves GET /metrics and nothing else', async () => {
    const server = createProcessMetricsServer().listen(0, '127.0.0.1');
    await new Promise((resolve) => server.once('listening', resolve));
    const base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
    try {
      const ok = await fetch(`${base}/metrics`);
      expect(ok.status).to.equal(200);
      expect(ok.headers.get('content-type')).to.include('text/plain');
      expect(await ok.text()).to.include(EVENT_LOOP_UTILIZATION_METRIC);
      expect((await fetch(`${base}/`)).status).to.equal(404);
      expect((await fetch(`${base}/metrics`, { method: 'POST' })).status).to.equal(404);
    } finally {
      await new Promise((resolve) => server.close(resolve));
    }
  });
});
