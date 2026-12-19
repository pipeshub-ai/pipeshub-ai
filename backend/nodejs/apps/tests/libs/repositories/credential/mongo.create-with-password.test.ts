/// <reference types="mocha" />
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { MongoCredentialRepository } from '../../../../src/libs/repositories/credential/mongo';
import { UserCredentials } from '../../../../src/modules/auth/schema/userCredentials.schema';

// QA-PT1-3: createWithPassword reports 'existing' (and writes nothing) when the account already has a credential row.
describe('MongoCredentialRepository.createWithPassword', () => {
  afterEach(() => sinon.restore());
  const input = { userId: 'u1', orgId: 'o1', hashedPassword: 'hash', ipAddress: '10.0.0.1' };

  it('inserts only when no row exists (one atomic upsert, setOnInsert) and says created', async () => {
    const update = sinon.stub(UserCredentials, 'updateOne').resolves({ upsertedCount: 1 } as never);
    expect(await new MongoCredentialRepository().createWithPassword(input)).to.equal('created');
    const [filter, change, options] = update.firstCall.args as unknown as [Record<string, unknown>, Record<string, any>, Record<string, unknown>];
    expect(filter).to.deep.equal({ userId: 'u1', orgId: 'o1' });
    expect(change.$setOnInsert).to.include({ hashedPassword: 'hash', userId: 'u1', orgId: 'o1' });
    expect(Object.keys(change)).to.deep.equal(['$setOnInsert']);
    expect(options).to.deep.equal({ upsert: true });
  });

  it('says existing, having written nothing, when a row was already there', async () => {
    sinon.stub(UserCredentials, 'updateOne').resolves({ upsertedCount: 0, matchedCount: 1 } as never);
    expect(await new MongoCredentialRepository().createWithPassword(input)).to.equal('existing');
  });

  it('refuses a missing ip address, which updateOne would not validate', async () => {
    const update = sinon.stub(UserCredentials, 'updateOne').resolves({ upsertedCount: 1 } as never);
    let error: unknown;
    try {
      await new MongoCredentialRepository().createWithPassword({ ...input, ipAddress: undefined });
    } catch (e) {
      error = e;
    }
    expect(error).to.be.instanceOf(Error);
    expect(update.called).to.equal(false);
  });
});
