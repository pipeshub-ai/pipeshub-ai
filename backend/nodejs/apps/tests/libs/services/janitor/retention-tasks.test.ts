import { expect } from 'chai';
import sinon from 'sinon';
import { resolveDataRetention } from '../../../../src/libs/janitor/data-retention';
import { setActivityRepository, type ActivityRepository } from '../../../../src/libs/repositories/activity';
import { setMailLogRepository, type MailLogRepository } from '../../../../src/libs/repositories/mail-log';
import { setOAuthAppRepository, type OAuthAppPurgeCandidate, type OAuthAppRepository } from '../../../../src/libs/repositories/oauth-app';
import { setOAuthTokenRepository, type OAuthTokenRepository } from '../../../../src/libs/repositories/oauth-token';
import { getCurrentOrgId } from '../../../../src/libs/context/orgContext';
import { AttemptLedger } from '../../../../src/libs/services/janitor';
import { createUserActivitiesTask } from '../../../../src/libs/services/janitor/user-activities.task';
import { mailLogTask } from '../../../../src/libs/services/janitor/mail-log.task';
import { oauthAppsTask } from '../../../../src/libs/services/janitor/oauth-apps.task';
import { silentLogger } from './fake-kv';

const DAY = 24 * 3600_000;
const now = new Date('2026-06-15T12:00:00Z');

const ctx = (opts: { dryRun?: boolean; cursor?: Record<string, unknown>; attempts?: AttemptLedger } = {}) => ({
  settings: resolveDataRetention({}, {}),
  task: { enabled: true, dryRun: opts.dryRun ?? false },
  cursor: opts.cursor ?? {},
  attempts: opts.attempts ?? new AttemptLedger({}, now.getTime()),
  now,
  logger: silentLogger(),
});

