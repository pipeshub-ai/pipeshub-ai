/**
 * MongoDB implementation of the dashboard repository. A dashboard is one document, so each change is one write, complete on a
 * standalone server too: its filter names the organisation, the owner and the state the caller saw, and a pipeline builds the
 * history entry from the document as it is stored. A change of many goes in steps, and can run again after
 * any of them.
 *
 * Mongoose does not cast a pipeline: ids are given as ObjectIds, and everything a person wrote is a `$literal`, or a title
 * that starts with a dollar sign would be read as a field.
 */
import mongoose, { type PipelineStage } from 'mongoose';
import { canonicalSha256 } from '../../utils/canonical-json';
import { escapeRegExp } from '../../../utils/escape-regexp';
import {
  Dashboard,
  type IDashboardDocument,
} from '../../../modules/dashboards/schema/dashboard.schema';
import { sessionOf } from '../mongo';
import type { Tx } from '../uow';
import type { DashboardDefinition } from '../../../modules/dashboards/contract/reader';
import { numbered, readable, titleOf } from './definition';
import {
  KEPT_HAND_OVERS,
  CREATE_TRIES,
  KEPT_VERSIONS,
  MAX_DASHBOARDS,
  MAX_SHARES,
  NO_PLACE_FOUND,
  STEP_SIZE,
  type DashboardDto,
  type DashboardPerson,
  type DashboardRepository,
  type DashboardSummary,
  type ExpectedState,
  type HandedOver,
  type MadeDashboard,
  type NewDashboard,
  type ShareChange,
  type VersionSummary,
} from './types';

type StoredId = mongoose.Types.ObjectId;
type Row = Omit<IDashboardDocument, 'versions'> & { _id: StoredId };

const oid = (id: string): StoredId => new mongoose.Types.ObjectId(id);
const HEX24 = /^[0-9a-f]{24}$/i;
// Mongoose also takes any twelve characters for an id, and makes another one of them.
const allValid = (...ids: string[]): boolean =>
  ids.every((id) => HEX24.test(id));
const literal = (value: unknown): { $literal: unknown } => ({
  $literal: value,
});

/** Never the history: it can hold 3 MB. */
const WITHOUT_HISTORY = { versions: 0 } as const;
/** What belongs to the person who made it, and to nobody it passes to: the heir may have used both themselves. */
const FORGET_MAKER = {
  $unset: ['repeatKey', 'repeatDigest', 'place'],
} as const;

/** A person's own dashboard, the filter of everything they read or change; null when an id is no id. */
const own = (
  { orgId, userId }: DashboardPerson,
  id: string,
): { _id: StoredId; orgId: StoredId; ownerUserId: StoredId } | null =>
  allValid(orgId, userId, id)
    ? { _id: oid(id), orgId: oid(orgId), ownerUserId: oid(userId) }
    : null;

const person = (id: StoredId | null): string | null =>
  id === null ? null : String(id);

const dto = (row: Row): DashboardDto => ({
  _id: String(row._id),
  orgId: String(row.orgId),
  ownerUserId: String(row.ownerUserId),
  version: row.version,
  shareRevision: row.shareRevision,
  definition: readable(row.definition),
  shares: row.shares.map((s) => ({
    principal: { type: s.principalType, id: s.principalId },
    sharedBy: person(s.sharedBy),
    sharedAt: s.sharedAt,
  })),
  savedBy: person(row.savedBy),
  savedAt: row.savedAt,
  createdAt: row.createdAt,
});

/**
 * The first free place for one more dashboard of this person; null when they have as many as they can. Everybody who makes the last
 * one looks at the same place, and an index lets one of them have it. The places are read before the count: the other way round,
 * a place that another create has filled in between would not be in the count.
 */
async function freePlace(
  orgId: string,
  userId: string,
): Promise<number | null> {
  const mine = { orgId: oid(orgId), ownerUserId: oid(userId) };
  const rows = await Dashboard.find(
    { ...mine, place: { $gte: 1 } },
    { _id: 0, place: 1 },
  ).lean<{ place: number }[]>();
  if ((await Dashboard.countDocuments(mine)) >= MAX_DASHBOARDS) return null;
  const taken = new Set(rows.map((r) => r.place));
  let place = 1;
  while (taken.has(place)) place += 1;
  return place;
}

