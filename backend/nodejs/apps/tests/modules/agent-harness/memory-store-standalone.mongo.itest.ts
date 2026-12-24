/**
 * Governed memory on a MongoDB without transactions (a standalone server, `REPLICA_SET_AVAILABLE=false`): the store
 * contract, races between a correction and the memory it replaces, and a crash between the steps of an accept.
 * The store is built without transactions, so the path runs on a replica set too (CI) and on a standalone server.
 * Run as execution-store.mongo.itest.ts says (`MONGO_IT_URI`, a replica set or a standalone server).
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { Model } from 'mongoose';
import sinon from 'sinon';
import { InMemoryRecordReadAccess } from '../../../src/modules/agent-harness/adapters/in-memory-record-access';
import { MemoryService } from '../../../src/modules/agent-harness/application/memory-service';
import { SharedCitationService } from '../../../src/modules/agent-harness/application/shared-citations';
import {
  isCurrent,
  MemoryEntry,
} from '../../../src/modules/agent-harness/domain/memory';
import { AgentMemoryModel } from '../../../src/libs/repositories/agent-harness/memory/schema/memory.schema';
import { MongoMemoryStore } from '../../../src/libs/repositories/agent-harness/memory/mongo';
import {
  describeMemoryStoreContract,
  memoryFixture,
} from './support/memory-store-contract';
import {
  connectHarnessMongo,
  disconnectHarnessMongo,
  registerHarnessModels,
} from './support/harness-mongo';

registerHarnessModels([AgentMemoryModel] as unknown as Array<Model<never>>);

const outcome = async (work: Promise<unknown>): Promise<string> => {
  try {
    const answer = await work;
    return answer === null
      ? 'null'
      : typeof answer === 'string'
        ? answer
        : 'ok';
  } catch (error) {
    return `throw:${(error as { code?: string }).code ?? (error as Error).message}`;
  }
};
const soon = <T>(work: () => Promise<T>): Promise<T> =>
  new Promise((resolve) => setTimeout(resolve, Math.random() * 6)).then(work);
/** Accepted and current at once: two versions of one fact, which no interleaving may leave. */
const bothCurrent = (
  old: MemoryEntry | null,
  fix: MemoryEntry | null,
): boolean =>
  old !== null &&
  isCurrent(old) &&
  fix?.status === 'accepted' &&
  isCurrent(fix);

