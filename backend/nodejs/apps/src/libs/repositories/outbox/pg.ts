/**
 * PostgreSQL implementation of the outbox repository (`DOC_STORE=postgres`). A request appends in its own unit (so the
 * event commits or rolls back with the change that caused it); the dispatcher is a job: it claims and settles the rows of
 * every org as the jobs role. Claims are `FOR UPDATE SKIP LOCKED`, so several dispatchers never take the same row, and a
 * row is held back while an older one about the same entity (`ordering_key`) is undelivered.
 */
import { system, orgContextStorage } from '../../context/orgContext';
import { withRequestIdHeader } from '../../context/request-context';
import { Tx as PgKernelTx, withJobsUow } from '../../db';
import { InternalServerError } from '../../errors/http.errors';
import { stripNul } from '../strip-nul';
import { fill, inUnit } from '../pg-util';
import type { Tx } from '../uow';
import type {
  ClaimOptions,
  NewOutboxEvent,
  OutboxEventRow,
  OutboxRepository,
  OutboxStatus,
} from './types';
import type { Importable, ImportStats, NeutralDoc } from '../import';
import { importOutboxDocs } from './pg-import';
import { kernelTx } from '../pg';
import { outboxAppended } from './wake';

interface Row {
  id: string;
  topic: string;
  msg_key: string;
  ordering_key: string;
  value: string;
  headers: Record<string, string> | null;
  status: OutboxStatus;
  attempts: number;
  next_attempt_at: Date;
  claimed_at: Date | null;
  last_error: string | null;
  published_at: Date | null;
  created_at: Date;
  updated_at: Date;
}

const COLS = `o.id, o.topic, o.msg_key, o.ordering_key, o.value, o.headers, o.status, o.attempts, o.next_attempt_at, o.claimed_at,
  o.last_error, o.published_at, o.created_at, o.updated_at`;

function toRow(r: Row): OutboxEventRow {
  const o: OutboxEventRow = {
    _id: r.id,
    topic: r.topic,
    key: r.msg_key,
    orderingKey: r.ordering_key,
    value: r.value,
    status: r.status,
    attempts: r.attempts,
    nextAttemptAt: r.next_attempt_at,
    createdAt: r.created_at,
    updatedAt: r.updated_at,
  };
  if (r.headers !== null) o.headers = r.headers;
  if (r.claimed_at !== null) o.claimedAt = r.claimed_at;
  if (r.last_error !== null) o.lastError = r.last_error;
  if (r.published_at !== null) o.publishedAt = r.published_at;
  return o;
}

/** Cross-org work as the jobs role. The dispatcher's timer has no org context; that is what a system context is for. */
function inJobs<T>(fn: (k: PgKernelTx) => Promise<T>): Promise<T> {
  const run = (): Promise<T> => withJobsUow({ write: true }, fn);
  return orgContextStorage.getStore() ? run() : system('outbox', run);
}

/**
 * Wakes this process's dispatchers once `k` commits: before then the row cannot be claimed, and after a rollback it is
 * gone. Other processes still find it at their next poll.
 */
const wakeAfterCommit = (k: PgKernelTx): void => {
  // a unit that cannot run commit hooks (a test's fake kernel) leaves the rows to the poll
  if (typeof k.afterCommit === 'function') k.afterCommit(outboxAppended);
};

/** Row ids are a database sequence; anything else matches nothing. */
const idOf = (id: string): string | undefined =>
  /^\d{1,18}$/.test(id) ? id : undefined;

export class PgOutboxRepository implements OutboxRepository, Importable {
  /** The migration copy: documents as they were stored (see ./pg-import.ts). */
  importBatch(
    _collection: string,
    docs: NeutralDoc[],
    tx: Tx,
  ): Promise<ImportStats> {
    return importOutboxDocs(kernelTx(tx), docs);
  }
  async append(event: NewOutboxEvent, tx?: Tx): Promise<void> {
    await inUnit(tx, { write: true }, async (k) => {
      if (!k.orgId)
        throw new InternalServerError(
          'an outbox event is appended inside an organisation',
        );
      const e = stripNul(
        { ...event, headers: withRequestIdHeader(event.headers) },
        'outbox',
        'event',
      );
      wakeAfterCommit(k);
      await k.query(
        `/* pipeshub:platform.outbox_append */ INSERT INTO platform.outbox
           (org_id, topic, msg_key, ordering_key, value, headers, status, attempts, next_attempt_at, created_at, updated_at)
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $10)`,
        [
          k.orgId,
          e.topic,
          e.key,
          e.orderingKey,
          e.value,
          e.headers === undefined ? null : JSON.stringify(e.headers),
          e.status,
          e.attempts,
          e.nextAttemptAt,
          new Date(),
        ],
      );
    });
  }

