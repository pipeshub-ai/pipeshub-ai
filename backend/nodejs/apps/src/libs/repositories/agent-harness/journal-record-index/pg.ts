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
}

const refOf = (row: RefRow): JournalRecordRef => ({
  recordId: row.record_id,
  sessionId: row.session_id,
  streamId: row.stream_id,
  runId: row.run_id,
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
    await orgOrJobsUnit(tx, orgId, REASON, { write: true }, (k) =>
      k.query(
        `/* pipeshub:harness.journal_record_refs_record */ INSERT INTO harness.journal_record_refs
           (org_id, record_id, stream_id, run_id, session_id, region)
         SELECT $1, r, st, ru, se, $6 FROM unnest($2::text[], $3::text[], $4::text[], $5::text[]) AS u(r, st, ru, se)
         ON CONFLICT (org_id, record_id, stream_id, run_id) DO NOTHING`,
        [
          orgId,
          refs.map((r) => r.recordId),
          refs.map((r) => r.streamId),
          refs.map((r) => r.runId),
          refs.map((r) => r.sessionId),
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
          `/* pipeshub:harness.journal_record_refs_find */ SELECT record_id, session_id, stream_id, run_id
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
    recordIds: readonly string[],
  ): Promise<void> {
    if (recordIds.length === 0) return;
    await orgOrJobsUnit(undefined, orgId, REASON, { write: true }, (k) =>
      k.query(
        `/* pipeshub:harness.journal_record_refs_forget */ DELETE FROM harness.journal_record_refs
          WHERE org_id = $1 AND record_id = ANY($2::text[]) AND stream_id = $3`,
        [orgId, [...recordIds], streamId],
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
