import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import { MongoOrgEraseRepository, orgPathOf } from '../../../../src/libs/repositories/org-erase/mongo';
import { Org } from '../../../../src/modules/user_management/schema/org.schema';
import { OutboxEvent } from '../../../../src/libs/repositories/outbox/schema/outbox.schema';
import { OAuthAgentRegistration } from '../../../../src/modules/oauth_provider/schema/oauth.agent_registration.schema';

/** A model whose documents are `{ _id, orgId }` rows held in memory; `find`/`deleteMany`/`countDocuments` see the filter. */
function fakeModel(
  name: string,
  rows: Array<Record<string, unknown>>,
  orgScoped = true,
  schema: { paths: Record<string, unknown>; singleNestedPaths?: Record<string, unknown> } = { paths: orgScoped ? { orgId: {} } : {} },
) {
  const at = (row: Record<string, unknown>, path: string): unknown =>
    path.split('.').reduce<unknown>((v, k) => (v && typeof v === 'object' ? (v as Record<string, unknown>)[k] : undefined), row);
  const filters: unknown[] = [];
  const matches = (row: Record<string, unknown>, f: Record<string, unknown>): boolean =>
    Object.entries(f).every(([k, v]) => {
      if (k === '$nor') return !(v as Array<Record<string, unknown>>).some((n) => matches(row, n));
      if (k === '$or') return (v as Array<Record<string, unknown>>).some((n) => matches(row, n));
      if (k === '_id') return ((v as { $in: unknown[] }).$in ?? [v]).includes(row._id);
      return at(row, k) === v;
    });
  return {
    modelName: name,
    filters,
    rows,
    schema,
    find(f: Record<string, unknown>) {
      filters.push(f);
      const found = rows.filter((r) => matches(r, f));
      const q = { limit: () => q, lean: () => q, exec: async () => found };
      return q;
    },
    async deleteMany(f: Record<string, unknown>) {
      const before = rows.length;
      for (let i = rows.length - 1; i >= 0; i -= 1) if (matches(rows[i]!, f)) rows.splice(i, 1);
      return { deletedCount: before - rows.length };
    },
    async countDocuments(f: Record<string, unknown>) {
      filters.push(f);
      return rows.filter((r) => matches(r, f)).length;
    },
  };
}

