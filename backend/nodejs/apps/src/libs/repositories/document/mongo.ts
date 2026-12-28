import mongoose from 'mongoose';
import { DocumentModel } from '../../../modules/storage/schema/document.schema';
import type {
  FingerprintState,
  StorageVendor,
} from '../../../modules/storage/types/storage.service.types';
import { ConflictError } from '../errors';
import { ambientOrgAs, ambientOrgId, mapMongoError } from '../mongo';
import { toPlain } from '../plain';
import {
  DocumentBusy,
  ENVELOPE_PREFIXES,
  ServerClockUnavailable,
  type ArtifactFence,
  type ConnectorDocumentRow,
  type ConnectorScope,
  type DocumentPatch,
  type DocumentRepository,
  type DocumentRow,
  type DocumentTreeRow,
  type IdempotencyClaim,
  type NewDocument,
  type UnderPrefixRow,
  type UpdateOptions,
} from './types';

const row = (doc: unknown): DocumentRow =>
  toPlain<DocumentRow>(doc, { json: true });

// Ids are passed as strings: Mongoose casts them to the stored type.

const MONGO_DUPLICATE_KEY = 11000;

/** The bounds of a write-state call: a token call that hangs would hold up a write or a response. */
const TOKEN_MAX_TIME_MS = 1000;
/** Writers in flight on one document (a 65th gets `DocumentBusy`). */
const MAX_WRITERS = 64;
/** How long the offset between the pod's clock and the server's clock is trusted. */
const CLOCK_OFFSET_TTL_MS = 5000;
/** An offset from a longer round trip than this is used once, not kept. */
const CLOCK_OFFSET_MAX_ROUND_TRIP_MS = 100;

/** Sends a write-state query bounded by `TOKEN_MAX_TIME_MS`; a timeout is a 504, as on PostgreSQL, so the caller retries. */
async function tokenCall<T>(q: {
  maxTimeMS(ms: number): PromiseLike<T>;
}): Promise<T> {
  try {
    return await q.maxTimeMS(TOKEN_MAX_TIME_MS);
  } catch (error) {
    throw mapMongoError(error);
  }
}

/** Per repository: the offset between the pod's clock and the server's, and when it was measured (a field would make the class differ structurally from the PostgreSQL one). */
const clockOffsets = new WeakMap<object, { offsetMs: number; at: number }>();

/** A row without the hidden write state (`select('+writeSeq')` returns it on the document, never on the row). */
function rowWithoutState(doc: unknown): DocumentRow {
  const plain = row(doc) as DocumentRow & Record<string, unknown>;
  delete plain.writeSeq;
  delete plain.writers;
  return plain;
}

const seqOf = (doc: unknown): number =>
  (doc as { writeSeq?: number } | null)?.writeSeq ?? 0;

// A virtual record's envelope documents wherever they are filed, plus anything
// at the flat path older records used, and (with `withRevisions`) every content
// revision stored for it. orgId sits in each branch so each one can use its own
// index.
function virtualRecordFilter(
  orgId: string,
  virtualRecordId: string,
  flatPath: string,
  withRevisions: boolean,
): Record<string, unknown> {
  return {
    $or: [
      { orgId: orgId, documentPath: flatPath },
      {
        orgId: orgId,
        documentName: {
          $in: ENVELOPE_PREFIXES.map((p) => `${p}${virtualRecordId}`),
        },
      },
      ...(withRevisions
        ? [{ orgId: orgId, 'artifactSet.virtualRecordId': virtualRecordId }]
        : []),
    ],
  };
}

function connectorFilters(scope: ConnectorScope): {
  connectorTag: Record<string, unknown>;
  underPrefixes: Record<string, unknown>[];
} {
  const connectorTag = {
    customMetadata: {
      $elemMatch: { key: 'connectorId', value: scope.connectorId },
    },
  };
  const underPrefixes: Record<string, unknown>[] = scope.prefixes.flatMap(
    (prefix) => [
      { documentPath: prefix },
      // '/' is followed by '0' in ASCII: every path under "prefix/", and no sibling.
      { documentPath: { $gte: `${prefix}/`, $lt: `${prefix}0` } },
    ],
  );
  return { connectorTag, underPrefixes };
}

/**
 * Moves the revision's write stamp and returns it, or null when there is no such revision.
 * A claimed revision is refused; a claim past the stale bound is from a delete that died and is
 * dropped here: nothing else would clear it once a record is back on the revision.
 */
