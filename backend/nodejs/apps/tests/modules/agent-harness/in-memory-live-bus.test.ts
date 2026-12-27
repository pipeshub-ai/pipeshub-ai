import { expect } from 'chai';
import sinon from 'sinon';
import {
  InMemoryLiveBus,
  LIVE_TTL_MS,
  LiveBufferLimits,
} from '../../../src/modules/agent-harness/adapters/in-memory-live-bus';
import { LiveDelta } from '../../../src/modules/agent-harness/projection/frames';

const delta = (n: number): LiveDelta =>
  ({
    runId: 'run-1',
    fence: 1,
    modelAttempt: 1,
    n,
    kind: 'text_delta',
    data: { text: String(n) },
  }) as LiveDelta;

describe('InMemoryLiveBus', () => {
  it('delivers to a follower until it closes', () => {
    const bus = new InMemoryLiveBus();
    const seen: number[] = [];
    const subscription = bus.follow('run-1', '0', (deltas) => seen.push(...deltas.map((d) => d.n)), () => undefined);
    bus.publish(delta(1));
    subscription.close();
    bus.publish(delta(2));
    expect(seen).to.deep.equal([1]);
  });

  it('a failing bus reports the failure after follow returns, and its subscription closes safely', async () => {
    const bus = new InMemoryLiveBus();
    const failure = new Error('redis down');
    bus.failing = failure;
    const onError = sinon.spy();
    const onDeltas = sinon.spy();
    const subscription = bus.follow('run-1', '0', onDeltas, onError);
    // The caller has its handle before it hears of the failure.
    expect(onError.called).to.equal(false);
    await Promise.resolve();
    expect(onError.calledOnceWithExactly(failure)).to.equal(true);
    expect(() => subscription.close()).to.not.throw();
    bus.failing = null;
    bus.publish(delta(1));
    expect(onDeltas.called).to.equal(false);
  });

  describe('what it holds', () => {
    let now = 0;
    const limited = (limits: Partial<LiveBufferLimits>, maxlen?: number) =>
      new InMemoryLiveBus(maxlen, undefined, { now: () => now, ...limits });
    const of = (runId: string, n: number, text = String(n)): LiveDelta => ({ ...delta(n), runId, data: { text } });
    const held = async (bus: InMemoryLiveBus, runId: string) => (await bus.read(runId)).deltas.map((d) => d.n);

    beforeEach(() => {
      now = 1_000_000;
    });

    it('a buffer lapses its TTL after the last frame, as a Redis stream does', async () => {
      const bus = limited({ ttlMs: LIVE_TTL_MS });
      bus.publish(of('run-1', 1));
      now += LIVE_TTL_MS - 1;
      bus.publish(of('run-1', 2));
      now += LIVE_TTL_MS - 1;
      bus.publish(of('run-2', 1));
      expect(await held(bus, 'run-1')).to.deep.equal([1, 2]);
      now += 1;
      bus.publish(of('run-2', 2));
      expect(await held(bus, 'run-1')).to.deep.equal([]);
      expect(await held(bus, 'run-2')).to.deep.equal([1, 2]);
    });

    it('buffers lapse with nobody publishing, and an empty bus keeps no timer', async () => {
      const clock = sinon.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'Date'] });
      try {
        const bus = new InMemoryLiveBus();
        bus.publish(delta(1));
        clock.tick(LIVE_TTL_MS - 1);
        expect(await held(bus, 'run-1')).to.deep.equal([1]);
        clock.tick(60_000);
        expect(await held(bus, 'run-1')).to.deep.equal([]);
        expect(clock.countTimers()).to.equal(0);
      } finally {
        clock.restore();
      }
    });

    it('over its own limit a run loses its oldest frames; a follower has had them all', async () => {
      const bus = limited({ runChars: 1_000 });
      const seen: number[] = [];
      bus.follow('run-1', '0', (deltas) => seen.push(...deltas.map((d) => d.n)), () => undefined);
      for (let n = 1; n <= 10; n += 1) bus.publish(of('run-1', n, 'x'.repeat(300)));
      expect(await held(bus, 'run-1')).to.deep.equal([8, 9, 10]);
      expect(seen).to.deep.equal([1, 2, 3, 4, 5, 6, 7, 8, 9, 10]);
    });

    it('over the total, the runs that published longest ago lose their buffers', async () => {
      const bus = limited({ runChars: 1_000, totalChars: 2_000 });
      const published = ['run-1', 'run-2', 'run-3', 'run-1', 'run-4', 'run-5', 'run-6', 'run-7'];
      for (const [i, runId] of published.entries()) bus.publish(of(runId, i + 1, 'x'.repeat(300)));
      expect(await held(bus, 'run-2')).to.deep.equal([]);
      expect(await held(bus, 'run-3')).to.deep.equal([]);
      expect(await held(bus, 'run-1'), 'published since').to.deep.equal([1, 4]);
      expect(await held(bus, 'run-7')).to.deep.equal([8]);
    });

    it('a follower of a run whose buffer was dropped hears what the run publishes next', () => {
      const bus = limited({});
      const seen: number[] = [];
      bus.publish(of('run-1', 1));
      bus.publish(of('run-1', 2));
      bus.follow('run-1', '2', (deltas) => seen.push(...deltas.map((d) => d.n)), () => undefined);
      bus.expire('run-1');
      bus.publish(of('run-1', 3));
      expect(seen).to.deep.equal([3]);
    });
  });
});
