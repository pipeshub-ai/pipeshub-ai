/**
 * PostgreSQL implementation of the mail log (`DOC_STORE=postgres`). The row belongs to the org of the unit it is written in:
 * an entry that names another org, or a call with no org at all, is refused (the caller logs that the audit record was not saved).
 */
import { stripNul } from '../strip-nul';
import { asOrg, assertOrg, inUnit, newObjectId } from '../pg-util';
import type { MailLogEntry, MailLogRepository } from './types';
import type { Importable, ImportStats, NeutralDoc } from '../import';
import { importMailDocs } from './pg-import';
import { kernelTx } from '../pg';
import type { Tx } from '../uow';

export class PgMailLogRepository implements MailLogRepository, Importable {
  /** The migration copy: documents as they were stored (see ./pg-import.ts). */
  importBatch(
    _collection: string,
    docs: NeutralDoc[],
    tx: Tx,
  ): Promise<ImportStats> {
    return importMailDocs(kernelTx(tx), docs);
  }
  async record(entry: MailLogEntry): Promise<void> {
    const e = stripNul(entry, 'mail-log', 'entry');
    await inUnit(undefined, { write: true }, async (k) => {
      if (e.orgId !== undefined) assertOrg(k, e.orgId);
      const now = new Date();
      await k.query(
        `/* pipeshub:platform.mail_log_record */ INSERT INTO platform.mail_log
           (org_id, id, created_at, subject, from_address, to_addresses, cc_addresses, email_template_type, updated_at)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $3)`,
        [
          k.orgId,
          newObjectId(),
          now,
          e.subject ?? null,
          e.from,
          e.to ?? [],
          e.cc ?? [],
          e.emailTemplateType,
        ],
      );
    });
  }

  /** In the organisation's own unit (`platform_data_0013`: the app role may delete its rows); partitioned by month, so rows go by key. */
  async purgeBatch(
    orgId: string | null,
    opts: { cutoff: Date; limit: number; dryRun: boolean },
  ): Promise<{ deleted: number }> {
    if (orgId === null) return { deleted: 0 };
    const sql = opts.dryRun
      ? `/* pipeshub:platform.mail_log_purge_count */ SELECT count(*)::int AS n FROM
           (SELECT 1 FROM platform.mail_log WHERE org_id = $1 AND created_at < $2 LIMIT $3) c`
      : `/* pipeshub:platform.mail_log_purge */ WITH gone AS (DELETE FROM platform.mail_log WHERE (org_id, created_at, id) IN
           (SELECT org_id, created_at, id FROM platform.mail_log WHERE org_id = $1 AND created_at < $2 ORDER BY created_at LIMIT $3) RETURNING 1)
         SELECT count(*)::int AS n FROM gone`;
    return asOrg(orgId, () =>
      inUnit(undefined, { write: !opts.dryRun, fresh: true }, async (k) => {
        const { rows } = await k.query<{ n: number }>(sql, [
          k.orgId,
          opts.cutoff,
          opts.limit,
        ]);
        return { deleted: rows[0]?.n ?? 0 };
      }),
    );
  }
}
