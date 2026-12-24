/**
 * An answer generated again keeps the messages that were added while it was written, on MongoDB and PostgreSQL alike:
 * they stand in the chat only in the answer that regenerate removes, so they wait on the new run, queued in the same
 * transaction. The in-memory store has no conversation to regenerate in, so this is not part of the store contract.
 */
import { expect } from 'chai';
import type { JournalEventInput } from '../../../../src/modules/agent-harness/domain/journal';
import type { HarnessRun, RunTransition } from '../../../../src/modules/agent-harness/domain/execution';
import { sourceKey } from '../../../../src/modules/agent-harness/projection/citation-source';
import { inlineContent } from '../../../../src/modules/agent-harness/projection/timeline';
import {
  conflictCode,
  contractClock,
  createContractHarness,
  freshContractBackend,
  type ContractBackendFactory,
  type ContractHarness,
  type ContractHooks,
} from './execution-store-contract';
import { workerEvent } from './journal-fixtures';
import { HARNESS_ENABLED } from './rollout';

const AGENT = { agentKey: 'agent-1', authorization: 'Bearer user' };
const FILE = { recordId: 'rec-1', virtualRecordId: 'v-1', recordName: 'policy.pdf', mimeType: 'application/pdf', extension: 'pdf' };
const text = (query: string, attachments: Array<Record<string, unknown>> = []) => ({
  input: { query, recordIds: [], filters: {}, attachments, model: { chatMode: 'auto' } },
});
const COMPLETED: RunTransition = { status: 'completed', outcome: 'answer' };
const FAILED: RunTransition = { status: 'failed', errorType: 'model_failed', detail: { kind: 'fail' } };
const took = (messageSeq: number): JournalEventInput => workerEvent('input.consumed', { messageSeq });
const ANSWER = workerEvent(
  'x.pipeshub.answer.finalized',
  { outcome: 'answered', answer: 'Ten days.', partTexts: ['Ten days.'], citations: [], confidence: null },
  { critical: false },
);