  async appendMany(events: readonly NewOutboxEvent[], tx?: Tx): Promise<void> {
    if (events.length === 0) return;
    await inUnit(tx, { write: true }, async (k) => {
      if (!k.orgId)
        throw new InternalServerError(
          'an outbox event is appended inside an organisation',
        );
      const rows = events.map((event) =>
        stripNul(
          { ...event, headers: withRequestIdHeader(event.headers) },
          'outbox',
          'event',
        ),
      );
      wakeAfterCommit(k);
      // One statement for the whole write, however many conversations it changed; ids follow the order given.
      await k.query(
        `/* pipeshub:platform.outbox_append_many */ INSERT INTO platform.outbox
           (org_id, topic, msg_key, ordering_key, value, headers, status, attempts, next_attempt_at, created_at, updated_at)
         SELECT $1, e.topic, e.msg_key, e.ordering_key, e.value, e.headers::jsonb, e.status, e.attempts, e.next_attempt_at, $10, $10
           FROM unnest($2::text[], $3::text[], $4::text[], $5::text[], $6::text[], $7::text[], $8::int[], $9::timestamptz[])
             WITH ORDINALITY AS e(topic, msg_key, ordering_key, value, headers, status, attempts, next_attempt_at, n)
          ORDER BY e.n`,
        [
          k.orgId,
          rows.map((e) => e.topic),
          rows.map((e) => e.key),
          rows.map((e) => e.orderingKey),
          rows.map((e) => e.value),
          rows.map((e) =>
            e.headers === undefined ? null : JSON.stringify(e.headers),
          ),
          rows.map((e) => e.status),
          rows.map((e) => e.attempts),
          rows.map((e) => e.nextAttemptAt),
          new Date(),
        ],
      );
    });
  }

  /** As the jobs role, as the dispatcher settles rows: a request's role may only append. */
  eraseTopicForOrg(
    orgId: string,
    topic: string,
    limit: number,
  ): Promise<number> {
    if (limit <= 0) return Promise.resolve(0);
    return inJobs(async (k) => {
      const r = await k.query(
        `/* pipeshub:platform.outbox_erase_topic_for_org */ DELETE FROM platform.outbox o
           WHERE (o.org_id, o.id) IN (SELECT org_id, id FROM platform.outbox
             WHERE org_id = $1 AND topic = $2 LIMIT $3)`,
        [orgId, topic, limit],
      );
      return r.rowCount ?? 0;
    });
  }

  // `candidateBatch` and `maxScan` bound a walk past blocked rows on Mongo; here the guard is part of the one statement.
  async claimNext(opts: ClaimOptions): Promise<OutboxEventRow | null> {
    const now = new Date();
    return inJobs(async (k) => {
      const { rows } = await k.query<Row>(
        fill(
          `/* pipeshub:platform.outbox_claim */ WITH c AS (
           SELECT o.org_id, o.id FROM platform.outbox o
            WHERE ((o.status = 'pending' AND o.next_attempt_at <= $1) OR (o.status = 'publishing' AND o.claimed_at <= $2))
              AND ($3::text[] IS NULL OR o.topic = ANY($3::text[])) AND ($4::text[] IS NULL OR o.topic <> ALL($4::text[]))
              AND NOT EXISTS (SELECT 1 FROM platform.outbox p WHERE p.ordering_key = o.ordering_key AND (p.created_at, p.id) < (o.created_at, o.id)
                                AND p.status IN ('pending', 'publishing', 'failed'))
            ORDER BY o.created_at, o.id LIMIT 1 FOR UPDATE OF o SKIP LOCKED)
         UPDATE platform.outbox o SET status = 'publishing', claimed_at = $1, updated_at = $1 FROM c
          WHERE o.org_id = c.org_id AND o.id = c.id RETURNING @{COLS}`,
          { COLS },
        ),
        [
          now,
          new Date(now.getTime() - opts.leaseMs),
          opts.topics?.only ? [...opts.topics.only] : null,
          opts.topics?.except ? [...opts.topics.except] : null,
        ],
      );
      return rows[0] ? toRow(rows[0]) : null;
    });
  }

