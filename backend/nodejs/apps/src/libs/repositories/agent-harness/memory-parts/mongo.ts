import type { ClientSession } from 'mongoose';
import { idOperator } from '../../id-filter-guard/mongo';
import { MongoUnitOfWork, sessionOf } from '../../mongo';
import { isReplicaSet } from '../../../utils/replica-set';
import {
  holderCurrent,
  type PartRegistration,
  type PartRow,
} from '../../../../modules/agent-harness/domain/memory-parts';
import type {
  PartRegistry,
  StoredHolder,
} from '../../../../modules/agent-harness/ports/part-registry';
import {
  AgentMemoryPartHolderModel,
  AgentMemoryPartModel,
  type MemoryPartDocument,
  type MemoryPartHolderDocument,
} from './schema/memory-parts.schema';

const partId = (orgId: string, contentKey: string): string =>
  `${orgId}:${contentKey}`;
const holderId = (
  orgId: string,
  sessionId: string,
  messageId: string,
): string => `${orgId}:${sessionId}:${messageId}`;

const holderOf = (doc: MemoryPartHolderDocument): StoredHolder => ({
  sessionId: doc.sessionId,
  messageId: doc.messageId,
  contentKey: doc.contentKey,
  partVersionId: doc.partVersionId,
  partKind: doc.partKind,
  contentRev: doc.contentRev,
  contentHash: doc.contentHash,
  authorId: doc.authorId,
  suspended: doc.suspended,
  projectId: doc.projectId ?? null,
  agentKey: doc.agentKey ?? null,
});

/**
 * `PartRegistry` over `agentMemoryParts` (one row per content) and `agentMemoryPartHolders` (one row per message that
 * carries it). A put and the removal of an emptied content row run in one transaction on a replica set; a standalone
 * server applies them one after the other, and the part reconciler repairs what a crash between them leaves.
 */
export class MongoPartRegistry implements PartRegistry {
  private inUnit<T>(
    fn: (s: ClientSession | undefined) => Promise<T>,
  ): Promise<T> {
    return new MongoUnitOfWork(isReplicaSet()).run((tx) => fn(sessionOf(tx)));
  }

  async putHolders(
    orgId: string,
    items: readonly PartRegistration[],
    known?: readonly StoredHolder[],
  ): Promise<void> {
    if (items.length === 0) return;
    const ids = items.map(({ holder }) =>
      holderId(orgId, holder.sessionId, holder.messageId),
    );
    // Read first, outside any transaction (unless the caller just read them): a change that alters nothing (most
    // redeliveries, most passes) opens none.
    const stored = new Map(
      (known !== undefined
        ? known
        : (
            await AgentMemoryPartHolderModel.find({ _id: { $in: ids } }).lean<
              MemoryPartHolderDocument[]
            >()
          ).map(holderOf)
      ).map((h) => [holderId(orgId, h.sessionId, h.messageId), h]),
    );
    const changed = new Map<string, PartRegistration>();
    const left = new Set<string>();
    for (const item of items) {
      const _id = holderId(orgId, item.holder.sessionId, item.holder.messageId);
      const before = stored.get(_id);
      if (before !== undefined && holderCurrent(before, item)) continue;
      changed.set(_id, item);
      if (before !== undefined && before.contentKey !== item.part.contentKey)
        left.add(before.contentKey);
    }
    if (changed.size === 0) return;
    const now = Date.now();
    // Two bulk writes, whatever the count: the contents (registered once, touched by every put) and the holders.
    await this.inUnit(async (session) => {
      await AgentMemoryPartModel.bulkWrite(
        [...changed.values()].map(({ part, holder }) => ({
          updateOne: {
            filter: { _id: partId(orgId, part.contentKey) },
            update: {
              $setOnInsert: {
                orgId,
                contentKey: part.contentKey,
                partVersionId: holder.partVersionId,
                authorId: part.authorId,
                partitionKey: part.partitionKey,
                speaker: part.speaker,
                saidAt: part.saidAt,
                zone: part.zone,
                origins: part.origins,
                registeredAt: now,
              },
              $max: { touchedAt: now },
            },
            upsert: true,
          },
        })),
        { ordered: true, session },
      );
      await AgentMemoryPartHolderModel.bulkWrite(
        [...changed].map(([_id, { part, holder }]) => ({
          replaceOne: {
            filter: { _id },
            replacement: { _id, orgId, contentKey: part.contentKey, ...holder },
            upsert: true,
          },
        })),
        { ordered: true, session },
      );
      await this.dropEmptied(orgId, left, session);
    });
  }

  removeHolders(
    orgId: string,
    sessionId: string,
    messageIds?: readonly string[],
  ): Promise<number> {
    return this.inUnit(async (session) => {
      const filter = {
        orgId,
        sessionId,
        ...(messageIds !== undefined
          ? { messageId: { $in: [...messageIds] } }
          : {}),
      };
      const gone = await AgentMemoryPartHolderModel.find(filter, {
        contentKey: 1,
      })
        .session(session ?? null)
        .lean<Array<{ contentKey: string }>>();
      if (gone.length === 0) return 0;
      const { deletedCount } = await AgentMemoryPartHolderModel.deleteMany(
        filter,
        { session },
      );
      await this.dropEmptied(
        orgId,
        new Set(gone.map((h) => h.contentKey)),
        session,
      );
      return deletedCount;
    });
  }

