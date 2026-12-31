import 'reflect-metadata';
import { stubHoldStore } from '../../../helpers/hold-store-stubs';
import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import { ServiceAccountsService } from '../../../../src/modules/user_management/services/service-accounts.service';
import { principalErasers } from '../support/principal-erasers';
import { Users } from '../../../../src/modules/user_management/schema/users.schema';
import { UserGroups } from '../../../../src/modules/user_management/schema/userGroup.schema';
import {
  getUserRepository,
  setUserRepository,
} from '../../../../src/libs/repositories/user';
import { UniqueConstraintError } from '../../../../src/libs/repositories/errors';
import { setGroupRepository } from '../../../../src/libs/repositories/group';
import { setProjectRepository } from '../../../../src/libs/repositories/project';
import { setConversationRepository } from '../../../../src/libs/repositories/conversation';
import { REMOVAL_NOT_FINISHED } from '../../../../src/modules/user_management/services/user-lifecycle.service';

/** The account as main's user and group repositories hold it: removal marks it deleted there. */
const storesHold = (account: { isDeleted: boolean; purge?: any }, admins: string[] = []): void => {
  setUserRepository({
    getServiceAccount: async () => (account.isDeleted ? null : account),
    getAny: async () => account,
    markDeleted: async (_org: string, _id: string, { heirUserId, handedOverProjects }: any) => {
      account.isDeleted = true;
      if (heirUserId) account.purge = { heirUserId, handedOverProjects };
      return account;
    },
    listAdminIds: async () => admins,
    listLiveByIds: async (_org: string, ids: string[]) => ids.map((_id) => ({ _id })),
    holdLiveAdmin: async () => true,
    holdRemoved: async () => account.purge ?? {},
    setPurgeState: async (_org: string, _id: string, _at: Date, purge: unknown) => {
      account.purge = purge;
      return true;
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
    setConversationRepository();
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
      sinon.stub(Users, 'find').returns({
        sort: () => ({
          exec: async () => [
            {
              _id: id,
              orgId,
              kind: 'service',
              isDeleted: false,
              email: `svc-nightly-sync-${orgId}@service.pipeshub.internal`,
            },
          ],
        }),
      } as any);

      try {
        await service.create(orgId, { slug: 'nightly-sync', fullName: 'X' });
        expect.fail('expected a duplicate name to be refused');
      } catch (error) {
        expect((error as Error).message).to.contain('already exists');
      }
    });

    describe('a name that was used before', () => {
      const otherOrg = new mongoose.Types.ObjectId().toString();
      const plain = (org: string): string =>
        `svc-nightly-sync-${org}@service.pipeshub.internal`;
      const second = (org: string): string =>
        `svc-nightly-sync-${org}.2@service.pipeshub.internal`;
      let rows: any[];

      /** The accounts as the stores hold them: one record per address, removed ones included. */
      beforeEach(() => {
        rows = [];
        setUserRepository({
          getByEmail: async (email: string) =>
            rows.find((r) => r.email === email) ?? null,
          listServiceAccounts: async (org: string) =>
            rows.filter((r) => r.orgId === org && !r.isDeleted),
          create: async (org: string, fields: object) => {
            const row = {
              _id: new mongoose.Types.ObjectId().toString(),
              orgId: org,
              isDeleted: false,
              ...(fields as { email: string }),
            };
            if (rows.some((r) => r.email === row.email))
              throw new UniqueConstraintError('users', { key: 'email' });
            rows.push(row);
            return { ...row };
          },
        } as never);
        setGroupRepository({ addToEveryone: async () => undefined } as never);
      });

      const held = (org: string, email: string, isDeleted: boolean): any => {
        const row = {
          _id: new mongoose.Types.ObjectId().toString(),
          orgId: org,
          email,
          kind: 'service',
          fullName: 'Before',
          description: 'before',
          isDeleted,
        };
        rows.push(row);
        return row;
      };
      const make = (service: ServiceAccountsService, org = orgId) =>
        service.create(org, {
          slug: 'nightly-sync',
          fullName: 'Nightly sync',
        });
      const refused = async (attempt: Promise<unknown>): Promise<void> => {
        const error = await attempt.then(
          () => null,
          (e: Error) => e,
        );
        expect(error?.message).to.contain('already exists');
      };

      it('makes a new account and leaves the deleted one as it is', async () => {
        const { service, events } = makeService();
        const before = held(orgId, plain(orgId), true);
        const kept = { ...before };

        const view = await make(service);

        expect(view.id).to.not.equal(before._id);
        expect(view).to.include({
          slug: 'nightly-sync',
          email: second(orgId),
          fullName: 'Nightly sync',
          isDisabled: false,
        });
        expect(view.description).to.equal(undefined);
        expect(before).to.deep.equal(kept);
        expect(events.publishEvent.callCount).to.equal(1);
        const event = events.publishEvent.firstCall.args[0];
        expect(event.eventType).to.equal('userAdded');
        expect(event.payload).to.include({
          orgId,
          userId: view.id,
          email: second(orgId),
          kind: 'service',
        });
      });

      it('gives every later account of the name an address of its own', async () => {
        const { service } = makeService();
        const ids = new Set<string>();
        const emails: string[] = [];
        for (let i = 0; i < 3; i += 1) {
          const view = await make(service);
          ids.add(view.id);
          emails.push(view.email);
          rows.at(-1).isDeleted = true;
        }
        expect(ids.size).to.equal(3);
        expect(emails).to.deep.equal([
          plain(orgId),
          second(orgId),
          `svc-nightly-sync-${orgId}.3@service.pipeshub.internal`,
        ]);
      });

      it('refuses the name while an account holds it, whatever its address', async () => {
        const { service, events } = makeService();
        held(orgId, second(orgId), false); // the plain address is free: its holder was purged
        await refused(make(service));
        expect(rows).to.have.length(1);
        expect(events.publishEvent.called).to.equal(false);
      });

      it('makes one account when two are asked for at once', async () => {
        const { service, events } = makeService();
        held(orgId, plain(orgId), true);
        const done = await Promise.allSettled([make(service), make(service)]);
        expect(done.map((d) => d.status).sort()).to.deep.equal([
          'fulfilled',
          'rejected',
        ]);
        expect(rows).to.have.length(2);
        expect(events.publishEvent.callCount).to.equal(1);
      });

      it('refuses the name when an account of it is made after the names were read', async () => {
        const { service, events } = makeService();
        let read = false;
        setUserRepository({
          ...getUserRepository(),
          listServiceAccounts: async () => {
            if (!read) held(orgId, plain(orgId), false);
            read = true;
            return [];
          },
        } as never);
        await refused(make(service));
        expect(rows).to.have.length(1);
        expect(events.publishEvent.called).to.equal(false);
      });

      it("neither takes nor is refused by another organisation's accounts of the same name", async () => {
        const { service } = makeService();
        const theirs = [
          held(otherOrg, plain(otherOrg), true),
          held(otherOrg, second(otherOrg), false),
        ];
        const kept = theirs.map((r) => ({ ...r }));

        const view = await make(service);

        expect(view.email).to.equal(plain(orgId));
        expect(theirs.map((r) => r._id)).to.not.include(view.id);
        expect(theirs).to.deep.equal(kept);
      });

      it('passes over a record of anyone else that holds the address', async () => {
        const { service } = makeService();
        const theirs = held(otherOrg, plain(orgId), true);
        const kept = { ...theirs };
        const view = await make(service);
        expect(view.email).to.equal(second(orgId));
        expect(theirs).to.deep.equal(kept);
      });
    });

    it('turns a duplicate-key race into a conflict rather than a 500', async () => {
      const { service } = makeService();
      sinon
        .stub(Users, 'findOne')
        .returns({ exec: sinon.stub().resolves(null) } as any);
      sinon.stub(Users, 'find').returns({ sort: () => ({ exec: async () => [] }) } as any);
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
      stubHoldStore({ kind: 'service' });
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
      storesHold(account, ['admin-1']);
      setProjectRepository({ transferOwner: async () => [], list: async () => ({ rows: [] }) } as never);
      setConversationRepository({ listOwnedForHandover: async () => [] } as never);

      await service.remove(orgId, id, 'admin-1');

      expect(assertHandOverPossible.calledOnceWith(orgId, id)).to.be.true;
      expect(handOverUser.calledOnceWith(orgId, id, 'admin-1', {
        onlyLive: true, heirUserId: 'admin-1', handedOverProjects: [], heirProjectRoles: [],
      })).to.be.true;
      expect(tokens.revokeAllForServiceAccount.calledOnce).to.equal(true);
      expect(events.publishEvent.calledOnce).to.equal(true);
    });

    for (const fails of [false, true]) {
    it(`a conversation in a shared project of its own goes to the owner of the project, once the project moved${fails ? '; the next delete does it when the chats failed' : ''}`, async () => {
      sinon.stub(process, 'env').value({ ...process.env, PIPESHUB_HARDENED: 'true', REPLICA_SET_AVAILABLE: 'false', DOC_STORE: 'mongo' });
      const { events } = makeService();
      const account: any = { _id: id, orgId, email: `svc-y-${orgId}@service.pipeshub.internal`, kind: 'service', isDeleted: false };
      storesHold(account, ['admin-1']);
      const live = getUserRepository().getAny;
      Object.assign(getUserRepository(), { getAny: async (org: string, who: string) => (who === id ? live(org, who) : { _id: who, isDeleted: false }) });
      const project = { _id: 'p1', orgId, userId: id, visibility: 'org', members: [] };
      setProjectRepository({
        getLive: async () => project,
        list: async (_o: string, who: string) => ({ rows: project.userId === who ? [project] : [] }),
        listWithLinkedKb: async () => [],
        transferOwner: async (_o: string, _from: string, to: string) => { project.userId = to; return ['p1']; },
      } as never);
      const transferOwners = sinon.stub().resolves(['s1']);
      if (fails) transferOwners.onFirstCall().rejects(new Error('store down'));
      setConversationRepository({ listOwnedForHandover: async () => [{ sessionId: 's1', shared: false, projectId: 'p1' }], transferOwners } as never);
      const handOverUser = sinon.stub().callsFake(async (_o, _id, _by, { heirUserId, handedOverProjects }) =>
        Object.assign(account, { isDeleted: true, purge: { heirUserId, handedOverProjects } }));
      const service = new ServiceAccountsService(events as any, null, null, { assertHandOverPossible: async () => undefined, handOverUser } as any);

      if (fails) {
        const error = await service.remove(orgId, id, 'admin-1').then(() => undefined, (e: Error) => e);
        expect(error?.message).to.equal(REMOVAL_NOT_FINISHED);
        expect([project.userId, transferOwners.callCount]).to.deep.equal(['admin-1', 1]);
        transferOwners.reset();
        transferOwners.resolves(['s1']);
      }
      await service.remove(orgId, id, 'admin-1');

      expect(handOverUser.calledOnce).to.equal(true);
      expect(transferOwners.args.map((args) => args.slice(0, 4))).to.deep.equal([[orgId, ['s1'], id, 'admin-1']]);
    });
    }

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
      storesHold(account, ['admin-1']);
      const transferOwner = sinon.stub().callsFake(async () => {
        expect(account.isDeleted).to.equal(true);
        return ['p1'];
      });
      setProjectRepository({
        transferOwner,
        list: async () => ({ rows: [{ _id: 'p1', visibility: 'private', members: [] }] }),
        listWithLinkedKb: async () => [],
      } as never);

      await service.remove(orgId, id, 'admin-1');

      expect(transferOwner.firstCall.args.slice(0, 3)).to.deep.equal([orgId, id, 'admin-1']);
      expect(events.publishEvent.firstCall.args[0]).to.deep.include({
        eventType: 'userDeleted',
        payload: { orgId, userId: id, email: account.email, reason: 'delete', heirUserId: 'admin-1' },
      });
    });

    it("a repeated delete by another admin names the owner of each project that moved, so its files go there", async () => {
      const { service, events } = makeService();
      const account: any = { _id: id, orgId, email: `svc-x-${orgId}@service.pipeshub.internal`, kind: 'service', isDeleted: false };
      storesHold(account, ['admin-1', 'admin-2']);
      const project = { _id: 'p1', userId: id, visibility: 'private', members: [], linkedKnowledgeBaseId: 'kb-1' };
      setProjectRepository({
        // The note each change of owner leaves on a project with files.
        accessMark: async () => '',
        moveAccessMark: async () => true,
        transferOwner: async (_o: string, from: string, to: string) => {
          if (project.userId !== from) return [];
          project.userId = to;
          return ['p1'];
        },
        list: async (_o: string, who: string) => ({ rows: project.userId === who ? [project] : [] }),
        listWithLinkedKb: async (_o: string, ids: string[]) => (ids.includes('p1') ? [project] : []),
      } as never);
      events.publishEvent.onFirstCall().rejects(new Error('outbox down'));

      const failed = await service.remove(orgId, id, 'admin-1').then(() => null, (error: Error) => error.message);
      expect(failed).to.equal(REMOVAL_NOT_FINISHED);
      await service.remove(orgId, id, 'admin-2');

      expect(project.userId).to.equal('admin-1');
      expect(events.publishEvent.lastCall.args[0].payload.projectCollections).to.deep.equal([{ id: 'kb-1', ownerUserId: 'admin-1' }]);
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
        expect((error as Error).message).to.equal('This service account was only partly restored. Delete it and create it again.');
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
