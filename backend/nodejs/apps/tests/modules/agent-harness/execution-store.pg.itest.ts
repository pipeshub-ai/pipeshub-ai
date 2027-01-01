/**
 * The ExecutionStore + RunAdmissionStore contract and the child-run contract on PostgreSQL (Alembic head, row-level
 * security, PgBouncer in transaction mode), on the same terms the Mongo suite runs them on a replica set: journal
 * sealed and audited, history by reference, the conversation written through main's conversation repository. Then
 * the invariants this store owns, proved under real concurrency: one claimer wins a run, a stale attempt (older fence,
 * lapsed lease) can neither commit, renew nor release, identical commits and admissions race to one answer, one
 * active run per session, an aborted unit leaves nothing, a join suspension racing the last child never strands the
 * parent, and another organisation sees nothing.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… mocha … tests/modules/agent-harness/execution-store.pg.itest.ts
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { PgConversationRepository } from '../../../src/libs/repositories/conversation/pg';
import {
  getConversationRepository,
  setConversationRepository,
  type NewMessage,
} from '../../../src/libs/repositories/conversation';
import type { SourcesGiven } from '../../../src/modules/agent-harness/domain/sources-given';
import { PgHarnessChatSessionRepository } from '../../../src/libs/repositories/agent-harness/chat-session-repository/pg';
import { PgHarnessConversationWriter } from '../../../src/libs/repositories/agent-harness/conversation-writer/pg';
import { PgHarnessHistorySource } from '../../../src/libs/repositories/agent-harness/history-source/pg';
import { PgExecutionStore, pgRunExists } from '../../../src/libs/repositories/agent-harness/execution/pg';
import { PgSessionStoreEraser } from '../../../src/libs/repositories/agent-harness/session-store-eraser/pg';
import { PgRunAdmissionStore } from '../../../src/libs/repositories/agent-harness/run-admission-store/pg';
import { PgChildRunStore } from '../../../src/libs/repositories/agent-harness/child-runs/pg';
import { PgJournalStore } from '../../../src/libs/repositories/agent-harness/journal/pg';
import { PgPayloadStore } from '../../../src/libs/repositories/agent-harness/payload-store/pg';
import { PgDispatchOutbox } from '../../../src/libs/repositories/agent-harness/dispatch-outbox/pg';
import { PgBudgetLedger } from '../../../src/libs/repositories/agent-harness/budget-ledger/pg';
import {
  PgAuditChainStore,
  pgAuditLinksIdle,
} from '../../../src/libs/repositories/agent-harness/audit/pg';
import { PgHeadRevisions } from '../../../src/libs/repositories/control-plane/head-revisions/pg';
import { PgUnitOfWork, kernelTx } from '../../../src/libs/repositories/pg';
import { fixedPgTime } from '../../../src/libs/repositories/agent-harness/time/pg';
import { RunHistoryContent } from '../../../src/modules/agent-harness/application/run-history-content';
import { RunInputSeal } from '../../../src/modules/agent-harness/application/run-input-seal';
import { SealedJournalStore } from '../../../src/modules/agent-harness/application/sealed-journal-store';
import { AuditedJournalStore } from '../../../src/modules/agent-harness/application/audited-journal-store';
import { JournalService } from '../../../src/modules/agent-harness/application/journal-service';
import { ChildRunService } from '../../../src/modules/agent-harness/application/child-run-service';
import { AdmissionQuotas } from '../../../src/modules/agent-harness/domain/admission-quotas';
import type { SenderHistoryCheck } from '../../../src/modules/agent-harness/application/sender-history';
import { HarnessConflictError, HistoryUncheckedError } from '../../../src/modules/agent-harness/domain/errors';
import {
  HarnessRun,
  StoreClock,
  TurnRowFields,
} from '../../../src/modules/agent-harness/domain/execution';
import { RunAdmissionService } from '../../../src/modules/agent-harness/application/run-admission-service';
import { PINNED_HISTORY_FEATURE } from '../../../src/modules/agent-harness/domain/run-spec';
import {
  conflictCode,
  ContractBackend,
  contractClock,
  ContractHarness,
  createContractHarness,
  admittedHistory,
  describeExecutionStoreContract,
  START,
  TranscriptProbe,
} from './support/execution-store-contract';
import {
  CHILD_RESULT,
  describeChildRunContract,
} from './support/child-run-contract';
import { describeJournalTailContract } from './support/journal-tail-contract';
import { describeControlPlaneLivenessContract } from './support/control-plane-liveness-contract';
import { describeWorkerFeatureSightingsContract } from './support/worker-feature-sightings-contract';
import {
  CollaboratorBackend,
  describeCollaboratorTurnsContract,
} from './support/collaborator-turns-contract';
import { describeMemoryAdmissionContract } from './support/memory-admission-contract';
import { describeRegenerateActionContract } from './support/regenerate-action-contract';
import { describeRegenerateAddedMessages, describeRegenerateInSharedChat } from './support/regenerate-added-messages-contract';
import { describeRegeneratedHistoryContract } from './support/regenerated-history-contract';
import { PgMemoryStore } from '../../../src/libs/repositories/agent-harness/memory/pg';

/** Each memory store method takes the org as its first argument. */
const MEMORY_ORG_ARGS = {
  get: 0,
  byIds: 0,
  list: 0,
  update: 0,
  delete: 0,
  eraseSession: 0,
  eraseUser: 0,
  eraseOrg: 0,
  eraseAgent: 0,
};
import { PgHarnessSessionRoles } from '../../../src/libs/repositories/agent-harness/session-roles/pg';
import { newObjectId } from '../../../src/libs/repositories/ids';
import { SHARE_ROW_TABLE, shareRowPut } from '../../support/edition-stores';
import { describePendingReapsContract } from './support/pending-reaps-contract';
import { position, turnStarted, workerEvent } from './support/journal-fixtures';
import { PgJournalTail } from '../../../src/libs/repositories/agent-harness/journal-tail/pg';
import { PgControlPlaneLiveness } from '../../../src/libs/repositories/agent-harness/control-plane-liveness/pg';
import { PgPendingReaps } from '../../../src/libs/repositories/agent-harness/pending-reaps/pg';
import { PgRunState } from '../../../src/libs/repositories/agent-harness/run-state/pg';
import { PgRunStatusReader } from '../../../src/libs/repositories/agent-harness/run-status/pg';
import { PgWorkerFeatureSightings } from '../../../src/libs/repositories/agent-harness/worker-feature-sightings/pg';
import { pgActiveOrgIds } from '../../../src/libs/repositories/agent-harness/active-orgs/pg';
import { pgEngineRunsServed } from '../../../src/libs/repositories/agent-harness/engine-runs-probe/pg';
import { PgJournalDurabilityProbe } from '../../../src/libs/repositories/agent-harness/journal-durability-probe/pg';
import {
  currentJournalCapability,
  JournalCapability,
  recordJournalCapability,
} from '../../../src/modules/agent-harness/config';
import { fixedRollout, HARNESS_ENABLED } from './support/rollout';
import { agentDefinition, grantingAccess } from './support/agent-definition';
import { testModelAccess } from './support/model-access';
import { testCipher, testRunKeys } from './support/data-protection';
import {
  PgStack,
  boundStore,
  hexOrg,
  inOrg,
  pgBins,
  pgSuite,
  resetHarnessPg,
  scopedStore,
  startHarnessPg,
  transactAs,
} from './support/harness-pg';

