/**
 * PATCH /users/:id/language: a person saves the screen language they chose, on their own account only.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import * as userRepository from '../../../src/libs/repositories/user';
import { UserController } from '../../../src/modules/user_management/controller/users.controller';
import { ForbiddenError, NotFoundError } from '../../../src/libs/errors/http.errors';

const ME = '507f1f77bcf86cd799439011';
const SOMEONE_ELSE = '507f1f77bcf86cd799439012';

describe('Saving the screen language on the account', () => {
  let updateProfile: sinon.SinonStub;
  const controller = Object.create(UserController.prototype) as UserController;

  beforeEach(() => {
    updateProfile = sinon.stub();
    sinon.stub(userRepository, 'getUserRepository').returns({ updateProfile } as never);
  });
  afterEach(() => sinon.restore());

  const call = async (id: string, language: string) => {
    const res = { json: sinon.spy() };
    const next = sinon.spy();
    await controller.updateLanguage(
      { user: { userId: ME, orgId: 'org1' }, params: { id }, body: { language } } as never,
      res as never,
      next,
    );
    return { res, next };
  };

  it("writes the language on the caller's own account and answers it", async () => {
    updateProfile.resolves({ _id: ME, language: 'de-DE' });
    const { res, next } = await call(ME, 'de-DE');
    expect(next.called).to.equal(false);
    expect(updateProfile.calledOnceWithExactly('org1', ME, { language: 'de-DE' })).to.equal(true);
    expect(res.json.calledOnceWithExactly({ language: 'de-DE' })).to.equal(true);
  });

  it('takes the caller\'s own id in capitals too: the same account', async () => {
    updateProfile.resolves({ _id: ME, language: 'de-DE' });
    const { next } = await call(ME.toUpperCase(), 'de-DE');
    expect(next.called).to.equal(false);
    expect(updateProfile.calledOnce).to.equal(true);
  });

  it("refuses another person's account, writing nothing", async () => {
    const { res, next } = await call(SOMEONE_ELSE, 'de-DE');
    expect(next.firstCall.args[0]).to.be.instanceOf(ForbiddenError);
    expect(updateProfile.called).to.equal(false);
    expect(res.json.called).to.equal(false);
  });

  it('answers 404 when the account was removed', async () => {
    updateProfile.resolves(null);
    const { next } = await call(ME, 'de-DE');
    expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError);
  });
});