async function idsOf(
  filter: Record<string, unknown>,
  limit = 0,
  session?: ReturnType<typeof sessionOf>,
): Promise<StoredId[]> {
  const rows = await Dashboard.find(filter, { _id: 1 }, { session })
    .limit(limit)
    .lean<{ _id: StoredId }[]>();
  return rows.map((r) => r._id);
}

/**
 * One step of a change of many: at most `STEP_SIZE` of the dashboards that `filter` finds, which it does not find again after
 * `change`. The number changed; 0 when none is left. When somebody else changed all of them meanwhile, it looks again.
 */
async function step(
  filter: Record<string, unknown>,
  change: mongoose.UpdateWithAggregationPipeline,
  session: ReturnType<typeof sessionOf>,
): Promise<number> {
  for (;;) {
    const ids = await idsOf(filter, STEP_SIZE, session);
    if (ids.length === 0) return 0;
    const { modifiedCount } = await Dashboard.updateMany(
      { ...filter, _id: { $in: ids } },
      change,
      { updatePipeline: true, session },
    );
    if (modifiedCount > 0) return modifiedCount;
  }
}

/** The readers besides the owner: an heir may have been one. */
const READERS = {
  $filter: {
    input: '$shares',
    cond: { $ne: ['$$this.principalId', { $toString: '$ownerUserId' }] },
  },
};

const ownedBy = (
  orgId: string,
  userId: string,
): { orgId: StoredId; ownerUserId: StoredId } => ({
  orgId: oid(orgId),
  ownerUserId: oid(userId),
});

/** The dashboards that match, without their definitions. */
async function summaries(
  filter: Record<string, unknown>,
  then: PipelineStage[] = [],
): Promise<DashboardSummary[]> {
  const rows = await Dashboard.aggregate<
    Omit<DashboardSummary, '_id' | 'title'> & { _id: StoredId; title?: unknown }
  >([
    { $match: filter },
    ...then,
    {
      $project: {
        title: '$definition.title',
        version: 1,
        readers: { $size: READERS },
        savedAt: 1,
        createdAt: 1,
      },
    },
  ]);
  return rows.map((r) => ({
    ...r,
    _id: String(r._id),
    title: titleOf(r.title),
  }));
}

export class MongoDashboardRepository implements DashboardRepository {
  async create(
    input: NewDashboard,
  ): Promise<MadeDashboard | 'key-reused' | 'too-many'> {
    const { orgId, userId } = input.owner;
    if (!allValid(orgId, userId))
      throw new Error('the owner of a dashboard must be a valid user id');
    const { data, nextTile } = numbered(input.definition, 1);
    const now = new Date();
    const key =
      input.repeatKey === undefined
        ? undefined
        : { repeatKey: input.repeatKey, repeatDigest: canonicalSha256(data) };
    const madeBefore = async (): Promise<
      MadeDashboard | 'key-reused' | null
    > => {
      const first =
        key &&
        (await Dashboard.findOne(
          { orgId, ownerUserId: userId, repeatKey: key.repeatKey },
          WITHOUT_HISTORY,
        ).lean<Row>());
      if (!first) return null;
      return first.repeatDigest === key.repeatDigest
        ? { ...dto(first), repeated: true }
        : 'key-reused';
    };
    for (let left = CREATE_TRIES; left > 0; left -= 1) {
      const before = await madeBefore();
      if (before) return before;
      const place = await freePlace(orgId, userId);
      // The last place may have gone to the same request, sent twice.
      if (place === null) return (await madeBefore()) ?? 'too-many';
      try {
        const made = await Dashboard.create({
          orgId,
          ownerUserId: userId,
          version: 1,
          shareRevision: 0,
          nextTile,
          definition: data,
          savedBy: userId,
          savedAt: now,
          place,
          versions: [],
          shares: [],
          handOvers: [],
          createdAt: now,
          ...key,
        });
        return dto(made.toObject<Row>());
      } catch (error) {
        // the key or the place was taken since it was looked for
        if ((error as { code?: unknown }).code !== 11000) throw error;
      }
    }
    throw new Error(NO_PLACE_FOUND);
  }

