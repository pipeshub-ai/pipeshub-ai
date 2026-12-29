/**
 * What a person's deletion and deactivation read and write on main's user and conversation data (`OrgDeletionData`,
 * CLEANUP-G2), checked on PostgreSQL (`org-deletion.pg.itest.ts`). The world seeds rows outside the stores and reads
 * them back the same way.
 */
import { expect } from 'chai';
import type { OrgDeletionData } from '../../../../src/libs/repositories/agent-harness/org-deletion';
import type { Tx } from '../../../../src/libs/repositories/uow';
import { getUserRepository, type UserDto } from '../../../../src/libs/repositories/user';
import { getUsedAddressRepository } from '../../../../src/libs/repositories/used-address';
import { createPrincipalErasureJobs } from '../../../../src/libs/repositories/agent-harness/principal-erasure';
import { createErasureJobStore } from '../../../../src/libs/repositories/agent-harness/session-erasure';
import { PrincipalDeletionService } from '../../../../src/modules/user_management/services/principal-deletion.service';

export interface SeedUser {
  role?: 'admin' | 'member';
  kind?: 'human' | 'service';
  disabled?: boolean;
  fullName?: string;
  email?: string;
}

export interface OrgDeletionWorld {
  data: OrgDeletionData;
  /** Runs `work` as a request of the org does. */
  as: <T>(orgId: string, work: () => Promise<T>) => Promise<T>;
  transact: <T>(orgId: string, work: (tx: Tx) => Promise<T>) => Promise<T>;
  org(name?: { registeredName?: string; shortName?: string }): Promise<string>;
  /** Users are created one after another: a later one is younger. */
  user(orgId: string, opts?: SeedUser): Promise<string>;
  conversation(orgId: string, ownerId: string, opts?: { sharedWith?: string[]; deleted?: boolean }): Promise<string>;
  /** Shares a chat with one person, outside any transaction open here. */
  share(orgId: string, id: string, userId: string): Promise<unknown>;
  conversationState(
    orgId: string,
    id: string,
  ): Promise<{ owner: string; initiator: string; sharedWith: string[]; isDeleted: boolean; erasureRequestedAt?: number }>;
  isDisabled(orgId: string, userId: string): Promise<boolean>;
}

