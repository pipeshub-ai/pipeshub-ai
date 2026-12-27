/**
 * PostgreSQL implementation of the reset-link repository (`DOC_STORE=postgres`). Claiming is an insert that does nothing on a
 * duplicate and reports whether it wrote the row: of two simultaneous requests exactly one gets `true`. The link names its
 * organisation (the signed link carries it), so the claim runs in that organisation's unit of work.
 */
import { assertOrg, inUnit } from '../pg-util';
import type { ResetLinkRepository } from './types';
import type { Tx } from '../uow';
import { kernelTx } from '../pg';
import type { Importable, ImportStats, NeutralDoc } from '../import';
import { importResetLinkDocs } from './pg-import';

export class PgResetLinkRepository implements ResetLinkRepository, Importable {
  /** The migration copy: see ./pg-import. */
  importBatch(
    collection: string,
    docs: NeutralDoc[],
    tx: Tx,
  ): Promise<ImportStats> {
    return importResetLinkDocs(kernelTx(tx), collection, docs);
  }
  async claim(input: {
    linkHash: string;
    userId: string;
    orgId: string;
    expiresAt: Date;
  }): Promise<boolean> {
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, input.orgId);
      const now = new Date();
      const { rows } = await k.query(
        `/* pipeshub:identity.reset_link_claim */ INSERT INTO identity.used_reset_links (org_id, link_hash, user_id, expires_at, created_at, updated_at)
          VALUES ($1, $2, $3, $4, $5, $5) ON CONFLICT (org_id, link_hash) DO NOTHING RETURNING link_hash`,
        [k.orgId, input.linkHash, input.userId, input.expiresAt, now],
      );
      return rows.length > 0;
    });
  }

  async release(linkHash: string): Promise<void> {
    await inUnit(undefined, { write: true }, (k) =>
      k.query(
        '/* pipeshub:identity.reset_link_release */ DELETE FROM identity.used_reset_links l WHERE l.org_id = $1 AND l.link_hash = $2',
        [k.orgId, linkHash],
      ),
    );
  }

  async deleteForUser(orgId: string, userId: string): Promise<number> {
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rowCount } = await k.query(
        '/* pipeshub:identity.reset_link_delete_for_user */ DELETE FROM identity.used_reset_links l WHERE l.org_id = $1 AND l.user_id = $2',
        [k.orgId, userId],
      );
      return rowCount ?? 0;
    });
  }
}
