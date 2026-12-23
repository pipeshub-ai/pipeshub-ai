/**
 * A deleted record's text leaves the journal (`JournalRecordRedaction`), on every store: the in-memory adapters (unit
 * suite), MongoDB (`journal-record-redaction.mongo.itest.ts`) and PostgreSQL (`journal-record-redaction.pg.itest.ts`).
 * Every check reads what the store keeps and opens it with the org's key, so a text that is only hidden from a reader
 * fails it.
 */
import { expect } from 'chai';
import { createHash, randomBytes } from 'node:crypto';
import { canonicalJsonBytes } from '../../../../src/modules/agent-harness/contracts/canonical-json';
import { EnvelopeCipher } from '../../../../src/modules/agent-harness/application/envelope-cipher';
import { JournalService } from '../../../../src/modules/agent-harness/application/journal-service';
import {
  JournalRecordRedaction,
  recordIndexRecorder,
} from '../../../../src/modules/agent-harness/application/journal-record-redaction';
import { RecordingJournalStore } from '../../../../src/modules/agent-harness/application/recording-journal-store';
import { SealedJournalStore } from '../../../../src/modules/agent-harness/application/sealed-journal-store';
import { openRunContent, sealRunContent } from '../../../../src/modules/agent-harness/application/run-content-service';
import { SessionImportContent } from '../../../../src/modules/agent-harness/application/session-import-content';
import { historyLabelledEvent, sessionImportedEvent } from '../../../../src/modules/agent-harness/domain/session-import';
import { contentSealContext, parseContentRef } from '../../../../src/modules/agent-harness/domain/run-content';
import { REDACTED_OBJECT_ID, REDACTED_RESULT_TEXT } from '../../../../src/modules/agent-harness/domain/journal-record-redaction';
import {
  JournalEvent,
  JournalEventInput,
  journalPayloadSealContext,
} from '../../../../src/modules/agent-harness/domain/journal';
import type { JournalRecordIndex } from '../../../../src/modules/agent-harness/ports/journal-record-index';
import type { JournalStore } from '../../../../src/modules/agent-harness/ports/journal-store';
import type {
  PayloadReferences,
  PayloadStore,
  TransactionalPayloadStore,
} from '../../../../src/modules/agent-harness/ports/payload-store';
import { ConflictError } from '../../../../src/libs/errors/http.errors';
import { testCipher } from './data-protection';
import { workerEvent } from './journal-fixtures';

export interface RecordRedactionBackend<Tx> {
  /** The stored journal, below the sealing store. */
  journal: JournalStore<Tx>;
  payloads: PayloadStore & PayloadReferences<Tx> & TransactionalPayloadStore<Tx>;
  index: JournalRecordIndex<Tx>;
  transact<T>(work: (tx: Tx) => Promise<T>, orgId: string): Promise<T>;
  /** Runs `work` as `orgId`, as a request or a sweep binds it. */
  asOrg<T>(orgId: string, work: () => Promise<T>): Promise<T>;
  /** Marks a stream as begun before the record index, as an older build left it. */
  beganBeforeIndex(orgId: string, streamId: string): Promise<void>;
  /** Every payload the store keeps for the org, as stored. */
  storedPayloads(orgId: string): Promise<Buffer[]>;
  reset?(): Promise<void>;
}

const GONE = 'rec-gone';
const KEPT = 'rec-kept';
const GONE_TEXT = 'GONE-RECORD-PASSAGE';
const GONE_NAME = 'Gone Record Name';
const KEPT_TEXT = 'KEPT-RECORD-PASSAGE';
/** Small enough that the padded citation event below is claim-checked. */
const INLINE_MAX = 2048;

const sha256 = (bytes: Buffer): string => `sha256:${createHash('sha256').update(bytes).digest('hex')}`;

const recordEntry = (recordId: string, text: string) => ({
  recordId,
  connector: 'KB',
  content: text,
  metadata: { recordId, recordName: recordId === GONE ? GONE_NAME : 'Kept', blockText: text },
});

const citationsRecorded = (callId: string, ids: string[], pad = 0): JournalEventInput =>
  workerEvent('x.pipeshub.citations.recorded', {
    callId,
    records: Object.fromEntries(ids.map((id, i) => [`vr-${callId}-${String(i)}`, recordEntry(id, id === GONE ? GONE_TEXT : KEPT_TEXT)])),
    finalResults: ids.map((id) => ({ metadata: { recordId: id, blockText: id === GONE ? GONE_TEXT : KEPT_TEXT }, content: 'x'.repeat(pad) })),
    knownRecordNames: ids.map((id) => ({ id, name: id === GONE ? GONE_NAME : 'Kept' })),
  });

