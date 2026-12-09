import { Types } from 'mongoose';
import { Org } from '../../../modules/user_management/schema/org.schema';
import {
  UserActivities,
  IUserActivity,
} from '../../../modules/auth/schema/userActivities.schema';
import { MongoCredentialRepository } from '../credential/mongo';
import type { IdentityPort, PreOrgActivity } from './types';

export class MongoIdentityPort
  extends MongoCredentialRepository
  implements IdentityPort
{
  async oldestOrgId(): Promise<string | null> {
    const org = await Org.findOne({ isDeleted: { $ne: true } })
      .sort({ createdAt: 1, _id: 1 })
      .select('_id')
      .lean();
    return org ? String(org._id) : null;
  }

  async orgCount(liveOnly: boolean): Promise<number> {
    return Org.countDocuments(
      liveOnly
        ? { isDeleted: { $ne: true } }
        : { pendingCreate: { $ne: true } },
    );
  }

  async nextOrgId(
    after: string | null,
    includeDeleted: boolean,
  ): Promise<string | null> {
    if (after !== null && !Types.ObjectId.isValid(after)) return null;
    const org = await Org.findOne({
      ...(after !== null ? { _id: { $gt: new Types.ObjectId(after) } } : {}),
      ...(includeDeleted ? {} : { isDeleted: { $ne: true } }),
    })
      .sort({ _id: 1 })
      .select('_id')
      .lean();
    return org ? String(org._id) : null;
  }

  async orgsForSessionEnds(
    since: Date,
  ): Promise<Array<{ orgId: string; removedAt: Date | null }>> {
    // Removed organisations count from when they were removed (`deletedAt`, else the last change); an erased one is left out,
    // its records go with the erase.
    const rows = await Org.find(
      {
        pendingCreate: { $ne: true },
        $or: [
          { isDeleted: { $ne: true } },
          {
            isDeleted: true,
            'erase.erasedAt': { $exists: false },
            $or: [
              { deletedAt: { $gte: since } },
              { deletedAt: { $exists: false }, updatedAt: { $gte: since } },
            ],
          },
        ],
      },
      { _id: 1, isDeleted: 1, deletedAt: 1, updatedAt: 1 },
    )
      .lean<
        Array<{
          _id: unknown;
          isDeleted?: boolean;
          deletedAt?: Date;
          updatedAt?: Date;
        }>
      >()
      .exec();
    return rows.map((r) => {
      const at = r.deletedAt ?? r.updatedAt;
      return {
        orgId: String(r._id),
        removedAt: r.isDeleted === true && at instanceof Date ? at : null,
      };
    });
  }

  async recordPreOrgActivity(entry: PreOrgActivity): Promise<void> {
    await UserActivities.create(entry as unknown as IUserActivity);
  }
}
