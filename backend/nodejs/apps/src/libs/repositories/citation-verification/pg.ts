/** `conversation.citation_verifications`, the twin of `./mongo.ts`. */
import type { Tx } from '../uow';
import type { Tx as PgKernelTx } from '../../db';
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
import type {
  CitationVerification,
  CitationVerificationResult,
  CitationVerificationWriter,
} from './types';

interface StoredRow {
  citation_id: string;
  status: string;
  last_verified_at: Date | null;
  verified_revision: string | null;
  checks: CitationVerification['checks'];
  policy_mode: string;
  policy_max_age_ms: string | number | null;
  last_attempt_at: Date | null;
  last_attempt_status: string | null;
  version: string | number;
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
  lastAttemptAt: r.last_attempt_at,
  lastAttemptStatus:
    r.last_attempt_status as CitationVerification['lastAttemptStatus'],
  version: Number(r.version),
});

/**
 * Deletes the verification rows of citations being erased, in the caller's unit: the same transaction as the citations'
 * own delete, so a row never outlives its citation (QA-CIT2-7). Not a verifier write: a row with no citation is read by
 * no one.
 */
export async function dropVerificationsOf(
  k: PgKernelTx,
  citationIds: readonly string[],
): Promise<void> {
  if (!citationIds.length) return;
  await k.query(
    '/* pipeshub:conversation.citation_verifications_drop */ DELETE FROM conversation.citation_verifications WHERE org_id = $1 AND id = ANY($2::text[])',
    [k.orgId, [...new Set(citationIds)].map((id) => rowId(k.orgId, id))],
  );
}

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
             checks, policy_mode, policy_max_age_ms, last_attempt_at, last_attempt_status, version
           FROM conversation.citation_verifications WHERE org_id = $1 AND id = ANY($2::text[])`,
          [k.orgId, [...new Set(citationIds)].map((id) => rowId(orgId, id))],
        );
        return new Map(rows.map((r) => [r.citation_id, verificationOf(r)]));
      }),
    );
  }

  listVerifications(
    orgId: string,
    page: { after?: string; limit: number },
  ): Promise<CitationVerification[]> {
    if (page.limit < 1) return Promise.resolve([]);
    return asOrg(orgId, () =>
      inUnit(undefined, { write: false }, async (k) => {
        const { rows } = await k.query<StoredRow>(
          `/* pipeshub:conversation.citation_verifications_page */ SELECT citation_id, status, last_verified_at, verified_revision,
             checks, policy_mode, policy_max_age_ms, last_attempt_at, last_attempt_status, version
           FROM conversation.citation_verifications WHERE org_id = $1 AND id > $2 ORDER BY id LIMIT $3`,
          [k.orgId, rowId(orgId, page.after ?? ''), page.limit],
        );
        return rows.map(verificationOf);
      }),
    );
  }

  deleteVerifications(
    orgId: string,
    citationIds: readonly string[],
  ): Promise<number> {
    if (citationIds.length === 0) return Promise.resolve(0);
    return asOrg(orgId, () =>
      inUnit(undefined, { write: true }, async (k) => {
        const { rowCount } = await k.query(
          '/* pipeshub:conversation.citation_verifications_delete */ DELETE FROM conversation.citation_verifications WHERE org_id = $1 AND id = ANY($2::text[])',
          [k.orgId, [...new Set(citationIds)].map((id) => rowId(orgId, id))],
        );
        return rowCount ?? 0;
      }),
    );
  }

  recordVerification(
    orgId: string,
    result: CitationVerificationResult,
    read: Pick<CitationVerification, 'version' | 'verifiedRevision'>,
  ): Promise<boolean> {
    const failed = result.status === 'unreachable';
    const values = [
      orgId,
      rowId(orgId, result.citationId),
      result.citationId,
      result.status,
      result.verifiedRevision,
      JSON.stringify(
        result.checks.map(({ step, passed }) => ({ step, passed })),
      ),
      result.policy.mode,
      result.policy.maxAgeMs,
    ];
    // Times are the server's clock (now()), the order is the row's version: no verifier host clock decides.
    return asOrg(orgId, () =>
      inUnit(undefined, { write: true }, async (k) => {
        const { rowCount } =
          read.version === 0
            ? await k.query(
                `/* pipeshub:conversation.citation_verifications_record_first */ INSERT INTO conversation.citation_verifications
                   (org_id, id, citation_id, status, last_verified_at, verified_revision, checks, policy_mode, policy_max_age_ms,
                    last_attempt_at, last_attempt_status, version)
                 SELECT $1, $2, $3, CASE WHEN $9::boolean THEN 'unverified' ELSE $4 END, CASE WHEN $9::boolean THEN NULL ELSE now() END,
                   CASE WHEN $9::boolean THEN NULL ELSE $5 END, CASE WHEN $9::boolean THEN '[]'::jsonb ELSE $6::jsonb END, $7, $8::bigint,
                   now(), $4, 1
                 ON CONFLICT (org_id, id) DO NOTHING`,
                [...values, failed],
              )
            : failed
              ? await k.query(
                  `/* pipeshub:conversation.citation_verifications_record_attempt */ UPDATE conversation.citation_verifications
                   SET last_attempt_at = now(), last_attempt_status = $4, version = version + 1
                   WHERE org_id = $1 AND id = $2 AND citation_id = $3 AND version = $5::bigint
                     AND verified_revision IS NOT DISTINCT FROM $6::text`,
                  [
                    orgId,
                    values[1],
                    result.citationId,
                    result.status,
                    read.version,
                    read.verifiedRevision,
                  ],
                )
              : await k.query(
                  `/* pipeshub:conversation.citation_verifications_record */ UPDATE conversation.citation_verifications
                   SET status = $4, last_verified_at = now(), verified_revision = $5, checks = $6::jsonb, policy_mode = $7,
                     policy_max_age_ms = $8::bigint, last_attempt_at = now(), last_attempt_status = $4, version = version + 1
                   WHERE org_id = $1 AND id = $2 AND citation_id = $3 AND version = $9::bigint
                     AND verified_revision IS NOT DISTINCT FROM $10::text`,
                  [...values, read.version, read.verifiedRevision],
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
    typeof d.version !== 'number' ||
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
    last_attempt_at: d.lastAttemptAt ?? null,
    last_attempt_status: d.lastAttemptStatus ?? null,
    version: d.version,
  };
}
