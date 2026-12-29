import { Users } from '../../../modules/user_management/schema/users.schema';
import { UsedAddress } from '../../../modules/user_management/schema/usedAddress.schema';
import { Types, type mongo } from 'mongoose';
import { sessionOf } from '../mongo';
import type { Tx } from '../uow';
import { byHash, hashUsedAddress } from './types';
import type { UsedAddressRepository } from './types';

/** The rows that name an account which is gone or has another address now, though nobody has noted the address as given up. */
export async function rowsNotNoted(
  rows: mongo.Collection,
  usersCollection: string,
  orgIds: Types.ObjectId[],
): Promise<Types.ObjectId[]> {
  const found: Types.ObjectId[] = [];
  for await (const row of rows.aggregate<{
    _id: Types.ObjectId;
    orgId: Types.ObjectId;
    addressHash: string;
    account: { email?: string }[];
  }>([
    { $match: { orgId: { $in: orgIds }, accountId: { $type: 'objectId' } } },
    {
      $lookup: {
        from: usersCollection,
        localField: 'accountId',
        foreignField: '_id',
        let: { org: '$orgId' },
        pipeline: [
          { $match: { $expr: { $eq: ['$orgId', '$$org'] } } },
          { $project: { email: 1 } },
        ],
        as: 'account',
      },
    },
    { $project: { orgId: 1, addressHash: 1, account: 1 } },
  ])) {
    const email = row.account[0]?.email;
    if (!email || hashUsedAddress(String(row.orgId), email) !== row.addressHash)
      found.push(row._id);
  }
  return found;
}

export class MongoUsedAddressRepository implements UsedAddressRepository {
  async note(orgId: string, addresses: string[], tx?: Tx): Promise<void> {
    const hashes = [...byHash(orgId, addresses).keys()];
    if (hashes.length === 0) return;
    // Two writers of one address at once may both insert before the unique index is built: two equal rows, no harm.
    await UsedAddress.bulkWrite(
      hashes.map((addressHash) => ({
        updateOne: {
          filter: { orgId, addressHash },
          update: {
            $setOnInsert: { orgId, addressHash },
            $unset: { accountId: '' },
          },
          upsert: true,
        },
      })),
      { session: sessionOf(tx), ordered: false },
    );
  }

  async usedAmong(
    orgId: string,
    addresses: string[],
    tx?: Tx,
    holders?: ReadonlyMap<string, string>,
  ): Promise<string[]> {
    const wanted = byHash(orgId, addresses);
    if (wanted.size === 0) return [];
    const rows = await UsedAddress.find(
      { orgId, addressHash: { $in: [...wanted.keys()] } },
      'addressHash accountId',
      { session: sessionOf(tx) },
    ).lean();
    // A row without an account was given up; two rows of one address (see `note`) count when either does.
    const used = new Set(
      rows
        .filter(
          (r) =>
            !r.accountId ||
            String(r.accountId) !==
              holders?.get(wanted.get(r.addressHash) ?? ''),
        )
        .map((r) => r.addressHash),
    );
    return [...wanted].filter(([h]) => used.has(h)).map(([, a]) => a);
  }

  async noteHolders(
    orgId: string,
    holders: ReadonlyMap<string, string>,
  ): Promise<void> {
    const wanted = byHash(orgId, [...holders.keys()]);
    if (wanted.size === 0) return;
    // Nearly always all of them are there: one read instead of a write each.
    const known = new Set(
      (
        await UsedAddress.find(
          { orgId, addressHash: { $in: [...wanted.keys()] } },
          'addressHash',
        ).lean()
      ).map((r) => r.addressHash),
    );
    const missing = [...wanted].filter(([hash]) => !known.has(hash));
    if (missing.length === 0) return;
    await UsedAddress.bulkWrite(
      missing.map(([addressHash, address]) => ({
        updateOne: {
          filter: { orgId, addressHash },
          update: {
            $setOnInsert: {
              orgId,
              addressHash,
              accountId: holders.get(address),
            },
          },
          upsert: true,
        },
      })),
      { ordered: false },
    );
  }

  async noteErased(orgId: string): Promise<void> {
    const left = await rowsNotNoted(
      UsedAddress.collection,
      Users.collection.name,
      [new Types.ObjectId(orgId)],
    );
    if (left.length === 0) return;
    await UsedAddress.updateMany(
      { orgId, _id: { $in: left } },
      { $unset: { accountId: '' } },
    );
  }
}
