import type { SealedContent } from '../../../../modules/agent-harness/domain/data-protection';
import type { PayloadRef } from '../../../../modules/agent-harness/domain/journal';
import type {
  JournalRecordIndex,
  JournalRecordRef,
  StoredEventContent,
} from '../../../../modules/agent-harness/ports/journal-record-index';
import type { Tx } from '../../uow';
import { orgOrJobsUnit } from '../pg-documents/org-or-jobs';
import { docParam, orgUnit, rowRegion } from '../pg-documents/pg';
import { pgPayloadId } from '../payload-store/pg';

const REASON = 'journal record index';

interface RefRow {
  record_id: string;
  session_id: string;
  stream_id: string;
  run_id: string;
  last_seq: string;
}

const refOf = (row: RefRow): JournalRecordRef => ({
  recordId: row.record_id,
  sessionId: row.session_id,
  streamId: row.stream_id,
  runId: row.run_id,
  seq: Number(row.last_seq),
});

/**
 * The journal's record index on PostgreSQL (`harness.journal_record_refs`) and the content rewrite of
 * `harness.session_events`.
 */
export class PgJournalRecordIndex implements JournalRecordIndex<Tx> {
  async record(
    orgId: string,
    refs: readonly JournalRecordRef[],
    tx?: Tx,
  ): Promise<void> {
    if (refs.length === 0) return;
    // One row per key: an upsert that meets its own key twice is refused.
    const rows = new Map<string, JournalRecordRef>();
    for (const ref of refs) {
      const key = JSON.stringify([ref.recordId, ref.streamId, ref.runId]);
      const held = rows.get(key);
      if (held === undefined || held.seq < ref.seq) rows.set(key, ref);
    }
    const unique = [...rows.values()];
    // An update, not DO NOTHING: it locks the row, so a concurrent forget waits for this append and keeps its ref.
    await orgOrJobsUnit(tx, orgId, REASON, { write: true }, (k) =>
      k.query(
        `/* pipeshub:harness.journal_record_refs_record */ INSERT INTO harness.journal_record_refs AS r
           (org_id, record_id, stream_id, run_id, session_id, last_seq, region)
         SELECT $1, rec, st, ru, se, sq, $7
           FROM unnest($2::text[], $3::text[], $4::text[], $5::text[], $6::bigint[]) AS u(rec, st, ru, se, sq)
         ON CONFLICT (org_id, record_id, stream_id, run_id) DO UPDATE SET last_seq = greatest(r.last_seq, excluded.last_seq)`,
        [
          orgId,
          unique.map((r) => r.recordId),
          unique.map((r) => r.streamId),
          unique.map((r) => r.runId),
          unique.map((r) => r.sessionId),
          unique.map((r) => r.seq),
          rowRegion(),
        ],
      ),
    );
  }

  find(
    orgId: string,
    recordIds: readonly string[],
  ): Promise<JournalRecordRef[]> {
    if (recordIds.length === 0) return Promise.resolve([]);
    return orgOrJobsUnit(
      undefined,
      orgId,
      REASON,
      { write: false },
      async (k) => {
        const { rows } = await k.query<RefRow>(
          `/* pipeshub:harness.journal_record_refs_find */ SELECT record_id, session_id, stream_id, run_id, last_seq::text
           FROM harness.journal_record_refs WHERE org_id = $1 AND record_id = ANY($2::text[])`,
          [orgId, [...recordIds]],
        );
        return rows.map(refOf);
      },
    );
  }

  async forget(
    orgId: string,
    streamId: string,
    refs: readonly Pick<JournalRecordRef, 'recordId' | 'runId'>[],
    throughSeq: number,
  ): Promise<void> {
    if (refs.length === 0) return;
    await orgOrJobsUnit(undefined, orgId, REASON, { write: true }, (k) =>
      k.query(
        `/* pipeshub:harness.journal_record_refs_forget */ DELETE FROM harness.journal_record_refs r
          USING unnest($3::text[], $4::text[]) AS u(rec, ru)
          WHERE r.org_id = $1 AND r.stream_id = $2 AND r.record_id = u.rec AND r.run_id = u.ru AND r.last_seq <= $5`,
        [
          orgId,
          streamId,
          refs.map((ref) => ref.recordId),
          refs.map((ref) => ref.runId),
          throughSeq,
        ],
      ),
    );
  }

