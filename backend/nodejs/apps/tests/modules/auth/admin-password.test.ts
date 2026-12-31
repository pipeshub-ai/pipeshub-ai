import { expect } from 'chai';
import sinon from 'sinon';
import { anAdminHasPassword } from '../../../src/modules/auth/utils/adminPassword';
import { getCredentialRepository } from '../../../src/libs/repositories/credential';
import { getUserRepository } from '../../../src/libs/repositories/user';

describe("whether an organization's administrators can sign in with a password", () => {
  beforeEach(() => {
    const users = getUserRepository();
    sinon.stub(users, 'listAdminIds').resolves(['admin']);
    sinon.stub(users, 'listLiveByIds').resolves([{ _id: 'admin' }] as never);
  });
  afterEach(() => sinon.restore());

  // The store answers for a password that is locked with no end only when not asked for usable ones.
  for (const [who, lockedForGood, answer] of [
    ['locked with no end', true, false],
    ['not locked', false, true],
  ] as const)
    it(`${answer ? 'counts' : 'does not count'} an administrator who is ${who}`, async () => {
      sinon
        .stub(getCredentialRepository(), 'userIdsWithPassword')
        .callsFake(async (_org, ids, opts) =>
          lockedForGood && opts?.usable ? [] : ids,
        );
      expect(await anAdminHasPassword('org')).to.equal(answer);
    });
});
