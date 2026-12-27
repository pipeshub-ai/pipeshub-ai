import { expect } from 'chai';
import sinon from 'sinon';
import { createOrgPurgeTask } from '../../../../src/modules/user_management/janitor/org-purge.task';
import { resolveDataRetention, DAY_MS } from '../../../../src/libs/janitor/data-retention';
import { AttemptLedger } from '../../../../src/libs/services/janitor/state';
import type { JanitorContext } from '../../../../src/libs/services/janitor/types';

const NOW = new Date('2026-11-26T12:00:00Z');

describe('orgPurge janitor task', () => {
  let repo: Record<'stampMissingDeletedAt' | 'listUndeactivated' | 'listEraseDue', sinon.SinonStub>;
  let advance: sinon.SinonStub;
  let deactivate: sinon.SinonStub;

  const ctx = (env: Record<string, string> = {}, dryRun = true): JanitorContext => ({
    settings: resolveDataRetention(undefined, env),
    task: { enabled: true, dryRun },
    cursor: {},
    attempts: new AttemptLedger({}, NOW.getTime()),
    now: NOW,
    logger: { info: sinon.stub(), warn: sinon.stub(), error: sinon.stub() } as never,
  });

  const task = () =>
    createOrgPurgeTask({
      repo: () => repo as never,
      eraser: () => ({ advance }) as never,
      lifecycle: () => ({ deactivate }) as never,
    });

  beforeEach(() => {
    repo = {
      stampMissingDeletedAt: sinon.stub().resolves(0),
      listUndeactivated: sinon.stub().resolves([]),
      listEraseDue: sinon.stub().resolves([]),
    };
    advance = sinon.stub().resolves('requested');
    deactivate = sinon.stub().resolves({ apps: 0, users: 0 });
  });

  it('is dry run by default and leased', () => {
    const t = task();
    expect(t.name).to.equal('orgPurge');
    expect(t.defaultDryRun).to.equal(true);
    expect(t.leased).to.equal(true);
  });

  it('phase 0 deactivates every deleted org once, even in dry run', async () => {
    repo.listUndeactivated.resolves([{ id: 'o1' }, { id: 'o2' }]);
    deactivate.onSecondCall().rejects(new Error('queue down'));
    const result = await task().runBatch(ctx());
    expect(deactivate.args).to.deep.equal([['o1'], ['o2']]);
    expect(result.failed).to.equal(1);
  });

  it('is not available where the store has no org erase repository', () => {
    const t = createOrgPurgeTask({ repo: () => null, eraser: () => null, lifecycle: () => null });
    expect(t.available()).to.equal(false);
    expect(task().available()).to.equal(true);
  });

  it('stamps legacy deletedAt', async () => {
    await task().runBatch(ctx());
    expect(repo.stampMissingDeletedAt.calledOnceWithExactly(NOW, 500)).to.equal(true);
  });

  it('selects only past-grace deleted orgs', async () => {
    repo.listEraseDue.resolves([{ id: 'o1' }]);
    await task().runBatch(ctx());
    const [cutoff, limit, now] = repo.listEraseDue.firstCall.args;
    expect(cutoff.getTime()).to.equal(NOW.getTime() - 30 * DAY_MS);
    expect(limit).to.equal(5);
    // the tick's time, so organisations still waiting out a failed final check are left out before the limit
    expect(now).to.equal(NOW);
    expect(advance.firstCall.args.slice(0, 1)).to.deep.equal(['o1']);
    expect(advance.firstCall.args[2]).to.deep.equal({ dryRun: true, mode: 'deleted' });
  });

  it('ORG_PURGE_GRACE_SECONDS override', async () => {
    await task().runBatch(ctx({ ORG_PURGE_GRACE_SECONDS: '120' }, false));
    expect(repo.listEraseDue.firstCall.args[0].getTime()).to.equal(NOW.getTime() - 120_000);
  });

  it('counts erased orgs and records failures per org', async () => {
    repo.listEraseDue.resolves([{ id: 'o1' }, { id: 'o2' }]);
    advance.onFirstCall().resolves('erased');
    advance.onSecondCall().rejects(new Error('kv down'));
    const c = ctx({}, false);
    const result = await task().runBatch(c);
    expect(result).to.include({ processed: 2, deleted: 1, failed: 1 });
    expect(c.attempts.attempts('org:o2')).to.equal(1);
    expect((c.logger.warn as sinon.SinonStub).firstCall.args[1]).to.include({ orgId: 'o2', error: 'kv down' });
  });

  it('does nothing until boot installed the eraser', async () => {
    const t = createOrgPurgeTask({
      repo: () => repo as never,
      eraser: () => null,
      lifecycle: () => ({ deactivate }) as never,
    });
    expect((await t.runBatch(ctx())).processed).to.equal(0);
    expect(repo.stampMissingDeletedAt.called).to.equal(false);
  });
});
