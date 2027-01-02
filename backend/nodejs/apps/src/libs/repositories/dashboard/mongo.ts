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
import {
  numbered,
  openDashboard,
  readable,
  storedPrincipals,
  titleOf,
  unconfirmed,
} from './definition';
import {
  KEPT_HAND_OVERS,
  CREATE_TRIES,
  KEPT_VERSIONS,
  MAX_DASHBOARDS,
  MAX_SHARES,
  NO_PLACE_FOUND,
  PENDING_MS,
  STEP_SIZE,
  type DashboardDto,
  type DashboardPerson,
  type DashboardRepository,
  type DashboardSummary,
  type DashboardViewer,
  type ExpectedState,
  type HandedOver,
  type MadeDashboard,
  type NewDashboard,
  type OpenDashboard,
  type ShareChange,
  type SharingSummary,
  type Unconfirmed,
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

/**
 * Not one that waits to be opened. Part of every filter, but for `settle`, an erase, the count and places of `create`, and what
 * looks for readers or an earlier owner, whom a new dashboard does not have.
 */
const OPEN = { pendingUntil: null } as const;

/** A person's own dashboard, the filter of everything they read or change; null when an id is no id. */
const own = (
  { orgId, userId }: DashboardPerson,
  id: string,
): {
  _id: StoredId;
  orgId: StoredId;
  ownerUserId: StoredId;
  pendingUntil: null;
} | null =>
  allValid(orgId, userId, id)
    ? { _id: oid(id), orgId: oid(orgId), ownerUserId: oid(userId), ...OPEN }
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
  sharingStopped: row.sharingStoppedAt
    ? { by: person(row.sharingStoppedBy ?? null), at: row.sharingStoppedAt }
    : null,
  ownedSince: row.handOvers.at(-1)?.at ?? null,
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
  session?: ReturnType<typeof sessionOf>,
): Promise<number | null> {
  const mine = { orgId: oid(orgId), ownerUserId: oid(userId) };
  const rows = await Dashboard.find(
    { ...mine, place: { $gte: 1 } },
    { _id: 0, place: 1 },
    { session },
  ).lean<{ place: number }[]>();
  const count = await Dashboard.countDocuments(mine, { session });
  if (count >= MAX_DASHBOARDS) return null;
  const taken = new Set(rows.map((r) => r.place));
  let place = 1;
  while (taken.has(place)) place += 1;
  return place;
}

/** The readers besides the owner: an heir may have been one. */
const READERS = {
  $filter: {
    input: '$shares',
    cond: { $ne: ['$$this.principalId', { $toString: '$ownerUserId' }] },
  },
};

/** Somebody besides the owner reads it. */
const IS_SHARED = { $expr: { $gt: [{ $size: READERS }, 0] } };

const readersIn = (shares: Row['shares'], owner: string): number =>
  shares.filter((s) => s.principalId !== owner.toLowerCase()).length;

/** The dashboards a viewer may open: their own, and what is shared with one of their principals now. */
const openTo = ({
  userId,
  principals: theirs = [],
}: DashboardViewer): Record<string, unknown> => ({
  ...OPEN,
  $or: [
    { ownerUserId: oid(userId) },
    ...storedPrincipals(theirs).map(({ type, id }) => ({
      shares: { $elemMatch: { principalType: type, principalId: id } },
    })),
  ],
});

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

