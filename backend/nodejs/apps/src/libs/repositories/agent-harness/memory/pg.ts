import {
  MemoryCitation,
  citingLimit,
  CorrectionPrecondition,
  correctionPreconditionOf,
  definedOf,
  MemoryEntry,
  MemoryPrecondition,
  MemoryStatus,
  meetsHeld,
  preconditionOf,
} from '../../../../modules/agent-harness/domain/memory';
import type { MemoryTombstone } from '../../../../modules/agent-harness/domain/memory-tombstones';
import {
  CitingPage,
  MemoryChange,
  MemoryDeletePrecondition,
  MemoryEraser,
  MemoryFilter,
  MemoryStore,
  PendingRun,
  PendingRunsOptions,
  ReplacedMemory,
} from '../../../../modules/agent-harness/ports/memory-store';
import { Params } from '../../pg-util';
import { crossOrgUnit } from '../pg-documents/ambient';
import { orgOrJobsUnit } from '../pg-documents/org-or-jobs';
import {
  decodeDoc,
  docParam,
  rowRegion,
  type PgKernelTx,
} from '../pg-documents/pg';

const REASON = 'memories';

/**
 * `citing`'s statement: $1 org, $2 record, $3 limit, $4 the last id answered. Equality on `memory_cited_records`' btree
 * (harness_0017), which row security lets the planner use; a containment test over `doc->'citations'` it cannot.
 */
export const citingQuery = (after: boolean): string =>
  `/* pipeshub:harness.memories_citing */ SELECT m.doc FROM harness.memory_cited_records r
   JOIN harness.memories m ON m.org_id = r.org_id AND m.memory_id = r.memory_id
   WHERE r.org_id = $1 AND r.record_id = $2${after ? ' AND r.memory_id > $4 AND m.memory_id > $4' : ''}
   ORDER BY r.memory_id LIMIT $3`;

const entryOf = (doc: unknown): MemoryEntry => decodeDoc<MemoryEntry>(doc);

/** A `held` precondition over parameters `$n`..`$n+2` (`heldParams`): absent, any review state. */
const heldSql = (n: number): string =>
  `(NOT $${n}::boolean OR (CASE WHEN $${n + 1}::boolean
    THEN doc->>'settleReason' = 'target_changed' AND doc->>'currentHead' IS NOT DISTINCT FROM $${n + 2}::text
    ELSE doc->>'settleReason' IS NULL END))`;

const heldParams = (held: MemoryPrecondition['held']): unknown[] => [
  held !== undefined,
  held !== undefined && held !== null,
  held?.currentHead ?? null,
];

/**
 * `MemoryStore` over `harness.memories` (P7.3): a proposal's id is its idempotency key (`ON CONFLICT DO NOTHING`, then
 * the stored one), a guarded update moves a status only from the one expected, and an erasure takes, in its own unit,
 * the memories it matched and everything they superseded (FIX-R2 C2).
 */
export class PgMemoryStore implements MemoryStore, MemoryEraser {
  propose(
    entry: MemoryEntry,
  ): Promise<{ memory: MemoryEntry; created: boolean }> {
    return orgOrJobsUnit(
      undefined,
      entry.orgId,
      REASON,
      { write: true },
      async (k) => {
        const { rowCount } = await k.query(
          `/* pipeshub:harness.memories_propose */ INSERT INTO harness.memories (org_id, memory_id, doc, region)
         VALUES ($1, $2, $3::jsonb, $4)
         ON CONFLICT (org_id, memory_id) DO NOTHING`,
          [entry.orgId, entry.memoryId, docParam(entry), rowRegion()],
        );
        if (rowCount === 1) {
          await this.indexCitations(k, entry);
          return { memory: structuredClone(entry), created: true };
        }
        const stored = await this.one(k, entry.orgId, entry.memoryId);
        if (stored === null)
          throw new Error('memory vanished between insert and read');
        return { memory: stored, created: false };
      },
    );
  }

  /** Memory's reverse index (`harness.memory_cited_records`), in the unit that writes the memory; it goes with the memory by cascade. */
  private async indexCitations(
    k: PgKernelTx,
    entry: MemoryEntry,
  ): Promise<void> {
    const records = [
      ...new Set((entry.citations ?? []).map((c) => c.recordId)),
    ].filter((r): r is string => typeof r === 'string');
    if (records.length === 0) return;
    await k.query(
      `/* pipeshub:harness.memory_cited_records_add */ INSERT INTO harness.memory_cited_records (org_id, record_id, memory_id, region)
       SELECT $1, r, $2, $3 FROM unnest($4::text[]) AS r ON CONFLICT DO NOTHING`,
      [entry.orgId, entry.memoryId, rowRegion(), records],
    );
  }

