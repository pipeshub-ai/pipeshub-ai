import { Types } from 'mongoose';
import {
  UserActivities,
  IUserActivity,
} from '../../../modules/auth/schema/userActivities.schema';
import {
  ACCOUNT_CHANGES,
  LAST_ACTIVE_ACTIVITIES,
  SESSION_INVALIDATING_ACTIVITIES,
  isAccountChange,
  userActivitiesType,
} from '../../utils/userActivities.utils';
import { Org } from '../../../modules/user_management/schema/org.schema';
import { Users } from '../../../modules/user_management/schema/users.schema';
import { ambientOrgId, sessionOf } from '../mongo';
import { toPlain } from '../plain';
import type { Tx } from '../uow';
import type {
  AccountChange,
  ActivityAgeRow,
  ActivityDto,
  ActivityKey,
  ActivityRepository,
  NewActivity,
  SessionEndingPage,
} from './types';

// newest-row lookups of one page run this many at a time
const KEEP_LOOKUPS_AT_ONCE = 50;

/** An `AccountChange`, by the index `account_change_without_holds`. */
const UNSETTLED = {
  holdsDone: null,
  activityType: { $gte: ACCOUNT_CHANGES.first, $lte: ACCOUNT_CHANGES.last },
};

/** The organisation as stored (null matches the rows that name none). */
const orgOf = (orgId: string | null): Types.ObjectId | null =>
  orgId === null ? null : new Types.ObjectId(orgId);

/**
 * The live accounts of the organisation that were ever active, with the time they last were: `ids` limits it to these people,
 * `range` to a last active time in `[from, to)`. One newest-row lookup per person and activity type, by the
 * `session_ending_activity_lookup` index, so the length of the history does not matter.
 */
export async function lastActiveTimes(
  orgId: string,
  q: { ids?: readonly string[]; range?: { from?: Date; to?: Date } },
): Promise<Array<{ _id: Types.ObjectId; at: Date }>> {
  const org = new Types.ObjectId(orgId);
  const newest = LAST_ACTIVE_ACTIVITIES.map((activityType, i) => ({
    $lookup: {
      from: UserActivities.collection.name,
      localField: '_id',
      foreignField: 'userId',
      pipeline: [
        { $match: { orgId: org, isDeleted: false, activityType } },
        { $sort: { createdAt: -1 as const } },
        { $limit: 1 },
        { $project: { _id: 0, createdAt: 1 } },
      ],
      as: `newest${i}`,
    },
  }));
  return Users.aggregate<{ _id: Types.ObjectId; at: Date }>([
    {
      $match: {
        orgId: org,
        isDeleted: { $ne: true },
        ...(q.ids && {
          _id: { $in: q.ids.map((id) => new Types.ObjectId(id)) },
        }),
      },
    },
    { $project: { _id: 1 } },
    ...newest,
    {
      $project: {
        at: {
          $max: {
            $concatArrays: newest.map((n) => `$${n.$lookup.as}.createdAt`),
          },
        },
      },
    },
    {
      $match: {
        at: {
          $ne: null,
          ...(q.range?.from && { $gte: q.range.from }),
          ...(q.range?.to && { $lt: q.range.to }),
        },
      },
    },
  ]);
}

export class MongoActivityRepository implements ActivityRepository {
  async record(entry: NewActivity, tx?: Tx): Promise<void> {
    const session = sessionOf(tx);
    if (session)
      await UserActivities.create([entry as unknown as IUserActivity], {
        session,
      });
    else await UserActivities.create(entry as unknown as IUserActivity);
  }

  async recordMany(entries: NewActivity[]): Promise<void> {
    await UserActivities.insertMany(entries);
  }

  async deleteForUser(orgId: string, userId: string): Promise<number> {
    const result = await UserActivities.deleteMany({
      orgId: { $eq: orgId },
      userId: { $eq: userId },
      $nor: [UNSETTLED],
    }).exec();
    return result.deletedCount;
  }

