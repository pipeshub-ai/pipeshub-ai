import { createHash } from 'node:crypto';
import mongoose, { UpdateQuery } from 'mongoose';
import Citation from '../../../modules/enterprise_search/schema/citation.schema';
import EnterpriseSemanticSearch, {
  IEnterpriseSemanticSearch,
} from '../../../modules/enterprise_search/schema/search.schema';
import {
  BadRequestError,
  ServiceUnavailableError,
} from '../../errors/http.errors';
import { ambientOrgId, sessionOf } from '../mongo';
import { toPlain } from '../plain';
import { dropVerificationsOf } from '../citation-verification/mongo';
import { redactableRecordIds } from '../conversation/record-redaction';
import type { Tx } from '../uow';
import type {
  CitationDto,
  NewSemanticSearch,
  SearchListQuery,
  SearchQuery,
  SearchSharing,
  SemanticSearchDto,
  SemanticSearchRepository,
} from './types';

const oid = (id: string): mongoose.Types.ObjectId =>
  new mongoose.Types.ObjectId(id);

/** The access filter of the old `buildFilter` for searches, built from typed input. */
function visibleFilter(
  orgId: string,
  userId: string,
  q: SearchQuery,
  id?: string,
  archived?: boolean | 'any',
): Record<string, unknown> {
  const owned = q.owned ?? true;
  const shared = q.shared ?? true;
  if (!owned && !shared) {
    throw new BadRequestError('Either owned or shared must be true');
  }
  const filter: Record<string, unknown> = {
    orgId: oid(orgId),
    isDeleted: false,
    isArchived: false,
    $or: [
      ...(owned ? [{ userId: oid(userId) }] : []),
      ...(shared
        ? [{ $and: [{ isShared: true }, { 'sharedWith.userId': oid(userId) }] }]
        : []),
    ],
  };

  if (id) {
    filter._id = oid(id);
  }

  if (q.search) {
    filter.$and = [{ $or: [{ title: { $regex: q.search, $options: 'i' } }] }];
  }

  if (q.startDate || q.endDate) {
    filter.createdAt = {
      ...(q.startDate ? { $gte: q.startDate } : {}),
      ...(q.endDate ? { $lte: q.endDate } : {}),
    };
  }

  if (q.isShared !== undefined) {
    filter.isShared = q.isShared;
  }

  // Callers that read archived rows replaced the flag after building the filter.
  if (archived === 'any') {
    delete filter.isArchived;
  } else if (archived !== undefined) {
    filter.isArchived = archived;
  }
  return filter;
}

const dto = (doc: unknown): SemanticSearchDto => {
  const { recordKeys: _hidden, ...search } = toPlain<
    SemanticSearchDto & { recordKeys?: string[] }
  >(doc, { json: true });
  return search;
};

/** Searches read or written per statement of `dropRecords`. */
const DROP_BATCH = 500;
/** How long one `dropRecords` may spend on searches without `recordKeys`: its caller waits 30 s for the whole request. */
const KEYING_BUDGET_MS = 20_000;

/**
 * What `recordKeys` holds of a record: a hash of its id, one for both ways a search files it (its key, or its graph
 * document id `records/<id>`). Not the id itself: a release that does not know the field returns it with the search,
 * also to a reader who may not open the record.
 */
