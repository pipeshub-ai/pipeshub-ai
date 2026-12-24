import type { ClientSession } from 'mongoose';
import { MongoUnitOfWork, sessionOf } from '../../mongo';
import { isReplicaSet } from '../../../utils/replica-set';
import type {
  FeedPage,
  MemoryIndexFeed,
} from '../../../../modules/agent-harness/ports/memory-index-feed';
import { pageAsOf } from '../../../../modules/agent-harness/domain/memory-index';
import { AgentMemoryIndexFeedModel } from './schema/memory-index-feed.schema';

const rowId = (orgId: string, partitionKey: string, contentKey = ''): string =>
  `${orgId}:${partitionKey}:${contentKey}`;

/**
 * `MemoryIndexFeed` over `agentMemoryIndexFeed`. On a replica set a mark is one transaction: the partition row's
 * increment is a write, so two marks of one partition conflict and one re-runs, and the sequence a reader sees covers
 * every content marked at it. A standalone server writes the increment, then the contents (see the port).
 */
export class MongoMemoryIndexFeed implements MemoryIndexFeed {
  private inUnit<T>(
    fn: (s: ClientSession | undefined) => Promise<T>,
  ): Promise<T> {
    return new MongoUnitOfWork(isReplicaSet()).run((tx) => fn(sessionOf(tx)));
  }

  private async bump(
    orgId: string,
    partitionKey: string,
    session: ClientSession | undefined,
    reset: boolean,
  ): Promise<number> {
    const row = await AgentMemoryIndexFeedModel.findOneAndUpdate(
      { _id: rowId(orgId, partitionKey) },
      {
        $inc: { seq: 1 },
        $setOnInsert: { orgId, partitionKey, contentKey: '', floor: 0 },
      },
      { upsert: true, returnDocument: 'after', session },
    ).lean();
    // An upsert answered 'after' always returns the row.
    const seq = row.seq;
    if (reset)
      await AgentMemoryIndexFeedModel.updateOne(
        { _id: rowId(orgId, partitionKey) },
        { $set: { floor: seq } },
        { session },
      );
    return seq;
  }

  mark(
    orgId: string,
    partitionKey: string,
    contentKeys: readonly string[],
  ): Promise<number> {
    if (contentKeys.length === 0) return this.seq(orgId, partitionKey);
    return this.inUnit(async (session) => {
      const seq = await this.bump(orgId, partitionKey, session, false);
      await AgentMemoryIndexFeedModel.bulkWrite(
        [...new Set(contentKeys)].map((contentKey) => ({
          updateOne: {
            filter: { _id: rowId(orgId, partitionKey, contentKey) },
            update: {
              $max: { seq },
              $setOnInsert: { orgId, partitionKey, contentKey },
            },
            upsert: true,
          },
        })),
        { session, ordered: false },
      );
      return seq;
    });
  }

  reset(orgId: string, partitionKey: string): Promise<number> {
    return this.inUnit(async (session) => {
      const seq = await this.bump(orgId, partitionKey, session, true);
      await AgentMemoryIndexFeedModel.deleteMany(
        { orgId, partitionKey, contentKey: { $ne: '' } },
        { session },
      );
      return seq;
    });
  }

  async seq(orgId: string, partitionKey: string): Promise<number> {
    const row = await AgentMemoryIndexFeedModel.findById(
      rowId(orgId, partitionKey),
      { seq: 1 },
    ).lean();
    return row?.seq ?? 0;
  }

  since(
    orgId: string,
    partitionKey: string,
    after: number,
    limit: number,
  ): Promise<FeedPage | null> {
    return pageAsOf(
      after,
      limit,
      async () => {
        const head = await AgentMemoryIndexFeedModel.findById(
          rowId(orgId, partitionKey),
          { seq: 1, floor: 1 },
        ).lean();
        return { seq: head?.seq ?? 0, floor: head?.floor ?? 0 };
      },
      async (from, seq, max) => {
        const rows = await AgentMemoryIndexFeedModel.find(
          {
            orgId,
            partitionKey,
            seq: { $gt: from, $lte: seq },
            contentKey: { $ne: '' },
          },
          { contentKey: 1, _id: 0 },
        )
          .limit(max)
          .lean<Array<{ contentKey: string }>>();
        return rows.map((r) => r.contentKey);
      },
    );
  }

  async eraseOrg(orgId: string): Promise<number> {
    const { deletedCount } = await AgentMemoryIndexFeedModel.deleteMany({
      orgId,
    });
    return deletedCount;
  }
}
