import { randomUUID } from 'crypto';
import mongoose, {
  type AnyBulkWriteOperation,
  type UpdateQuery,
} from 'mongoose';
import {
  Users,
  type User,
} from '../../../modules/user_management/schema/users.schema';
import { UserGroups } from '../../../modules/user_management/schema/userGroup.schema';
import { Org } from '../../../modules/user_management/schema/org.schema';
import { UserCredentials } from '../../../modules/auth/schema/userCredentials.schema';
import { escapeRegExp } from '../../../utils/escape-regexp';
import {
  assertReservedEmailDomainBelongsToServiceAccount,
  assertServiceAccountRole,
} from '../../../modules/user_management/constants/service-account.constants';
import { asQueryFilter } from '../../utils/mongo-filter';
import { lastActiveTimes } from '../activity/mongo';
import { mapMongoError, sessionOf } from '../mongo';
import { ServiceUnavailableError } from '../../errors/http.errors';
import { UniqueConstraintError } from '../errors';
import { Logger } from '../../services/logger.service';
import { toPlain } from '../plain';
import type { Tx } from '../uow';
import { MongoUsedAddressRepository } from '../used-address/mongo';
import { BLANKS, normalisedAddress } from '../used-address/types';
import {
  HOLD_FULL,
  HOLD_UNCHECKED,
  type AccountToClose,
  type ChangedAccount,
  AddressHolder,
  decidedForAnother,
  holdAfterAddressChange,
  holdOf,
  newLife,
  withoutPushFields,
  type StoredHold,
  BACK_WITHOUT_CLOSING,
} from './push-hold';
import type {
  AdminLease,
  DirectoryQuery,
  MemberSummaryDto,
  UserAccountState,
  UserAuthSnapshot,
  UserDto,
  HeirProjectRole,
  UserPurgeState,
  UserFields,
  UserRepository,
  UserRoleSnapshot,
  UserRole,
  UserWithGroupsDto,
} from './types';
import { ADMIN_LEASE_BUSY_MESSAGE } from './types';

const oid = (id: string): mongoose.Types.ObjectId =>
  new mongoose.Types.ObjectId(id);

/** Queries leave the hold out (`select: false`); a row just written still carries it. */
const withOpenRestore = (row: unknown): UserDto =>
  withoutPushFields(toPlain<UserDto & Record<string, unknown>>(row));
const dto = (row: unknown): UserDto => {
  const user = row ? withOpenRestore(row) : toPlain<UserDto | null>(row);
  // An open restore is for `withOpenRestore` only: these rows are also what the API answers.
  if (user?.purge && !user.isDeleted) delete user.purge;
  return user as UserDto;
};

const usedAddresses = new MongoUsedAddressRepository();
// a string: the source of a RegExp writes some of these as escapes the server does not read
const BLANK_AROUND = { $regex: `^[${BLANKS}]|[${BLANKS}]$` };

/** The stored values a change of the hold is decided on, and a filter that matches only while they are still stored. */
interface HoldRow {
  _id: mongoose.Types.ObjectId;
  orgId: mongoose.Types.ObjectId;
  /** Missing on some old rows. */
  email?: string;
  kind?: string;
  pushHold?: string;
  /** The address the hold was decided for; see `holdOf`. */
  pushAddress?: string;
  /** Moves with every change of the address: one that went away and came back is not the address that was looked up. */
  updatedAt?: Date;
}
// `$literal`: an address may start with `$`, which would name a field here
const storedAs = (field: string, value: unknown): Record<string, unknown> => ({
  $eq: [{ $ifNull: [`$${field}`, null] }, { $literal: value ?? null }],
});
const unchangedSince = (row: HoldRow): Record<string, unknown> => ({
  // compared as stored: a filter on `email` would be put in lower case first
  $expr: {
    $and: [
      storedAs('email', row.email),
      storedAs('pushHold', row.pushHold),
      storedAs('pushAddress', row.pushAddress),
      storedAs('updatedAt', row.updatedAt),
    ],
  },
});
/** One account's change of its hold, made only while everything it was decided on is still stored. */
const holdWrite = (
  orgId: string,
  row: HoldRow,
  state: Record<string, unknown>,
  hold: StoredHold,
  more: Record<string, unknown> = {},
): AnyBulkWriteOperation<User> => ({
  updateOne: {
    filter: { $and: [{ _id: row._id, orgId }, state, unchangedSince(row)] },
    update: {
      $set: {
        ...(row.email ? { pushAddress: row.email.toLowerCase() } : {}),
        ...(hold ? { pushHold: hold } : {}),
        ...more,
      },
      ...(hold ? {} : { $unset: { pushHold: '' } }),
    },
    timestamps: false,
  },
});
/** What the pass over an older release's writes reads as well. */
interface LivedRow extends HoldRow {
  isDeleted?: boolean;
  isDisabled?: boolean;
  pushLife?: string;
  pushClosedLife?: string;
}
const sameAddress = (a?: string, b?: string): boolean =>
  a?.toLowerCase() === b?.toLowerCase();
/** Its address, and the one it had when an older release changed it: that release noted nothing. */
const addressesOf = (row: HoldRow): string[] => [
  ...new Set([row.email, row.pushAddress].filter((a) => a !== undefined)),
];
const holdFieldsOf = (row: HoldRow): Record<string, unknown> => ({
  email: row.email,
  kind: row.kind,
  pushHold: row.pushHold,
  pushAddress: row.pushAddress,
});
const isPerson = (row: { kind?: string }): boolean => row.kind !== 'service';

/**
 * These queries answer "who administers this organisation", and both callers
 * mean people by it: one notifies administrators, the other refuses to demote
 * the last one. A service account cannot hold the admin role -- the schema
 * refuses it -- but a row written straight to the database could, and counting
 * it would let the last person who can sign in be demoted.
 *
 * `$ne` rather than a match on 'human', because records created before `kind`
 * existed have no value there at all.
 */
const NOT_A_SERVICE_ACCOUNT = { kind: { $ne: 'service' } } as const;

const HOLD_FIELDS = 'orgId email kind updatedAt +pushHold +pushAddress';

const SWITCHED_OFF = { $or: [{ isDeleted: true }, { isDisabled: true }] };
const SWITCHED_ON = { isDeleted: { $ne: true }, isDisabled: { $ne: true } };

/** Accounts looked up in one go by `settleOlderWrites`. */
const SETTLE_BATCH = 500;

/** The graph was closed for the life the account left; also an account that never left one. */
const LIFE_CLOSED = {
  $expr: {
    $eq: [
      { $ifNull: ['$pushClosedLife', null] },
      { $ifNull: ['$pushLife', null] },
    ],
  },
};

/** Who the people picker may offer: never another org's, removed, disabled or service users. */
const activeMembersOf = (orgId: string) =>
  ({
    orgId: oid(orgId),
    isDeleted: false,
    isDisabled: { $ne: true },
    kind: { $in: ['human', null] },
  }) as const;

const DIRECTORY_FIELDS =
  'fullName firstName middleName lastName email kind isDisabled';

/**
 * How long a standalone-Mongo admin-role lease lasts, and how long a change waits for
 * a held one before answering busy. Read at call time, so tests can shorten them.
 */
export const adminLeaseTiming = { leaseMs: 30_000, waitMs: 5_000 };

const ACCOUNT_BUSY_MESSAGE =
  'Another change to this account is in progress. Try again in a moment.';

/** Takes the lease when it is free or expired; expiry is judged by the server's clock. */
const tryTakeAdminLease = async (
  orgId: string,
  holder: string,
): Promise<boolean> =>
  !!(await Org.findOneAndUpdate(
    // A missing `until` sorts below any date, so a free lease matches too.
    {
      _id: orgId,
      isDeleted: { $ne: true },
      $expr: { $lt: ['$adminRoleLease.until', '$$NOW'] },
    },
    [
      {
        $set: {
          adminRoleLease: {
            holder,
            until: { $add: ['$$NOW', adminLeaseTiming.leaseMs] },
          },
        },
      },
    ],
    { projection: { _id: 1 }, lean: true, updatePipeline: true },
  ));

/** True once taken; false when the organisation is gone (nothing left to serialise). */
const takeAdminLease = async (
  orgId: string,
  holder: string,
): Promise<boolean> => {
  const deadline = Date.now() + adminLeaseTiming.waitMs;
  let pauseMs = 25;
  for (;;) {
    if (await tryTakeAdminLease(orgId, holder)) return true;
    if (!(await Org.exists({ _id: orgId, isDeleted: { $ne: true } }))) {
      return false;
    }
    if (Date.now() >= deadline) {
      throw new ServiceUnavailableError(ADMIN_LEASE_BUSY_MESSAGE, {
        retryAfter: '5',
      });
    }
    await new Promise((resolve) =>
      setTimeout(resolve, pauseMs * (0.8 + Math.random() * 0.4)),
    );
    pauseMs = Math.min(pauseMs * 2, 200);
  }
};

