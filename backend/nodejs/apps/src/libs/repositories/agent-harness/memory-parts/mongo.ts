import { randomUUID } from 'crypto';
import type { ClientSession } from 'mongoose';
import { idOperator } from '../../id-filter-guard/mongo';
import { MongoUnitOfWork, sessionOf } from '../../mongo';
import type { Tx } from '../../uow';
import { isReplicaSet } from '../../../utils/replica-set';
import {
  authorOfPartition,
  holderCurrent,
  partitionKeyOf,
  type PartRegistration,
  type PartRow,
} from '../../../../modules/agent-harness/domain/memory-parts';
import type {
  PartChangeMarks,
  PartRegistry,
  StoredHolder,
} from '../../../../modules/agent-harness/ports/part-registry';
import {
  AgentMemoryPartHolderModel,
  AgentMemoryPartModel,
  type MemoryPartDocument,
  type MemoryPartHolderDocument,
} from './schema/memory-parts.schema';

const DUPLICATE_KEY = 11000;
/** Tries of one standalone holder write that keeps meeting a concurrent insert of the same holder. */
const STANDALONE_PUT_ATTEMPTS = 3;

/** The holders a put changes, and the contents they leave. A stored holder at a later revision is never replaced. */
function planPut(
  orgId: string,
  items: readonly PartRegistration[],
  stored: readonly StoredHolder[],
): { changed: Map<string, PartRegistration>; left: Set<string> } {
  const byId = new Map(
    stored.map((h) => [holderId(orgId, h.sessionId, h.messageId), h]),
  );
  const changed = new Map<string, PartRegistration>();
  const left = new Set<string>();
  for (const item of items) {
    const _id = holderId(orgId, item.holder.sessionId, item.holder.messageId);
    const before = byId.get(_id);
    if (before !== undefined && holderCurrent(before, item)) continue;
    // A sync that read the message before a later edit never puts back the older words.
    if (before !== undefined && before.contentRev > item.holder.contentRev)
      continue;
    changed.set(_id, item);
    if (before !== undefined && before.contentKey !== item.part.contentKey)
      left.add(before.contentKey);
  }
  return { changed, left };
}

const partId = (orgId: string, contentKey: string): string =>
  `${orgId}:${contentKey}`;
const holderId = (
  orgId: string,
  sessionId: string,
  messageId: string,
): string => `${orgId}:${sessionId}:${messageId}`;

const storedOf = ({ part, holder }: PartRegistration): StoredHolder => ({
  ...holder,
  contentKey: part.contentKey,
});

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
 * carries it).
 *
 * On a replica set a put or a removal is one transaction that reads the holders it replaces inside it, and writes
 * every content row it relies on (`gen`): two writes that rely on one row conflict, and the transaction re-runs on
 * fresh reads. A standalone server has no transactions, so its writes are ordered instead: a holder is written before
 * its content is made sure of again, and an emptied content row is deleted before its holders are checked again (and
 * put back if one appeared). What a crash between two steps leaves, `repairOrphans` removes.
 *
 * With `marks`, every write marks what it changed for the memory index inside its own transaction. A standalone server
 * marks after the write (no transaction to share); the harness never writes parts there (it needs transactions).
 */
export class MongoPartRegistry implements PartRegistry {
  constructor(private readonly marks?: PartChangeMarks<Tx>) {}

  private inUnit<T>(
    fn: (s: ClientSession | undefined, tx: Tx) => Promise<T>,
  ): Promise<T> {
    return new MongoUnitOfWork(isReplicaSet()).run((tx) =>
      fn(sessionOf(tx), tx),
    );
  }

  private async mark(
    orgId: string,
    before: readonly StoredHolder[],
    after: readonly StoredHolder[],
    tx: Tx | undefined,
  ): Promise<void> {
    if (before.length + after.length > 0)
      await this.marks?.changed(orgId, before, after, tx);
  }