  get(orgId: string, memoryId: string): Promise<MemoryEntry | null> {
    return orgOrJobsUnit(undefined, orgId, REASON, { write: false }, (k) =>
      this.one(k, orgId, memoryId),
    );
  }

  async byIds(
    orgId: string,
    memoryIds: readonly string[],
  ): Promise<MemoryEntry[]> {
    if (memoryIds.length === 0) return [];
    return orgOrJobsUnit(
      undefined,
      orgId,
      REASON,
      { write: false },
      async (k) => {
        const { rows } = await k.query<{ doc: unknown }>(
          `/* pipeshub:harness.memories_by_ids */ SELECT doc FROM harness.memories
          WHERE org_id = $1 AND memory_id = ANY($2::text[]) ORDER BY memory_id`,
          [orgId, [...new Set(memoryIds)]],
        );
        return rows.map((row) => entryOf(row.doc));
      },
    );
  }

  citing(
    orgId: string,
    recordId: string,
    page: CitingPage,
  ): Promise<MemoryEntry[]> {
    const limit = citingLimit(page.limit);
    if (limit === 0) return Promise.resolve([]);
    return orgOrJobsUnit(
      undefined,
      orgId,
      REASON,
      { write: false },
      async (k) => {
        const { rows } = await k.query<{ doc: unknown }>(
          citingQuery(page.after !== undefined),
          [
            orgId,
            recordId,
            limit,
            ...(page.after !== undefined ? [page.after] : []),
          ],
        );
        return rows.map((row) => entryOf(row.doc));
      },
    );
  }

  citationsByIds(
    orgId: string,
    citationIds: readonly string[],
  ): Promise<MemoryCitation[]> {
    const wanted = [...new Set(citationIds)];
    if (wanted.length === 0) return Promise.resolve([]);
    return orgOrJobsUnit(
      undefined,
      orgId,
      REASON,
      { write: false },
      async (k) => {
        // shortcut: scans the org's cited memories (no index by citation id on PostgreSQL); add one to
        // harness.memory_cited_records when V1.2 makes memory citations common.
        const { rows } = await k.query<{ citation: MemoryCitation }>(
          `/* pipeshub:harness.memory_citations_by_ids */ SELECT DISTINCT ON (c->>'citationId') c AS citation
          FROM harness.memories m CROSS JOIN LATERAL jsonb_array_elements(m.doc->'citations') c
          WHERE m.org_id = $1 AND jsonb_typeof(m.doc->'citations') = 'array' AND c->>'citationId' = ANY($2::text[])
          ORDER BY c->>'citationId', m.memory_id`,
          [orgId, wanted],
        );
        return rows.map((row) => row.citation);
      },
    );
  }

  list(orgId: string, filter: MemoryFilter): Promise<MemoryEntry[]> {
    const p = new Params();
    const where = [`org_id = ${p.add(orgId)}`];
    if (filter.ownerId !== undefined)
      where.push(`owner_id = ${p.add(filter.ownerId)}`);
    if (filter.agentKey !== undefined)
      where.push(`agent_key = ${p.add(filter.agentKey)}`);
    if (filter.runId !== undefined)
      where.push(`run_id = ${p.add(filter.runId)}`);
    if (filter.scopes !== undefined)
      where.push(`scope = ANY(${p.add([...filter.scopes])}::text[])`);
    if (filter.statuses !== undefined)
      where.push(`status = ANY(${p.add([...filter.statuses])}::text[])`);
    if (filter.current === true) where.push('superseded_by IS NULL');
    if (filter.fromNothing === true)
      where.push(
        `doc->'label'->'complete' = 'true'::jsonb AND doc->'label'->'sources' = '[]'::jsonb AND doc->'unnamedReads' = 'false'::jsonb`,
      );
    if (filter.sessionOf !== undefined)
      where.push(
        filter.sessionOf === null
          ? "scope <> 'session'"
          : `(scope <> 'session' OR session_id = ${p.add(filter.sessionOf)})`,
      );
    if (filter.after !== undefined) {
      const at = p.add(filter.after.createdAt);
      where.push(
        `(created_at < ${at} OR (created_at = ${at} AND memory_id > ${p.add(filter.after.memoryId)}))`,
      );
    }
    const limit = p.add(filter.limit);
    return orgOrJobsUnit(
      undefined,
      orgId,
      REASON,
      { write: false },
      async (k) => {
        const { rows } = await k.query<{ doc: unknown }>(
          `/* pipeshub:harness.memories_list */ SELECT doc FROM harness.memories WHERE ${where.join(' AND ')}
          ORDER BY created_at DESC, memory_id LIMIT ${limit}`,
          p.values,
        );
        return rows.map((row) => entryOf(row.doc));
      },
    );
  }

