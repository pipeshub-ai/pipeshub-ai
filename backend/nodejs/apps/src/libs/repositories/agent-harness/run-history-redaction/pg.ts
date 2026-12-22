import {
  HISTORY_FIELDS,
  type RunHistoryRedactionStore,
  type StoredHistoryFields,
  type StoredRunHistory,
} from '../../../../modules/agent-harness/ports/run-history-redaction';
import type { Tx } from '../../uow';
import type { ConversationRepository } from '../../conversation/types';
import { PgConversationRepository } from '../../conversation/pg';
import { REDACT_PAGE } from '../../conversation/record-redaction';
import { orgOrJobsUnit } from '../pg-documents/org-or-jobs';

const REASON = 'run history redaction';

const pages = <T>(list: readonly T[]): T[][] => {
  const out: T[][] = [];
  for (let i = 0; i < list.length; i += REDACT_PAGE)
    out.push(list.slice(i, i + REDACT_PAGE));
  return out;
};

/** A field as a parameter: null when absent, so `IS NOT DISTINCT FROM` also requires it to be still absent. */
const param = (value: unknown): string | null =>
  value === undefined ? null : JSON.stringify(value);

/**
 * `RunHistoryRedactionStore` on PostgreSQL: `conversation.citations` and `conversation.chat_messages`,
 * `harness.runs` (its document's `input`) and `harness.memories`.
 */
export class PgRunHistoryRedactionStore implements RunHistoryRedactionStore<Tx> {
  /** The conversation repository of the same store: the reads that find a record's rows go through it. */
  constructor(
    private readonly conversations: Pick<
      ConversationRepository,
      'rowsNamingRecords'
    > = new PgConversationRepository(),
  ) {}

  namingRows(
    orgId: string,
    recordIds: readonly string[],
  ): Promise<{ rowIds: string[]; sessionIds: string[] }> {
    // Conversations are read through their repository (the write seam), not here.
    return this.conversations.rowsNamingRecords(orgId, recordIds);
  }

  runsWithHistory(
    orgId: string,
    sessionIds: readonly string[],
  ): Promise<StoredRunHistory[]> {
    if (sessionIds.length === 0) return Promise.resolve([]);
    return orgOrJobsUnit(
      undefined,
      orgId,
      REASON,
      { write: false },
      async (k) => {
        const out: StoredRunHistory[] = [];
        for (const page of pages(sessionIds)) {
          const { rows } = await k.query<{
            run_id: string;
            session_id: string;
            previous: unknown;
            sealed: unknown;
            ref: unknown;
          }>(
            `/* pipeshub:harness.run_history_redaction_runs */ SELECT run_id, session_id,
              doc->'input'->'previousConversations' AS previous, doc->'input'->'historySealed' AS sealed,
              doc->'input'->'historyRef' AS ref
            FROM harness.runs
            WHERE org_id = $1 AND session_id = ANY($2::text[])
              AND (doc->'input' ? 'historyRef' OR doc->'input' ? 'historySealed'
                   OR (jsonb_typeof(doc->'input'->'previousConversations') = 'array'
                       AND doc->'input'->'previousConversations' <> '[]'::jsonb))`,
            [orgId, page],
          );
          for (const r of rows) {
            const history: StoredHistoryFields = {};
            if (r.previous !== null) history.previousConversations = r.previous;
            if (r.sealed !== null) history.historySealed = r.sealed;
            if (r.ref !== null) history.historyRef = r.ref;
            out.push({ runId: r.run_id, sessionId: r.session_id, history });
          }
        }
        return out;
      },
    );
  }

  replaceHistory(
    tx: Tx,
    orgId: string,
    runId: string,
    before: StoredHistoryFields,
    after: StoredHistoryFields,
  ): Promise<boolean> {
    const next: Record<string, unknown> = {};
    for (const field of HISTORY_FIELDS)
      if (after[field] !== undefined) next[field] = after[field];
    return orgOrJobsUnit(tx, orgId, REASON, { write: true }, async (k) => {
      // A jsonb comparison: what the run holds now, whatever its keys' order.
      const { rows } = await k.query<{ session_id: string }>(
        `/* pipeshub:harness.run_history_redaction_replace */ UPDATE harness.runs
          SET doc = jsonb_set(doc, '{input}',
            ((doc->'input') - 'previousConversations' - 'historySealed' - 'historyRef') || $3::jsonb)
          WHERE org_id = $1 AND run_id = $2
            AND doc->'input'->'previousConversations' IS NOT DISTINCT FROM $4::jsonb
            AND doc->'input'->'historySealed' IS NOT DISTINCT FROM $5::jsonb
            AND doc->'input'->'historyRef' IS NOT DISTINCT FROM $6::jsonb
          RETURNING session_id`,
        [
          orgId,
          runId,
          JSON.stringify(next),
          param(before.previousConversations),
          param(before.historySealed),
          param(before.historyRef),
        ],
      );
      const sessionId = rows[0]?.session_id;
      if (sessionId === undefined) return false;
      // The admission receipt keeps the run's input for a retried admit: it gets the same history, its key and
      // payload hash as they were, so the retry still resolves to this admission.
      await k.query(
        `/* pipeshub:harness.run_history_redaction_receipt */ UPDATE harness.admission_receipts
          SET result = jsonb_set(result, '{run,input}',
            ((result->'run'->'input') - 'previousConversations' - 'historySealed' - 'historyRef') || $4::jsonb)
          WHERE org_id = $1 AND session_id = $2 AND result->'run'->>'runId' = $3
            AND jsonb_typeof(result->'run'->'input') = 'object'`,
        [orgId, sessionId, runId, JSON.stringify(next)],
      );
      return true;
    });
  }

  memoriesNaming(
    orgId: string,
    recordIds: readonly string[],
    runIds: readonly string[],
    sessionIds: readonly string[],
  ): Promise<string[]> {
    return orgOrJobsUnit(
      undefined,
      orgId,
      REASON,
      { write: false },
      async (k) => {
        // The label match is the expression `memories_by_source_record` indexes (harness_0015).
        const { rows } = await k.query<{ memory_id: string }>(
          `/* pipeshub:harness.run_history_redaction_memories */ SELECT memory_id FROM harness.memories
          WHERE org_id = $1 AND (
            jsonb_path_query_array(doc, '$.label.sources[*].recordId') ?| $2::text[]
            OR run_id = ANY($3::text[])
            OR (session_id = ANY($4::text[]) AND (doc->'label'->>'complete') IS DISTINCT FROM 'true'))`,
          [orgId, [...recordIds], [...runIds], [...sessionIds]],
        );
        return rows.map((r) => r.memory_id);
      },
    );
  }
}
