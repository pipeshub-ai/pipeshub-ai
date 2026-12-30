import { expect } from 'chai';
import sinon from 'sinon';
import { Types } from 'mongoose';
import { Org } from '../../../../src/modules/user_management/schema/org.schema';
import { Users } from '../../../../src/modules/user_management/schema/users.schema';
import { MongoOrgEraseRepository } from '../../../../src/libs/repositories/org-erase/mongo';

/** Answers like a Mongoose query chain ending in `exec()`. */
const chain = (rows: unknown) => {
  const q: Record<string, sinon.SinonStub> = {};
  for (const m of ['sort', 'limit', 'lean']) q[m] = sinon.stub().returns(q);
  q.exec = sinon.stub().resolves(rows);
  return q;
};

describe('MongoOrgEraseRepository: deactivation and progress', () => {
  afterEach(() => sinon.restore());
  const repo = new MongoOrgEraseRepository();

  it('stamps deletedAt on deleted orgs that have none, and writes nothing when none is missing', async () => {
    const ids = [new Types.ObjectId()];
    const find = sinon.stub(Org, 'find');
    find.onFirstCall().returns(chain(ids.map((_id) => ({ _id }))) as never);
    find.onSecondCall().returns(chain([]) as never);
    const update = sinon.stub(Org, 'updateMany').resolves({ modifiedCount: 1 } as never);
    const now = new Date();

    expect(await repo.stampMissingDeletedAt(now, 50)).to.equal(1);
    expect(update.firstCall.args[1]).to.deep.equal({ $set: { deletedAt: now } });
    expect(await repo.stampMissingDeletedAt(now, 50)).to.equal(0);
    expect(update.callCount).to.equal(1);
  });

  it('lists the orgs whose record says deleted: not one being created, nor one erased; a failed read throws', async () => {
    const id = new Types.ObjectId();
    const find = sinon.stub(Org, 'find').returns(chain([{ _id: id }]) as never);
    expect(await repo.listDeleted()).to.deep.equal([String(id)]);
    expect(find.firstCall.args[0]).to.deep.equal({
      isDeleted: true,
      pendingCreate: { $ne: true },
      'erase.erasedAt': { $exists: false },
    });
    const failing = chain([]);
    failing.exec!.rejects(new Error('down'));
    find.returns(failing as never);
    const failed = await repo.listDeleted().then(
      () => null,
      (error: unknown) => error,
    );
    expect(failed).to.be.instanceOf(Error);
  });

  it('lists deleted orgs not yet deactivated and marks one deactivated', async () => {
    const id = new Types.ObjectId();
    const deletedAt = new Date();
    const find = sinon.stub(Org, 'find').returns(chain([{ _id: id, deletedAt }, { _id: new Types.ObjectId() }]) as never);
    const rows = await repo.listUndeactivated(10);
    expect(rows[0]).to.deep.equal({ id: String(id), deletedAt });
    expect(rows[1]).to.not.have.property('deletedAt');
    expect(find.firstCall.args[0]).to.deep.equal({ isDeleted: true, 'erase.deactivatedAt': { $exists: false } });

    const update = sinon.stub(Org, 'updateOne').resolves({} as never);
    await repo.markDeactivated(String(id), deletedAt);
    expect(update.firstCall.args[1]).to.deep.equal({ $set: { 'erase.deactivatedAt': deletedAt } });
  });

  it('reads the progress of each track from its own paths, and none for a missing org', async () => {
    const at = new Date(5_000);
    const check = { at, ok: false, residual: { mongo: 2 } };
    sinon.stub(Org, 'findById').callsFake(((id: string) =>
      chain(
        id === 'gone'
          ? null
          : { erase: { requestedAt: at, attempts: 2, zeroCheck: check, selected: { attempts: 1, erasedAt: at } } },
      )) as never);

    expect(await repo.getProgress('o1', 'deleted')).to.deep.equal({ requestedAt: at, attempts: 2, zeroCheck: check });
    expect(await repo.getProgress('o1', 'selected')).to.deep.equal({ attempts: 1, erasedAt: at });
    expect(await repo.getProgress('gone', 'deleted')).to.deep.equal({});
  });

  it('lists the emails of the org, skipping accounts without one', async () => {
    sinon.stub(Users, 'find').returns(chain([{ email: 'a@x.test' }, {}, { email: '' }]) as never);
    expect(await repo.listUserEmails('o1')).to.deep.equal(['a@x.test']);
  });
});
