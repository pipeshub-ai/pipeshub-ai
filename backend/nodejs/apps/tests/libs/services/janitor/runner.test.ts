import { expect } from 'chai';
import { resolveDataRetention } from '../../../../src/libs/janitor/data-retention';
import {
  JanitorBatchResult,
  JanitorContext,
  JanitorLease,
  JanitorNotSetUpError,
  JanitorRunner,
  JanitorTask,
  Outcome,
  SETTINGS_RETRY_MS,
  kvLeaseFactory,
  nullLease,
  retentionEnvOverrides,
  stateKey,
} from '../../../../src/libs/services/janitor';
import { FakeKv, silentLogger } from './fake-kv';

const batch = (over: Partial<JanitorBatchResult> = {}): JanitorBatchResult => ({
  processed: 0, deleted: 0, skipped: 0, failed: 0, more: false, ...over,
});

function fakeTask(results: Array<JanitorBatchResult | Error>, over: Partial<JanitorTask> = {}) {
  const seen: JanitorContext[] = [];
  const task: JanitorTask = {
    name: 'fakeTask',
    intervalMs: 3600_000,
    leased: true,
    defaultEnabled: true,
    defaultDryRun: true,
    settingKeys: [],
    available: () => true,
    async runBatch(ctx) {
      seen.push(ctx);
      const next = results.shift() ?? batch();
      if (next instanceof Error) throw next;
      return next;
    },
    ...over,
  };
  return { task, seen };
}

function leaseStub(over: Partial<JanitorLease> = {}) {
  const calls = { acquire: 0, refresh: 0, release: 0, created: 0 };
  const lease: JanitorLease = {
    tryAcquire: async () => { calls.acquire += 1; return true; },
    refresh: async () => { calls.refresh += 1; return true; },
    release: async () => { calls.release += 1; },
    ...over,
  };
  return { lease, calls, factory: () => { calls.created += 1; return lease; } };
}