  async setSessionState(
    orgId: string,
    sessionId: string,
    state: {
      suspended: boolean;
      projectId: string | null;
      agentKey: string | null;
    },
  ): Promise<number> {
    // MongoDB counts only the documents the update changed.
    const { modifiedCount } = await AgentMemoryPartHolderModel.updateMany(
      { orgId, sessionId },
      { $set: state },
    );
    return modifiedCount;
  }

  async holdersOfSession(
    orgId: string,
    sessionId: string,
  ): Promise<StoredHolder[]> {
    const docs = await AgentMemoryPartHolderModel.find({ orgId, sessionId })
      .sort({ messageId: 1 })
      .lean<MemoryPartHolderDocument[]>();
    return docs.map(holderOf);
  }

  async holdersOfSessions(
    orgId: string,
    sessionIds: readonly string[],
  ): Promise<StoredHolder[]> {
    if (sessionIds.length === 0) return [];
    const docs = await AgentMemoryPartHolderModel.find({
      orgId,
      sessionId: { $in: [...new Set(sessionIds)] },
    })
      .sort({ sessionId: 1, messageId: 1 })
      .lean<MemoryPartHolderDocument[]>();
    return docs.map(holderOf);
  }

  async byContentKeys(
    orgId: string,
    contentKeys: readonly string[],
  ): Promise<PartRow[]> {
    const keys = [...new Set(contentKeys)].sort();
    if (keys.length === 0) return [];
    const [parts, holders] = await Promise.all([
      AgentMemoryPartModel.find({
        _id: { $in: keys.map((key) => partId(orgId, key)) },
      }).lean<MemoryPartDocument[]>(),
      AgentMemoryPartHolderModel.find({ orgId, contentKey: { $in: keys } })
        .sort({ sessionId: 1, messageId: 1 })
        .lean<MemoryPartHolderDocument[]>(),
    ]);
    return parts
      .sort((a, b) => a.contentKey.localeCompare(b.contentKey))
      .map((p) => {
        const held = holders
          .filter((h) => h.contentKey === p.contentKey)
          .map((h) => {
            const { contentKey: _c, ...rest } = holderOf(h);
            return rest;
          });
        return {
          orgId,
          contentKey: p.contentKey,
          partVersionId: p.partVersionId,
          authorId: p.authorId,
          partitionKey: p.partitionKey,
          speaker: p.speaker,
          saidAt: p.saidAt,
          zone: p.zone ?? null,
          origins: p.origins.map(({ start, end, origin }) => ({
            start,
            end,
            origin,
          })),
          registeredAt: p.registeredAt,
          holders: held,
          suspended: held.length > 0 && held.every((h) => h.suspended),
        };
      });
  }

  async sessionsAfter(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<string[]> {
    const rows = await AgentMemoryPartHolderModel.aggregate<{ _id: string }>([
      {
        $match: {
          orgId,
          ...(after !== null ? { sessionId: idOperator({ $gt: after }) } : {}),
        },
      },
      { $group: { _id: '$sessionId' } },
      { $sort: { _id: 1 } },
      { $limit: limit },
    ]);
    return rows.map((row) => row._id);
  }

  async ping(): Promise<void> {
    await AgentMemoryPartModel.findOne({}, { _id: 1 }).lean().maxTimeMS(2000);
  }

  async orgs(): Promise<string[]> {
    const [parts, holders] = await Promise.all([
      AgentMemoryPartModel.distinct('orgId'),
      AgentMemoryPartHolderModel.distinct('orgId'),
    ]);
    return [...new Set([...parts, ...holders].map(String))].sort();
  }

  async counts(orgId: string): Promise<{ parts: number; holders: number }> {
    const [parts, holders] = await Promise.all([
      AgentMemoryPartModel.countDocuments({ orgId }),
      AgentMemoryPartHolderModel.countDocuments({ orgId }),
    ]);
    return { parts, holders };
  }

  eraseAuthor(orgId: string, authorId: string): Promise<number> {
    return this.inUnit(async (session) => {
      const keys = (
        await AgentMemoryPartModel.find({ orgId, authorId }, { contentKey: 1 })
          .session(session ?? null)
          .lean<Array<{ contentKey: string }>>()
      ).map((p) => p.contentKey);
      if (keys.length === 0) return 0;
      await AgentMemoryPartHolderModel.deleteMany(
        { orgId, contentKey: { $in: keys } },
        { session },
      );
      return (
        await AgentMemoryPartModel.deleteMany(
          { orgId, contentKey: { $in: keys } },
          { session },
        )
      ).deletedCount;
    });
  }

  async eraseOrg(orgId: string): Promise<number> {
    await AgentMemoryPartHolderModel.deleteMany({ orgId });
    return (await AgentMemoryPartModel.deleteMany({ orgId })).deletedCount;
  }

  private async dropEmptied(
    orgId: string,
    contentKeys: ReadonlySet<string>,
    session: ClientSession | undefined,
  ): Promise<void> {
    if (contentKeys.size === 0) return;
    const held = new Set(
      (
        await AgentMemoryPartHolderModel.distinct('contentKey', {
          orgId,
          contentKey: { $in: [...contentKeys] },
        }).session(session ?? null)
      ).map(String),
    );
    const emptied = [...contentKeys].filter((key) => !held.has(key));
    if (emptied.length === 0) return;
    await AgentMemoryPartModel.deleteMany(
      { _id: { $in: emptied.map((key) => partId(orgId, key)) } },
      { session },
    );
  }
}
