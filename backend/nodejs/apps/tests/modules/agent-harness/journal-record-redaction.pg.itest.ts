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
      journal: scopedStore(new PgJournalStore()),
      payloads: scopedStore(new PgPayloadStore()),
      index: scopedStore(new PgJournalRecordIndex()),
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