export function describeRegenerateAddedMessages(
  name: string,
  createBackend: ContractBackendFactory,
  hooks: ContractHooks = {},
): void {
  describe(`Regenerate keeps the messages added to an answer: ${name}`, function () {
    this.timeout(60_000);
    let h: ContractHarness;

    if (hooks.before) before(hooks.before);
    if (hooks.after) after(hooks.after);
    beforeEach(async () => {
      const clock = contractClock();
      h = createContractHarness(await freshContractBackend(createBackend, clock), clock);
      h.setRollout({ ...HARNESS_ENABLED, harnessMajor: 2 });
      h.setRecordAccess({
        decide: async ({ sources }) => new Map(sources.map((source) => [sourceKey(source), 'readable' as const])),
      });
    });

    const end = async (run: HarnessRun, transition: RunTransition, events: JournalEventInput[] = []) => {
      const claimed = await h.claim(run);
      return commit(claimed, 'end', transition, events);
    };
    const commit = (run: HarnessRun, id: string, transition: RunTransition, events: JournalEventInput[]) =>
      h.service.commit({
        commandId: `${run.runId}:${id}`,
        orgId: run.orgId,
        runId: run.runId,
        workerId: 'worker-a',
        attemptId: 'attempt-worker-a',
        fence: run.fence,
        events,
        legacyEvents: [],
        transition,
        outbox: [],
      });
    const add = (sessionId: string, query: string, attachments?: Array<Record<string, unknown>>) =>
      h.admit({ ...AGENT, sessionId, ...text(query, attachments) });
    const lastAnswer = async (run: HarnessRun) => (await h.backend.transcripts!.written(run)).at(-1)!;
    const again = async (run: HarnessRun, idempotencyKey?: string) =>
      h.admit({
        ...AGENT,
        sessionId: run.sessionId,
        regenerate: { messageId: String((await lastAnswer(run))['_id']) },
        ...(idempotencyKey !== undefined ? { idempotencyKey } : {}),
        ...text('something the browser made up'),
      });
    const queued = async (run: HarnessRun) =>
      (await h.backend.journal.readStream(run.orgId, run.sessionId, 0, 500))
        .filter((e) => e.type === 'input.queued' && e.runId === run.runId)
        .map((e) => ({
          seq: e.data?.['messageSeq'],
          by: e.data?.['by'],
          text: inlineContent(e.data?.['textRef']),
          files: (e.data?.['attachments'] as Array<Record<string, unknown>> | undefined)?.map((f) => f['recordId']) ?? [],
        }));
    const addedTo = async (run: HarnessRun) =>
      ((await lastAnswer(run))['parts'] as Array<Record<string, unknown>>)
        .filter((p) => p['type'] === 'user_input')
        .map((p) => [p['content'], p['consumed'] !== false]);

    it('the messages the run took wait on the new run, in their order, with their files', async () => {
      const first = await h.admit({ ...AGENT, ...text('What is the leave policy?') });
      await add(first.sessionId, 'And for contractors?', [FILE]);
      await add(first.sessionId, 'And in 2025?');
      const by = (await queued(first.run)).map((m) => m.by);
      await end(first.run, COMPLETED, [took(1), took(2), ANSWER]);

      const next = await again(first.run);
      expect(next.run.input?.query, 'the question itself').to.equal('What is the leave policy?');
      expect(next.run.pendingInputs).to.deep.equal([1, 2]);
      expect(next.run.requires?.features).to.include.members(['steering', 'steering_by', 'steering_references']);
      expect(await queued(next.run)).to.deep.equal([
        { seq: 1, by: by[0], text: 'And for contractors?', files: ['rec-1'] },
        { seq: 2, by: by[1], text: 'And in 2025?', files: [] },
      ]);

      // The run cannot end as if they were not there, and a message sent now is numbered after them.
      const claimed = await h.claim(next.run);
      expect(await conflictCode(commit(claimed, 'early', COMPLETED, []))).to.equal('INPUT_PENDING');
      expect((await add(first.sessionId, 'One more')).queued).to.deep.equal({ messageSeq: 3 });
      await commit(claimed, 'end', COMPLETED, [took(1), took(2), took(3), ANSWER]);
      expect(await addedTo(next.run)).to.deep.equal([
        ['And for contractors?', true],
        ['And in 2025?', true],
        ['One more', true],
      ]);
    });

    it('a new run that fails before it took them keeps them, and trying again asks them again', async () => {
      const first = await h.admit({ ...AGENT, ...text('What is the leave policy?') });
      await add(first.sessionId, 'And for contractors?');
      await end(first.run, COMPLETED, [took(1), ANSWER]);

      const failed = await again(first.run);
      await end(failed.run, FAILED);
      expect((await lastAnswer(failed.run))['messageType']).to.equal('error');
      expect(await addedTo(failed.run)).to.deep.equal([['And for contractors?', false]]);

      const third = await again(failed.run);
      expect((await queued(third.run)).map((m) => m.text)).to.deep.equal(['And for contractors?']);
    });

    it('the same request sent twice queues each message once', async () => {
      const first = await h.admit({ ...AGENT, ...text('What is the leave policy?') });
      await add(first.sessionId, 'And for contractors?');
      await end(first.run, COMPLETED, [took(1), ANSWER]);
      const messageId = String((await lastAnswer(first.run))['_id']);
      const request = { ...AGENT, sessionId: first.sessionId, idempotencyKey: 'again-1', regenerate: { messageId }, ...text('q') };
      const once = await h.admit(request);
      const twice = await h.admit(request);
      expect([twice.created, twice.run.runId]).to.deep.equal([false, once.run.runId]);
      expect((await queued(once.run)).map((m) => m.text)).to.deep.equal(['And for contractors?']);
    });

    it('an answer with no added message queues nothing', async () => {
      const first = await h.admit({ ...AGENT, ...text('What is the leave policy?') });
      await end(first.run, COMPLETED, [ANSWER]);
      const next = await again(first.run);
      expect(await queued(next.run)).to.deep.equal([]);
      expect(next.run.pendingInputs).to.equal(undefined);
      expect(next.run.inputSeq).to.equal(undefined);
    });
  });
}
