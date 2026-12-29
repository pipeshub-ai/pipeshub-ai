/** Mongo `usedAddresses` documents as rows of `identity.used_addresses`. */
import type { Tx as KernelTx } from '../../db';
import {
  ImportStats,
  NeutralDoc,
  emptyStats,
  idText,
  writePlan,
} from '../import';
import { needId, stamps } from '../identity/import-util';

/** Not used before: its own account has it. */
export const STILL_HELD = 'address of an account that has it';

export async function importUsedAddressDocs(
  k: KernelTx,
  collection: string,
  docs: NeutralDoc[],
): Promise<ImportStats> {
  if (collection !== 'usedAddresses')
    throw new Error(
      `the used-address repository does not import '${collection}'`,
    );
  const stats = emptyStats(docs.length);
  const rows = docs.flatMap((d) => {
    const id = needId(d, 'usedAddresses');
    const org = idText(d.orgId);
    if (d.accountId) {
      stats.skipped.push({ id, reason: STILL_HELD });
      return [];
    }
    // Stops the copy: a row left out would let the address through.
    if (!org) throw new Error(`used address ${id} has no usable orgId`);
    return [{ org_id: org, id, address_hash: d.addressHash, ...stamps(d, id) }];
  });
  await writePlan(k, [{ table: 'identity.used_addresses', rows }], stats);
  return stats;
}
