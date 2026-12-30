/**
 * A deleted record's text leaves the journal on PostgreSQL (the shared contract), behind PgBouncer with row-level
 * security on, read from the stored rows.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… npm run test:pg-harness
 */
import 'reflect-metadata';
import { PgJournalStore } from '../../../src/libs/repositories/agent-harness/journal/pg';
import { PgJournalRecordIndex } from '../../../src/libs/repositories/agent-harness/journal-record-index/pg';
import { PgPayloadStore } from '../../../src/libs/repositories/agent-harness/payload-store/pg';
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
import { describeJournalRecordRedactionContract } from './support/journal-record-redaction-contract';

/** Where each method takes its organisation: the scoped stores bind it from there. */
const ORG_ARGS = {
  readStream: 0,
  readRun: 0,
  lastSeq: 0,
  get: 0,
  put: 0,
  putIn: 1,
  markReferenced: 0,
  record: 0,
  find: 0,
  forget: 0,
  recordIdsAfter: 0,
  unindexedStreams: 0,
  markIndexed: 0,
  rewrite: 1,
  dropPayloads: 1,
};

for (const bin of pgBins()) {
  pgSuite(`journal record redaction on PostgreSQL (${bin}) behind PgBouncer`, function () {
    this.timeout(120_000);
    let stack: PgStack;
    before(async () => {
      stack = await startHarnessPg(bin, 'harness_record_redaction');
    });
    after(async () => {
      await stack?.stop();
    });

    describeJournalRecordRedactionContract<Tx>('postgres', () => ({
      journal: scopedStore(new PgJournalStore(), ORG_ARGS),
      payloads: scopedStore(new PgPayloadStore(), ORG_ARGS),
      index: scopedStore(new PgJournalRecordIndex(), ORG_ARGS),
      transact: transactAs,
      asOrg: (orgId, work) => inOrg(orgId, work),
      beganBeforeIndex: async (orgId, streamId) => {
        await stack.admin((c) =>
          c.query(`UPDATE harness.stream_counters SET refs_indexed = NULL WHERE org_id = $1 AND stream_id = $2`, [
            orgId,
            streamId,
          ]),
        );
      },
      storedPayloads: async (orgId) =>
        (
          await stack.admin((c) =>
            c.query<{ bytes: Buffer }>(`SELECT bytes FROM harness.journal_payloads WHERE org_id = $1`, [orgId]),
          )
        ).rows.map((row) => row.bytes),
      reset: () => resetHarnessPg(stack),
    }));
  });
}
