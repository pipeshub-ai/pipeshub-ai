/**
 * The parts registry's own contract (`PartRegistry`): what every store keeps under concurrent writes and after an
 * interrupted one. Run against the in-memory registry and both document stores; the cases that need conversations
 * stay in `tests/stores/contract/memory-parts.contract.ts`.
 */
import { expect } from 'chai';
import {
  makeOrgContext,
  runWithOrgContext,
} from '../../../../src/libs/context/orgContext';
import {
  contentHashOf,
  registrationOf,
} from '../../../../src/modules/agent-harness/domain/memory-parts';
import type { PartRegistry } from '../../../../src/modules/agent-harness/ports/part-registry';

export interface PartRegistryFixture {
  registry: PartRegistry;
  newId(): string;
  /** Deletes a holder row behind the registry's back: what a write interrupted after its holder step leaves. */
  dropHolderRow?(
    orgId: string,
    sessionId: string,
    messageId: string,
  ): Promise<void>;
  /** Deletes a content row behind the registry's back (a store without a foreign key: MongoDB). */
  dropContentRow?(orgId: string, contentKey: string): Promise<void>;
  /** Whether the store runs without transactions (a standalone MongoDB). */
  standalone?(): boolean;
}

export function describePartRegistryContract(fx: PartRegistryFixture): void {
  const { registry } = fx;
  const world = () => {
    const org = fx.newId();
    const user = fx.newId();
    return {
      org,
      as: <T>(fn: () => Promise<T>): Promise<T> =>
        runWithOrgContext(
          makeOrgContext({
            orgId: org,
            userId: user,
            kind: 'user',
            source: 'jwt',
          }),
          fn,
        ),
    };
  };

  describe('PartRegistry contract (review of #8109)', () => {
    const reg = (
      sessionId: string,
      messageId: string,
      text: string,
      contentRev: number,
      authorId = 'author',
    ) =>
      registrationOf(
        sessionId,
        authorId,
        {
          messageId,
          messageType: 'user_query',
          content: text,
          createdAt: 1_000,
        },
        {
          contentRev,
          suspended: false,
          projectId: null,
          agentKey: null,
        },
      )!;

    describe('concurrent writes (review of #8109)', () => {
      it('an older registration never overwrites a newer one of the same message', async () => {
        const w = world();
        await w.as(async () => {
          await registry.putHolders(w.org, [reg('s1', 'm1', 'v2', 2)]);
          await registry.putHolders(w.org, [reg('s1', 'm1', 'v1', 1)]);
          const [held] = await registry.holdersOfSession(w.org, 's1');
          expect([held!.contentRev, held!.contentHash]).to.deep.equal([
            2,
            contentHashOf({ content: 'v2' }),
          ]);
          expect(await registry.counts(w.org)).to.deep.equal({
            parts: 1,
            holders: 1,
          });
        });
      });

      it('two first puts of one holder at once end at the later revision', async () => {
        const w = world();
        await w.as(async () => {
          for (let round = 0; round < 20; round += 1) {
            const s = `race${String(round)}`;
            await Promise.all([
              registry.putHolders(w.org, [reg(s, 'm', 'v1', 1)]),
              registry.putHolders(w.org, [reg(s, 'm', 'v2', 2)]),
            ]);
            const [held] = await registry.holdersOfSession(w.org, s);
            expect(held!.contentRev, `round ${String(round)}`).to.equal(2);
          }
        });
      });

      it('a holder put while the last other holder of its content is removed keeps its content', async () => {
        const w = world();
        await w.as(async () => {
          for (let round = 0; round < 15; round += 1) {
            const [a, b, words] = [
              `a${String(round)}`,
              `b${String(round)}`,
              `said ${String(round)}`,
            ];
            await registry.putHolders(w.org, [reg(a, 'm', words, 0)]);
            await Promise.all([
              registry.removeHolders(w.org, a),
              registry.putHolders(w.org, [reg(b, 'm', words, 0)]),
            ]);
            const [held] = await registry.holdersOfSession(w.org, b);
            expect(
              await registry.byContentKeys(w.org, [held!.contentKey]),
              `round ${String(round)}`,
            ).to.have.length(1);
          }
          expect(await registry.counts(w.org)).to.deep.equal({
            parts: 15,
            holders: 15,
          });
        });
      });

      it('the last two holders of one content removed at once leave no content behind', async () => {
        const w = world();
        await w.as(async () => {
          for (let round = 0; round < 15; round += 1) {
            const [a, b] = [`a${String(round)}`, `b${String(round)}`];
            // The same words held by two conversations (a fork and its source).
            await registry.putHolders(w.org, [
              reg(a, 'm', `words ${String(round)}`, 0),
              reg(b, 'm', `words ${String(round)}`, 0),
            ]);
            await Promise.all([
              registry.removeHolders(w.org, a),
              registry.removeHolders(w.org, b),
            ]);
          }
          expect(await registry.counts(w.org)).to.deep.equal({
            parts: 0,
            holders: 0,
          });
        });
      });
    });

    // Registered only where the fixture can run it: a skipped case fails CI's unexpected-skip check.
    if (fx.dropContentRow !== undefined && fx.standalone?.() === true) {
      it('a standalone retry of a put whose content row went missing writes it again (review of #8109)', async () => {
        const w = world();
        await w.as(async () => {
          const item = reg('s1', 'm1', 'kept', 0);
          await registry.putHolders(w.org, [item]);
          await fx.dropContentRow?.(w.org, item.part.contentKey);
          await registry.putHolders(w.org, [item]);
          expect(
            await registry.byContentKeys(w.org, [item.part.contentKey]),
          ).to.have.length(1);
        });
      });
    }

    // Registered only where the fixture can run it: a skipped case fails CI's unexpected-skip check.
    describe('the memory index listing (MEM-V2 V1.3)', () => {
      it("lists one partition's content keys in key order, by page, and no other partition's or org's", async () => {
        const w = world();
        const other = world();
        await w.as(async () => {
          const mine = ['a', 'b', 'c', 'd', 'e'].map((t, i) =>
            reg(`s${String(i)}`, 'm', `mine ${t}`, 0, 'alice'),
          );
          await registry.putHolders(w.org, [
            ...mine,
            reg('s9', 'm', 'theirs', 0, 'bob'),
          ]);
          const keys = mine.map((r) => r.part.contentKey).sort();
          const first = await registry.contentKeysOf(w.org, 'person:alice', null, 3);
          const rest = await registry.contentKeysOf(w.org, 'person:alice', first[2]!, 3);
          expect([...first, ...rest]).to.deep.equal(keys);
          expect(await registry.contentKeysOf(w.org, 'team:alice', null, 10)).to.deep.equal([]);
          expect(await registry.partitionsAfter(w.org, null, 10)).to.deep.equal([
            'person:alice',
            'person:bob',
          ]);
          expect(await registry.partitionsAfter(w.org, 'person:alice', 10)).to.deep.equal(['person:bob']);
        });
        await other.as(async () => {
          expect(await registry.contentKeysOf(other.org, 'person:alice', null, 10)).to.deep.equal([]);
          expect(await registry.partitionsAfter(other.org, null, 10)).to.deep.equal([]);
        });
      });
    });

    if (fx.dropHolderRow !== undefined) {
      it('repairOrphans removes a content row no holder names, and nothing else', async () => {
        const w = world();
        await w.as(async () => {
          await registry.putHolders(w.org, [
            reg('s1', 'm1', 'kept', 0),
            reg('s2', 'm1', 'lost', 0),
          ]);
          await fx.dropHolderRow?.(w.org, 's2', 'm1');
          expect(await registry.counts(w.org)).to.deep.equal({
            parts: 2,
            holders: 1,
          });
          expect(await registry.repairOrphans(w.org)).to.deep.equal({
            parts: 1,
            holders: 0,
          });
          expect(await registry.counts(w.org)).to.deep.equal({
            parts: 1,
            holders: 1,
          });
          expect(await registry.repairOrphans(w.org)).to.deep.equal({
            parts: 0,
            holders: 0,
          });
        });
      });
    }
  });
}