/** True, and renewed for a full term, while `holder` still holds the lease by the server's clock. */
const renewAdminLease = async (
  orgId: string,
  holder: string,
): Promise<boolean> =>
  !!(await Org.findOneAndUpdate(
    {
      _id: orgId,
      'adminRoleLease.holder': holder,
      $expr: { $gt: ['$adminRoleLease.until', '$$NOW'] },
    },
    [
      {
        $set: {
          'adminRoleLease.until': {
            $add: ['$$NOW', adminLeaseTiming.leaseMs],
          },
        },
      },
    ],
    { projection: { _id: 1 }, lean: true, updatePipeline: true },
  ));

/** Gives back only our own lease; a lease that expired under us was the overrun to report. */
const releaseAdminLease = async (
  orgId: string,
  holder: string,
): Promise<void> => {
  try {
    const { matchedCount } = await Org.updateOne(
      { _id: orgId, 'adminRoleLease.holder': holder },
      { $unset: { adminRoleLease: 1 } },
    );
    if (matchedCount === 0) {
      Logger.getInstance().warn(
        'Admin-role lease expired before the change finished; another admin change may have overlapped it',
        { orgId },
      );
    }
  } catch (error) {
    // The change itself is done or failed already; an unreleased lease expires on its own.
    Logger.getInstance().warn(
      'Admin-role lease could not be released; it will expire',
      {
        orgId,
        error: error instanceof Error ? error.message : String(error),
      },
    );
  }
};

export class MongoUserRepository implements UserRepository {
  async getLive(orgId: string, id: string): Promise<UserDto | null> {
    const row = await Users.findOne({ _id: id, orgId, isDeleted: false })
      .lean()
      .exec();
    return row ? dto(row) : null;
  }

  async getForEdit(orgId: string, id: string): Promise<UserDto | null> {
    const row = await Users.findOne({ orgId, _id: id, isDeleted: false });
    return row ? withOpenRestore(row) : null;
  }

  async getEmail(
    orgId: string,
    id: string,
  ): Promise<Pick<UserDto, 'email'> | null> {
    const row = await Users.findOne({ _id: id, orgId, isDeleted: false })
      .select('email')
      .lean()
      .exec();
    return row ? toPlain<Pick<UserDto, 'email'>>(row) : null;
  }

  async getAny(orgId: string, id: string): Promise<UserDto | null> {
    const row = await Users.findOne({ orgId, _id: id });
    return row ? withOpenRestore(row) : null;
  }

  async getLiveById(id: string): Promise<UserDto | null> {
    const row = await Users.findOne({ _id: id, isDeleted: false })
      .lean()
      .exec();
    return row ? dto(row) : null;
  }

  async getAccountState(id: string): Promise<UserAccountState | null> {
    const row = await Users.findOne({ _id: id, isDeleted: false })
      .select('-_id kind role isDisabled')
      .lean()
      .exec();
    return row ? toPlain<UserAccountState>(row) : null;
  }

  async getAuthSnapshot(
    orgId: string,
    id: string,
  ): Promise<UserAuthSnapshot | null> {
    const row = await Users.findOne({ _id: id, orgId, isDeleted: false })
      .select('email fullName role isDisabled kind')
      .lean()
      .exec();
    return row ? toPlain<UserAuthSnapshot>(row) : null;
  }

  async getRoleSnapshot(
    orgId: string,
    id: string,
  ): Promise<UserRoleSnapshot | null> {
    const row = await Users.findOne({
      _id: id,
      orgId,
      isDeleted: { $ne: true },
    })
      .select('-_id role kind')
      .lean();
    return row ? toPlain<UserRoleSnapshot>(row) : null;
  }

  async getByEmail(email: string): Promise<UserDto | null> {
    const row = await Users.findOne({ email }).exec();
    return row ? dto(row) : null;
  }

  async getLiveFields<K extends keyof UserDto>(
    orgId: string,
    id: string,
    fields: K[],
    opts: { serviceOnly?: boolean; strict?: boolean } = {},
  ): Promise<Pick<UserDto, K> | null> {
    const row = await Users.findOne({
      _id: opts.strict ? { $eq: id } : id,
      orgId: opts.strict ? { $eq: orgId } : orgId,
      ...(opts.serviceOnly ? { kind: 'service' } : {}),
      isDeleted: false,
    })
      .select(fields.join(' '))
      .lean()
      .exec();
    return row ? toPlain<Pick<UserDto, K>>(row) : null;
  }

  async getByIdOrEmail<K extends keyof UserDto>(
    orgId: string,
    key: { id: string } | { email: string },
    fields: K[],
  ): Promise<Pick<UserDto, K> | null> {
    const query =
      'id' in key
        ? { _id: { $eq: key.id }, orgId: { $eq: orgId } }
        : { email: { $eq: key.email }, orgId: { $eq: orgId } };
    const row = await Users.findOne(query)
      .select(fields.join(' '))
      .lean()
      .exec();
    return row ? toPlain<Pick<UserDto, K>>(row) : null;
  }

  async listSignInEligible(
    orgId: string,
  ): Promise<Array<Pick<UserDto, '_id' | 'fullName' | 'email'>>> {
    const rows = await Users.find({
      orgId,
      isDeleted: { $ne: true },
      hasLoggedIn: true,
      isDisabled: { $ne: true },
      kind: { $ne: 'service' },
    })
      .select('_id fullName email')
      .lean();
    return rows.map((r) =>
      toPlain<Pick<UserDto, '_id' | 'fullName' | 'email'>>(r),
    );
  }

  async listLiveByEmail<K extends keyof UserDto>(
    email: string,
    fields: K[],
    orgId?: string,
  ): Promise<Array<Pick<UserDto, K>>> {
    const rows = await Users.find({
      email,
      isDeleted: false,
      ...(orgId ? { orgId } : {}),
    })
      .select(fields.join(' '))
      .lean()
      .exec();
    return rows.map((r) => toPlain<Pick<UserDto, K>>(r));
  }

  async findActiveByEmail(
    email: string,
  ): Promise<{ _id: string; orgId: string; email: string } | null> {
    const row = await Users.findOne({ email, isDeleted: { $ne: true } })
      .select('_id orgId email')
      .lean()
      .exec();
    return row
      ? toPlain<{ _id: string; orgId: string; email: string }>(row)
      : null;
  }

  async listLiveMembershipsByEmail(
    email: string,
  ): Promise<Array<{ _id: string; orgId: string }>> {
    const rows = await Users.find({ email, isDeleted: false })
      .select('_id orgId')
      .lean()
      .exec();
    return rows.map((r) => toPlain<{ _id: string; orgId: string }>(r));
  }

  async listLiveFieldsByIds<K extends keyof UserDto>(
    ids: string[],
    fields: K[],
  ): Promise<Array<Pick<UserDto, K>>> {
    const rows = await Users.find({ _id: { $in: ids }, isDeleted: false })
      .select(fields.join(' '))
      .lean()
      .exec();
    return rows.map((r) => toPlain<Pick<UserDto, K>>(r));
  }

  async listFieldsByIds<K extends keyof UserDto>(
    ids: string[],
    fields: K[],
  ): Promise<Array<Pick<UserDto, K>>> {
    const rows = await Users.find({ _id: { $in: ids } })
      .select(fields.join(' '))
      .lean()
      .exec();
    return rows.map((r) => toPlain<Pick<UserDto, K>>(r));
  }

  async getOldestId(orgId: string): Promise<string | null> {
    const row = await Users.findOne({
      orgId,
      isDeleted: { $ne: true },
    })
      .sort({ createdAt: 1, _id: 1 })
      .select('_id')
      .lean();
    return row?._id ? String(row._id) : null;
  }

  async getAnyById(id: string): Promise<UserDto | null> {
    const row = await Users.findById(id);
    return row ? dto(row) : null;
  }

  async getLiveByEmail(orgId: string, email: string): Promise<UserDto | null> {
    const row = await Users.findOne({ email, orgId, isDeleted: false });
    return row ? dto(row) : null;
  }

  async getContact(
    id: string,
  ): Promise<Pick<UserDto, '_id' | 'fullName' | 'email'> | null> {
    const row = await Users.findById(id).select('fullName email').lean();
    return row
      ? toPlain<Pick<UserDto, '_id' | 'fullName' | 'email'>>(row)
      : null;
  }

  async listNamesByIds(
    orgId: string,
    ids: string[],
  ): Promise<MemberSummaryDto[]> {
    const rows = await Users.find({
      orgId: oid(orgId),
      isDeleted: false,
      _id: { $in: ids.map(oid) },
    })
      .select('fullName firstName lastName email')
      .lean()
      .exec();
    return rows.map((r) => toPlain<MemberSummaryDto>(r));
  }