/** The dashboards that match, without their definitions. */
async function summaries(
  filter: Record<string, unknown>,
  then: PipelineStage[] = [],
): Promise<DashboardSummary[]> {
  const rows = await Dashboard.aggregate<
    Omit<DashboardSummary, '_id' | 'ownerUserId' | 'title'> & {
      _id: StoredId;
      ownerUserId: StoredId;
      title?: unknown;
    }
  >([
    { $match: filter },
    ...then,
    {
      $project: {
        ownerUserId: 1,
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
    ownerUserId: String(r.ownerUserId),
    title: titleOf(r.title),
  }));
}

export class MongoDashboardRepository implements DashboardRepository {
  async create(
    input: NewDashboard,
    tx?: Tx,
  ): Promise<MadeDashboard | 'key-reused' | 'too-many'> {
    const { orgId, userId } = input.owner;
    if (!allValid(orgId, userId))
      throw new Error('the owner of a dashboard must be a valid user id');
    const { data, nextTile } = numbered(input.definition, 1);
    const now = new Date();
    const session = sessionOf(tx);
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
          { session },
        ).lean<Row>());
      if (!first) return null;
      if (first.repeatDigest !== key.repeatDigest) return 'key-reused';
      if (!first.pendingUntil) return { ...dto(first), repeated: true };
      return input.pending
        ? { ...dto(first), repeated: true, pending: true }
        : 'key-reused';
    };
    for (let left = CREATE_TRIES; left > 0; left -= 1) {
      const before = await madeBefore();
      if (before) return before;
      const place = await freePlace(orgId, userId, session);
      // The last place may have gone to the same request, sent twice.
      if (place === null) return (await madeBefore()) ?? 'too-many';
      try {
        const [made] = await Dashboard.create(
          [
            {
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
              ...(input.pending && {
                pendingUntil: new Date(now.getTime() + PENDING_MS),
              }),
            },
          ],
          { session },
        );
        return {
          ...dto((made as NonNullable<typeof made>).toObject<Row>()),
          ...(input.pending && { pending: true }),
        };
      } catch (error) {
        // the key or the place was taken since it was looked for
        // In a transaction that is a write conflict, which starts it again; after any other error nothing more can be done in it.
        if (session || (error as { code?: unknown }).code !== 11000)
          throw error;
      }
    }
    throw new Error(NO_PLACE_FOUND);
  }

  async settle(
    { orgId, userId }: DashboardPerson,
    id: string,
    keep: boolean,
  ): Promise<'opened' | 'was-open' | null> {
    if (!allValid(orgId, userId, id)) return null;
    const mine = { _id: id, orgId, ownerUserId: userId };
    if (!keep) {
      await Dashboard.deleteOne({ ...mine, pendingUntil: { $ne: null } });
      return null;
    }
    const was = await Dashboard.findOneAndUpdate(
      mine,
      { $unset: { pendingUntil: 1 } },
      { returnDocument: 'before', projection: { pendingUntil: 1 } },
    ).lean<Pick<Row, 'pendingUntil'>>();
    if (!was) return null;
    return was.pendingUntil ? 'opened' : 'was-open';
  }

  async list(
    viewer: DashboardViewer,
    query: { skip: number; limit: number; search?: string },
  ): Promise<{ rows: DashboardSummary[]; total: number }> {
    const { orgId, userId } = viewer;
    if (!allValid(orgId, userId)) return { rows: [], total: 0 };
    const filter = {
      orgId: oid(orgId),
      ...openTo(viewer),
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
    viewer: DashboardViewer,
    ids: readonly string[],
  ): Promise<DashboardSummary[]> {
    const { orgId, userId } = viewer;
    if (!allValid(orgId, userId)) return [];
    return summaries({
      orgId: oid(orgId),
      ...openTo(viewer),
      _id: { $in: ids.filter((id) => allValid(id)).map(oid) },
    });
  }

  async findOpenable(
    viewer: DashboardViewer,
    id: string,
  ): Promise<OpenDashboard | null> {
    const { orgId, userId } = viewer;
    if (!allValid(orgId, userId, id)) return null;
    const row = await Dashboard.findOne(
      { _id: oid(id), orgId: oid(orgId), ...openTo(viewer) },
      WITHOUT_HISTORY,
    ).lean<Row>();
    return row ? openDashboard(dto(row), userId) : null;
  }

  async holdOpenable(
    viewer: DashboardViewer,
    id: string,
    tx?: Tx,
  ): Promise<number | null> {
    const { orgId, userId } = viewer;
    if (!allValid(orgId, userId, id)) return null;
    const one = { _id: oid(id), orgId: oid(orgId) };
    const session = sessionOf(tx);
    const theirs = { ...one, ...openTo(viewer) };
    if (!session) {
      const row = await Dashboard.findOne(theirs, { version: 1 }).lean();
      return row?.version ?? null;
    }
    // A write in the transaction, taken back in it: every change of the same document conflicts with it.
    const held = await Dashboard.findOneAndUpdate(
      theirs,
      { $inc: { shareRevision: 1 } },
      { session, projection: { version: 1 } },
    ).lean();
    if (!held) return null;
    await Dashboard.updateOne(
      one,
      { $inc: { shareRevision: -1 } },
      { session },
    );
    return held.version;
  }

  async saveVersion(
    owner: DashboardPerson,
    id: string,
    expected: ExpectedState,
    definition: unknown,
    confirmed = false,
  ): Promise<DashboardDto | Unconfirmed | 'conflict' | null> {
    const seen = await this.seen(owner, id, expected);
    if (!seen) return this.missed(owner, id);
    const { data, nextTile } = numbered(definition, seen.row.nextTile);
    const readers = readersIn(seen.row.shares, owner.userId);
    const ask = confirmed
      ? null
      : unconfirmed(seen.row.definition, data, readers);
    if (ask) return ask;
    // Version and share revision are part of the filter: when this matches, the definition, its readers and `nextTile` are
    // still the ones read above.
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
    tx?: Tx,
  ): Promise<DashboardDto | 'conflict' | 'too-many' | null> {
    const session = sessionOf(tx);
    const seen = await this.seen(owner, id, expected, session);
    if (!seen) return this.missed(owner, id, session);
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
          ...(change.shareId && { shareId: change.shareId }),
        })),
    ];
    // An owner who read it before keeps their entry and is no reader now. Taking somebody off is never too many.
    if (
      shares.length > kept.length &&
      readersIn(shares, owner.userId) > MAX_SHARES
    )
      return 'too-many';
    // The share revision is part of the filter, so the list is still the one read above when this matches.
    const row = await Dashboard.findOneAndUpdate(
      seen.filter,
      {
        $set: { shares, sharesChangedAt: now },
        $inc: { shareRevision: 1 },
        ...(shares.length > kept.length && {
          $unset: { sharingStoppedBy: 1, sharingStoppedAt: 1 },
        }),
      },
      { returnDocument: 'after', projection: WITHOUT_HISTORY, session },
    ).lean<Row>();
    return row ? dto(row) : this.missed(owner, id, session);
  }

  async unshareAll(
    orgId: string,
    id: string,
    by: string,
  ): Promise<{ ownerUserId: string; readers: number } | null> {
    if (!allValid(orgId, id, by)) return null;
    const now = new Date();
    const row = await Dashboard.findOneAndUpdate(
      { _id: id, orgId, ...IS_SHARED },
      {
        $set: {
          shares: [],
          sharesChangedAt: now,
          sharingStoppedBy: oid(by),
          sharingStoppedAt: now,
        },
        $inc: { shareRevision: 1 },
      },
      { returnDocument: 'before', projection: { ownerUserId: 1, shares: 1 } },
    ).lean<Pick<Row, 'ownerUserId' | 'shares'>>();
    if (!row) return null;
    const ownerUserId = String(row.ownerUserId);
    return { ownerUserId, readers: readersIn(row.shares, ownerUserId) };
  }

  async takeBackShare(
    orgId: string,
    id: string,
    { shareId, gone: left }: { shareId: string; gone: readonly string[] },
  ): Promise<void> {
    const gone = left.map((p) => p.toLowerCase());
    if (!allValid(orgId, id, ...gone)) return;
    const taken = [
      { $in: ['$$this.principalId', gone] },
      { $eq: ['$$this.shareId', literal(shareId)] },
    ];
    await Dashboard.updateOne(
      {
        _id: id,
        orgId,
        $or: [
          { 'shares.principalId': { $in: gone } },
          { 'shares.shareId': shareId },
        ],
      },
      [
        {
          $set: {
            shares: {
              $filter: { input: '$shares', cond: { $not: [{ $or: taken }] } },
            },
            shareRevision: { $add: ['$shareRevision', 1] },
            sharesChangedAt: new Date(),
          },
        },
      ],
      { updatePipeline: true },
    );
  }

  async listShared(
    orgId: string,
    userId: string,
    query: { skip: number; limit: number },
  ): Promise<{ rows: SharingSummary[]; total: number }> {
    if (!allValid(orgId, userId)) return { rows: [], total: 0 };
    const filter = {
      orgId: oid(orgId),
      ownerUserId: oid(userId),
      ...IS_SHARED,
    };
    const [rows, total] = await Promise.all([
      Dashboard.aggregate<{
        _id: StoredId;
        readers: number;
        changedAt: Date;
      }>([
        { $match: filter },
        {
          $project: {
            readers: { $size: READERS },
            changedAt: '$sharesChangedAt',
          },
        },
        { $sort: { changedAt: -1, _id: -1 } },
        { $skip: query.skip },
        { $limit: query.limit },
      ]),
      Dashboard.countDocuments(filter),
    ]);
    return {
      rows: rows.map((r) => ({
        ...r,
        _id: String(r._id),
        ownerUserId: userId.toLowerCase(),
      })),
      total,
    };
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
        ...OPEN,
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
        { sharingStoppedBy: id },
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
                  sharingStoppedBy: {
                    $cond: [
                      { $eq: ['$sharingStoppedBy', id] },
                      '$$REMOVE',
                      '$sharingStoppedBy',
                    ],
                  },
                  versions: forgetIn('$versions', 'savedBy'),
                  shares: without('$shares', 'principalId', text),
                  // The time stays: since then its owner has it, which readers are told.
                  handOvers: forgetIn('$handOvers', 'userId'),
                  shareRevision: { $add: ['$shareRevision', 1] },
                  sharesChangedAt: {
                    $cond: [
                      { $in: [text, '$shares.principalId'] },
                      '$$NOW',
                      { $ifNull: ['$sharesChangedAt', '$$REMOVE'] },
                    ],
                  },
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
    session?: ReturnType<typeof sessionOf>,
  ): Promise<{
    filter: Record<string, unknown>;
    row: Pick<Row, 'nextTile' | 'shares' | 'definition'>;
  } | null> {
    const mine = own(owner, id);
    if (!mine) return null;
    const filter = { ...mine, version, shareRevision };
    const row = await Dashboard.findOne(
      filter,
      { nextTile: 1, shares: 1, definition: 1 },
      { session },
    ).lean<Pick<Row, 'nextTile' | 'shares' | 'definition'>>();
    return row ? { filter, row } : null;
  }

  /** Why a guarded write found nothing. Asked with the owner, so that nobody else learns that the dashboard is there. */
  private async missed(
    owner: DashboardPerson,
    id: string,
    session?: ReturnType<typeof sessionOf>,
  ): Promise<'conflict' | null> {
    const mine = own(owner, id);
    if (!mine) return null;
    return (await Dashboard.findOne(mine, { _id: 1 }, { session }).lean())
      ? 'conflict'
      : null;
  }
}

/** The ids of a change, in stored form; one that is no id is nobody. */
const principals = (list: ShareChange['add']): string[] => [
  ...new Set(
    (list ?? []).flatMap((p) => (allValid(p.id) ? [p.id.toLowerCase()] : [])),
  ),
];
