import { expect } from 'chai';
import sinon from 'sinon';
import { Types } from 'mongoose';
import { Org } from '../../../src/modules/user_management/schema/org.schema';
import { MongoIdentityPort } from '../../../src/libs/repositories/identity/mongo';

// The janitor's org walk: one org at a time in id order, deleted ones only when asked.
describe('MongoIdentityPort.nextOrgId', () => {
  afterEach(() => sinon.restore());

  const answer = (row: { _id: Types.ObjectId } | null) => {
    const sort = sinon.stub().returnsThis();
    const chain = {
      sort,
      select: sinon.stub().returnsThis(),
      lean: sinon.stub().resolves(row),
    };
    return { chain, sort };
  };

  it('starts at the lowest id and skips deleted orgs by default', async () => {
    const id = new Types.ObjectId();
    const { chain, sort } = answer({ _id: id });
    const findOne = sinon.stub(Org, 'findOne').returns(chain as never);

    expect(await new MongoIdentityPort().nextOrgId(null, false)).to.equal(String(id));
    expect(findOne.firstCall.args[0]).to.deep.equal({ isDeleted: { $ne: true } });
    expect(sort.firstCall.args[0]).to.deep.equal({ _id: 1 });
  });

  it('continues after the given id and includes deleted orgs when asked', async () => {
    const after = new Types.ObjectId();
    const { chain } = answer(null);
    const findOne = sinon.stub(Org, 'findOne').returns(chain as never);

    expect(await new MongoIdentityPort().nextOrgId(String(after), true)).to.equal(null);
    const filter = findOne.firstCall.args[0] as unknown as { _id: { $gt: Types.ObjectId } };
    expect(String(filter._id.$gt)).to.equal(String(after));
    expect(filter).to.not.have.property('isDeleted');
  });

  it('answers no org for a cursor that is not an id, without a query', async () => {
    const findOne = sinon.stub(Org, 'findOne');
    expect(await new MongoIdentityPort().nextOrgId('not-an-id', false)).to.equal(null);
    expect(findOne.called).to.equal(false);
  });
});