  async listLiveByIds(orgId: string, ids: string[]): Promise<UserDto[]> {
    const rows = await Users.find({
      orgId,
      isDeleted: false,
      _id: { $in: ids.map((id) => new mongoose.mongo.ObjectId(id)) },
    })
      .lean()
      .exec();
    return rows.map(dto);
  }

  async searchActiveMembers(
    orgId: string,
    tokens: string[],
    q: { tier: 0 | 1 | 2; excludeIds: string[]; limit: number },
  ): Promise<UserDto[]> {
    if (tokens.length === 0 || q.limit <= 0) return [];
    const prefix = (t: string): RegExp =>
      new RegExp(`^${escapeRegExp(t)}`, 'i');
    const first = prefix(tokens[0] as string);
    const tier = [
      { $or: [{ firstName: first }, { fullName: first }] },
      {
        $or: [
          { middleName: first },
          { lastName: first },
          {
            fullName: new RegExp(
              `\\s${escapeRegExp(tokens[0] as string)}`,
              'i',
            ),
          },
        ],
      },
      {},
    ][q.tier];
    const rows = await Users.find({
      ...activeMembersOf(orgId),
      $and: tokens.map((t) => ({
        $or: [
          { firstName: prefix(t) },
          { middleName: prefix(t) },
          { lastName: prefix(t) },
          { email: prefix(t) },
          { fullName: new RegExp(`(^|\\s)${escapeRegExp(t)}`, 'i') },
        ],
      })),
      ...tier,
      ...(q.excludeIds.length > 0 && { _id: { $nin: q.excludeIds.map(oid) } }),
    })
      .select(DIRECTORY_FIELDS)
      .sort({ fullName: 1, _id: 1 })
      .limit(q.limit)
      .lean()
      .exec();
    return rows.map(dto);
  }

  async listNamedActiveMembers(
    orgId: string,
    limit: number,
    excludeIds: string[],
  ): Promise<UserDto[]> {
    if (limit <= 0) return [];
    const rows = await Users.find({
      ...activeMembersOf(orgId),
      // `$gt: ''` matches non-empty strings only, as a range on the org's name index.
      hasLoggedIn: { $ne: false },
      fullName: { $gt: '' },
      ...(excludeIds.length > 0 && { _id: { $nin: excludeIds.map(oid) } }),
    })
      .select(DIRECTORY_FIELDS)
      .sort({ fullName: 1, _id: 1 })
      .limit(limit)
      .lean()
      .exec();
    return rows.map(dto);
  }

  async listAllLive(orgId: string): Promise<UserDto[]> {
    const rows = await Users.find({ orgId, isDeleted: false });
    return rows.map(dto);
  }

  async listIdsInOrg(orgId: string): Promise<string[]> {
    const rows = await Users.find({ orgId }, { _id: 1 }).lean().exec();
    return rows.map((r) => String(r._id));
  }

  async listSummariesByIds(
    orgId: string,
    ids: string[],
  ): Promise<
    Array<Pick<UserDto, '_id' | 'hasLoggedIn' | 'fullName' | 'role'>>
  > {
    const rows = await Users.find({
      _id: { $in: ids },
      orgId: oid(orgId),
    })
      .select('_id hasLoggedIn fullName role')
      .lean()
      .exec();
    return rows.map((r) => toPlain<UserDto>(r));
  }

  async listDirectory(
    orgId: string,
    q: DirectoryQuery,
  ): Promise<{ rows: UserDto[]; total: number }> {
    const orgIdObj = oid(orgId);
    const filter: Record<string, unknown> = {
      orgId: orgIdObj,
      isDeleted: { $ne: true },
    };

    if (!q.includeServiceAccounts) {
      filter.kind = { $ne: 'service' };
    }

    if (q.search !== undefined && q.search !== '') {
      const searchRegex = { $regex: escapeRegExp(q.search), $options: 'i' };
      filter.$or = [{ fullName: searchRegex }, { email: searchRegex }];
    }

    const hasLoggedInFilter = q.hasLoggedIn !== undefined;
    const isBlockedFilter = q.blocked !== undefined;

    // Status conditions of which one is enough.
    const anyOf: Record<string, unknown>[] = [];
    if (isBlockedFilter) {
      // Resolve blocked user IDs once and apply blocked/non-blocked constraint.
      const blockedCreds = await UserCredentials.find({
        orgId,
        isBlocked: true,
        isDeleted: false,
      })
        .select('userId')
        .lean()
        .exec();
      const blockedIds = blockedCreds.flatMap((c) =>
        c.userId === null || c.userId === undefined || c.userId === ''
          ? []
          : [new mongoose.Types.ObjectId(c.userId)],
      );

      if (q.blocked) {
        if (hasLoggedInFilter) {
          anyOf.push({ hasLoggedIn: q.hasLoggedIn });
        }
        // Always include the blocked constraint when blocked is asked for; an
        // empty $in correctly matches nothing so "Blocked" with zero blocked
        // users returns an empty list rather than the entire org.
        anyOf.push({ _id: { $in: blockedIds } });
      } else if (q.disabled === true) {
        anyOf.push({
          ...(hasLoggedInFilter && { hasLoggedIn: q.hasLoggedIn }),
          _id: { $nin: blockedIds },
        });
      } else {
        if (hasLoggedInFilter) {
          filter.hasLoggedIn = q.hasLoggedIn;
        }
        if (blockedIds.length > 0) {
          filter._id = { ...(filter._id as object), $nin: blockedIds };
        }
      }
    } else if (hasLoggedInFilter) {
      if (q.disabled === true) anyOf.push({ hasLoggedIn: q.hasLoggedIn });
      else filter.hasLoggedIn = q.hasLoggedIn;
    }
    if (q.disabled === true) anyOf.push({ isDisabled: true });
    else if (q.disabled === false) filter.isDisabled = { $ne: true };

    if (anyOf.length > 0) {
      // Merge with any existing $or (search) using $and
      if (filter.$or !== undefined) {
        filter.$and = [{ $or: filter.$or }, { $or: anyOf }];
        delete filter.$or;
      } else {
        filter.$or = anyOf;
      }
    }

    // Restrict to people in any of the given groups.
    if (q.groupIds !== undefined && q.groupIds.length > 0) {
      const groups = await UserGroups.find({
        _id: { $in: q.groupIds.map((id) => new mongoose.Types.ObjectId(id)) },
        orgId: orgIdObj,
        isDeleted: false,
      })
        .select('users')
        .lean()
        .exec();
      const userIdsInGroups = groups.flatMap((g) =>
        g.users.map((u) => new mongoose.Types.ObjectId(u.toString())),
      );
      filter._id = { ...(filter._id as object), $in: userIdsInGroups };
    }

    const joined = q.createdAt;
    if (joined?.from !== undefined || joined?.to !== undefined) {
      filter.createdAt = {
        ...(joined.from !== undefined && { $gte: joined.from }),
        ...(joined.to !== undefined && { $lt: joined.to }),
      };
    }

    if (q.lastActive?.from !== undefined || q.lastActive?.to !== undefined) {
      const active = await lastActiveTimes(orgId, { range: q.lastActive });
      filter.$and = [
        ...((filter.$and as object[] | undefined) ?? []),
        { _id: { $in: active.map((a) => a._id) } },
      ];
    }

    const [rows, total] = await Promise.all([
      Users.find(filter)
        .sort({ fullName: 1, _id: 1 })
        .skip(q.skip)
        .limit(q.limit)
        .lean()
        .exec(),
      Users.countDocuments(filter),
    ]);
    return { rows: rows.map(dto), total };
  }

  async listWithGroups(
    orgId: string,
    opts: { includeServiceAccounts?: boolean } = {},
  ): Promise<UserWithGroupsDto[]> {
    const orgIdObj = oid(orgId);
    const users = await Users.aggregate([
      {
        $match: {
          orgId: orgIdObj, // Only include users from the same org
          isDeleted: false, // Exclude deleted users
          ...(opts.includeServiceAccounts === true
            ? {}
            : NOT_A_SERVICE_ACCOUNT),
        },
      },
      {
        $lookup: {
          from: 'userGroups', // Collection name for user groups
          localField: '_id', // Field in appusers collection
          foreignField: 'users', // Field in appuserGroups collection (array of user IDs)
          as: 'groups', // Resulting array of groups for each user
        },
      },
      {
        $addFields: {
          // Filter groups array to keep only non-deleted groups from same org
          groups: {
            $filter: {
              input: '$groups',
              as: 'group',
              cond: {
                $and: [
                  { $eq: ['$$group.orgId', orgIdObj] },
                  { $ne: ['$$group.isDeleted', true] },
                ],
              },
            },
          },
        },
      },
      {
        $project: {
          _id: 1,
          userId: 1,
          orgId: 1,
          fullName: 1,
          hasLoggedIn: 1,
          groups: {
            $map: {
              input: '$groups',
              as: 'group',
              in: {
                name: '$$group.name',
                type: '$$group.type',
              },
            },
          },
        },
      },
    ]);
    return users.map((u) => toPlain<UserWithGroupsDto>(u));
  }