/** The methods whose first argument is the org they are for (the contract calls them with no org bound). */
const EXECUTION_ORG_ARGS = { activeRunsOfActor: 0, completedRootChildren: 0, failRun: 0, findReceipt: 0, get: 0, getActive: 0, markRunWaiting: 0, pendingApprovalRuns: 0, readClaimSubject: 0, readEnding: 0, readEvents: 0, relaxRequirement: 0, sessionRunParents: 0, storeFollowups: 0, unansweredQuestionRuns: 0 };
const ADMISSION_ORG_ARGS = { answeredRun: 0, dropNextRuns: 0, holdsOtherAnswers: 0, labelledRunIds: 0, labelledTurns: 0, nextPending: 0, requestCompact: 0, settleNextRun: 0 };
const CHILD_ORG_ARGS = { heads: 0, openChildren: 0 };

/** The real conversation writer, able to fail its next transcript write after a partial write (L-11). */
class ProbedConversationWriter extends PgHarnessConversationWriter {
  failNext = false;

  override async saveRunTranscript(
    ...args: Parameters<PgHarnessConversationWriter['saveRunTranscript']>
  ): Promise<boolean> {
    if (this.failNext) {
      this.failNext = false;
      await super.saveRunTranscript(...args);
      throw new Error('conversation write failed');
    }
    return super.saveRunTranscript(...args);
  }
}