  update(
    orgId: string,
    memoryId: string,
    change: MemoryChange,
    expected?: MemoryEntry['status'] | MemoryPrecondition,
  ): Promise<MemoryEntry | null> {
    const { status, current, held } = preconditionOf(expected);
    return orgOrJobsUnit(
      undefined,
      orgId,
      REASON,
      { write: true },
      async (k) => {
        const { rows } = await k.query<{ doc: unknown }>(
          `/* pipeshub:harness.memories_update */ UPDATE harness.memories SET doc = doc || $3::jsonb
          WHERE org_id = $1 AND memory_id = $2 AND ($4::text IS NULL OR status = $4)
            AND (NOT $5::boolean OR superseded_by IS NULL)
            AND ${heldSql(6)}
          RETURNING doc`,
          [
            orgId,
            memoryId,
            docParam(definedOf(change)),
            status ?? null,
            current === true,
            ...heldParams(held),
          ],
        );
        return rows[0] === undefined ? null : entryOf(rows[0].doc);
      },
    );
  }

  updateCorrection(
    orgId: string,
    memoryId: string,
    change: MemoryChange,
    expected: MemoryStatus | CorrectionPrecondition,
    replaced: ReplacedMemory,
  ): Promise<MemoryEntry | 'replaced_changed' | null> {
    const { status, held } = correctionPreconditionOf(expected);
    return orgOrJobsUnit(
      undefined,
      orgId,
      REASON,
      { write: true },
      async (k) => {
        // Locked first, so two corrections of one memory go one after the other.
        const { rowCount: moves } = await k.query(
          `/* pipeshub:harness.memories_lock_replaced */ SELECT 1 FROM harness.memories
            WHERE org_id = $1 AND memory_id = $2
              AND CASE WHEN $4::boolean THEN status = $5 AND superseded_by IS NULL ELSE superseded_by = $3 END
            FOR UPDATE`,
          [
            orgId,
            replaced.memoryId,
            memoryId,
            replaced.retire,
            replaced.status ?? 'accepted',
          ],
        );
        if (replaced.retire && moves !== 1) {
          // Accepted already, this correction is itself what replaced it: that is the correction moving on.
          const correction = await this.one(k, orgId, memoryId);
          return correction?.status === status &&
            (correction.supersededBy ?? null) === null &&
            meetsHeld(correction, held)
            ? 'replaced_changed'
            : null;
        }
        const { rows } = await k.query<{ doc: unknown }>(
          `/* pipeshub:harness.memories_update_correction */ UPDATE harness.memories SET doc = doc || $3::jsonb
            WHERE org_id = $1 AND memory_id = $2 AND status = $4 AND superseded_by IS NULL AND ${heldSql(5)}
            RETURNING doc`,
          [
            orgId,
            memoryId,
            docParam(definedOf(change)),
            status,
            ...heldParams(held),
          ],
        );
        if (rows[0] === undefined) return null;
        if (moves === 1) {
          await k.query(
            `/* pipeshub:harness.memories_move_replaced */ UPDATE harness.memories SET doc = doc || $3::jsonb
              WHERE org_id = $1 AND memory_id = $2`,
            [
              orgId,
              replaced.memoryId,
              docParam({
                supersededBy: replaced.retire ? memoryId : null,
                updatedAt: change.updatedAt,
              }),
            ],
          );
        }
        return entryOf(rows[0].doc);
      },
    );
  }

  delete(
    orgId: string,
    memoryId: string,
    { content, statuses }: MemoryDeletePrecondition = {},
  ): Promise<boolean> {
    return orgOrJobsUnit(
      undefined,
      orgId,
      REASON,
      { write: true },
      async (k) => {
        const gone = await this.erase(
          k,
          orgId,
          `memory_id = $2 AND ($3::text IS NULL OR doc->>'content' = $3)
            AND ($4::text[] IS NULL OR status = ANY ($4::text[]))`,
          memoryId,
          content ?? null,
          statuses === undefined ? null : [...statuses],
        );
        if (gone.length !== 1) return false;
        await this.eraseSuperseded(k, orgId, gone);
        return true;
      },
    );
  }

