import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { resolveDataRetention } from '../../../../src/libs/janitor/data-retention';
import { AttemptLedger, buildJanitorTasks } from '../../../../src/libs/services/janitor';
import { createFileVersionsTask } from '../../../../src/libs/services/janitor/file-versions.task';
import { silentLogger } from './fake-kv';

const deps = { logger: silentLogger(), kv: {} as never };

const versioned = (id: string, count: number) => ({
  _id: id,
  orgId: 'o',
  isVersionedFile: true,
  s3: { url: `https://b/${id}/current` },
  versionHistory: Array.from({ length: count }, (_, i) => ({ version: i, s3: { url: `https://b/${id}/v${i}` } })),
});

const ctx = (cursor: Record<string, unknown> = {}, dryRun = false, attempts = new AttemptLedger({}, 0)) => ({
  settings: resolveDataRetention({ fileVersionsKeep: 2 }, {}),
  task: { enabled: true, dryRun },
  cursor,
  attempts,
  now: new Date(),
  logger: silentLogger(),
});

function setup(pages: Record<string, unknown[][]>) {
  const adapter = { deleteObject: sinon.stub().resolves() };
  const storageOf: string[] = [];
  const calls: Array<{ orgId: string; keep: number; after?: string; limit: number }> = [];
  const repo = {
    pageOverVersioned: sinon.stub().callsFake(async (orgId: string, keep: number, after: string | undefined, limit: number) => {
      calls.push({ orgId, keep, after, limit });
      return pages[orgId]?.shift() ?? [];
    }),
    markVersionsPruned: sinon.stub().resolves(true),
  };
  const task = createFileVersionsTask(deps, {
    adapter: async (orgId: string) => {
      storageOf.push(orgId);
      return adapter as never;
    },
    repo: () => repo as never,
    listOrgIds: async () => Object.keys(pages),
  });
  return { task, adapter, repo, calls, storageOf };
}

describe('fileVersions janitor task', () => {
  let saved: NodeJS.ProcessEnv;
  beforeEach(() => { saved = { ...process.env }; });
  afterEach(() => { process.env = saved; sinon.restore(); });

  it('ships dry-run, leased, daily, reading fileVersionsKeep', () => {
    const { task } = setup({});
    expect(task).to.include({ name: 'fileVersions', leased: true, defaultEnabled: true, defaultDryRun: true, intervalMs: 86_400_000 });
    expect(task.settingKeys).to.deep.equal(['fileVersionsKeep']);
  });

  it('is available on MongoDB, and on PostgreSQL only with PG_JOBS_URL', () => {
    const { task } = setup({});
    delete process.env.DOC_STORE;
    expect(task.available()).to.equal(true);
    process.env.DOC_STORE = 'postgres';
    delete process.env.PG_JOBS_URL;
    expect(task.available()).to.equal(false);
    process.env.PG_JOBS_URL = 'postgres://x';
    expect(task.available()).to.equal(true);
  });

  it('prunes one org page per batch and moves to the next org', async () => {
    const { task, adapter, repo, calls, storageOf } = setup({ o1: [[versioned('a', 4)]], o2: [[versioned('b', 3)]] });
    const first = await task.runBatch(ctx());
    expect(first).to.deep.include({ processed: 1, deleted: 2, failed: 0, more: true });
    expect(first.cursor).to.deep.equal({ orgIds: ['o1', 'o2'], orgIndex: 1 });
    expect(calls[0]).to.deep.equal({ orgId: 'o1', keep: 2, after: undefined, limit: 200 });
    expect(repo.markVersionsPruned.firstCall.args.slice(0, 3)).to.deep.equal(['o1', 'a', [0, 1]]);

    const second = await task.runBatch(ctx(first.cursor));
    expect(second).to.deep.include({ processed: 1, deleted: 1, more: false });
    expect(second.cursor).to.deep.equal({});
    expect(adapter.deleteObject.callCount).to.equal(3);
    // Each org's versions are removed from that org's own storage.
    expect(storageOf).to.deep.equal(['o1', 'o2']);
  });

  it('continues within an org after a full page', async () => {
    const full = Array.from({ length: 200 }, (_, i) => versioned(`d${String(i).padStart(3, '0')}`, 2));
    const { task, calls } = setup({ o1: [full, []] });
    const first = await task.runBatch(ctx());
    expect(first.more).to.equal(true);
    expect(first.cursor).to.deep.equal({ orgIds: ['o1'], orgIndex: 0, afterId: 'd199' });
    await task.runBatch(ctx(first.cursor));
    expect(calls[1]!.after).to.equal('d199');
  });

  it('removes nothing on a dry run and counts would-removes', async () => {
    const { task, adapter, repo, storageOf } = setup({ o1: [[versioned('a', 5)]] });
    const result = await task.runBatch(ctx({}, true));
    expect(storageOf).to.deep.equal([]);
    expect(result.deleted).to.equal(3);
    expect(adapter.deleteObject.called).to.equal(false);
    expect(repo.markVersionsPruned.called).to.equal(false);
  });

  it('records a failing document and skips it once blocked', async () => {
    const { task, adapter } = setup({ o1: [[versioned('a', 3)], [versioned('a', 3)]] });
    adapter.deleteObject.rejects(new Error('denied'));
    const attempts = new AttemptLedger({}, 0, { maxAttempts: 1 });
    const first = await task.runBatch(ctx({}, false, attempts));
    expect(first).to.deep.include({ failed: 1, deleted: 0 });
    const again = await task.runBatch(ctx({}, false, attempts));
    expect(again).to.deep.include({ processed: 0, skipped: 1 });
  });

  it('is registered with the shared tasks', () => {
    delete process.env.DOC_STORE;
    expect(buildJanitorTasks(deps).map((t) => t.name)).to.include('fileVersions');
  });
});