async function touchArtifactSet(
  filter: Record<string, unknown>,
  { now, staleMs }: ArtifactFence,
): Promise<DocumentRow | null> {
  const writable = {
    ...filter,
    $or: [
      { 'artifactSet.retiringAt': { $exists: false } },
      { 'artifactSet.retiringAt': { $lt: now - staleMs } },
    ],
  };
  const touch = async (): Promise<DocumentRow | null> => {
    // The stamp always moves strictly forward, so a purge that listed it earlier can tell a touch happened: to `now`
    // when that is later than the stored stamp, otherwise one millisecond past it (a touch read at an earlier `now`
    // that lands late must not leave the stamp a purge listed unchanged).
    const later: Record<string, unknown> = {
      ...writable,
      updatedAt: { $lt: now },
    };
    const forward = await DocumentModel.findOneAndUpdate(
      later as never,
      { $set: { updatedAt: now }, $unset: { 'artifactSet.retiringAt': 1 } },
      { returnDocument: 'after', timestamps: false },
    );
    if (forward) return row(forward);
    const bumped = await DocumentModel.findOneAndUpdate(
      writable as never,
      { $inc: { updatedAt: 1 }, $unset: { 'artifactSet.retiringAt': 1 } },
      { returnDocument: 'after', timestamps: false },
    );
    return bumped ? row(bumped) : null;
  };
  const touched = await touch();
  if (touched) return touched;
  if (await DocumentModel.findOne(filter as never)) {
    // The revision may have been created by a concurrent presign between the two reads above: touch it once more. Only a
    // revision that is still refused (claimed by a delete that has not gone stale) is a conflict.
    const again = await touch();
    if (again) return again;
    throw new ConflictError(
      'This revision is being deleted; write it again once the delete has finished',
    );
  }
  return null;
}

export class MongoDocumentRepository implements DocumentRepository {
  /**
   * The server's clock: `localTime` of `hello` (`isMaster` where `hello` is unknown). The offset to the pod's own clock, taken
   * at the middle of the round trip, is kept for 5 s when the round trip was short. A reply without a
   * finite time throws `ServerClockUnavailable`: the callers fail closed.
   */
  async serverClockMs({
    fresh = false,
  }: { fresh?: boolean } = {}): Promise<number> {
    const asked = performance.now();
    const cached = clockOffsets.get(this);
    if (!fresh && cached && asked - cached.at <= CLOCK_OFFSET_TTL_MS)
      return Math.round(asked + cached.offsetMs);
    try {
      const admin = DocumentModel.db.db?.admin();
      if (!admin) throw new Error('no database connection');
      let reply: { localTime?: unknown };
      try {
        reply = await admin.command({ hello: 1 });
      } catch {
        reply = await admin.command({ isMaster: 1 });
      }
      const t =
        reply.localTime instanceof Date
          ? reply.localTime.getTime()
          : Number(reply.localTime);
      if (!Number.isFinite(t) || reply.localTime === undefined)
        throw new Error('the server reported no local time');
      const tookMs = performance.now() - asked;
      if (tookMs <= CLOCK_OFFSET_MAX_ROUND_TRIP_MS)
        clockOffsets.set(this, {
          offsetMs: t - (asked + tookMs / 2),
          at: asked,
        });
      else clockOffsets.delete(this);
      return t;
    } catch {
      clockOffsets.delete(this);
      throw new ServerClockUnavailable();
    }
  }

  async beginWrite(
    orgId: string,
    id: string,
    token: string,
    windowMs: number,
  ): Promise<{ writeSeq: number } | null> {
    const now = await this.serverClockMs();
    // Only expired tokens go; a live token of another writer stays. The primary's own acknowledgement is enough: a clean-up lost
    // in a failover is repeated by the next begin, and the token write below still waits for the connection's write concern.
    await tokenCall(
      DocumentModel.updateOne(
        { _id: id, orgId },
        { $pull: { writers: { until: { $lt: now } } } },
        { timestamps: false, writeConcern: { w: 1 } },
      ),
    );
    const begun = await tokenCall(
      DocumentModel.findOneAndUpdate(
        {
          _id: id,
          orgId,
          [`writers.${String(MAX_WRITERS - 1)}`]: { $exists: false },
        },
        {
          $inc: { writeSeq: 1 },
          $push: { writers: { t: token, until: now + windowMs } },
        },
        { returnDocument: 'after', timestamps: false },
      ).select('+writeSeq'),
    );
    if (begun) return { writeSeq: seqOf(begun) };
    if (await DocumentModel.exists({ _id: id, orgId }))
      throw new DocumentBusy();
    return null;
  }