  recordIdsAfter(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<{ recordIds: string[]; next: string | null }> {
    return orgOrJobsUnit(
      undefined,
      orgId,
      REASON,
      { write: false },
      async (k) => {
        const { rows } = await k.query<{ record_id: string }>(
          `/* pipeshub:harness.journal_record_refs_page */ SELECT record_id FROM harness.journal_record_refs
          WHERE org_id = $1 AND ($2::text IS NULL OR record_id > $2::text)
          ORDER BY record_id, stream_id LIMIT $3`,
          [orgId, after, limit],
        );
        const last = rows[rows.length - 1]?.record_id;
        return {
          recordIds: [...new Set(rows.map((r) => r.record_id))],
          next: rows.length === limit && last !== undefined ? last : null,
        };
      },
    );
  }

  unindexedStreams(orgId: string, limit: number): Promise<string[]> {
    return orgOrJobsUnit(
      undefined,
      orgId,
      REASON,
      { write: false },
      async (k) => {
        const { rows } = await k.query<{ stream_id: string }>(
          `/* pipeshub:harness.stream_counters_unindexed */ SELECT stream_id FROM harness.stream_counters
          WHERE org_id = $1 AND refs_indexed IS NOT TRUE LIMIT $2`,
          [orgId, limit],
        );
        return rows.map((r) => r.stream_id);
      },
    );
  }

  async markIndexed(orgId: string, streamId: string): Promise<void> {
    await orgOrJobsUnit(undefined, orgId, REASON, { write: true }, (k) =>
      k.query(
        `/* pipeshub:harness.stream_counters_indexed */ UPDATE harness.stream_counters SET refs_indexed = true
          WHERE org_id = $1 AND stream_id = $2`,
        [orgId, streamId],
      ),
    );
  }

  rewrite(
    tx: Tx,
    orgId: string,
    event: { streamId: string; seq: number },
    was: StoredEventContent,
    next: { sealed: SealedContent } | { payloadRef: PayloadRef },
  ): Promise<boolean> {
    return orgUnit(tx, orgId, { write: true }, async (k) => {
      const written = await k.query(
        `/* pipeshub:harness.session_events_rewrite */ UPDATE harness.session_events SET doc = doc || $4::jsonb
          WHERE org_id = $1 AND stream_id = $2 AND seq = $3 AND (doc->>'erased') IS DISTINCT FROM 'true'
            AND ($5::text IS NULL OR doc->'sealed'->>'ct' = $5::text)
            AND ($6::text IS NULL OR doc->'payloadRef'->>'hash' = $6::text)`,
        [
          orgId,
          event.streamId,
          event.seq,
          docParam(next),
          was.ct ?? null,
          was.payloadHash ?? null,
        ],
      );
      return (written.rowCount ?? 0) === 1;
    });
  }

  async markRewritten(
    orgId: string,
    streamId: string,
    runId: string,
  ): Promise<void> {
    await orgOrJobsUnit(
      undefined,
      orgId,
      REASON,
      { write: true },
      async (k) => {
        // The counter row's lock orders stamps of the stream: every stamp is a value no other stamp of the stream gets.
        const { rows } = await k.query<{ rev: string }>(
          `/* pipeshub:harness.stream_counters_rev */ UPDATE harness.stream_counters
            SET rev = GREATEST(COALESCE(rev, 0), (
              SELECT COALESCE(MAX((e.doc->>'rev')::bigint), 0) FROM harness.session_events e
               WHERE e.org_id = $1 AND e.run_id = $3)) + 1
          WHERE org_id = $1 AND stream_id = $2
          RETURNING rev::text`,
          [orgId, streamId, runId],
        );
        const rev = rows[0]?.rev;
        if (rev === undefined) return;
        await k.query(
          `/* pipeshub:harness.session_events_mark_rewritten */ UPDATE harness.session_events
            SET doc = doc || jsonb_build_object('rev', GREATEST(COALESCE((doc->>'rev')::bigint, 0), $3::bigint))
          WHERE org_id = $1 AND run_id = $2`,
          [orgId, runId, rev],
        );
      },
    );
  }

  async dropPayloads(
    tx: Tx,
    orgId: string,
    refs: readonly string[],
  ): Promise<void> {
    const ids = refs.flatMap((ref) => {
      const id = pgPayloadId(orgId, ref);
      return id === null ? [] : [id];
    });
    if (ids.length === 0) return;
    await orgUnit(tx, orgId, { write: true }, (k) =>
      k.query(
        `/* pipeshub:harness.journal_payloads_drop */ DELETE FROM harness.journal_payloads
          WHERE org_id = $1 AND id = ANY($2::text[])`,
        [orgId, ids],
      ),
    );
  }
}
