/**
 * MongoGroupRepository membership writes that reach deleted groups leave their `updatedAt`, the purge clock, against a
 * stubbed UserGroups model. Real-store behaviour is in the identity contract.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { UserGroups } from '../../../src/modules/user_management/schema/userGroup.schema';
import { MongoGroupRepository } from '../../../src/libs/repositories/group/mongo';
import { MongoTx } from '../../../src/libs/repositories/mongo';
import { BUILT_IN_GROUP_TYPES } from '../../../src/libs/repositories/group/types';

describe('MongoGroupRepository: the purge clock of a deleted group', () => {
  const repo = new MongoGroupRepository();
  let update: sinon.SinonStub;

  beforeEach(() => {
    update = sinon.stub(UserGroups, 'updateMany').resolves({ modifiedCount: 1 } as never);
  });
  afterEach(() => sinon.restore());

  const deletedGroupWrite = () =>
    update.getCalls().find((c) => (c.args[0] as { isDeleted?: unknown }).isDeleted === true);

  it('removeFromAll leaves updatedAt of deleted groups, live groups still get it', async () => {
    await repo.removeFromAll('o1', 'u1', { everyGroup: true });
    expect(update.callCount).to.equal(2);
    expect(update.firstCall.args[0]).to.deep.include({ orgId: 'o1', isDeleted: { $ne: true } });
    expect(update.firstCall.args[2]).to.equal(undefined);
    expect(deletedGroupWrite()!.args[2]).to.deep.equal({ timestamps: false });
    expect(deletedGroupWrite()!.args[1]).to.deep.equal({ $pull: { users: 'u1' } });
  });

  it('removeFromAll writes both in the transaction it is given', async () => {
    const session = {} as never;
    await repo.removeFromAll('o1', 'u1', undefined, new MongoTx(session));
    expect(update.args.map((a) => (a[2] as { session?: unknown }).session === session)).to.deep.equal([true, true]);
    expect(deletedGroupWrite()!.args[2]).to.include({ timestamps: false });
  });

  it('addMemberToGroups still reaches deleted groups, without touching updatedAt', async () => {
    await repo.addMemberToGroups('o1', ['g1'], 'u1');
    expect(deletedGroupWrite()!.args[0]).to.deep.include({ _id: { $in: ['g1'] }, orgId: 'o1' });
    expect(deletedGroupWrite()!.args[1]).to.deep.equal({ $addToSet: { users: 'u1' } });
    expect(deletedGroupWrite()!.args[2]).to.deep.equal({ timestamps: false });
  });

  it('the purge lists and removes custom groups only: no built-in type (admin, standard, everyone)', async () => {
    const find = sinon.stub(UserGroups, 'find').returns({
      sort: () => ({ limit: () => ({ lean: async () => [] }) }),
    } as never);
    const del = sinon.stub(UserGroups, 'deleteOne').resolves({ deletedCount: 0 } as never);
    await repo.listPurgeDue('o1', new Date(0), 10);
    await repo.purgeDeleted('o1', 'g1', new Date(0));
    for (const filter of [find.firstCall.args[0], del.firstCall.args[0]] as unknown as Array<{ type: { $in: string[] } }>) {
      expect(filter.type.$in).to.deep.equal(['custom']);
    }
    expect(BUILT_IN_GROUP_TYPES).to.have.members(['admin', 'standard', 'everyone']);
  });
});