  async renewWrite(
    orgId: string,
    id: string,
    token: string,
    windowMs: number,
  ): Promise<void> {
    const now = await this.serverClockMs();
    // `$max`: a delayed older renew cannot shorten a token. The filter needs the token: an ended one is not brought back.
    await tokenCall(
      DocumentModel.updateOne(
        { _id: id, orgId, 'writers.t': token },
        { $max: { 'writers.$.until': now + windowMs } },
        { timestamps: false },
      ),
    );
  }

  async endWrite(orgId: string, id: string, token: string): Promise<void> {
    await tokenCall(
      DocumentModel.updateOne(
        { _id: id, orgId },
        { $pull: { writers: { t: token } }, $inc: { writeSeq: 1 } },
        { timestamps: false },
      ),
    );
  }

  async bumpSeq(
    orgId: string,
    id: string,
  ): Promise<{ writeSeq: number } | null> {
    const bumped = await tokenCall(
      DocumentModel.findOneAndUpdate(
        { _id: id, orgId },
        { $inc: { writeSeq: 1 } },
        { returnDocument: 'after', timestamps: false },
      ).select('+writeSeq'),
    );
    return bumped ? { writeSeq: seqOf(bumped) } : null;
  }

  async adoptDirectUpload(
    orgId: string,
    id: string,
    size: number,
  ): Promise<boolean> {
    const adopted = await DocumentModel.findOneAndUpdate(
      { _id: id, orgId, awaitingDirectUpload: true },
      {
        $unset: { awaitingDirectUpload: '' },
        $set: { sizeInBytes: size },
        $inc: { writeSeq: 1 },
      },
      { timestamps: false },
    );
    return Boolean(adopted);
  }

  async correctSize(
    orgId: string,
    id: string,
    from: number | null | undefined,
    to: number,
  ): Promise<void> {
    await DocumentModel.updateOne(
      { _id: id, orgId, sizeInBytes: from ?? null },
      { $set: { sizeInBytes: to } },
      { timestamps: false },
    );
  }

  async markAwaitingDirectUpload(
    orgId: string,
    id: string,
    patch: DocumentPatch,
  ): Promise<{ row: DocumentRow; writeSeq: number } | null> {
    const marked = await DocumentModel.findOneAndUpdate(
      { _id: id, orgId },
      { $set: patch, $inc: { writeSeq: 1 } },
      { returnDocument: 'after' },
    ).select('+writeSeq');
    return marked
      ? { row: rowWithoutState(marked), writeSeq: seqOf(marked) }
      : null;
  }

  async getWithFingerprintState(
    orgId: string,
    id: string,
  ): Promise<
    ({ row: DocumentRow; serverNow: number } & FingerprintState) | null
  > {
    const serverNow = await this.serverClockMs();
    const doc = await DocumentModel.findOne({ _id: id, orgId }).select(
      '+writeSeq +writers',
    );
    if (!doc) return null;
    const state = doc as unknown as Partial<FingerprintState>;
    return {
      row: rowWithoutState(doc),
      serverNow,
      writeSeq: state.writeSeq ?? 0,
      writers: (state.writers ?? []).map((w) => ({ t: w.t, until: w.until })),
    };
  }

  async peekWriteState(
    orgId: string,
    id: string,
  ): Promise<FingerprintState | null> {
    const doc = await DocumentModel.findOne({ _id: id, orgId })
      .select('writeSeq writers')
      .lean();
    if (!doc) return null;
    const state = doc as unknown as Partial<FingerprintState>;
    return {
      writeSeq: state.writeSeq ?? 0,
      writers: (state.writers ?? []).map((w) => ({ t: w.t, until: w.until })),
    };
  }

  async get(orgId: string, id: string): Promise<DocumentRow | null> {
    const doc = await DocumentModel.findOne({ _id: id, orgId: orgId });
    return doc ? row(doc) : null;
  }

  async getLive(
    orgId: string,
    id: string,
    lean = false,
  ): Promise<DocumentRow | null> {
    const query = DocumentModel.findOne({
      _id: id,
      orgId: orgId,
      isDeleted: false,
    });
    const found = lean ? await query.lean().exec() : await query;
    return found ? toPlain<DocumentRow>(found, { json: true }) : null;
  }

  async create(input: NewDocument): Promise<DocumentRow> {
    try {
      return row(await DocumentModel.create(input as never));
    } catch (error) {
      throw mapMongoError(error);
    }
  }