describe('JanitorRunner', () => {
  let kv: FakeKv;
  let now: number;
  let savedEnv: NodeJS.ProcessEnv;
  beforeEach(() => {
    kv = new FakeKv();
    now = 1_000_000_000_000;
    savedEnv = { ...process.env };
    for (const k of Object.keys(process.env)) if (k.startsWith('JANITOR_') || k.startsWith('DATA_RETENTION_')) delete process.env[k];
  });
  afterEach(() => { process.env = savedEnv; });

  const runner = (task: JanitorTask, over: Record<string, unknown> = {}) =>
    new JanitorRunner({
      tasks: [task],
      settingsStore: async () => kv,
      stateStore: kv,
      lease: leaseStub().factory,
      logger: silentLogger(),
      clock: () => now,
      readSettings: async () => resolveDataRetention({}, process.env),
      ...over,
    });

  const state = () => kv.json(stateKey('fakeTask'));

  it('skips a task that is not due without touching its lease', async () => {
    kv.data.set(stateKey('fakeTask'), JSON.stringify({ lastRunAt: now - 1000, lastOutcome: 'finished' }));
    const { task, seen } = fakeTask([batch()]);
    const l = leaseStub();
    expect(await runner(task, { lease: l.factory }).tick(task)).to.equal(Outcome.NOT_DUE);
    expect(l.calls.created + l.calls.acquire).to.equal(0);
    expect(seen).to.have.length(0);
  });

  it('runs nothing without the lease', async () => {
    const { task, seen } = fakeTask([batch()]);
    const l = leaseStub({ tryAcquire: async () => false });
    expect(await runner(task, { lease: l.factory }).tick(task)).to.equal(Outcome.NOT_LEADER);
    expect(seen).to.have.length(0);
    expect(kv.data.has(stateKey('fakeTask'))).to.equal(false);
  });

  it('records a disabled task and runs no batch', async () => {
    const { task, seen } = fakeTask([batch()]);
    const r = runner(task, { readSettings: async () => resolveDataRetention({ tasks: { fakeTask: { enabled: false } } }, {}) });
    expect(await r.tick(task)).to.equal(Outcome.DISABLED);
    expect(seen).to.have.length(0);
    expect(state()).to.include({ lastOutcome: 'disabled', enabled: false, service: 'node' });
  });

  it('saves the cursor after each batch, so a crash resumes from it', async () => {
    const { task, seen } = fakeTask([
      batch({ processed: 2, deleted: 2, more: true, cursor: { after: 'a' } }),
      batch({ processed: 2, deleted: 1, skipped: 1, more: true, cursor: { after: 'b' } }),
      batch({ processed: 1, deleted: 1, cursor: { after: 'c' } }),
    ]);
    expect(await runner(task).tick(task)).to.equal(Outcome.FINISHED);
    const saves = kv.sets.filter((s) => s.key === stateKey('fakeTask')).map((s) => JSON.parse(s.value).cursor);
    expect(saves).to.deep.equal([{ after: 'a' }, { after: 'b' }, { after: 'c' }]);
    expect(seen.map((c) => c.cursor)).to.deep.equal([{}, { after: 'a' }, { after: 'b' }]);
    expect(state().lastCounts).to.deep.equal({ processed: 5, deleted: 4, skipped: 1, failed: 0 });
    expect(state().lastFinishedAt).to.equal(now);
  });

  it('resumes from the saved cursor on the next tick after a pause', async () => {
    const { task, seen } = fakeTask([
      batch({ more: true, cursor: { after: 'a' } }),
      batch({ more: true, cursor: { after: 'b' } }),
      batch({ cursor: { after: 'c' } }),
    ]);
    const r = runner(task, { maxBatchesPerTick: 2 });
    expect(await r.tick(task)).to.equal(Outcome.PAUSED);
    expect(state()).to.include({ lastOutcome: 'paused' });
    expect(state().cursor).to.deep.equal({ after: 'b' });
    expect(await r.tick(task)).to.equal(Outcome.FINISHED);
    expect(seen[2]!.cursor).to.deep.equal({ after: 'b' });
  });

  it('pauses when the time budget is spent', async () => {
    const { task } = fakeTask([batch({ more: true }), batch({ more: true })], {
      runBatch: async () => { now += 400_000; return batch({ more: true }); },
    });
    expect(await runner(task).tick(task)).to.equal(Outcome.PAUSED);
  });

  it('stops before the next batch once the lease is lost', async () => {
    const { task, seen } = fakeTask([batch({ more: true, cursor: { after: 'a' } }), batch()]);
    const l = leaseStub({ refresh: async () => false });
    expect(await runner(task, { lease: l.factory }).tick(task)).to.equal(Outcome.LOST_LEASE);
    expect(seen).to.have.length(1);
    expect(state().cursor).to.deep.equal({ after: 'a' });
    expect(l.calls.release).to.equal(1);
  });

  it('a run cut short resumes on the next tick, inside its interval', async () => {
    const { task, seen } = fakeTask([batch({ more: true, cursor: { after: 'a' } }), batch()]);
    let refreshes = 0;
    const l = leaseStub({ refresh: async () => (refreshes += 1) > 1 });
    const r = runner(task, { lease: l.factory });
    expect(await r.tick(task)).to.equal(Outcome.LOST_LEASE);
    expect(state()).to.include({ lastOutcome: 'running' });
    expect(await r.tick(task)).to.equal(Outcome.FINISHED);
    expect(seen[1]!.cursor).to.deep.equal({ after: 'a' });
  });

  it('fails a batch that outlasts the tick budget, so the lease is not outrun', async () => {
    const { task } = fakeTask([], { runBatch: () => new Promise<JanitorBatchResult>(() => undefined) });
    expect(await runner(task, { maxTickMs: 20 }).tick(task)).to.equal(Outcome.FAILED);
    expect(state()).to.include({ lastOutcome: 'failed', consecutiveFailures: 1 });
  });

  it('tells a batch it gave up on, before it releases the lease, so the batch writes nothing more', async () => {
    const events: string[] = [];
    const l = leaseStub({ release: async () => { events.push('release'); } });
    const { task } = fakeTask([], {
      runBatch: (ctx) => {
        ctx.signal?.addEventListener('abort', () => events.push('abort'));
        return new Promise<JanitorBatchResult>(() => undefined);
      },
    });
    expect(await runner(task, { maxTickMs: 20, lease: l.factory }).tick(task)).to.equal(Outcome.FAILED);
    expect(events).to.deep.equal(['abort', 'release']);
  });

  it('fails a batch that answers from its abort listener at the deadline; its partial result is not saved', async () => {
    const { task } = fakeTask([], {
      runBatch: (ctx) =>
        new Promise<JanitorBatchResult>((resolve) => {
          ctx.signal?.addEventListener('abort', () => resolve(batch({ cursor: { after: 'partial' } })));
        }),
    });
    expect(await runner(task, { maxTickMs: 20 }).tick(task)).to.equal(Outcome.FAILED);
    expect(state()).to.include({ lastOutcome: 'failed' });
    expect(state().cursor).to.not.deep.equal({ after: 'partial' });
  });

  it('a batch that throws before it returns leaves no timer to reject later', async () => {
    const unhandled: unknown[] = [];
    const listeners = process.listeners('unhandledRejection');
    process.removeAllListeners('unhandledRejection');
    const record = (reason: unknown) => unhandled.push(reason);
    process.on('unhandledRejection', record);
    try {
      const { task } = fakeTask([], {
        runBatch: () => { throw new Error('boom'); },
      });
      expect(await runner(task, { maxTickMs: 20 }).tick(task)).to.equal(Outcome.FAILED);
      await new Promise((resolve) => setTimeout(resolve, 60));
    } finally {
      process.removeListener('unhandledRejection', record);
      for (const listener of listeners) process.on('unhandledRejection', listener);
    }
    expect(unhandled).to.deep.equal([]);
  });

  it('a batch that ends in time is not told to stop', async () => {
    const { task, seen } = fakeTask([batch()]);
    expect(await runner(task).tick(task)).to.equal(Outcome.FINISHED);
    expect(seen[0]!.signal?.aborted).to.equal(false);
  });

  it('lists the variables that override the retention settings', () => {
    expect(retentionEnvOverrides({
      DATA_RETENTION_SOFT_DELETE_GRACE_SECONDS: '60',
      JANITOR_MAIL_LOG_DRY_RUN: 'false',
      JANITOR_TICK_SECONDS: '5',
      DATA_RETENTION_MAIL_LOG_DAYS_SECONDS: ' ',
    })).to.deep.equal(['DATA_RETENTION_SOFT_DELETE_GRACE_SECONDS', 'JANITOR_MAIL_LOG_DRY_RUN']);
  });

  it('counts a failed batch and backs off before the next try', async () => {
    const { task } = fakeTask([new Error('boom'), new Error('boom')], { intervalMs: 3600_000 });
    const r = runner(task);
    expect(await r.tick(task)).to.equal(Outcome.FAILED);
    expect(state()).to.include({ lastOutcome: 'failed', consecutiveFailures: 1, nextAt: now + 120_000 });
    expect(await r.tick(task)).to.equal(Outcome.NOT_DUE);
    now += 120_000;
    expect(await r.tick(task)).to.equal(Outcome.FAILED);
    expect(state()).to.include({ consecutiveFailures: 2, nextAt: now + 240_000 });
  });

  it('runs nothing when the settings cannot be read', async () => {
    const { task, seen } = fakeTask([batch()]);
    const r = runner(task, { readSettings: async () => { throw new Error('cannot decrypt'); } });
    expect(await r.tick(task)).to.equal(Outcome.SETTINGS_UNREADABLE);
    expect(seen).to.have.length(0);
    expect(state()).to.include({ lastOutcome: 'settings_unreadable' });
  });

  it('logs nothing at error level while nothing is set up, and an unreadable store at error', async () => {
    const { task } = fakeTask([batch()]);
    const errors: unknown[] = [];
    const logger = { ...silentLogger(), error: (...a: unknown[]) => { errors.push(a); } };
    const notSetUp = runner(task, { logger, readSettings: async () => { throw new JanitorNotSetUpError(); } } as never);
    expect(await notSetUp.tick(task)).to.equal(Outcome.SETTINGS_UNREADABLE);
    expect(errors).to.have.length(0);
    now += SETTINGS_RETRY_MS;
    const broken = runner(task, { logger, readSettings: async () => { throw new Error('cannot decrypt'); } } as never);
    expect(await broken.tick(task)).to.equal(Outcome.SETTINGS_UNREADABLE);
    expect(errors).to.have.length(1);
  });

  it('a paused walk skipped on unreadable settings resumes from its cursor after a short retry', async () => {
    const { task, seen } = fakeTask([
      batch({ more: true, cursor: { after: 'a' } }),
      batch({ cursor: { after: 'b' } }),
    ], { intervalMs: 24 * 3600_000 });
    let readable = true;
    const r = runner(task, {
      maxBatchesPerTick: 1,
      readSettings: async () => {
        if (!readable) throw new Error('cannot decrypt');
        return resolveDataRetention({}, process.env);
      },
    });
    expect(await r.tick(task)).to.equal(Outcome.PAUSED);
    readable = false;
    now += 1000;
    expect(await r.tick(task)).to.equal(Outcome.SETTINGS_UNREADABLE);
    readable = true;
    expect(await r.tick(task)).to.equal(Outcome.NOT_DUE);
    now += 60_000;
    expect(await r.tick(task)).to.equal(Outcome.FINISHED);
    expect(seen[1]!.cursor).to.deep.equal({ after: 'a' });
  });

  it('a state that cannot be read skips the tick', async () => {
    kv.failGet = /\/state$/;
    const { task, seen } = fakeTask([batch()]);
    let error: unknown;
    try { await runner(task).tick(task); } catch (e) { error = e; }
    expect(error).to.be.instanceOf(Error);
    expect(seen).to.have.length(0);
  });

  it('passes dry-run to the task and records it in the state', async () => {
    const { task, seen } = fakeTask([batch({ processed: 3, deleted: 3 })]);
    expect(await runner(task).tick(task)).to.equal(Outcome.FINISHED);
    expect(seen[0]!.task).to.deep.equal({ enabled: true, dryRun: true });
    expect(state()).to.include({ dryRun: true });
    expect(state().lastCounts).to.include({ deleted: 3 });
    process.env.JANITOR_FAKE_TASK_DRY_RUN = 'false';
    now += 3600_000;
    await runner(task).tick(task);
    expect(seen[1]!.task.dryRun).to.equal(false);
  });

  it('an unleased task never asks for a lease', async () => {
    const { task } = fakeTask([batch()], { leased: false });
    const l = leaseStub();
    expect(await runner(task, { lease: l.factory }).tick(task)).to.equal(Outcome.FINISHED);
    expect(l.calls.created).to.equal(0);
    expect(nullLease).to.be.an('object');
  });

  it('JANITOR_<TASK>_INTERVAL_SECONDS overrides the schedule', async () => {
    kv.data.set(stateKey('fakeTask'), JSON.stringify({ lastRunAt: now - 31_000, lastOutcome: 'finished' }));
    const { task } = fakeTask([batch()]);
    expect(await runner(task).tick(task)).to.equal(Outcome.NOT_DUE);
    process.env.JANITOR_FAKE_TASK_INTERVAL_SECONDS = '30';
    expect(await runner(task).tick(task)).to.equal(Outcome.FINISHED);
  });

  it('two runners on one store: only one holds the lease at a time', async () => {
    const lease = kvLeaseFactory(kv, { clock: () => now });
    const a = lease('fakeTask', 'a');
    const b = lease('fakeTask', 'b');
    expect(await a.tryAcquire()).to.equal(true);
    expect(await b.tryAcquire()).to.equal(false);
    await a.release();
    expect(await b.tryAcquire()).to.equal(true);
  });
});
