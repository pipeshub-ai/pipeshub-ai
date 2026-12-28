import { expect } from 'chai';
import sinon from 'sinon';
import { resolveDataRetention } from '../../../../src/libs/janitor/data-retention';
import { setActivityRepository, type ActivityRepository } from '../../../../src/libs/repositories/activity';
import { setMailLogRepository, type MailLogRepository } from '../../../../src/libs/repositories/mail-log';
import { setOAuthAppRepository, type OAuthAppRetentionRow, type OAuthAppRepository } from '../../../../src/libs/repositories/oauth-app';
import { setIdentityPort, type IdentityPort } from '../../../../src/libs/repositories/identity';
import { setOAuthTokenRepository, type OAuthTokenRepository } from '../../../../src/libs/repositories/oauth-token';
import { getCurrentOrgId } from '../../../../src/libs/context/orgContext';
import { AttemptLedger } from '../../../../src/libs/services/janitor';
import { createUserActivitiesTask, trimmableActivities } from '../../../../src/libs/services/janitor/user-activities.task';
import { mailLogTask } from '../../../../src/libs/services/janitor/mail-log.task';
import { oauthAppPurgeReason, oauthAppsTask } from '../../../../src/libs/services/janitor/oauth-apps.task';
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

const [O1, O2] = ['a'.repeat(24), 'b'.repeat(24)];

/** An install with these organisations (removed ones answer only when asked for). */
const orgsPort = (live: string[], deleted: string[] = []) =>
  ({
    nextOrgId: async (after: string | null, includeDeleted: boolean) =>
      [...live, ...(includeDeleted ? deleted : [])].sort().find((o) => after === null || o > after) ?? null,
  }) as unknown as IdentityPort;