  async createIdempotent(
    input: NewDocument,
    idempotency: IdempotencyClaim,
    firstAttemptFields: NewDocument,
  ): Promise<{ document: DocumentRow; replayed: boolean }> {
    const scope = {
      orgId: input.orgId,
      initiatorUserId: input.initiatorUserId ?? null,
      // $type repeats the index's partial filter: without it the planner cannot
      // tell the query stays inside that index, and scans the org instead.
      idempotencyKey: { $eq: idempotency.key, $type: 'string' },
    };
    const existing = await DocumentModel.findOne(scope as never);
    if (existing) {
      return { document: row(existing), replayed: true };
    }
    try {
      const keyed: NewDocument = {
        ...input,
        ...firstAttemptFields,
        idempotencyKey: idempotency.key,
        idempotencyFingerprint: idempotency.fingerprint,
      };
      const created = await DocumentModel.create(keyed as never);
      return { document: row(created), replayed: false };
    } catch (error) {
      if ((error as { code?: number }).code !== 11000) {
        throw mapMongoError(error);
      }
      const winner = await DocumentModel.findOne(scope as never);
      if (!winner) {
        throw mapMongoError(error);
      }
      return { document: row(winner), replayed: true };
    }
  }

  async update(
    orgId: string,
    id: string,
    patch: DocumentPatch,
    opts: UpdateOptions = {},
  ): Promise<DocumentRow | null> {
    // Load, assign, save: Mongoose writes only what changed, and a version
    // push stays a push, as when the caller held the loaded document.
    const doc = (await DocumentModel.findOne({
      _id: id,
      orgId: orgId,
    })) as unknown as
      | (Record<string, unknown> & {
          save: () => Promise<unknown>;
          versionHistory?: unknown[];
        })
      | null;
    if (!doc) {
      return null;
    }
    for (const [key, value] of Object.entries(patch)) {
      doc[key] = value;
    }
    if (opts.pushVersions?.length) {
      doc.versionHistory = doc.versionHistory ?? [];
      for (const version of opts.pushVersions) {
        doc.versionHistory.push(version);
      }
    }
    if (opts.holdLease !== undefined) {
      // Applies only while this attempt still holds its lease; clears it in the same write.
      doc.$where = { uploadLeaseToken: opts.holdLease };
      doc.uploadLeaseToken = undefined;
      doc.uploadLeaseExpiresAt = undefined;
      // Without a lease on the loaded row there is no change to write, and the guard would never run.
      // eslint-disable-next-line @typescript-eslint/no-unnecessary-condition -- plain objects stand in for documents in unit tests
      (doc as unknown as mongoose.Document).markModified?.('uploadLeaseToken');
    }
    try {
      await doc.save();
    } catch (error) {
      if (error instanceof mongoose.Error.DocumentNotFoundError) {
        return null;
      }
      throw mapMongoError(error);
    }
    return row(doc);
  }

  async remove(id: string, orgId?: string): Promise<void> {
    await DocumentModel.deleteOne({ _id: id, orgId: ambientOrgAs(orgId) });
  }

  async removeUnstored(
    id: string,
    vendor: StorageVendor,
    holdLease?: string,
  ): Promise<boolean> {
    const removed = await DocumentModel.deleteOne({
      _id: id,
      orgId: ambientOrgId(),
      [vendor]: { $exists: false },
      ...(holdLease === undefined ? {} : { uploadLeaseToken: holdLease }),
    });
    return removed.deletedCount === 1;
  }

  async removeAwaitingDirectUpload(
    orgId: string,
    id: string,
  ): Promise<boolean> {
    const removed = await DocumentModel.findOneAndDelete({
      _id: id,
      orgId: orgId,
      awaitingDirectUpload: true,
    });
    return Boolean(removed);
  }

  async clearAwaitingDirectUpload(orgId: string, id: string): Promise<void> {
    await DocumentModel.updateOne(
      { _id: id, orgId: orgId },
      { $unset: { awaitingDirectUpload: '' } },
    );
  }

  async claimUpload(
    id: string,
    vendor: StorageVendor,
    leaseToken: string,
    leaseMs: number,
  ): Promise<DocumentRow | null> {
    const now = Date.now();
    const claimed = await DocumentModel.findOneAndUpdate(
      {
        _id: id,
        orgId: ambientOrgId(),
        [vendor]: { $exists: false },
        $or: [
          { uploadLeaseExpiresAt: { $exists: false } },
          { uploadLeaseExpiresAt: { $lte: now } },
        ],
      },
      {
        $set: {
          uploadLeaseToken: leaseToken,
          uploadLeaseExpiresAt: now + leaseMs,
        },
      },
      { returnDocument: 'after' },
    );
    return claimed ? row(claimed) : null;
  }

