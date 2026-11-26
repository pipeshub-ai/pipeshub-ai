import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { Types } from 'mongoose';
import { MongoActivityRepository } from '../../../src/libs/repositories/activity/mongo';
import { MongoMailLogRepository } from '../../../src/libs/repositories/mail-log/mongo';
import { MongoOAuthAppRepository } from '../../../src/libs/repositories/oauth-app/mongo';
import { UserActivities } from '../../../src/modules/auth/schema/userActivities.schema';
import { MailModel } from '../../../src/modules/mail/schema/mailInfo.schema';
import { OAuthApp } from '../../../src/modules/oauth_provider/schema/oauth.app.schema';

const DAY = 24 * 3600_000;
const now = Date.now();

/** A query chain whose terminal `exec`/`lean` answers `rows`; records the modifiers it was given. */
function chain(rows: () => unknown, seen: Record<string, unknown> = {}) {
  const q: Record<string, unknown> = {};
  for (const m of ['select', 'sort', 'limit'])
    q[m] = (v: unknown) => {
      seen[m] = v;
      return q;
    };
  q.lean = () => q;
  q.exec = async () => rows();
  return q;
}

describe('retention purges on MongoDB', () => {
  afterEach(() => sinon.restore());

  describe('MongoActivityRepository.purgeBatch', () => {
    type Row = { _id: Types.ObjectId; orgId: Types.ObjectId; userId?: Types.ObjectId; activityType: string; isDeleted: boolean; createdAt: Date };
    const org = new Types.ObjectId();
    const [u1, u2] = [new Types.ObjectId(), new Types.ObjectId()];
    let rows: Row[];
    let deleted: string[];
    const row = (userId: Types.ObjectId | undefined, activityType: string, daysAgo: number, isDeleted = false): Row => ({
      _id: new Types.ObjectId(), orgId: org, userId, activityType, isDeleted, createdAt: new Date(now - daysAgo * DAY),
    });

    beforeEach(() => {
      deleted = [];
      const ordered = () => [...rows].sort((a, b) => a.createdAt.getTime() - b.createdAt.getTime() || String(a._id).localeCompare(String(b._id)));
      sinon.stub(UserActivities, 'find').callsFake(((filter: any) => {
        const seen: Record<string, unknown> = {};
        return chain(() => {
          let out = ordered().filter((r) => r.createdAt < filter.createdAt.$lt);
          if (filter.$or) {
            const [{ createdAt: { $gt: at } }, { _id: { $gt: id } }] = filter.$or;
            out = out.filter((r) => r.createdAt > at || (r.createdAt.getTime() === at.getTime() && String(r._id) > String(id)));
          }
          return out.slice(0, seen.limit as number);
        }, seen);
      }) as never);
      sinon.stub(UserActivities, 'findOne').callsFake(((f: any) =>
        chain(() => {
          const hits = ordered().filter((r) => String(r.userId) === String(f.userId) && String(r.orgId) === String(f.orgId)
            && r.isDeleted === f.isDeleted && r.activityType === f.activityType);
          const top = hits[hits.length - 1];
          return top ? { _id: top._id } : null;
        })) as never);
      sinon.stub(UserActivities, 'deleteMany').callsFake((async (f: any) => {
        const ids = (f._id.$in as Types.ObjectId[]).map(String);
        deleted.push(...ids);
        rows = rows.filter((r) => !ids.includes(String(r._id)));
        return { deletedCount: ids.length };
      }) as never);
    });

    const purgeAll = async (dryRun: boolean, limit = 2) => {
      const repo = new MongoActivityRepository();
      let after: string | undefined;
      let total = 0;
      let pages = 0;
      do {
        const page = await repo.purgeBatch({ cutoff: new Date(now - 180 * DAY), limit, after, dryRun });
        total += page.deleted;
        pages += 1;
        after = page.next ?? undefined;
      } while (after !== undefined);
      return { total, pages };
    };

    it('keeps each person newest live row of a type however old; deletes older ones, removed rows and anonymous attempts', async () => {
      const keep = [
        row(u1, 'LOGOUT', 400), // u1's only live sign-out: a token issued before it must stay refused
        row(u2, 'PASSWORD CHANGED', 300),
        row(u1, 'LOGIN', 10), // inside the window
      ];
      const drop = [
        row(u1, 'LOGIN', 500),
        row(u1, 'LOGIN', 200),
        row(u2, 'PASSWORD CHANGED', 350),
        row(u1, 'LOGOUT', 300, true),
        row(undefined, 'WRONG PASSWORD', 250),
      ];
      rows = [...keep, ...drop];
      expect((await purgeAll(true)).total).to.equal(drop.length);
      expect(deleted).to.deep.equal([]);
      const live = await purgeAll(false);
      expect(live.total).to.equal(drop.length);
      expect(live.pages).to.equal(4);
      expect(deleted.sort()).to.deep.equal(drop.map((r) => String(r._id)).sort());
      expect(rows.map((r) => String(r._id)).sort()).to.deep.equal(keep.map((r) => String(r._id)).sort());
      expect((await purgeAll(false)).total).to.equal(0);
    });

    it('a page shorter than the limit ends the walk', async () => {
      rows = [row(u1, 'LOGIN', 300)];
      const page = await new MongoActivityRepository().purgeBatch({ cutoff: new Date(now - 180 * DAY), limit: 2, dryRun: false });
      expect(page).to.deep.equal({ scanned: 1, deleted: 0, kept: 1, next: null });
    });
  });

  it('MongoMailLogRepository.purgeBatch deletes the oldest page past the cutoff, and only counts in dry-run', async () => {
    const ids = [new Types.ObjectId(), new Types.ObjectId()];
    const seen: Record<string, unknown> = {};
    const find = sinon.stub(MailModel, 'find').callsFake((() => chain(() => ids.map((_id) => ({ _id })), seen)) as never);
    const del = sinon.stub(MailModel, 'deleteMany').resolves({ deletedCount: 2 } as never);
    const cutoff = new Date(now - 90 * DAY);
    expect(await new MongoMailLogRepository().purgeBatch({ cutoff, limit: 5000, dryRun: true })).to.deep.equal({ deleted: 2 });
    expect(del.called).to.equal(false);
    expect(await new MongoMailLogRepository().purgeBatch({ cutoff, limit: 5000, dryRun: false })).to.deep.equal({ deleted: 2 });
    expect(find.firstCall.args[0]).to.deep.equal({ createdAt: { $lt: cutoff } });
    expect(seen).to.deep.include({ sort: { createdAt: 1 }, limit: 5000 });
    expect(del.firstCall.args[0]).to.deep.equal({ _id: { $in: ids } });
  });

  describe('MongoOAuthAppRepository', () => {
    it('a soft delete clears the stored secret, and the secret walk leaves cleared ones out', async () => {
      const update = sinon.stub(OAuthApp, 'updateMany').resolves({ modifiedCount: 1 } as never);
      const id = (): string => new Types.ObjectId().toString();
      await new MongoOAuthAppRepository().softDeleteActingAsCreator(id(), id(), id());
      expect((update.firstCall.args[1] as { $set: object }).$set).to.include({ isDeleted: true, clientSecretEncrypted: '' });

      const find = sinon.stub(OAuthApp, 'find').returns(chain(() => []) as never);
      await new MongoOAuthAppRepository().listClientSecrets(new Types.ObjectId().toString());
      expect(find.firstCall.args[0]).to.deep.include({ clientSecretEncrypted: { $ne: '' } });
    });

    it('purgeCandidates lists deleted non-internal apps and old live dynamic ones, by id after the cursor', async () => {
      const [orgId, a, b] = [new Types.ObjectId(), new Types.ObjectId(), new Types.ObjectId()];
      const seen: Record<string, unknown> = {};
      const find = sinon.stub(OAuthApp, 'find').returns(chain(() => [
        { _id: a, orgId, clientId: 'ca', isDeleted: true },
        { _id: b, orgId, clientId: 'cb', isDeleted: false },
      ], seen) as never);
      const before = new Date(now - 30 * DAY);
      const after = new Types.ObjectId().toString();
      const out = await new MongoOAuthAppRepository().purgeCandidates({ deletedBefore: before, dynamicCreatedBefore: before, after, limit: 200 });
      expect(out).to.deep.equal([
        { orgId: String(orgId), id: String(a), clientId: 'ca', reason: 'deleted', cursor: String(a) },
        { orgId: String(orgId), id: String(b), clientId: 'cb', reason: 'dynamic', cursor: String(b) },
      ]);
      const filter = find.firstCall.args[0] as any;
      expect(String(filter.$and[0]._id.$gt)).to.equal(after);
      const [deletedRule, dynamicRule] = filter.$and[1].$or;
      expect(deletedRule).to.deep.include({ isDeleted: true, updatedAt: { $lt: before } });
      expect(deletedRule.clientId.$nin).to.have.length(1);
      expect(dynamicRule).to.deep.equal({ isDeleted: false, isDynamic: true, createdAt: { $lt: before } });
      expect(seen).to.deep.include({ sort: { _id: 1 }, limit: 200 });
    });
  });
});
