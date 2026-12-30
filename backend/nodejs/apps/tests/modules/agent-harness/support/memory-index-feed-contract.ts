/**
 * The memory index feed's contract (`MemoryIndexFeed`, MEM-V2 V1.3): a partition's sequence, its changed contents, the
 * reset of an erased person and the org's erasure. Run against the in-memory feed and both document stores.
 */
import { expect } from 'chai';
import {
  makeOrgContext,
  runWithOrgContext,
} from '../../../../src/libs/context/orgContext';
import type { MemoryIndexFeed } from '../../../../src/modules/agent-harness/ports/memory-index-feed';

export interface MemoryIndexFeedFixture {
  feed: () => MemoryIndexFeed;
  newId(): string;
  /** Whether marks of one partition may interleave (a standalone MongoDB has no transactions). */
  standalone?(): boolean;
}

const key = (n: number): string => n.toString(16).padStart(64, '0');

export function describeMemoryIndexFeedContract(fx: MemoryIndexFeedFixture): void {
  const as = <T>(org: string, fn: () => Promise<T>): Promise<T> =>
    runWithOrgContext(
      makeOrgContext({ orgId: org, userId: fx.newId(), kind: 'user', source: 'jwt' }),
      fn,
    );

  describe('MemoryIndexFeed contract (MEM-V2 V1.3)', () => {
    it('a partition never marked is at 0 and has nothing to give', async () => {
      const org = fx.newId();
      await as(org, async () => {
        const feed = fx.feed();
        expect(await feed.seq(org, 'person:a')).to.equal(0);
        expect(await feed.since(org, 'person:a', 0, 10)).to.deep.equal({ seq: 0, contentKeys: [] });
      });
    });

    it('each mark moves the sequence by one and gives what changed after a watermark, each content once', async () => {
      const org = fx.newId();
      await as(org, async () => {
        const feed = fx.feed();
        expect(await feed.mark(org, 'person:a', [key(1), key(2)])).to.equal(1);
        expect(await feed.mark(org, 'person:a', [key(2), key(3)])).to.equal(2);
        expect(await feed.since(org, 'person:a', 0, 10)).to.deep.equal({
          seq: 2,
          contentKeys: [key(1), key(2), key(3)],
        });
        expect(await feed.since(org, 'person:a', 1, 10)).to.deep.equal({
          seq: 2,
          contentKeys: [key(2), key(3)],
        });
        expect(await feed.since(org, 'person:a', 2, 10)).to.deep.equal({ seq: 2, contentKeys: [] });
        // An empty mark is not a change.
        expect(await feed.mark(org, 'person:a', [])).to.equal(2);
      });
    });

    it('cannot say (null) for a watermark ahead of the sequence, or when more changed than asked', async () => {
      const org = fx.newId();
      await as(org, async () => {
        const feed = fx.feed();
        await feed.mark(org, 'person:a', [key(1), key(2), key(3)]);
        expect(await feed.since(org, 'person:a', 5, 10)).to.equal(null);
        expect(await feed.since(org, 'person:a', 0, 2)).to.equal(null);
        expect(await feed.since(org, 'person:a', 0, 3)).to.not.equal(null);
      });
    });

    it('a reset forgets every change: a watermark from before it cannot catch up, one after it can', async () => {
      const org = fx.newId();
      await as(org, async () => {
        const feed = fx.feed();
        await feed.mark(org, 'person:a', [key(1)]);
        const reset = await feed.reset(org, 'person:a');
        expect(reset).to.equal(2);
        expect(await feed.since(org, 'person:a', 1, 10)).to.equal(null);
        expect(await feed.since(org, 'person:a', 2, 10)).to.deep.equal({ seq: 2, contentKeys: [] });
        await feed.mark(org, 'person:a', [key(4)]);
        expect(await feed.since(org, 'person:a', 2, 10)).to.deep.equal({ seq: 3, contentKeys: [key(4)] });
      });
    });

    it('partitions and orgs stay apart, and the org erasure takes only its own rows', async () => {
      const [org, other] = [fx.newId(), fx.newId()];
      await as(org, async () => {
        const feed = fx.feed();
        await feed.mark(org, 'person:a', [key(1)]);
        await feed.mark(org, 'team:a', [key(2)]);
        expect(await feed.since(org, 'person:a', 0, 10)).to.deep.equal({ seq: 1, contentKeys: [key(1)] });
      });
      await as(other, async () => {
        const feed = fx.feed();
        await feed.mark(other, 'person:a', [key(9)]);
      });
      await as(org, async () => {
        const feed = fx.feed();
        expect(await feed.eraseOrg(org)).to.be.greaterThan(0);
        expect(await feed.seq(org, 'person:a')).to.equal(0);
        expect(await feed.seq(org, 'team:a')).to.equal(0);
      });
      const listed = await fx.feed().orgs();
      expect(listed).to.include(other);
      expect(listed).to.not.include(org);
      await as(other, async () => {
        expect(await fx.feed().since(other, 'person:a', 0, 10)).to.deep.equal({ seq: 1, contentKeys: [key(9)] });
      });
    });

    it('concurrent marks of one partition each get their own sequence, and a reader at a sequence sees all marked by it', async function () {
      if (fx.standalone?.() === true) this.skip();
      const org = fx.newId();
      await as(org, async () => {
        const feed = fx.feed();
        const seqs = await Promise.all(
          Array.from({ length: 8 }, (_, i) => feed.mark(org, 'person:a', [key(100 + i)])),
        );
        expect([...seqs].sort((a, b) => a - b)).to.deep.equal([1, 2, 3, 4, 5, 6, 7, 8]);
        const page = await feed.since(org, 'person:a', 0, 100);
        expect(page?.seq).to.equal(8);
        expect(page?.contentKeys).to.have.length(8);
        // Each content carries the sequence of its own mark: a reader after mark n sees the marks after it only.
        const third = seqs.indexOf(3);
        expect((await feed.since(org, 'person:a', 3, 100))?.contentKeys).to.not.include(key(100 + third));
      });
    });
  });
}