for (const bin of pgBins()) {
  pgSuite(
    `agent harness execution on PostgreSQL (${bin}) behind PgBouncer`,
    function () {
      this.timeout(180_000);
      let stack: PgStack;
      before(async () => {
        stack = await startHarnessPg(bin, 'harness_execution');
        setConversationRepository(new PgConversationRepository());
      });
      after(async () => {
        await pgAuditLinksIdle();
        setConversationRepository();
        await stack?.stop();
      });

      const probe = (writer: ProbedConversationWriter): TranscriptProbe => ({
        failNextWrite: () => {
          writer.failNext = true;
        },
        deleteConversation: async (run) => {
          await stack.admin((c) =>
            c.query(
              `UPDATE conversation.chat_sessions SET is_deleted = true WHERE org_id = $1 AND id = $2`,
              [run.orgId, run.sessionId],
            ),
          );
        },
        written: async (run) =>
          (
            await inOrg(run.orgId, () =>
              getConversationRepository().listMessages(run.sessionId, {
                orgId: run.orgId,
              }),
            )
          )
            .map((row) => row.dto as unknown as Record<string, unknown>)
            .filter((message) => message['messageType'] !== 'user_query'),
      });

      /** A head row moved as a committed control-plane write moves it. */
      const moveOrgHead = (orgId: string): Promise<unknown> =>
        stack.admin((c) =>
          c.query(
            `INSERT INTO harness.cp_org_heads (org_id, revision, updated_at, region) VALUES ($1, 1, now(), 'test')
           ON CONFLICT (org_id) DO UPDATE SET revision = harness.cp_org_heads.revision + 1, updated_at = now()`,
            [orgId],
          ),
        );
      const moveDeploymentHead = (): Promise<unknown> =>
        stack.admin((c) =>
          c.query(
            `INSERT INTO harness.cp_deployment_head (id, revision, updated_at) VALUES ('deployment', 1, now())
           ON CONFLICT (id) DO UPDATE SET revision = harness.cp_deployment_head.revision + 1, updated_at = now()`,
          ),
        );

      const pgBackend = (
        clock?: StoreClock,
        options: { quotas?: AdmissionQuotas } = {},
      ): ContractBackend & {
        writer: ProbedConversationWriter;
        execution: PgExecutionStore;
      } => {
        const time = clock ? fixedPgTime(() => clock.now()) : undefined;
        const payloads = scopedStore(new PgPayloadStore());
        const history = new RunHistoryContent(testCipher(), payloads, payloads);
        const inputs = new RunInputSeal(testCipher());
        const journal = scopedStore(
          new AuditedJournalStore(
            new SealedJournalStore(new PgJournalStore(time), testCipher()),
            new PgAuditChainStore(),
          ),
        );
        const writer = new ProbedConversationWriter();
        const dispatches = new PgDispatchOutbox();
        const budgets = scopedStore(new PgBudgetLedger(time));
        // The contract calls the stores as a test, with no org bound: each call runs as the org it names (ADR-SEC-02).
        const execution = scopedStore(
          new PgExecutionStore(writer, dispatches, time, journal),
          EXECUTION_ORG_ARGS,
        );
        return {
          writer,
          execution,
          transcripts: probe(writer),
          executionStore: execution,
          journal,
          payloads,
          history,
          inputs,
          deletePayload: async (orgId, ref) => {
            await stack.admin((c) =>
              c.query(
                `DELETE FROM harness.journal_payloads WHERE org_id = $1 AND id = $2`,
                [orgId, ref.replace(/^pg:/, '')],
              ),
            );
          },
          unrank: async (orgId, runId) => {
            await stack.admin((c) =>
              c.query(
                `UPDATE harness.runs SET doc = doc - 'priorityClass' - 'priorityRank' WHERE org_id = $1 AND run_id = $2`,
                [orgId, runId],
              ),
            );
          },
          admissionStore: scopedStore(new PgRunAdmissionStore({
            sessions: new PgHarnessChatSessionRepository(),
            history: new PgHarnessHistorySource(),
            conversations: writer,
            dispatches,
            ...(time !== undefined ? { time } : {}),
            journal,
            ...(options.quotas !== undefined ? { quotas: options.quotas } : {}),
            journals: new JournalService(payloads, testCipher()),
            historyContent: history,
            inputs,
            runKeys: testRunKeys(),
          }), ADMISSION_ORG_ARGS),
          dispatches: async (orgId, runId) =>
            (
              await stack.admin((c) =>
                c.query<{ value: string }>(
                  `SELECT value FROM platform.outbox WHERE org_id = $1 AND ordering_key = $2 ORDER BY created_at, id`,
                  [orgId, runId],
                ),
              )
            ).rows
              .map(
                (row) =>
                  (
                    JSON.parse(row.value) as {
                      payload: Record<string, unknown>;
                    }
                  ).payload,
              )
              .map((payload) => ({
                commandId: payload['commandId'] as string,
                kind: payload['kind'] as string,
              })),
          childRuns: scopedStore(new PgChildRunStore({
            dispatches,
            ...(time !== undefined ? { time } : {}),
            journal,
            budgets,
            runKeys: testRunKeys(),
            inputs,
          }), CHILD_ORG_ARGS),
          budgets,
          reset: async () => {
            await pgAuditLinksIdle();
            await resetHarnessPg(stack);
          },
          controlPlane: {
            heads: (orgId) =>
              inOrg(orgId, () => new PgHeadRevisions().heads(orgId)),
            commit: async (orgId) => {
              await moveOrgHead(orgId);
            },
            moveDeployment: async () => {
              await moveDeploymentHead();
            },
          },
        };
      };

      describeExecutionStoreContract('postgres', (clock, options) =>
        pgBackend(clock, options),
      );

      describeRegenerateAddedMessages('postgres', (clock, options) =>
        pgBackend(clock, options),
      );

      describeChildRunContract('postgres', (clock) => pgBackend(clock));

      const pgCollaborators = (clock: StoreClock): CollaboratorBackend => {
        const base = pgBackend(clock);
        return {
          ...base,
          transact: transactAs,
          // NextRunQueue and NextRunEraser are served by the production admission store.
          admissionStore: base.admissionStore as PgRunAdmissionStore,
          roles: boundStore(new PgHarnessSessionRoles()),
          chats: boundStore(new PgHarnessChatSessionRepository()),
          // The share route's write, on main's rows: the participant row and the conversation's shared flag.
          share: async (orgId, sessionId, userId, accessLevel) => {
            await stack.admin(async (c) => {
              await c.query(...shareRowPut(orgId, sessionId, userId, accessLevel));
              await c.query(
                `UPDATE conversation.chat_sessions SET is_shared = true WHERE org_id = $1 AND id = $2`,
                [orgId, sessionId],
              );
            });
          },
          unshare: async (orgId, sessionId, userId) => {
            await stack.admin((c) =>
              c.query(
                `DELETE FROM ${SHARE_ROW_TABLE} WHERE org_id = $1 AND session_id = $2 AND user_id = $3`,
                [orgId, sessionId, userId],
              ),
            );
          },
          openToProject: async (orgId, sessionId) => {
            await stack.admin((c) =>
              c.query(
                `UPDATE conversation.chat_sessions SET project_id = $3::conversation.oid24, project_visibility = 'project'
                  WHERE org_id = $1 AND id = $2`,
                [orgId, sessionId, newObjectId()],
              ),
            );
          },
          messages: async (sessionId) =>
            (
              await stack.admin((c) =>
                c.query<{ message_type: string; sender_id: string | null }>(
                  `SELECT message_type, sender_id FROM conversation.chat_messages WHERE session_id = $1 ORDER BY seq`,
                  [sessionId],
                ),
              )
            ).rows.map((row) => ({
              messageType: row.message_type,
              ...(row.sender_id !== null ? { senderId: row.sender_id } : {}),
            })),
        };
      };
      describeCollaboratorTurnsContract('postgres', pgCollaborators);
      describeRegenerateInSharedChat('postgres', pgCollaborators);
      describeRegenerateActionContract('postgres', (clock) => ({
        ...pgBackend(clock),
        rows: async (_orgId, sessionId) =>
          (
            await stack.admin((c) =>
              c.query<{ id: string; type: string; content: string }>(
                `SELECT id::text AS id, message_type AS type, content FROM conversation.chat_messages
                  WHERE session_id = $1 AND removed_at IS NULL ORDER BY seq`,
                [sessionId],
              ),
            )
          ).rows,
        dropJournal: async (orgId, runId) => {
          await stack.admin((c) =>
            c.query(`DELETE FROM harness.session_events WHERE org_id = $1 AND run_id = $2`, [orgId, runId]),
          );
        },
        eraseJournal: async (orgId, sessionId, runId) => {
          await boundStore(new PgSessionStoreEraser(testCipher(), testRunKeys())).tombstoneJournal(orgId, sessionId, [runId]);
        },
        renameRun: async (orgId, _sessionId, rowId, runId) => {
          const { rowCount } = await stack.admin((c) =>
            c.query(
              `UPDATE conversation.chat_messages SET harness = jsonb_set(harness, '{runId}', to_jsonb($3::text))
                WHERE org_id = $1 AND id::text = $2`,
              [orgId, rowId, runId],
            ),
          );
          expect(rowCount).to.equal(1);
        },
        hasRun: boundStore({ hasRun: (orgId: string, runId: string) => pgRunExists(orgId, runId) }).hasRun,
      }));
      // The PostgreSQL admission store's own shared decision (a shared context, a chat others read), not the in-memory one.
      describeMemoryAdmissionContract('postgres admission and memory', pgCollaborators, async () =>
        scopedStore(new PgMemoryStore(), MEMORY_ORG_ARGS),
      );

      describeRegeneratedHistoryContract(
        'postgres',
        async () => {
          const clock = contractClock();
          const backend = pgBackend(clock);
          await backend.reset?.();
          return createContractHarness(backend, clock);
        },
        inOrg,
      );

      describe('PostgreSQL execution invariants', () => {
        let h: ContractHarness;
        let backend: ReturnType<typeof pgBackend>;

        beforeEach(async () => {
          const clock = contractClock();
          backend = pgBackend(clock);
          await backend.reset?.();
          h = createContractHarness(backend, clock);
        });

        const runRow = async (
          orgId: string,
          runId: string,
        ): Promise<Record<string, unknown> | undefined> =>
          (
            await stack.admin((c) =>
              c.query<{ doc: Record<string, unknown> }>(
                `SELECT doc FROM harness.runs WHERE org_id = $1 AND run_id = $2`,
                [orgId, runId],
              ),
            )
          ).rows[0]?.doc;

        const count = async (
          sql: string,
          values: unknown[] = [],
        ): Promise<number> =>
          Number(
            (
              await stack.admin((c) =>
                c.query<{ n: string }>(
                  `SELECT count(*)::text AS n FROM ${sql}`,
                  values,
                ),
              )
            ).rows[0]?.n ?? 0,
          );

        it("memory v2 answer marks: admission keeps the question's rows ahead on the run it stores, only while answers are served", async () => {
          const seeded = async () => {
            const t = h.newTenant();
            const opened = await inOrg(t.orgId, () =>
              getConversationRepository().openSession(
                { orgId: t.orgId, userId: t.actorId, initiator: t.actorId, title: 'c', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat', harnessVersion: 'durable-v1' },
                { messageType: 'user_query', content: 'my flight is AI-101', createdAt: new Date(), updatedAt: new Date() },
              ),
            );
            await inOrg(t.orgId, () =>
              getConversationRepository().appendMessages(opened._id, t.orgId, [
                { messageType: 'bot_response', content: 'Noted.', createdAt: new Date(), updatedAt: new Date() } as never,
              ]),
            );
            return { ...t, sessionId: opened._id };
          };
          const off = await seeded();
          const unkept = await h.admit(off);
          expect(await runRow(off.orgId, unkept.run.runId)).to.not.have.property('answerHistory');
          const on = await seeded();
          process.env.HARNESS_MEMORY_PACKET_ANSWERS = 'true';
          try {
            const { run } = await h.admit(on);
            const [now] = await inOrg(on.orgId, () => getConversationRepository().historyRevisions(on.orgId, [run.userMessageKey]));
            expect(now).to.deep.include({ rows: 2, live: 2 });
            // In the run's own document from the unit that stored the question, so a claim reads it.
            expect((await runRow(on.orgId, run.runId))?.['answerHistory']).to.deep.equal({ rows: now!.rows, live: now!.live, revs: now!.revs });
            expect((await h.claim(run)).answerHistory).to.deep.equal({ rows: now!.rows, live: now!.live, revs: now!.revs });
          } finally {
            delete process.env.HARNESS_MEMORY_PACKET_ANSWERS;
          }
        });

        it('of claimers racing for one queued run exactly one wins; the others are refused', async () => {
          const { run } = await h.admit();
          const outcomes = await Promise.allSettled(
            ['w-1', 'w-2', 'w-3', 'w-4', 'w-5'].map((worker) =>
              h.claim(run, worker, 5_000),
            ),
          );
          const won = outcomes.filter(
            (o): o is PromiseFulfilledResult<HarnessRun> =>
              o.status === 'fulfilled',
          );
          expect(won).to.have.length(1);
          for (const lost of outcomes.filter((o) => o.status === 'rejected')) {
            expect((lost as PromiseRejectedResult).reason).to.be.instanceOf(
              HarnessConflictError,
            );
            expect(
              ((lost as PromiseRejectedResult).reason as HarnessConflictError)
                .code,
            ).to.equal('RUN_NOT_CLAIMABLE');
          }
          const stored = await h.service.get(run.orgId, run.runId);
          expect(stored?.fence).to.equal(won[0]!.value.fence);
          expect(stored?.workerId).to.equal(won[0]!.value.workerId);
        });

        it('a stale attempt (older fence, lapsed lease on database time) can neither commit, renew nor release', async () => {
          const { run } = await h.admit();
          const first = await h.claim(run, 'worker-a', 1_000);
          h.setNow(first.leaseExpiresAt as number);
          const second = await h.claim(first, 'worker-b', 5_000);
          expect(second.fence).to.equal(first.fence + 1);
          const stale = {
            orgId: run.orgId,
            runId: run.runId,
            workerId: 'worker-a',
            attemptId: first.attemptId as string,
            fence: first.fence,
          };
          expect(
            await conflictCode(
              h.service.renew({ ...stale, leaseDurationMs: 1_000 }),
            ),
          ).to.equal('STALE_ATTEMPT');
          expect(
            await conflictCode(
              h.service.release({ ...stale, reason: 'drain' }),
            ),
          ).to.equal('STALE_ATTEMPT');
          expect(
            await conflictCode(
              h.service.commit({
                ...stale,
                commandId: 'stale-commit',
                expectedRevision: first.revision,
                status: 'completed',
                outcome: 'answer',
                outbox: [],
                events: [{ type: 'result', data: {} }],
              }),
            ),
          ).to.equal('STALE_ATTEMPT');
          const stored = await h.service.get(run.orgId, run.runId);
          expect(stored).to.include({
            status: 'running',
            workerId: 'worker-b',
            fence: second.fence,
            revision: second.revision,
          });
          expect(
            await count(`harness.command_receipts WHERE org_id = $1`, [
              run.orgId,
            ]),
          ).to.equal(0);

          // The holder's own lease lapsing is enough: on the database clock, never the caller's.
          h.setNow((second.leaseExpiresAt as number) + 1);
          const owner = {
            ...stale,
            workerId: 'worker-b',
            attemptId: second.attemptId as string,
            fence: second.fence,
          };
          expect(
            await conflictCode(
              h.service.renew({ ...owner, leaseDurationMs: 1_000 }),
            ),
          ).to.equal('STALE_ATTEMPT');
        });

        it('identical commits racing answer one receipt: the loser replays the winner', async () => {
          const { run } = await h.admit();
          const claimed = await h.claim(run, 'worker-a', 60_000);
          const command = {
            commandId: 'commit-once',
            orgId: run.orgId,
            runId: run.runId,
            workerId: 'worker-a',
            attemptId: claimed.attemptId as string,
            fence: claimed.fence,
            expectedRevision: claimed.revision,
            status: 'completed' as const,
            outcome: 'answer' as const,
            outbox: [],
            events: [{ type: 'result', data: { n: 1 } }],
          };
          const receipts = await Promise.all(
            [1, 2, 3, 4].map(() => h.service.commit(command)),
          );
          const first = receipts.find((receipt) => receipt.replayed !== true);
          expect(
            receipts.filter((receipt) => receipt.replayed !== true),
          ).to.have.length(1);
          for (const receipt of receipts.filter((r) => r.replayed === true)) {
            expect(receipt).to.deep.equal({ ...first, replayed: true });
          }
          expect(
            await count(`harness.command_receipts WHERE org_id = $1`, [
              run.orgId,
            ]),
          ).to.equal(1);
          expect((await h.service.get(run.orgId, run.runId))?.status).to.equal(
            'completed',
          );
        });

        it('identical admissions racing answer one run; another payload under the key is refused', async () => {
          const submission = { idempotencyKey: 'same-key' };
          const results = await Promise.all(
            [1, 2, 3].map(() => h.admit(submission)),
          );
          expect(new Set(results.map((r) => r.run.runId)).size).to.equal(1);
          expect(results.filter((r) => r.created)).to.have.length(1);
          expect(
            await count(`harness.runs WHERE org_id = $1`, [h.tenant.orgId]),
          ).to.equal(1);
          expect(
            await conflictCode(
              h.admit({
                ...submission,
                input: {
                  query: 'another',
                  recordIds: [],
                  filters: {},
                  attachments: [],
                  model: { chatMode: 'auto' },
                },
              }),
            ),
          ).to.equal('IDEMPOTENCY_CONFLICT');
        });

        it('one active run per session: the partial unique index refuses a second, whoever writes it', async () => {
          const { run } = await h.admit();
          const doc = await runRow(run.orgId, run.runId);
          let refused: unknown;
          try {
            await stack.admin((c) =>
              c.query(
                `INSERT INTO harness.runs (org_id, run_id, doc, region) VALUES ($1, $2, $3::jsonb, 'test')`,
                [
                  run.orgId,
                  'second-active',
                  JSON.stringify({ ...doc, runId: 'second-active' }),
                ],
              ),
            );
          } catch (error) {
            refused = error;
          }
          expect(
            (refused as { constraint?: string } | undefined)?.constraint,
          ).to.equal('runs_one_active_per_session');
          expect(
            (await backend.execution.getActive(run.orgId, run.sessionId))
              ?.runId,
          ).to.equal(run.runId);
        });

        it('concurrent new turns of one idle session admit one run; the rest steer into it or are refused RUN_ACTIVE', async () => {
          const { run } = await h.admit();
          const claimed = await h.claim(run, 'worker-a', 60_000);
          await h.service.commit({
            commandId: 'done',
            orgId: run.orgId,
            runId: run.runId,
            workerId: 'worker-a',
            attemptId: claimed.attemptId as string,
            fence: claimed.fence,
            expectedRevision: claimed.revision,
            status: 'completed',
            outcome: 'answer',
            outbox: [],
            events: [{ type: 'result', data: {} }],
          });
          const outcomes = await Promise.allSettled(
            [1, 2, 3, 4].map((n) =>
              h.admit({
                sessionId: run.sessionId,
                input: {
                  query: `turn ${String(n)}`,
                  recordIds: [],
                  filters: {},
                  attachments: [],
                  model: { chatMode: 'auto' },
                },
              }),
            ),
          );
          for (const outcome of outcomes) {
            if (outcome.status === 'rejected') {
              expect((outcome.reason as HarnessConflictError).code).to.equal(
                'RUN_ACTIVE',
              );
            }
          }
          expect(
            await count(
              `harness.runs WHERE org_id = $1 AND session_id = $2 AND active`,
              [run.orgId, run.sessionId],
            ),
          ).to.equal(1);
          expect(
            await count(`harness.runs WHERE org_id = $1 AND session_id = $2`, [
              run.orgId,
              run.sessionId,
            ]),
          ).to.equal(2);
        });

        it('a commit whose transcript write fails leaves nothing: no transition, receipt, event or dispatch', async () => {
          const { run } = await h.admit();
          const claimed = await h.claim(run, 'worker-a', 60_000);
          const before = {
            events: await count(`harness.session_events WHERE org_id = $1`, [
              run.orgId,
            ]),
            outbox: await count(`platform.outbox WHERE org_id = $1`, [
              run.orgId,
            ]),
          };
          backend.writer.failNext = true;
          let failed: unknown;
          try {
            await backend.execution.commit(
              {
                commandId: 'with-transcript',
                orgId: run.orgId,
                runId: run.runId,
                workerId: 'worker-a',
                attemptId: claimed.attemptId as string,
                fence: claimed.fence,
                events: [],
                legacyEvents: [],
                transition: { status: 'completed', outcome: 'answer' },
                outbox: [
                  { commandId: 'never', runId: run.runId, kind: 'run_ready' },
                ],
              },
              [],
              { kind: 'failure', message: 'x', code: 'x' } as never,
            );
          } catch (error) {
            failed = error;
          }
          expect(failed).to.be.instanceOf(Error);
          expect(await h.service.get(run.orgId, run.runId)).to.deep.equal(
            claimed,
          );
          expect(
            await count(`harness.command_receipts WHERE org_id = $1`, [
              run.orgId,
            ]),
          ).to.equal(0);
          expect(
            await count(`harness.session_events WHERE org_id = $1`, [
              run.orgId,
            ]),
          ).to.equal(before.events);
          expect(
            await count(`platform.outbox WHERE org_id = $1`, [run.orgId]),
          ).to.equal(before.outbox);
        });

        it('the claim queue reads every org as the jobs role; another org reads none of this one', async () => {
          h.setRollout({ ...HARNESS_ENABLED, harnessMajor: 2 });
          const a = await h.admit();
          const otherTenant = h.newTenant();
          const b = await h.admit(otherTenant);
          const candidates = await backend.execution.nextClaimable(
            'dispatched',
            0,
            10,
          );
          expect(candidates.map((c) => c.orgId).sort()).to.deep.equal(
            [a.run.orgId, b.run.orgId].sort(),
          );

          const visible = await inOrg(otherTenant.orgId, async () => {
            return new PgUnitOfWork().run(
              async (tx) => {
                const k = kernelTx(tx);
                const runs = await k.query<{ run_id: string }>(
                  `/* pipeshub:harness.test_runs */ SELECT run_id FROM harness.runs`,
                );
                const counters = await k.query(
                  `/* pipeshub:harness.test_counters */ SELECT 1 FROM harness.session_counters`,
                );
                const receipts = await k.query(
                  `/* pipeshub:harness.test_receipts */ SELECT 1 FROM harness.admission_receipts`,
                );
                return {
                  runs: runs.rows.map((r) => r.run_id),
                  counters: counters.rows.length,
                  receipts: receipts.rows.length,
                };
              },
              { readOnly: true },
            );
          });
          expect(visible).to.deep.equal({
            runs: [b.run.runId],
            counters: 1,
            receipts: 1,
          });
          // A call naming one org while another is bound is a wiring fault, never the other org's data.
          let refused: unknown;
          try {
            await inOrg(otherTenant.orgId, () =>
              backend.execution.get(a.run.orgId, a.run.runId),
            );
          } catch (error) {
            refused = error;
          }
          expect(refused).to.be.instanceOf(Error);
          expect(await backend.execution.get(hexOrg(), a.run.runId)).to.equal(
            null,
          );
        });

        it('CJ-8: a join suspension racing the last child ending never strands the parent, over many races', async function () {
          this.timeout(180_000);
          for (let round = 0; round < 12; round += 1) {
            const clock = contractClock();
            const b = pgBackend(clock);
            const r = createContractHarness(b, clock);
            r.setRollout({ ...HARNESS_ENABLED, harnessMajor: 2 });
            r.setAgentDefinition((agentKey) =>
              agentDefinition({ agentKey, maxChildren: 1 }),
            );
            const { run } = await r.admit({
              agentKey: 'agent-1',
              authorization: 'Bearer user',
            });
            const parent = await r.claim(run, 'worker-p', 30_000);
            const spawned = await new ChildRunService({
              runs: b.executionStore,
              inputs: b.inputs,
              children: b.childRuns!,
              journals: new JournalService(b.payloads, testCipher()),
            }).spawn(
              {
                orgId: parent.orgId,
                runId: parent.runId,
                workerId: 'worker-p',
                attemptId: parent.attemptId as string,
                fence: parent.fence,
              },
              { invocationId: 't1.0', goal: 'go', grants: {} },
            );
            const child = await r.claim(
              (await r.service.get(parent.orgId, spawned.childRunId))!,
              'worker-c',
              30_000,
            );
            const [join, end] = await Promise.allSettled([
              r.service.commit({
                commandId: `join-${String(round)}`,
                orgId: parent.orgId,
                runId: parent.runId,
                workerId: 'worker-p',
                attemptId: parent.attemptId as string,
                fence: parent.fence,
                events: [],
                legacyEvents: [],
                transition: {
                  status: 'paused',
                  detail: { kind: 'suspend', reason: 'join' },
                },
                outbox: [],
              }),
              r.service.commit({
                commandId: `end-${String(round)}`,
                orgId: child.orgId,
                runId: child.runId,
                workerId: 'worker-c',
                attemptId: child.attemptId as string,
                fence: child.fence,
                events: [],
                legacyEvents: [],
                transition: {
                  status: 'completed',
                  outcome: 'answer',
                  childResult: CHILD_RESULT,
                },
                outbox: [],
              }),
            ]);
            expect(
              end.status,
              String((end as PromiseRejectedResult).reason),
            ).to.equal('fulfilled');
            const after = (await r.service.get(parent.orgId, parent.runId))!;
            expect(after.children?.open).to.equal(0);
            if (join.status === 'fulfilled') {
              expect(after.status, `round ${String(round)}`).to.equal('queued');
            } else {
              expect((join.reason as HarnessConflictError).code).to.equal(
                'JOIN_READY',
              );
              expect(after.status).to.equal('running');
            }
          }
        });
      });

      describeJournalTailContract('postgres poll', async () => {
        await resetHarnessPg(stack);
        const journal = new SealedJournalStore(
          new PgJournalStore(),
          testCipher(),
        );
        const service = new JournalService(
          scopedStore(new PgPayloadStore()),
          testCipher(),
        );
        return {
          tail: new PgJournalTail(undefined, undefined, 20),
          grow: async (orgId, runId) => {
            const prepared = await service.prepare({
              ...position({
                orgId,
                runId,
                sessionId: `ses-${runId}`,
                streamId: `ses-${runId}`,
              }),
              writer: 'worker',
              events: [turnStarted(1)],
            });
            return (
              await transactAs((tx) => journal.append(prepared, tx), orgId)
            ).lastSeq;
          },
        };
      });

      describeControlPlaneLivenessContract('postgres', async (clock) => {
        await resetHarnessPg(stack);
        const time = fixedPgTime(() => clock.now());
        return { replica: () => new PgControlPlaneLiveness(time) };
      });

      describeWorkerFeatureSightingsContract('postgres', async (clock) => {
        await resetHarnessPg(stack);
        const time = fixedPgTime(() => clock.now());
        return { replica: () => new PgWorkerFeatureSightings(time) };
      });

      describePendingReapsContract('postgres', async () => {
        await resetHarnessPg(stack);
        return new PgPendingReaps();
      });

      describe('PostgreSQL run-state readers and worker sightings', () => {
        let h: ContractHarness;
        beforeEach(async () => {
          const clock = contractClock();
          const backend = pgBackend(clock);
          await backend.reset?.();
          h = createContractHarness(backend, clock);
        });

        it('the run state counts live runs of every org on the database clock; the status reader reads one run', async () => {
          const a = await h.admit();
          const b = await h.admit(h.newTenant());
          await h.claim(b.run, 'worker-b', 1_000);
          h.setNow(START + 2_000);
          const snapshot = await new PgRunState(
            fixedPgTime(() => START + 2_000),
          ).snapshot();
          expect(snapshot.byStatus).to.deep.equal({ queued: 1, running: 1 });
          expect(snapshot.activeSessions).to.equal(2);
          expect(snapshot.leaseExpired).to.equal(1);
          expect(snapshot.oldestRunningAgeS).to.equal(2);
          expect(snapshot.oldestApprovalWaitS).to.equal(null);
          const status = scopedStore(new PgRunStatusReader(), { status: 0 });
          expect(await status.status(a.run.orgId, a.run.runId)).to.equal(
            'queued',
          );
          expect(await status.status(a.run.orgId, 'missing')).to.equal(null);
        });

        it('a worker feature sighting is kept on database time and never goes back', async () => {
          let now = 50_000;
          const sightings = new PgWorkerFeatureSightings(
            fixedPgTime(() => now),
          );
          expect((await sightings.sighting('chat')).seenAt).to.equal(null);
          await sightings.saw(['chat', 'executor_engine']);
          now = 40_000;
          await sightings.saw(['chat']);
          expect(await sightings.sighting('chat')).to.deep.equal({
            seenAt: 50_000,
            now: 40_000,
          });
          expect((await sightings.sighting('executor_engine')).seenAt).to.equal(
            50_000,
          );
        });

        it('engine runs are served once a worker showing the engine feature was seen, on a ready deployment', async () => {
          const names = ['DOC_STORE', 'AGENT_HARNESS_RELAY_ENABLED', 'AGENT_HARNESS_WORKER_ENABLED'];
          const saved = names.map((name) => process.env[name]);
          const journal = currentJournalCapability();
          try {
            recordJournalCapability(null);
            process.env.AGENT_HARNESS_WORKER_ENABLED = 'false';
            expect(await pgEngineRunsServed()).to.equal(false);
            process.env.DOC_STORE = 'postgres';
            process.env.AGENT_HARNESS_RELAY_ENABLED = 'true';
            process.env.AGENT_HARNESS_WORKER_ENABLED = 'true';
            await new PgWorkerFeatureSightings().saw(['executor_engine']);
            expect(await pgEngineRunsServed()).to.equal(true);
          } finally {
            names.forEach((name, i) => {
              if (saved[i] === undefined) delete process.env[name];
              else process.env[name] = saved[i];
            });
            recordJournalCapability(journal);
          }
        });

        it('the journal is durable on PostgreSQL only when every harness store is there', async () => {
          const recorded: JournalCapability[] = [];
          const record = (capability: JournalCapability) => recorded.push(capability);
          expect(await new PgJournalDurabilityProbe(undefined, record).probe()).to.deep.equal({
            'journal.durable': true,
          });
          expect(
            await new PgJournalDurabilityProbe(() => ['memory'], record).probe(),
          ).to.deep.equal({ 'journal.durable': false });
          expect(recorded).to.deep.equal([
            { durable: true, reason: 'postgres' },
            { durable: false, reason: 'postgres_incomplete' },
          ]);
        });

        it('the active orgs are every org not deleted, read as the jobs role', async () => {
          const live = hexOrg();
          const gone = hexOrg();
          await stack.admin(async (c) => {
            for (const [orgId, deleted] of [
              [live, false],
              [gone, true],
            ] as const) {
              await c.query(
                `INSERT INTO identity.orgs (org_id, domain, contact_email, account_type, is_deleted, created_at, updated_at)
               VALUES ($1, $2, $3, 'business', $4, now(), now())`,
                [orgId, `${orgId}.example`, `admin@${orgId}.example`, deleted],
              );
            }
          });
          const orgs = await pgActiveOrgIds();
          expect(orgs).to.include(live);
          expect(orgs).not.to.include(gone);
        });
      });

      describe("a run whose host pinned its earlier turns, as admission on PostgreSQL stores it", () => {
        const PINNED = [
          { role: 'user_query', content: 'what do our plans say?' },
          { role: 'bot_response', content: 'The public plan lists three themes.', _ref: 'row-2', _ver: 'v1' },
        ];
        let clock: ReturnType<typeof contractClock>;
        let backend: ReturnType<typeof pgBackend>;
        let orgId: string;
        let owner: string;
        let host: string;
        let rows: TurnRowFields;

        beforeEach(async () => {
          clock = contractClock();
          backend = pgBackend(clock);
          await backend.reset!();
          orgId = hexOrg();
          owner = hexOrg();
          host = hexOrg();
          rows = { question: { authorUserId: host }, answer: { requestedBy: host }, basis: { readers: [owner] } };
        });

        const send = async (
          sessionId: string | undefined,
          query: string,
          pinnedHistory?: Array<Record<string, unknown>>,
          turnRows?: TurnRowFields,
          given?: SourcesGiven,
          senderHistory?: SenderHistoryCheck,
        ) => {
          const outcome = await new RunAdmissionService({
            store: backend.admissionStore,
            rollout: fixedRollout(() => ({ ...HARNESS_ENABLED, harnessMajor: 2 as const })),
            clock,
            agentAccess: grantingAccess((agentKey) => agentDefinition({ agentKey })),
            modelAccess: testModelAccess(),
            senderHistory: () => senderHistory ?? (given !== undefined ? async () => ({ given }) : undefined),
          }).submit({
            orgId,
            actorId: owner,
            ...(sessionId !== undefined ? { sessionId } : {}),
            idempotencyKey: `k-${query}`,
            deadlineMs: 9_000,
            input: { query, recordIds: [], filters: {}, attachments: [], model: { chatMode: 'auto' } },
            ...(pinnedHistory !== undefined ? { pinnedHistory } : {}),
            ...(turnRows !== undefined ? { turnRows } : {}),
          });
          if (outcome.route !== 'durable') expect.fail('expected durable');
          return outcome.admission;
        };

        const answer = async (run: HarnessRun, text: string): Promise<void> => {
          const h = createContractHarness(backend, clock);
          const claimed = await h.claim(run, `worker-${run.runId}`);
          await h.service.commit({
            commandId: `complete-${run.runId}`,
            orgId: run.orgId,
            runId: run.runId,
            workerId: `worker-${run.runId}`,
            attemptId: `attempt-worker-${run.runId}`,
            fence: claimed.fence,
            events: [
              workerEvent(
                'x.pipeshub.answer.finalized',
                { outcome: 'answered', answer: text, partTexts: [text], citations: [], confidence: null },
                { critical: false },
              ),
            ],
            legacyEvents: [],
            transition: { status: 'completed', outcome: 'answer' },
            outbox: [],
          });
        };

        const messages = async (sessionId: string) =>
          (
            await inOrg(orgId, () => getConversationRepository().listMessages(sessionId, { orgId }))
          ).map((row) => row.dto as unknown as Record<string, unknown>);

        /** A first turn, answered, for the pinned turn to follow. */
        const firstTurn = async (): Promise<string> => {
          const first = await send(undefined, 'first');
          await answer(first.run, 'One.');
          return first.sessionId;
        };

        it('an import names the records its unlabelled answers used, and stays unknown', async () => {
          const sessionId = await firstTurn();
          await inOrg(orgId, () =>
            getConversationRepository().appendMessages(sessionId, orgId, [
              { messageType: 'user_query', content: 'What is the leave policy?' },
              { messageType: 'bot_response', content: 'Twenty-five days.', citations: [] },
            ] as unknown as NewMessage[]),
          );
          await send(sessionId, 'make a file of that', undefined, undefined, { recordIds: ['rec-a'], readCut: true, complete: true });
          const label = (await backend.journal.readStream(orgId, sessionId, 0, 100)).find(
            (event) => event.type === 'x.pipeshub.history.labelled',
          );
          expect(label?.data?.['label']).to.deep.equal({ complete: false, sources: [{ kind: 'indexed', recordId: 'rec-a' }] });
        });

        it('a chat imported before its sources were named: the next turn of the same person names them, once', async () => {
          const sessionId = await firstTurn();
          await inOrg(orgId, () =>
            getConversationRepository().appendMessages(sessionId, orgId, [
              { messageType: 'user_query', content: 'What is the leave policy?' },
              { messageType: 'bot_response', content: 'Twenty-five days.', citations: [] },
            ] as unknown as NewMessage[]),
          );
          const moved = await send(sessionId, 'and sick leave?');
          await answer(moved.run, 'Ten days.');
          const given = { recordIds: ['rec-a'], readCut: true as const, complete: true };
          const next = await send(sessionId, 'make a file of that', undefined, undefined, given);
          expect((await send(sessionId, 'make a file of that', undefined, undefined, given)).created).to.equal(false);

          const events = await backend.journal.readStream(orgId, sessionId, 0, 100);
          expect(
            events
              .filter((event) => event.type === 'x.pipeshub.history.labelled')
              .map((event) => [event.runId, event.data?.['label']]),
          ).to.deep.equal([
            [moved.run.runId, { complete: false, sources: [] }],
            [next.run.runId, { complete: false, sources: [{ kind: 'indexed', recordId: 'rec-a' }] }],
          ]);
          expect(events.filter((event) => event.type === 'session.imported')).to.have.length(1);
        });

        it('a turn given turns of its own names the records its person could open of them', async () => {
          const sessionId = await firstTurn();
          const pinned = await send(sessionId, 'and the budget?', PINNED, rows, { recordIds: ['rec-a'], complete: true });
          const labels = (await backend.journal.readStream(orgId, sessionId, 0, 100)).filter(
            (event) => event.type === 'x.pipeshub.history.labelled',
          );
          expect(labels.map((event) => [event.runId, event.data?.['label']])).to.deep.equal([
            [pinned.run.runId, { complete: false, sources: [{ kind: 'indexed', recordId: 'rec-a' }] }],
          ]);
        });

        it('an answer written after the check of the history is checked before the run is given it', async () => {
          const given = { recordIds: ['rec-1'], complete: true };
          const turns = [{ role: 'user_query', content: 'first' }];
          const sessionId = await firstTurn();
          // The first check read the chat before the answer was there.
          let asked = 0;
          const { run } = await send(sessionId, 'next', undefined, undefined, undefined, async () => {
            asked += 1;
            return asked === 1 ? { given: { recordIds: [], complete: true }, through: 0 } : { withheld: { turns, key: 'k' }, given, through: 2 };
          });
          expect(asked).to.equal(2);
          const stored = await backend.executionStore.get(orgId, run.runId);
          expect(await admittedHistory(backend, run)).to.deep.equal(turns);
          expect(stored?.sourcesGiven).to.deep.equal(given);

          // Never checked: nothing is written.
          const { sessionId: other, run: first } = await send(undefined, 'other');
          await answer(first, 'One.');
          const before = (await messages(other)).length;
          let refused: unknown;
          await send(other, 'never', undefined, undefined, undefined, async () => ({ given, through: 0 })).catch((error: unknown) => {
            refused = error;
          });
          expect(refused).to.be.instanceOf(HistoryUncheckedError);
          expect(await messages(other)).to.have.length(before);
        });

        it("a new conversation's first pinned turn carries exactly the pinned turns, and its question names its run without host fields", async () => {
          const first = await send(undefined, 'and the budget?', PINNED, { answer: rows.answer });
          expect(first.run.requires?.features).to.include(PINNED_HISTORY_FEATURE);
          expect(await admittedHistory(backend, first.run)).to.deep.equal(PINNED);
          const question = (await messages(first.sessionId)).find((row) => row['_id'] === first.run.userMessageKey);
          expect(question).to.include({ runId: first.run.runId });
        });

        it("a pinned turn's question carries the host's fields; its run keeps those for its answer, which carries them", async () => {
          const sessionId = await firstTurn();
          const pinned = await send(sessionId, 'and the budget?', PINNED, rows);
          expect(pinned.run.requires?.features).to.include(PINNED_HISTORY_FEATURE);
          expect(pinned.run.turnRows).to.deep.equal({ answer: rows.answer, basis: rows.basis });
          expect((await backend.executionStore.get(orgId, pinned.run.runId))?.turnRows).to.deep.equal({
            answer: rows.answer,
            basis: rows.basis,
          });
          const question = (await messages(sessionId)).find((row) => row['_id'] === pinned.run.userMessageKey);
          // The run that answers it, as the classic loop names it on a question.
          expect(question).to.include({
            messageType: 'user_query',
            content: 'and the budget?',
            authorUserId: host,
            runId: pinned.run.runId,
          });
          await answer(pinned.run, 'Four.');
          const reply = (await messages(sessionId)).find(
            (row) => row['runId'] === pinned.run.runId && row['messageType'] === 'bot_response',
          );
          expect(reply).to.include({
            messageType: 'bot_response',
            content: 'Four.',
            requestedBy: host,
            inReplyTo: pinned.run.userMessageKey,
          });
        });

        it("an unpinned turn's fields are never stored: not on its question, its run or its answer", async () => {
          const sessionId = await firstTurn();
          const unpinned = await send(sessionId, 'two', undefined, rows);
          expect(unpinned.run).to.not.have.property('turnRows');
          expect(await backend.executionStore.get(orgId, unpinned.run.runId)).to.not.have.property('turnRows');
          await answer(unpinned.run, 'Two.');
          const own = (await messages(sessionId)).filter(
            (r) => r['runId'] === unpinned.run.runId || r['_id'] === unpinned.run.userMessageKey,
          );
          expect(own.map((r) => r['messageType'])).to.deep.equal(['user_query', 'bot_response']);
          for (const row of own) {
            expect(row['authorUserId'] ?? null).to.equal(null);
            expect(row['requestedBy'] ?? null).to.equal(null);
            expect(row['inReplyTo'] ?? null).to.equal(null);
          }
        });

        it('a pinned turn with fields for its question only: its run keeps none', async () => {
          const sessionId = await firstTurn();
          const pinned = await send(sessionId, 'three', PINNED, { question: { authorUserId: host } });
          expect(pinned.run).to.not.have.property('turnRows');
          expect(await backend.executionStore.get(orgId, pinned.run.runId)).to.not.have.property('turnRows');
        });

        it('a pinned run whose pinned turns give earlier tool results is marked so; one whose turns give none is not', async () => {
          const sessionId = await firstTurn();
          const [question, reply] = PINNED as unknown as [Record<string, unknown>, Record<string, unknown>];
          const given = await send(sessionId, 'three', [
            question,
            { ...reply, tool_results: [{ tool_name: 'search', result: 'three themes' }] },
          ]);
          expect(given.run.earlierResults).to.equal(true);
          await answer(given.run, 'Three.');
          const none = await send(sessionId, 'four', PINNED);
          expect(none.run).to.not.have.property('earlierResults');
        });
      });
    },
  );
}