  /** The stored holders a plan replaces, and what it puts in their place. */
  private marked(
    orgId: string,
    stored: readonly StoredHolder[],
    changed: ReadonlyMap<string, PartRegistration>,
  ): [StoredHolder[], StoredHolder[]] {
    return [
      stored.filter((h) =>
        changed.has(holderId(orgId, h.sessionId, h.messageId)),
      ),
      [...changed.values()].map(storedOf),
    ];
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
    const first = known ?? (await this.holdersByIds(ids, undefined));
    const plan = planPut(orgId, items, first);
    if (!isReplicaSet()) {
      // Without transactions a current holder can name a content row a concurrent cleanup removed: only that content
      // is written again. Its holder is not (a newer registration may have replaced it since it was read); content no
      // holder names after all is removed by `repairOrphans`.
      // Current holders only: one left alone because a later revision is stored names no content of this put.
      const stored = new Map(
        first.map((h) => [holderId(orgId, h.sessionId, h.messageId), h]),
      );
      const unchanged = items.filter((item) => {
        const before = stored.get(
          holderId(orgId, item.holder.sessionId, item.holder.messageId),
        );
        return before !== undefined && holderCurrent(before, item);
      });
      const missing = await this.withoutContent(orgId, unchanged);
      // Its holder is written again too (by revision, as any put): a repair that found it without content deletes it
      // only while it holds the repair's claim, which this rewrite drops, and a holder it already deleted comes back.
      if (missing.length > 0) await this.putStandalone(orgId, missing);
      if (plan.changed.size > 0) {
        await this.putStandalone(orgId, [...plan.changed.values()]);
        await this.mark(
          orgId,
          ...this.marked(orgId, first, plan.changed),
          undefined,
        );
      }
      return;
    }
    if (plan.changed.size === 0) return;
    await this.inUnit(async (session, tx) => {
      // Read again inside: a sync of the same messages that commits first makes this write conflict, and the re-run
      // reads what it committed.
      const stored = await this.holdersByIds(ids, session);
      const { changed, left } = planPut(orgId, items, stored);
      if (changed.size === 0) return;
      await this.ensureContents(orgId, [...changed.values()], session);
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
      await this.mark(orgId, ...this.marked(orgId, stored, changed), tx);
    });
  }

  /** Without transactions: each holder replaced on its own, by revision, returning the content it displaced. */
  private async putStandalone(
    orgId: string,
    items: readonly PartRegistration[],
  ): Promise<void> {
    await this.ensureContents(orgId, items, undefined);
    const displaced = new Set<string>();
    for (const { part, holder } of items) {
      const _id = holderId(orgId, holder.sessionId, holder.messageId);
      for (let attempt = 1; ; attempt += 1) {
        try {
          const before = await AgentMemoryPartHolderModel.findOneAndReplace(
            { _id, contentRev: { $lte: holder.contentRev } },
            { _id, orgId, contentKey: part.contentKey, ...holder },
            { upsert: true, returnDocument: 'before' },
          ).lean<MemoryPartHolderDocument>();
          if (before && before.contentKey !== part.contentKey)
            displaced.add(before.contentKey);
          break;
        } catch (error) {
          if ((error as { code?: unknown }).code !== DUPLICATE_KEY) throw error;
          // The upsert met a stored row: refused only when that row is at a later revision; one at an earlier or the
          // same revision was inserted by a concurrent put between our match and insert, and is replaced on a retry.
          const stored = await AgentMemoryPartHolderModel.findById(_id, {
            contentRev: 1,
          }).lean<{ contentRev: number }>();
          if (stored && stored.contentRev > holder.contentRev) {
            displaced.add(part.contentKey);
            break;
          }
          if (attempt >= STANDALONE_PUT_ATTEMPTS) throw error;
        }
      }
    }
    // Again, after the holders: a removal that dropped one of these contents in between has deleted it before this.
    await this.ensureContents(orgId, items, undefined);
    await this.dropEmptied(orgId, displaced, undefined);
  }

