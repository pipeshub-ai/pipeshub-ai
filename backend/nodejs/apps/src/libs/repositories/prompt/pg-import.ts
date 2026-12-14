/** Mongo `prompts` documents as rows of `content.prompts`. */
import type { Tx as KernelTx } from '../../db';
import {
  ImportStats,
  NeutralDoc,
  Row,
  emptyStats,
  idText,
  writePlan,
} from '../import';

export async function importPromptDocs(
  k: KernelTx,
  collection: string,
  docs: NeutralDoc[],
): Promise<ImportStats> {
  if (collection !== 'prompts')
    throw new Error(`the prompt repository does not import '${collection}'`);
  const stats = emptyStats(docs.length);
  const rows: Row[] = [];
  for (const d of docs) {
    const id = idText(d._id);
    const org = idText(d.orgId);
    const creator = idText(d.createdBy);
    if (
      !id ||
      !org ||
      !creator ||
      typeof d.title !== 'string' ||
      typeof d.content !== 'string' ||
      typeof d.createdAt !== 'string'
    ) {
      stats.skipped.push({
        id: String(d._id),
        reason:
          'prompt without a usable _id, orgId, createdBy, title, content or createdAt',
      });
      continue;
    }
    rows.push({
      org_id: org,
      id,
      created_by: creator,
      title: d.title,
      content: d.content,
      visibility: d.visibility ?? 'private',
      created_at: d.createdAt,
      updated_at: d.updatedAt ?? d.createdAt,
    });
  }
  await writePlan(k, [{ table: 'content.prompts', rows }], stats);
  return stats;
}