  async list(
    { orgId, userId }: DashboardPerson,
    query: { skip: number; limit: number; search?: string },
  ): Promise<{ rows: DashboardSummary[]; total: number }> {
    if (!allValid(orgId, userId)) return { rows: [], total: 0 };
    const filter = {
      ...ownedBy(orgId, userId),
      ...(query.search && {
        'definition.title': {
          $regex: escapeRegExp(query.search),
          $options: 'i',
        },
      }),
    };
    const [rows, total] = await Promise.all([
      summaries(filter, [
        { $sort: { savedAt: -1, _id: -1 } },
        { $skip: query.skip },
        { $limit: query.limit },
      ]),
      Dashboard.countDocuments(filter),
    ]);
    return { rows, total };
  }

  async findOpenableSummaries(
    { orgId, userId }: DashboardPerson,
    ids: readonly string[],
  ): Promise<DashboardSummary[]> {
    if (!allValid(orgId, userId)) return [];
    return summaries({
      ...ownedBy(orgId, userId),
      _id: { $in: ids.filter((id) => allValid(id)).map(oid) },
    });
  }

  async findOpenable(
    viewer: DashboardPerson,
    id: string,
  ): Promise<DashboardDto | null> {
    const mine = own(viewer, id);
    if (!mine) return null;
    const row = await Dashboard.findOne(mine, WITHOUT_HISTORY).lean<Row>();
    return row ? dto(row) : null;
  }

  async saveVersion(
    owner: DashboardPerson,
    id: string,
    expected: ExpectedState,
    definition: unknown,
  ): Promise<DashboardDto | 'conflict' | null> {
    const seen = await this.seen(owner, id, expected);
    if (!seen) return this.missed(owner, id);
    const { data, nextTile } = numbered(definition, seen.row.nextTile);
    // The version is part of the filter, so `nextTile` is still the one read above when this matches.
    const row = await Dashboard.findOneAndUpdate(
      seen.filter,
      [
        {
          $set: {
            versions: {
              $slice: [
                {
                  $concatArrays: [
                    '$versions',
                    [
                      {
                        version: '$version',
                        definition: '$definition',
                        savedBy: '$savedBy',
                        savedAt: '$savedAt',
                      },
                    ],
                  ],
                },
                -KEPT_VERSIONS,
              ],
            },
          },
        },
        {
          $set: {
            version: { $add: ['$version', 1] },
            definition: literal(data),
            nextTile: literal(nextTile),
            savedBy: oid(owner.userId),
            savedAt: new Date(),
          },
        },
      ],
      {
        returnDocument: 'after',
        updatePipeline: true,
        projection: WITHOUT_HISTORY,
      },
    ).lean<Row>();
    return row ? dto(row) : this.missed(owner, id);
  }

  async setShares(
    owner: DashboardPerson,
    id: string,
    expected: ExpectedState,
    change: ShareChange,
  ): Promise<DashboardDto | 'conflict' | 'too-many' | null> {
    const seen = await this.seen(owner, id, expected);
    if (!seen) return this.missed(owner, id);
    const add = principals(change.add);
    const gone = new Set(principals(change.remove));
    const kept = seen.row.shares.filter((s) => !gone.has(s.principalId));
    const there = new Set(kept.map((s) => s.principalId));
    const now = new Date();
    const shares = [
      ...kept,
      ...add
        .filter((p) => !there.has(p) && p !== owner.userId.toLowerCase())
        .map((principalId) => ({
          principalType: 'user' as const,
          principalId,
          sharedBy: oid(owner.userId),
          sharedAt: now,
        })),
    ];
    if (shares.length > MAX_SHARES) return 'too-many';
    // The share revision is part of the filter, so the list is still the one read above when this matches.
    const row = await Dashboard.findOneAndUpdate(
      seen.filter,
      { $set: { shares }, $inc: { shareRevision: 1 } },
      { returnDocument: 'after', projection: WITHOUT_HISTORY },
    ).lean<Row>();
    return row ? dto(row) : this.missed(owner, id);
  }