describe('janitor retention tasks', () => {
  let saved: NodeJS.ProcessEnv;
  beforeEach(() => { saved = { ...process.env }; });
  afterEach(() => {
    process.env = saved;
    sinon.restore();
    setActivityRepository();
    setMailLogRepository();
    setOAuthAppRepository();
    setOAuthTokenRepository();
  });

  describe('userActivities', () => {
    it('purges past userActivitiesDays from the stored cursor and saves the next one', async () => {
      const purgeBatch = sinon.stub().resolves({ scanned: 2000, deleted: 1500, kept: 500, next: 'pos-2' });
      setActivityRepository({ purgeBatch } as unknown as ActivityRepository);
      const result = await createUserActivitiesTask().runBatch(ctx({ cursor: { after: 'pos-1' } }));
      expect(purgeBatch.firstCall.args[0]).to.deep.equal({
        cutoff: new Date(now.getTime() - 180 * DAY), limit: 2000, after: 'pos-1', dryRun: false,
      });
      expect(result).to.deep.equal({ processed: 2000, deleted: 1500, skipped: 500, failed: 0, more: true, cursor: { after: 'pos-2' } });
    });

    it('clears the cursor at the end and passes dry-run through', async () => {
      const purgeBatch = sinon.stub().resolves({ scanned: 3, deleted: 1, kept: 2, next: null });
      setActivityRepository({ purgeBatch } as unknown as ActivityRepository);
      const result = await createUserActivitiesTask().runBatch(ctx({ dryRun: true }));
      expect(purgeBatch.firstCall.args[0]).to.include({ dryRun: true, after: undefined });
      expect(result).to.include({ more: false, deleted: 1 });
      expect(result.cursor).to.deep.equal({});
    });

    it('starts in dry-run on MongoDB only: PostgreSQL trimmed this history before', () => {
      delete process.env.DOC_STORE;
      expect(createUserActivitiesTask()).to.include({ defaultDryRun: true, leased: true });
      process.env.DOC_STORE = 'postgres';
      expect(createUserActivitiesTask().defaultDryRun).to.equal(false);
      delete process.env.PG_JOBS_URL;
      expect(createUserActivitiesTask().available()).to.equal(false);
    });
  });

  describe('mailLog', () => {
    it('deletes past mailLogDays and asks for more while batches come back full', async () => {
      const purgeBatch = sinon.stub().resolves({ deleted: 5000 });
      setMailLogRepository({ purgeBatch } as unknown as MailLogRepository);
      const result = await mailLogTask.runBatch(ctx());
      expect(purgeBatch.firstCall.args[0]).to.deep.equal({ cutoff: new Date(now.getTime() - 90 * DAY), limit: 5000, dryRun: false });
      expect(result).to.include({ deleted: 5000, more: true });
      expect(mailLogTask.defaultDryRun).to.equal(false);
    });

    it('a dry-run count never asks for another batch', async () => {
      setMailLogRepository({ purgeBatch: sinon.stub().resolves({ deleted: 5000 }) } as unknown as MailLogRepository);
      expect(await mailLogTask.runBatch(ctx({ dryRun: true }))).to.include({ deleted: 5000, more: false });
    });
  });

  describe('oauthApps', () => {
    const cand = (n: number, reason: 'deleted' | 'dynamic' = 'deleted'): OAuthAppPurgeCandidate => ({
      orgId: 'a'.repeat(24), id: `app-${String(n)}`, clientId: `client-${String(n)}`, reason, cursor: `c-${String(n)}`,
    });
    let apps: { purgeCandidates: sinon.SinonStub; hardDelete: sinon.SinonStub };
    let tokens: { hasGrantRowsSince: sinon.SinonStub; revokeAllForClient: sinon.SinonStub; deleteUnusedCodesForClient: sinon.SinonStub };
    beforeEach(() => {
      apps = { purgeCandidates: sinon.stub(), hardDelete: sinon.stub().resolves(true) };
      tokens = {
        hasGrantRowsSince: sinon.stub().resolves(false),
        revokeAllForClient: sinon.stub().resolves(),
        deleteUnusedCodesForClient: sinon.stub().resolves(),
      };
      setOAuthAppRepository(apps as unknown as OAuthAppRepository);
      setOAuthTokenRepository(tokens as unknown as OAuthTokenRepository);
    });

    it('clears tokens and codes before the app row, as the app organisation', async () => {
      apps.purgeCandidates.resolves([cand(1)]);
      const orgs: Array<string | undefined> = [];
      tokens.revokeAllForClient.callsFake(async () => { orgs.push(getCurrentOrgId()); });
      const result = await oauthAppsTask.runBatch(ctx());
      const cutoff = new Date(now.getTime() - 30 * DAY);
      expect(apps.purgeCandidates.firstCall.args[0]).to.deep.equal({ deletedBefore: cutoff, dynamicCreatedBefore: cutoff, after: undefined, limit: 200 });
      expect(tokens.hasGrantRowsSince.firstCall.args).to.deep.equal(['client-1', cutoff]);
      expect(tokens.revokeAllForClient.calledBefore(apps.hardDelete)).to.equal(true);
      expect(tokens.deleteUnusedCodesForClient.calledBefore(apps.hardDelete)).to.equal(true);
      expect(apps.hardDelete.firstCall.args).to.deep.equal(['a'.repeat(24), 'app-1']);
      expect(orgs).to.deep.equal(['a'.repeat(24)]);
      expect(result).to.deep.include({ processed: 1, deleted: 1, skipped: 0, failed: 0, more: false, cursor: {} });
    });

    it('skips an app with a live or recent grant', async () => {
      apps.purgeCandidates.resolves([cand(1, 'dynamic'), cand(2, 'dynamic')]);
      tokens.hasGrantRowsSince.withArgs('client-1').resolves(true);
      const result = await oauthAppsTask.runBatch(ctx());
      expect(apps.hardDelete.callCount).to.equal(1);
      expect(apps.hardDelete.firstCall.args[1]).to.equal('app-2');
      expect(result).to.include({ deleted: 1, skipped: 1 });
    });

    it('writes nothing in dry-run and counts what would go', async () => {
      apps.purgeCandidates.resolves([cand(1), cand(2)]);
      const result = await oauthAppsTask.runBatch(ctx({ dryRun: true }));
      expect(tokens.revokeAllForClient.called || tokens.deleteUnusedCodesForClient.called || apps.hardDelete.called).to.equal(false);
      expect(result).to.include({ deleted: 2 });
      expect(oauthAppsTask.defaultDryRun).to.equal(true);
    });

    it('a failing app is counted, kept for the attempts ledger, and does not stop the page; a full page saves the cursor', async () => {
      apps.purgeCandidates.resolves(Array.from({ length: 200 }, (_, i) => cand(i)));
      apps.hardDelete.withArgs(sinon.match.any, 'app-0').rejects(new Error('lock timeout'));
      const attempts = new AttemptLedger({}, now.getTime());
      const result = await oauthAppsTask.runBatch(ctx({ attempts }));
      expect(result).to.deep.include({ processed: 200, deleted: 199, failed: 1, more: true, cursor: { after: 'c-199' } });
      expect(attempts.attempts('client:client-0')).to.equal(1);
    });

    it('skips an app the attempts ledger has blocked', async () => {
      apps.purgeCandidates.resolves([cand(1)]);
      const attempts = new AttemptLedger({ 'client:client-1': { n: 99, first: now.getTime() } }, now.getTime());
      const result = await oauthAppsTask.runBatch(ctx({ attempts }));
      expect(tokens.hasGrantRowsSince.called).to.equal(false);
      expect(result).to.include({ skipped: 1, deleted: 0 });
    });
  });
});