  async listMembersPage(
    orgId: string,
    ids: string[],
    q: {
      search?: string;
      skip: number;
      limit: number;
      includeServiceAccounts?: boolean;
    },
  ): Promise<{ rows: MemberSummaryDto[]; total: number }> {
    const userFilter: Record<string, unknown> = {
      _id: { $in: ids },
      orgId,
      isDeleted: { $ne: true },
      ...(q.includeServiceAccounts === true ? {} : NOT_A_SERVICE_ACCOUNT),
    };
    if (q.search !== undefined && q.search !== '') {
      const escaped = escapeRegExp(q.search);
      userFilter.$or = [
        { fullName: { $regex: escaped, $options: 'i' } },
        { email: { $regex: escaped, $options: 'i' } },
      ];
    }
    const [rows, total] = await Promise.all([
      Users.find(userFilter)
        .select('fullName firstName lastName email')
        .skip(q.skip)
        .limit(q.limit)
        .lean()
        .exec(),
      Users.countDocuments(userFilter),
    ]);
    return { rows: rows.map((r) => toPlain<MemberSummaryDto>(r)), total };
  }

  async listByEmails(orgId: string, emails: string[]): Promise<UserDto[]> {
    const rows = await Users.find({ email: { $in: emails }, orgId });
    return rows.map(withOpenRestore);
  }

  async serviceAccountIdsAmong(
    orgId: string,
    ids: string[],
  ): Promise<string[]> {
    if (ids.length === 0) return [];
    const rows = await Users.find({
      orgId,
      _id: { $in: ids },
      kind: 'service',
    })
      .select('_id')
      .lean()
      .exec();
    return (
      rows as Array<{ _id?: { toString(): string } | null } | null>
    ).flatMap((r) => (r?._id == null ? [] : [r._id.toString()]));
  }

  async listAdminIds(orgId: string): Promise<string[]> {
    const rows = await Users.find({
      orgId,
      role: 'admin',
      isDeleted: { $ne: true },
      ...NOT_A_SERVICE_ACCOUNT,
    })
      .select('_id')
      .lean();
    return (
      rows as Array<{ _id?: { toString(): string } | null } | null>
    ).flatMap((r) => (r?._id == null ? [] : [r._id.toString()]));
  }

  async listServiceAccounts(orgId: string): Promise<UserDto[]> {
    const rows = await Users.find({
      orgId,
      kind: 'service',
      isDeleted: false,
    })
      .sort({ createdAt: -1, _id: -1 })
      .exec();
    return rows.map(dto);
  }

  async getServiceAccount(orgId: string, id: string): Promise<UserDto | null> {
    const row = await Users.findOne({
      _id: id,
      orgId,
      kind: 'service',
      isDeleted: false,
    }).exec();
    return row ? dto(row) : null;
  }

  async countActiveAdmins(orgId: string, tx?: Tx): Promise<number> {
    const query = Users.countDocuments({
      orgId,
      role: 'admin',
      isDeleted: { $ne: true },
      ...NOT_A_SERVICE_ACCOUNT,
    });
    const session = sessionOf(tx);
    return session ? query.session(session) : query;
  }

  async countLive(
    orgId: string,
    withServiceAccounts: boolean,
  ): Promise<number> {
    return Users.countDocuments({
      orgId,
      isDeleted: { $ne: true },
      ...(withServiceAccounts ? {} : NOT_A_SERVICE_ACCOUNT),
    });
  }

  async existsLiveEmail(email: string): Promise<boolean> {
    return !!(await Users.findOne({ email, isDeleted: false }));
  }

  async emailTakenByOther(
    orgId: string,
    email: string,
    exceptId: string,
  ): Promise<boolean> {
    return !!(await Users.findOne({
      email,
      _id: { $ne: exceptId },
      orgId,
      isDeleted: false,
    }));
  }

  async emailTakenElsewhere(email: string, exceptId: string): Promise<boolean> {
    return !!(await Users.findOne({ email, _id: { $ne: exceptId } }));
  }

  async hasRemovedAccount(orgId: string, email: string): Promise<boolean> {
    return !!(await Users.findOne({ email, orgId, isDeleted: true }));
  }

  async create(orgId: string, fields: UserFields, tx?: Tx): Promise<UserDto> {
    const session = sessionOf(tx);
    const user = new Users({
      ...withoutPushFields(fields),
      ...(isPerson(fields)
        ? { pushHold: HOLD_UNCHECKED, pushAddress: fields.email }
        : {}),
      orgId,
    });
    try {
      if (session) await user.save({ session });
      else await user.save();
    } catch (error) {
      throw mapMongoError(error);
    }
    await this.settleAfterWrite(orgId, [String(user._id)], tx);
    return dto(user);
  }

  async createMany(
    orgId: string,
    rows: UserFields[],
    tx?: Tx,
  ): Promise<UserDto[]> {
    // Outside a transaction `create` saves each row on its own, so a row the
    // schema hook refuses fails after the others are stored. PostgreSQL writes
    // the batch in one transaction; checking every row first gives the same
    // all-or-nothing answer.
    for (const r of rows) {
      const kind = typeof r.kind === 'string' ? r.kind : 'human';
      assertServiceAccountRole(
        kind,
        typeof r.role === 'string' ? r.role : undefined,
      );
      assertReservedEmailDomainBelongsToServiceAccount(
        kind,
        typeof r.email === 'string' ? r.email.toLowerCase().trim() : undefined,
      );
    }
    const session = sessionOf(tx);
    const docs = rows.map((r) => ({
      _id: new mongoose.Types.ObjectId(),
      ...withoutPushFields(r),
      ...(isPerson(r)
        ? { pushHold: HOLD_UNCHECKED, pushAddress: r.email }
        : {}),
      orgId,
    }));
    try {
      // One after the other: a transaction's session takes no parallel saves,
      // and without one nothing is still being written when a row is refused.
      const created = await Users.create(docs, { session, ordered: true });
      await this.settleAfterWrite(
        orgId,
        created.map((u) => String(u._id)),
        tx,
      );
      return created.map(dto);
    } catch (error) {
      const mapped = mapMongoError(error);
      // An address was taken meanwhile: none of the batch stays, as above.
      if (!session && mapped instanceof UniqueConstraintError) {
        await Users.deleteMany({ _id: { $in: docs.map((d) => d._id) } });
      }
      throw mapped;
    }
  }

  private holdRow(
    filter: Record<string, unknown>,
    tx?: Tx,
  ): Promise<HoldRow | null> {
    return Users.findOne(asQueryFilter<User>(filter), HOLD_FIELDS, {
      session: sessionOf(tx),
    })
      .lean<HoldRow | null>()
      .exec();
  }

  /** The lookup of rows just written: it runs after the write, so whoever freed the address first is seen. */
  private async settleAfterWrite(
    orgId: string,
    ids: string[],
    tx?: Tx,
  ): Promise<void> {
    try {
      await this.settleHolds(orgId, ids, tx);
    } catch (error) {
      if (sessionOf(tx)) throw mapMongoError(error);
      // The write is done and stands; `unchecked` counts as held until the address is looked up.
      Logger.getInstance().warn(
        'user.hold_not_settled: an address could not be looked up; the account stays on hold',
        {
          orgId,
          accounts: ids.length,
          error: error instanceof Error ? error.message : String(error),
        },
      );
    }
  }