describe('janitor retention tasks', () => {
  let saved: NodeJS.ProcessEnv;
  beforeEach(() => {
    saved = { ...process.env };
    setIdentityPort(orgsPort([O1], [O2]));
  });
  afterEach(() => {
    process.env = saved;
    sinon.restore();
    setIdentityPort();
    setActivityRepository();
    setMailLogRepository();
    setOAuthAppRepository();
    setOAuthTokenRepository();
  });

  describe('userActivities', () => {
    const row = (id: string, userId: string | undefined, activityType = 'LOGIN', isDeleted = false) => ({
      id, ...(userId ? { userId } : {}), activityType, isDeleted,
    });
    let activity: {
      pageOlderThan: sinon.SinonStub;
      newestLiveIds: sinon.SinonStub;
      deleteByIds: sinon.SinonStub;
      nextVanishedOrgId: sinon.SinonStub;
    };
    beforeEach(() => {
      activity = {
        pageOlderThan: sinon.stub().resolves([]),
        newestLiveIds: sinon.stub().resolves([]),
        deleteByIds: sinon.stub().callsFake(async (_o: string, ids: string[]) => ids.length),
        nextVanishedOrgId: sinon.stub().resolves(null),
      };
      setActivityRepository(activity as unknown as ActivityRepository);
    });

    it('keeps the newest live row of a person and type however old; removed rows, older rows and attempts with no person go', async () => {
      const rows = [row('r1', 'u1'), row('r2', 'u1'), row('r3', 'u1', 'LOGOUT'), row('r4', 'u2', 'LOGIN', true), row('r5', undefined)];
      activity.newestLiveIds.resolves(['r2', 'r3', 'other']);
      expect(await trimmableActivities(activity as unknown as ActivityRepository, O1, rows)).to.deep.equal(['r1', 'r4', 'r5']);
      expect(activity.newestLiveIds.firstCall.args).to.deep.equal([O1, [
        { userId: 'u1', activityType: 'LOGIN' },
        { userId: 'u1', activityType: 'LOGOUT' },
      ]]);
    });

    it('keeps an account change of an older release that no pass has looked at', async () => {
      const rows = [{ ...row('r1', 'u1', 'ACCOUNT DELETED'), unsettled: true }, row('r2', 'u1', 'ACCOUNT DELETED')];
      expect(await trimmableActivities(activity as unknown as ActivityRepository, O1, rows)).to.deep.equal(['r2']);
    });

    it('walks every organisation, removed ones too, then the rows that name none; a full page keeps its organisation', async () => {
      activity.pageOlderThan.callsFake(async (org: string | null, q: { after?: string; limit: number }) =>
        org === O1 && q.after === undefined ? Array.from({ length: q.limit }, (_, i) => row(`r${String(i).padStart(4, '0')}`, undefined)) : []);
      const task = createUserActivitiesTask();
      const first = await task.runBatch(ctx({ cursor: { after: 'from-an-older-release' } }));
      expect(first).to.deep.include({ processed: 2000, deleted: 2000, skipped: 0, more: true, cursor: { org: O1, after: 'r1999' } });
      expect(activity.pageOlderThan.firstCall.args).to.deep.equal([O1, { cutoff: new Date(now.getTime() - 180 * DAY), after: undefined, limit: 2000 }]);
      expect(await task.runBatch(ctx({ cursor: first.cursor }))).to.deep.include({ processed: 0, more: true, cursor: { org: O2 } });
      expect(await task.runBatch(ctx({ cursor: { org: O2 } }))).to.deep.include({ more: true, cursor: { org: null } });
      expect(await task.runBatch(ctx({ cursor: { org: null } }))).to.deep.include({ more: false, cursor: {} });
      expect(activity.pageOlderThan.args.map((a) => a[0])).to.deep.equal([O1, O1, O2, null]);
    });

    it('after the organisations, every row of an organisation no record holds goes, however new, then the unowned pass', async () => {
      const GONE = 'c'.repeat(24);
      activity.nextVanishedOrgId.callsFake(async (after: string | null) => (after === null ? GONE : null));
      activity.pageOlderThan.callsFake(async (org: string | null) => (org === GONE ? [row('g1', 'u9'), row('g2', 'u9', 'LOGOUT')] : []));
      activity.newestLiveIds.resolves(['g1', 'g2']);
      const task = createUserActivitiesTask();
      expect(await task.runBatch(ctx({ cursor: { org: O2 } }))).to.deep.include({ more: true, cursor: { vanished: GONE } });
      const gone = await task.runBatch(ctx({ cursor: { vanished: GONE } }));
      expect(gone).to.deep.include({ processed: 2, deleted: 2, skipped: 0, more: true, cursor: { org: null } });
      expect(activity.pageOlderThan.lastCall.args).to.deep.equal([GONE, { cutoff: now, after: undefined, limit: 2000 }]);
      expect(activity.deleteByIds.lastCall.args).to.deep.equal([GONE, ['g1', 'g2']]);
      expect(activity.newestLiveIds.args.some((a) => a[0] === GONE), 'no keep-set for a vanished organisation').to.equal(false);
      expect(activity.nextVanishedOrgId.args.map((a) => a[0])).to.deep.equal([null, GONE]);
    });

    it('dry-run counts what would go and removes nothing', async () => {
      activity.pageOlderThan.resolves([row('r1', 'u1'), row('r2', 'u1')]);
      activity.newestLiveIds.resolves(['r2']);
      const result = await createUserActivitiesTask().runBatch(ctx({ dryRun: true }));
      expect(activity.deleteByIds.called).to.equal(false);
      expect(result).to.deep.include({ processed: 2, deleted: 1, skipped: 1 });
    });

    it('a shorter USER_ACTIVITY_RETENTION_DAYS still caps the window, above the floor', async () => {
      const cutoffOf = async (days: string) => {
        process.env.USER_ACTIVITY_RETENTION_DAYS = days;
        await createUserActivitiesTask().runBatch(ctx());
        return activity.pageOlderThan.lastCall.args[1].cutoff;
      };
      expect(await cutoffOf('60')).to.deep.equal(new Date(now.getTime() - 60 * DAY));
      expect(await cutoffOf('7')).to.deep.equal(new Date(now.getTime() - 31 * DAY));
      expect(await cutoffOf('365')).to.deep.equal(new Date(now.getTime() - 180 * DAY));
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
    it('deletes past mailLogDays org by org and stays on an org while its batches come back full', async () => {
      const purgeBatch = sinon.stub().resolves({ deleted: 5000 });
      setMailLogRepository({ purgeBatch } as unknown as MailLogRepository);
      const result = await mailLogTask.runBatch(ctx());
      expect(purgeBatch.firstCall.args).to.deep.equal([O1, { cutoff: new Date(now.getTime() - 90 * DAY), limit: 5000, dryRun: false }]);
      expect(result).to.include({ deleted: 5000, more: true });
      expect(result.cursor).to.deep.equal({ org: O1, after: 'more' });
      expect(mailLogTask.defaultDryRun).to.equal(true);
    });

    it('a dry-run count never asks the same org again: it moves on, removed orgs and the unowned pass included', async () => {
      setMailLogRepository({ purgeBatch: sinon.stub().resolves({ deleted: 5000 }) } as unknown as MailLogRepository);
      const first = await mailLogTask.runBatch(ctx({ dryRun: true }));
      expect(first).to.include({ deleted: 5000, more: true });
      expect(first.cursor).to.deep.equal({ org: O2 });
      const unowned = await mailLogTask.runBatch(ctx({ dryRun: true, cursor: { org: O2 } }));
      expect(unowned.cursor).to.deep.equal({ org: null });
      expect(await mailLogTask.runBatch(ctx({ dryRun: true, cursor: { org: null } }))).to.include({ more: false });
    });
  });

  describe('oauthApps', () => {
    const old = new Date(now.getTime() - 40 * DAY);
    const app = (n: number, over: Partial<OAuthAppRetentionRow> = {}): OAuthAppRetentionRow => ({
      id: `app-${String(n).padStart(3, '0')}`, clientId: `client-${String(n)}`, isDeleted: true, isDynamic: false, createdAt: old, updatedAt: old, ...over,
    });
    let apps: { pageForRetention: sinon.SinonStub; hardDelete: sinon.SinonStub };
    let tokens: { hasGrantRowsSince: sinon.SinonStub; revokeAllForClient: sinon.SinonStub; deleteUnusedCodesForClient: sinon.SinonStub };
    beforeEach(() => {
      apps = { pageForRetention: sinon.stub().resolves([]), hardDelete: sinon.stub().resolves(true) };
      tokens = {
        hasGrantRowsSince: sinon.stub().resolves(false),
        revokeAllForClient: sinon.stub().resolves(),
        deleteUnusedCodesForClient: sinon.stub().resolves(),
      };
      setOAuthAppRepository(apps as unknown as OAuthAppRepository);
      setOAuthTokenRepository(tokens as unknown as OAuthTokenRepository);
    });

    it('a deleted app changed before the cutoff, never an internal client; a live dynamic app created before it', () => {
      const at = new Date(now.getTime() - 30 * DAY);
      const cutoff = { deleted: at, dynamic: at };
      const recent = new Date(now.getTime() - DAY);
      expect(oauthAppPurgeReason(app(1), cutoff)).to.equal('deleted');
      expect(oauthAppPurgeReason(app(1, { updatedAt: recent }), cutoff)).to.equal(null);
      for (const clientId of ['pipeshub-agent', 'pat-system:o', 'svc-system:o'])
        expect(oauthAppPurgeReason(app(1, { clientId }), cutoff), clientId).to.equal(null);
      expect(oauthAppPurgeReason(app(1, { isDeleted: false, isDynamic: true }), cutoff)).to.equal('dynamic');
      expect(oauthAppPurgeReason(app(1, { isDeleted: false, isDynamic: true, createdAt: recent }), cutoff)).to.equal(null);
      expect(oauthAppPurgeReason(app(1, { isDeleted: false }), cutoff)).to.equal(null);
    });

    it('a deleted app is clocked on its deletedAt, not on a later change', () => {
      const at = new Date(now.getTime() - 30 * DAY);
      const cutoff = { deleted: at, dynamic: at };
      const recent = new Date(now.getTime() - DAY);
      const old = now.getTime() - 40 * DAY;
      expect(oauthAppPurgeReason(app(1, { deletedAt: old, updatedAt: recent }), cutoff)).to.equal('deleted');
      expect(oauthAppPurgeReason(app(1, { deletedAt: recent.getTime() }), cutoff)).to.equal(null);
    });

    it('a deleted app goes after the soft-delete grace, a dynamic client after the auth-artifact age', async () => {
      const tenDays = new Date(now.getTime() - 10 * DAY);
      apps.pageForRetention.resolves([app(1, { updatedAt: tenDays }), app(2, { isDeleted: false, isDynamic: true, createdAt: tenDays })]);
      const settings = resolveDataRetention({ softDeleteGraceDays: 7, expiredAuthArtifactsDays: 30 }, {});
      const result = await oauthAppsTask.runBatch({ ...ctx(), settings });
      expect(apps.hardDelete.args.map((a) => a[1])).to.deep.equal(['app-001']);
      expect(tokens.hasGrantRowsSince.firstCall.args).to.deep.equal(['client-1', new Date(now.getTime() - 7 * DAY)]);
      expect(result).to.include({ processed: 2, deleted: 1 });
      expect(oauthAppsTask.settingKeys).to.include('softDeleteGraceDays');
    });

    it('clears tokens and codes before the app row, as the app organisation, and walks removed organisations too', async () => {
      apps.pageForRetention.withArgs(O2).resolves([app(1)]);
      const orgs: Array<string | undefined> = [];
      tokens.revokeAllForClient.callsFake(async () => { orgs.push(getCurrentOrgId()); });
      expect(await oauthAppsTask.runBatch(ctx())).to.deep.include({ processed: 0, more: true, cursor: { org: O2 } });
      const result = await oauthAppsTask.runBatch(ctx({ cursor: { org: O2 } }));
      const cutoff = new Date(now.getTime() - 30 * DAY);
      expect(apps.pageForRetention.secondCall.args).to.deep.equal([O2, { after: undefined, limit: 200 }]);
      expect(tokens.hasGrantRowsSince.firstCall.args).to.deep.equal(['client-1', cutoff]);
      expect(tokens.revokeAllForClient.calledBefore(apps.hardDelete)).to.equal(true);
      expect(tokens.deleteUnusedCodesForClient.calledBefore(apps.hardDelete)).to.equal(true);
      expect(apps.hardDelete.firstCall.args).to.deep.equal([O2, 'app-001']);
      expect(orgs).to.deep.equal([O2]);
      expect(result).to.deep.include({ processed: 1, deleted: 1, skipped: 0, failed: 0, more: false, cursor: {} });
    });

    it('skips an app with a live or recent grant, and leaves apps no rule names alone', async () => {
      apps.pageForRetention.resolves([app(1, { isDeleted: false, isDynamic: true }), app(2, { isDeleted: false, isDynamic: true }), app(3, { isDeleted: false })]);
      tokens.hasGrantRowsSince.withArgs('client-1').resolves(true);
      const result = await oauthAppsTask.runBatch(ctx());
      expect(apps.hardDelete.callCount).to.equal(1);
      expect(apps.hardDelete.firstCall.args[1]).to.equal('app-002');
      expect(result).to.include({ processed: 3, deleted: 1, skipped: 1 });
    });

    it('writes nothing in dry-run and counts what would go', async () => {
      apps.pageForRetention.resolves([app(1), app(2)]);
      const result = await oauthAppsTask.runBatch(ctx({ dryRun: true }));
      expect(tokens.revokeAllForClient.called || tokens.deleteUnusedCodesForClient.called || apps.hardDelete.called).to.equal(false);
      expect(result).to.include({ deleted: 2 });
      expect(oauthAppsTask.defaultDryRun).to.equal(true);
    });

    it('a failing app is counted, kept for the attempts ledger, and does not stop the page; a full page saves the cursor', async () => {
      apps.pageForRetention.resolves(Array.from({ length: 200 }, (_, i) => app(i)));
      apps.hardDelete.withArgs(sinon.match.any, 'app-000').rejects(new Error('lock timeout'));
      const attempts = new AttemptLedger({}, now.getTime());
      const result = await oauthAppsTask.runBatch(ctx({ attempts }));
      expect(result).to.deep.include({ processed: 200, deleted: 199, failed: 1, more: true, cursor: { org: O1, after: 'app-199' } });
      expect(attempts.attempts('client:client-0')).to.equal(1);
    });

    it('skips an app the attempts ledger has blocked', async () => {
      apps.pageForRetention.resolves([app(1)]);
      const attempts = new AttemptLedger({ 'client:client-1': { n: 99, first: now.getTime() } }, now.getTime());
      const result = await oauthAppsTask.runBatch(ctx({ attempts }));
      expect(tokens.hasGrantRowsSince.called).to.equal(false);
      expect(result).to.include({ skipped: 1, deleted: 0 });
    });
  });
});
