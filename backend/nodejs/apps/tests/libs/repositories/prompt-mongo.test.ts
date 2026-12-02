/**
 * The MongoDB prompt repository, judged by the queries it sends (no database here: the same behaviour against a real
 * MongoDB is tests/stores/mongo-prompt.itest.ts).
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { MongoPromptRepository } from '../../../src/libs/repositories/prompt/mongo';
import { Prompt } from '../../../src/modules/prompt_library/schema/prompt.schema';

const org = '650000000000000000000001';
const user = '650000000000000000000002';
const id = '650000000000000000000003';
const row = { _id: id, orgId: org, createdBy: user, title: 't', content: 'c', visibility: 'private' };

/** A query whose chained calls all return it, and which resolves to `result`. */
function query(result: unknown): Record<string, sinon.SinonStub> {
  const q: Record<string, sinon.SinonStub> = {};
  for (const m of ['sort', 'skip', 'limit']) q[m] = sinon.stub().returns(q);
  q.lean = sinon.stub().resolves(result);
  return q;
}

describe('MongoPromptRepository (queries)', () => {
  const repo = new MongoPromptRepository();
  afterEach(() => sinon.restore());

  it('creates a private prompt from the named fields only', async () => {
    const create = sinon.stub(Prompt, 'create').resolves({ toObject: () => row } as never);
    await repo.create({ orgId: org, createdBy: user, title: 't', content: 'c', visibility: 'org' } as never);
    expect(create.firstCall.args[0]).to.deep.equal({ orgId: org, createdBy: user, title: 't', content: 'c', visibility: 'private' });
  });

  it("lists the viewer's own prompts, or the organisation's published ones, newest first", async () => {
    const q = query([row]);
    const find = sinon.stub(Prompt, 'find').returns(q as never);
    const count = sinon.stub(Prompt, 'countDocuments').resolves(1 as never);
    const mine = await repo.list(org, user, { scope: 'mine', skip: 20, limit: 10 });
    expect(find.firstCall.args[0]).to.deep.equal({ orgId: org, createdBy: user });
    expect(count.firstCall.args[0]).to.deep.equal({ orgId: org, createdBy: user });
    expect(q.sort!.firstCall.args[0]).to.deep.equal({ updatedAt: -1, _id: -1 });
    expect([q.skip!.firstCall.args[0], q.limit!.firstCall.args[0]]).to.deep.equal([20, 10]);
    expect(mine.total).to.equal(1);

    await repo.list(org, user, { scope: 'org', skip: 0, limit: 10 });
    expect(find.secondCall.args[0]).to.deep.equal({ orgId: org, visibility: 'org' });
  });

  it('searches title and content as plain text, ignoring case', async () => {
    const find = sinon.stub(Prompt, 'find').returns(query([]) as never);
    sinon.stub(Prompt, 'countDocuments').resolves(0 as never);
    await repo.list(org, user, { scope: 'org', search: 'a.*(b', skip: 0, limit: 10 });
    const filter = find.firstCall.args[0] as unknown as { $or: Array<{ title?: RegExp; content?: RegExp }> };
    const pattern = filter.$or[0]!.title!;
    expect(pattern.flags).to.equal('i');
    expect(pattern.test('x A.*(B y')).to.equal(true);
    expect(pattern.test('aXXb')).to.equal(false);
    expect(filter.$or[1]!.content).to.deep.equal(pattern);
  });

  it('sends no query for ids that are not ids', async () => {
    const find = sinon.stub(Prompt, 'find');
    const findOne = sinon.stub(Prompt, 'findOne');
    const write = sinon.stub(Prompt, 'findOneAndUpdate');
    const del = sinon.stub(Prompt, 'deleteOne');
    expect(await repo.list(org, 'nope', { scope: 'mine', skip: 0, limit: 10 })).to.deep.equal({ rows: [], total: 0 });
    expect(await repo.findVisible(org, user, 'nope')).to.equal(null);
    expect(await repo.update(org, 'nope', { userId: user, isAdmin: true }, { title: 'x' })).to.equal(null);
    expect(await repo.delete(org, 'nope', { userId: user, isAdmin: true })).to.equal(false);
    expect(await repo.publish(org, 'nope', id)).to.equal(null);
    expect(await repo.unpublish('nope', id)).to.equal(null);
    expect(find.called || findOne.called || write.called || del.called).to.equal(false);
  });

  it("finds a prompt only when it is the viewer's own or published, in the organisation", async () => {
    const findOne = sinon.stub(Prompt, 'findOne').returns(query(row) as never);
    expect(await repo.findVisible(org, user, id)).to.include({ _id: id });
    expect(findOne.firstCall.args[0]).to.deep.equal({ _id: id, orgId: org, $or: [{ createdBy: user }, { visibility: 'org' }] });
    findOne.returns(query(null) as never);
    expect(await repo.findVisible(org, user, id)).to.equal(null);
  });

  it('puts who may write in the update itself, and sets only the given fields', async () => {
    const write = sinon.stub(Prompt, 'findOneAndUpdate').returns(query(row) as never);
    await repo.update(org, id, { userId: user, isAdmin: false }, { content: 'new' });
    const [filter, change] = write.firstCall.args as unknown as [Record<string, unknown>, Record<string, unknown>];
    expect(filter).to.deep.equal({ _id: id, orgId: org, $or: [{ visibility: 'private', createdBy: user }] });
    expect(change).to.deep.equal({ $set: { content: 'new' } });

    await repo.update(org, id, { userId: user, isAdmin: true }, { title: 't2', content: 'c2' });
    const [adminFilter, both] = write.secondCall.args as unknown as [Record<string, unknown>, Record<string, unknown>];
    expect(adminFilter.$or).to.deep.equal([{ visibility: 'private', createdBy: user }, { visibility: 'org' }]);
    expect(both).to.deep.equal({ $set: { title: 't2', content: 'c2' } });
  });

  it('lets a writer with no id and no admin right change nothing', async () => {
    const write = sinon.stub(Prompt, 'findOneAndUpdate');
    const del = sinon.stub(Prompt, 'deleteOne');
    expect(await repo.update(org, id, { userId: 'nope', isAdmin: false }, { title: 'x' })).to.equal(null);
    expect(await repo.delete(org, id, { userId: 'nope', isAdmin: false })).to.equal(false);
    expect(write.called || del.called).to.equal(false);
  });

  it('deletes with the same writer rule, and says whether a row went', async () => {
    const del = sinon.stub(Prompt, 'deleteOne').resolves({ deletedCount: 1 } as never);
    expect(await repo.delete(org, id, { userId: user, isAdmin: false })).to.equal(true);
    expect(del.firstCall.args[0]).to.deep.equal({ _id: id, orgId: org, $or: [{ visibility: 'private', createdBy: user }] });
    del.resolves({ deletedCount: 0 } as never);
    expect(await repo.delete(org, id, { userId: user, isAdmin: false })).to.equal(false);
  });

  it('publishes only a prompt of its creator, and unpublishes only a published one', async () => {
    const write = sinon.stub(Prompt, 'findOneAndUpdate').returns(query(row) as never);
    await repo.publish(org, user, id);
    expect(write.firstCall.args.slice(0, 2)).to.deep.equal([{ _id: id, orgId: org, createdBy: user }, { $set: { visibility: 'org' } }]);
    await repo.unpublish(org, id);
    expect(write.secondCall.args.slice(0, 2)).to.deep.equal([{ _id: id, orgId: org, visibility: 'org' }, { $set: { visibility: 'private' } }]);
    write.returns(query(null) as never);
    expect(await repo.unpublish(org, id)).to.equal(null);
  });
});
