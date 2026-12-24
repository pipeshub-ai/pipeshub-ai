/**
 * Regenerate after an action, on every store that keeps a conversation: MongoDB (`ux3-regenerate.mongo.itest.ts`) and
 * PostgreSQL (`execution-store.pg.itest.ts`). An answer whose run started an action is refused in the admission's own
 * transaction, and the stored turn is as it was.
 */
import { randomUUID } from 'node:crypto';
import { expect } from 'chai';
import { makeOrgContext, runWithOrgContext } from '../../../../src/libs/context/orgContext';
import { getConversationRepository } from '../../../../src/libs/repositories/conversation';
import { BadRequestError, ConflictError } from '../../../../src/libs/errors/http.errors';
import {
  type ActionJournal,
  refuseRepeatedAction,
} from '../../../../src/modules/agent-harness/application/started-actions';
import { RAN_ACTION } from '../../../../src/modules/agent-harness/domain/started-actions';
import { HarnessRun, StoreClock } from '../../../../src/modules/agent-harness/domain/execution';
import { contractClock, ContractBackend, ContractHarness, createContractHarness } from './execution-store-contract';
import { workerEvent } from './journal-fixtures';
import { HARNESS_ENABLED } from './rollout';

export interface RegenerateBackend extends ContractBackend {
  /** The conversation's rows, oldest first. */
  rows(orgId: string, sessionId: string): Promise<Array<{ id: string; type: string; content: string }>>;
  /** Removes the run's journal, as an erasure or a restore can. */
  dropJournal(orgId: string, runId: string): Promise<void>;
  /** Leaves the run's journal as the chat's erasure does: its events without what they said. */
  eraseJournal(orgId: string, sessionId: string, runId: string): Promise<void>;
  /** The run the conversation's last row names, set to another. */
  renameRun(orgId: string, sessionId: string, rowId: string, runId: string): Promise<void>;
  /** As the store's admission asks whether the organisation has a run. */
  hasRun: ActionJournal<unknown>['hasRun'];
}

const intent = (effect: string, egress: string) =>
  workerEvent('tool.intent', {
    invocationId: 't1.0',
    toolId: 'jira@default/create_issue',
    argsDigest: `sha256:${'b'.repeat(64)}`,
    effect,
    sink: { egress, argsLeaveBoundary: egress !== 'none' },
  });

