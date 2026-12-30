/**
 * A deleted record's text leaves run histories and memories on PostgreSQL (the shared contract), behind PgBouncer with
 * row-level security on, read from the stored rows.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… npm run test:pg-harness
 */
import 'reflect-metadata';
import { PgJournalRecordIndex } from '../../../src/libs/repositories/agent-harness/journal-record-index/pg';
import { PgMemoryStore } from '../../../src/libs/repositories/agent-harness/memory/pg';
import { PgPayloadStore } from '../../../src/libs/repositories/agent-harness/payload-store/pg';
import { PgRunHistoryRedactionStore } from '../../../src/libs/repositories/agent-harness/run-history-redaction/pg';
import { PgConversationRepository } from '../../../src/libs/repositories/conversation/pg';
import type { Tx } from '../../../src/libs/repositories/uow';
import {
  PgStack,
  inOrg,
  pgBins,
  pgSuite,
  resetHarnessPg,
  scopedStore,
  startHarnessPg,
  transactAs,
} from './support/harness-pg';
import { describeRunHistoryRedactionContract } from './support/run-history-redaction-contract';

/** Where each method takes its organisation: the scoped stores bind it from there. */
const ORG_ARGS = {
  namingRows: 0,
  runsWithHistory: 0,
  replaceHistory: 1,
  memoriesNaming: 0,
  get: 0,
  put: 0,
  putIn: 1,
  markReferenced: 0,
  record: 0,
  find: 0,
  dropPayloads: 1,
  list: 0,
  delete: 0,
};

for (const bin of pgBins()) {
  pgSuite(`run history and memory redaction on PostgreSQL (${bin}) behind PgBouncer`, function () {
    this.timeout(120_000);
    let stack: PgStack;
    before(async () => {
      stack = await startHarnessPg(bin, 'harness_run_history_redaction');
    });
    after(async () => {
      await stack?.stop();
    });

    describeRunHistoryRedactionContract<Tx>('postgres', () => ({
      store: scopedStore(new PgRunHistoryRedactionStore(), ORG_ARGS),
      payloads: scopedStore(new PgPayloadStore(), ORG_ARGS),
      index: scopedStore(new PgJournalRecordIndex(), ORG_ARGS),
      memories: scopedStore(new PgMemoryStore(), ORG_ARGS),
      conversations: new PgConversationRepository(),
      transact: transactAs,
      asOrg: (orgId, work) => inOrg(orgId, work),
      seedRun: async (orgId, sessionId, runId, input) => {
        await stack.admin((c) =>
          c.query(`INSERT INTO harness.runs (org_id, run_id, doc, region) VALUES ($1, $2, $3::jsonb, 'test')`, [
            orgId,
            runId,
            JSON.stringify({ orgId, runId, sessionId, input }),
          ]),
        );
      },
      storedInput: async (orgId, runId) =>
        (
          await stack.admin((c) =>
            c.query<{ input: Record<string, unknown> }>(
              `SELECT doc->'input' AS input FROM harness.runs WHERE org_id = $1 AND run_id = $2`,
              [orgId, runId],
            ),
          )
        ).rows[0]?.input ?? {},
      seedReceipt: async (orgId, sessionId, runId, scopeKey, input) => {
        await stack.admin((c) =>
          c.query(
            `INSERT INTO harness.admission_receipts (org_id, scope_key, payload_hash, result, created_at, region)
              VALUES ($1, $2, $3, $4::jsonb, $5, 'test')`,
            [orgId, scopeKey, `hash-${runId}`, JSON.stringify({ sessionId, run: { orgId, runId, sessionId, input }, created: true }), Date.now()],
          ),
        );
      },
      receipt: async (orgId, scopeKey) => {
        const { rows } = await stack.admin((c) =>
          c.query<{ payload_hash: string; input: Record<string, unknown> }>(
            `SELECT payload_hash, result->'run'->'input' AS input FROM harness.admission_receipts WHERE org_id = $1 AND scope_key = $2`,
            [orgId, scopeKey],
          ),
        );
        return rows[0] === undefined ? null : { payloadHash: rows[0].payload_hash, input: rows[0].input };
      },
      reset: () => resetHarnessPg(stack),
    }));
  });
}