  async releaseUpload(id: string, leaseToken: string): Promise<void> {
    await DocumentModel.updateOne(
      { _id: id, orgId: ambientOrgId(), uploadLeaseToken: leaseToken },
      { $unset: { uploadLeaseToken: '', uploadLeaseExpiresAt: '' } },
    );
  }

  async ensureIndexes(): Promise<void> {
    // Indexes build in the background after connect, and the replay is only
    // sound once the unique index exists. Mongoose caches this promise.
    await DocumentModel.init();
  }

  async listByVirtualRecord(
    orgId: string,
    virtualRecordId: string,
    flatPath: string,
  ): Promise<DocumentRow[]> {
    const docs = await DocumentModel.find(
      virtualRecordFilter(orgId, virtualRecordId, flatPath, true),
    );
    return docs.map(row);
  }

  async listForRelocate(
    orgId: string,
    virtualRecordId: string,
    flatPath: string,
  ): Promise<DocumentTreeRow[]> {
    const docs = await DocumentModel.find({
      ...virtualRecordFilter(orgId, virtualRecordId, flatPath, false),
      'artifactSet.virtualRecordId': { $exists: false },
    })
      .select(
        '_id documentPath documentName extension isVersionedFile versionHistory customMetadata',
      )
      .lean<DocumentTreeRow[]>();
    return docs.map((d) => toPlain<DocumentTreeRow>(d));
  }

  async listEnvelopes(
    orgId: string,
    virtualRecordId: string,
    opts?: { olderThanSeconds?: number },
  ): Promise<
    {
      _id: string;
      documentName?: string;
      documentPath?: string;
      createdAt?: number;
      retiredAt?: number | null;
    }[]
  > {
    // createdAt is a Number of ms, not a Date: in BSON order every Number sorts before every
    // Date, so a plain $$NOW comparison would match every document.
    const olderThanSeconds = opts?.olderThanSeconds;
    const ageFilter =
      olderThanSeconds !== undefined &&
      Number.isFinite(olderThanSeconds) &&
      olderThanSeconds >= 0
        ? {
            $expr: {
              $and: [
                { $isNumber: '$createdAt' },
                {
                  $lt: [
                    '$createdAt',
                    {
                      $subtract: [
                        { $toLong: '$$NOW' },
                        olderThanSeconds * 1000,
                      ],
                    },
                  ],
                },
              ],
            },
          }
        : {};
    const docs = await DocumentModel.find({
      orgId: orgId,
      documentName: {
        $in: ENVELOPE_PREFIXES.map((p) => `${p}${virtualRecordId}`),
      },
      isDeleted: { $ne: true },
      ...ageFilter,
    })
      .select('_id documentName documentPath createdAt retiredAt')
      .sort({ createdAt: -1, _id: -1 })
      .lean<
        {
          _id: unknown;
          documentName?: string;
          documentPath?: string;
          createdAt?: number;
          retiredAt?: number | null;
        }[]
      >();
    return docs.map((d) => toPlain(d));
  }

  async retire(
    orgId: string,
    id: string,
    now: number,
  ): Promise<{ retiredAt: number | null } | null> {
    const marked = await DocumentModel.findOneAndUpdate(
      { _id: id, orgId: orgId, isDeleted: false, retiredAt: null },
      { $set: { retiredAt: now } },
      { returnDocument: 'after', timestamps: false },
    ).lean();
    if (marked) return { retiredAt: marked.retiredAt ?? null };
    const existing = await DocumentModel.findOne({
      _id: id,
      orgId: orgId,
      isDeleted: false,
    }).lean();
    return existing ? { retiredAt: existing.retiredAt ?? null } : null;
  }

  async pageFlatEnvelopes(
    orgId: string,
    flatPrefix: string,
    after: string | undefined,
    limit: number,
  ): Promise<{ _id: string; documentName?: string; documentPath?: string }[]> {
    // documentPath == "<prefix><vrid>" where vrid is the name after "record_"/"metadata_".
    const flatPathOf = (nameOffset: number): Record<string, unknown> => ({
      $eq: [
        '$documentPath',
        {
          $concat: [
            flatPrefix,
            { $substrCP: ['$documentName', nameOffset, 200] },
          ],
        },
      ],
    });
    const docs = await DocumentModel.find({
      orgId: orgId,
      ...(after ? { _id: { $gt: after } } : {}),
      isDeleted: { $ne: true },
      $or: ENVELOPE_PREFIXES.map((p) => ({
        documentName: new RegExp(`^${p}`),
        $expr: flatPathOf(p.length),
      })),
    })
      .select('_id documentName documentPath')
      .sort({ _id: 1 })
      .limit(limit)
      .lean<{ _id: unknown; documentName?: string; documentPath?: string }[]>();
    return docs.map((d) =>
      toPlain<{ _id: string; documentName?: string; documentPath?: string }>(d),
    );
  }