  async settleHolds(orgId: string, ids: string[], tx?: Tx): Promise<void> {
    if (ids.length === 0) return;
    const session = sessionOf(tx);
    const rows = (
      await Users.find(
        {
          _id: { $in: ids },
          orgId,
          ...SWITCHED_ON,
          ...NOT_A_SERVICE_ACCOUNT,
        },
        HOLD_FIELDS,
        { session },
      ).lean<HoldRow[]>()
    ).map((row) => ({ row, hold: holdOf(holdFieldsOf(row)) }));
    const moved = rows.filter(
      ({ row }) => row.pushAddress && !sameAddress(row.pushAddress, row.email),
    );
    // The addresses that an older release changed, before the accounts are written: whoever looks one up next finds it.
    await usedAddresses.note(
      orgId,
      moved.map(({ row }) => row.pushAddress as string),
      tx,
    );
    const unchecked = rows.filter(({ hold }) => hold === HOLD_UNCHECKED);
    const asked = unchecked.flatMap(({ row }) => row.email ?? []);
    const used = new Set([
      ...(await usedAddresses.usedAmong(
        orgId,
        asked,
        tx,
        new Map(
          unchecked.map(({ row }) => [
            normalisedAddress(row.email ?? ''),
            String(row._id),
          ]),
        ),
      )),
      ...(await this.givenUpAmong(orgId, asked, tx)),
    ]);
    const isUsed = (row: HoldRow): boolean =>
      used.has(normalisedAddress(row.email ?? ''));
    const writes = rows.flatMap(({ row, hold }) => {
      if (hold === HOLD_UNCHECKED)
        return [
          holdWrite(orgId, row, SWITCHED_ON, isUsed(row) ? HOLD_FULL : null),
        ];
      return decidedForAnother(holdFieldsOf(row))
        ? [holdWrite(orgId, row, SWITCHED_ON, hold)]
        : [];
    });
    // What changed meanwhile is left to whoever changed it, or to the next pass.
    if (writes.length > 0)
      // session-end-writes: it writes a hold and never switches an account off
      await Users.bulkWrite(writes, { session, ordered: false });
  }

  /** Addresses that a removed account still has, or that an older release took from one: nobody has noted them yet. */
  async givenUpAmong(
    orgId: string,
    addresses: string[],
    tx?: Tx,
  ): Promise<string[]> {
    if (addresses.length === 0) return [];
    const asked = [...new Set(addresses.map(normalisedAddress))];
    const rows: LivedRow[] = [];
    // One query each: in one `$or` the server reads the addresses of every organisation for the second.
    for (const where of [
      {
        $or: [
          { email: { $in: asked }, isDeleted: true },
          { pushAddress: { $in: asked } },
        ],
      },
      { email: BLANK_AROUND, isDeleted: true },
      { pushAddress: BLANK_AROUND },
    ])
      rows.push(
        ...(await Users.find(
          { orgId, ...where, ...NOT_A_SERVICE_ACCOUNT },
          'email isDeleted +pushAddress',
          { session: sessionOf(tx) },
        ).lean<LivedRow[]>()),
      );
    return asked.filter((address) =>
      rows.some(
        (row) =>
          (row.isDeleted === true &&
            normalisedAddress(row.email ?? '') === address) ||
          (normalisedAddress(row.pushAddress ?? '') === address &&
            !sameAddress(row.email, row.pushAddress)),
      ),
    );
  }

  /**
   * What an older release left without its hold, for one organisation. Accounts it removed or switched off: on hold with a life
   * to close, and the address noted. Accounts it made or gave another address: looked up. Repeatable; the first run also writes the
   * address of every account that was there before holds were stored. Returns how many accounts it looked at.
   */
  async settleOlderWrites(orgId: string): Promise<number> {
    const rows = Users.find(
      {
        orgId,
        ...NOT_A_SERVICE_ACCOUNT,
        $or: [
          {
            $expr: {
              $ne: [{ $toLower: '$pushAddress' }, { $toLower: '$email' }],
            },
          },
          // a directory's own hold has no life, and one that is to be looked up gets it at the return
          {
            $and: [
              SWITCHED_OFF,
              {
                $or: [
                  { pushHold: null },
                  { pushHold: HOLD_FULL, pushLife: null },
                ],
              },
            ],
          },
        ],
      },
      `${HOLD_FIELDS} +pushLife isDeleted isDisabled`,
    )
      .lean<LivedRow[]>()
      .cursor({ batchSize: SETTLE_BATCH });
    let written = 0;
    let on: string[] = [];
    let off: LivedRow[] = [];
    const settle = async (): Promise<void> => {
      await this.holdSwitchedOff(orgId, off);
      await this.settleHolds(orgId, on);
      written += on.length + off.length;
      [on, off] = [[], []];
    };
    for await (const row of rows) {
      if (row.isDeleted === true || row.isDisabled === true) off.push(row);
      else on.push(String(row._id));
      if (on.length + off.length === SETTLE_BATCH) await settle();
    }
    await settle();
    return written;
  }

  /** Removed or switched-off accounts as this release leaves them: the addresses are noted first, then the holds are written. */
  private async holdSwitchedOff(
    orgId: string,
    rows: LivedRow[],
  ): Promise<void> {
    if (rows.length === 0) return;
    await usedAddresses.note(orgId, rows.flatMap(addressesOf));
    // session-end-writes: it writes a hold and never switches an account off
    await Users.bulkWrite(
      rows.map((row) => {
        const hold = row.pushHold ? holdOf(holdFieldsOf(row)) : HOLD_FULL;
        // Without a hold it was on since its last life, so that life does not count any more.
        const fresh = hold === HOLD_FULL && !(row.pushHold && row.pushLife);
        return holdWrite(
          orgId,
          row,
          { $and: [SWITCHED_OFF, { pushLife: row.pushLife ?? null }] },
          hold,
          fresh ? { pushLife: newLife() } : {},
        );
      }),
      { ordered: false },
    );
  }

  async holdChanged(orgId: string, ids: string[]): Promise<ChangedAccount[]> {
    const read = async (): Promise<Map<string, LivedRow>> =>
      new Map(
        (
          await Users.find(
            { _id: { $in: ids }, orgId, ...NOT_A_SERVICE_ACCOUNT },
            `${HOLD_FIELDS} +pushLife +pushClosedLife isDeleted isDisabled`,
          ).lean<LivedRow[]>()
        ).map((row) => [String(row._id), row]),
      );
    const isOff = (row: LivedRow): boolean =>
      row.isDeleted === true || row.isDisabled === true;
    const isDone = (row: LivedRow): boolean =>
      row.pushHold === HOLD_FULL &&
      !!row.pushLife &&
      row.pushLife !== row.pushClosedLife;
    let rows = await read();
    const open = [...rows.values()].filter((row) => !isDone(row));
    if (open.length > 0) {
      await usedAddresses.note(orgId, open.flatMap(addressesOf));
      // session-end-writes: it writes a hold and never switches an account off
      await Users.bulkWrite(
        open.map((row) =>
          holdWrite(
            orgId,
            row,
            {
              $and: [
                isOff(row) ? SWITCHED_OFF : SWITCHED_ON,
                { pushLife: row.pushLife ?? null },
              ],
            },
            HOLD_FULL,
            { pushLife: newLife() },
          ),
        ),
        { ordered: false },
      );
      rows = await read();
    }
    return ids.map((id) => {
      const row = rows.get(id);
      if (!row) return { id, life: null, state: 'gone' };
      const state = !isDone(row) ? 'changing' : isOff(row) ? 'off' : 'on';
      return { id, life: row.pushLife ?? null, state };
    });
  }

