/**
 * MongoUserRepository.createMany against a stubbed Users model. Outside a transaction `Users.create` with an array
 * saves each document on its own, so a row the schema refuses fails after the others are stored; the PostgreSQL store
 * writes the batch in one transaction. The service-account rules are therefore checked for every row before anything
 * is saved. Real-store behaviour is in the identity contract.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { Users } from '../../../../src/modules/user_management/schema/users.schema';
import { MongoUserRepository } from '../../../../src/libs/repositories/user/mongo';
import { BadRequestError } from '../../../../src/libs/errors/http.errors';

describe('MongoUserRepository.createMany', () => {
  const repo = new MongoUserRepository();
  afterEach(() => sinon.restore());

  const invitee = (email: string, role: 'admin' | 'member' = 'member') => ({
    email,
    isDeleted: false,
    hasLoggedIn: false,
    role,
  });

  it('refuses a batch holding a reserved address for a person and saves none of it', async () => {
    const create = sinon.stub(Users, 'create').resolves([] as never);

    let err: unknown;
    try {
      await repo.createMany('o1', [
        invitee('nightly-sync@service.pipeshub.internal'),
        invitee('alice@example.test'),
      ]);
    } catch (e) {
      err = e;
    }

    expect(err).to.be.instanceOf(BadRequestError);
    expect((err as Error).message).to.equal(
      'Only a service account can use an address at service.pipeshub.internal',
    );
    expect(create.called).to.be.false;
  });

  it('refuses a service account holding the admin role and saves none of the batch', async () => {
    const create = sinon.stub(Users, 'create').resolves([] as never);

    let err: unknown;
    try {
      await repo.createMany('o1', [
        invitee('a@example.test'),
        { ...invitee('svc-x-o1@service.pipeshub.internal', 'admin'), kind: 'service' as const },
      ]);
    } catch (e) {
      err = e;
    }

    expect(err).to.be.instanceOf(BadRequestError);
    expect(create.called).to.be.false;
  });
});