export function describeJournalRecordRedactionContract<Tx>(
  name: string,
  createBackend: () => RecordRedactionBackend<Tx>,
): void {
  describe(`journal record redaction: ${name}`, function () {
    this.timeout(60_000);
    let backend: RecordRedactionBackend<Tx>;
    let cipher: EnvelopeCipher;
    let orgId: string;
    let redaction: JournalRecordRedaction<Tx>;
    /** The object store an engine's state, its sandbox snapshots and a run's output files live in; and its purge route. */
    let stored: Map<string, Buffer>;
    let purger: { purge(orgId: string, objectId: string): Promise<void> };

    beforeEach(async () => {
      backend = createBackend();
      await backend.reset?.();
      cipher = testCipher();
      orgId = randomBytes(12).toString('hex');
      stored = new Map();
      purger = {
        // One already gone counts as deleted, as the storage service's purge route answers.
        purge: (_orgId, objectId) => {
          stored.delete(objectId);
          return Promise.resolve();
        },
      };
      redaction = new JournalRecordRedaction<Tx>({
        index: backend.index,
        journal: backend.journal,
        cipher,
        payloads: backend.payloads,
        transaction: (work) => backend.transact(work, orgId),
        objects: { purge: (o, id) => purger.purge(o, id) },
      });
    });

    const asOrg = <T>(work: () => Promise<T>): Promise<T> => backend.asOrg(orgId, work);

    const append = async (
      runId: string,
      events: JournalEventInput[],
      indexed = true,
      sessionId = 'session-1',
      writer: 'worker' | 'node' = 'worker',
    ): Promise<void> => {
      const recorder = recordIndexRecorder(backend.index);
      const service = new JournalService(backend.payloads, cipher, INLINE_MAX, indexed ? [recorder] : []);
      const sealed = new SealedJournalStore(backend.journal, cipher);
      const store = indexed ? new RecordingJournalStore(sealed, [recorder]) : sealed;
      await backend.transact(async (tx) => {
        const prepared = await service.prepare(
          { orgId, sessionId, streamId: sessionId, runId, attemptId: 'a1', fence: 1, writer, events },
          tx,
        );
        await store.append(prepared, tx);
      }, orgId);
    };

    /** A tool's result, sealed in the run's content store as a worker stores it. */
    const sealedResult = async (runId: string, text: string) => {
      const plain = canonicalJsonBytes({ content: text, isError: false });
      const stored = await asOrg(() =>
        sealRunContent(cipher, backend.payloads, { orgId, sessionId: 'session-1', runId }, plain),
      );
      return { ref: stored.ref, hash: sha256(plain), size: plain.length };
    };

    const toolCall = async (runId: string, callId: string, text: string): Promise<JournalEventInput[]> => [
      workerEvent('tool.outcome', {
        invocationId: callId,
        status: 'ok',
        labels: { integrity: 'trusted' },
        resultRef: await sealedResult(runId, text),
      }),
      workerEvent('x.pipeshub.tool.result_presented', {
        callId,
        status: 'completed',
        content: `preview ${text}`,
        resultSummary: `summary ${text}`,
        resultView: { rows: [text] },
      }),
    ];

    /**
     * Run 1 reads both records (an inline delta, a claim-checked one) and cites both; run 2 reads only the kept one.
     */
    /** The run's end, as Node journals it: nothing of the run is appended after it. */
    const end = (runId: string, indexed = true): Promise<void> =>
      append(runId, [workerEvent('run.completed', { outcome: 'answered' })], indexed, 'session-1', 'node');

    const seed = async (indexed = true, ended = true): Promise<void> => {
      await append('run-1', [citationsRecorded('c1', [GONE, KEPT]), ...(await toolCall('run-1', 'c1', `${GONE_TEXT} ${KEPT_TEXT}`))], indexed);
      await append('run-1', [citationsRecorded('c2', [GONE], 4096)], indexed);
      await append(
        'run-1',
        [
          workerEvent('x.pipeshub.answer.finalized', {
            outcome: 'answered',
            answer: 'The answer [1] [2]',
            partTexts: ['The answer [1] [2]'],
            citations: [
              { content: GONE_TEXT, chunkIndex: 1, citationType: 'vectordb|document', metadata: { recordId: GONE, recordName: GONE_NAME, blockText: GONE_TEXT, orgId } },
              { content: KEPT_TEXT, chunkIndex: 2, citationType: 'vectordb|document', metadata: { recordId: KEPT, recordName: 'Kept', orgId } },
            ],
          }),
        ],
        indexed,
      );
      await append('run-2', [citationsRecorded('c3', [KEPT]), ...(await toolCall('run-2', 'c3', KEPT_TEXT))], indexed);
      if (ended) {
        await end('run-1', indexed);
        await end('run-2', indexed);
      }
    };

    const raw = (): Promise<JournalEvent[]> => backend.journal.readStream(orgId, 'session-1', 0, 1000);

    /** Everything the org's journal keeps, opened with its key: event data, claim-checked payloads, sealed results. */
    const plaintexts = async (): Promise<{ texts: string[]; unopened: number }> => {
      const events = await raw();
      const texts: string[] = [];
      for (const event of events) {
        if (event.sealed !== undefined)
          texts.push(
            (
              await cipher.open(orgId, 'journal.data', { sessionId: event.sessionId, streamId: event.streamId, runId: event.runId ?? '', attemptId: event.attemptId ?? '', fence: event.fence ?? 0, writer: event.writer, type: event.type }, event.sealed)
            ).toString('utf8'),
          );
      }
      const contexts = [
        ...events.map((e) => ({ purpose: 'journal.payload' as const, context: journalPayloadSealContext(e, e.type) })),
        ...[...new Set(events.map((e) => e.runId ?? ''))].map((runId) => ({ purpose: 'content' as const, context: contentSealContext('session-1', runId) })),
      ];
      let unopened = 0;
      for (const blob of await backend.storedPayloads(orgId)) {
        let opened: string | null = null;
        for (const { purpose, context } of contexts) {
          try {
            opened = (await cipher.openBlob(orgId, purpose, context, blob)).toString('utf8');
            break;
          } catch {
            // another context
          }
        }
        if (opened === null) unopened += 1;
        else texts.push(opened);
      }
      // Inline result refs carry their bytes in the (opened) event data.
      for (const text of [...texts]) {
        for (const match of text.matchAll(/"inline:([A-Za-z0-9_=-]+)"/g))
          texts.push(Buffer.from(match[1] as string, 'base64url').toString('utf8'));
      }
      return { texts, unopened };
    };

    const read = async (): Promise<JournalEvent[]> =>
      new JournalService(backend.payloads, cipher).resolve(
        await new SealedJournalStore(backend.journal, cipher).readStream(orgId, 'session-1', 0, 1000),
      );

    it('leaves no text of the deleted record in what the journal keeps, and the other record as it was', async () => {
      await seed();
      const before = await plaintexts();
      expect(before.texts.some((t) => t.includes(GONE_TEXT))).to.equal(true);

      const done = await asOrg(() => redaction.redact(orgId, [GONE]));
      expect(done.events).to.be.greaterThan(0);

      const after = await plaintexts();
      expect(after.unopened, 'every stored payload is accounted for').to.equal(0);
      expect(after.texts.filter((t) => t.includes(GONE_TEXT) || t.includes(GONE_NAME))).to.deep.equal([]);
      // Run 2 never read the deleted record: its result, preview and delta are untouched.
      expect(after.texts.filter((t) => t.includes(KEPT_TEXT)).length).to.be.greaterThan(0);
      const run2 = (await read()).filter((e) => e.runId === 'run-2');
      expect(run2.find((e) => e.type === 'x.pipeshub.tool.result_presented')?.data).to.include({ content: `preview ${KEPT_TEXT}` });
      expect(await asOrg(() => backend.index.find(orgId, [GONE]))).to.deep.equal([]);
      expect((await asOrg(() => backend.index.find(orgId, [KEPT]))).length).to.be.greaterThan(0);
    });

    it('reads back as unavailable, sealed and hashed as before, the answer that used the record removed whole', async () => {
      await seed();
      const sealedBlob = (await read()).find((e) => e.type === 'tool.outcome' && e.runId === 'run-1')?.data?.resultRef as { ref: string };
      await asOrg(() => redaction.redact(orgId, [GONE]));

      // The sealing store opens every event and the claim-check's hash and size still verify: nothing throws.
      const events = (await read()).filter((e) => e.runId === 'run-1');
      const outcome = events.find((e) => e.type === 'tool.outcome')?.data as { resultRef: { ref: string; hash: string; size: number } };
      const bytes = Buffer.from(outcome.resultRef.ref.replace(/^inline:/, ''), 'base64url');
      expect(sha256(bytes)).to.equal(outcome.resultRef.hash);
      expect(bytes.length).to.equal(outcome.resultRef.size);
      expect(JSON.parse(bytes.toString('utf8'))).to.deep.equal({ content: REDACTED_RESULT_TEXT, isError: false });
      const storeRef = parseContentRef(sealedBlob.ref)?.storeRef as string;
      expect(await asOrg(() => backend.payloads.get(orgId, storeRef)), 'the sealed result is deleted').to.equal(null);

      const presented = events.find((e) => e.type === 'x.pipeshub.tool.result_presented')?.data;
      expect(presented).to.deep.equal({ callId: 'c1', status: 'completed', content: REDACTED_RESULT_TEXT });

      const deltas = events.filter((e) => e.type === 'x.pipeshub.citations.recorded').map((e) => e.data as Record<string, any>);
      const stubbed = Object.values(deltas[0]?.records as Record<string, any>).find((r) => r.recordId === GONE);
      expect(stubbed).to.deep.equal({ recordId: GONE, connector: 'KB', metadata: { recordId: GONE }, trimmed: true });
      expect(deltas[0]?.knownRecordNames).to.deep.equal([{ id: GONE, name: '' }, { id: KEPT, name: 'Kept' }]);
      expect(deltas[1]?.finalResults).to.deep.equal([{ metadata: { recordId: GONE }, trimmed: true }]);

      // Every event of the rewritten run from its first rewritten one on says so, so a reader holding it reads it again.
      expect((await raw()).filter((e) => e.runId === 'run-1').every((e) => (e.rev ?? 0) >= 1)).to.equal(true);
      expect((await raw()).filter((e) => e.runId === 'run-2').every((e) => e.rev === undefined)).to.equal(true);

      const answer = events.find((e) => e.type === 'x.pipeshub.answer.finalized')?.data as Record<string, any>;
      // The run used the deleted record: its answer goes whole, though it cites the kept one too, with its sources.
      expect(answer).to.deep.include({ answer: '', partTexts: [''], citations: [], sourceRemoved: true });
    });

    /** Content sealed in the run's store as a worker stores it: a message, a summary, a state. */
    const sealedText = async (runId: string, text: string) => {
      const plain = Buffer.from(text, 'utf8');
      const stored = await asOrg(() =>
        sealRunContent(cipher, backend.payloads, { orgId, sessionId: 'session-1', runId }, plain),
      );
      return { ref: stored.ref, hash: sha256(plain), size: plain.length };
    };
    const DIGEST = `sha256:${'d'.repeat(64)}`;
    /** An object stored with `text` in it (an engine's state, a snapshot, an output file), as the event names it. */
    const object = (id: string, text = '') => {
      stored.set(id, Buffer.from(text, 'utf8'));
      return { objectId: id, contentHash: 'h', sizeBytes: 10 };
    };

    /** Each event of a run's own text or state, holding `text`; and what it must read as once the run is redacted. */
    const runText: Array<{
      type: string;
      event: (runId: string, text: string) => Promise<JournalEventInput>;
      redacted: (data: Record<string, any>) => void;
    }> = [
      {
        type: 'message.completed',
        event: async (runId, text) => workerEvent('message.completed', { role: 'assistant', textRef: await sealedText(runId, text), isFinal: true }),
        redacted: (data) => expect(data.textRef.size).to.equal(0),
      },
      {
        type: 'reasoning.completed',
        event: async (runId, text) => workerEvent('reasoning.completed', { textRef: await sealedText(runId, text), redacted: false }),
        redacted: (data) => expect(data).to.deep.equal({ redacted: true }),
      },
      {
        type: 'model.response',
        event: async (runId, text) =>
          workerEvent('model.response', {
            messageRef: await sealedText(runId, JSON.stringify({ text, toolCalls: [{ id: 'call-1', name: 'search', args: { q: text } }] })),
            rawRef: await sealedText(runId, text),
            toolCalls: [{ callId: 'call-1', modelName: 'search', argsDigest: DIGEST }],
            usage: { inputTokens: 1, outputTokens: 1 },
            provider: 'p',
            transport: 't',
          }),
        redacted: (data) => {
          expect(data).to.not.have.property('rawRef');
          const bytes = Buffer.from((data.messageRef.ref as string).replace(/^inline:/, ''), 'base64url');
          // Still a message a fold decodes (`decode_assistant`): no text, the calls kept without their arguments.
          expect(JSON.parse(bytes.toString('utf8'))).to.deep.equal({ text: '', toolCalls: [{ id: 'call-1', name: 'search', args: {} }] });
          expect(sha256(bytes)).to.equal(data.messageRef.hash);
        },
      },
      {
        type: 'context.compacted',
        event: async (runId, text) => workerEvent('context.compacted', { range: { fromSeq: 1, toSeq: 2 }, summaryRef: await sealedText(runId, text) }),
        redacted: (data) => expect(data.summaryRef.size).to.equal(0),
      },
      {
        type: 'x.pipeshub.message.presented',
        event: async (_runId, text) => workerEvent('x.pipeshub.message.presented', { text, reasoning: `thought about ${text}` }),
        redacted: (data) => expect(data).to.deep.equal({ text: '' }),
      },
      {
        type: 'x.pipeshub.tool.call_presented',
        event: async (_runId, text) =>
          workerEvent('x.pipeshub.tool.call_presented', {
            callId: 'call-2',
            toolName: 'send_email',
            argsJson: JSON.stringify({ body: text }),
            args: JSON.stringify({ body: text }),
            argsSummary: `mail ${text}`,
            step: { action: 'webSearch', target: text },
          }),
        redacted: (data) => expect(data).to.deep.equal({ callId: 'call-2', toolName: 'send_email', argsJson: '{}' }),
      },
      {
        type: 'x.pipeshub.engine.progress',
        event: async (_runId, text) =>
          workerEvent('x.pipeshub.engine.progress', { tool: 'code_task', taskId: 'task-1', kind: 'output', text, data: { output: text }, turnId: 'turn-1', seq: 1 }),
        redacted: (data) => expect(data).to.include({ text: '' }).and.to.have.property('data').that.deep.equals({}),
      },
      {
        type: 'x.pipeshub.native.unknown',
        event: async (runId, text) =>
          workerEvent('x.pipeshub.native.unknown', { turnId: 'turn-1', kind: 'agent/message', sizeBytes: 40, truncated: false, content: await sealedText(runId, JSON.stringify({ text })) }),
        redacted: (data) => expect(data).to.include({ sizeBytes: 0, truncated: false }).and.to.have.nested.property('content.size', 0),
      },
      {
        type: 'task.created',
        event: async (_runId, text) => workerEvent('task.created', { taskId: 'step-1', title: `Check ${text}`, status: 'pending', deps: [] }),
        redacted: (data) => expect(data.title).to.equal('-'),
      },
      {
        type: 'x.pipeshub.artifact.publish_intent',
        event: async (runId, text) => {
          const { objectId } = object(`artifact-${runId}`, text);
          const plain = Buffer.from(text, 'utf8');
          return workerEvent('x.pipeshub.artifact.publish_intent', {
            intentId: `intent-${runId}`,
            artifactId: `artifact-${runId}`,
            ownerScope: 'session',
            contentRef: { ref: objectId, hash: sha256(plain), size: plain.length },
          });
        },
        redacted: (data) => expect(data.contentRef).to.include({ ref: REDACTED_OBJECT_ID, size: 0 }),
      },
      {
        type: 'engine.checkpointed',
        event: async (runId, text) =>
          workerEvent('engine.checkpointed', {
            blob: object(`state-${runId}`, text),
            engine: { kind: 'opencode', version: '1.18.34', binaryDigest: DIGEST },
            schemaVersion: 1,
            turnId: 'turn-1',
          }),
        redacted: (data) => expect(data.blob.objectId).to.equal(REDACTED_OBJECT_ID),
      },
      {
        type: 'engine.snapshotted',
        event: async (runId, text) => workerEvent('engine.snapshotted', { snapshot: object(`snap-${runId}`, text), turnId: 'turn-1', reason: 'turn_end' }),
        redacted: (data) => expect(data.snapshot.objectId).to.equal(REDACTED_OBJECT_ID),
      },
    ];

    for (const kind of runText) {
      it(`a run that read the record keeps none of its own text: ${kind.type}; another run keeps its own, and a second call changes nothing`, async () => {
        await seed(true, false);
        await append('run-1', [await kind.event('run-1', `model wrote ${GONE_TEXT}`)]);
        await append('run-2', [await kind.event('run-2', `model wrote ${KEPT_TEXT}`)]);
        const before = (await read()).find((e) => e.type === kind.type && e.runId === 'run-2')?.data;
        await end('run-1');
        await end('run-2');

        await asOrg(() => redaction.redact(orgId, [GONE]));

        const events = await read();
        kind.redacted(events.find((e) => e.type === kind.type && e.runId === 'run-1')?.data as Record<string, any>);
        expect(events.find((e) => e.type === kind.type && e.runId === 'run-2')?.data).to.deep.equal(before);
        const after = await plaintexts();
        expect(after.unopened).to.equal(0);
        expect(after.texts.filter((t) => t.includes(GONE_TEXT))).to.deep.equal([]);
        // The object store keeps nothing of the run that read the record: its stored objects are deleted.
        expect([...stored.values()].filter((b) => b.toString('utf8').includes(GONE_TEXT))).to.deep.equal([]);
        expect([...stored.values()].filter((b) => b.toString('utf8').includes(KEPT_TEXT)).length).to.equal(stored.size);
        const first = await raw();
        expect(await asOrg(() => redaction.redact(orgId, [GONE]))).to.deep.equal({ events: 0 });
        expect(await raw()).to.deep.equal(first);
      });
    }

    for (const [type, objectOf, objectId] of [
      ['engine.checkpointed', (d: Record<string, any>) => d.blob.objectId, 'state-run-1'],
      ['x.pipeshub.artifact.publish_intent', (d: Record<string, any>) => d.contentRef.ref, 'artifact-run-1'],
    ] as const) {
      it(`deletes a run's stored object (${type}) before it stops naming it: a failed delete leaves the event for the retry; no store fails closed`, async () => {
        await seed(true, false);
        const kind = runText.find((k) => k.type === type)!;
        await append('run-1', [await kind.event('run-1', `state of ${GONE_TEXT}`)]);
        await end('run-1');
        await end('run-2');
        const naming = async () => objectOf((await read()).find((e) => e.type === type)?.data as Record<string, any>);

        const working = purger;
        purger = { purge: () => Promise.reject(new Error('storage down')) };
        let failed: unknown;
        try {
          await asOrg(() => redaction.redact(orgId, [GONE]));
        } catch (error) {
          failed = error;
        }
        expect((failed as Error).message).to.equal('storage down');
        expect(await naming()).to.equal(objectId);
        expect(stored.has(objectId)).to.equal(true);

        const unwired = new JournalRecordRedaction<Tx>({
          index: backend.index,
          journal: backend.journal,
          cipher,
          payloads: backend.payloads,
          transaction: (work) => backend.transact(work, orgId),
        });
        let refused: unknown;
        try {
          await asOrg(() => unwired.redact(orgId, [GONE]));
        } catch (error) {
          refused = error;
        }
        expect(refused).to.be.instanceOf(Error);
        expect(await naming()).to.equal(objectId);

        purger = working;
        await asOrg(() => redaction.redact(orgId, [GONE]));
        expect(await naming()).to.equal(REDACTED_OBJECT_ID);
        expect(stored.has(objectId)).to.equal(false);
        expect(await asOrg(() => redaction.redact(orgId, [GONE]))).to.deep.equal({ events: 0 });
      });
    }

    it("keeps the person's own message in a run that read the record", async () => {
      await seed(true, false);
      const user = workerEvent('message.completed', { role: 'user', textRef: await sealedText('run-1', 'what does the report say?'), isFinal: false });
      await append('run-1', [user]);
      await end('run-1');
      await asOrg(() => redaction.redact(orgId, [GONE]));
      const kept = (await read()).find((e) => e.type === 'message.completed' && e.runId === 'run-1')?.data as Record<string, any>;
      expect(kept.textRef.size).to.equal(Buffer.byteLength('what does the report say?'));
    });

    it('empties an answer whose every source was deleted, and its reasoning', async () => {
      await append('run-4', [
        citationsRecorded('c5', [GONE]),
        workerEvent('x.pipeshub.answer.finalized', {
          outcome: 'answered',
          answer: `Plainly: ${GONE_TEXT}. More [1].`,
          partTexts: [`Plainly: ${GONE_TEXT}. More [1].`],
          citations: [{ content: GONE_TEXT, chunkIndex: 1, citationType: 'vectordb|document', metadata: { recordId: GONE, orgId } }],
          reasoning: [{ turnIndex: 0, content: `thinking about ${GONE_TEXT}` }],
        }),
      ]);
      await end('run-4');
      await asOrg(() => redaction.redact(orgId, [GONE]));
      const answer = (await read()).find((e) => e.type === 'x.pipeshub.answer.finalized' && e.runId === 'run-4')?.data as Record<string, any>;
      expect(answer).to.deep.include({ answer: '', partTexts: [''], reasoning: [], citations: [], sourceRemoved: true });
      expect((await plaintexts()).texts.filter((t) => t.includes(GONE_TEXT))).to.deep.equal([]);
    });

    /** A run admitted with the session's earlier history (`session.imported` and its label), inline or sealed. */
    const imported = async (runId: string, sealed: boolean) => {
      const turns = [
        { role: 'user_query', content: 'what does the report say?', _ref: 'row-q' },
        { role: 'bot_response', content: `It says ${GONE_TEXT}`, _ref: 'row-gone', referenceData: [{ name: GONE_NAME }] },
        { role: 'bot_response', content: `It says ${KEPT_TEXT}`, _ref: 'row-kept' },
      ];
      const content = new SessionImportContent(cipher, backend.payloads, sealed ? 1 : 1_000_000);
      const { ref } = await asOrg(() => content.store({ orgId, sessionId: 'session-1', runId }, { upToMessageSeq: 3, turns } as never));
      await append(
        runId,
        [sessionImportedEvent({ upToMessageSeq: 3, turns } as never, ref), historyLabelledEvent(ref, { complete: true, sources: [] } as never)],
        true,
        'session-1',
        'node',
      );
      return ref;
    };

    /** The import as the journal keeps it now: its event's data, the transcript it names, and its label's digest. */
    const importOf = async (runId: string) => {
      const events = (await read()).filter((e) => e.runId === runId);
      const data = events.find((e) => e.type === 'session.imported')?.data as Record<string, any>;
      const ref = data.transcriptRef.ref as string;
      const sealedRef = parseContentRef(ref);
      const bytes = sealedRef === null
        ? Buffer.from(ref.replace(/^inline:/, ''), 'base64url')
        : await asOrg(() => openRunContent(cipher, backend.payloads, { orgId, sessionId: 'session-1', runId: sealedRef.writerRunId }, sealedRef.storeRef));
      const label = events.find((e) => e.type === 'x.pipeshub.history.labelled')?.data as Record<string, any>;
      return { data, turns: JSON.parse((bytes as Buffer).toString('utf8')), label };
    };

    for (const sealed of [false, true]) {
      it(`clears what the record's rows gave a run's imported history (${sealed ? 'sealed' : 'inline'}), its label following the new digest`, async () => {
        const withImports = new JournalRecordRedaction<Tx>({
          index: backend.index,
          journal: backend.journal,
          cipher,
          payloads: backend.payloads,
          transaction: (work) => backend.transact(work, orgId),
          importedHistory: { namingRows: async () => ({ rowIds: ['row-gone'], sessionIds: ['session-1'] }) },
        });
        const before = await imported('run-5', sealed);
        await end('run-5');

        await asOrg(() => withImports.redact(orgId, [GONE]));

        const now = await importOf('run-5');
        expect(now.turns).to.deep.equal([
          { role: 'user_query', content: 'what does the report say?', _ref: 'row-q' },
          { role: 'bot_response', content: '', _ref: 'row-gone' },
          { role: 'bot_response', content: `It says ${KEPT_TEXT}`, _ref: 'row-kept' },
        ]);
        const plain = canonicalJsonBytes(now.turns);
        expect(now.data.transcriptDigest).to.equal(sha256(plain)).and.to.equal(now.data.transcriptRef.hash);
        expect(now.data.transcriptRef.size).to.equal(plain.length);
        expect(now.label.transcriptDigest).to.equal(now.data.transcriptDigest);
        if (sealed) {
          const old = parseContentRef(before.ref)?.storeRef as string;
          expect(await asOrg(() => backend.payloads.get(orgId, old)), 'the old seal is deleted').to.equal(null);
        }
        const after = await plaintexts();
        expect(after.unopened).to.equal(0);
        expect(after.texts.filter((t) => t.includes(GONE_TEXT) || t.includes(GONE_NAME))).to.deep.equal([]);
        expect(after.texts.some((t) => t.includes(KEPT_TEXT))).to.equal(true);

        const first = await raw();
        expect(await asOrg(() => withImports.redact(orgId, [GONE]))).to.deep.equal({ events: 0 });
        expect(await raw()).to.deep.equal(first);
      });
    }

    /** The redaction with the conversation rows that name the record in `session-1` (`namingRows`). */
    const withNaming = (index: JournalRecordIndex<Tx> = backend.index) =>
      new JournalRecordRedaction<Tx>({
        index,
        journal: backend.journal,
        cipher,
        payloads: backend.payloads,
        transaction: (work) => backend.transact(work, orgId),
        objects: { purge: (o, id) => purger.purge(o, id) },
        importedHistory: { namingRows: async () => ({ rowIds: ['row-gone'], sessionIds: ['session-1'] }) },
      });

    for (const indexed of [true, false]) {
      it(`clears the quote of a recorded citation, the only event that names the record (${indexed ? 'indexed at append' : 'indexed by the backfill'})`, async () => {
        await append(
          'run-6',
          [
            workerEvent('x.pipeshub.citation.recorded', {
              citations: [
                { citationId: 'c1', recordId: GONE, blockIndex: 2, quote: { exact: GONE_TEXT }, quoteHash: 'sha256-gonegone' },
                { citationId: 'c2', recordId: KEPT, quote: { exact: KEPT_TEXT } },
              ],
            }),
          ],
          indexed,
        );
        await end('run-6', indexed);
        if (!indexed) {
          await backend.beganBeforeIndex(orgId, 'session-1');
          expect((await asOrg(() => redaction.indexOlderStreams(orgId, 10))).recordIds).to.deep.equal([GONE, KEPT]);
        }

        await asOrg(() => redaction.redact(orgId, [GONE]));

        expect((await plaintexts()).texts.filter((t) => t.includes(GONE_TEXT))).to.deep.equal([]);
        expect((await read()).find((e) => e.type === 'x.pipeshub.citation.recorded')?.data).to.deep.equal({
          citations: [
            { citationId: 'c1', recordId: GONE, blockIndex: 2 },
            { citationId: 'c2', recordId: KEPT, quote: { exact: KEPT_TEXT } },
          ],
        });
        expect(await asOrg(() => redaction.redact(orgId, [GONE]))).to.deep.equal({ events: 0 });
      });
    }

    it('finds again an ended run whose refs an older redaction dropped, by the sessions whose rows name the record', async () => {
      await seed();
      // An older release rewrote less of the run and dropped its refs once the run had ended.
      for (const ref of await asOrg(() => backend.index.find(orgId, [GONE])))
        await asOrg(() => backend.index.forget(orgId, ref.streamId, [ref], Number.MAX_SAFE_INTEGER));
      expect(await asOrg(() => backend.index.find(orgId, [GONE]))).to.deep.equal([]);

      await asOrg(() => withNaming().redact(orgId, [GONE]));

      expect((await plaintexts()).texts.filter((t) => t.includes(GONE_TEXT))).to.deep.equal([]);
    });

    for (const [failing, other] of [['session-1', 'session-2'], ['session-2', 'session-1']] as const) {
      it(`tries every stream when one stream's stored object cannot be deleted (${failing}), then fails with its refs kept`, async () => {
        const engine = runText.find((k) => k.type === 'engine.checkpointed')!;
        for (const [sessionId, runId] of [['session-1', 'run-8'], ['session-2', 'run-9']] as const) {
          await append(runId, [citationsRecorded(`c-${runId}`, [GONE]), await engine.event(runId, `state of ${GONE_TEXT}`)], true, sessionId);
          await append(runId, [workerEvent('run.completed', { outcome: 'answered' })], true, sessionId, 'node');
        }
        const failingObject = failing === 'session-1' ? 'state-run-8' : 'state-run-9';
        const working = purger;
        purger = { purge: (o, id) => (id === failingObject ? Promise.reject(new Error('storage down')) : working.purge(o, id)) };
        let failed: unknown;
        try {
          await asOrg(() => redaction.redact(orgId, [GONE]));
        } catch (error) {
          failed = error;
        }
        purger = working;
        expect((failed as Error).message).to.equal('storage down');
        // The other session's stream was redacted all the same; the failed one keeps its refs for the retry.
        const otherEvents = await new JournalService(backend.payloads, cipher).resolve(
          await new SealedJournalStore(backend.journal, cipher).readStream(orgId, other, 0, 1000),
        );
        expect(JSON.stringify(otherEvents.map((e) => e.data))).to.not.include(GONE_TEXT);
        const refs = await asOrg(() => backend.index.find(orgId, [GONE]));
        expect(refs.map((r) => r.streamId)).to.include(failing);
      });
    }

    it('stamps an imported history rewrite in its own transaction, so a stamp that failed is done again with it', async () => {
      await imported('run-5', true);
      await end('run-5');
      let failing = true;
      const flaky = Object.assign(Object.create(backend.index) as JournalRecordIndex<Tx>, {
        markRewritten: (o: string, s: string, r: string, tx?: Tx) => {
          if (failing) {
            failing = false;
            return Promise.reject(new Error('stamp down'));
          }
          return backend.index.markRewritten(o, s, r, tx);
        },
      });
      try {
        await asOrg(() => withNaming(flaky).redact(orgId, [GONE]));
      } catch {
        // retried below
      }
      await asOrg(() => withNaming(flaky).redact(orgId, [GONE]));
      expect((await importOf('run-5')).turns[1]).to.deep.equal({ role: 'bot_response', content: '', _ref: 'row-gone' });
      expect((await raw()).filter((e) => e.runId === 'run-5').some((e) => (e.rev ?? 0) >= 1), 'its readers are told').to.equal(true);
    });

    it('removes an answer whole once one source it used goes, and a later delete of another changes nothing', async () => {
      await append('run-6', [
        citationsRecorded('c6', [GONE, KEPT]),
        workerEvent('x.pipeshub.answer.finalized', {
          outcome: 'answered',
          answer: 'A summary of both. The gone part [1]. The kept part [2].',
          partTexts: ['A summary of both. The gone part [1]. The kept part [2].'],
          citations: [
            { content: GONE_TEXT, chunkIndex: 1, citationType: 'vectordb|document', metadata: { recordId: GONE, orgId } },
            { content: KEPT_TEXT, chunkIndex: 2, citationType: 'vectordb|document', metadata: { recordId: KEPT, orgId } },
          ],
        }),
      ]);
      await end('run-6');
      const answerOf = async () =>
        (await read()).find((e) => e.type === 'x.pipeshub.answer.finalized' && e.runId === 'run-6')?.data as Record<string, any>;
      await asOrg(() => redaction.redact(orgId, [GONE]));
      const removed = await answerOf();
      expect(removed).to.deep.include({ answer: '', partTexts: [''], citations: [], sourceRemoved: true });

      await asOrg(() => redaction.redact(orgId, [KEPT]));

      expect(await answerOf()).to.deep.equal(removed);
    });

    it('changes nothing the second time', async () => {
      await seed();
      await asOrg(() => redaction.redact(orgId, [GONE]));
      const first = await raw();
      expect(await asOrg(() => redaction.redact(orgId, [GONE]))).to.deep.equal({ events: 0 });
      expect(await raw()).to.deep.equal(first);
    });

    it('finishes on a retry after a failure part way, which leaves the index rows to find it by', async () => {
      await seed();
      const rewrite = backend.index.rewrite.bind(backend.index);
      let writes = 0;
      backend.index.rewrite = async (...args) => {
        writes += 1;
        if (writes === 2) throw new Error('store went away');
        return rewrite(...args);
      };
      let failed: unknown;
      try {
        await asOrg(() => redaction.redact(orgId, [GONE]));
      } catch (error) {
        failed = error;
      }
      expect((failed as Error).message).to.equal('store went away');
      expect((await asOrg(() => backend.index.find(orgId, [GONE]))).length).to.be.greaterThan(0);
      backend.index.rewrite = rewrite;

      await asOrg(() => redaction.redact(orgId, [GONE]));
      const after = await plaintexts();
      expect(after.unopened).to.equal(0);
      expect(after.texts.filter((t) => t.includes(GONE_TEXT))).to.deep.equal([]);
    });

    it('indexes a stream begun before the index, then redacts it', async () => {
      await seed(false);
      await backend.beganBeforeIndex(orgId, 'session-1');
      expect(await asOrg(() => backend.index.find(orgId, [GONE]))).to.deep.equal([]);

      const indexed = await asOrg(() => redaction.indexOlderStreams(orgId, 10));
      expect(indexed).to.deep.equal({ recordIds: [GONE, KEPT], more: false });
      expect(await asOrg(() => redaction.indexOlderStreams(orgId, 10))).to.deep.equal({ recordIds: [], more: false });
      expect((await asOrg(() => redaction.recordIds(orgId, null, 100))).recordIds).to.deep.equal([GONE, KEPT]);

      await asOrg(() => redaction.redact(orgId, [GONE]));
      expect((await plaintexts()).texts.filter((t) => t.includes(GONE_TEXT))).to.deep.equal([]);
    });

    /** Every payload the store keeps is one an event names: none left over from an attempt that was rolled back. */
    const unnamedPayloads = async (): Promise<number> => {
      const named = new Set<string>();
      for (const event of await raw()) if (event.payloadRef !== undefined) named.add(event.payloadRef.ref);
      for (const event of await read())
        for (const match of JSON.stringify(event.data).matchAll(/"sealed:[^/"]+\/([^"]+)"/g)) named.add(match[1] as string);
      const present = await Promise.all(
        [...named].map(async (ref) => (await asOrg(() => backend.payloads.get(orgId, ref))) !== null),
      );
      return (await backend.storedPayloads(orgId)).length - present.filter(Boolean).length;
    };

    it('keeps the ref of an event appended while it ran, and redacts that event on the next call', async () => {
      await seed();
      const forget = backend.index.forget.bind(backend.index);
      let raced = false;
      backend.index.forget = async (...args) => {
        if (!raced) {
          raced = true;
          // A worker commits a delta naming the deleted record after the stream was read, before its refs go.
          await append('run-3', [citationsRecorded('c4', [GONE])]);
        }
        return forget(...args);
      };
      await asOrg(() => redaction.redact(orgId, [GONE]));
      backend.index.forget = forget;
      expect((await asOrg(() => backend.index.find(orgId, [GONE]))).map((r) => r.runId)).to.deep.equal(['run-3']);
      expect((await plaintexts()).texts.filter((t) => t.includes(GONE_TEXT)).length).to.be.greaterThan(0);

      await end('run-3');
      await asOrg(() => redaction.redact(orgId, [GONE]));
      expect(await asOrg(() => backend.index.find(orgId, [GONE]))).to.deep.equal([]);
      expect((await plaintexts()).texts.filter((t) => t.includes(GONE_TEXT))).to.deep.equal([]);
    });

    it('keeps the refs of a run still going, which may journal more of the record, until it has ended', async () => {
      await seed(true, false);
      await asOrg(() => redaction.redact(orgId, [GONE]));
      expect((await plaintexts()).texts.filter((t) => t.includes(GONE_TEXT))).to.deep.equal([]);
      expect((await asOrg(() => backend.index.find(orgId, [GONE]))).map((r) => r.runId)).to.deep.equal(['run-1']);

      // The run goes on: a tool result names no record, so only its kept ref finds it.
      await append('run-1', await toolCall('run-1', 'c9', `${GONE_TEXT} again`));
      await end('run-1');
      await asOrg(() => redaction.redact(orgId, [GONE]));
      expect((await plaintexts()).texts.filter((t) => t.includes(GONE_TEXT))).to.deep.equal([]);
      expect(await asOrg(() => backend.index.find(orgId, [GONE]))).to.deep.equal([]);
    });

    it('rolls back what an attempt stored when the event changed under it, and reads it again', async () => {
      await seed();
      const rewrite = backend.index.rewrite.bind(backend.index);
      let conflicts = 0;
      backend.index.rewrite = async (...args) => {
        // The claim-checked delta: its attempt has stored a new payload by now.
        if (conflicts === 0 && 'payloadRef' in args[4]) {
          conflicts += 1;
          return false;
        }
        return rewrite(...args);
      };
      await asOrg(() => redaction.redact(orgId, [GONE]));
      backend.index.rewrite = rewrite;
      expect(conflicts).to.equal(1);
      expect(await unnamedPayloads(), 'no payload of the rolled-back attempt is left').to.equal(0);
      const after = await plaintexts();
      expect(after.unopened).to.equal(0);
      expect(after.texts.filter((t) => t.includes(GONE_TEXT))).to.deep.equal([]);
    });

    it('keeps the refs and fails, to be retried, when the event keeps changing under it', async () => {
      await seed();
      const rewrite = backend.index.rewrite.bind(backend.index);
      backend.index.rewrite = () => Promise.resolve(false);
      let failed: unknown;
      try {
        await asOrg(() => redaction.redact(orgId, [GONE]));
      } catch (error) {
        failed = error;
      }
      backend.index.rewrite = rewrite;
      expect(failed).to.be.instanceOf(ConflictError);
      expect((await asOrg(() => backend.index.find(orgId, [GONE]))).length).to.be.greaterThan(0);
      expect(await unnamedPayloads()).to.equal(0);
      await asOrg(() => redaction.redact(orgId, [GONE]));
      expect((await plaintexts()).texts.filter((t) => t.includes(GONE_TEXT))).to.deep.equal([]);
    });

    it('pages the record ids the index names, and holds every new stream indexed from its first append', async () => {
      await seed();
      expect(await asOrg(() => redaction.indexOlderStreams(orgId, 10))).to.deep.equal({ recordIds: [], more: false });
      const first = await asOrg(() => redaction.recordIds(orgId, null, 1));
      expect(first.recordIds).to.deep.equal([GONE]);
      expect(first.next).to.equal(GONE);
      const all = await asOrg(() => redaction.recordIds(orgId, null, 1000));
      expect(all).to.deep.equal({ recordIds: [GONE, KEPT], next: null });
    });
  });
}