  async unshareAll(
    orgId: string,
    id: string,
  ): Promise<{ ownerUserId: string } | null> {
    if (!allValid(orgId, id)) return null;
    const row = await Dashboard.findOneAndUpdate(
      { _id: id, orgId, 'shares.0': { $exists: true } },
      { $set: { shares: [] }, $inc: { shareRevision: 1 } },
      { returnDocument: 'after', projection: { ownerUserId: 1 } },
    ).lean<Row>();
    return row ? { ownerUserId: String(row.ownerUserId) } : null;
  }

  async history(owner: DashboardPerson, id: string): Promise<VersionSummary[]> {
    const mine = own(owner, id);
    if (!mine) return [];
    const summary = (of: string): Record<string, string> => ({
      version: `${of}version`,
      title: `${of}definition.title`,
      savedBy: `${of}savedBy`,
      savedAt: `${of}savedAt`,
    });
    // The titles are taken out in the store: the definitions are not sent.
    const [found] = await Dashboard.aggregate<{
      all: Array<{
        version: number;
        title?: unknown;
        savedBy: StoredId | null;
        savedAt: Date;
      }>;
    }>([
      { $match: mine },
      {
        $project: {
          all: {
            $concatArrays: [
              { $map: { input: '$versions', in: summary('$$this.') } },
              [summary('$')],
            ],
          },
        },
      },
    ]);
    return (found?.all ?? []).reverse().map((v) => ({
      version: v.version,
      title: titleOf(v.title),
      savedBy: person(v.savedBy),
      savedAt: v.savedAt,
    }));
  }

  async findVersion(
    owner: DashboardPerson,
    id: string,
    version: number,
  ): Promise<DashboardDefinition | null> {
    const mine = own(owner, id);
    if (!mine || !Number.isInteger(version)) return null;
    const row = await Dashboard.findOne(mine, {
      version: 1,
      definition: 1,
      versions: { $elemMatch: { version } },
    }).lean<Pick<IDashboardDocument, 'version' | 'definition' | 'versions'>>();
    const found = row?.version === version ? row : (row?.versions ?? []).at(0);
    return found ? readable(found.definition) : null;
  }

  async remove(owner: DashboardPerson, id: string): Promise<boolean> {
    const mine = own(owner, id);
    if (!mine) return false;
    return (await Dashboard.deleteOne(mine)).deletedCount === 1;
  }

  async readersOf(orgId: string, userId: string): Promise<string[]> {
    if (!allValid(orgId, userId)) return [];
    const readers = await Dashboard.distinct('shares.principalId', {
      orgId,
      ownerUserId: userId,
    });
    return readers.filter((id) => id !== userId.toLowerCase());
  }

  async handOver(
    orgId: string,
    from: string,
    heir: string,
    which: HandedOver,
    tx?: Tx,
  ): Promise<number> {
    if (!allValid(orgId, from, heir)) return 0;
    const giver = from.toLowerCase();
    if (giver === heir.toLowerCase()) return 0;
    return step(
      {
        orgId,
        ownerUserId: giver,
        ...(which === 'all'
          ? {}
          : {
              shares: {
                $elemMatch: {
                  principalId: {
                    $in: which.readBy.map((id) => id.toLowerCase()),
                    $ne: giver,
                  },
                },
              },
            }),
      },
      [
        {
          $set: {
            ownerUserId: oid(heir),
            versions: [],
            handOvers: {
              $slice: [
                {
                  $concatArrays: [
                    '$handOvers',
                    [{ userId: oid(giver), at: new Date() }],
                  ],
                },
                -KEPT_HAND_OVERS,
              ],
            },
          },
        },
        FORGET_MAKER,
      ],
      sessionOf(tx),
    );
  }

  async giveBack(orgId: string, to: string, tx?: Tx): Promise<number> {
    if (!allValid(orgId, to)) return 0;
    return step(
      { orgId, 'handOvers.userId': to },
      [
        {
          $set: {
            ownerUserId: oid(to),
            versions: [],
            handOvers: {
              $let: {
                vars: {
                  at: { $indexOfArray: ['$handOvers.userId', oid(to)] },
                },
                // `$slice` takes no count of zero.
                in: {
                  $cond: [
                    { $eq: ['$$at', 0] },
                    [],
                    { $slice: ['$handOvers', { $max: ['$$at', 1] }] },
                  ],
                },
              },
            },
          },
        },
        FORGET_MAKER,
      ],
      sessionOf(tx),
    );
  }