  bury(tombstone: MemoryTombstone): Promise<void> {
    return orgOrJobsUnit(
      undefined,
      tombstone.orgId,
      REASON,
      { write: true },
      async (k) => {
        await k.query(
          `/* pipeshub:harness.memory_tombstones_bury */ INSERT INTO harness.memory_tombstones
            (org_id, tombstone_id, owner_id, scope, session_id, buried_at, region, memory_ids)
          VALUES ($1, $2, $3, $4, $5, $6, $7, $8::text[])
          ON CONFLICT (org_id, tombstone_id) DO UPDATE SET memory_ids = ARRAY(
            SELECT DISTINCT unnest(harness.memory_tombstones.memory_ids || EXCLUDED.memory_ids))`,
          [
            tombstone.orgId,
            tombstone.tombstoneId,
            tombstone.ownerId,
            tombstone.scope,
            tombstone.sessionId,
            tombstone.buriedAt,
            rowRegion(),
            tombstone.memoryIds,
          ],
        );
      },
    );
  }

  buried(orgId: string, tombstoneIds: readonly string[]): Promise<Set<string>> {
    if (tombstoneIds.length === 0) return Promise.resolve(new Set());
    return orgOrJobsUnit(
      undefined,
      orgId,
      REASON,
      { write: false },
      async (k) => {
        const { rows } = await k.query<{ tombstone_id: string }>(
          `/* pipeshub:harness.memory_tombstones_buried */ SELECT tombstone_id FROM harness.memory_tombstones
            WHERE org_id = $1 AND tombstone_id = ANY($2::text[])`,
          [orgId, [...tombstoneIds]],
        );
        return new Set(rows.map((row) => row.tombstone_id));
      },
    );
  }

  unbury(
    orgId: string,
    tombstoneId: string,
    keep?: { buriedBy: string },
  ): Promise<void> {
    return orgOrJobsUnit(
      undefined,
      orgId,
      REASON,
      { write: true },
      async (k) => {
        await k.query(
          `/* pipeshub:harness.memory_tombstones_unbury */ DELETE FROM harness.memory_tombstones
            WHERE org_id = $1 AND tombstone_id = $2 AND ($3::text IS NULL OR NOT ($3::text = ANY (memory_ids)))`,
          [orgId, tombstoneId, keep?.buriedBy ?? null],
        );
      },
    );
  }

  withdrawBury(
    orgId: string,
    tombstoneId: string,
    memoryId: string,
  ): Promise<void> {
    return orgOrJobsUnit(
      undefined,
      orgId,
      REASON,
      { write: true },
      async (k) => {
        const { rows } = await k.query<{ memory_ids: string[] }>(
          `/* pipeshub:harness.memory_tombstones_withdraw */ UPDATE harness.memory_tombstones
            SET memory_ids = array_remove(memory_ids, $3)
            WHERE org_id = $1 AND tombstone_id = $2 RETURNING memory_ids`,
          [orgId, tombstoneId, memoryId],
        );
        if (rows[0]?.memory_ids.length !== 0) return;
        await k.query(
          `/* pipeshub:harness.memory_tombstones_lift_empty */ DELETE FROM harness.memory_tombstones
            WHERE org_id = $1 AND tombstone_id = $2 AND cardinality(memory_ids) = 0`,
          [orgId, tombstoneId],
        );
      },
    );
  }

  eraseSession(orgId: string, sessionId: string): Promise<number> {
    return this.eraseWithHistory(
      orgId,
      'session_id = $2',
      sessionId,
      'session_id = $2',
    );
  }

  eraseUser(orgId: string, userId: string): Promise<number> {
    return this.eraseWithHistory(
      orgId,
      'owner_id = $2',
      userId,
      'owner_id = $2',
    );
  }

