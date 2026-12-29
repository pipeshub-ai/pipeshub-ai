/**
 * For unit tests that stub the `Users` model: answers what the user store reads and writes about holds on accounts and
 * addresses used before, which has its own tests against real databases (tests/stores/contract/push-hold.contract.ts).
 */
import sinon from 'sinon';
import { MongoOrgRepository } from '../../src/libs/repositories/org/mongo';
import { MongoUsedAddressRepository } from '../../src/libs/repositories/used-address/mongo';
import { MongoUserRepository } from '../../src/libs/repositories/user/mongo';

export function stubHoldStore({ kind = 'human' } = {}): {
  holdRow: sinon.SinonStub;
  prepareReturn: sinon.SinonStub;
  noteClosed: sinon.SinonStub;
} {
  const users = MongoUserRepository.prototype;
  const holdRow = sinon.stub(users as unknown as Record<'holdRow', (f: { _id?: unknown; orgId?: unknown }) => Promise<unknown>>, 'holdRow').callsFake(async (filter) => ({
    _id: filter._id,
    orgId: filter.orgId,
    email: 'before@example.com',
    kind,
  }));
  sinon.stub(users, 'settleHolds').resolves();
  sinon.stub(MongoUsedAddressRepository.prototype, 'note').resolves();
  sinon.stub(MongoUsedAddressRepository.prototype, 'usedAmong').resolves([]);
  sinon.stub(MongoOrgRepository.prototype, 'hadCustomSource').resolves(false);
  return {
    holdRow,
    prepareReturn: sinon.stub(users, 'prepareReturn').resolves([]),
    noteClosed: sinon.stub(users, 'noteClosed').resolves(true),
  };
}