  async latestSessionEnding(
    userId: string,
    orgId: string,
  ): Promise<ActivityDto | null> {
    const row = await UserActivities.findOne({
      userId,
      orgId,
      isDeleted: false,
      activityType: { $in: [...SESSION_INVALIDATING_ACTIVITIES] },
    })
      .sort({ createdAt: -1, _id: -1 }) // sort by most recent first
      .lean()
      .exec();
    return row ? toPlain<ActivityDto>(row) : null;
  }

  async listSessionEndingSince(
    userIds: string[],
    since: Date,
  ): Promise<ActivityDto[]> {
    if (userIds.length === 0) return [];
    const rows = await UserActivities.find({
      userId: { $in: userIds },
      orgId: ambientOrgId(),
      isDeleted: false,
      activityType: { $in: [...SESSION_INVALIDATING_ACTIVITIES] },
      createdAt: { $gte: since },
    })
      .select('userId orgId activityType createdAt')
      .sort({ createdAt: -1, _id: -1 })
      .lean()
      .exec();
    return rows.map((r) => toPlain<ActivityDto>(r));
  }

  async listSessionEndingPage(
    orgId: string,
    since: Date,
    after: string | null,
    limit: number,
  ): Promise<SessionEndingPage> {
    if (
      !Types.ObjectId.isValid(orgId) ||
      (after !== null && !Types.ObjectId.isValid(after))
    ) {
      return { rows: [], next: null };
    }
    // This organisation's entries only, in person-id order through the org_session_ending_scan index (orgId, then userId, newest
    // first), so the read stops once the page holds `limit` people instead of working through every remaining match.
    const cursor = UserActivities.find({
      orgId: new Types.ObjectId(orgId),
      isDeleted: false,
      activityType: { $in: [...SESSION_INVALIDATING_ACTIVITIES] },
      createdAt: { $gte: since },
      userId:
        after === null ? { $ne: null } : { $gt: new Types.ObjectId(after) },
    })
      .select('userId activityType createdAt')
      .sort({ userId: 1, createdAt: -1, _id: -1 })
      .lean<
        Array<{ userId: Types.ObjectId; activityType: string; createdAt: Date }>
      >()
      .cursor();
    const rows: SessionEndingPage['rows'] = [];
    try {
      let last = '';
      for await (const r of cursor) {
        const person = String(r.userId);
        // the newest entry of a person comes first; the later ones of the same person are older
        if (person === last) continue;
        last = person;
        rows.push({
          userId: person,
          activityType: r.activityType,
          createdAt: r.createdAt,
        });
        if (rows.length === limit) break;
      }
    } finally {
      await cursor.close();
    }
    return {
      rows,
      next:
        rows.length === limit ? (rows[rows.length - 1]?.userId ?? null) : null,
    };
  }

  async lastActive(
    orgId: string,
    userIds: readonly string[],
  ): Promise<Array<{ userId: string; at: Date }>> {
    const ids = userIds.filter((id) => Types.ObjectId.isValid(id));
    if (ids.length === 0) return [];
    const rows = await lastActiveTimes(orgId, { ids });
    return rows.map((r) => ({ userId: String(r._id), at: r.at }));
  }

  async latestPasswordChange(
    userId: string,
    orgId: string,
  ): Promise<ActivityDto | null> {
    const row = await UserActivities.findOne({
      userId,
      orgId,
      isDeleted: false,
      activityType: userActivitiesType.PASSWORD_CHANGED,
    })
      .sort({ createdAt: -1, _id: -1 }) // sort by most recent first
      .lean()
      .exec();
    return row ? toPlain<ActivityDto>(row) : null;
  }

  async pageOlderThan(
    orgId: string | null,
    q: { cutoff: Date; after?: string; limit: number },
  ): Promise<ActivityAgeRow[]> {
    if (q.after !== undefined && !Types.ObjectId.isValid(q.after)) return [];
    const rows = await UserActivities.find({
      orgId: orgOf(orgId),
      createdAt: { $lt: q.cutoff },
      ...(q.after !== undefined
        ? { _id: { $gt: new Types.ObjectId(q.after) } }
        : {}),
    })
      .select('_id userId activityType isDeleted holdsDone')
      .sort({ _id: 1 })
      .limit(q.limit)
      .lean<
        Array<{
          _id: Types.ObjectId;
          userId?: Types.ObjectId;
          activityType: string;
          isDeleted?: boolean;
          holdsDone?: boolean;
        }>
      >()
      .exec();
    return rows.map((r) => ({
      id: String(r._id),
      ...(r.userId ? { userId: String(r.userId) } : {}),
      activityType: r.activityType,
      isDeleted: r.isDeleted === true,
      ...(isAccountChange(r.activityType) && !r.holdsDone
        ? { unsettled: true }
        : {}),
    }));
  }

