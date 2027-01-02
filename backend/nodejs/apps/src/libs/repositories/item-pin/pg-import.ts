/** Documents of the `item_pins` collection as rows of `dashboards.item_pins`. */
import type { Tx as KernelTx } from '../../db';
import {
  emptyStats,
  idText,
  writePlan,
  type ImportStats,
  type NeutralDoc,
  type Row,
} from '../import';
import { PIN_KINDS } from './types';

/** What the table's checks take: one row that they refuse would stop the whole batch. */
const isPin = ({ kind, itemId, place }: NeutralDoc): boolean =>
  (PIN_KINDS as readonly unknown[]).includes(kind) &&
  typeof itemId === 'string' &&
  itemId.length >= 1 &&
  itemId.length <= 128 &&
  Number.isInteger(place) &&
  Number(place) >= 1;

export async function importItemPinDocs(
  k: KernelTx,
  collection: string,
  docs: NeutralDoc[],
): Promise<ImportStats> {
  if (collection !== 'item_pins')
    throw new Error(`the item pin repository does not import '${collection}'`);
  const stats = emptyStats(docs.length);
  const rows: Row[] = [];
  for (const d of docs) {
    const id = idText(d._id);
    const org = idText(d.orgId);
    const user = idText(d.userId);
    if (!id || !org || !user || !isPin(d)) {
      stats.skipped.push({
        id: String(d._id),
        reason:
          'pin without a usable _id, orgId, userId, kind, itemId or place',
      });
      continue;
    }
    rows.push({
      org_id: org,
      id,
      user_id: user,
      kind: d.kind,
      item_id: d.itemId,
      pinned_at: d.pinnedAt,
      place: d.place,
    });
  }
  await writePlan(k, [{ table: 'dashboards.item_pins', rows }], stats);
  return stats;
}
