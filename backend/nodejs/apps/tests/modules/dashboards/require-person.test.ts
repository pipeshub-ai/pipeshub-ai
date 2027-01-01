import { expect } from 'chai';
import sinon from 'sinon';
import { getUserRepository } from '../../../src/libs/repositories/user';
import { requirePerson } from '../../../src/modules/dashboards/middlewares/require-person.middleware';
import { ADA, ORG } from './support/fake-dashboards';

describe('dashboards API: whom it admits', () => {
  afterEach(() => sinon.restore());

  /** What a request of this token gets while the account is this one: `next` without an error, or the status. */
  const said = async (user: object | undefined, account: object | null): Promise<number | 'admitted'> => {
    const read = sinon.stub(getUserRepository(), 'getAuthSnapshot').resolves(account as never);
    let error: { statusCode?: number } | undefined;
    await requirePerson({ user } as never, {} as never, (e?: unknown) => (error = e as typeof error));
    read.restore();
    return error === undefined ? 'admitted' : (error.statusCode ?? 0);
  };
  const ada = { orgId: ORG, userId: ADA };

  it('a member of the organisation as the store has the account now, whatever checked the token before', async () => {
    expect(await said(ada, { role: 'member' })).to.equal('admitted');
    expect(await said(ada, null), 'removed, or of another organisation').to.equal(401);
    expect(await said(ada, { role: 'member', isDisabled: true })).to.equal(401);
    expect(await said(ada, { role: 'member', kind: 'service' })).to.equal(403);
  });

  it('nobody whose token names no person', async () => {
    const live = { role: 'member' };
    for (const user of [undefined, {}, { orgId: ORG }, { userId: ADA }, { orgId: 'x', userId: ADA }]) expect(await said(user, live)).to.equal(401);
    expect(await said({ ...ada, isOAuth: true, principalKind: 'app' }, live)).to.equal(403);
    expect(await said({ ...ada, isOAuth: true, principalKind: 'human' }, live)).to.equal('admitted');
  });
});