  pendingRuns(
    before: number,
    limit: number,
    options: PendingRunsOptions = {},
  ): Promise<PendingRun[]> {
    return crossOrgUnit(REASON, { write: false }, async (k) => {
      const { rows } = await k.query<{ org_id: string; run_id: string }>(
        `/* pipeshub:harness.memories_pending_runs */ SELECT org_id, run_id FROM (
            SELECT org_id, run_id, min(created_at) AS first,
                   row_number() OVER (PARTITION BY org_id ORDER BY min(created_at), run_id) AS rank
              FROM harness.memories
             WHERE status = 'pending' AND created_at < $1 AND run_id IS NOT NULL AND NOT (org_id = ANY($3::text[]))
               AND (org_id, run_id) NOT IN (SELECT * FROM unnest($5::text[], $6::text[]))
               AND (org_id, owner_id) NOT IN (SELECT * FROM unnest($7::text[], $8::text[]))
             GROUP BY org_id, run_id
          ) runs
          WHERE $4::int IS NULL OR rank <= $4::int
          ORDER BY first, org_id, run_id LIMIT $2`,
        [
          before,
          Math.max(limit, 1),
          [...(options.skipOrgs ?? [])],
          options.perOrg === undefined ? null : Math.max(options.perOrg, 1),
          (options.skipRuns ?? []).map((run) => run.orgId),
          (options.skipRuns ?? []).map((run) => run.runId),
          (options.skipOwners ?? []).map((who) => who.orgId),
          (options.skipOwners ?? []).map((who) => who.ownerId),
        ],
      );
      return rows.map((row) => ({ orgId: row.org_id, runId: row.run_id }));
    });
  }

  eraseOrg(orgId: string): Promise<number> {
    return orgOrJobsUnit(
      undefined,
      orgId,
      REASON,
      { write: true },
      async (k) => {
        await k.query(
          `/* pipeshub:harness.memory_tombstones_erase_org */ DELETE FROM harness.memory_tombstones WHERE org_id = $1`,
          [orgId],
        );
        const { rowCount } = await k.query(
          `/* pipeshub:harness.memories_erase_org */ DELETE FROM harness.memories WHERE org_id = $1`,
          [orgId],
        );
        return rowCount ?? 0;
      },
    );
  }

  eraseAgent(orgId: string, agentKey: string): Promise<number> {
    return orgOrJobsUnit(
      undefined,
      orgId,
      REASON,
      { write: true },
      async (k) => {
        const { rowCount } = await k.query(
          `/* pipeshub:harness.memories_erase_agent */ DELETE FROM harness.memories
          WHERE org_id = $1 AND scope = 'agent' AND agent_key = $2`,
          [orgId, agentKey],
        );
        return rowCount ?? 0;
      },
    );
  }

  /** `tombstones`: the same predicate over `harness.memory_tombstones`, erased in the same unit (ADR-MEM-03 D4). */
  private eraseWithHistory(
    orgId: string,
    predicate: string,
    value: string,
    tombstones: string,
  ): Promise<number> {
    return orgOrJobsUnit(
      undefined,
      orgId,
      REASON,
      { write: true },
      async (k) => {
        await k.query(
          `/* pipeshub:harness.memory_tombstones_erase */ DELETE FROM harness.memory_tombstones
            WHERE org_id = $1 AND ${tombstones}`,
          [orgId, value],
        );
        const gone = await this.erase(k, orgId, predicate, value);
        if (gone.length === 0) return 0;
        return gone.length + (await this.eraseSuperseded(k, orgId, gone));
      },
    );
  }

  /** Deletes the org's memories `predicate` (on `$2`) matches; their ids. */
  private async erase(
    k: PgKernelTx,
    orgId: string,
    predicate: string,
    ...values: Array<string | string[] | null>
  ): Promise<string[]> {
    const { rows } = await k.query<{ memory_id: string }>(
      `/* pipeshub:harness.memories_erase */ DELETE FROM harness.memories WHERE org_id = $1 AND ${predicate}
        RETURNING memory_id`,
      [orgId, ...values],
    );
    return rows.map((row) => row.memory_id);
  }

  private async eraseSuperseded(
    k: PgKernelTx,
    orgId: string,
    memoryIds: readonly string[],
  ): Promise<number> {
    let count = 0;
    let gone = [...memoryIds];
    while (gone.length > 0) {
      const { rows } = await k.query<{ memory_id: string }>(
        `/* pipeshub:harness.memories_erase_superseded */ DELETE FROM harness.memories
          WHERE org_id = $1 AND superseded_by = ANY($2::text[]) RETURNING memory_id`,
        [orgId, gone],
      );
      gone = rows.map((row) => row.memory_id);
      count += gone.length;
    }
    return count;
  }

  private async one(
    k: PgKernelTx,
    orgId: string,
    memoryId: string,
  ): Promise<MemoryEntry | null> {
    const { rows } = await k.query<{ doc: unknown }>(
      `/* pipeshub:harness.memories_get */ SELECT doc FROM harness.memories WHERE org_id = $1 AND memory_id = $2`,
      [orgId, memoryId],
    );
    return rows[0] === undefined ? null : entryOf(rows[0].doc);
  }
}
