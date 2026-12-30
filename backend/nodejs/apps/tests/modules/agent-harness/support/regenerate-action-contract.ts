/**
 * Regenerate after an action, on every store that keeps a conversation: MongoDB (`ux3-regenerate.mongo.itest.ts`) and
 * PostgreSQL (`execution-store.pg.itest.ts`). An answer whose run started an action is refused in the admission's own
 * transaction, and the stored turn is as it was.
 */
import { randomUUID } from 'node:crypto';
import { expect } from 'chai';
import { makeOrgContext, runWithOrgContext } from '../../../../src/libs/context/orgContext';
import { getConversationRepository, type ChatSessionDto, type NewMessage } from '../../../../src/libs/repositories/conversation';
import { BadRequestError, ConflictError } from '../../../../src/libs/errors/http.errors';
import {
  type ActionJournal,
  refuseRepeatedAction,
} from '../../../../src/modules/agent-harness/application/started-actions';
import { FOREIGN_TURN_STUB } from '../../../../src/modules/agent-harness/domain/session-audience';
import { answersFrom } from '../../../../src/modules/enterprise_search/utils/compared-answers';
import { createCompareBranch, replaceTurnWithBranch } from '../../../../src/modules/enterprise_search/utils/fork-conversation';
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
  options: { compares?: boolean } = {},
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

    // Compare models is off on PostgreSQL (`ChatCompareFeature`): no chat has a branch there.
    if (options.compares === true) {
      it("is refused for another person's answer in a Compare branch too, and in the chat once the branch's answer is kept", async () => {
        const { run: acted } = await h.admit();
        await finish(acted, [intent('write', 'external')], { status: 'completed', outcome: 'answer' });
        const { run: looked } = await h.admit();
        await finish(looked, [intent('read', 'external')], { status: 'completed', outcome: 'answer' });
        const { orgId, actorId: owner } = acted;
        const other = h.newTenant().actorId;
        const steps = [
          { type: 'tool_call', toolCallId: 't1', toolName: 'jira__create_issue', status: 'completed', approved: true },
          { type: 'text', content: 'Created it.' },
        ];
        const turn = (askedBy: string, content: string, answer: object): NewMessage[] =>
          [
            { messageType: 'user_query', content: `q: ${content}`, contentFormat: 'MARKDOWN', authorUserId: askedBy },
            { messageType: 'bot_response', content, contentFormat: 'MARKDOWN', requestedBy: askedBy, runId: randomUUID(), ...answer },
          ] as unknown as NewMessage[];
        const asked: ActionJournal<unknown> = {
          hasRun: backend.hasRun,
          readRun: (...read) => backend.journal.readRun(...(read as Parameters<typeof backend.journal.readRun>)),
        };
        /** What generating each answer of the chat again gives, asked as the product asks. */
        const eachAgain = async (chat: ChatSessionDto): Promise<string[]> => {
          const out: string[] = [];
          for await (const answer of answersFrom(chat, 0)) {
            out.push(
              await refuseRepeatedAction(asked, orgId, answer).then(
                () => 'goes ahead',
                (error: unknown) => {
                  if (error instanceof BadRequestError || error instanceof ConflictError) return 'refused';
                  throw error;
                },
              ),
            );
          }
          return out;
        };
        await runWithOrgContext(makeOrgContext({ orgId, userId: owner, kind: 'user', source: 'jwt' }), async () => {
          const repo = getConversationRepository();
          const chat = await repo.createSession({
            orgId,
            userId: owner,
            initiator: owner,
            title: 'Actions',
            lastActivityAt: Date.now(),
            status: 'Complete',
            sessionType: 'chat',
          });
          await repo.appendMessages(chat._id, orgId, [
            ...turn(other, 'by its steps', { parts: steps }),
            ...turn(other, 'by its run', { runId: acted.runId }),
            ...turn(owner, 'its run only read', { runId: looked.runId }),
            ...turn(owner, 'the compared one', {}),
          ]);
          expect(await eachAgain(chat), 'the chat').to.deep.equal(['refused', 'refused', 'goes ahead', 'goes ahead']);

          const question = (await repo.listMessages(chat._id, { orgId }))[6]!.dto;
          const { conversation: branch } = await createCompareBranch(chat, question, owner, orgId);
          const copies = (await repo.listMessages(branch._id, { orgId })).map(({ dto }) => dto);
          expect(copies).to.have.length(6);
          expect(copies[1]!.content).to.equal(FOREIGN_TURN_STUB);
          expect(JSON.stringify(copies), 'that it acted, never with what').to.not.match(/jira|Created it/);
          expect(await eachAgain(branch), 'the branch').to.deep.equal(['refused', 'refused', 'goes ahead']);

          await repo.appendMessages(branch._id, orgId, turn(owner, 'of the branch', { parts: steps }));
          expect(await replaceTurnWithBranch(chat, branch, 6)).to.equal(2);
          const kept = ['refused', 'refused', 'goes ahead', 'refused'];
          expect(await eachAgain(chat), "the chat with the branch's answer").to.deep.equal(kept);
          expect(await eachAgain(branch), 'the branch it came from').to.deep.equal(kept);
        });
      });
    }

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