  async newestLiveIds(
    orgId: string | null,
    keys: readonly ActivityKey[],
  ): Promise<string[]> {
    const ids: string[] = [];
    for (let i = 0; i < keys.length; i += KEEP_LOOKUPS_AT_ONCE) {
      const newest = await Promise.all(
        keys.slice(i, i + KEEP_LOOKUPS_AT_ONCE).map((k) => {
          const newest: Record<string, unknown> = {
            userId: k.userId,
            orgId: orgOf(orgId),
            isDeleted: false,
            activityType: k.activityType,
          };
          return UserActivities.findOne(newest)
            .sort({ createdAt: -1, _id: -1 })
            .select('_id')
            .lean<{ _id: Types.ObjectId } | null>()
            .exec();
        }),
      );
      for (const n of newest) if (n) ids.push(String(n._id));
    }
    return ids;
  }

  async deleteByIds(
    orgId: string | null,
    ids: readonly string[],
  ): Promise<number> {
    const valid = ids.filter((id) => Types.ObjectId.isValid(id));
    if (valid.length === 0) return 0;
    const { deletedCount } = await UserActivities.deleteMany({
      _id: { $in: valid.map((id) => new Types.ObjectId(id)) },
      orgId: orgOf(orgId),
    });
    return deletedCount;
  }

  async nextVanishedOrgId(after: string | null): Promise<string | null> {
    if (after !== null && !Types.ObjectId.isValid(after)) return null;
    let from = after === null ? null : new Types.ObjectId(after);
    // One indexed step per organisation the rows name (activity_org_retention_walk).
    for (;;) {
      const row = await UserActivities.findOne({
        orgId: from === null ? { $ne: null } : { $gt: from },
      })
        .sort({ orgId: 1 })
        .select('orgId')
        .lean<{ orgId?: Types.ObjectId }>()
        .exec();
      if (!row?.orgId) return null;
      if (!(await Org.exists({ _id: row.orgId }))) return String(row.orgId);
      from = row.orgId;
    }
  }

  async nextOrgWithChanges(after: string | null): Promise<string | null> {
    const row = await UserActivities.findOne({
      ...UNSETTLED,
      orgId:
        after === null ? { $ne: null } : { $gt: new Types.ObjectId(after) },
    })
      .sort({ orgId: 1 })
      .select('orgId')
      .lean<{ orgId: Types.ObjectId } | null>()
      .exec();
    return row ? String(row.orgId) : null;
  }

  async openChanges(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<AccountChange[]> {
    const rows = await UserActivities.find({
      ...UNSETTLED,
      orgId: new Types.ObjectId(orgId),
      ...(after ? { _id: { $gt: new Types.ObjectId(after) } } : {}),
    })
      .sort({ _id: 1 })
      .limit(limit)
      .select('userId activityType')
      // An older row may lack the account.
      .lean<
        {
          _id: Types.ObjectId;
          userId?: Types.ObjectId;
          activityType: string;
        }[]
      >()
      .exec();
    return rows.map((r) => ({
      id: String(r._id),
      ...(r.userId ? { userId: String(r.userId) } : {}),
      back:
        r.activityType === userActivitiesType.ACCOUNT_RESTORED ||
        r.activityType === userActivitiesType.ACCOUNT_ENABLED,
      at: r._id.getTimestamp(),
    }));
  }

  async noteChangesSettled(
    orgId: string,
    ids: readonly string[],
  ): Promise<void> {
    if (ids.length === 0) return;
    await UserActivities.updateMany(
      { _id: { $in: [...ids] }, orgId: new Types.ObjectId(orgId) },
      { $set: { holdsDone: true } },
      { timestamps: false },
    );
  }
}