export function describeOrgDeletionDataContract(name: string, create: () => Promise<OrgDeletionWorld>): void {
  describe(`OrgDeletionData contract: ${name}`, () => {
    let w: OrgDeletionWorld;
    beforeEach(async () => {
      w = await create();
    });

    it('OD-4: the earliest active admin, never the deleted user, a disabled admin or a service account', async () => {
      const org = await w.org();
      const leaving = await w.user(org, { role: 'admin' });
      await w.user(org, { role: 'admin', disabled: true });
      await w.user(org, { kind: 'service' });
      const first = await w.user(org, { role: 'admin' });
      await w.user(org, { role: 'admin' });
      await w.user(org);
      expect(await w.data.earliestActiveAdmin(org, leaving)).to.equal(first);
      expect(await w.data.earliestActiveAdmin(org, first)).to.equal(leaving);
      const lonely = await w.org();
      const only = await w.user(lonely, { role: 'admin' });
      expect(await w.data.earliestActiveAdmin(lonely, only)).to.equal(null);
    });

    it("OD-5: a person's conversations: their own with whether shared; a shared one moves to the admin; a private one is marked for erasure", async () => {
      const org = await w.org();
      const leaving = await w.user(org);
      const admin = await w.user(org, { role: 'admin' });
      const reader = await w.user(org);
      const own = await w.conversation(org, leaving);
      const ownToo = await w.conversation(org, leaving);
      const shared = await w.conversation(org, leaving, { sharedWith: [reader, admin] });
      const sharedToo = await w.conversation(org, leaving, { sharedWith: [reader] });
      await w.conversation(org, leaving, { deleted: true });
      const readers = await w.conversation(org, reader);
      expect(await w.data.ownedConversations(org, leaving)).to.deep.equal(
        [
          { sessionId: own, shared: false },
          { sessionId: ownToo, shared: false },
          { sessionId: shared, shared: true },
          { sessionId: sharedToo, shared: true },
        ].sort((a, b) => a.sessionId.localeCompare(b.sessionId)),
      );
      await w.transact(org, async (tx) => {
        // Another owner's conversation among the ids does not move.
        await w.data.transferConversations(org, leaving, [shared, sharedToo, readers], admin, tx);
        await w.data.markConversationsErased(org, [own, ownToo], 1_234, tx);
      });
      expect(await w.conversationState(org, shared)).to.deep.include({ owner: admin, initiator: admin, sharedWith: [reader], isDeleted: false });
      expect(await w.conversationState(org, sharedToo)).to.deep.include({ owner: admin, initiator: admin, sharedWith: [reader], isDeleted: false });
      expect(await w.conversationState(org, readers)).to.deep.include({ owner: reader, initiator: reader, isDeleted: false });
      for (const id of [own, ownToo]) {
        expect(await w.conversationState(org, id)).to.deep.include({ isDeleted: true, erasureRequestedAt: 1_234 });
      }
      expect(await w.data.ownedConversations(org, leaving)).to.deep.equal([]);
    });

    it('OD-6: turning an account off and on', async () => {
      const org = await w.org();
      const member = await w.user(org, { fullName: 'Mia', email: 'mia@acme.test' });
      const users = getUserRepository();
      expect(await w.as(org, () => users.suspend(org, member))).to.equal(true);
      expect(await w.isDisabled(org, member)).to.equal(true);
      expect(await w.as(org, async () => users.noteClosed(org, await users.prepareReturn(org, [member])))).to.equal(true);
      expect(await w.as(org, () => users.reinstate(org, member))).to.equal(true);
      expect(await w.isDisabled(org, member)).to.equal(false);
    });

    describe("a removed account's chats", () => {
      /** An org with an admin, a person and a reader; the person has a private chat and one shared by name. */
      const seed = async () => {
        const org = await w.org();
        const admin = await w.user(org, { role: 'admin' });
        const leaving = await w.user(org);
        const reader = await w.user(org);
        const own = await w.conversation(org, leaving);
        const shared = await w.conversation(org, leaving, { sharedWith: [reader] });
        const handOver = (service = new PrincipalDeletionService(), asOrg = org): Promise<UserDto | null> =>
          w.as(asOrg, () => service.handOverUser(asOrg, leaving, admin, { onlyMember: true, onlyLive: true, heirUserId: admin }));
        const account = () => w.as(org, () => getUserRepository().getAny(org, leaving));
        const untouched = async () => {
          expect((await account())?.isDeleted).to.equal(false);
          expect(await w.conversationState(org, own)).to.deep.equal({ owner: leaving, initiator: leaving, sharedWith: [], isDeleted: false });
          expect(await w.conversationState(org, shared)).to.deep.equal({ owner: leaving, initiator: leaving, sharedWith: [reader], isDeleted: false });
        };
        const handedOver = async () => {
          expect(await account()).to.deep.include({ isDeleted: true, purge: { heirUserId: admin } });
          expect(await w.conversationState(org, own)).to.deep.include({ owner: leaving, isDeleted: true });
          expect(await w.conversationState(org, shared)).to.deep.include({ owner: admin, sharedWith: [reader], isDeleted: false });
        };
        /** The person shares the private chat by name, as a request of its own does. */
        const share = () => w.share(org, own, reader);
        return { org, admin, leaving, reader, own, account, share, handOver, untouched, handedOver };
      };

      /** The service with a queue of chats to erase that is down: the last write but one of a hand-over fails. */
      const failing = () =>
        new PrincipalDeletionService(
          createPrincipalErasureJobs(),
          new Proxy(createErasureJobStore(), {
            get: (target, prop) => {
              if (prop === 'enqueueMany') return () => Promise.reject(new Error('store down'));
              const value = Reflect.get(target, prop) as unknown;
              return typeof value === 'function' ? (value.bind(target) as unknown) : value;
            },
          }),
        );

      it('OD-7: go with the account: the private one is erased, the shared one moves, the heir is kept; a second delete finds none', async () => {
        const a = await seed();
        expect((await a.handOver())?._id).to.equal(a.leaving);
        await a.handedOver();
        expect(await a.handOver()).to.equal(null);
        await a.handedOver();
      });

      it('OD-8: a hand-over that fails leaves the account and every chat as they were; tried again it does all of it', async () => {
        const a = await seed();
        const failed = await a.handOver(failing()).then(() => null, (error: unknown) => error);
        expect(failed).to.be.instanceOf(Error);
        await a.untouched();
        expect((await a.handOver())?._id).to.equal(a.leaving);
        await a.handedOver();
      });

      it('OD-8b: a hand-over that fails remembers no address as given up; tried again it does', async () => {
        const a = await seed();
        const { email } = (await a.account())!;
        const used = () => w.as(a.org, () => getUsedAddressRepository().usedAmong(a.org, [email]));
        expect(await a.handOver(failing()).then(() => null, (error: unknown) => error)).to.be.instanceOf(Error);
        expect(await used()).to.deep.equal([]);
        expect((await a.handOver())?._id).to.equal(a.leaving);
        expect(await used()).to.deep.equal([email]);
      });

      it('OD-8c: a person removed by a hand-over comes back only after the graph was closed for them', async () => {
        const a = await seed();
        const users = getUserRepository();
        const { email } = (await a.account())!;
        const back = () => w.as(a.org, () => users.restoreByEmails(a.org, [email]));
        expect((await a.handOver())?._id).to.equal(a.leaving);
        expect(await back()).to.deep.equal([]);
        const due = await w.as(a.org, () => users.prepareReturn(a.org, [a.leaving]));
        expect(due.map((d) => d.id)).to.deep.equal([a.leaving]);
        expect(await back()).to.deep.equal([]);
        expect(await w.as(a.org, () => users.noteClosed(a.org, due))).to.equal(true);
        expect((await back()).map((u) => u._id)).to.deep.equal([a.leaving]);
      });

      it('OD-9: a person made an admin during the delete keeps the account and every chat', async () => {
        const a = await seed();
        await w.as(a.org, () => getUserRepository().promoteToAdmin(a.org, [a.leaving]));
        expect(await a.handOver()).to.equal(null);
        await a.untouched();
      });

      it('OD-11: a private chat shared after the delete was asked for and before its transaction is handed over, not erased', async () => {
        const a = await seed();
        const jobs = createPrincipalErasureJobs();
        const service = new PrincipalDeletionService(
          Object.assign(Object.create(jobs) as typeof jobs, {
            now: async () => {
              await a.share();
              return jobs.now();
            },
          }),
        );
        expect((await a.handOver(service))?._id).to.equal(a.leaving);
        expect(await w.conversationState(a.org, a.own)).to.deep.include({ owner: a.admin, sharedWith: [a.reader], isDeleted: false });
      });

      it('OD-12: a private chat shared between the read in the transaction and its erasure is not erased with somebody in it', async () => {
        const a = await seed();
        let share: Promise<unknown> | undefined;
        await w.transact(a.org, async (tx) => {
          const owned = await w.data.ownedConversations(a.org, a.leaving, tx);
          if (share === undefined) {
            // On a connection of its own: it waits for this transaction, or makes it run again.
            share = a.share().catch(() => null);
            await Promise.race([share, new Promise((resolve) => setTimeout(resolve, 300))]);
          }
          const alone = owned.filter((chat) => !chat.shared).map((chat) => chat.sessionId);
          await w.data.markConversationsErased(a.org, alone, 1_234, tx);
        });
        await share;
        const chat = await w.conversationState(a.org, a.own);
        expect(chat.isDeleted && chat.sharedWith.length > 0).to.equal(false);
        expect(chat.isDeleted || chat.sharedWith.length > 0, 'one of the two took effect').to.equal(true);
      });

      it("OD-10: another org's delete of the same id removes nobody and moves nothing, there or here", async () => {
        const [a, b] = [await seed(), await seed()];
        expect(await a.handOver(undefined, b.org)).to.equal(null);
        await a.untouched();
        await b.untouched();
      });
    });
  });
}
