import { expect } from 'chai';
import type { AddressInfo } from 'net';
import type { EventLoopUtilization, performance } from 'perf_hooks';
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
    // The loop's own counters, scripted: the share is computed from the time the loop was active between two scrapes, so the test does not
    // depend on how busy the host (or other work in this process) makes a real loop.
    let active = 0
    let idle = 0
    const fake = ((a?: EventLoopUtilization, b?: EventLoopUtilization) => {
      const at = { idle, active, utilization: 0 }
      if (!a) return at
      const base = b ?? { idle: 0, active: 0, utilization: 0 }
      const dIdle = a.idle - base.idle
      const dActive = a.active - base.active
      return { idle: dIdle, active: dActive, utilization: dActive + dIdle === 0 ? 0 : dActive / (dActive + dIdle) }
    }) as typeof performance.eventLoopUtilization
    const registry = createProcessMetricsRegistry(fake)
    await registry.metrics()
    active += 120
    const busy = utilization(await registry.metrics())
    idle += 150
    const quiet = utilization(await registry.metrics())
    expect(busy).to.equal(1)
    expect(quiet).to.equal(0)
  })

  it('reports a real loop as a share between 0 and 1', async () => {
    const registry = createProcessMetricsRegistry()
    await registry.metrics()
    busyFor(20)
    const share = utilization(await registry.metrics())
    expect(share).to.be.within(0, 1)
  })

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
