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

  describe('MongoActivityRepository retention primitives', () => {
    const org = new Types.ObjectId();

    it('pageOlderThan reads one organisation (or the rows naming none) past the cutoff, by id after the cursor', async () => {
      const seen: Record<string, unknown> = {};
      const row = { _id: new Types.ObjectId(), userId: new Types.ObjectId(), activityType: 'LOGIN', isDeleted: false };
      const find = sinon.stub(UserActivities, 'find').callsFake((() => chain(() => [row, { ...row, userId: undefined, isDeleted: true }], seen)) as never);
      const cutoff = new Date(now - 180 * DAY);
      const after = new Types.ObjectId().toString();
      const out = await new MongoActivityRepository().pageOlderThan(String(org), { cutoff, after, limit: 2 });
      expect(out).to.deep.equal([
        { id: String(row._id), userId: String(row.userId), activityType: 'LOGIN', isDeleted: false },
        { id: String(row._id), activityType: 'LOGIN', isDeleted: true },
      ]);
      const filter = find.firstCall.args[0] as any;
      expect(String(filter.orgId)).to.equal(String(org));
      expect(filter.createdAt).to.deep.equal({ $lt: cutoff });
      expect(String(filter._id.$gt)).to.equal(after);
      expect(seen).to.deep.include({ sort: { _id: 1 }, limit: 2 });
      await new MongoActivityRepository().pageOlderThan(null, { cutoff, limit: 2 });
      expect((find.secondCall.args[0] as any).orgId).to.equal(null);
    });

    it('deleteByIds removes those rows of the organisation only', async () => {
      const del = sinon.stub(UserActivities, 'deleteMany').resolves({ deletedCount: 1 } as never);
      const id = new Types.ObjectId().toString();
      expect(await new MongoActivityRepository().deleteByIds(String(org), [id, 'not-an-id'])).to.equal(1);
      const filter = del.firstCall.args[0] as any;
      expect(filter._id.$in.map(String)).to.deep.equal([id]);
      expect(String(filter.orgId)).to.equal(String(org));
      expect(await new MongoActivityRepository().deleteByIds(String(org), [])).to.equal(0);
      expect(del.calledOnce).to.equal(true);
    });
  });

  it('MongoMailLogRepository.purgeBatch deletes the oldest page of the org past the cutoff, and only counts in dry-run', async () => {
    const ids = [new Types.ObjectId(), new Types.ObjectId()];
    const seen: Record<string, unknown> = {};
    const find = sinon.stub(MailModel, 'find').callsFake((() => chain(() => ids.map((_id) => ({ _id })), seen)) as never);
    const del = sinon.stub(MailModel, 'deleteMany').resolves({ deletedCount: 2 } as never);
    const cutoff = new Date(now - 90 * DAY);
    const org = String(new Types.ObjectId());
    expect(await new MongoMailLogRepository().purgeBatch(org, { cutoff, limit: 5000, dryRun: true })).to.deep.equal({ deleted: 2 });
    expect(del.called).to.equal(false);
    expect(await new MongoMailLogRepository().purgeBatch(org, { cutoff, limit: 5000, dryRun: false })).to.deep.equal({ deleted: 2 });
    expect(find.firstCall.args[0]).to.deep.equal({ orgId: org, createdAt: { $lt: cutoff } });
    expect(seen).to.deep.include({ sort: { createdAt: 1 }, limit: 5000 });
    expect(del.firstCall.args[0]).to.deep.equal({ _id: { $in: ids } });
  });

  describe('MongoOAuthAppRepository', () => {
    it('a soft delete clears the stored secret, and the secret walk leaves cleared ones out', async () => {
      const update = sinon.stub(OAuthApp, 'updateMany').resolves({ modifiedCount: 1 } as never);
      const id = (): string => new Types.ObjectId().toString();
      await new MongoOAuthAppRepository().softDeleteActingAsCreator(id(), id(), id());
      expect((update.firstCall.args[1] as { $set: object }).$set).to.include({ isDeleted: true, clientSecretEncrypted: '' });
      // A system actor (the org delete) has no user id.
      await new MongoOAuthAppRepository().softDeleteActingAsCreator(id(), id(), null);
      expect((update.secondCall.args[1] as { $set: object }).$set).to.include({ isDeleted: true, deletedBy: null });

      const find = sinon.stub(OAuthApp, 'find').returns(chain(() => []) as never);
      await new MongoOAuthAppRepository().listClientSecrets(new Types.ObjectId().toString());
      expect(find.firstCall.args[0]).to.deep.include({ clientSecretEncrypted: { $ne: '' } });
    });

    it('pageForRetention lists every app of the organisation, deleted ones too, by id after the cursor', async () => {
      const [orgId, a] = [new Types.ObjectId(), new Types.ObjectId()];
      const at = new Date(now - DAY);
      const seen: Record<string, unknown> = {};
      const find = sinon.stub(OAuthApp, 'find').returns(chain(() => [
        { _id: a, clientId: 'ca', isDeleted: true, isDynamic: false, createdAt: at, updatedAt: at },
      ], seen) as never);
      const after = new Types.ObjectId().toString();
      const out = await new MongoOAuthAppRepository().pageForRetention(String(orgId), { after, limit: 200 });
      expect(out).to.deep.equal([{ id: String(a), clientId: 'ca', isDeleted: true, isDynamic: false, createdAt: at, updatedAt: at }]);
      const filter = find.firstCall.args[0] as any;
      expect(String(filter.orgId)).to.equal(String(orgId));
      expect(String(filter._id.$gt)).to.equal(after);
      expect(filter).to.not.have.property('isDeleted');
      expect(seen).to.deep.include({ sort: { _id: 1 }, limit: 200 });
    });
  });
});
