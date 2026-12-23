/**
 * MEM-V2 V1.1 PR 3 (QA-P3-1): what `PartChangeConsumer` does with each failure a store, the driver, a race or the
 * registry's own code can raise. Retry by default: every one of them is tried again here and then fails its delivery,
 * so the broker brings it again. Only a `PartPoisonError` (content the registry's code cannot process) is parked after
 * one attempt. The error objects are the real ones the stores map to (QA's probe `qa-p3-classify.test.ts`).
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { withDeliveryHeartbeat } from '../../../src/libs/services/delivery-heartbeat';
import mongoose from 'mongoose';
import * as pgErr from '../../../src/libs/db/errors';
import { GatewayTimeoutError, ServiceUnavailableError } from '../../../src/libs/errors/http.errors';
import { ForeignKeyError, UniqueConstraintError } from '../../../src/libs/errors/database.errors';
import {
  ConflictError,
  DocStoreFencedError,
  DocStoreReadOnlyError,
  VersionConflictError,
} from '../../../src/libs/repositories/errors';
import { mapMongoError } from '../../../src/libs/repositories/mongo';
import { PartPoisonError, partHashOf } from '../../../src/modules/agent-harness/domain/memory-parts';
import {
  PART_RETRY_BACKOFF_MS,
  PART_SYNC_ATTEMPTS,
  PartChangeConsumer,
} from '../../../src/modules/agent-harness/application/memory-parts/part-change-consumer';
import { silentHarnessLogger } from '../../../src/modules/agent-harness/application/harness-log';
import type { PartIngestion } from '../../../src/modules/agent-harness/application/memory-parts/part-ingestion';

const pgRaw = (code: string, message = 'x'): Error => Object.assign(new Error(message), { code });

const RETRIED: Record<string, () => unknown> = {
  'pg ConnectionLost (08006)': () => pgErr.mapPgError(pgRaw('08006')),
  'pg admin shutdown (57P01)': () => pgErr.mapPgError(pgRaw('57P01')),
  'pg PoolTimeout': () => pgErr.mapPgError(new Error('timeout exceeded when trying to connect')),
  'pg too many connections (53300)': () => pgErr.mapPgError(pgRaw('53300')),
  'pg statement timeout (57014)': () => pgErr.mapPgError(pgRaw('57014')),
  'pg lock not available (55P03)': () => pgErr.mapPgError(pgRaw('55P03')),
  'pg serialization failure (40001)': () => pgErr.mapPgError(pgRaw('40001')),
  'pg deadlock (40P01)': () => pgErr.mapPgError(pgRaw('40P01')),
  'pg read only (25006)': () => pgErr.mapPgError(pgRaw('25006')),
  'pg fenced (55P04)': () => pgErr.mapPgError(pgRaw('55P04')),
  'pg FK race (23503)': () => pgErr.mapPgError(pgRaw('23503')),
  'pg unique race (23505)': () => pgErr.mapPgError(pgRaw('23505')),
  'pg raw ECONNRESET': () => pgRaw('ECONNRESET', 'read ECONNRESET'),
  'mongo MongoNetworkError': () => new mongoose.mongo.MongoNetworkError('net'),
  'mongo WriteConflict (112)': () => new mongoose.mongo.MongoServerError({ message: 'WriteConflict', code: 112 }),
  'mongo duplicate key, mapped': () =>
    mapMongoError(new mongoose.mongo.MongoServerError({ message: 'E11000', code: 11000, keyPattern: { contentKey: 1 } })),
  'mongo timeout, mapped (50)': () => mapMongoError(new mongoose.mongo.MongoServerError({ message: 'exceeded', code: 50 })),
  'mongoose buffering timed out': () => new mongoose.Error('Operation buffering timed out'),
  'mongoose VersionError, mapped': () => mapMongoError(Object.assign(new Error('v'), { name: 'VersionError' })),
  ServiceUnavailableError: () => new ServiceUnavailableError('x'),
  GatewayTimeoutError: () => new GatewayTimeoutError('x'),
  DocStoreReadOnlyError: () => new DocStoreReadOnlyError(),
  DocStoreFencedError: () => new DocStoreFencedError(),
  ConflictError: () => new ConflictError('x'),
  ForeignKeyError: () => new ForeignKeyError('fk', {}),
  UniqueConstraintError: () => new UniqueConstraintError('dup', {}),
  VersionConflictError: () => new VersionConflictError('v'),
  'a bug (TypeError)': () => new TypeError('x is undefined'),
};

const run = async (error: unknown) => {
  let attempts = 0;
  const parked: string[] = [];
  const waits: number[] = [];
  const consumer = new PartChangeConsumer(
    {
      syncMany: (_o: string, targets: Array<{ sessionId: string }>) => {
        attempts += 1;
        // Poison is the content's own: syncMany reports it per conversation; everything else fails the batch.
        return error instanceof PartPoisonError
          ? Promise.resolve(targets.map(({ sessionId }) => ({ sessionId, poison: error })))
          : Promise.reject(error as Error);
      },
    } as unknown as PartIngestion,
    () => ({}) as never,
    silentHarnessLogger,
    1,
    (kind, reason) => void parked.push(`${kind}:${reason}`),
    (ms) => (waits.push(ms), Promise.resolve()),
  );
  const outcome = await consumer
    .apply({ orgId: 'o', sessionId: 's', kind: 'messages.added', messageIds: ['m'] })
    .then(
      () => 'resolved',
      () => 'rejected',
    );
  return { outcome, attempts, parked, waits };
};

describe('memory parts: retry by default, never crash the consumer (QA-P3-1, QA-P3-8)', () => {
  for (const [name, make] of Object.entries(RETRIED)) {
    it(`${name}: retried with backoff up to the cap, then parked as retry_exhausted; the delivery never fails`, async () => {
      const error = make() as Error;
      expect(await run(error)).to.deep.equal({
        outcome: 'resolved',
        // The batch's try, then PART_SYNC_ATTEMPTS tries of the conversation on its own.
        attempts: 1 + PART_SYNC_ATTEMPTS,
        parked: [`retry_exhausted:${error.name}`],
        waits: [...PART_RETRY_BACKOFF_MS],
      });
    });
  }

  it('content canonical JSON refuses is a PartPoisonError: parked after one attempt, acknowledged', async () => {
    let poison: unknown;
    try {
      partHashOf([Number.NaN]);
    } catch (error) {
      poison = error;
    }
    expect(poison).to.be.instanceOf(PartPoisonError);
    expect(await run(poison)).to.deep.equal({ outcome: 'resolved', attempts: 1, parked: ['poison:PartPoisonError'], waits: [] });
  });

  it('a failure that passes within the retries is applied, not delivered again', async () => {
    let attempts = 0;
    const consumer = new PartChangeConsumer(
      {
        syncMany: () =>
          (attempts += 1) < 3
            ? Promise.reject(new ServiceUnavailableError('blip'))
            : Promise.resolve([{ sessionId: 's', report: { put: 1, removed: 0, restated: 0 } }]),
      } as unknown as PartIngestion,
      () => ({}) as never,
      silentHarnessLogger,
      1,
      () => undefined,
      () => Promise.resolve(),
    );
    await consumer.apply({ orgId: 'o', sessionId: 's', kind: 'messages.added', messageIds: ['m'] });
    expect(attempts).to.equal(3);
  });

  it('conversations ready together are applied in one batch; a poisoned one is parked alone', async () => {
    const batches: string[][] = [];
    const parked: string[] = [];
    const consumer = new PartChangeConsumer(
      {
        syncMany: (_o: string, targets: Array<{ sessionId: string }>) => {
          batches.push(targets.map((t) => t.sessionId).sort());
          return Promise.resolve(
            targets.map(({ sessionId }) =>
              sessionId === 'bad'
                ? { sessionId, poison: new PartPoisonError('x') }
                : { sessionId, report: { put: 1, removed: 0, restated: 0 } },
            ),
          );
        },
      } as unknown as PartIngestion,
      () => ({}) as never,
      silentHarnessLogger,
      1,
      (kind, reason) => void parked.push(`${kind}:${reason}`),
    );
    await Promise.all(
      ['a', 'b', 'bad', 'c'].map((sessionId) => consumer.apply({ orgId: 'o', sessionId, kind: 'messages.added', messageIds: ['m'] })),
    );
    expect(batches).to.deep.equal([['a', 'b', 'bad', 'c']]);
    expect(parked).to.deep.equal(['poison:PartPoisonError']);
  });

  it('QA r7: a store unreachable for 60 s parks nothing: tries count only while the store answers; all apply after it is back', async () => {
    let now = 0; // virtual time, moved by the consumer's waits
    const downUntil = 60_000;
    const registered = new Set<string>();
    const events: string[] = [];
    const consumer = new PartChangeConsumer(
      {
        syncMany: (_o: string, targets: Array<{ sessionId: string }>) => {
          if (now < downUntil) return Promise.reject(new ServiceUnavailableError('Database is unavailable'));
          for (const t of targets) registered.add(t.sessionId);
          return Promise.resolve(targets.map(({ sessionId }) => ({ sessionId, report: { put: 1, removed: 0, restated: 0 } })));
        },
      } as unknown as PartIngestion,
      () => ({}) as never,
      silentHarnessLogger,
      1,
      (kind, reason) => void events.push(`${kind}:${reason}`),
      (ms) => ((now += ms), Promise.resolve()),
      () => (now < downUntil ? Promise.reject(new Error('ping failed')) : Promise.resolve()),
    );
    const sessions = ['a', 'b', 'c'];
    await Promise.all(sessions.map((sessionId) => consumer.apply({ orgId: 'o', sessionId, kind: 'messages.added', messageIds: ['m'] })));
    expect([...registered].sort()).to.deep.equal(sessions);
    expect(events.filter((e) => !e.startsWith('outage_wait'))).to.deep.equal([]);
    expect(events.length).to.be.greaterThan(0);
  });

  it('review #8109: a delivery held through an outage heartbeats its broker claim, so the member is not fenced', async () => {
    const clock = sinon.useFakeTimers();
    try {
      let down = true;
      const consumer = new PartChangeConsumer(
        {
          syncMany: (_o: string, targets: Array<{ sessionId: string }>) =>
            down
              ? Promise.reject(new ServiceUnavailableError('Database is unavailable'))
              : Promise.resolve(targets.map(({ sessionId }) => ({ sessionId, report: { put: 1, removed: 0, restated: 0 } }))),
        } as unknown as PartIngestion,
        () => ({}) as never,
        silentHarnessLogger,
        1,
        () => undefined,
        undefined,
        () => (down ? Promise.reject(new Error('ping failed')) : Promise.resolve()),
      );
      let beats = 0;
      const value = JSON.stringify({
        eventType: 'conversation.changed',
        payload: { orgId: 'o', sessionId: 's', kind: 'messages.added', messageIds: ['m'] },
      });
      const handled = withDeliveryHeartbeat(
        () => ((beats += 1), Promise.resolve()),
        () => consumer.handle({ key: 's', value }),
      );
      await clock.tickAsync(60_000);
      // Kafka fences a member after 30 s without one; a Redis claim idle 30 s goes to another consumer.
      expect(beats).to.be.at.least(60_000 / 10_000);
      down = false;
      await clock.tickAsync(20_000);
      await handled;
      const after = beats;
      await clock.tickAsync(30_000);
      expect(beats, 'no heartbeat once the delivery is done').to.equal(after);
    } finally {
      clock.restore();
    }
  });

  it('review #8109: a finished delivery leaves no stop listener behind', async () => {
    const consumer = new PartChangeConsumer(
      {
        syncMany: (_o: string, targets: Array<{ sessionId: string }>) =>
          Promise.resolve(targets.map(({ sessionId }) => ({ sessionId, report: { put: 1, removed: 0, restated: 0 } }))),
      } as unknown as PartIngestion,
      () => ({}) as never,
      silentHarnessLogger,
      1,
    );
    for (let i = 0; i < 50; i += 1) {
      const value = JSON.stringify({ eventType: 'conversation.changed', payload: { orgId: 'o', sessionId: `s${String(i)}`, kind: 'messages.added', messageIds: ['m'] } });
      await consumer.handle({ key: 's', value });
    }
    expect((consumer as unknown as { onStop: Set<unknown> }).onStop.size).to.equal(0);
  });

  it('review #8109: stop ends an outage wait and leaves its delivery unacknowledged; a consumer whose setup fails is released', async () => {
    let tries = 0;
    const consumer = new PartChangeConsumer(
      { syncMany: () => ((tries += 1), Promise.reject(new ServiceUnavailableError('down'))) } as unknown as PartIngestion,
      () => ({}) as never,
      silentHarnessLogger,
      1,
      () => undefined,
      () => new Promise<void>(() => undefined), // an outage wait that never ends on its own
      () => Promise.reject(new Error('ping failed')),
    );
    const value = JSON.stringify({ eventType: 'conversation.changed', payload: { orgId: 'o', sessionId: 's', kind: 'messages.added', messageIds: ['m'] } });
    const handled = consumer.handle({ key: 's', value }).then(
      () => 'acked',
      () => 'left for redelivery',
    );
    await new Promise((r) => setTimeout(r, 30));
    const triesBeforeStop = tries;
    await consumer.stop();
    expect(await handled).to.equal('left for redelivery');
    // Nothing is tried after stop: the outage wait it ended starts no further sync.
    await new Promise((r) => setTimeout(r, 30));
    expect(tries).to.equal(triesBeforeStop);

    let disconnected = 0;
    const failing = new PartChangeConsumer(
      { syncMany: () => Promise.resolve([]) } as unknown as PartIngestion,
      () =>
        ({
          connect: () => Promise.resolve(),
          subscribe: () => Promise.reject(new Error('NOGROUP')),
          isConnected: () => true,
          disconnect: () => ((disconnected += 1), Promise.resolve()),
        }) as never,
      silentHarnessLogger,
      1,
    );
    let failed = false;
    await failing.start().catch(() => (failed = true));
    expect([failed, disconnected]).to.deep.equal([true, 1]);
  });

  it('QA-P3-8: a batch that fails is split, so 30 healthy conversations register beside one that always fails', async () => {
    const registered = new Set<string>();
    const parked: string[] = [];
    const consumer = new PartChangeConsumer(
      {
        syncMany: (_o: string, targets: Array<{ sessionId: string }>) => {
          // A code fault that comes back every time, on any batch that holds the bad conversation.
          if (targets.some((t) => t.sessionId === 'bad')) return Promise.reject(new TypeError('x is undefined'));
          for (const t of targets) registered.add(t.sessionId);
          return Promise.resolve(targets.map(({ sessionId }) => ({ sessionId, report: { put: 1, removed: 0, restated: 0 } })));
        },
      } as unknown as PartIngestion,
      () => ({}) as never,
      silentHarnessLogger,
      1,
      (kind, reason) => void parked.push(`${kind}:${reason}`),
      () => Promise.resolve(),
    );
    const healthy = Array.from({ length: 30 }, (_, i) => `s${String(i)}`);
    const outcomes = await Promise.allSettled(
      ['bad', ...healthy].map((sessionId) => consumer.apply({ orgId: 'o', sessionId, kind: 'messages.added', messageIds: ['m'] })),
    );
    expect(outcomes.every((o) => o.status === 'fulfilled')).to.equal(true);
    expect([...registered].sort()).to.deep.equal([...healthy].sort());
    expect(parked).to.deep.equal(['retry_exhausted:TypeError']);
  });

  it('changes of one conversation that arrive while it is being applied are merged into one batch after it', async () => {
    const calls: Array<string[] | undefined> = [];
    let release: () => void = () => undefined;
    const first = new Promise<void>((resolve) => (release = resolve));
    const consumer = new PartChangeConsumer(
      {
        syncMany: async (_o: string, targets: Array<{ sessionId: string; messageIds?: string[] }>) => {
          for (const t of targets) calls.push(t.messageIds === undefined ? undefined : [...t.messageIds].sort());
          if (calls.length === 1) await first;
          return targets.map(({ sessionId }) => ({ sessionId, report: { put: 0, removed: 0, restated: 0 } }));
        },
      } as unknown as PartIngestion,
      () => ({}) as never,
      silentHarnessLogger,
      1,
    );
    const change = (ids: string[], kind = 'messages.added') => consumer.apply({ orgId: 'o', sessionId: 's', kind, messageIds: ids });
    const a = change(['m1']);
    while (calls.length === 0) await new Promise((r) => setTimeout(r, 1)); // the first batch is being applied
    const rest = [change(['m2']), change(['m3']), change([], 'session.sharing'), change(['m4'])];
    release();
    await Promise.all([a, ...rest]);
    expect(calls).to.deep.equal([['m1'], undefined]);
  });
});
