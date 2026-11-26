import { Types } from 'mongoose';
import {
  UserActivities,
  IUserActivity,
} from '../../../modules/auth/schema/userActivities.schema';
import {
  SESSION_INVALIDATING_ACTIVITIES,
  userActivitiesType,
  type UserActivityType,
} from '../../utils/userActivities.utils';
import { toPlain } from '../plain';
import type {
  ActivityDto,
  ActivityPurgeOptions,
  ActivityPurgePage,
  ActivityRepository,
  NewActivity,
} from './types';

// newest-row lookups of one page run this many at a time
const KEEP_LOOKUPS_AT_ONCE = 50;

interface PurgeRow {
  _id: Types.ObjectId;
  orgId?: Types.ObjectId;
  userId?: Types.ObjectId;
  activityType: UserActivityType;
  isDeleted?: boolean;
  createdAt: Date;
}

function readPosition(
  after: string | undefined,
): { at: Date; id: Types.ObjectId } | null {
  const m = /^(\d+):([0-9a-f]{24})$/.exec(after ?? '');
  return m ? { at: new Date(Number(m[1])), id: new Types.ObjectId(m[2]) } : null;
}

export class MongoActivityRepository implements ActivityRepository {
  async record(entry: NewActivity): Promise<void> {
    await UserActivities.create(entry as unknown as IUserActivity);
  }

  async recordMany(entries: NewActivity[]): Promise<void> {
    await UserActivities.insertMany(entries);
  }

  async deleteForUser(orgId: string, userId: string): Promise<number> {
    const result = await UserActivities.deleteMany({
      orgId: { $eq: orgId },
      userId: { $eq: userId },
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
    const rows = await UserActivities.find({
      userId: { $in: userIds },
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

  async purgeBatch(opts: ActivityPurgeOptions): Promise<ActivityPurgePage> {
    const filter: Record<string, unknown> = {
      createdAt: { $lt: opts.cutoff },
    };
    if (opts.orgId !== undefined) filter.orgId = new Types.ObjectId(opts.orgId);
    const pos = readPosition(opts.after);
    if (pos)
      filter.$or = [
        { createdAt: { $gt: pos.at } },
        { createdAt: pos.at, _id: { $gt: pos.id } },
      ];
    const page = await UserActivities.find(filter)
      .select('_id orgId userId activityType isDeleted createdAt')
      .sort({ createdAt: 1, _id: 1 })
      .limit(opts.limit)
      .lean<PurgeRow[]>()
      .exec();

    const pairs = new Map<string, PurgeRow>();
    for (const r of page)
      if (r.userId && !r.isDeleted)
        pairs.set(`${String(r.orgId)}|${String(r.userId)}|${r.activityType}`, r);
    const keep = new Set<string>();
    const lookups = [...pairs.values()];
    for (let i = 0; i < lookups.length; i += KEEP_LOOKUPS_AT_ONCE) {
      const newest = await Promise.all(
        lookups.slice(i, i + KEEP_LOOKUPS_AT_ONCE).map((r) =>
          UserActivities.findOne({
            userId: r.userId,
            orgId: r.orgId ?? null,
            isDeleted: false,
            activityType: r.activityType,
          })
            .sort({ createdAt: -1, _id: -1 })
            .select('_id')
            .lean<{ _id: Types.ObjectId } | null>()
            .exec(),
        ),
      );
      for (const n of newest) if (n) keep.add(String(n._id));
    }

    const doomed = page.filter((r) => !keep.has(String(r._id))).map((r) => r._id);
    if (!opts.dryRun && doomed.length > 0)
      await UserActivities.deleteMany({ _id: { $in: doomed } });
    const last = page[page.length - 1];
    return {
      scanned: page.length,
      deleted: doomed.length,
      kept: page.length - doomed.length,
      next:
        last && page.length >= opts.limit
          ? `${String(new Date(last.createdAt).getTime())}:${String(last._id)}`
          : null,
    };
  }
}
