/**
 * MongoUserRepository removal and purge reads against a stubbed Users model: only the removal of a live account starts
 * the grace window and stores the heir, so a retried or concurrent removal leaves a running purge alone; service
 * accounts are purged too, and are not restored once their purge started. Real-store behaviour is in the identity
 * contract.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { Users } from '../../../../src/modules/user_management/schema/users.schema';
import { MongoUserRepository } from '../../../../src/libs/repositories/user/mongo';

describe('MongoUserRepository removal and purge', () => {
  const repo = new MongoUserRepository();
  let update: sinon.SinonStub;

  const answer = (row: unknown) => ({ exec: async () => row });

  beforeEach(() => {
    update = sinon.stub(Users, 'findOneAndUpdate');
  });
  afterEach(() => sinon.restore());

  it('stamps deletedAt and the heir only on a live account', async () => {
    update.onFirstCall().returns(answer({ _id: 'u1', isDeleted: true }) as never);
    await repo.markDeleted('o1', 'u1', { heirUserId: 'h1', onlyMember: true });
    expect(update.callCount).to.equal(1);
    const [filter, change] = update.firstCall.args;
    expect(filter).to.deep.include({ orgId: 'o1', _id: 'u1', isDeleted: { $ne: true }, role: { $ne: 'admin' } });
    expect(change.$set).to.include({ isDeleted: true });
    expect(change.$set.deletedAt).to.be.instanceOf(Date);
    expect(change.$set.purge).to.deep.equal({ heirUserId: 'h1' });
  });

  it('stores whose chats are to be handed over, with an heir or without', async () => {
    update.returns(answer({ _id: 'u1', isDeleted: true }) as never);
    await repo.markDeleted('o1', 'u1', { heirUserId: 'h1', handOverBy: 'a1' });
    await repo.markDeleted('o1', 'u1', { heirUserId: null, handOverBy: 'a1' });
    await repo.markDeleted('o1', 'u1', { handOverBy: 'a1' });
    expect(update.getCalls().map((call) => call.args[1].$set.purge)).to.deep.equal([
      { heirUserId: 'h1', handOverBy: 'a1' },
      { handOverBy: 'a1' },
      { handOverBy: 'a1' },
    ]);
  });

  it('a removal of a removed account keeps its deletedAt and purge state', async () => {
    update.onFirstCall().returns(answer(null) as never);
    update.onSecondCall().returns(answer({ _id: 'u1', isDeleted: true }) as never);
    const row = await repo.markDeleted('o1', 'u1', { heirUserId: 'h2', signedOut: true });
    expect(row).to.include({ _id: 'u1' });
    const [filter, change] = update.secondCall.args;
    expect(filter).to.deep.include({ orgId: 'o1', _id: 'u1', isDeleted: true });
    expect(change.$set).to.deep.equal({ isDeleted: true, hasLoggedIn: false });
  });

  it('with onlyLive, a removal that finds the account already removed answers null and writes nothing more', async () => {
    update.onFirstCall().returns(answer(null) as never);
    update.onSecondCall().returns(answer({ _id: 'u1', isDeleted: true }) as never);
    expect(await repo.markDeleted('o1', 'u1', { onlyLive: true, heirUserId: 'h2' })).to.equal(null);
    expect(update.callCount).to.equal(1);
    expect(update.firstCall.args[0]).to.deep.include({ isDeleted: { $ne: true } });
  });

  it('listPurgeDue selects removed service accounts too', async () => {
    const find = sinon.stub(Users, 'find').returns({
      sort: () => ({ limit: () => ({ lean: async () => [] }) }),
    } as never);
    await repo.listPurgeDue('o1', new Date(0), 10);
    expect(find.firstCall.args[0]).to.not.have.property('kind');
    expect(find.firstCall.args[0]).to.deep.include({ orgId: 'o1', isDeleted: true });
  });

  it('a service account is not restored once its purge started, and a restore clears the purge state', async () => {
    update.returns(answer(null) as never);
    await repo.restoreServiceAccount('o1', 's1', { fullName: 'svc', restoreOpId: 'op', role: 'member' });
    const [filter, change] = update.firstCall.args;
    expect(filter).to.deep.include({ 'purge.requestedAt': { $exists: false }, kind: 'service' });
    expect(change.$unset).to.include({ deletedAt: '', purge: '' });
  });
});
