import { expect } from 'chai';
import { resolveDataRetention } from '../../../../src/libs/janitor/data-retention';
import { AttemptLedger, buildJanitorTasks, JanitorTask } from '../../../../src/libs/services/janitor';
import { TtlSweeper, createRetentionSweepTask, createTtlSweepTask } from '../../../../src/libs/services/ttl-sweeper.service';
import { silentLogger } from './fake-kv';

const BATCH = 5000;

/** A sweeper whose jobs unit answers from `rowsFor(sql)`; records each statement. */
function sweeperWith(rowsFor: (sql: string) => number) {
  const sweeper = new TtlSweeper(silentLogger(), 60_000, () => new Date(1_700_000_000_000));
  const statements: string[] = [];
  const unit = async (fn: (k: unknown) => Promise<unknown>) =>
    fn({
      query: async (sql: string) => {
        statements.push(sql);
        const n = rowsFor(sql);
        return { rowCount: n, rows: [{ n }] };
      },
    });
  const s = sweeper as unknown as { inJobs: unknown; inOrg: unknown; orgIds: unknown };
  s.inJobs = unit;
  s.inOrg = (_org: string, fn: (k: unknown) => Promise<unknown>) => unit(fn);
  s.orgIds = async () => ['o1'];
  return { sweeper, statements };
}

const ctx = (dryRun = false) => ({
  settings: resolveDataRetention({}, {}),
  task: { enabled: true, dryRun },
  cursor: {},
  attempts: new AttemptLedger({}, 0),
  now: new Date(),
  logger: silentLogger(),
});

describe('ttlSweep janitor task', () => {
  let saved: NodeJS.ProcessEnv;
  beforeEach(() => { saved = { ...process.env }; });
  afterEach(() => { process.env = saved; });

  it('runs one batch per target and asks for more when a target removed a full batch', async () => {
    const { sweeper, statements } = sweeperWith((sql) => (sql.includes('ttl_sweep_outbox') ? BATCH : 0));
    const result = await createTtlSweepTask(silentLogger(), sweeper).runBatch(ctx());
    expect(result).to.include({ more: true, deleted: BATCH, processed: BATCH, failed: 0 });
    expect(statements.filter((s) => s.includes('ttl_sweep_outbox'))).to.have.length(1);
  });

  it('reports no more when every target removed less than a batch, and counts failed targets', async () => {
    const { sweeper } = sweeperWith((sql) => {
      if (sql.includes('ttl_sweep_notifications')) throw new Error('lock timeout');
      return 3;
    });
    const result = await createTtlSweepTask(silentLogger(), sweeper).runBatch(ctx());
    expect(result.more).to.equal(false);
    expect(result.failed).to.equal(1);
    expect(result.deleted).to.be.greaterThan(0);
  });

  it('sweepOnce still loops a target until it is done', async () => {
    let outbox = 0;
    const { sweeper } = sweeperWith((sql) => (sql.includes('ttl_sweep_outbox') && outbox++ < 2 ? BATCH : 0));
    const removed = await sweeper.sweepOnce();
    expect(removed.outbox).to.equal(2 * BATCH);
  });

  it('deletes nothing in dry-run', async () => {
    const { sweeper, statements } = sweeperWith(() => BATCH);
    const result = await createTtlSweepTask(silentLogger(), sweeper).runBatch(ctx(true));
    expect(result).to.include({ deleted: 0, more: false });
    expect(statements).to.have.length(0);
  });

  it('is unavailable without PG_JOBS_URL, and unleased as before', () => {
    delete process.env.PG_JOBS_URL;
    const task = createTtlSweepTask(silentLogger());
    expect(task.available()).to.equal(false);
    expect(task).to.include({ name: 'ttlSweep', leased: false, defaultDryRun: false });
  });
});