const recordKey = (id: string): string =>
  createHash('sha256')
    .update(id.replace(/^records\//, ''))
    .digest('base64url')
    .slice(0, 16);

/**
 * Gives the org's searches that have no `recordKeys` theirs: those saved before the field existed, or by an older
 * release running beside this one. What one call has done stays done, so a caller sent away with a 503 gets further each
 * time.
 */
async function keyOlderSearches(org: mongoose.Types.ObjectId): Promise<void> {
  const searches = EnterpriseSemanticSearch.collection;
  const until = Date.now() + KEYING_BUDGET_MS;
  for (;;) {
    const older = await searches
      .aggregate<{ _id: mongoose.Types.ObjectId; ids: string[] }>([
        { $match: { orgId: org, recordKeys: { $exists: false } } },
        { $limit: DROP_BATCH },
        {
          $project: {
            ids: {
              $map: {
                input: { $objectToArray: { $ifNull: ['$records', {}] } },
                in: '$$this.k',
              },
            },
          },
        },
      ])
      .toArray();
    if (older.length === 0) return;
    if (Date.now() > until)
      throw new ServiceUnavailableError(
        'Saved searches are still being prepared; try again',
        { retryAfter: '1' },
      );
    await searches.bulkWrite(
      older.map(({ _id, ids }) => ({
        updateOne: {
          filter: { _id, orgId: org, recordKeys: { $exists: false } },
          update: { $set: { recordKeys: [...new Set(ids.map(recordKey))] } },
        },
      })),
      { ordered: false },
    );
  }
}

export class MongoSemanticSearchRepository implements SemanticSearchRepository {
  async create(input: NewSemanticSearch, tx?: Tx): Promise<SemanticSearchDto> {
    const session = sessionOf(tx);
    const citationIds = input.hits?.map(() => new mongoose.Types.ObjectId());
    // The search before its hits: a record redaction that finds a hit's citation runs its last `dropRecords` after it
    // found it, so it finds this search too; one that looked before the hit was written never marks it, and the
    // deleted-record sweep finds it. Hits written first could be marked before the search lands, its entry then kept.
    const doc = await new EnterpriseSemanticSearch({
      query: input.query,
      limit: input.limit,
      orgId: input.orgId,
      userId: input.userId,
      citationIds,
      records: input.records,
      recordKeys: [...new Set([...input.records.keys()].map(recordKey))],
    }).save({ session });
    if (input.hits && citationIds) {
      try {
        await Citation.insertMany(
          input.hits.map((hit, i) => ({ ...hit, _id: citationIds[i] })),
          { ordered: true, session },
        );
      } catch (error) {
        // Without a transaction nothing rolls back: a search whose hits were not written is not kept.
        if (!session)
          await EnterpriseSemanticSearch.deleteOne({ _id: doc._id });
        throw error;
      }
    }
    return dto(doc);
  }

  async findVisible(
    orgId: string,
    viewerId: string,
    id: string,
    opts: {
      archived?: boolean | 'any';
      populateCitations?: boolean;
      query?: SearchQuery;
    } = {},
  ): Promise<SemanticSearchDto | null> {
    const filter = visibleFilter(
      orgId,
      viewerId,
      opts.query ?? {},
      id,
      opts.archived,
    );
    if (opts.populateCitations) {
      const rows = await EnterpriseSemanticSearch.find(filter)
        .populate({ path: 'citationIds', model: 'citation', select: '-__v' })
        .lean()
        .exec();
      return rows[0] ? toPlain<SemanticSearchDto>(rows[0]) : null;
    }
    const doc = await EnterpriseSemanticSearch.findOne(filter);
    return doc ? dto(doc) : null;
  }

  async listVisible(
    orgId: string,
    viewerId: string,
    q: SearchListQuery,
  ): Promise<{ rows: SemanticSearchDto[]; total: number }> {
    const filter = visibleFilter(orgId, viewerId, q);
    const sort: Record<string, 1 | -1> = {
      [q.sort?.field ?? 'lastActivityAt']: q.sort?.direction ?? -1,
      // ties follow the sort's direction, as the PostgreSQL store orders them
      _id: q.sort?.direction ?? -1,
    };
    const [docs, total] = await Promise.all([
      EnterpriseSemanticSearch.find(filter)
        .sort(sort)
        .skip(q.skip)
        .limit(q.limit)
        .exec(),
      EnterpriseSemanticSearch.countDocuments(filter),
    ]);
    return { rows: docs.map(dto), total };
  }

  async setSharing(
    id: string,
    sharing: SearchSharing,
    tx?: Tx,
  ): Promise<SemanticSearchDto | null> {
    const update: Record<string, unknown> = { sharedWith: sharing.sharedWith };
    if (sharing.isShared !== undefined) update.isShared = sharing.isShared;
    if (sharing.shareLink !== undefined) update.shareLink = sharing.shareLink;
    const doc = await EnterpriseSemanticSearch.findOneAndUpdate(
      { _id: id, orgId: ambientOrgId() },
      update,
      { session: sessionOf(tx), returnDocument: 'after' },
    );
    return doc ? dto(doc) : null;
  }

  async unshare(
    id: string,
    remaining: SearchSharing['sharedWith'],
    tx?: Tx,
  ): Promise<SemanticSearchDto | null> {
    // An undefined value is dropped from an update, so the link is unset explicitly.
    const update: UpdateQuery<IEnterpriseSemanticSearch> = {
      sharedWith: remaining,
      ...(remaining.length === 0
        ? { isShared: false, $unset: { shareLink: 1 } }
        : {}),
    };
    const doc = await EnterpriseSemanticSearch.findOneAndUpdate(
      { _id: id, orgId: ambientOrgId() },
      update,
      { session: sessionOf(tx), returnDocument: 'after' },
    );
    return doc ? dto(doc) : null;
  }

  async archive(
    id: string,
    byUserId: string,
    tx?: Tx,
  ): Promise<SemanticSearchDto | null> {
    const doc = await EnterpriseSemanticSearch.findOneAndUpdate(
      { _id: id, orgId: ambientOrgId() },
      {
        $set: {
          isArchived: true,
          archivedBy: byUserId,
          lastActivityAt: Date.now(),
        },
      },
      { session: sessionOf(tx), returnDocument: 'after' },
    ).exec();
    return doc ? dto(doc) : null;
  }

  async unarchive(
    orgId: string,
    viewerId: string,
    id: string,
    query?: SearchQuery,
    tx?: Tx,
  ): Promise<SemanticSearchDto | null> {
    const filter = visibleFilter(orgId, viewerId, query ?? {}, id, true);
    const doc = await EnterpriseSemanticSearch.findOneAndUpdate(
      filter,
      {
        $set: {
          isArchived: false,
          archivedBy: null,
          lastActivityAt: Date.now(),
        },
      },
      { session: sessionOf(tx), returnDocument: 'after' },
    ).exec();
    return doc ? dto(doc) : null;
  }

  async delete(
    orgId: string,
    viewerId: string,
    id: string,
    query?: SearchQuery,
    tx?: Tx,
  ): Promise<SemanticSearchDto | null> {
    const session = sessionOf(tx);
    const filter = visibleFilter(orgId, viewerId, query ?? {}, id, 'any');
    const doc = await EnterpriseSemanticSearch.findOneAndDelete(filter, {
      session,
    });
    if (doc === null) return null;
    await Citation.deleteMany({ _id: { $in: doc.citationIds } }, { session });
    await dropVerificationsOf(
      orgId,
      doc.citationIds.map(String),
      session && { session },
    );
    return dto(doc);
  }

  async deleteVisible(
    orgId: string,
    viewerId: string,
    q: SearchQuery,
    tx?: Tx,
  ): Promise<number> {
    const session = sessionOf(tx);
    const filter = visibleFilter(orgId, viewerId, q, undefined, 'any');
    let query = EnterpriseSemanticSearch.find(filter);
    if (session) query = query.session(session);
    const searches = await query.lean().exec();
    if (searches.length === 0) return 0;
    const citationIds = searches.flatMap((search) => search.citationIds);
    await EnterpriseSemanticSearch.deleteMany(filter, { session });
    await Citation.deleteMany({ _id: { $in: citationIds } }, { session });
    await dropVerificationsOf(
      orgId,
      citationIds.map(String),
      session && { session },
    );
    return searches.length;
  }

  async findCitations(orgId: string, ids: string[]): Promise<CitationDto[]> {
    const docs = ids.length
      ? await Citation.find({ _id: { $in: ids }, 'metadata.orgId': orgId })
          .select('-__v')
          .lean()
      : [];
    return docs.map((d) => toPlain<CitationDto>(d));
  }

  async dropRecords(
    orgId: string,
    recordIds: readonly string[],
  ): Promise<number> {
    // By the bare id, as `recordKey` does. A map key cannot hold a dot or start with a dollar, so no search lists such an id.
    const ids = redactableRecordIds(
      recordIds.map((id) => id.replace(/^records\//, '')),
    ).filter((id) => !id.includes('.') && !id.startsWith('$'));
    if (!mongoose.Types.ObjectId.isValid(orgId) || ids.length === 0) return 0;
    const org = oid(orgId);
    await keyOlderSearches(org);
    // The driver's calls: the schema's map would cast the paths, and the keys are hidden from Mongoose's reads.
    const searches = EnterpriseSemanticSearch.collection;
    const keys = { $in: ids.map(recordKey) };
    const without: Record<string, unknown> = {
      // A search filed a record under its graph document id (`records/<id>`) or its key.
      $unset: Object.fromEntries(
        ids.flatMap((id) => [
          [`records.${id}`, ''],
          [`records.records/${id}`, ''],
        ]),
      ),
      $pull: { recordKeys: keys },
      $set: { updatedAt: new Date() },
    };
    let changed = 0;
    // A record people often find is in very many searches: a batch at a time. Each batch loses its keys, so it is not found again.
    for (;;) {
      const found = await searches
        .find(
          { orgId: org, recordKeys: keys },
          { projection: { _id: 1 }, limit: DROP_BATCH, batchSize: DROP_BATCH },
        )
        .toArray();
      if (found.length === 0) return changed;
      // By id alone: with the org beside it, MongoDB may read all of the org's searches instead.
      const written = await searches.updateMany(
        { _id: { $in: found.map((s) => s._id) } },
        without,
      );
      changed += written.modifiedCount;
    }
  }
}
