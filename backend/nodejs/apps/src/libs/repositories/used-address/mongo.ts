import { Users } from '../../../modules/user_management/schema/users.schema';
import { UsedAddress } from '../../../modules/user_management/schema/usedAddress.schema';
import { Types } from 'mongoose';
import { sessionOf } from '../mongo';
import type { Tx } from '../uow';
import { byHash } from './types';
import type { UsedAddressRepository } from './types';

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
    const org = new Types.ObjectId(orgId);
    const erased = await UsedAddress.aggregate<{ _id: Types.ObjectId }>([
      { $match: { orgId: org, accountId: { $type: 'objectId' } } },
      {
        $lookup: {
          from: Users.collection.name,
          localField: 'accountId',
          foreignField: '_id',
          pipeline: [{ $match: { orgId: org } }, { $project: { _id: 1 } }],
          as: 'account',
        },
      },
      { $match: { account: { $size: 0 } } },
      { $project: { _id: 1 } },
    ]);
    if (erased.length === 0) return;
    await UsedAddress.updateMany(
      { orgId, _id: { $in: erased.map((r) => r._id) } },
      { $unset: { accountId: '' } },
    );
  }
}