  async listByFolders(
    orgId: string,
    folderPaths: string[],
  ): Promise<DocumentRow[]> {
    const docs = await DocumentModel.find({
      orgId: orgId,
      documentPath: { $in: folderPaths },
    });
    return docs.map(row);
  }

  async findExistingIds(orgId: string, ids: string[]): Promise<string[]> {
    const rows = await DocumentModel.find({
      _id: { $in: ids },
      orgId: orgId,
      isDeleted: false,
    })
      .select('_id')
      .lean<{ _id: unknown }[]>()
      .exec();
    return rows.map((r) => String(r._id));
  }

  async subtree(orgId: string, path: string): Promise<DocumentTreeRow[]> {
    // '/' (0x2F) is immediately followed by '0' (0x30) in ASCII: this range
    // covers every documentPath that starts with "path/" without also matching
    // an unrelated sibling like "path2/...".
    const docs = await DocumentModel.find({
      orgId: orgId,
      $or: [
        { documentPath: path },
        { documentPath: { $gte: `${path}/`, $lt: `${path}0` } },
      ],
    })
      .select(
        '_id documentPath documentName extension isVersionedFile versionHistory isDeleted local',
      )
      .lean<DocumentTreeRow[]>();
    return docs.map((d) => toPlain<DocumentTreeRow>(d));
  }

  async rewriteTree(
    oldPath: string,
    newPath: string,
    rows: { id: string; set: Record<string, unknown> }[],
  ): Promise<void> {
    // One bulkWrite: the documentPath rewrite (updateMany) and each row's own
    // field changes (updateOne) in one round-trip, which shrinks the window
    // between the disk rename and this update to a single operation.
    if (rows.length === 0) return;
    const orgId = ambientOrgId();
    const bulkOps: Parameters<typeof DocumentModel.bulkWrite>[0] = [
      {
        updateMany: {
          filter: { _id: { $in: rows.map((r) => r.id) }, orgId },
          update: [
            {
              $set: {
                documentPath: {
                  $concat: [
                    newPath,
                    {
                      $substrCP: [
                        '$documentPath',
                        oldPath.length,
                        {
                          $subtract: [
                            { $strLenCP: '$documentPath' },
                            oldPath.length,
                          ],
                        },
                      ],
                    },
                  ],
                },
              },
            },
          ],
        },
      },
    ];
    for (const r of rows) {
      if (Object.keys(r.set).length > 0) {
        bulkOps.push({
          updateOne: { filter: { _id: r.id, orgId }, update: { $set: r.set } },
        });
      }
    }
    await DocumentModel.bulkWrite(bulkOps);
  }

  async setFields(id: string, set: Record<string, unknown>): Promise<void> {
    await DocumentModel.updateOne(
      { _id: id, orgId: ambientOrgId() },
      { $set: set },
    );
  }

  async setFieldsMany(
    rows: { id: string; set: Record<string, unknown> }[],
  ): Promise<void> {
    if (rows.length === 0) return;
    const orgId = ambientOrgId();
    await DocumentModel.bulkWrite(
      rows.map((r) => ({
        updateOne: { filter: { _id: r.id, orgId }, update: { $set: r.set } },
      })),
      { ordered: false },
    );
  }

  async createArtifactSetOnce(
    input: NewDocument,
    fence: ArtifactFence,
  ): Promise<DocumentRow> {
    const filter = {
      orgId: input.orgId,
      'artifactSet.virtualRecordId': {
        $eq: input.artifactSet?.virtualRecordId,
      },
      'artifactSet.rev': { $eq: input.artifactSet?.rev },
    };
    const existing = await touchArtifactSet(filter, fence);
    if (existing) return existing;
    try {
      return row(await DocumentModel.create(input as never));
    } catch (error) {
      // Another presign of the same revision created it first.
      if ((error as { code?: unknown } | null)?.code !== MONGO_DUPLICATE_KEY) {
        throw mapMongoError(error);
      }
      const winner = await touchArtifactSet(filter, fence);
      if (!winner) throw mapMongoError(error);
      return winner;
    }
  }