  private async withoutContent(
    orgId: string,
    items: readonly PartRegistration[],
  ): Promise<PartRegistration[]> {
    if (items.length === 0) return [];
    const ids = items.map(({ part }) => partId(orgId, part.contentKey));
    const found = new Set(
      (
        await AgentMemoryPartModel.find({ _id: { $in: ids } }, { _id: 1 }).lean<
          Array<{ _id: string }>
        >()
      ).map((d) => d._id),
    );
    return items.filter(
      ({ part }) => !found.has(partId(orgId, part.contentKey)),
    );
  }

  private async holdersByIds(
    ids: readonly string[],
    session: ClientSession | undefined,
  ): Promise<StoredHolder[]> {
    return (
      await AgentMemoryPartHolderModel.find({ _id: { $in: [...ids] } })
        .session(session ?? null)
        .lean<MemoryPartHolderDocument[]>()
    ).map(holderOf);
  }

  /** One bulk write: each content registered once, and written on every put (`gen`). */
  private async ensureContents(
    orgId: string,
    items: readonly PartRegistration[],
    session: ClientSession | undefined,
  ): Promise<void> {
    const now = Date.now();
    await AgentMemoryPartModel.bulkWrite(
      items.map(({ part, holder }) => ({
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
            $inc: { gen: 1 },
          },
          upsert: true,
        },
      })),
      { ordered: true, session },
    );
  }

  removeHolders(
    orgId: string,
    sessionId: string,
    messageIds?: readonly string[],
  ): Promise<number> {
    return this.inUnit(async (session, tx) => {
      const filter = {
        orgId,
        sessionId,
        ...(messageIds !== undefined
          ? { messageId: { $in: [...messageIds] } }
          : {}),
      };
      const gone = await AgentMemoryPartHolderModel.find(filter)
        .session(session ?? null)
        .lean<MemoryPartHolderDocument[]>();
      if (gone.length === 0) return 0;
      if (!session) {
        // No transaction: a put can move a holder between the read and its delete, so each delete hands back the
        // content the holder named when it went, and that content is the one cleaned up.
        const deleted: StoredHolder[] = [];
        for (const { _id } of gone) {
          const doc = await AgentMemoryPartHolderModel.findOneAndDelete({
            _id,
          }).lean<MemoryPartHolderDocument>();
          if (doc) deleted.push(holderOf(doc));
        }
        await this.dropEmptied(
          orgId,
          new Set(deleted.map((h) => h.contentKey)),
          undefined,
        );
        await this.mark(orgId, deleted, [], undefined);
        return deleted.length;
      }
      const { deletedCount } = await AgentMemoryPartHolderModel.deleteMany(
        filter,
        { session },
      );
      await this.dropEmptied(
        orgId,
        new Set(gone.map((h) => h.contentKey)),
        session,
      );
      await this.mark(orgId, gone.map(holderOf), [], tx);
      return deletedCount;
    });
  }

  async repairOrphans(
    orgId: string,
  ): Promise<{ parts: number; holders: number }> {
    // Each lookup is an index read: holders by (orgId, contentKey) (`org_content`), contents by `_id`.
    const unheld = await AgentMemoryPartModel.aggregate<{ contentKey: string }>(
      [
        { $match: { orgId } },
        {
          $lookup: {
            from: AgentMemoryPartHolderModel.collection.name,
            localField: 'contentKey',
            foreignField: 'contentKey',
            pipeline: [
              { $match: { orgId } },
              { $limit: 1 },
              { $project: { _id: 1 } },
            ],
            as: 'held',
          },
        },
        { $match: { held: { $size: 0 } } },
        { $project: { _id: 0, contentKey: 1 } },
      ],
    );
    const parts = await this.inUnit((session) =>
      this.dropEmptied(
        orgId,
        new Set(unheld.map((p) => p.contentKey)),
        session,
      ),
    );
    // A holder whose content is gone (a crash between the standalone steps): removed, so the next sync puts it again.
    const lost = await AgentMemoryPartHolderModel.aggregate<{
      _id: string;
      contentKey: string;
    }>([
      { $match: { orgId } },
      { $addFields: { partId: { $concat: [orgId, ':', '$contentKey'] } } },
      {
        $lookup: {
          from: AgentMemoryPartModel.collection.name,
          localField: 'partId',
          foreignField: '_id',
          as: 'content',
        },
      },
      { $match: { content: { $size: 0 } } },
      { $project: { _id: 1, contentKey: 1 } },
    ]);
    if (lost.length === 0) return { parts, holders: 0 };
    // Claimed, then checked again, then deleted only while still claimed. A put that writes a holder's content back
    // then rewrites the holder, which drops the claim: so a put that lands after the check keeps its holder (or puts
    // back one already deleted), and one before it is seen by the check. A holder a sync replaced since the scan names
    // other content and is not claimed.
    const claim = randomUUID();
    const ids = lost.map((h) => h._id);
    await AgentMemoryPartHolderModel.updateMany(
      { $or: lost.map((h) => ({ _id: h._id, contentKey: h.contentKey })) },
      { $set: { repairClaim: claim } },
    );
    const stillMissing = new Set(
      await this.missingContentKeys(
        orgId,
        lost.map((h) => h.contentKey),
      ),
    );
    const doomed = lost.filter((h) => stillMissing.has(h.contentKey));
    const { deletedCount } =
      doomed.length === 0
        ? { deletedCount: 0 }
        : await AgentMemoryPartHolderModel.deleteMany({
            $or: doomed.map((h) => ({
              _id: h._id,
              contentKey: h.contentKey,
              repairClaim: claim,
            })),
          });
    await AgentMemoryPartHolderModel.updateMany(
      { _id: { $in: ids }, repairClaim: claim },
      { $unset: { repairClaim: 1 } },
    );
    return { parts, holders: deletedCount };
  }

  private async missingContentKeys(
    orgId: string,
    contentKeys: readonly string[],
  ): Promise<string[]> {
    const found = new Set(
      (
        await AgentMemoryPartModel.find(
          { _id: { $in: contentKeys.map((key) => partId(orgId, key)) } },
          { contentKey: 1 },
        ).lean<Array<{ contentKey: string }>>()
      ).map((d) => d.contentKey),
    );
    return contentKeys.filter((key) => !found.has(key));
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
    return this.inUnit(async (session, tx) => {
      // Only a suspension or a resumption changes what the index holds; a move or a link does not.
      const flipped = (
        await AgentMemoryPartHolderModel.find({
          orgId,
          sessionId,
          suspended: { $ne: state.suspended },
        })
          .session(session ?? null)
          .lean<MemoryPartHolderDocument[]>()
      ).map(holderOf);
      // MongoDB counts only the documents the update changed.
      const { modifiedCount } = await AgentMemoryPartHolderModel.updateMany(
        { orgId, sessionId },
        { $set: state },
        { session },
      );
      await this.mark(
        orgId,
        flipped,
        flipped.map((h) => ({ ...h, suspended: state.suspended })),
        tx,
      );
      return modifiedCount;
    });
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

  async contentKeysOf(
    orgId: string,
    partitionKey: string,
    after: string | null,
    limit: number,
  ): Promise<string[]> {
    const authorId = authorOfPartition(partitionKey);
    if (authorId === null) return [];
    // By author (the `org_author` index): a partition is its author's, so the key names the same rows.
    const rows = await AgentMemoryPartModel.find(
      {
        orgId,
        authorId,
        partitionKey,
        ...(after !== null ? { contentKey: { $gt: after } } : {}),
      },
      { contentKey: 1, _id: 0 },
    )
      .sort({ contentKey: 1 })
      .limit(Math.max(limit, 1))
      .lean<Array<{ contentKey: string }>>();
    return rows.map((row) => row.contentKey);
  }

  async partitionsAfter(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<string[]> {
    const keys = (
      await AgentMemoryPartModel.distinct('partitionKey', { orgId })
    )
      .map(String)
      .filter((key) => after === null || key > after)
      .sort();
    return keys.slice(0, Math.max(limit, 1));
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
    return this.inUnit(async (session, tx) => {
      const keys = (
        await AgentMemoryPartModel.find({ orgId, authorId }, { contentKey: 1 })
          .session(session ?? null)
          .lean<Array<{ contentKey: string }>>()
      ).map((p) => p.contentKey);
      let erased = 0;
      if (keys.length > 0) {
        await AgentMemoryPartHolderModel.deleteMany(
          { orgId, contentKey: { $in: keys } },
          { session },
        );
        erased = (
          await AgentMemoryPartModel.deleteMany(
            { orgId, contentKey: { $in: keys } },
            { session },
          )
        ).deletedCount;
      }
      // Even with nothing left to erase: a retry of an erasure whose reset failed must still reset.
      await this.marks?.erased(orgId, partitionKeyOf(authorId), tx);
      return erased;
    });
  }

  async eraseOrg(orgId: string): Promise<number> {
    await AgentMemoryPartHolderModel.deleteMany({ orgId });
    return (await AgentMemoryPartModel.deleteMany({ orgId })).deletedCount;
  }

  /** Deletes the contents of `contentKeys` that no holder names. How many. */
  private async dropEmptied(
    orgId: string,
    contentKeys: ReadonlySet<string>,
    session: ClientSession | undefined,
  ): Promise<number> {
    if (contentKeys.size === 0) return 0;
    const ids = [...contentKeys].map((key) => partId(orgId, key));
    // A write before the check: a removal and a put (or two removals) that rely on one content row conflict.
    if (session)
      await AgentMemoryPartModel.updateMany(
        { _id: { $in: ids } },
        { $inc: { gen: 1 } },
        { session },
      );
    const emptied = await this.unheld(orgId, contentKeys, session);
    if (emptied.length === 0) return 0;
    if (session) {
      const { deletedCount } = await AgentMemoryPartModel.deleteMany(
        { _id: { $in: emptied.map((key) => partId(orgId, key)) } },
        { session },
      );
      return deletedCount;
    }
    // Standalone: delete, then check again, and put back a content a holder has named since. A put writes its holder
    // before it makes sure of its content again, so one of the two always sees the other.
    const deleted: MemoryPartDocument[] = [];
    for (const key of emptied) {
      const doc = await AgentMemoryPartModel.findOneAndDelete({
        _id: partId(orgId, key),
      }).lean<MemoryPartDocument>();
      if (doc) deleted.push(doc);
    }
    const back = new Set(
      await this.held(
        orgId,
        deleted.map((d) => d.contentKey),
      ),
    );
    for (const doc of deleted.filter((d) => back.has(d.contentKey))) {
      await AgentMemoryPartModel.collection
        .insertOne(doc as never)
        .catch((error: unknown) => {
          if ((error as { code?: unknown }).code !== DUPLICATE_KEY) throw error;
        });
    }
    return deleted.length - back.size;
  }

  private async held(
    orgId: string,
    contentKeys: readonly string[],
    session?: ClientSession,
  ): Promise<string[]> {
    if (contentKeys.length === 0) return [];
    return (
      await AgentMemoryPartHolderModel.distinct('contentKey', {
        orgId,
        contentKey: { $in: [...contentKeys] },
      }).session(session ?? null)
    ).map(String);
  }

  private async unheld(
    orgId: string,
    contentKeys: ReadonlySet<string>,
    session: ClientSession | undefined,
  ): Promise<string[]> {
    const held = new Set(await this.held(orgId, [...contentKeys], session));
    return [...contentKeys].filter((key) => !held.has(key));
  }
}
