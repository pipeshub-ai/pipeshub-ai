import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import { ServiceAccountsService } from '../../../../src/modules/user_management/services/service-accounts.service';
import { principalErasers } from '../support/principal-erasers';
import { Users } from '../../../../src/modules/user_management/schema/users.schema';
import { UserGroups } from '../../../../src/modules/user_management/schema/userGroup.schema';
import { setUserRepository } from '../../../../src/libs/repositories/user';
import { setGroupRepository } from '../../../../src/libs/repositories/group';
import { setProjectRepository } from '../../../../src/libs/repositories/project';
import { REMOVAL_NOT_FINISHED } from '../../../../src/modules/user_management/services/user-lifecycle.service';

/** The account as main's user and group repositories hold it: removal marks it deleted there. */
const storesHold = (account: { isDeleted: boolean }): void => {
  setUserRepository({
    getServiceAccount: async () => (account.isDeleted ? null : account),
    getAny: async () => account,
    markDeleted: async () => {
      account.isDeleted = true;
      return account;
    },
  } as never);
  setGroupRepository({ removeFromAll: async () => undefined } as never);
};

function makeService() {
  const events = {
    start: sinon.stub().resolves(),
    stop: sinon.stub().resolves(),
    publishEvent: sinon.stub().resolves(),
  };
  const revoker = {
    revokeAllForServiceAccount: sinon.stub().resolves(),
    revokeDelegatedTokensForServiceAccount: sinon.stub().resolves(),
  };
  const service = new ServiceAccountsService(events as any);
  service.setTokenRevoker(revoker as any);
  return { service, events, revoker };
}

