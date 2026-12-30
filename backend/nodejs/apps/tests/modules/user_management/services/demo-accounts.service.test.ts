import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { UserCredentials } from '../../../../src/modules/auth/schema/userCredentials.schema';
import {
  DEMO_ACCOUNT_DOMAIN,
  isDemoAccountEmail,
  releaseRemovedSampleAddress,
  setSampleAccountsSignIn,
} from '../../../../src/modules/user_management/services/demo-accounts.service';
import * as docStore from '../../../../src/libs/repositories/doc-store';
import * as outbox from '../../../../src/libs/repositories/outbox';
import { stubHoldStore } from '../../../helpers/hold-store-stubs';
import { setUserRepository } from '../../../../src/libs/repositories/user';

describe('sample accounts', () => {
  beforeEach(() => void stubHoldStore());
  afterEach(() => {
    sinon.restore();
    setUserRepository();
  });

  it('recognises only the reserved demo domain', () => {
    expect(isDemoAccountEmail('Bob@Acme-Demo.example')).to.equal(true);
    expect(isDemoAccountEmail('bob@acme-demo.example.com')).to.equal(false);
    expect(isDemoAccountEmail(undefined)).to.equal(false);
  });

  it('switches sign-in for the org sample accounts, never the caller', async () => {
    const setDisabled = sinon.stub().resolves(2);
    setUserRepository({ listAllLive: async () => [], setDisabledByEmailDomain: setDisabled } as never);
    const caller = '64b7f0c2a1b2c3d4e5f60718';

    expect(await setSampleAccountsSignIn('org-1', caller, false)).to.equal(2);

    // The org, the reserved demo domain only, never the caller, switched off.
    expect(setDisabled.firstCall.args).to.deep.equal(['org-1', DEMO_ACCOUNT_DOMAIN, caller, true]);
  });

  it('DEACT-6 (SEC-AZ-08): switching them off revokes their tokens and stops their harness work; switching on resumes nothing', async () => {
    const caller = '64b7f0c2a1b2c3d4e5f60718';
    const listAllLive = sinon.stub().resolves([
      { _id: 'alice', email: 'alice@acme-demo.example' },
      { _id: 'bob', email: 'bob@acme-demo.example' },
      // Only accounts still on are stopped, so a repeat stops nobody twice; never the caller; never a person.
      { _id: 'carol', email: 'carol@acme-demo.example', isDisabled: true },
      { _id: caller, email: 'me@acme-demo.example' },
      { _id: 'dave', email: 'dave@acme.example' },
    ]);
    setUserRepository({ listAllLive, setDisabledByEmailDomain: sinon.stub().resolves(2) } as never);
    const tokens = { revokeEveryTokenForUser: sinon.stub().resolves() };
    const deactivation = { deactivate: sinon.stub().resolves({ cancelledRuns: 1, pausedSchedules: 1 }) };

    await setSampleAccountsSignIn('org-1', caller, false, { tokens, deactivation });

    expect(listAllLive.firstCall.args).to.deep.equal(['org-1']);
    expect(tokens.revokeEveryTokenForUser.args).to.deep.equal([['alice', 'owner_deactivated'], ['bob', 'owner_deactivated']]);
    expect(deactivation.deactivate.args).to.deep.equal([
      ['org-1', 'alice', caller],
      ['org-1', 'bob', caller],
    ]);

    tokens.revokeEveryTokenForUser.resetHistory();
    deactivation.deactivate.resetHistory();
    await setSampleAccountsSignIn('org-1', caller, true, { tokens, deactivation });
    expect(tokens.revokeEveryTokenForUser.called).to.equal(false);
    expect(deactivation.deactivate.called).to.equal(false);
  });

  it('switching them on closes the graph for each account first; while it cannot be closed nobody is switched on', async () => {
    const caller = '64b7f0c2a1b2c3d4e5f60718';
    const setDisabled = sinon.stub().resolves(1);
    const prepareReturn = sinon.stub().resolves([]);
    const listAllLive = async () => [
      { _id: 'alice', email: 'alice@acme-demo.example', isDisabled: true },
      { _id: 'bob', email: 'bob@acme-demo.example' },
      { _id: caller, email: 'me@acme-demo.example', isDisabled: true },
      { _id: 'dave', email: 'dave@acme.example', isDisabled: true },
    ];
    setUserRepository({ listAllLive, prepareReturn, setDisabledByEmailDomain: setDisabled } as never);
    const config = { connectorBackend: 'http://127.0.0.1:1', scopedJwtSecret: 'secret' };

    expect(await setSampleAccountsSignIn('org-1', caller, true, {}, config)).to.equal(1);
    expect(prepareReturn.args).to.deep.equal([['org-1', ['alice']]]);
    expect(prepareReturn.calledBefore(setDisabled)).to.equal(true);

    setDisabled.resetHistory();
    prepareReturn.rejects(new Error('no answer'));
    const error = await setSampleAccountsSignIn('org-1', caller, true, {}, config).catch((e: unknown) => e);
    expect((error as { statusCode?: number }).statusCode).to.equal(503);
    expect(setDisabled.called).to.equal(false);
  });

  describe('releaseRemovedSampleAddress', () => {
    const EMAIL = 'bob@acme-demo.example';
    const removed = { _id: 'old-1', orgId: 'org-1', email: 'removed+old-1@removed.invalid', fullName: 'Bob', isDeleted: true };

    const world = (released: unknown) => {
      const users = {
        listRemovedIdsByEmail: sinon.stub().resolves(['old-1']),
        releaseRemovedAddress: sinon.stub().resolves(released),
        // A hard delete here would leave what the account had without its purge.
        deleteRemoved: sinon.stub().rejects(new Error('never hard-deleted')),
      };
      setUserRepository(users as never);
      const append = sinon.stub().resolves();
      sinon.stub(outbox, 'getOutboxRepository').returns({ append } as never);
      const creds = sinon.stub(UserCredentials, 'deleteMany').resolves({} as never);
      return { users, append, creds };
    };

    it("frees this org's removed account's address, keeps the account for its purge, and tells the graph", async () => {
      const { users, append, creds } = world(removed);

      await releaseRemovedSampleAddress(EMAIL, 'org-1');

      expect(users.listRemovedIdsByEmail.args).to.deep.equal([['org-1', EMAIL]]);
      expect(users.releaseRemovedAddress.firstCall.args.slice(0, 4)).to.deep.equal(['org-1', 'old-1', EMAIL, removed.email]);
      expect(users.deleteRemoved.called).to.equal(false);
      expect(append.callCount).to.equal(1);
      const event = JSON.parse(append.firstCall.args[0].value);
      expect(event.eventType).to.equal('userUpdated');
      expect(event.payload).to.deep.equal({ orgId: 'org-1', userId: 'old-1', email: removed.email, fullName: 'Bob' });
      // Stored in the unit that frees the address.
      expect(append.firstCall.args[1]).to.equal(users.releaseRemovedAddress.firstCall.args[4]);
      expect(creds.firstCall.args[0]).to.deep.equal({ userId: 'old-1' });
      expect(creds.calledAfter(append)).to.equal(true);
    });

    it('leaves an account an invite restored meanwhile alone, its credentials too', async () => {
      const { append, creds } = world(null);
      await releaseRemovedSampleAddress(EMAIL, 'org-1');
      expect(append.called).to.equal(false);
      expect(creds.called).to.equal(false);
    });

    it('puts the address back when the graph could not be told, so that a retry finds the account', async () => {
      const { users, append, creds } = world(removed);
      append.rejects(new Error('outbox down'));
      let failure: unknown;
      await releaseRemovedSampleAddress(EMAIL, 'org-1').catch((e: unknown) => { failure = e; });
      expect((failure as Error).message).to.equal('outbox down');
      expect(users.releaseRemovedAddress.secondCall.args).to.deep.equal(['org-1', 'old-1', removed.email, EMAIL]);
      expect(creds.called).to.equal(false);
    });

    it('puts no address back that this call did not write, or that a rollback took back', async () => {
      const refused = world(removed);
      refused.users.releaseRemovedAddress.onFirstCall().rejects(new Error('store down'));
      let failure: unknown;
      await releaseRemovedSampleAddress(EMAIL, 'org-1').catch((e: unknown) => { failure = e; });
      expect((failure as Error).message).to.equal('store down');
      expect(refused.users.releaseRemovedAddress.callCount).to.equal(1);

      sinon.restore();
      sinon.stub(docStore, 'unitsAreAtomic').returns(true);
      const rolledBack = world(removed);
      rolledBack.append.rejects(new Error('outbox down'));
      await releaseRemovedSampleAddress(EMAIL, 'org-1').catch((e: unknown) => { failure = e; });
      expect((failure as Error).message).to.equal('outbox down');
      expect(rolledBack.users.releaseRemovedAddress.callCount).to.equal(1);
    });

    it('reports the first failure when the address cannot be put back either', async () => {
      const { users, append } = world(removed);
      append.rejects(new Error('outbox down'));
      users.releaseRemovedAddress.onSecondCall().rejects(new Error('store down'));
      let failure: unknown;
      await releaseRemovedSampleAddress(EMAIL, 'org-1').catch((e: unknown) => { failure = e; });
      expect((failure as Error).message).to.equal('outbox down');
    });

    it('does nothing when there is no removed account', async () => {
      const { users, append } = world(removed);
      users.listRemovedIdsByEmail.resolves([]);
      await releaseRemovedSampleAddress(EMAIL, 'org-1');
      expect(users.releaseRemovedAddress.called).to.equal(false);
      expect(append.called).to.equal(false);
    });
  });
});
