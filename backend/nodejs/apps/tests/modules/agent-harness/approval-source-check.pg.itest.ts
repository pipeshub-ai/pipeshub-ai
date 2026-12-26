/**
 * An approval grants no access its person has since lost, on PostgreSQL behind PgBouncer with row-level security on (the
 * shared suite), the record index written by the journal's own appends.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… npm run test:pg-harness
 */
import 'reflect-metadata';
import { setConversationRepository } from '../../../src/libs/repositories/conversation';
import { PgConversationRepository } from '../../../src/libs/repositories/conversation/pg';
import {
  PgAuditChainStore,
  pgAuditLinksIdle,
} from '../../../src/libs/repositories/agent-harness/audit/pg';
import { PgHarnessChatSessionRepository } from '../../../src/libs/repositories/agent-harness/chat-session-repository/pg';
import { PgHarnessConversationWriter } from '../../../src/libs/repositories/agent-harness/conversation-writer/pg';
import { PgDispatchOutbox } from '../../../src/libs/repositories/agent-harness/dispatch-outbox/pg';
import { PgExecutionStore } from '../../../src/libs/repositories/agent-harness/execution/pg';
import { PgHarnessHistorySource } from '../../../src/libs/repositories/agent-harness/history-source/pg';
import { PgJournalStore } from '../../../src/libs/repositories/agent-harness/journal/pg';
import { PgJournalRecordIndex } from '../../../src/libs/repositories/agent-harness/journal-record-index/pg';
import { PgPayloadStore } from '../../../src/libs/repositories/agent-harness/payload-store/pg';
import { PgRunAdmissionStore } from '../../../src/libs/repositories/agent-harness/run-admission-store/pg';
import { fixedPgTime } from '../../../src/libs/repositories/agent-harness/time/pg';
import type { Tx } from '../../../src/libs/repositories/uow';
import { AuditedJournalStore } from '../../../src/modules/agent-harness/application/audited-journal-store';
import { recordIndexRecorder } from '../../../src/modules/agent-harness/application/journal-record-redaction';
import { JournalService } from '../../../src/modules/agent-harness/application/journal-service';
import { RecordingJournalStore } from '../../../src/modules/agent-harness/application/recording-journal-store';
import { SealedJournalStore } from '../../../src/modules/agent-harness/application/sealed-journal-store';
import { describeApprovalSourceCheckContract } from './support/approval-source-check-contract';
import { testCipher, testRunKeys } from './support/data-protection';
import {
  PgStack,
  pgBins,
  pgSuite,
  resetHarnessPg,
  scopedStore,
  startHarnessPg,
  transactAs,
} from './support/harness-pg';

/** Where each method the suite calls with no org bound takes its organisation. */
const ORG_ARGS = {
  find: 0,
  findReceipt: 0,
  forget: 0,
  get: 0,
  readClaimSubject: 0,
  record: 0,
  sessionRunParents: 0,
};

for (const bin of pgBins()) {
  pgSuite(
    `approvals and lost access on PostgreSQL (${bin}) behind PgBouncer`,
    function () {
      this.timeout(180_000);
      let stack: PgStack;
      before(async () => {
        stack = await startHarnessPg(bin, 'harness_approval_sources');
        setConversationRepository(new PgConversationRepository());
      });
      after(async () => {
        await pgAuditLinksIdle();
        setConversationRepository();
        await stack?.stop();
      });

      describeApprovalSourceCheckContract<Tx>('postgres', (clock) => {
        const time = fixedPgTime(() => clock.now());
        const payloads = scopedStore(new PgPayloadStore());
        const index = scopedStore(new PgJournalRecordIndex(), ORG_ARGS);
        const journal = scopedStore(
          new RecordingJournalStore<Tx>(
            new AuditedJournalStore(
              new SealedJournalStore(new PgJournalStore(time), testCipher()),
              new PgAuditChainStore(),
            ),
            [recordIndexRecorder(index)],
          ),
        );
        const conversations = new PgHarnessConversationWriter();
        const dispatches = new PgDispatchOutbox();
        return {
          journal,
          index,
          payloads,
          executionStore: scopedStore(
            new PgExecutionStore(conversations, dispatches, time, journal),
            ORG_ARGS,
          ),
          admissionStore: scopedStore(
            new PgRunAdmissionStore({
              sessions: new PgHarnessChatSessionRepository(),
              history: new PgHarnessHistorySource(),
              conversations,
              dispatches,
              time,
              journal,
              journals: new JournalService(payloads, testCipher()),
              runKeys: testRunKeys(),
            }),
          ),
          transact: transactAs,
          dispatches: () => Promise.resolve([]),
          deletePayload: () => Promise.resolve(),
          reset: async () => {
            await pgAuditLinksIdle();
            await resetHarnessPg(stack);
          },
        };
      });
    },
  );
}
