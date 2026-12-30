import type {
  FeedPage,
  MemoryIndexFeed,
} from '../../../../modules/agent-harness/ports/memory-index-feed';
import { pageAsOf } from '../../../../modules/agent-harness/domain/memory-index';
import { crossOrgUnit } from '../pg-documents/ambient';
import { orgOrJobsUnit } from '../pg-documents/org-or-jobs';
import { rowRegion, type PgKernelTx } from '../pg-documents/pg';
import type { Tx } from '../../uow';

const REASON = 'memory_index_feed';

/**
 * `MemoryIndexFeed` over `harness.memory_index_feed`. A mark is one unit: the partition row's increment holds its row
 * lock to commit, so marks of one partition commit in sequence order and a reader that sees sequence `n` sees every
 * content marked at it. A mark made inside a registry write's unit (its `tx`, or the unit open in this async context) is
 * part of that unit. Every statement names `org_id`.
 */
export class PgMemoryIndexFeed implements MemoryIndexFeed<Tx> {
  private unit<T>(
    orgId: string,
    write: boolean,
    fn: (k: PgKernelTx) => Promise<T>,
    tx?: Tx,
  ): Promise<T> {
    return orgOrJobsUnit(tx, orgId, REASON, { write }, fn);
  }

  private async bump(
    k: PgKernelTx,
    orgId: string,
    partitionKey: string,
    reset: boolean,
  ): Promise<number> {
    const { rows } = await k.query<{ seq: string | number }>(
      `/* pipeshub:harness.memory_index_feed_bump */ INSERT INTO harness.memory_index_feed
          (org_id, partition_key, content_key, seq, floor, region) VALUES ($1, $2, '', 1, CASE WHEN $3 THEN 1 ELSE 0 END, $4)
        ON CONFLICT (org_id, partition_key, content_key) DO UPDATE
          SET seq = harness.memory_index_feed.seq + 1,
              floor = CASE WHEN $3 THEN harness.memory_index_feed.seq + 1 ELSE harness.memory_index_feed.floor END
        RETURNING seq`,
      [orgId, partitionKey, reset, rowRegion()],
    );
    return Number(rows[0]?.seq);
  }

  mark(
    orgId: string,
    partitionKey: string,
    contentKeys: readonly string[],
    tx?: Tx,
  ): Promise<number> {
    if (contentKeys.length === 0) return this.seq(orgId, partitionKey);
    return this.unit(
      orgId,
      true,
      async (k) => {
        const seq = await this.bump(k, orgId, partitionKey, false);
        await k.query(
          `/* pipeshub:harness.memory_index_feed_mark */ INSERT INTO harness.memory_index_feed
            (org_id, partition_key, content_key, seq, floor, region)
          SELECT $1, $2, key, $4, 0, $5 FROM unnest($3::text[]) AS u(key)
          ON CONFLICT (org_id, partition_key, content_key) DO UPDATE
            SET seq = GREATEST(harness.memory_index_feed.seq, EXCLUDED.seq)`,
          [
            orgId,
            partitionKey,
            [...new Set(contentKeys)].sort(),
            seq,
            rowRegion(),
          ],
        );
        return seq;
      },
      tx,
    );
  }

  reset(orgId: string, partitionKey: string, tx?: Tx): Promise<number> {
    return this.unit(
      orgId,
      true,
      async (k) => {
        const seq = await this.bump(k, orgId, partitionKey, true);
        await k.query(
          `/* pipeshub:harness.memory_index_feed_reset */ DELETE FROM harness.memory_index_feed
          WHERE org_id = $1 AND partition_key = $2 AND content_key <> ''`,
          [orgId, partitionKey],
        );
        return seq;
      },
      tx,
    );
  }

  seq(orgId: string, partitionKey: string): Promise<number> {
    return this.unit(orgId, false, async (k) => {
      const { rows } = await k.query<{ seq: string | number }>(
        `/* pipeshub:harness.memory_index_feed_seq */ SELECT seq FROM harness.memory_index_feed
          WHERE org_id = $1 AND partition_key = $2 AND content_key = ''`,
        [orgId, partitionKey],
      );
      return Number(rows[0]?.seq ?? 0);
    });
  }

  since(
    orgId: string,
    partitionKey: string,
    after: number,
    limit: number,
  ): Promise<FeedPage | null> {
    return this.unit(orgId, false, (k) =>
      pageAsOf(
        after,
        limit,
        async () => {
          const { rows } = await k.query<{
            seq: string | number;
            floor: string | number;
          }>(
            `/* pipeshub:harness.memory_index_feed_head */ SELECT seq, floor FROM harness.memory_index_feed
              WHERE org_id = $1 AND partition_key = $2 AND content_key = ''`,
            [orgId, partitionKey],
          );
          return {
            seq: Number(rows[0]?.seq ?? 0),
            floor: Number(rows[0]?.floor ?? 0),
          };
        },
        async (from, seq, max) => {
          const { rows } = await k.query<{ content_key: string }>(
            `/* pipeshub:harness.memory_index_feed_since */ SELECT content_key FROM harness.memory_index_feed
              WHERE org_id = $1 AND partition_key = $2 AND content_key <> '' AND seq > $3 AND seq <= $4
              ORDER BY content_key LIMIT $5`,
            [orgId, partitionKey, from, seq, max],
          );
          return rows.map((r) => r.content_key);
        },
      ),
    );
  }

  /** Across orgs, as the jobs role. */
  orgs(): Promise<string[]> {
    return crossOrgUnit(REASON, { write: false }, async (k) => {
      const { rows } = await k.query<{ org_id: string }>(
        `/* pipeshub:harness.memory_index_feed_orgs */ SELECT DISTINCT org_id FROM harness.memory_index_feed ORDER BY org_id`,
      );
      return rows.map((r) => r.org_id);
    });
  }

  eraseOrg(orgId: string): Promise<number> {
    return this.unit(orgId, true, async (k) => {
      const { rowCount } = await k.query(
        `/* pipeshub:harness.memory_index_feed_erase_org */ DELETE FROM harness.memory_index_feed WHERE org_id = $1`,
        [orgId],
      );
      return rowCount ?? 0;
    });
  }
}
