import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import { MongoOrgEraseRepository } from '../../../../src/libs/repositories/org-erase/mongo';
import { Org } from '../../../../src/modules/user_management/schema/org.schema';
import { OutboxEvent } from '../../../../src/libs/repositories/outbox/schema/outbox.schema';
import { OAuthAgentRegistration } from '../../../../src/modules/oauth_provider/schema/oauth.agent_registration.schema';

/** A model whose documents are `{ _id, orgId }` rows held in memory; `find`/`deleteMany`/`countDocuments` see the filter. */
function fakeModel(name: string, rows: Array<Record<string, unknown>>, orgScoped = true) {
  const filters: unknown[] = [];
  const matches = (row: Record<string, unknown>, f: Record<string, unknown>) =>
    Object.entries(f).every(([k, v]) => {
      if (k === '$nor') return !(v as Array<Record<string, unknown>>).some((n) => matches(row, n));
      if (k === '$or') return (v as Array<Record<string, unknown>>).some((n) => matches(row, n));
      if (k === '_id') return ((v as { $in: unknown[] }).$in ?? [v]).includes(row._id);
      return row[k] === v;
    });
  return {
    modelName: name,
    filters,
    rows,
    schema: { paths: orgScoped ? { orgId: {} } : {} },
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

  it('the outbox is matched on the org\'s ordering keys only', async () => {
    install([]);
    await new MongoOrgEraseRepository().deleteOrgDocs('o1', new Set());
    const filter = (OutboxEvent.find as sinon.SinonStub).firstCall.args[0];
    const re = new RegExp(filter.orderingKey.$regex);
    expect(['org:o1', 'user:o1:u1'].every((k) => re.test(k))).to.equal(true);
    expect(['org:o10', 'user:o10:u1', 'user:x:o1'].some((k) => re.test(k))).to.equal(false);
  });

  it('selects past-grace deleted orgs that are not erased, with the edition filter', async () => {
    const find = sinon.stub(Org, 'find').returns({
      sort: () => ({ limit: () => ({ lean: () => ({ exec: async () => [{ _id: new mongoose.Types.ObjectId('507f1f77bcf86cd799439012') }] }) }) }),
    } as never);
    const cutoff = new Date('2026-10-01');
    const rows = await new MongoOrgEraseRepository().listEraseDue(cutoff, { kind: { $ne: 'x' } }, 5);
    expect(rows[0]!._id).to.equal('507f1f77bcf86cd799439012');
    expect(find.firstCall.args[0]).to.deep.equal({
      kind: { $ne: 'x' },
      isDeleted: true,
      deletedAt: { $lte: cutoff },
      'erase.erasedAt': { $exists: false },
    });
  });
});