describe('retentionSweep janitor task', () => {
  const NEW = ['used_reset_links', 'docstore_changes', 'slack_threads'];

  it('ttlSweep leaves the targets nothing removed before to retentionSweep', async () => {
    const { sweeper, statements } = sweeperWith(() => 1);
    await createTtlSweepTask(silentLogger(), sweeper).runBatch(ctx());
    for (const name of NEW) expect(statements.some((s) => s.includes(name))).to.equal(false);
  });

  it('starts in dry-run, where it only counts its targets', async () => {
    const task = createRetentionSweepTask(silentLogger());
    expect(task).to.include({ name: 'retentionSweep', defaultDryRun: true });
    const { sweeper, statements } = sweeperWith(() => 7);
    const result = await createRetentionSweepTask(silentLogger(), sweeper).runBatch(ctx(true));
    expect(result).to.include({ deleted: 3 * 7, more: false, failed: 0 });
    expect(statements).to.have.length(3);
    expect(statements.every((s) => s.includes('ttl_count_') && !s.includes('DELETE'))).to.equal(true);
  });

  it('deletes its targets once live, and only those', async () => {
    const { sweeper, statements } = sweeperWith((sql) => (sql.includes('ttl_sweep_slack_threads') ? BATCH : 1));
    const result = await createRetentionSweepTask(silentLogger(), sweeper).runBatch(ctx());
    expect(result).to.include({ more: true, deleted: BATCH + 2 });
    expect(statements).to.have.length(3);
    expect(statements.every((s) => s.includes('DELETE') && NEW.some((n) => s.includes(n)))).to.equal(true);
  });
});

describe('janitor registry', () => {
  const deps = { logger: silentLogger(), kv: {} as never };
  let saved: NodeJS.ProcessEnv;
  beforeEach(() => { saved = { ...process.env }; });
  afterEach(() => { process.env = saved; });
  const extra = (name: string, available = true): JanitorTask => ({
    name, intervalMs: 1, leased: true, defaultEnabled: true, defaultDryRun: true, settingKeys: [],
    available: () => available, runBatch: async () => ({ processed: 0, deleted: 0, skipped: 0, failed: 0, more: false }),
  });

  it('appends the edition tasks after the shared ones and drops unavailable tasks', () => {
    delete process.env.PG_JOBS_URL;
    delete process.env.DOC_STORE;
    const names = buildJanitorTasks(deps, { janitorTasks: () => [extra('editionTask'), extra('offTask', false)] }).map((t) => t.name);
    expect(names).to.include('nodeHeartbeat');
    expect(names).to.not.include('ttlSweep');
    expect(names).to.not.include('offTask');
    expect(names[names.length - 1]).to.equal('editionTask');
    expect(names).to.not.include('retentionSweep');
    expect(names).to.include.members(['userActivities', 'mailLog', 'oauthApps', 'userPurge', 'groupPurge', 'orgPurge']);
  });

  it('on PostgreSQL without the jobs role, only the tasks that need no cross-organisation reads run (mailLog works org by org)', () => {
    delete process.env.PG_JOBS_URL;
    process.env.DOC_STORE = 'postgres';
    expect(buildJanitorTasks(deps).map((t) => t.name)).to.deep.equal(['nodeHeartbeat', 'mailLog']);
    expect(buildJanitorTasks({ ...deps, appConfig: {} as never }).map((t) => t.name)).to.include('projectFileAccess');
  });

  it('on PostgreSQL without the jobs role, warns at start naming the tasks that do not run; not on MongoDB', () => {
    const warned: unknown[][] = [];
    const logger = { info() {}, warn: (...args: unknown[]) => warned.push(args), error() {}, debug() {} } as never;
    delete process.env.PG_JOBS_URL;
    process.env.DOC_STORE = 'postgres';
    buildJanitorTasks({ ...deps, logger }, { janitorTasks: () => [extra('offTask', false)] });
    expect(warned).to.have.length(1);
    expect((warned[0]![1] as { tasks: string[] }).tasks).to.include.members(['userPurge', 'offTask']);
    delete process.env.DOC_STORE;
    buildJanitorTasks({ ...deps, logger }, { janitorTasks: () => [extra('offTask', false)] });
    expect(warned).to.have.length(1);
  });

  it('refuses duplicate and badly formed names', () => {
    expect(() => buildJanitorTasks(deps, { janitorTasks: () => [extra('nodeHeartbeat')] })).to.throw(/two janitor tasks/);
    expect(() => buildJanitorTasks(deps, { janitorTasks: () => [extra('Bad_name')] })).to.throw(/camelCase/);
  });
});