  async claimArtifactSetForDelete(
    orgId: string,
    id: string,
    {
      now,
      staleMs,
      ifUnchangedSince,
    }: {
      now: number;
      staleMs: number;
      ifUnchangedSince?: number;
    },
  ): Promise<DocumentRow | 'changed' | null> {
    const filter = {
      _id: { $eq: id },
      orgId: orgId,
      artifactSet: { $exists: true },
    };
    // Without a stamp the delete is unfenced: it claims whatever is there.
    const guarded =
      ifUnchangedSince === undefined
        ? filter
        : {
            ...filter,
            updatedAt: { $lte: ifUnchangedSince },
            $or: [
              { 'artifactSet.retiringAt': { $exists: false } },
              { 'artifactSet.retiringAt': { $lt: now - staleMs } },
            ],
          };
    // timestamps off: the claim is not a write of the revision, and a delete retried after a
    // crash must still match the listed stamp.
    const claimed = await DocumentModel.findOneAndUpdate(
      guarded as never,
      { $set: { 'artifactSet.retiringAt': now } },
      { returnDocument: 'after', timestamps: false },
    );
    if (claimed) return row(claimed);
    const present =
      ifUnchangedSince !== undefined &&
      (await DocumentModel.findOne(filter as never)) !== null;
    return present ? 'changed' : null;
  }

  async renewArtifactSetClaim(
    orgId: string,
    id: string,
    known: number[],
    next: number,
  ): Promise<void> {
    const claimed = {
      _id: id,
      orgId: orgId,
      'artifactSet.retiringAt': { $in: known },
    };
    await DocumentModel.updateOne(
      claimed as never,
      { $set: { 'artifactSet.retiringAt': next } },
      { timestamps: false },
    );
  }

  async removeClaimedArtifactSet(
    id: string,
    orgId: string,
    claims: number[],
  ): Promise<void> {
    const claimed = {
      'artifactSet.retiringAt': { $in: claims },
      _id: id,
      orgId: orgId,
    };
    await DocumentModel.deleteOne(claimed as never);
  }

  async listArtifactSets(
    orgId: string,
    virtualRecordId: string,
  ): Promise<DocumentRow[]> {
    const docs = await DocumentModel.find({
      orgId: orgId,
      'artifactSet.virtualRecordId': { $eq: virtualRecordId },
      isDeleted: { $ne: true },
    })
      .sort({ createdAt: 1, _id: 1 })
      .select('_id artifactSet storageVendor createdAt updatedAt')
      .lean();
    return docs.map(row);
  }

  async pageByConnector(
    orgId: string,
    scope: ConnectorScope,
    after: string | undefined,
    limit: number,
  ): Promise<{ _id: string; documentName?: string; documentPath?: string }[]> {
    const { connectorTag, underPrefixes } = connectorFilters(scope);
    const filter: Record<string, unknown> = {
      orgId: orgId,
      $or: [connectorTag, ...underPrefixes],
    };
    if (after !== undefined) {
      filter._id = { $gt: after };
    }
    const docs = await DocumentModel.find(filter)
      .sort({ _id: 1 })
      .limit(limit)
      .select('_id documentName documentPath')
      .lean<{ _id: unknown; documentName?: string; documentPath?: string }[]>();
    return docs.map((d) =>
      toPlain<{ _id: string; documentName?: string; documentPath?: string }>(d),
    );
  }

  async pageConnectorDocuments(
    orgId: string,
    scope: ConnectorScope,
    after: string | undefined,
    limit: number,
    documentPath?: string,
  ): Promise<ConnectorDocumentRow[]> {
    const { connectorTag, underPrefixes } = connectorFilters(scope);
    const filter: Record<string, unknown> = {
      orgId: orgId,
      isDeleted: { $ne: true },
      $or: [connectorTag, ...underPrefixes],
    };
    if (documentPath !== undefined) {
      filter.documentPath = documentPath;
    }
    if (after !== undefined) {
      filter._id = { $gt: after };
    }
    const docs = await DocumentModel.find(filter)
      .sort({ _id: 1 })
      .limit(limit)
      .select('_id documentName documentPath createdAt customMetadata')
      .lean<unknown[]>();
    return docs.map((d) => toPlain<ConnectorDocumentRow>(d));
  }

