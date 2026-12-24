import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import bcrypt from 'bcryptjs';
import { BadRequestError } from '../../../../src/libs/errors/http.errors';
import { getCredentialRepository } from '../../../../src/libs/repositories/credential';
import {
  prepareStartingPassword,
  saveStartingCredential,
} from '../../../../src/modules/user_management/services/starting-password.service';
import { DEMO_ACCOUNT_DOMAIN } from '../../../../src/modules/user_management/services/demo-accounts.service';

const DEMO = `alice@${DEMO_ACCOUNT_DOMAIN}`;
const STRONG = 'Str0ng!Passw0rd';

describe('starting-password.service', () => {
  afterEach(() => sinon.restore());

  describe('prepareStartingPassword', () => {
    it('hashes a strong password for a demo address and removes it from the account fields', async () => {
      const plan = await prepareStartingPassword({
        email: DEMO,
        fullName: 'Alice',
        password: STRONG,
      });

      expect(plan.userFields).to.deep.equal({ email: DEMO, fullName: 'Alice' });
      expect(plan.hashedPassword).to.be.a('string').and.not.equal(STRONG);
      expect(
        await bcrypt.compare(STRONG, plan.hashedPassword as string),
      ).to.equal(true);
    });

    it('refuses a password for an address outside the demo domain', async () => {
      let thrown: unknown;
      await prepareStartingPassword({
        email: 'bob@lab.test',
        password: STRONG,
      }).catch((e) => (thrown = e));

      expect(thrown).to.be.instanceOf(BadRequestError);
      expect((thrown as Error).message).to.include(
        'only be set for demo accounts',
      );
    });

    it('refuses a weak or non-string password for a demo address', async () => {
      for (const password of ['weak', 12345678, null]) {
        let thrown: unknown;
        await prepareStartingPassword({ email: DEMO, password }).catch(
          (e) => (thrown = e),
        );
        expect(thrown, String(password)).to.be.instanceOf(BadRequestError);
        expect((thrown as Error).message).to.include(
          'Password must be at least 8 characters',
        );
      }
    });

    it('leaves a body without a password alone, for any address', async () => {
      const plan = await prepareStartingPassword({
        email: 'carol@lab.test',
        fullName: 'Carol',
      });

      expect(plan).to.deep.equal({
        userFields: { email: 'carol@lab.test', fullName: 'Carol' },
        hashedPassword: undefined,
      });
    });
  });

  describe('saveStartingCredential', () => {
    it('writes the credential through the credential repository', async () => {
      const create = sinon
        .stub(getCredentialRepository(), 'createWithPassword')
        .resolves('existing');

      const outcome = await saveStartingCredential(
        { _id: 'u1', orgId: 'o1' },
        'hash',
        '10.0.0.1',
      );

      // The repository's answer reaches the caller: an existing credential is not rolled back.
      expect(outcome).to.equal('existing');
      expect(
        create.calledOnceWithExactly({
          userId: 'u1',
          orgId: 'o1',
          hashedPassword: 'hash',
          ipAddress: '10.0.0.1',
        }),
      ).to.equal(true);
    });
  });
});