describe('governed memory on a MongoDB without transactions', function () {
  this.timeout(120_000);
  before(connectHarnessMongo);
  after(disconnectHarnessMongo);
  afterEach(() => sinon.restore());

  const fresh = async (repairAfterMs?: number): Promise<MongoMemoryStore> => {
    await AgentMemoryModel.deleteMany({});
    return new MongoMemoryStore({ transactions: false, repairAfterMs });
  };

  describeMemoryStoreContract(
    'mongo without transactions',
    () => fresh(),
    () => {
      const stub = sinon
        .stub(AgentMemoryModel, 'updateOne')
        .throws(new Error('retiring failed'));
      return () => stub.restore();
    },
  );

  describe('a correction and the memory it replaces', () => {
    let store: MongoMemoryStore;
    beforeEach(async () => {
      store = await fresh();
    });
    const pair = async (status: MemoryEntry['status'] = 'pending') => {
      const old = memoryFixture();
      const fix = memoryFixture({
        status,
        label: null,
        replaces: old.memoryId,
      });
      await store.propose(old);
      await store.propose(fix);
      return { old, fix };
    };
    const accept = (fix: MemoryEntry, memoryId: string) =>
      store.updateCorrection(
        fix.orgId,
        fix.memoryId,
        { status: 'accepted', updatedAt: 80 },
        'pending',
        {
          memoryId,
          retire: true,
        },
      );
    const read = (entry: MemoryEntry) => store.get(entry.orgId, entry.memoryId);

    it('R1: accepted while the old memory is deleted: never accepted beside it', async () => {
      for (let i = 0; i < 30; i += 1) {
        const { old, fix } = await pair();
        await Promise.all([
          outcome(soon(() => accept(fix, old.memoryId))),
          outcome(soon(() => store.delete(old.orgId, old.memoryId))),
        ]);
        expect(bothCurrent(await read(old), await read(fix))).to.equal(false);
      }
    });

    it('R2: accepted while the correction is deleted: the old memory is never left hidden behind a correction that is gone', async () => {
      for (let i = 0; i < 30; i += 1) {
        const { old, fix } = await pair();
        await Promise.all([
          outcome(soon(() => accept(fix, old.memoryId))),
          outcome(soon(() => store.delete(fix.orgId, fix.memoryId))),
        ]);
        const [o, f] = [await read(old), await read(fix)];
        // Deleted while waiting, the correction gives it back; deleted once accepted, it takes it with it (FIX-R2 C2).
        if (f === null)
          expect(
            o === null || isCurrent(o),
            'retired by a correction that is gone',
          ).to.equal(true);
        else expect(f.status).to.equal('accepted');
      }
    });

    it('R3: accepted while the old memory is edited as current: the edit lands only while it is', async () => {
      for (let i = 0; i < 30; i += 1) {
        const { old, fix } = await pair();
        await Promise.all([
          outcome(soon(() => accept(fix, old.memoryId))),
          outcome(
            soon(() =>
              store.update(
                old.orgId,
                old.memoryId,
                { content: 'edited', updatedAt: 90 },
                { current: true },
              ),
            ),
          ),
        ]);
        expect(bothCurrent(await read(old), await read(fix))).to.equal(false);
      }
    });

    it('R4: the first write fails: nothing is written', async () => {
      const { old, fix } = await pair();
      sinon.stub(AgentMemoryModel, 'updateOne').throws(new Error('down'));
      expect(await outcome(accept(fix, old.memoryId))).to.equal('throw:down');
      sinon.restore();
      expect(await read(fix)).to.deep.equal(fix);
      expect(await read(old)).to.deep.equal(old);
    });

    it("R5: another org's memory is never retired", async () => {
      const theirs = memoryFixture({ orgId: '0000000000000000000000d2' });
      const fix = memoryFixture({
        status: 'pending',
        replaces: theirs.memoryId,
      });
      for (const entry of [theirs, fix]) await store.propose(entry);
      expect(await accept(fix, theirs.memoryId)).to.equal('replaced_changed');
      expect((await read(theirs))?.supersededBy ?? null).to.equal(null);
    });

    describe('a crash between the steps', () => {
      /** The next correction write throws, as if the process died before it. */
      const crashAccepting = () => {
        const real = AgentMemoryModel.findOneAndUpdate.bind(AgentMemoryModel);
        sinon.stub(AgentMemoryModel, 'findOneAndUpdate').callsFake(((
          ...args: Parameters<typeof real>
        ) => {
          if (
            (args[1] as { $set?: { status?: string } })?.$set?.status !==
            undefined
          )
            throw new Error('crashed');
          return real(...args);
        }) as never);
      };

      it('after retiring, before accepting: the old memory is hidden, never beside an accepted one; a read repairs it', async () => {
        const { old, fix } = await pair();
        crashAccepting();
        expect(await outcome(accept(fix, old.memoryId))).to.equal(
          'throw:crashed',
        );
        sinon.restore();
        const hidden = await read(old);
        expect(
          hidden?.supersededBy,
          'hidden while the accept may still be running',
        ).to.equal(fix.memoryId);
        expect((await read(fix))?.status).to.equal('pending');
        // Once the accept cannot still be running, the next read gives it back.
        const later = new MongoMemoryStore({
          transactions: false,
          repairAfterMs: 0,
        });
        expect(await later.get(old.orgId, old.memoryId)).to.deep.equal(old);
        expect(
          (await later.list(old.orgId, { limit: 10 }))
            .filter(isCurrent)
            .map((m) => m.memoryId),
        ).to.include(old.memoryId);
        expect(await accept(fix, old.memoryId)).to.deep.include({
          status: 'accepted',
        });
        expect((await read(old))?.supersededBy).to.equal(fix.memoryId);
      });

      it('after accepting, before the last write: a read keeps the old memory retired', async () => {
        const { old, fix } = await pair();
        const real = AgentMemoryModel.updateOne.bind(AgentMemoryModel);
        let calls = 0;
        sinon.stub(AgentMemoryModel, 'updateOne').callsFake(((
          ...args: Parameters<typeof real>
        ) => {
          calls += 1;
          if (calls === 2) throw new Error('crashed');
          return real(...args);
        }) as never);
        expect(await outcome(accept(fix, old.memoryId))).to.equal(
          'throw:crashed',
        );
        sinon.restore();
        const later = new MongoMemoryStore({
          transactions: false,
          repairAfterMs: 0,
        });
        expect(
          (await later.get(old.orgId, old.memoryId))?.supersededBy,
        ).to.equal(fix.memoryId);
        expect((await later.get(fix.orgId, fix.memoryId))?.status).to.equal(
          'accepted',
        );
        expect(
          await AgentMemoryModel.countDocuments({
            retiringSince: { $exists: true },
          }),
        ).to.equal(0);
      });

      it('a list of current memories repairs a move that died: given back, or left out without using up the limit', async () => {
        const later = new MongoMemoryStore({
          transactions: false,
          repairAfterMs: 0,
        });
        const current = async (limit: number) =>
          (
            await later.list(memoryFixture().orgId, {
              statuses: ['accepted'],
              current: true,
              limit,
            })
          ).map((m) => m.memoryId);
        const { old, fix } = await pair();
        crashAccepting();
        await outcome(accept(fix, old.memoryId));
        sinon.restore();
        expect(await current(10)).to.deep.equal([old.memoryId]);

        // Accepted, but the stamp stayed: the replaced memory, the newest here, must not take the only place.
        await accept(fix, old.memoryId);
        await AgentMemoryModel.updateOne(
          { memoryId: old.memoryId },
          { $set: { retiringSince: 1, createdAt: fix.createdAt + 1_000 } },
        );
        expect(await current(1)).to.deep.equal([fix.memoryId]);
      });

      it('giving the old memory back: a crash after the correction moved gives it back on the next read', async () => {
        const { old, fix } = await pair();
        expect(await accept(fix, old.memoryId)).to.deep.include({
          status: 'accepted',
        });
        const real = AgentMemoryModel.updateOne.bind(AgentMemoryModel);
        let calls = 0;
        sinon.stub(AgentMemoryModel, 'updateOne').callsFake(((
          ...args: Parameters<typeof real>
        ) => {
          calls += 1;
          if (calls === 2) throw new Error('crashed');
          return real(...args);
        }) as never);
        const back = store.updateCorrection(
          fix.orgId,
          fix.memoryId,
          { status: 'proposed', updatedAt: 81 },
          'accepted',
          {
            memoryId: old.memoryId,
            retire: false,
          },
        );
        expect(await outcome(back)).to.equal('throw:crashed');
        sinon.restore();
        expect((await read(fix))?.status).to.equal('proposed');
        const later = new MongoMemoryStore({
          transactions: false,
          repairAfterMs: 0,
        });
        expect(
          (await later.get(old.orgId, old.memoryId))?.supersededBy ?? null,
        ).to.equal(null);
      });

      it('a correction deleted while it waits gives back what it hid', async () => {
        const { old, fix } = await pair();
        crashAccepting();
        await outcome(accept(fix, old.memoryId));
        sinon.restore();
        expect(await store.delete(fix.orgId, fix.memoryId)).to.equal(true);
        expect(await read(old)).to.deep.equal(old);
      });
    });

    describe('through the service', () => {
      const service = () =>
        new MemoryService({
          store,
          settings: { read: async () => ({ mode: 'user', review: 'always' }) },
          access: new SharedCitationService(new InMemoryRecordReadAccess()),
          runs: { readClaimSubject: async () => null },
          now: () => 5_000,
        } as never);
      const viewer = (orgId: string) => ({
        orgId,
        userId: 'alice',
        authorization: 'Bearer alice',
      });
      const currentOf = async (ids: string[]) =>
        (await store.byIds(memoryFixture().orgId, ids)).filter(
          (m) => m.status === 'accepted' && isCurrent(m),
        );

      it('R6: two corrections of one memory accepted at once: one is current, the other waits and can then be accepted', async () => {
        for (let i = 0; i < 10; i += 1) {
          const old = memoryFixture();
          const c1 = memoryFixture({
            status: 'proposed',
            label: null,
            replaces: old.memoryId,
          });
          const c2 = memoryFixture({
            status: 'proposed',
            label: null,
            replaces: old.memoryId,
          });
          for (const entry of [old, c1, c2]) await store.propose(entry);
          const s = service();
          const v = viewer(old.orgId);
          await Promise.all([
            outcome(s.reviewOwn(v, c1.memoryId, 'accepted')),
            outcome(s.reviewOwn(v, c2.memoryId, 'accepted')),
          ]);
          const ids = [old.memoryId, c1.memoryId, c2.memoryId];
          expect(await currentOf(ids)).to.have.length(1);
          const loser = (await store.byIds(old.orgId, ids)).find(
            (m) => m.status === 'proposed',
          );
          if (loser !== undefined) {
            expect(
              await outcome(
                s.reviewOwn(
                  v,
                  loser.memoryId,
                  'accepted',
                  loser.currentHead ?? null,
                ),
              ),
            ).to.equal('ok');
            expect(await currentOf(ids)).to.have.length(1);
          }
        }
      });

      it('R6b: one correction accepted from two tabs at once is accepted once', async () => {
        for (let i = 0; i < 10; i += 1) {
          const old = memoryFixture();
          const c1 = memoryFixture({
            status: 'proposed',
            label: null,
            replaces: old.memoryId,
          });
          for (const entry of [old, c1]) await store.propose(entry);
          const s = service();
          const v = viewer(old.orgId);
          await Promise.all([
            outcome(s.reviewOwn(v, c1.memoryId, 'accepted')),
            outcome(s.reviewOwn(v, c1.memoryId, 'accepted')),
          ]);
          expect((await store.get(c1.orgId, c1.memoryId))?.status).to.equal(
            'accepted',
          );
          expect(await currentOf([old.memoryId, c1.memoryId])).to.have.length(
            1,
          );
        }
      });

      it('R7: correcting a memory still waiting for review: accepted once the card names it', async () => {
        const old = memoryFixture({ status: 'proposed', label: null });
        const c1 = memoryFixture({
          status: 'proposed',
          label: null,
          replaces: old.memoryId,
        });
        for (const entry of [old, c1]) await store.propose(entry);
        const s = service();
        const v = viewer(old.orgId);
        expect(await outcome(s.reviewOwn(v, c1.memoryId, 'accepted'))).to.equal(
          'throw:MEMORY_CHANGED',
        );
        const held = await store.get(c1.orgId, c1.memoryId);
        expect(
          await outcome(
            s.reviewOwn(v, c1.memoryId, 'accepted', held?.currentHead ?? null),
          ),
        ).to.equal('ok');
        expect(
          (await store.get(old.orgId, old.memoryId))?.supersededBy,
        ).to.equal(c1.memoryId);
      });

      it('R8: accepted in one tab while rejected in another: the old memory is never lost, and never beside it', async () => {
        for (let i = 0; i < 30; i += 1) {
          const old = memoryFixture();
          const c1 = memoryFixture({
            status: 'proposed',
            label: null,
            replaces: old.memoryId,
          });
          for (const entry of [old, c1]) await store.propose(entry);
          const s = service();
          const v = viewer(old.orgId);
          await Promise.all([
            outcome(soon(() => s.reviewOwn(v, c1.memoryId, 'accepted'))),
            outcome(soon(() => s.reviewOwn(v, c1.memoryId, 'rejected'))),
          ]);
          const [o, f] = [
            await store.get(old.orgId, old.memoryId),
            await store.get(c1.orgId, c1.memoryId),
          ];
          expect(o, 'the old memory').to.not.equal(null);
          expect(bothCurrent(o, f)).to.equal(false);
          if (f === null)
            expect(
              isCurrent(o!),
              'rejected: the old memory is current',
            ).to.equal(true);
        }
      });
    });
  });
});