  async erasePerson(
    orgId: string,
    userId: string,
    signal?: AbortSignal,
  ): Promise<number> {
    if (!allValid(orgId, userId)) return 0;
    let done = 0;
    const owned = { orgId, ownerUserId: userId };
    for (
      let ids = await idsOf(owned, STEP_SIZE);
      ids.length > 0;
      ids = await idsOf(owned, STEP_SIZE)
    ) {
      signal?.throwIfAborted();
      done += (await Dashboard.deleteMany({ ...owned, _id: { $in: ids } }))
        .deletedCount;
    }
    return done + (await this.forgetPerson(orgId, userId, signal));
  }

  async forgetPerson(
    orgId: string,
    userId: string,
    signal?: AbortSignal,
  ): Promise<number> {
    if (!allValid(orgId, userId)) return 0;
    const id = oid(userId);
    const text = String(id);
    let done = 0;
    const forget = (path: string): Record<string, unknown> => ({
      $cond: [{ $eq: [path, id] }, null, path],
    });
    const forgetIn = (
      list: string,
      field: string,
    ): Record<string, unknown> => ({
      $map: {
        input: list,
        in: {
          $mergeObjects: ['$$this', { [field]: forget(`$$this.${field}`) }],
        },
      },
    });
    const without = (list: string, field: string, value: unknown): unknown => ({
      $filter: { input: list, cond: { $ne: [`$$this.${field}`, value] } },
    });
    const named = {
      orgId,
      $or: [
        { savedBy: id },
        { 'versions.savedBy': id },
        { 'shares.principalId': text },
        { 'shares.sharedBy': id },
        { 'handOvers.userId': id },
      ],
    };
    // Again until none is found: a read of many can miss a dashboard that a save moves in the index meanwhile.
    for (let ids = await idsOf(named); ids.length > 0; ids = await idsOf(named))
      for (let at = 0; at < ids.length; at += STEP_SIZE) {
        signal?.throwIfAborted();
        done += (
          await Dashboard.updateMany(
            { ...named, _id: { $in: ids.slice(at, at + STEP_SIZE) } },
            [
              {
                $set: {
                  savedBy: forget('$savedBy'),
                  versions: forgetIn('$versions', 'savedBy'),
                  shares: without('$shares', 'principalId', text),
                  handOvers: without('$handOvers', 'userId', id),
                  shareRevision: { $add: ['$shareRevision', 1] },
                },
              },
              { $set: { shares: forgetIn('$shares', 'sharedBy') } },
            ],
            { updatePipeline: true },
          )
        ).modifiedCount;
      }
    return done;
  }

  /** The person's dashboard while it still is what the caller saw, with the filter that holds a write to it. */
  private async seen(
    owner: DashboardPerson,
    id: string,
    { version, shareRevision }: ExpectedState,
  ): Promise<{
    filter: Record<string, unknown>;
    row: Pick<Row, 'nextTile' | 'shares'>;
  } | null> {
    const mine = own(owner, id);
    if (!mine) return null;
    const filter = { ...mine, version, shareRevision };
    const row = await Dashboard.findOne(filter, {
      nextTile: 1,
      shares: 1,
    }).lean<Pick<Row, 'nextTile' | 'shares'>>();
    return row ? { filter, row } : null;
  }

  /** Why a guarded write found nothing. Asked with the owner, so that nobody else learns that the dashboard is there. */
  private async missed(
    owner: DashboardPerson,
    id: string,
  ): Promise<'conflict' | null> {
    const mine = own(owner, id);
    return mine && (await Dashboard.exists(mine)) ? 'conflict' : null;
  }
}

/** The ids of a change, in stored form; one that is no id is nobody. */
const principals = (list: ShareChange['add']): string[] => [
  ...new Set(
    (list ?? []).flatMap((p) => (allValid(p.id) ? [p.id.toLowerCase()] : [])),
  ),
];
