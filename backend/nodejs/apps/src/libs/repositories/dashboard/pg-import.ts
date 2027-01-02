/**
 * Documents of the `dashboards` collection as rows of the tables of schema `dashboards`. The definitions are copied as they are,
 * not checked: what this version of the application cannot read, a later one may.
 */
import type { Tx as KernelTx } from '../../db';
import {
  emptyStats,
  idText,
  writePlan,
  type ImportStats,
  type NeutralDoc,
  type Row,
} from '../import';

const items = (v: unknown): NeutralDoc[] =>
  Array.isArray(v) ? (v as NeutralDoc[]) : [];
const isDefinition = (v: unknown): boolean =>
  v !== null && typeof v === 'object' && !Array.isArray(v);

/** Such a dashboard was shown to nobody, and MongoDB deletes it within the hour. */
export const PENDING = 'dashboard whose making was not finished';

export async function importDashboardDocs(
  k: KernelTx,
  collection: string,
  docs: NeutralDoc[],
): Promise<ImportStats> {
  if (collection !== 'dashboards')
    throw new Error(`the dashboard repository does not import '${collection}'`);
  const stats = emptyStats(docs.length);
  const dashboards: Row[] = [];
  const versions: Row[] = [];
  const shares: Row[] = [];
  const handOvers: Row[] = [];
  for (const d of docs) {
    if (d.pendingUntil) {
      stats.skipped.push({ id: String(d._id), reason: PENDING });
      continue;
    }
    const id = idText(d._id);
    const org = idText(d.orgId);
    const owner = idText(d.ownerUserId);
    if (!id || !org || !owner || !isDefinition(d.definition)) {
      stats.skipped.push({
        id: String(d._id),
        reason:
          'dashboard without a usable _id, orgId, ownerUserId or definition',
      });
      continue;
    }
    const of = { org_id: org, dashboard_id: id };
    dashboards.push({
      org_id: org,
      id,
      owner_user_id: owner,
      version: d.version,
      share_revision: d.shareRevision,
      next_tile: d.nextTile,
      definition: d.definition,
      saved_by: idText(d.savedBy),
      saved_at: d.savedAt,
      repeat_key: d.repeatKey ?? null,
      repeat_digest: d.repeatDigest ?? null,
      place: d.place ?? null,
      created_at: d.createdAt,
      shares_changed_at: d.sharesChangedAt ?? null,
      sharing_stopped_by: idText(d.sharingStoppedBy),
      sharing_stopped_at: d.sharingStoppedAt ?? null,
    });
    for (const v of items(d.versions))
      versions.push({
        ...of,
        version: v.version,
        definition: v.definition,
        saved_by: idText(v.savedBy),
        saved_at: v.savedAt,
      });
    items(d.shares).forEach((s, i) =>
      shares.push({
        ...of,
        principal_type: s.principalType,
        principal_id: s.principalId,
        shared_by: idText(s.sharedBy),
        shared_at: s.sharedAt,
        share_id: s.shareId ?? null,
        pos: i + 1,
      }),
    );
    items(d.handOvers).forEach((h, i) =>
      handOvers.push({
        ...of,
        pos: i + 1,
        user_id: idText(h.userId),
        at: h.at,
      }),
    );
  }
  await writePlan(
    k,
    [
      { table: 'dashboards.dashboards', rows: dashboards },
      { table: 'dashboards.dashboard_versions', rows: versions },
      { table: 'dashboards.dashboard_shares', rows: shares },
      { table: 'dashboards.dashboard_hand_overs', rows: handOvers },
    ],
    stats,
  );
  return stats;
}