describe('MongoOrgEraseRepository', () => {
  afterEach(() => sinon.restore());

  const install = (models: ReturnType<typeof fakeModel>[]) => {
    sinon.stub(mongoose, 'modelNames').returns(['org', ...models.map((m) => m.modelName)]);
    sinon.stub(mongoose, 'model').callsFake(((name: string) =>
      name === 'org' ? Org : models.find((m) => m.modelName === name)) as never);
    sinon.stub(OutboxEvent, 'find').returns({ limit: () => ({ lean: () => ({ exec: async () => [] }) }) } as never);
    sinon.stub(OutboxEvent, 'countDocuments').resolves(0 as never);
    sinon.stub(OAuthAgentRegistration, 'find').returns({ limit: () => ({ lean: () => ({ exec: async () => [] }) }) } as never);
    sinon.stub(OAuthAgentRegistration, 'countDocuments').resolves(0 as never);
  };

  it('mongo deletes orgId-scoped models except Org and retained', async () => {
    const users = fakeModel('users', [{ _id: 1, orgId: 'o1' }, { _id: 2, orgId: 'o2' }]);
    const payments = fakeModel('Payment', [{ _id: 3, orgId: 'o1' }]);
    const global = fakeModel('settings', [{ _id: 4 }], false);
    const apps = fakeModel('oauthApp', [
      { _id: 5, orgId: 'o1' },
      { _id: 6, orgId: 'o1', isDynamic: true },
      { _id: 7, orgId: 'o1', clientId: 'pipeshub-agent' },
    ]);
    install([users, payments, global, apps]);
    const orgDelete = sinon.stub(Org, 'deleteMany');
    const repo = new MongoOrgEraseRepository();

    expect(await repo.countOrgDocs('o1', new Set(['Payment']))).to.deep.equal({ users: 1, oauthApp: 1 });
    expect(await repo.deleteOrgDocs('o1', new Set(['Payment']))).to.deep.equal({ users: 1, oauthApp: 1 });
    expect(users.rows).to.deep.equal([{ _id: 2, orgId: 'o2' }]);
    expect(payments.rows).to.have.length(1);
    expect(global.rows).to.have.length(1);
    // The instance clients other organisations use stay.
    expect(apps.rows.map((r) => r._id)).to.deep.equal([6, 7]);
    expect(orgDelete.called).to.equal(false);
  });

  it('a model that keeps the organisation in a nested field (citations: metadata.orgId) is erased and counted too', async () => {
    const citations = fakeModel(
      'citation',
      [{ _id: 1, metadata: { orgId: 'o1' } }, { _id: 2, metadata: { orgId: 'o2' } }],
      true,
      { paths: { metadata: {}, content: {} }, singleNestedPaths: { 'metadata.orgId': {}, 'metadata.recordId': {} } },
    );
    const plainNested = fakeModel('share', [{ _id: 3, owner: { orgId: 'o1' } }], true, { paths: { 'owner.orgId': {} } });
    install([citations, plainNested]);
    const repo = new MongoOrgEraseRepository();

    expect(await repo.countOrgDocs('o1', new Set())).to.deep.equal({ citation: 1, share: 1 });
    expect(await repo.deleteOrgDocs('o1', new Set())).to.deep.equal({ citation: 1, share: 1 });
    expect(citations.rows).to.deep.equal([{ _id: 2, metadata: { orgId: 'o2' } }]);
    expect(await repo.countOrgDocs('o1', new Set())).to.deep.equal({});
  });

  it('orgPathOf: the top-level orgId wins, else the shallowest nested one, else none', () => {
    expect(orgPathOf({ paths: { orgId: {}, 'a.orgId': {} } })).to.equal('orgId');
    expect(orgPathOf({ paths: { 'a.b.orgId': {} }, singleNestedPaths: { 'metadata.orgId': {} } })).to.equal('metadata.orgId');
    expect(orgPathOf({ paths: { name: {} }, singleNestedPaths: {} })).to.equal(null);
  });

  it('the outbox is matched on the org\'s ordering keys only', async () => {
    install([]);
    await new MongoOrgEraseRepository().deleteOrgDocs('o1', new Set());
    const filter = (OutboxEvent.find as sinon.SinonStub).firstCall.args[0];
    const re = new RegExp(filter.orderingKey.$regex);
    // A conversation's change rows (`conversation:<org>:<session>`) go with the org too.
    expect(['org:o1', 'user:o1:u1', 'cp:o1', 'conversation:o1:s1'].every((k) => re.test(k))).to.equal(true);
    expect(['org:o10', 'user:o10:u1', 'user:x:o1', 'cp:o10', 'conversation:o10:s1', 'conversation:x:o1'].some((k) => re.test(k))).to.equal(false);
  });

  it("the control plane's head row of the org (keyed by the org's id) is erased and counted", async () => {
    const heads = fakeModel('CpOrgHead', [{ _id: 'o1' }, { _id: 'o2' }], false);
    install([heads]);
    const repo = new MongoOrgEraseRepository();
    expect(await repo.countOrgDocs('o1', new Set())).to.deep.equal({ CpOrgHead: 1 });
    expect(await repo.deleteOrgDocs('o1', new Set())).to.deep.equal({ CpOrgHead: 1 });
    expect(heads.rows).to.deep.equal([{ _id: 'o2' }]);
    expect(await repo.countOrgDocs('o1', new Set())).to.deep.equal({});
  });

  it('selects past-grace deleted orgs that are not erased, with the configured filter and paths', async () => {
    const find = sinon.stub(Org, 'find').returns({
      sort: () => ({ limit: () => ({ lean: () => ({ exec: async () => [{ _id: new mongoose.Types.ObjectId('507f1f77bcf86cd799439012') }] }) }) }),
    } as never);
    const cutoff = new Date('2026-10-01');
    const repo = new MongoOrgEraseRepository({ dueFilter: { kind: { $ne: 'x' } } });
    const now = new Date('2026-12-01');
    const rows = await repo.listEraseDue(cutoff, 5, now);
    expect(rows[0]!.id).to.equal('507f1f77bcf86cd799439012');
    // An org waiting out a failed final check is left out before the limit, so it holds no slot.
    expect(find.firstCall.args[0]).to.deep.equal({
      kind: { $ne: 'x' },
      isDeleted: true,
      deletedAt: { $lte: cutoff },
      'erase.erasedAt': { $exists: false },
      'erase.retryAt': { $not: { $gt: now } },
    });
  });

  it('keeps each track under its own paths; a failed check clears requestedAt, a passed one scrubs the tombstone', async () => {
    const update = sinon.stub(Org, 'updateOne').resolves({} as never);
    const repo = new MongoOrgEraseRepository({
      paths: { selected: { requestedAt: 's.req', attempts: 's.att', zeroCheck: 's.zc', erasedAt: 's.done' } },
    });
    const at = new Date('2026-11-01');
    await repo.markRequested('o1', 'deleted', at, true);
    expect(update.lastCall.args[1]).to.deep.equal({ $set: { 'erase.requestedAt': at }, $inc: { 'erase.attempts': 1 } });
    await repo.markRequested('o1', 'selected', at, false);
    expect(update.lastCall.args[1]).to.deep.equal({ $set: { 's.req': at } });
    const retryAt = new Date('2026-11-01T01:00:00Z');
    await repo.markChecked('o1', 'deleted', { at, ok: false, residual: { graph: 1 } }, ['contactEmail'], retryAt);
    expect(update.lastCall.args[1]).to.deep.equal({
      $set: { 'erase.zeroCheck': { at, ok: false, residual: { graph: 1 } }, 'erase.retryAt': retryAt },
      $inc: { 'erase.residualChecks': 1 },
      $unset: { 'erase.requestedAt': '' },
    });
    // A track whose paths name no back-off keeps it beside its attempts.
    await repo.markChecked('o1', 'selected', { at, ok: false, residual: { graph: 1 } }, [], retryAt);
    expect(update.lastCall.args[1]).to.deep.equal({
      $set: { 's.zc': { at, ok: false, residual: { graph: 1 } }, 's.retryAt': retryAt },
      $inc: { 's.residualChecks': 1 },
      $unset: { 's.req': '' },
    });
    await repo.markChecked('o1', 'selected', { at, ok: true, residual: {} }, ['contactEmail']);
    expect(update.lastCall.args[1]).to.deep.equal({
      $set: { 's.zc': { at, ok: true, residual: {} }, 's.done': at },
      $unset: { contactEmail: '' },
    });
  });
});
