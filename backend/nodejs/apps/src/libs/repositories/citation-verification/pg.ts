/** `conversation.citation_verifications`, the twin of `./mongo.ts`. */
import type { Tx } from '../uow';
import { kernelTx } from '../pg';
import { asOrg, inUnit } from '../pg-util';
import {
  emptyStats,
  idText,
  writePlan,
  type Importable,
  type ImportStats,
  type NeutralDoc,
  type Row,
} from '../import';
import type { CitationVerification, CitationVerificationWriter } from './types';

interface StoredRow {
  citation_id: string;
  status: string;
  last_verified_at: Date | null;
  verified_revision: string | null;
  checks: CitationVerification['checks'];
  policy_mode: string;
  policy_max_age_ms: string | number | null;
}

const rowId = (orgId: string, citationId: string): string =>
  `${orgId}:${citationId}`;

const verificationOf = (r: StoredRow): CitationVerification => ({
  citationId: r.citation_id,
  status: r.status as CitationVerification['status'],
  lastVerifiedAt: r.last_verified_at,
  verifiedRevision: r.verified_revision,
  checks: r.checks,
  policy: {
    mode: r.policy_mode as CitationVerification['policy']['mode'],
    maxAgeMs: r.policy_max_age_ms === null ? null : Number(r.policy_max_age_ms),
  },
});

export class PgCitationVerificationStore
  implements CitationVerificationWriter, Importable
{
  getVerifications(
    orgId: string,
    citationIds: readonly string[],
  ): Promise<Map<string, CitationVerification>> {
    if (citationIds.length === 0)
      return Promise.resolve(new Map<string, CitationVerification>());
    return asOrg(orgId, () =>
      inUnit(undefined, { write: false }, async (k) => {
        const { rows } = await k.query<StoredRow>(
          `/* pipeshub:conversation.citation_verifications_get */ SELECT citation_id, status, last_verified_at, verified_revision,
             checks, policy_mode, policy_max_age_ms
           FROM conversation.citation_verifications WHERE org_id = $1 AND id = ANY($2::text[])`,
          [k.orgId, [...new Set(citationIds)].map((id) => rowId(orgId, id))],
        );
        return new Map(rows.map((r) => [r.citation_id, verificationOf(r)]));
      }),
    );
  }

  recordVerification(
    orgId: string,
    result: CitationVerification,
    previousRevision: string | null,
  ): Promise<boolean> {
    const values = [
      orgId,
      rowId(orgId, result.citationId),
      result.citationId,
      result.status,
      result.lastVerifiedAt,
      result.verifiedRevision,
      JSON.stringify(
        result.checks.map(({ step, passed }) => ({ step, passed })),
      ),
      result.policy.mode,
      result.policy.maxAgeMs,
      previousRevision,
    ];
    // a check that read its source before the stored one is the slower: it loses
    const current = (v: string): string =>
      `${v}.verified_revision IS NOT DISTINCT FROM $10::text
       AND (${v}.last_verified_at IS NULL OR ${v}.last_verified_at <= $5::timestamptz)`;
    return asOrg(orgId, () =>
      inUnit(undefined, { write: true }, async (k) => {
        const { rowCount } =
          previousRevision === null
            ? await k.query(
                `/* pipeshub:conversation.citation_verifications_record_first */ INSERT INTO conversation.citation_verifications AS v
                   (org_id, id, citation_id, status, last_verified_at, verified_revision, checks, policy_mode, policy_max_age_ms)
                 VALUES ($1, $2, $3, $4, $5::timestamptz, $6, $7::jsonb, $8, $9)
                 ON CONFLICT (org_id, id) DO UPDATE SET status = EXCLUDED.status, last_verified_at = EXCLUDED.last_verified_at,
                   verified_revision = EXCLUDED.verified_revision, checks = EXCLUDED.checks, policy_mode = EXCLUDED.policy_mode,
                   policy_max_age_ms = EXCLUDED.policy_max_age_ms
                 WHERE ${current('v')}`,
                values,
              )
            : await k.query(
                `/* pipeshub:conversation.citation_verifications_record */ UPDATE conversation.citation_verifications AS v
                 SET status = $4, last_verified_at = $5, verified_revision = $6, checks = $7::jsonb, policy_mode = $8,
                   policy_max_age_ms = $9
                 WHERE v.org_id = $1 AND v.id = $2 AND v.citation_id = $3 AND ${current('v')}`,
                values,
              );
        return (rowCount ?? 0) === 1;
      }),
    );
  }

  /** The migration copy: `citationVerifications` documents as rows. */
  importBatch(
    collection: string,
    docs: NeutralDoc[],
    tx: Tx,
  ): Promise<ImportStats> {
    if (collection !== 'citationVerifications')
      throw new Error(
        `the citation-verification repository does not import '${collection}'`,
      );
    return (async () => {
      const k = kernelTx(tx);
      const stats = emptyStats(docs.length);
      const rows: Row[] = [];
      for (const d of docs) {
        const r = citationVerificationRow(d);
        if (r) rows.push(r);
        else
          stats.skipped.push({
            id: String(d._id),
            reason:
              'citationVerifications document whose _id is not its <orgId>:<citationId>',
          });
      }
      await writePlan(
        k,
        [{ table: 'conversation.citation_verifications', rows }],
        stats,
      );
      return stats;
    })();
  }
}

export function citationVerificationRow(d: NeutralDoc): Row | null {
  const org = idText(d.orgId);
  const citationId = typeof d.citationId === 'string' ? d.citationId : null;
  const policy = (d.policy ?? {}) as Record<string, unknown>;
  if (
    org === null ||
    citationId === null ||
    d._id !== rowId(org, citationId) ||
    typeof d.status !== 'string' ||
    typeof policy.mode !== 'string'
  )
    return null;
  return {
    org_id: org,
    id: d._id,
    citation_id: citationId,
    status: d.status,
    last_verified_at: d.lastVerifiedAt ?? null,
    verified_revision: d.verifiedRevision ?? null,
    checks: d.checks ?? [],
    policy_mode: policy.mode,
    policy_max_age_ms: policy.maxAgeMs ?? null,
  };
}
