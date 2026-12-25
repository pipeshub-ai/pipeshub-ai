/**
 * What a durable run's tools read, cited or not, goes on its answer (`sourcesRead`), from the records each tool call
 * added to the citation state (`x.pipeshub.citations.recorded`) and its children's. The reader check shows another
 * person's answer only while every one is readable to them; an answer that states a search result without citing it is
 * judged by the record all the same.
 */
import { expect } from 'chai';
import { ExecutionService } from '../../../src/modules/agent-harness/application/execution-service';
import { JournalService } from '../../../src/modules/agent-harness/application/journal-service';
import { HarnessRun, journalStreamId, RunTransition } from '../../../src/modules/agent-harness/domain/execution';
import { JournalEvent, JournalEventInput } from '../../../src/modules/agent-harness/domain/journal';
import {
  MAX_SOURCES_READ,
  parseSourcesRead,
  sourcesReadOfRun,
} from '../../../src/modules/agent-harness/domain/sources-read';
import { ExecutionStore } from '../../../src/modules/agent-harness/ports/execution-store';
import { RunTranscript } from '../../../src/modules/agent-harness/ports/conversation-writer';
import { readJournal } from '../../contracts/support/durable';
import { contractClock, createContractHarness, DURABLE_CAPABILITIES } from './support/execution-store-contract';
import { inMemoryBackend } from './support/in-memory-backend';
import { testCipher } from './support/data-protection';
import { HARNESS_ENABLED } from './support/rollout';

const PRIVATE = 'rec-private-plan';
const recorded = (runId: string, data: Record<string, unknown>) =>
  ({ type: 'x.pipeshub.citations.recorded', runId, data }) as Pick<JournalEvent, 'type' | 'runId' | 'data'>;

