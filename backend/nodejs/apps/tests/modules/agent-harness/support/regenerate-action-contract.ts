/**
 * Regenerate after an action, on every store that keeps a conversation: MongoDB (`ux3-regenerate.mongo.itest.ts`) and
 * PostgreSQL (`execution-store.pg.itest.ts`). An answer whose run started an action is refused in the admission's own
 * transaction, and the stored turn is as it was.
 */
import { expect } from 'chai';
import { makeOrgContext, runWithOrgContext } from '../../../../src/libs/context/orgContext';
import { BadRequestError, ConflictError } from '../../../../src/libs/errors/http.errors';
import { refuseRepeatedAction } from '../../../../src/modules/agent-harness/application/started-actions';
import { HarnessRun, StoreClock } from '../../../../src/modules/agent-harness/domain/execution';
import { contractClock, ContractBackend, ContractHarness, createContractHarness } from './execution-store-contract';
import { workerEvent } from './journal-fixtures';
import { HARNESS_ENABLED } from './rollout';

export interface RegenerateBackend extends ContractBackend {
  /** The conversation's rows, oldest first. */
  rows(orgId: string, sessionId: string): Promise<Array<{ id: string; type: string; content: string }>>;
  /** Removes the run's journal, as an erasure or a restore can. */
  dropJournal(orgId: string, runId: string): Promise<void>;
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
        before?: (run: HarnessRun) => Promise<void>;
      } = {},
    ) => {
      const { run, sessionId } = await h.admit();
      await finish(run, calls, options.transition ?? { status: 'completed', outcome: 'answer' }, options.answer);
      await options.before?.(run);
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
      // Bound as a request of the other organisation binds it, so the store itself has to keep the run from it.
      const other = h.newTenant().orgId;
      await runWithOrgContext(makeOrgContext({ orgId: other, userId: 'u1', kind: 'user', source: 'jwt' }), async () => {
        expect(await backend.journal.readRun(other, run.runId, 0, 10, { types })).to.deep.equal([]);
        const refused = await refuseRepeatedAction(backend.journal, other, { runId: run.runId }).catch((e: unknown) => e);
        expect(refused, 'nothing of the other organisation is told').to.be.instanceOf(ConflictError);
        // A store that refuses to read for an organisation that is not the bound one never reads as "it ran nothing".
        const crossed = await refuseRepeatedAction(backend.journal, run.orgId, { runId: run.runId }).catch((e: unknown) => e);
        expect(crossed instanceof ConflictError || crossed instanceof BadRequestError).to.equal(true);
      });
    });
  });
}