  async backWithoutClose(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<AccountToClose[]> {
    const rows = await Users.find(
      {
        orgId,
        ...NOT_A_SERVICE_ACCOUNT,
        ...BACK_WITHOUT_CLOSING,
        pushLife: { $type: 'string' },
        ...(after ? { _id: { $gt: after } } : {}),
      },
      '+pushLife',
    )
      .sort({ _id: 1 })
      .limit(limit)
      .lean();
    return rows.map((r) => ({ id: String(r._id), life: r.pushLife as string }));
  }

  async noteClosedAfterReturn(
    orgId: string,
    accounts: AccountToClose[],
  ): Promise<number> {
    if (accounts.length === 0) return 0;
    // session-end-writes: it notes that the graph was closed; nobody is switched off
    const { matchedCount } = await Users.bulkWrite(
      accounts.map(({ id, life }) => ({
        updateOne: {
          filter: {
            _id: id,
            orgId,
            pushLife: { $eq: life },
            isDeleted: { $ne: true },
            isDisabled: { $ne: true },
          },
          update: { $set: { pushClosedLife: life } },
          timestamps: false,
        },
      })) as unknown as Array<AnyBulkWriteOperation<User>>,
      { ordered: false },
    );
    return matchedCount;
  }

  async findHolders(
    orgId: string,
    addresses: string[],
  ): Promise<AddressHolder[]> {
    if (addresses.length === 0) return [];
    const rows = await Users.find(
      {
        orgId,
        email: { $in: addresses },
        isDeleted: { $ne: true },
        ...NOT_A_SERVICE_ACCOUNT,
      },
      'email kind isDisabled +pushHold +pushLife +pushAddress',
    ).lean();
    return rows.map((row) => ({
      address: row.email.toLowerCase(),
      accountId: String(row._id),
      hold: holdOf({ ...row }) ?? null,
      life: row.pushLife ?? null,
      switchedOff: row.isDisabled === true,
    }));
  }

  async liftHold(
    orgId: string,
    id: string,
    address: string,
    life: string | null,
  ): Promise<boolean> {
    const row = await Users.findOne(
      { _id: id, orgId },
      HOLD_FIELDS,
    ).lean<HoldRow>();
    await this.settleHolds(orgId, [id]); // an address that an older release changed is noted first
    // Nobody confirmed what the look-up has only just found: that takes a confirmation of its own.
    if (row && holdOf(holdFieldsOf(row)) === HOLD_UNCHECKED) return false;
    const result = await Users.updateOne(
      {
        _id: id,
        orgId,
        email: normalisedAddress(address),
        pushHold: HOLD_FULL,
        pushLife: life,
        isDeleted: { $ne: true },
        isDisabled: { $ne: true },
        ...NOT_A_SERVICE_ACCOUNT,
        ...LIFE_CLOSED,
      },
      { $unset: { pushHold: '' } },
      { timestamps: false },
    );
    return result.modifiedCount === 1;
  }

  async prepareReturn(orgId: string, ids: string[]): Promise<AccountToClose[]> {
    const off = {
      _id: { $in: ids },
      orgId,
      ...NOT_A_SERVICE_ACCOUNT,
      ...SWITCHED_OFF,
    };
    // Also an account switched off before holds were stored: it has none.
    const lesser = {
      $or: [
        { pushHold: { $nin: [HOLD_FULL, HOLD_UNCHECKED] } },
        { pushLife: null },
      ],
    };
    for (const row of await Users.find(
      { $and: [off, lesser] },
      HOLD_FIELDS,
    ).lean<HoldRow[]>()) {
      if (row.pushHold === HOLD_UNCHECKED)
        // to be looked up at the return; nothing shows that it was never on
        await Users.updateOne(
          { ...off, _id: row._id, pushLife: null },
          { $set: { pushLife: newLife() } },
          { timestamps: false },
        );
      else {
        await usedAddresses.note(orgId, addressesOf(row));
        await Users.updateOne(
          { $and: [{ ...off, _id: row._id }, lesser] },
          {
            $set: {
              pushHold: HOLD_FULL,
              pushLife: newLife(),
              pushAddress: row.email,
            },
          },
          { timestamps: false },
        );
      }
    }
    const rows = await Users.find(
      {
        ...off,
        pushLife: { $type: 'string' },
        $expr: { $ne: ['$pushClosedLife', '$pushLife'] },
      },
      '+pushLife',
    ).lean();
    return rows.map((r) => ({ id: String(r._id), life: r.pushLife as string }));
  }

  async suspend(orgId: string, id: string): Promise<boolean> {
    const person = {
      _id: id,
      orgId,
      isDeleted: false,
      ...NOT_A_SERVICE_ACCOUNT,
    };
    const row = await this.holdRow(person);
    if (!row) return false;
    await usedAddresses.note(orgId, addressesOf(row));
    const { matchedCount } = await Users.updateOne(
      { ...person, isDisabled: { $ne: true } },
      {
        $set: {
          isDisabled: true,
          pushHold: HOLD_FULL,
          pushLife: newLife(),
          pushAddress: row.email,
        },
      },
    );
    return matchedCount === 1;
  }

  async reinstate(orgId: string, id: string): Promise<boolean> {
    const off = {
      _id: id,
      orgId,
      isDeleted: false,
      isDisabled: true,
      ...NOT_A_SERVICE_ACCOUNT,
    };
    const { matchedCount } = await Users.updateOne(
      {
        ...off,
        pushHold: { $in: [HOLD_FULL, HOLD_UNCHECKED] },
        pushLife: { $type: 'string' },
        ...LIFE_CLOSED,
      },
      { $set: { isDisabled: false } },
    );
    // `unchecked`: its address is looked up now
    if (matchedCount === 1) await this.settleAfterWrite(orgId, [id]);
    return matchedCount === 1;
  }

  async noteClosed(
    orgId: string,
    accounts: AccountToClose[],
  ): Promise<boolean> {
    let noted = 0;
    for (const { id, life } of accounts) {
      const { matchedCount } = await Users.updateOne(
        { _id: id, orgId, ...SWITCHED_OFF, pushLife: { $eq: life } },
        { $set: { pushClosedLife: life } },
        { timestamps: false },
      );
      noted += matchedCount;
    }
    return noted === accounts.length;
  }

  async updateProfile(
    orgId: string,
    id: string,
    given: UserFields,
    tx?: Tx,
  ): Promise<UserDto | null> {
    const session = sessionOf(tx);
    const user = await Users.findOne(
      { orgId, _id: id, isDeleted: false },
      '+pushHold +pushAddress',
    );
    if (!user) return null;
    const fields = withoutPushFields(given);
    const before: HoldRow = {
      _id: user._id,
      orgId: user.orgId,
      email: user.email,
      kind: user.kind,
      pushHold: user.pushHold,
      pushAddress: user.pushAddress,
      // as it was read; a row without it matches only one that has none stored
      updatedAt: (user as { updatedAt?: Date }).updatedAt,
    };
    Object.assign(user, fields);
    const leaves = isPerson(before) && user.isDeleted === true;
    const moves = isPerson(before) && !sameAddress(user.email, before.email);
    if (leaves) {
      user.pushHold = HOLD_FULL;
      user.pushLife = newLife();
    } else if (moves)
      user.pushHold = holdAfterAddressChange(holdOf(holdFieldsOf(before)));
    if (leaves || moves) user.pushAddress = user.email;
    if (leaves || moves)
      await usedAddresses.note(orgId, addressesOf(before), tx);
    // The account can be removed between the read and the save; the write must not land on it then. A hold is decided on
    // the row as it was read, so that write lands only on the same row.
    user.$where = {
      isDeleted: false,
      ...(leaves || moves ? unchangedSince(before) : {}),
    };
    try {
      if (session) await user.save({ session });
      else await user.save();
    } catch (error) {
      if (error instanceof mongoose.Error.DocumentNotFoundError) {
        if ((leaves || moves) && (await this.getLive(orgId, id)))
          throw new ServiceUnavailableError(ACCOUNT_BUSY_MESSAGE, {
            retryAfter: '1',
          });
        return null;
      }
      throw mapMongoError(error);
    }
    if (moves && !leaves) await this.settleAfterWrite(orgId, [id], tx);
    return dto(user);
  }

  async listRemovedSincePage(
    orgId: string,
    since: Date,
    after: string | null,
    limit: number,
  ): Promise<{
    rows: Array<{ id: string; removedAt: Date }>;
    next: string | null;
  }> {
    if (
      !mongoose.Types.ObjectId.isValid(orgId) ||
      (after !== null && !mongoose.Types.ObjectId.isValid(after))
    ) {
      return { rows: [], next: null };
    }
    // This organisation's rows only: the orgId prefix of the existing index finds them, and the few that match are sorted by id
    // in memory (removed accounts are few).
    const rows = await Users.find({
      orgId,
      isDeleted: true,
      updatedAt: { $gte: since },
      ...(after === null ? {} : { _id: { $gt: after } }),
    })
      .select('_id updatedAt')
      .sort({ _id: 1 })
      .limit(limit)
      .lean<Array<{ _id: unknown; updatedAt: Date }>>()
      .exec();
    return {
      rows: rows.map((r) => ({
        id: String(r._id),
        removedAt: r.updatedAt,
      })),
      next: rows.length === limit ? String(rows[rows.length - 1]?._id) : null,
    };
  }

  async markDeleted(
    orgId: string,
    id: string,
    extra?: {
      signedOut?: boolean;
      deletedBy?: string;
      onlyMember?: boolean;
      onlyLive?: boolean;
      heirUserId?: string | null;
      handedOverProjects?: string[];
      heirProjectRoles?: HeirProjectRole[];
      deleteData?: boolean;
      undoCreate?: boolean;
    },
    tx?: Tx,
  ): Promise<UserDto | null> {
    const session = sessionOf(tx);
    const options = {
      returnDocument: 'after' as const,
      ...(session ? { session } : {}),
    };
    const $set: Partial<User> = { isDeleted: true };
    if (extra?.signedOut) $set.hasLoggedIn = false;
    const update: UpdateQuery<User> = { $set };
    if (extra && 'deletedBy' in extra) {
      if (extra.deletedBy === undefined) update.$unset = { deletedBy: '' };
      else $set.deletedBy = extra.deletedBy;
    }
    // Only the removal of a live account starts the grace window and stores the heir: a retried or concurrent removal
    // keeps both, and so a purge already under way.
    const stamp: Partial<User> = { deletedAt: new Date() };
    if (extra && 'heirUserId' in extra)
      stamp.purge = extra.heirUserId
        ? {
            heirUserId: extra.heirUserId,
            ...(extra.handedOverProjects?.length
              ? { handedOverProjects: extra.handedOverProjects }
              : {}),
            ...(extra.heirProjectRoles?.length
              ? { heirProjectRoles: extra.heirProjectRoles }
              : {}),
          }
        : {};
    if (extra?.deleteData && stamp.purge) stamp.purge.deleteData = true;
    // One conditional write: the role is judged by the store at the moment it removes the account.
    // `$ne` rather than 'member': a row from before the role backfill has no role and reads as a member.
    const filter = {
      orgId,
      _id: id,
      ...(extra?.onlyMember ? { role: { $ne: 'admin' } } : {}),
    };
    const current = await this.holdRow(filter, tx);
    if (!current) return null;
    const held = isPerson(current);
    // Before the write, so without a transaction a crash between the two remembers one too many, never one too few. An address changed in
    // between is remembered by that change, and the one the removed account keeps when it is erased.
    if (held && !extra?.undoCreate)
      await usedAddresses.note(orgId, addressesOf(current), tx);
    const first = await Users.findOneAndUpdate(
      asQueryFilter<User>({ ...filter, isDeleted: { $ne: true } }),
      {
        ...update,
        $set: {
          ...$set,
          ...stamp,
          ...(held
            ? {
                pushHold: HOLD_FULL,
                pushLife: newLife(),
                pushAddress: current.email,
              }
            : {}),
        },
      },
      options,
    ).exec();
    if (first) return dto(first);
    if (extra?.onlyLive) return null;
    // Removed already, but by a suspension or never switched on: this removal is what makes the hold full.
    if (held)
      await Users.updateOne(
        asQueryFilter<User>({
          ...filter,
          isDeleted: true,
          $or: [{ pushHold: { $ne: HOLD_FULL } }, { pushLife: null }],
        }),
        { $set: { pushHold: HOLD_FULL, pushLife: newLife() } },
        { timestamps: false, ...(session ? { session } : {}) },
      );
    const row = await Users.findOneAndUpdate(
      asQueryFilter<User>({ ...filter, isDeleted: true }),
      update,
      options,
    ).exec();
    return row ? dto(row) : null;
  }

  async restoreByEmails(
    orgId: string,
    emails: string[],
    tx?: Tx,
  ): Promise<UserDto[]> {
    const session = sessionOf(tx);
    const filter = {
      email: { $in: emails },
      isDeleted: true,
      orgId,
      'purge.requestedAt': { $exists: false },
      $or: [
        { kind: 'service' as const },
        {
          // `unchecked`: its address is looked up below
          pushHold: { $in: [HOLD_FULL, HOLD_UNCHECKED] },
          pushLife: { $type: 'string' as const },
          ...LIFE_CLOSED,
        },
      ],
    };
    // A restore grants nothing: an admin invite promotes afterwards, cap-checked.
    const restore = {
      $set: {
        isDeleted: false,
        role: 'member' as const,
        'purge.restoredAt': Date.now(),
      },
      $unset: { deletedAt: '' },
    };
    if (session) await Users.updateMany(filter, restore, { session });
    else await Users.updateMany(filter, restore);
    const query = Users.find({
      email: { $in: emails },
      orgId,
      isDeleted: false,
    });
    const rows = session ? await query.session(session) : await query;
    await this.settleAfterWrite(
      orgId,
      rows.map((r) => String(r._id)),
      tx,
    );
    return rows.map(withOpenRestore);
  }

  async setOpenRestore(
    orgId: string,
    id: string,
    restoredAt: number,
    purge: UserPurgeState | null,
    tx?: Tx,
  ): Promise<void> {
    const session = sessionOf(tx);
    await Users.updateOne(
      { _id: id, orgId, isDeleted: false, 'purge.restoredAt': restoredAt },
      purge ? { $set: { purge } } : { $unset: { purge: '' } },
      session ? { session } : {},
    );
  }

  async holdOpenRestore(
    orgId: string,
    id: string,
    restoredAt: number,
    tx?: Tx,
  ): Promise<boolean> {
    const session = sessionOf(tx);
    // A write in the transaction: a concurrent removal of the same document conflicts with it.
    const held = await Users.updateOne(
      { _id: id, orgId, isDeleted: false, 'purge.restoredAt': restoredAt },
      { $inc: { approvalDecisionFence: 1 } },
      { strict: false, ...(session ? { session } : {}) },
    );
    return held.matchedCount === 1;
  }

  async takeHeirProjectRole(
    orgId: string,
    id: string,
    restoredAt: number,
    projectId: string,
    tx?: Tx,
  ): Promise<boolean> {
    const session = sessionOf(tx);
    const res = await Users.updateOne(
      {
        _id: id,
        orgId,
        isDeleted: false,
        'purge.restoredAt': restoredAt,
        'purge.heirProjectRoles.projectId': projectId,
      },
      { $pull: { 'purge.heirProjectRoles': { projectId } } },
      session ? { session } : {},
    );
    return res.matchedCount === 1;
  }

  async putBackHeirProjectRole(
    orgId: string,
    id: string,
    restoredAt: number,
    role: HeirProjectRole,
  ): Promise<void> {
    await Users.updateOne(
      {
        _id: id,
        orgId,
        isDeleted: false,
        'purge.restoredAt': restoredAt,
        'purge.heirProjectRoles.projectId': { $ne: role.projectId },
      },
      { $push: { 'purge.heirProjectRoles': role } },
    );
  }

  async stampDeletedAt(
    orgId: string,
    at: Date,
    limit: number,
  ): Promise<number> {
    const rows = await Users.find({
      orgId,
      isDeleted: true,
      deletedAt: { $exists: false },
    })
      .select('_id')
      .limit(limit)
      .lean();
    if (rows.length === 0) return 0;
    const res = await Users.updateMany(
      {
        _id: { $in: rows.map((r) => r._id) },
        isDeleted: true,
        deletedAt: { $exists: false },
      },
      { $set: { deletedAt: at } },
    );
    return res.modifiedCount;
  }

  async listPurgeDue(
    orgId: string,
    cutoff: Date,
    limit: number,
    after?: { deletedAt: Date; id: string },
  ): Promise<UserDto[]> {
    const rows = await Users.find({
      orgId,
      isDeleted: true,
      deletedAt: { $lte: cutoff },
      ...(after
        ? {
            $or: [
              { deletedAt: { $gt: after.deletedAt } },
              { deletedAt: after.deletedAt, _id: { $gt: after.id } },
            ],
          }
        : {}),
    })
      .sort({ deletedAt: 1, _id: 1 })
      .limit(limit)
      .lean();
    return rows.map(dto);
  }

  async setPurgeState(
    orgId: string,
    id: string,
    deletedAt: Date | null,
    purge: UserPurgeState | null,
    tx?: Tx,
    opts?: { whileRequestedAt?: number | null },
  ): Promise<boolean> {
    const session = sessionOf(tx);
    const res = await Users.updateOne(
      {
        _id: id,
        orgId,
        isDeleted: true,
        deletedAt, // null matches a missing one too
        // null matches an account without a request.
        ...(opts?.whileRequestedAt === undefined
          ? {}
          : { 'purge.requestedAt': opts.whileRequestedAt }),
      },
      purge ? { $set: { purge } } : { $unset: { purge: '' } },
      session ? { session } : {},
    );
    return res.matchedCount > 0;
  }

  async hardDeleteIfStillDeleted(
    orgId: string,
    id: string,
    deletedAt: Date,
  ): Promise<boolean> {
    const removed = { _id: id, orgId, isDeleted: true as const, deletedAt };
    await this.noteAddressOf(removed);
    const res = await Users.deleteOne(removed);
    return res.deletedCount > 0;
  }

  async promoteToAdmin(orgId: string, ids: string[], tx?: Tx): Promise<void> {
    const session = sessionOf(tx);
    const filter = {
      _id: { $in: ids },
      orgId,
      // Skips service accounts in the write; the schema hook still refuses a batch that names one.
      kind: { $ne: 'service' as const },
      // Live accounts only: one removed since the caller read it stays a removed member.
      isDeleted: { $ne: true },
    };
    const promote = { $set: { role: 'admin' as const } };
    if (session) await Users.updateMany(filter, promote, { session });
    else await Users.updateMany(filter, promote);
  }

  async setRole(orgId: string, id: string, role: UserRole): Promise<void> {
    await Users.updateOne(
      { _id: id, orgId, isDeleted: { $ne: true } },
      { $set: { role } },
    );
  }

  /**
   * Serializes concurrent last-admin demotions under snapshot isolation by
   * forcing a write conflict on the shared Org document inside the transaction.
   * Moves to the organisation repository with the rest of `orgs`.
   */
  async lockOrgAdminChanges(orgId: string, tx: Tx): Promise<void> {
    await Org.updateOne(
      { _id: orgId, isDeleted: { $ne: true } },
      // The counter makes this a write every time: two in one millisecond would otherwise not conflict.
      {
        $set: { adminRoleGuardAt: new Date() },
        $inc: { adminRoleGuardSeq: 1 },
      },
      { session: sessionOf(tx), strict: false },
    );
    // A server that runs without transactions holds a lease instead, which the write above does not wait for.
    const leased = await Org.exists({
      _id: orgId,
      $expr: { $gt: ['$adminRoleLease.until', '$$NOW'] },
    }).session(sessionOf(tx) ?? null);
    if (leased) {
      throw new ServiceUnavailableError(ADMIN_LEASE_BUSY_MESSAGE, {
        retryAfter: '5',
      });
    }
  }

  async lockOrgsAdminChanges(orgIds: readonly string[], tx: Tx): Promise<void> {
    for (const orgId of orgIds) await this.lockOrgAdminChanges(orgId, tx);
  }

  async assertOrgAdminChangesLocked(orgId: string, tx: Tx): Promise<void> {
    // Any command of the transaction: the server refuses it once it has aborted the transaction.
    await Org.exists({ _id: orgId }).session(sessionOf(tx) ?? null);
  }

  async holdLiveAdmin(orgId: string, id: string, tx?: Tx): Promise<boolean> {
    if (!mongoose.isValidObjectId(orgId) || !mongoose.isValidObjectId(id))
      return false;
    // A write in the transaction: a concurrent demotion of the same document conflicts with it.
    const fenced = await Users.updateOne(
      {
        _id: id,
        orgId,
        role: 'admin',
        kind: { $ne: 'service' },
        isDeleted: { $ne: true },
        isDisabled: { $ne: true },
      },
      { $inc: { approvalDecisionFence: 1 } },
      { session: sessionOf(tx), strict: false },
    ).exec();
    return fenced.matchedCount > 0;
  }

  async holdRemoved(
    orgId: string,
    id: string,
    deletedAt: Date | null,
    tx?: Tx,
  ): Promise<UserPurgeState | null> {
    // A write in the transaction: a concurrent restore of the same document conflicts with it.
    const held = await Users.findOneAndUpdate(
      {
        _id: id,
        orgId,
        isDeleted: true,
        deletedAt: deletedAt as Date, // null matches a missing one too
      },
      { $inc: { approvalDecisionFence: 1 } },
      { session: sessionOf(tx), strict: false, returnDocument: 'after' },
    ).lean();
    return held ? (held.purge ?? {}) : null;
  }

  async withAdminLease<T>(
    orgId: string,
    fn: (lease: AdminLease) => Promise<T>,
  ): Promise<T> {
    const holder = randomUUID();
    const held = await takeAdminLease(orgId, holder);
    // An organisation that is gone has no admins left to protect.
    const lease: AdminLease = {
      confirm: async () => !held || renewAdminLease(orgId, holder),
    };
    try {
      return await fn(lease);
    } finally {
      if (held) await releaseAdminLease(orgId, holder);
    }
  }

  async deleteById(id: string): Promise<void> {
    await Users.deleteOne({ _id: id });
  }

  /** Before a removed account is erased or gives its address up, so that no moment is left in which the address is free
   * and not remembered. */
  private async noteAddressOf(
    removed: {
      _id: string;
      orgId: string;
      isDeleted: true;
      deletedAt?: Date;
      email?: string;
    },
    tx?: Tx,
  ): Promise<void> {
    const row = await this.holdRow(removed, tx);
    if (row && isPerson(row))
      await usedAddresses.note(removed.orgId, addressesOf(row), tx);
  }

  async deleteRemoved(
    orgId: string,
    id: string,
    opts?: { undoCreate?: boolean },
  ): Promise<boolean> {
    const filter = { _id: id, orgId, isDeleted: true as const };
    if (!opts?.undoCreate) await this.noteAddressOf(filter);
    const removed = await Users.findOneAndDelete(filter).select('_id').lean();
    return !!removed;
  }

  async listRemovedIdsByEmail(orgId: string, email: string): Promise<string[]> {
    const stale = await Users.find({ email, orgId, isDeleted: true })
      .select('_id')
      .lean();
    return stale.map((r) => String(r._id));
  }

  async releaseRemovedAddress(
    orgId: string,
    id: string,
    email: string,
    replacement: string,
    tx?: Tx,
  ): Promise<UserDto | null> {
    const session = sessionOf(tx);
    const filter = { _id: id, orgId, email, isDeleted: true as const };
    try {
      await this.noteAddressOf(filter, tx);
      const row = await Users.findOneAndUpdate(
        filter,
        { $set: { email: replacement, pushAddress: replacement } },
        { returnDocument: 'after', ...(session ? { session } : {}) },
      );
      return row ? dto(row) : null;
    } catch (error) {
      throw mapMongoError(error);
    }
  }

  async setDisabledByEmailDomain(
    orgId: string,
    domain: string,
    exceptId: string | undefined,
    disabled: boolean,
  ): Promise<number> {
    const filter: Record<string, unknown> = {
      orgId,
      isDeleted: false,
      email: new RegExp(`@${escapeRegExp(domain)}$`, 'i'),
    };
    if (exceptId !== undefined && mongoose.Types.ObjectId.isValid(exceptId)) {
      filter._id = { $ne: new mongoose.Types.ObjectId(exceptId) };
    }
    if (!disabled) Object.assign(filter, LIFE_CLOSED);
    const result = await Users.updateMany(filter, {
      $set: { isDisabled: disabled },
    });
    return result.modifiedCount;
  }

  async disableEnabledAccounts(orgId: string): Promise<string[]> {
    if (!mongoose.Types.ObjectId.isValid(orgId)) return [];
    const filter = { orgId, isDeleted: false, isDisabled: { $ne: true } };
    const ids = (await Users.find(filter).select('_id').lean().exec()).map(
      (u) => String(u._id),
    );
    if (ids.length === 0) return [];
    await Users.updateMany(
      { ...filter, _id: { $in: ids } },
      { $set: { isDisabled: true } },
    );
    return ids.sort();
  }

  async setAccountsDisabled(
    orgId: string,
    ids: string[],
    disabled: boolean,
  ): Promise<number> {
    const valid = ids.filter((id) => mongoose.Types.ObjectId.isValid(id));
    if (valid.length === 0 || !mongoose.Types.ObjectId.isValid(orgId)) return 0;
    const result = await Users.updateMany(
      {
        _id: { $in: valid },
        orgId,
        isDeleted: false,
        isDisabled: disabled ? { $ne: true } : true,
        ...(disabled ? {} : LIFE_CLOSED),
      },
      { $set: { isDisabled: disabled } },
    );
    return result.modifiedCount;
  }

  async changeEmail(
    id: string,
    email: string,
    extra?: { onlyLive?: boolean },
  ): Promise<UserDto | null> {
    return this.moveAddress(
      { _id: id, ...(extra?.onlyLive ? { isDeleted: { $ne: true } } : {}) },
      email,
    );
  }

  async correctEmail(id: string, email: string): Promise<void> {
    await this.moveAddress({ _id: id }, email);
  }

  private async moveAddress(
    account: { _id: string; isDeleted?: { $ne: true } },
    email: string,
  ): Promise<UserDto | null> {
    for (let tries = 5; tries > 0; tries--) {
      const cur = await this.holdRow(account);
      if (!cur) return null;
      const moves = isPerson(cur) && !sameAddress(cur.email, email);
      const orgId = String(cur.orgId);
      if (moves) await usedAddresses.note(orgId, addressesOf(cur));
      const row = await Users.findOneAndUpdate(
        moves ? { ...account, ...unchangedSince(cur) } : account,
        moves
          ? {
              email,
              pushHold: holdAfterAddressChange(holdOf(holdFieldsOf(cur))),
              pushAddress: email,
            }
          : { email },
        { returnDocument: 'after' },
      );
      if (row) {
        if (moves) await this.settleAfterWrite(orgId, [account._id]);
        return dto(row);
      }
    }
    throw new ServiceUnavailableError(ACCOUNT_BUSY_MESSAGE, {
      retryAfter: '1',
    });
  }

  async enableServiceAccount(orgId: string, id: string): Promise<boolean> {
    const enabled = await Users.findOneAndUpdate(
      {
        _id: id,
        orgId,
        kind: 'service',
        isDeleted: false,
        restoreOpId: { $exists: false },
      },
      { $set: { isDisabled: false } },
      { returnDocument: 'after' },
    ).exec();
    return !!enabled;
  }

  async updateServiceAccount(
    orgId: string,
    id: string,
    changes: Record<string, unknown>,
  ): Promise<boolean> {
    const written = await Users.updateOne(
      { _id: id, orgId, kind: 'service', isDeleted: false },
      { $set: changes },
    ).exec();
    return written.matchedCount !== 0;
  }
}