describe('sourcesRead: what a durable run read', () => {
  describe('from its journal (pure)', () => {
    it('names the records, blocks, tool records and surfaced ids its calls recorded; web results name nothing', () => {
      const events = [
        recorded('run-1', {
          callId: 'c1',
          records: { v1: { id: PRIVATE }, v2: null },
          finalResults: [
            { metadata: { recordId: PRIVATE } },
            { metadata: { recordId: 'https://x', origin: 'WEB_SEARCH' } },
          ],
        }),
        recorded('run-1', { callId: 'c2', toolRecords: [{ record_id: 'rec-b' }], knownRecordIds: ['rec-c'] }),
        recorded('run-2', { callId: 'c3', records: { v9: { id: 'someone-elses' } } }),
        { type: 'tool.outcome', runId: 'run-1', data: { callId: 'c1' } } as never,
      ];
      expect(sourcesReadOfRun(events, 'run-1')).to.deep.equal({ recordIds: ['rec-b', 'rec-c', PRIVATE], complete: true });
      expect(sourcesReadOfRun([], 'run-1')).to.equal(undefined);
    });

    it("a chat message leaves it incomplete and is never listed: its access is its conversation's, not a record's", () => {
      for (const sourceKind of ['chat', ' Chat ']) {
        const chat = { metadata: { recordId: 'chat-1', sourceKind } };
        expect(sourcesReadOfRun([recorded('r', { records: { v1: { id: PRIVATE } }, finalResults: [chat] })], 'r')).to.deep.equal({
          recordIds: [PRIVATE],
          complete: false,
        });
        expect(sourcesReadOfRun([recorded('r', { toolRecords: [chat] })], 'r')).to.deep.equal({ recordIds: [], complete: false });
      }
    });

    it('an item naming no record, a child nobody could read or too many ids leave it incomplete', () => {
      expect(sourcesReadOfRun([recorded('r', { finalResults: [{ content: 'text' }] })], 'r')).to.deep.equal({ recordIds: [], complete: false });
      expect(sourcesReadOfRun([], 'r', [null])).to.deep.equal({ recordIds: [], complete: false });
      expect(sourcesReadOfRun([], 'r', [{ recordIds: ['c'], complete: true }, undefined])).to.deep.equal({ recordIds: ['c'], complete: true });
      const many = Array.from({ length: MAX_SOURCES_READ + 1 }, (_, i) => `r${String(i).padStart(5, '0')}`);
      const read = sourcesReadOfRun([recorded('r', { knownRecordIds: many })], 'r');
      expect(read?.recordIds).to.have.length(MAX_SOURCES_READ);
      expect(read?.complete).to.equal(false);
    });

    it('the entry a worker leaves for what it could not name makes the list incomplete, whatever else is named', () => {
      const events = [recorded('r', { knownRecordIds: ['rec-a'], toolRecords: [{ trimmed: true }] }), recorded('r', { knownRecordIds: ['rec-b'] })];
      expect(sourcesReadOfRun(events, 'r')).to.deep.equal({ recordIds: ['rec-a', 'rec-b'], complete: false });
    });

    it('says the run read as the agent only when every record was: one read as the person counts for them', () => {
      const asAgent = recorded('r', { records: { v1: { id: 'a' } }, asAgent: true });
      expect(sourcesReadOfRun([asAgent], 'r')).to.deep.equal({ recordIds: ['a'], complete: true, asAgent: true });
      expect(sourcesReadOfRun([asAgent, recorded('r', { knownRecordIds: ['b'] })], 'r')).to.deep.equal({ recordIds: ['a', 'b'], complete: true });
      expect(sourcesReadOfRun([asAgent], 'r', [{ recordIds: ['c'], complete: true }])).to.deep.equal({ recordIds: ['a', 'c'], complete: true });
      const stored = { recordIds: ['a'], complete: true, asAgent: true };
      expect(parseSourcesRead(stored)).to.deep.equal(stored);
      expect(parseSourcesRead({ ...stored, asAgent: 'yes' })).to.deep.equal({ recordIds: ['a'], complete: true });
    });

    it('reads a stored one back; a malformed one is never read as complete', () => {
      expect(parseSourcesRead({ recordIds: ['a'], complete: true })).to.deep.equal({ recordIds: ['a'], complete: true });
      expect(parseSourcesRead({ recordIds: ['a', 3], complete: true })).to.deep.equal({ recordIds: ['a'], complete: false });
      expect(parseSourcesRead({ recordIds: ['a'] })).to.deep.equal({ recordIds: ['a'], complete: false });
      expect(parseSourcesRead({})).to.equal(undefined);
      expect(parseSourcesRead('x')).to.equal(undefined);
    });
  });

  describe('on the answer a run that ends writes', () => {
    const RUN_ID = 'run-sources-read';
    const WORKER = { workerId: 'worker-a', attemptId: 'attempt-1' };
    const asInput = (event: JournalEvent): JournalEventInput => ({
      type: event.type,
      schemaVersion: event.schemaVersion,
      critical: event.critical,
      visibility: event.visibility,
      ...(event.labels !== undefined ? { labels: event.labels } : {}),
      ...(event.data !== undefined ? { data: event.data } : {}),
    });

    /** The recorded scenario's worker events, or `failed` and a failure, in one commit that ends the run, after `extra`. */
    async function ending(
      extra: JournalEventInput[],
      failed?: JournalEventInput[],
      errorType = 'kernel_error',
      recorded = 'agent_quick_tool_call',
    ): Promise<RunTranscript> {
      const clock = contractClock();
      const backend = inMemoryBackend(clock);
      const h = createContractHarness(backend, clock);
      h.setRollout({ ...HARNESS_ENABLED, harnessMajor: 2 });
      const transcripts: RunTranscript[] = [];
      const store = new Proxy(backend.executionStore, {
        get: (target, property, receiver) =>
          property === 'commit'
            ? (...args: Parameters<ExecutionStore['commit']>) => {
                if (args[2] !== undefined) transcripts.push(args[2]);
                return target.commit(...args);
              }
            : (Reflect.get(target, property, receiver) as unknown),
      }) as ExecutionStore;
      const service = new ExecutionService({
        store,
        journal: backend.journal,
        journals: new JournalService(backend.payloads, testCipher()),
        capabilities: DURABLE_CAPABILITIES,
      });
      const scenario = readJournal(recorded);
      const admitted = await h.admit(
        { input: { query: scenario.query, recordIds: [], filters: {}, attachments: [], model: { chatMode: 'auto' } } },
        RUN_ID,
      );
      const run: HarnessRun = (await service.claim({ orgId: admitted.run.orgId, runId: RUN_ID, ...WORKER, leaseDurationMs: 60_000 })).run;
      const worker = scenario.events.filter((event) => event.writer === 'worker').map(asInput);
      const transition: RunTransition =
        failed === undefined
          ? { status: 'completed', outcome: 'answer' }
          : { status: 'failed', errorType };
      const journals = new JournalService(backend.payloads, testCipher());
      const queued = (failed ?? []).filter((event) => event.type === 'input.queued');
      if (queued.length > 0)
        await backend.journal.append(
          await journals.prepare({ orgId: run.orgId, sessionId: run.sessionId, streamId: journalStreamId(run), runId: RUN_ID, writer: 'node', events: queued }),
          undefined as never,
        );
      await service.commit({
          commandId: 'commit-0',
          orgId: run.orgId,
          runId: RUN_ID,
          ...WORKER,
          fence: run.fence,
          events: [...extra, ...(failed?.filter((event) => !queued.includes(event)) ?? worker)],
          legacyEvents: [],
          outbox: [],
          transition,
        });
      expect(transcripts).to.have.length(1);
      return transcripts[0]!;
    }

    it("an uncited answer carries the record its search returned", async () => {
      const transcript = await ending([
        {
          type: 'x.pipeshub.citations.recorded',
          schemaVersion: 1,
          critical: false,
          visibility: 'owner',
          data: { callId: 'call-search', records: { v1: { id: PRIVATE, record_name: 'plan.md' } } },
        },
      ]);
      expect(transcript.kind).to.equal('answer');
      if (transcript.kind !== 'answer') return;
      expect(transcript.completion.sourcesRead).to.deep.equal({ recordIds: [PRIVATE], complete: true });
    });

    describe('a run that failed', () => {
      const read: JournalEventInput = {
        type: 'x.pipeshub.citations.recorded',
        schemaVersion: 1,
        critical: false,
        visibility: 'owner',
        data: { callId: 'call-search', records: { v1: { id: PRIVATE, record_name: 'plan.md' } } },
      };
      /** A recorded run that answered, took an added message and answered again, up to that message. */
      const steered = readJournal('agent_steered_after_answer').events;
      const upTo = (type: string) =>
        steered.slice(0, steered.findIndex((event) => event.type === type) + 1).filter((event) => event.writer === 'worker' || event.type === 'input.queued').map(asInput);

      it('carries it when it keeps an answer it gave before an added message', async () => {
        const transcript = await ending([read], upTo('input.consumed'));
        if (transcript.kind !== 'failure') throw new Error('expected a failure');
        expect(transcript.parts?.map((part) => part['type'])).to.deep.equal(['text', 'user_input', 'text']);
        expect(transcript.sourcesRead).to.deep.equal({ recordIds: [PRIVATE], complete: true });
      });

      it('keeps no earlier answer when what it read is not known in full', async () => {
        const unknown = { ...read, data: { callId: 'call-search', finalResults: [{ content: 'text' }] } };
        const transcript = await ending([unknown], upTo('input.consumed'));
        if (transcript.kind !== 'failure') throw new Error('expected a failure');
        expect(transcript.sourcesRead?.complete).to.equal(false);
        expect(transcript.parts?.map((part) => part['type'])).to.deep.equal(['user_input', 'text']);
        expect(transcript.parts?.some((part) => part['keptAnswer'] === true)).to.equal(false);
      });

      it('at its deadline too keeps an earlier answer only when what it read is known in full', async () => {
        const kept = async (event: JournalEventInput): Promise<unknown[]> => {
          const transcript = await ending([event], upTo('input.consumed'), 'deadline_exceeded');
          if (transcript.kind !== 'answer') throw new Error('expected the deadline answer');
          const { parts } = transcript.completion;
          if (!Array.isArray(parts)) throw new Error('expected parts on the deadline answer');
          return parts.filter((part: Record<string, unknown>) => part['keptAnswer'] === true);
        };
        expect(await kept(read)).to.have.length(1);
        expect(await kept({ ...read, data: { callId: 'call-search', finalResults: [{ content: 'text' }] } })).to.deep.equal([]);
      });

      it('carries none when it keeps no answer', async () => {
        const transcript = await ending([read], upTo('model.response'));
        expect(transcript.kind).to.equal('failure');
        expect(transcript).to.not.have.property('sourcesRead');
      });
    });

    it('a question asked before the run, which has no parts, carries it too', async () => {
      const files: JournalEventInput = {
        type: 'x.pipeshub.citations.recorded',
        schemaVersion: 1,
        critical: false,
        visibility: 'owner',
        data: { records: { v1: { id: PRIVATE, record_name: 'plan.md' } } },
      };
      const transcript = await ending([files], undefined, undefined, 'agent_pre_run_clarification');
      if (transcript.kind !== 'answer') throw new Error('expected an answer');
      expect(transcript.completion).to.not.have.property('parts');
      expect(transcript.completion.sourcesRead).to.deep.equal({ recordIds: [PRIVATE], complete: true });
    });

    it('a run that recorded no record carries none', async () => {
      const transcript = await ending([]);
      if (transcript.kind !== 'answer') throw new Error('expected an answer');
      expect(transcript.completion.sourcesRead).to.equal(undefined);
    });
  });
});
