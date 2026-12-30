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
import { ConfigStoreUnavailable, SecretUnavailable } from '../../../../src/libs/errors/encryption.errors';
import { redactSecretsInText } from '../../../../src/libs/utils/log-redaction.utils';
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

  it('says at start what each override amounts to, and which ones are ignored', async () => {
    Object.assign(process.env, {
      DATA_RETENTION_MAIL_LOG_SECONDS: '30 days',
      DATA_RETENTION_SOFT_DELETE_GRACE_SECONDS: '60',
      DATA_RETENTION_USER_ACTIVITIES_SECONDS: '-5',
      JANITOR_MAIL_LOG_DRY_RUN: 'off',
      JANITOR_ORG_PURGE_DRY_RUN: ' No ',
      JANITOR_TOOLSET_CREDENTIAL_ORPHANS_DRY_RUN: '1',
    });
    const warnings: Array<{ message: string; meta: unknown }> = [];
    const logger = { info() {}, error() {}, debug() {}, warn: (message: string, meta: unknown) => { warnings.push({ message, meta }); } };
    const r = runner(fakeTask([]).task, { logger });
    r.start();
    await r.stop();
    const variables = [
      'DATA_RETENTION_MAIL_LOG_SECONDS (ignored, not a number)',
      'DATA_RETENTION_SOFT_DELETE_GRACE_SECONDS (60 s)',
      'DATA_RETENTION_USER_ACTIVITIES_SECONDS (0 s)',
      'JANITOR_MAIL_LOG_DRY_RUN (ignored, not true or false)',
      'JANITOR_ORG_PURGE_DRY_RUN (false)',
      'JANITOR_TOOLSET_CREDENTIAL_ORPHANS_DRY_RUN (true)',
    ];
    expect(warnings).to.deep.equal([{
      message: 'Janitor: these variables override the data retention settings, the floors and dry-run included',
      meta: { variables },
    }]);
    // the logger's redaction leaves them readable
    expect(variables.map(redactSecretsInText)).to.deep.equal(variables);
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

  describe('the level of a failure follows its class', () => {
    type Line = { level: string; message: string; meta: Record<string, unknown> };
    const recorder = () => {
      const lines: Line[] = [];
      const at = (level: string) => (message: string, meta: Record<string, unknown> = {}) => { lines.push({ level, message, meta }); };
      return { lines, logger: { info: at('info'), warn: at('warn'), error: at('error'), debug: at('debug') } };
    };
    const TICK = 'Janitor tick failed';
    const BATCH = 'Janitor batch failed; it resumes from its cursor';
    const SETTINGS = 'Janitor task skipped: the data retention settings could not be read';

    /** Runs the loop once, through `start`, with a state store whose reads fail with `error`. */
    const loopLine = async (error: Error): Promise<Line> => {
      const { lines, logger } = recorder();
      const { task } = fakeTask([]);
      const stateStore = Object.assign(new FakeKv(), { get: async () => { throw error; } });
      const r = runner(task, { logger, stateStore, startupGraceMs: 1, tickMs: 60_000 });
      r.start();
      try {
        for (let i = 0; i < 200 && !lines.some((l) => l.message === TICK); i += 1)
          await new Promise((resolve) => setTimeout(resolve, 5));
      } finally {
        await r.stop();
      }
      const found = lines.filter((l) => l.message === TICK);
      expect(found).to.have.length(1);
      return found[0]!;
    };

    it('a tick the settings store did not answer is a warning with its class and reason', async () => {
      const timedOut = await loopLine(new ConfigStoreUnavailable('k', { timedOut: true }));
      expect(timedOut.level).to.equal('warn');
      expect(timedOut.meta).to.include({ task: 'fakeTask', error_class: 'unavailable', reason: 'timeout' });
      expect(timedOut.meta.error).to.be.a('string');
      const lost = await loopLine(new ConfigStoreUnavailable('k', { cause: new Error('Connection is closed.') }));
      expect(lost.level).to.equal('warn');
      expect(lost.meta).to.include({ error_class: 'unavailable', reason: 'unreachable' });
    });

    it('a tick that fails on our own bug stays an error', async () => {
      const line = await loopLine(new TypeError('x is not a function'));
      expect(line.level).to.equal('error');
      expect(line.meta).to.include({ task: 'fakeTask', error: 'x is not a function', error_class: 'internal' });
      expect(line.meta).to.not.have.property('reason');
    });

    it('a batch: an outage is a warning, our own bug an error', async () => {
      for (const [error, level, errorClass] of [
        [new ConfigStoreUnavailable('k'), 'warn', 'unavailable'],
        [new Error('boom'), 'error', 'internal'],
      ] as const) {
        const { lines, logger } = recorder();
        const { task } = fakeTask([error]);
        kv = new FakeKv();
        expect(await runner(task, { logger }).tick(task)).to.equal(Outcome.FAILED);
        const line = lines.find((l) => l.message === BATCH);
        expect(line?.level).to.equal(level);
        expect(line?.meta).to.include({ task: 'fakeTask', consecutiveFailures: 1, error_class: errorClass });
      }
    });

    it('the settings: an outage is a warning, a value that cannot be decrypted an error', async () => {
      for (const [error, level, errorClass, reason] of [
        [new ConfigStoreUnavailable('k'), 'warn', 'unavailable', 'unreachable'],
        [new SecretUnavailable('tag_failure'), 'error', 'misconfigured', 'tag_failure'],
      ] as const) {
        const { lines, logger } = recorder();
        const { task } = fakeTask([]);
        kv = new FakeKv();
        const r = runner(task, { logger, readSettings: async () => { throw error; } });
        expect(await r.tick(task)).to.equal(Outcome.SETTINGS_UNREADABLE);
        const line = lines.find((l) => l.message === SETTINGS);
        expect(line?.level).to.equal(level);
        expect(line?.meta).to.include({ task: 'fakeTask', error_class: errorClass, reason });
      }
    });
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
