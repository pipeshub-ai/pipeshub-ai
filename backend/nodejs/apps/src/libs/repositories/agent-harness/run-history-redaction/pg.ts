import {
  HISTORY_FIELDS,
  type RunHistoryRedactionStore,
  type StoredHistoryFields,
  type StoredRunHistory,
} from '../../../../modules/agent-harness/ports/run-history-redaction';
import type { Tx } from '../../uow';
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
  namingRows(
    orgId: string,
    recordIds: readonly string[],
  ): Promise<{ rowIds: string[]; sessionIds: string[] }> {
    if (recordIds.length === 0)
      return Promise.resolve({ rowIds: [], sessionIds: [] });
    return orgOrJobsUnit(
      undefined,
      orgId,
      REASON,
      { write: false },
      async (k) => {
        // Every citation of the records, redacted ones too, as the redaction finds its rows.
        const cited = (
          await k.query<{ id: string }>(
            `/* pipeshub:harness.run_history_redaction_cited */ SELECT c.id FROM conversation.citations c
            WHERE c.org_id = $1 AND c.record_id = ANY($2::text[])`,
            [orgId, [...recordIds]],
          )
        ).rows.map((r) => r.id);
        const rows = new Set<string>();
        const citing = new Set<string>();
        for (const page of pages(cited)) {
          const { rows: found } = await k.query<{
            id: string;
            session_id: string;
          }>(
            `/* pipeshub:harness.run_history_redaction_citing */ SELECT DISTINCT m.id, m.session_id
            FROM unnest($2::text[]) AS x(id) JOIN conversation.chat_messages m
              ON m.org_id = $1 AND m.citations <> '[]'::jsonb
             AND m.citations @> jsonb_build_array(jsonb_build_object('citationId', x.id))`,
            [orgId, page],
          );
          for (const r of found) {
            rows.add(r.id);
            citing.add(r.session_id);
          }
        }
        const sessions = new Set(citing);
        const { rows: readers } = await k.query<{
          id: string;
          session_id: string;
        }>(
          `/* pipeshub:harness.run_history_redaction_reading */ SELECT DISTINCT m.id, m.session_id
          FROM unnest($2::text[]) AS x(id) JOIN conversation.chat_messages m
            ON m.org_id = $1 AND m.harness ? 'sourcesRead'
           AND (m.harness->'sourcesRead'->'recordIds') @> jsonb_build_array(x.id)`,
          [orgId, [...recordIds]],
        );
        for (const r of readers) {
          rows.add(r.id);
          sessions.add(r.session_id);
        }
        // A row from before `sourcesRead` cannot say what its tools read; one beside a row citing the record may hold it.
        // The conversation pass runs first and may have emptied its references, so a row it marked counts too.
        for (const page of pages([...citing])) {
          const { rows: unknown } = await k.query<{ id: string }>(
            `/* pipeshub:harness.run_history_redaction_unknown */ SELECT m.id FROM conversation.chat_messages m
            WHERE m.org_id = $1 AND m.session_id = ANY($2::text[])
              AND (m.parts <> '[]'::jsonb OR m.reference_data <> '[]'::jsonb OR coalesce(m.harness ? 'sourceRemoved', false))
              AND (m.harness IS NULL OR NOT m.harness ? 'sourcesRead')`,
            [orgId, page],
          );
          for (const r of unknown) rows.add(r.id);
        }
        return { rowIds: [...rows], sessionIds: [...sessions] };
      },
    );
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