describe('ServiceAccountsService', () => {
  const orgId = new mongoose.Types.ObjectId().toString();
  const id = new mongoose.Types.ObjectId().toString();

  afterEach(() => {
    sinon.restore();
    setUserRepository();
    setGroupRepository();
    setProjectRepository();
  });

  describe('create', () => {
    it('rejects a name that would not make a valid address, before touching the database', async () => {
      const { service } = makeService();
      const findOne = sinon.stub(Users, 'findOne');

      // Note that mixed case is not in this list: the slug is lowercased
      // before it is checked, so "Nightly" is accepted and stored as
      // "nightly" rather than rejected.
      for (const bad of ['-bad', 'bad-', 'double--hyphen', 'has space', 'ab', 'a'.repeat(49)]) {
        try {
          await service.create(orgId, { slug: bad, fullName: 'X' });
          expect.fail(`expected "${bad}" to be rejected`);
        } catch (error) {
          expect((error as Error).message).to.contain('lowercase letters');
        }
      }
      expect(findOne.called).to.equal(false);
    });

    it('refuses a name already taken in the organisation', async () => {
      const { service } = makeService();
      sinon.stub(Users, 'findOne').returns({
        exec: sinon.stub().resolves({ _id: id, isDeleted: false }),
      } as any);

      try {
        await service.create(orgId, { slug: 'nightly-sync', fullName: 'X' });
        expect.fail('expected a duplicate name to be refused');
      } catch (error) {
        expect((error as Error).message).to.contain('already exists');
      }
    });

    it('restores a deleted account of the same name rather than failing', async () => {
      // The address is uniquely indexed and delete only marks the row, so a
      // lookup that skipped deleted rows would call the name free and then die
      // on the index. This is the case that used to be a 500.
      const { service, events } = makeService();
      const deleted = {
        _id: id,
        email: `svc-nightly-sync-${orgId}@service.pipeshub.internal`,
        orgId,
        isDeleted: true,
        kind: 'service',
      };
      sinon
        .stub(Users, 'findOne')
        .returns({ exec: sinon.stub().resolves(deleted) } as any);
      // The restore itself is one conditional update, not a read-then-save.
      const restore = sinon.stub(Users, 'findOneAndUpdate').returns({
        exec: sinon.stub().resolves({
          ...deleted,
          isDeleted: false,
          isDisabled: false,
          fullName: 'Nightly sync',
        }),
      } as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);

      const view = await service.create(orgId, {
        slug: 'nightly-sync',
        fullName: 'Nightly sync',
      });

      expect(view.id).to.equal(id);
      expect(view.isDisabled).to.equal(false);
      // `isDeleted: true` is part of the query, which is what makes the
      // transition happen once when two administrators race.
      expect(restore.firstCall.args[0]).to.include({ isDeleted: true });
      // The graph keys its node by the address, so it has to be told the
      // account is back.
      expect(events.publishEvent.calledOnce).to.equal(true);
      expect(events.publishEvent.firstCall.args[0].eventType).to.equal(
        'userAdded',
      );
    });

    it("will not restore another organisation's record that holds the address", async () => {
      // Email uniqueness is global, so the row holding this address need not
      // belong here: another organisation could have invited a person at it
      // and deleted them. Undeleting that row would resurrect someone else's
      // user and announce it to the graph under this organisation's id.
      const { service, events } = makeService();
      const otherOrgId = new mongoose.Types.ObjectId().toString();
      sinon.stub(Users, 'findOne').returns({
        exec: sinon.stub().resolves({
          _id: id,
          email: `svc-nightly-sync-${orgId}@service.pipeshub.internal`,
          orgId: otherOrgId,
          kind: 'service',
          isDeleted: true,
        }),
      } as any);
      const restore = sinon.stub(Users, 'findOneAndUpdate');

      try {
        await service.create(orgId, {
          slug: 'nightly-sync',
          fullName: 'Nightly sync',
        });
        expect.fail("expected another organisation's row to be refused");
      } catch (error) {
        expect((error as Error).message).to.contain('already exists');
      }
      expect(restore.called).to.equal(false);
      expect(events.publishEvent.called).to.equal(false);
    });

    it('will not restore a deleted human who happens to hold the address', async () => {
      const { service } = makeService();
      sinon.stub(Users, 'findOne').returns({
        exec: sinon.stub().resolves({
          _id: id,
          email: `svc-nightly-sync-${orgId}@service.pipeshub.internal`,
          orgId,
          kind: 'human',
          isDeleted: true,
        }),
      } as any);
      const restore = sinon.stub(Users, 'findOneAndUpdate');

      try {
        await service.create(orgId, {
          slug: 'nightly-sync',
          fullName: 'Nightly sync',
        });
        expect.fail('expected a human record to be refused');
      } catch (error) {
        expect((error as Error).message).to.contain('already exists');
      }
      expect(restore.called).to.equal(false);
    });

    it('clears a description the new request did not give', async () => {
      // Setting a field to undefined is a no-op in Mongoose, so the deleted
      // account's old description would otherwise survive into the restored
      // one — which is not what "every field is reset" means.
      const { service } = makeService();
      const deleted = {
        _id: id,
        email: `svc-nightly-sync-${orgId}@service.pipeshub.internal`,
        orgId,
        kind: 'service',
        isDeleted: true,
      };
      sinon
        .stub(Users, 'findOne')
        .returns({ exec: sinon.stub().resolves(deleted) } as any);
      const restore = sinon.stub(Users, 'findOneAndUpdate').returns({
        exec: sinon.stub().resolves({ ...deleted, isDeleted: false }),
      } as any);
      sinon.stub(Users, 'updateOne').returns({ exec: sinon.stub().resolves({}) } as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);

      await service.create(orgId, {
        slug: 'nightly-sync',
        fullName: 'Nightly sync',
      });

      const update = restore.firstCall.args[1] as any;
      expect(update.$unset).to.have.property('description');
      expect(update.$set).to.not.have.property('description');
    });

    it('revokes the old tokens before the account is live again', async () => {
      // Ordering is the point. Clearing isDeleted is what makes the auth
      // middleware start accepting this account's tokens again, so revoking
      // afterwards leaves a window where an old one works — and if that
      // revocation fails there is no rollback.
      const { service, revoker } = makeService();
      const deleted = {
        _id: id,
        email: `svc-nightly-sync-${orgId}@service.pipeshub.internal`,
        orgId,
        kind: 'service',
        isDeleted: true,
      };
      sinon
        .stub(Users, 'findOne')
        .returns({ exec: sinon.stub().resolves(deleted) } as any);
      const restore = sinon.stub(Users, 'findOneAndUpdate').returns({
        exec: sinon.stub().resolves({ ...deleted, isDeleted: false }),
      } as any);
      sinon.stub(Users, 'updateOne').returns({ exec: sinon.stub().resolves({}) } as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);

      await service.create(orgId, {
        slug: 'nightly-sync',
        fullName: 'Nightly sync',
      });

      // After the update, not before: the request that loses this race
      // restores nothing, and must not revoke tokens the winner's client has
      // already minted.
      expect(
        restore.calledBefore(revoker.revokeAllForServiceAccount),
      ).to.equal(true);
      // And it comes back disabled, so no pre-deletion token can authenticate
      // in the interval before revocation finishes.
      expect(restore.firstCall.args[1]!.$set.isDisabled).to.equal(true);
    });

    it('puts the account back to deleted if revocation fails after the restore', async () => {
      const { service } = makeService();
      const deleted = {
        _id: id,
        email: `svc-nightly-sync-${orgId}@service.pipeshub.internal`,
        orgId,
        kind: 'service',
        isDeleted: true,
      };
      sinon
        .stub(Users, 'findOne')
        .returns({ exec: sinon.stub().resolves(deleted) } as any);
      sinon.stub(Users, 'findOneAndUpdate').returns({
        exec: sinon.stub().resolves({ ...deleted, isDeleted: false }),
      } as any);
      const compensate = sinon
        .stub(Users, 'updateOne')
        .returns({ exec: sinon.stub().resolves({}) } as any);
      (service as unknown as { setTokenRevoker: (r: unknown) => void }).setTokenRevoker({
        revokeAllForServiceAccount: sinon.stub().rejects(new Error('broker down')),
        revokeDelegatedTokensForServiceAccount: sinon.stub().resolves(),
      });

      try {
        await service.create(orgId, {
          slug: 'nightly-sync',
          fullName: 'Nightly sync',
        });
        expect.fail('expected the restore to fail');
      } catch (error) {
        expect((error as Error).message).to.contain('broker down');
      }
      // Compensated, so the account is not left usable with pre-deletion
      // tokens — and scoped to this attempt, so a restore that failed slowly
      // cannot delete an account somebody else has since restored.
      expect(compensate.calledOnce).to.equal(true);
      expect(compensate.firstCall.args[1].$set).to.deep.equal({
        isDeleted: true,
      });
      expect(compensate.firstCall.args[0]).to.have.property('restoreOpId');
      expect(compensate.firstCall.args[1].$unset).to.have.property(
        'restoreOpId',
      );
    });

    it('refuses to restore at all when no revoker is wired', async () => {
      const events = {
        start: sinon.stub().resolves(),
        stop: sinon.stub().resolves(),
        publishEvent: sinon.stub().resolves(),
      };
      // Deliberately no setTokenRevoker: its absence means something is wrong
      // at startup, not that there is nothing to revoke.
      const bare = new ServiceAccountsService(events as any);
      sinon.stub(Users, 'findOne').returns({
        exec: sinon.stub().resolves({
          _id: id,
          email: `svc-nightly-sync-${orgId}@service.pipeshub.internal`,
          orgId,
          kind: 'service',
          isDeleted: true,
        }),
      } as any);
      const restore = sinon.stub(Users, 'findOneAndUpdate');

      try {
        await bare.create(orgId, {
          slug: 'nightly-sync',
          fullName: 'Nightly sync',
        });
        expect.fail('expected the restore to be refused');
      } catch (error) {
        expect((error as Error).message).to.contain('token revoker');
      }
      expect(restore.called).to.equal(false);
    });

    it('stops if the account is deleted while the restore is in flight', async () => {
      // remove() does not clear the restore marker, so matching on the marker
      // alone would re-enable a deleted row, add it back to every group,
      // announce it to the permission graph and return 201 for an account
      // that no longer exists.
      const { service, events, revoker } = makeService();
      const deleted = {
        _id: id,
        email: `svc-nightly-sync-${orgId}@service.pipeshub.internal`,
        orgId,
        kind: 'service',
        isDeleted: true,
      };
      sinon
        .stub(Users, 'findOne')
        .returns({ exec: sinon.stub().resolves(deleted) } as any);
      const update = sinon.stub(Users, 'findOneAndUpdate');
      // The compare-and-set wins.
      update.onFirstCall().returns({
        exec: sinon.stub().resolves({ ...deleted, isDeleted: false }),
      } as any);
      // The enable finds nothing, because a delete landed in between.
      update.onSecondCall().returns({ exec: sinon.stub().resolves(null) } as any);
      const groups = sinon.stub(UserGroups, 'updateOne').resolves({} as any);

      try {
        await service.create(orgId, {
          slug: 'nightly-sync',
          fullName: 'Nightly sync',
        });
        expect.fail('expected the restore to stop');
      } catch (error) {
        expect((error as Error).message).to.contain('changed while it was being restored');
      }
      // Revocation still happened, which is safe. Nothing after it did.
      expect(revoker.revokeAllForServiceAccount.calledOnce).to.equal(true);
      expect(groups.called).to.equal(false);
      expect(events.publishEvent.called).to.equal(false);
      // And the enable required the account to still exist.
      expect(update.secondCall.args[0]).to.include({ isDeleted: false });
    });

    it('refuses the loser of a restore race rather than restoring twice', async () => {
      // Both requests read the same deleted document; the conditional update
      // matches for the first and nothing for the second.
      const { service, events } = makeService();
      sinon.stub(Users, 'findOne').returns({
        exec: sinon.stub().resolves({
          _id: id,
          email: `svc-nightly-sync-${orgId}@service.pipeshub.internal`,
          orgId,
          kind: 'service',
          isDeleted: true,
        }),
      } as any);
      sinon
        .stub(Users, 'findOneAndUpdate')
        .returns({ exec: sinon.stub().resolves(null) } as any);

      try {
        await service.create(orgId, {
          slug: 'nightly-sync',
          fullName: 'Nightly sync',
        });
        expect.fail('expected the second restore to be refused');
      } catch (error) {
        expect((error as Error).message).to.contain('already exists');
      }
      // Nothing was announced to the permission graph for the loser.
      expect(events.publishEvent.called).to.equal(false);
    });

    it('does not let a restored account inherit the tokens it had before', async () => {
      // Restoring reuses the record, so its old tokens would otherwise come
      // back with the name — for whoever reused it, who need not be the
      // person who held them.
      const { service, revoker } = makeService();
      const deleted = {
        _id: id,
        email: `svc-nightly-sync-${orgId}@service.pipeshub.internal`,
        orgId,
        isDeleted: true,
        kind: 'service',
      };
      sinon
        .stub(Users, 'findOne')
        .returns({ exec: sinon.stub().resolves(deleted) } as any);
      sinon.stub(Users, 'findOneAndUpdate').returns({
        exec: sinon.stub().resolves({ ...deleted, isDeleted: false }),
      } as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);

      await service.create(orgId, {
        slug: 'nightly-sync',
        fullName: 'Nightly sync',
      });

      expect(revoker.revokeAllForServiceAccount.calledOnce).to.equal(true);
      expect(
        revoker.revokeAllForServiceAccount.firstCall.args,
      ).to.deep.equal([orgId, id]);
    });

    it('turns a duplicate-key race into a conflict rather than a 500', async () => {
      const { service } = makeService();
      sinon
        .stub(Users, 'findOne')
        .returns({ exec: sinon.stub().resolves(null) } as any);
      sinon.stub(UserGroups, 'updateOne').resolves({} as any);
      // The loser of a concurrent create: it passed the check, then the
      // unique index rejected its save.
      sinon
        .stub(Users.prototype, 'save')
        .rejects(Object.assign(new Error('E11000 duplicate key'), { code: 11000 }));

      try {
        await service.create(orgId, {
          slug: 'nightly-sync',
          fullName: 'Nightly sync',
        });
        expect.fail('expected a duplicate key error to become a conflict');
      } catch (error) {
        expect((error as Error).message).to.contain('already exists');
      }
    });
  });

  describe('lookups are confined to service accounts', () => {
    it('will not return a human user through a service-account route', async () => {
      const { service } = makeService();
      // A human's id resolves to nothing here because `kind` is part of the
      // query, not a check applied to whatever came back.
      const findOne = sinon
        .stub(Users, 'findOne')
        .returns({ exec: sinon.stub().resolves(null) } as any);

      try {
        await service.get(orgId, id);
        expect.fail('expected a non-service account to be not found');
      } catch (error) {
        expect((error as Error).message).to.equal('Service account not found');
      }
      expect(findOne.firstCall.args[0]).to.include({
        kind: 'service',
        orgId,
        isDeleted: false,
      });
    });

    it('treats a malformed id as not found rather than throwing a cast error', async () => {
      const { service } = makeService();
      const findOne = sinon.stub(Users, 'findOne');

      try {
        await service.get(orgId, 'not-an-object-id');
        expect.fail('expected a malformed id to be not found');
      } catch (error) {
        expect((error as Error).message).to.equal('Service account not found');
      }
      expect(findOne.called).to.equal(false);
    });
  });

  describe('remove', () => {
    it('revokes every token the account held', async () => {
      const { service, revoker } = makeService();
      const account: any = {
        _id: id,
        orgId,
        email: `svc-x-${orgId}@service.pipeshub.internal`,
        isDeleted: false,
      };
      // One read ends with `exec`, the other is awaited itself.
      sinon.stub(Users, 'findOne').callsFake((() =>
        Object.assign(Promise.resolve(account), { exec: async () => account })) as any);
      const remove = sinon.stub(Users, 'findOneAndUpdate').returns({
        exec: async () => Object.assign(account, { isDeleted: true }),
      } as any);
      sinon.stub(UserGroups, 'updateMany').resolves({} as any);

      await service.remove(orgId, id);

      const [filter, update] = remove.firstCall.args as any[];
      expect(filter).to.deep.equal({ orgId, _id: id, isDeleted: { $ne: true } });
      expect(update.$set.isDeleted).to.equal(true);
      expect(update.$set.deletedAt).to.be.instanceOf(Date);
      expect(revoker.revokeAllForServiceAccount.calledOnce).to.equal(true);
    });

    it('of two deletes at once, the one that finds the account already removed answers not found, announces nothing and changes nothing', async () => {
      const { service, events, revoker } = makeService();
      const account = { _id: id, orgId, email: `svc-x-${orgId}@service.pipeshub.internal`, isDeleted: false };
      const markDeleted = sinon.stub().resolves(null);
      setUserRepository({ getServiceAccount: async () => account, markDeleted } as never);
      const removeFromAll = sinon.stub().resolves();
      setGroupRepository({ removeFromAll } as never);

      let failed: unknown;
      try {
        await service.remove(orgId, id);
      } catch (error) {
        failed = error;
      }

      expect(String(failed)).to.include('Service account not found');
      expect(markDeleted.firstCall.args[2]).to.deep.equal({ onlyLive: true });
      expect(events.publishEvent.called).to.equal(false);
      expect(removeFromAll.called).to.equal(false);
      expect(revoker.revokeAllForServiceAccount.called).to.equal(false);
    });

    it('QA15-10: every principal store listed for a service account removal is erased once it is removed', async () => {
      const account: any = {
        _id: id,
        orgId,
        email: `svc-x-${orgId}@service.pipeshub.internal`,
        isDeleted: false,
        save: sinon.stub().resolvesThis(),
      };
      const erasers = principalErasers(
        'modules/user_management/services/service-accounts.service.ts#remove',
        () => account.isDeleted,
      );
      expect(erasers.stores).to.deep.equal(['modelAccounts', 'agentMemories', 'personalInstances']);
      const { modelAccounts, memories, personalInstances } = erasers.byField as Record<string, any>;
      const events = { start: sinon.stub().resolves(), stop: sinon.stub().resolves(), publishEvent: sinon.stub().resolves() };
      const service = new ServiceAccountsService(events as any, modelAccounts, memories, null, personalInstances, null);
      storesHold(account);

      await service.remove(orgId, id);

      expect(erasers.calls.map((c) => c.store)).to.deep.equal(erasers.stores);
      for (const call of erasers.calls) {
        expect(call, call.store).to.deep.include({ hook: 'eraseUser', principalDeleted: true });
        expect(call.args.map(String)).to.deep.equal([orgId, id]);
      }
      expect(account.isDeleted).to.equal(true);
    });

    it("FOLLOWUPS1-2: the account's own toolset instances and MCP servers go; a failure holds up no other step, and a second delete finishes it", async () => {
      const account: any = {
        _id: id,
        orgId,
        email: `svc-x-${orgId}@service.pipeshub.internal`,
        kind: 'service',
        isDeleted: false,
      };
      const broken: { failing?: string } = { failing: 'personalInstances' };
      const erasers = principalErasers(
        'modules/user_management/services/service-accounts.service.ts#remove',
        () => account.isDeleted,
        broken,
      );
      const { modelAccounts, memories, personalInstances } = erasers.byField as Record<string, any>;
      const events = { start: sinon.stub().resolves(), stop: sinon.stub().resolves(), publishEvent: sinon.stub().resolves() };
      const service = new ServiceAccountsService(events as any, modelAccounts, memories, null, personalInstances);
      storesHold(account);

      let failed: unknown;
      try {
        await service.remove(orgId, id);
      } catch (error) {
        failed = error;
      }

      expect((failed as Error).message).to.equal(REMOVAL_NOT_FINISHED);
      const call = erasers.calls.find((c) => c.store === 'personalInstances');
      expect(call?.args.map(String)).to.deep.equal([orgId, id]);
      expect(account.isDeleted).to.equal(true);
      expect(events.publishEvent.calledOnce).to.equal(true);

      broken.failing = undefined;
      await service.remove(orgId, id);

      expect(erasers.calls.filter((c) => c.store === 'personalInstances')).to.have.length(2);
      expect(events.publishEvent.calledTwice).to.equal(true);
    });

    it('answers not found for an account that was never there or is not a service account', async () => {
      const { service, revoker } = makeService();
      for (const row of [null, { _id: id, orgId, isDeleted: true, kind: 'human' }]) {
        const getAny = sinon.stub().resolves(row);
        setUserRepository({ getServiceAccount: async () => null, getAny } as never);
        const failed = await service.remove(orgId, id).then(() => null, (error: unknown) => error);
        expect(String(failed)).to.include('Service account not found');
        expect(getAny.firstCall.args, 'read in the org alone').to.deep.equal([orgId, id]);
      }
      expect(revoker.revokeAllForServiceAccount.called).to.equal(false);
    });

    it('CLEANUP-G2: removing a service account hands its conversations over, as the remover, with its removal: its tokens end and the event goes after it', async () => {
      const account: any = { _id: id, orgId, email: `svc-y-${orgId}@service.pipeshub.internal`, isDeleted: false, save: sinon.stub().resolvesThis() };
      const events = { start: sinon.stub().resolves(), stop: sinon.stub().resolves(), publishEvent: sinon.stub().resolves() };
      const assertHandOverPossible = sinon.stub().callsFake(async () => {
        expect(account.isDeleted).to.equal(false);
      });
      const tokens = { revokeAllForServiceAccount: sinon.stub().resolves() };
      const handOverUser = sinon.stub().callsFake(async () => {
        expect(tokens.revokeAllForServiceAccount.called).to.equal(false);
        expect(events.publishEvent.called).to.equal(false);
        account.isDeleted = true;
        return account;
      });
      const service = new ServiceAccountsService(events as any, null, null, { assertHandOverPossible, handOverUser } as any);
      service.setTokenRevoker(tokens as any);
      storesHold(account);
      setProjectRepository({ transferOwner: async () => [] } as never);

      await service.remove(orgId, id, 'admin-1');

      expect(assertHandOverPossible.calledOnceWith(orgId, id)).to.be.true;
      expect(handOverUser.calledOnceWith(orgId, id, 'admin-1', { onlyLive: true })).to.be.true;
      expect(tokens.revokeAllForServiceAccount.calledOnce).to.equal(true);
      expect(events.publishEvent.calledOnce).to.equal(true);
    });

    for (const stops of ['no admin', 'connectors', 'hand-over', 'already removed']) {
      it(`CLEANUP-G2: a removal that stops takes and announces nothing (${stops})`, async () => {
        const account = { _id: id, orgId, email: `svc-y-${orgId}@service.pipeshub.internal`, isDeleted: false };
        const markDeleted = sinon.stub();
        setUserRepository({ getServiceAccount: async () => account, markDeleted } as never);
        setGroupRepository({ removeFromAll: async () => undefined } as never);
        const events = { start: sinon.stub().resolves(), stop: sinon.stub().resolves(), publishEvent: sinon.stub().resolves() };
        const memories = { eraseUser: sinon.stub().resolves(0) };
        const instances = { eraseUser: sinon.stub().resolves(0), assertAnswers: async () => {
          if (stops === 'connectors') throw new Error('service down');
        } };
        const deletion = {
          assertHandOverPossible: stops === 'no admin' ? sinon.stub().rejects(new Error('no admin')) : sinon.stub().resolves(),
          handOverUser: sinon.stub().callsFake(async () => {
            if (stops === 'hand-over') throw new Error('store down');
            return null;
          }),
        };
        const service = new ServiceAccountsService(events as any, null, memories as any, deletion as any, instances as any);

        const failed = await service.remove(orgId, id).then(() => null, (error: unknown) => error);

        expect(failed).to.be.instanceOf(Error);
        expect(deletion.handOverUser.called).to.equal(stops === 'hand-over' || stops === 'already removed');
        expect(markDeleted.called, 'no removal beside the hand-over').to.equal(false);
        expect(events.publishEvent.called).to.equal(false);
        expect(memories.eraseUser.called || instances.eraseUser.called, 'nothing erased').to.equal(false);
      });
    }

    it('hands what the account made to the admin who removes it, as for a removed person', async () => {
      const { service, events } = makeService();
      const account = { _id: id, orgId, email: `svc-x-${orgId}@service.pipeshub.internal`, isDeleted: false };
      storesHold(account);
      const transferOwner = sinon.stub().callsFake(async () => {
        expect(account.isDeleted).to.equal(true);
        return ['p1'];
      });
      setProjectRepository({ transferOwner } as never);

      await service.remove(orgId, id, 'admin-1');

      expect(transferOwner.firstCall.args.slice(0, 3)).to.deep.equal([orgId, id, 'admin-1']);
      expect(events.publishEvent.firstCall.args[0]).to.deep.include({
        eventType: 'userDeleted',
        payload: { orgId, userId: id, email: account.email, reason: 'delete', heirUserId: 'admin-1' },
      });
    });

    it("ER-3: erases the account's model keys once it is removed", async () => {
      const account: any = {
        _id: id,
        orgId,
        email: `svc-x-${orgId}@service.pipeshub.internal`,
        isDeleted: false,
        save: sinon.stub().resolvesThis(),
      };
      const eraser = {
        eraseOrg: sinon.stub(),
        eraseUser: sinon.stub().callsFake(async () => {
          expect(account.isDeleted).to.equal(true);
          return 1;
        }),
      };
      const events = { start: sinon.stub().resolves(), stop: sinon.stub().resolves(), publishEvent: sinon.stub().resolves() };
      const service = new ServiceAccountsService(events as any, eraser);
      storesHold(account);

      await service.remove(orgId, id);

      expect(eraser.eraseUser.calledOnceWith(orgId, id)).to.equal(true);
      expect(account.isDeleted).to.equal(true);
    });
  });

  describe('update', () => {
    it('refuses to enable an account while a restore is in flight', async () => {
      // The disabled state is the only thing keeping a pre-deletion token out
      // of the auth middleware during revocation, and this endpoint is admin
      // plus user:write — so enabling has to be conditional rather than an
      // assignment to a document read a moment earlier.
      const { service } = makeService();
      const account: any = {
        _id: id,
        orgId,
        email: `svc-x-${orgId}@service.pipeshub.internal`,
        isDisabled: true,
        save: sinon.stub().resolvesThis(),
      };
      sinon
        .stub(Users, 'findOne')
        .returns({ exec: sinon.stub().resolves(account) } as any);
      // Nothing matches, because restoreOpId is set.
      const enable = sinon
        .stub(Users, 'findOneAndUpdate')
        .returns({ exec: sinon.stub().resolves(null) } as any);

      try {
        await service.update(orgId, id, { isDisabled: false });
        expect.fail('expected enabling to be refused mid-restore');
      } catch (error) {
        expect((error as Error).message).to.contain('being restored');
      }
      expect(enable.firstCall.args[0]).to.deep.include({
        restoreOpId: { $exists: false },
      });
      expect(account.save.called).to.equal(false);
    });

    it('enables an account when no restore is in flight', async () => {
      const { service } = makeService();
      const account: any = {
        _id: id,
        orgId,
        email: `svc-x-${orgId}@service.pipeshub.internal`,
        isDisabled: true,
        save: sinon.stub().resolvesThis(),
      };
      sinon
        .stub(Users, 'findOne')
        .returns({ exec: sinon.stub().resolves(account) } as any);
      sinon.stub(Users, 'findOneAndUpdate').returns({
        exec: sinon.stub().resolves({ ...account, isDisabled: false }),
      } as any);

      const view = await service.update(orgId, id, { isDisabled: false });

      expect(view.isDisabled).to.equal(false);
    });

    it('disables an account and leaves the record in place', async () => {
      const { service } = makeService();
      const account: any = {
        _id: id,
        email: `svc-x-${orgId}@service.pipeshub.internal`,
        fullName: 'Nightly sync',
        isDisabled: false,
        isDeleted: false,
        save: sinon.stub().resolvesThis(),
      };
      sinon
        .stub(Users, 'findOne')
        .returns({ exec: sinon.stub().resolves(account) } as any);

      const write = sinon
        .stub(Users, 'updateOne')
        .returns({ exec: sinon.stub().resolves({}) } as any);

      const view = await service.update(orgId, id, { isDisabled: true });

      expect(view.isDisabled).to.equal(true);
      expect(account.isDeleted).to.equal(false);
      // Written with a scoped update rather than saving the whole document.
      expect(write.firstCall.args[1]).to.deep.equal({
        $set: { isDisabled: true },
      });
    });

    // Disabling used to stop at this collection, and that was the behaviour
    // pinned here. It no longer is: an agent bound to a service account
    // searches as that identity on the permission graph alone, so an account
    // switched off here has to be switched off there too.
    const stubAccount = (isDisabled: boolean) => {
      const account: any = {
        _id: id,
        email: `svc-x-${orgId}@service.pipeshub.internal`,
        fullName: 'Old name',
        isDisabled,
        save: sinon.stub().resolvesThis(),
      };
      sinon
        .stub(Users, 'findOne')
        .returns({ exec: sinon.stub().resolves(account) } as any);
      sinon.stub(Users, 'updateOne').returns({ exec: sinon.stub().resolves({}) } as any);
      sinon.stub(Users, 'findOneAndUpdate').returns({
        exec: sinon.stub().resolves({ ...account, isDisabled: false }),
      } as any);
      return account;
    };

    it('tells the permission graph when an account is switched off', async () => {
      stubAccount(false);

      const { service, events } = makeService();
      await service.update(orgId, id, { isDisabled: true });

      expect(events.publishEvent.calledOnce).to.equal(true);
      const { eventType, payload } = events.publishEvent.firstCall.args[0];
      expect(eventType).to.equal('userUpdated');
      expect(payload.isDisabled).to.equal(true);
    });

    it('tells it again when the account is switched back on', async () => {
      // A flag written only on the way down would stay set afterwards.
      stubAccount(true);

      const { service, events } = makeService();
      await service.update(orgId, id, { isDisabled: false });

      expect(events.publishEvent.calledOnce).to.equal(true);
      expect(events.publishEvent.firstCall.args[0].payload.isDisabled).to.equal(
        false,
      );
    });

    it('carries the current state on a rename rather than leaving it stale', async () => {
      stubAccount(true);

      const { service, events } = makeService();
      await service.update(orgId, id, { fullName: 'New name' });

      expect(events.publishEvent.calledOnce).to.equal(true);
      const { eventType, payload } = events.publishEvent.firstCall.args[0];
      expect(eventType).to.equal('userUpdated');
      expect(payload.fullName).to.equal('New name');
      expect(payload.isDisabled).to.equal(true);
    });

    it('tells it again when a disable is retried over an already-off account', async () => {
      // An earlier attempt can write Mongo and then fail before publishing —
      // token revocation throws, or the broker is down. By the time the retry
      // arrives the account is already off, so nothing has changed; publishing
      // only on a change would leave the graph holding an account that is
      // switched off everywhere else, and a bound agent still searching with
      // it.
      stubAccount(true);

      const { service, events } = makeService();
      await service.update(orgId, id, { isDisabled: true });

      expect(events.publishEvent.calledOnce).to.equal(true);
      expect(events.publishEvent.firstCall.args[0].payload.isDisabled).to.equal(
        true,
      );
    });

    it('says nothing when the account was deleted while the write was in flight', async () => {
      // `stubAccount` reads the account, then the write matches nothing
      // because it was deleted in between. Nothing was stored, so telling the
      // graph what we meant to store would leave it holding a state no
      // database agrees with — and on a deleted account that is the state a
      // bound agent is checked against.
      const account: any = {
        _id: id,
        email: `svc-x-${orgId}@service.pipeshub.internal`,
        fullName: 'Old name',
        isDisabled: false,
        save: sinon.stub().resolvesThis(),
      };
      sinon
        .stub(Users, 'findOne')
        .returns({ exec: sinon.stub().resolves(account) } as any);
      sinon.stub(Users, 'updateOne').returns({
        exec: sinon.stub().resolves({ matchedCount: 0 }),
      } as any);

      const { service, events } = makeService();
      let threw = false;
      try {
        await service.update(orgId, id, { isDisabled: true });
      } catch {
        threw = true;
      }

      expect(threw).to.equal(true);
      expect(events.publishEvent.called).to.equal(false);
    });

    it('says nothing when neither the name nor the switch moved', async () => {
      stubAccount(false);

      const { service, events } = makeService();
      await service.update(orgId, id, { description: 'Just a note' });

      expect(events.publishEvent.called).to.equal(false);
    });
  });
});
