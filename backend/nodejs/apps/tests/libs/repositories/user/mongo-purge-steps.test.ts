import { expect } from 'chai';
import sinon from 'sinon';
import { Types } from 'mongoose';
import { Users } from '../../../../src/modules/user_management/schema/users.schema';
import { MongoUserRepository } from '../../../../src/libs/repositories/user/mongo';
import { makeOrgContext, runWithOrgContext } from '../../../../src/libs/context/orgContext';

const repo = new MongoUserRepository();
const ORG = new Types.ObjectId().toHexString();

/** Answers like a Mongoose query chain ending in `lean()` or `exec()`. */
const chain = (rows: unknown) => {
  const q: Record<string, sinon.SinonStub> = {};
  for (const m of ['select', 'sort', 'limit']) q[m] = sinon.stub().returns(q);
  q.lean = sinon.stub().returns(q);
  q.exec = sinon.stub().resolves(rows);
  (q as unknown as { then: unknown }).then = (ok: (v: unknown) => unknown, ko?: (e: unknown) => unknown) =>
    Promise.resolve(rows).then(ok, ko);
  return q;
};

describe('MongoUserRepository: the purge steps of a removed account', () => {
  afterEach(() => sinon.restore());

  it('stamps deletedAt on removed accounts that have none, at most `limit` of them', async () => {
    const ids = [new Types.ObjectId(), new Types.ObjectId()];
    const q = chain(ids.map((_id) => ({ _id })));
    const find = sinon.stub(Users, 'find').returns(q as never);
    const update = sinon.stub(Users, 'updateMany').resolves({ modifiedCount: 2 } as never);
    const at = new Date();

    expect(await repo.stampDeletedAt(ORG, at, 2)).to.equal(2);
    expect(find.firstCall.args[0]).to.deep.equal({ orgId: ORG, isDeleted: true, deletedAt: { $exists: false } });
    expect(q.limit!.firstCall.args[0]).to.equal(2);
    // The update re-checks the state, so an account restored in between keeps no stamp.
    expect(update.firstCall.args[0]).to.deep.include({ isDeleted: true, deletedAt: { $exists: false } });
    expect(update.firstCall.args[1]).to.deep.equal({ $set: { deletedAt: at } });
  });

  it('stamps nothing and writes nothing when none is missing its stamp', async () => {
    sinon.stub(Users, 'find').returns(chain([]) as never);
    const update = sinon.stub(Users, 'updateMany');
    expect(await repo.stampDeletedAt(ORG, new Date(), 10)).to.equal(0);
    expect(update.called).to.equal(false);
  });

  it('saves and clears the purge progress only while the account is still removed at the same time', async () => {
    const update = sinon.stub(Users, 'updateOne');
    update.onFirstCall().resolves({ matchedCount: 1 } as never);
    update.onSecondCall().resolves({ matchedCount: 0 } as never);
    const deletedAt = new Date();

    expect(await repo.setPurgeState(ORG, 'u1', deletedAt, { attempts: 1 } as never)).to.equal(true);
    expect(await repo.setPurgeState(ORG, 'u1', deletedAt, null)).to.equal(false);
    expect(update.firstCall.args[0]).to.deep.equal({ _id: 'u1', orgId: ORG, isDeleted: true, deletedAt });
    expect(update.firstCall.args[1]).to.deep.equal({ $set: { purge: { attempts: 1 } } });
    expect(update.secondCall.args[1]).to.deep.equal({ $unset: { purge: '' } });
  });

  it('hard-deletes only an account still removed at the same time', async () => {
    const del = sinon.stub(Users, 'deleteOne');
    del.onFirstCall().resolves({ deletedCount: 1 } as never);
    del.onSecondCall().resolves({ deletedCount: 0 } as never);
    const deletedAt = new Date();
    expect(await repo.hardDeleteIfStillDeleted(ORG, 'u1', deletedAt)).to.equal(true);
    expect(await repo.hardDeleteIfStillDeleted(ORG, 'u2', deletedAt)).to.equal(false);
    expect(del.firstCall.args[0]).to.deep.equal({ _id: 'u1', orgId: ORG, isDeleted: true, deletedAt });
  });

  it('reads the oldest live account, a contact, ids, summaries and service accounts', async () => {
    const oldest = new Types.ObjectId();
    const findOne = sinon.stub(Users, 'findOne');
    findOne.onFirstCall().returns(chain({ _id: oldest }) as never);
    findOne.onSecondCall().returns(chain({ _id: oldest, fullName: 'A', email: 'a@x.test' }) as never);
    expect(await repo.getOldestId(ORG)).to.equal(String(oldest));
    expect(findOne.firstCall.args[0]).to.deep.equal({ orgId: ORG, isDeleted: { $ne: true } });

    // read as the org the request runs as
    const contact = await runWithOrgContext(makeOrgContext({ orgId: ORG, userId: null, kind: 'user', source: 'jwt' }), () =>
      repo.getContact(String(oldest)),
    );
    expect(contact).to.include({ fullName: 'A', email: 'a@x.test' });
    expect(findOne.secondCall.args[0]).to.deep.equal({ _id: String(oldest), orgId: ORG });

    const find = sinon.stub(Users, 'find');
    find.onCall(0).returns(chain([{ _id: oldest }]) as never);
    find.onCall(1).returns(chain([{ _id: oldest, role: 'admin' }]) as never);
    find.onCall(2).returns(chain([{ _id: oldest, kind: 'service' }]) as never);
    expect(await repo.listIdsInOrg(ORG)).to.deep.equal([String(oldest)]);
    expect(await repo.listSummariesByIds(ORG, [String(oldest)])).to.have.length(1);
    expect(await repo.listServiceAccounts(ORG)).to.have.length(1);
    expect(find.thirdCall.args[0]).to.deep.equal({ orgId: ORG, kind: 'service', isDeleted: false });
  });
});