export function describeRegenerateActionContract(
  name: string,
  createBackend: (clock: StoreClock) => RegenerateBackend,
): void {
  describe(`regenerate after an action: ${name}`, function () {
    this.timeout(60_000);
    let backend: RegenerateBackend;
    let h: ContractHarness;

    beforeEach(async () => {
      const clock = contractClock();
      backend = createBackend(clock);
      await backend.reset?.();
      h = createContractHarness(backend, clock);
      h.setRollout({ ...HARNESS_ENABLED, harnessMajor: 2 as const });
    });

    const finish = async (
      admitted: HarnessRun,
      calls: ReturnType<typeof workerEvent>[],
      transition: Record<string, unknown>,
      answer: Record<string, unknown> | null = {},
    ): Promise<void> => {
      const run = await h.claim(admitted);
      await h.service.commit({
        commandId: `${run.runId}:end`,
        orgId: run.orgId,
        runId: run.runId,
        workerId: 'worker-a',
        attemptId: 'attempt-worker-a',
        fence: run.fence,
        events: [
          ...calls,
          ...(answer === null
            ? []
            : [
                workerEvent(
                  'x.pipeshub.answer.finalized',
                  { outcome: 'answered', answer: 'Done.', partTexts: ['Done.'], citations: [], confidence: null, ...answer },
                  { critical: false },
                ),
              ]),
        ],
        legacyEvents: [],
        transition: transition as never,
        outbox: [],
      });
    };

    /** A turn ended with `calls` in its journal, and what generating its answer again gives. */
    const again = async (
      calls: ReturnType<typeof workerEvent>[],
      options: {
        transition?: Record<string, unknown>;
        answer?: Record<string, unknown> | null;
        before?: (run: HarnessRun, rowId: string) => Promise<void>;
      } = {},
    ) => {
      const { run, sessionId } = await h.admit();
      await finish(run, calls, options.transition ?? { status: 'completed', outcome: 'answer' }, options.answer);
      await options.before?.(run, (await backend.rows(run.orgId, sessionId)).at(-1)!.id);
      const before = await backend.rows(run.orgId, sessionId);
      const result = await h
        .submit({ sessionId, regenerate: { messageId: before.at(-1)!.id } })
        .then((outcome) => outcome.route, (error: unknown) => error);
      return { run, result, before, after: await backend.rows(run.orgId, sessionId) };
    };

    it('is refused, and the answer and its question stay', async () => {
      const { result, before, after } = await again([intent('write', 'external')]);
      expect(result).to.be.instanceOf(BadRequestError);
      expect((result as Error).message).to.match(/reply ran an action\./);
      expect(before).to.have.length(2);
      expect(after).to.deep.equal(before);
    });

    it('is refused for a failed run too: Try again would act again', async () => {
      const { result, before, after } = await again([intent('write', 'external')], {
        transition: { status: 'failed', errorType: 'model_failed' },
        // What the worker writes for a failed model call: it makes the stored row an `error` answer.
        answer: { outcome: 'error', confidence: 'Low', answerMatchType: 'Error', errorCode: 'model_failed' },
      });
      expect(before.at(-1)?.type).to.equal('error');
      expect(result).to.be.instanceOf(BadRequestError);
      expect(after).to.deep.equal(before);
    });

    it('is refused for a run that failed without an answer', async () => {
      const { result, before, after } = await again([intent('write', 'external')], {
        transition: { status: 'failed', errorType: 'worker_lost' },
        answer: null,
      });
      expect(before.at(-1)?.type).to.equal('error');
      expect(result).to.be.instanceOf(BadRequestError);
      expect(after).to.deep.equal(before);
    });

    it('is refused when the journal of the run is gone', async () => {
      const { result, before, after } = await again([], { before: (run) => backend.dropJournal(run.orgId, run.runId) });
      expect(result).to.be.instanceOf(ConflictError);
      expect(after).to.deep.equal(before);
    });

    it('is refused when the journal of the run was erased', async () => {
      const { result, before, after } = await again([], {
        before: (run) => backend.eraseJournal(run.orgId, run.sessionId, run.runId),
      });
      expect(result).to.be.instanceOf(ConflictError);
      expect(after).to.deep.equal(before);
    });

    it('goes ahead for an answer of the chat loop, whose run the harness never had, in a chat it now answers', async () => {
      const { result, after } = await again([], {
        before: (run, rowId) => backend.renameRun(run.orgId, run.sessionId, rowId, randomUUID()),
      });
      expect(result).to.equal('durable');
      expect(after.map((row) => row.type)).to.deep.equal(['user_query']);
    });

    it('is refused when a try of the chat loop acted and failed since: the answer it left says nothing of it', async () => {
      const failedTry = (metadata: Map<string, unknown>) => async (run: HarnessRun, rowId: string) => {
        await backend.renameRun(run.orgId, run.sessionId, rowId, randomUUID());
        await runWithOrgContext(makeOrgContext({ orgId: run.orgId, userId: run.actorId, kind: 'user', source: 'jwt' }), () =>
          getConversationRepository().patchTurnSession(run.sessionId, run.orgId, {
            lastActivityAt: Date.now(),
            appendError: { message: 'It failed.', errorType: 'auth_error', messageId: rowId, metadata },
          }),
        );
      };
      const acted = await again([], { before: failedTry(new Map([[RAN_ACTION, true]])) });
      expect(acted.result).to.be.instanceOf(BadRequestError);
      expect(acted.after).to.deep.equal(acted.before);
      expect((await again([], { before: failedTry(new Map()) })).result, 'one that did not act').to.equal('durable');
    });

    it('goes ahead when the run only read or worked in its own sandbox', async () => {
      const { result, after } = await again([intent('read', 'external'), intent('execute', 'none')]);
      expect(result).to.equal('durable');
      expect(after.map((row) => row.type)).to.deep.equal(['user_query']);
    });

    it("reads only the asking organisation's journal, by type and in order", async () => {
      const { run } = await again([intent('write', 'external')]);
      const types = ['run.admitted', 'tool.intent'];
      const read = await backend.journal.readRun(run.orgId, run.runId, 0, 10, { types });
      expect(read.map((event) => event.type)).to.deep.equal(types);
      expect(read[1]?.data?.['effect']).to.equal('write');
      const asked: ActionJournal<unknown> = {
        hasRun: backend.hasRun,
        readRun: (...read) => backend.journal.readRun(...(read as Parameters<typeof backend.journal.readRun>)),
      };
      expect(await backend.hasRun(run.orgId, run.runId)).to.equal(true);
      // Bound as a request of the other organisation binds it, so the store itself has to keep the run from it.
      const other = h.newTenant().orgId;
      await runWithOrgContext(makeOrgContext({ orgId: other, userId: 'u1', kind: 'user', source: 'jwt' }), async () => {
        expect(await backend.journal.readRun(other, run.runId, 0, 10, { types })).to.deep.equal([]);
        // To it the id is one that nobody ran, as any made-up one: its answer goes by its own steps, and nothing says
        // that another organisation has such a run. (Every answer names a run, so an unknown one is no refusal.)
        expect(await backend.hasRun(other, run.runId), 'nothing of the other organisation is told').to.equal(false);
        await refuseRepeatedAction(asked, other, { runId: run.runId });
        // A store that refuses to read for an organisation that is not the bound one never reads as "it ran nothing".
        const crossed = await refuseRepeatedAction(asked, run.orgId, { runId: run.runId }).catch((e: unknown) => e);
        expect(crossed instanceof ConflictError || crossed instanceof BadRequestError).to.equal(true);
      });
    });
  });
}