  async *streamTaggedOutsidePrefixes(
    orgId: string,
    scope: ConnectorScope,
  ): AsyncIterable<{ _id: string; documentPath?: string }> {
    const { connectorTag, underPrefixes } = connectorFilters(scope);
    const cursor = DocumentModel.find({
      orgId: orgId,
      ...connectorTag,
      $nor: underPrefixes,
    })
      .select('_id documentPath')
      .lean<{ _id: unknown; documentPath?: string }[]>()
      .cursor();
    for await (const doc of cursor) {
      yield toPlain<{ _id: string; documentPath?: string }>(doc);
    }
  }

  async deleteByConnector(
    orgId: string,
    scope: ConnectorScope,
  ): Promise<number> {
    const { connectorTag, underPrefixes } = connectorFilters(scope);
    const result = await DocumentModel.deleteMany({
      orgId: orgId,
      $or: [connectorTag, ...underPrefixes],
    });
    return result.deletedCount;
  }

  async pageUnderPrefix(
    orgId: string,
    prefix: string,
    after: { documentPath: string; _id: string } | undefined,
    scan: number,
    createdAfter: number,
    createdBefore: number,
  ): Promise<{
    items: UnderPrefixRow[];
    next: { documentPath: string; _id: string } | null;
  }> {
    // '/' is followed by '0' in ASCII: every path under "prefix/", and no sibling.
    const range = { $gte: prefix, $lt: `${prefix.slice(0, -1)}0` };
    const filter: Record<string, unknown> = {
      orgId: orgId,
      documentPath: range,
    };
    if (after) {
      filter.$or = [
        { documentPath: { $gt: after.documentPath } },
        { documentPath: after.documentPath, _id: { $gt: after._id } },
      ];
    }
    const docs = await DocumentModel.find(filter)
      .sort({ documentPath: 1, _id: 1 })
      .limit(scan)
      .select('_id documentPath createdAt awaitingDirectUpload customMetadata')
      .lean();
    const rows = docs.map((d) => toPlain<UnderPrefixRow>(d, { json: true }));
    const last = rows[rows.length - 1];
    return {
      items: rows.filter(
        (r) =>
          typeof r.createdAt === 'number' &&
          r.createdAt >= createdAfter &&
          r.createdAt < createdBefore,
      ),
      next:
        rows.length < scan || !last
          ? null
          : { documentPath: last.documentPath, _id: last._id },
    };
  }

  async removeIfWriteSeq(
    orgId: string,
    id: string,
    writeSeq: number,
  ): Promise<boolean> {
    const unchanged =
      writeSeq === 0
        ? { $or: [{ writeSeq: 0 }, { writeSeq: { $exists: false } }] }
        : { writeSeq: writeSeq };
    const result = await DocumentModel.deleteOne({
      _id: id,
      orgId: orgId,
      ...unchanged,
    });
    return result.deletedCount === 1;
  }

  async markVersionsPruned(
    orgId: string,
    id: string,
    versions: number[],
    prunedAt: number,
    storedAt?: Record<number, string>,
  ): Promise<boolean> {
    if (versions.length === 0) return true;
    const entry = storedAt
      ? {
          // One level of $or, on paths the schema has: Mongoose's array-filter cast loses a nested $or, and strictQuery an
          // unknown path; either leaves a clause that matches every entry, so a moved file's version would be pruned.
          $or: versions.flatMap((n) =>
            [
              'v.s3.url',
              'v.azureBlob.url',
              'v.gcs.url',
              'v.local.localPath',
              'v.local.url',
            ].map((path) => ({ 'v.version': n, [path]: storedAt[n] })),
          ),
        }
      : { 'v.version': { $in: versions } };
    const result = await DocumentModel.updateOne(
      { _id: id, orgId: orgId },
      {
        $unset: {
          'versionHistory.$[v].s3': '',
          'versionHistory.$[v].azureBlob': '',
          'versionHistory.$[v].gcs': '',
          'versionHistory.$[v].local': '',
        },
        $set: { 'versionHistory.$[v].prunedAt': prunedAt },
      },
      { arrayFilters: [entry] },
    );
    return result.matchedCount === 1;
  }

  async pageOverVersioned(
    orgId: string,
    keep: number,
    after: string | undefined,
    limit: number,
  ): Promise<DocumentRow[]> {
    const filter: Record<string, unknown> = {
      orgId: orgId,
      isVersionedFile: true,
      isDeleted: { $ne: true },
      [`versionHistory.${keep}`]: { $exists: true },
    };
    if (after !== undefined) {
      filter._id = { $gt: after };
    }
    const docs = await DocumentModel.find(filter)
      .sort({ _id: 1 })
      .limit(limit)
      .lean();
    return docs.map(row);
  }
}