  async claimBatch(
    opts: ClaimOptions,
    limit: number,
  ): Promise<OutboxEventRow[]> {
    const now = new Date();
    return inJobs(async (k) => {
      // claimNext's statement with a larger LIMIT: the hold-back rule already leaves at most one row per entity
      const { rows } = await k.query<Row>(
        fill(
          `/* pipeshub:platform.outbox_claim_batch */ WITH c AS (
           SELECT o.org_id, o.id FROM platform.outbox o
            WHERE ((o.status = 'pending' AND o.next_attempt_at <= $1) OR (o.status = 'publishing' AND o.claimed_at <= $2))
              AND ($3::text[] IS NULL OR o.topic = ANY($3::text[])) AND ($4::text[] IS NULL OR o.topic <> ALL($4::text[]))
              AND NOT EXISTS (SELECT 1 FROM platform.outbox p WHERE p.ordering_key = o.ordering_key AND (p.created_at, p.id) < (o.created_at, o.id)
                                AND p.status IN ('pending', 'publishing', 'failed'))
            ORDER BY o.created_at, o.id LIMIT $5 FOR UPDATE OF o SKIP LOCKED)
         UPDATE platform.outbox o SET status = 'publishing', claimed_at = $1, updated_at = $1 FROM c
          WHERE o.org_id = c.org_id AND o.id = c.id RETURNING @{COLS}`,
          { COLS },
        ),
        [
          now,
          new Date(now.getTime() - opts.leaseMs),
          opts.topics?.only ? [...opts.topics.only] : null,
          opts.topics?.except ? [...opts.topics.except] : null,
          Math.max(1, Math.floor(limit)),
        ],
      );
      return rows
        .map(toRow)
        .sort(
          (a, b) =>
            a.createdAt.getTime() - b.createdAt.getTime() ||
            Number(a._id) - Number(b._id),
        );
    });
  }

  async markPublishedMany(ids: readonly string[]): Promise<void> {
    const n = ids.map(idOf).filter((id): id is string => id !== undefined);
    if (n.length === 0) return;
    await inJobs((k) =>
      k.query(
        `/* pipeshub:platform.outbox_published_many */ UPDATE platform.outbox SET status = 'published', published_at = $2, updated_at = $2,
           claimed_at = NULL, last_error = NULL WHERE id = ANY($1::bigint[])`,
        [n, new Date()],
      ),
    );
  }

  async markPublished(id: string): Promise<void> {
    const n = idOf(id);
    if (!n) return;
    await inJobs((k) =>
      k.query(
        `/* pipeshub:platform.outbox_published */ UPDATE platform.outbox SET status = 'published', published_at = $2, updated_at = $2,
           claimed_at = NULL, last_error = NULL WHERE id = $1`,
        [n, new Date()],
      ),
    );
  }

  async markFailed(
    id: string,
    failure: { attempts: number; nextAttemptAt: Date; lastError: string },
  ): Promise<void> {
    const n = idOf(id);
    if (!n) return;
    await inJobs((k) =>
      k.query(
        `/* pipeshub:platform.outbox_failed */ UPDATE platform.outbox SET status = 'pending', attempts = $2, next_attempt_at = $3,
           last_error = $4, claimed_at = NULL, updated_at = $5 WHERE id = $1`,
        [
          n,
          failure.attempts,
          failure.nextAttemptAt,
          stripNul(failure.lastError, 'outbox', 'last_error'),
          new Date(),
        ],
      ),
    );
  }

  /** As the jobs role, as the dispatcher settles rows: a request's role may only append. */
  eraseDeliveredForOrg(orgId: string, limit: number): Promise<number> {
    if (limit <= 0) return Promise.resolve(0);
    return inJobs(async (k) => {
      const r = await k.query(
        `/* pipeshub:platform.outbox_erase_delivered_for_org */ DELETE FROM platform.outbox o
           WHERE (o.org_id, o.id) IN (SELECT org_id, id FROM platform.outbox
             WHERE org_id = $1 AND status IN ('published', 'failed') LIMIT $2)`,
        [orgId, limit],
      );
      return r.rowCount ?? 0;
    });
  }

  deleteAllForOrg(orgId: string): Promise<number> {
    return inJobs(async (k) => {
      const r = await k.query(
        `/* pipeshub:platform.outbox_delete_all_for_org */ DELETE FROM platform.outbox WHERE org_id = $1`,
        [orgId],
      );
      return r.rowCount ?? 0;
    });
  }

  async countForOrg(orgId: string): Promise<number> {
    const { rows } = await inJobs((k) =>
      k.query<{ n: string }>(
        `/* pipeshub:platform.outbox_count_for_org */ SELECT count(*) AS n FROM platform.outbox WHERE org_id = $1`,
        [orgId],
      ),
    );
    return Number(rows[0]?.n ?? 0);
  }

  async statusCounts(): Promise<Record<OutboxStatus, number>> {
    const counts: Record<OutboxStatus, number> = {
      pending: 0,
      publishing: 0,
      published: 0,
      failed: 0,
    };
    const { rows } = await inJobs((k) =>
      k.query<{ status: OutboxStatus; n: string }>(
        `/* pipeshub:platform.outbox_counts */ SELECT status, count(*) AS n FROM platform.outbox GROUP BY status`,
      ),
    );
    for (const r of rows) counts[r.status] = Number(r.n);
    return counts;
  }
}
