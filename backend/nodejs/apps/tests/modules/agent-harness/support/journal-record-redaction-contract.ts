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
import { sealRunContent } from '../../../../src/modules/agent-harness/application/run-content-service';
import { contentSealContext, parseContentRef } from '../../../../src/modules/agent-harness/domain/run-content';
import { REDACTED_RESULT_TEXT } from '../../../../src/modules/agent-harness/domain/journal-record-redaction';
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

    beforeEach(async () => {
      backend = createBackend();
      await backend.reset?.();
      cipher = testCipher();
      orgId = randomBytes(12).toString('hex');
      redaction = new JournalRecordRedaction<Tx>({
        index: backend.index,
        journal: backend.journal,
        cipher,
        payloads: backend.payloads,
        transaction: (work) => backend.transact(work, orgId),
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
        ...['run-1', 'run-2'].map((runId) => ({ purpose: 'content' as const, context: contentSealContext('session-1', runId) })),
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

    it('reads back as unavailable, sealed and hashed as before, with the answer text kept', async () => {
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
      expect(answer.answer).to.equal('The answer [1] [2]');
      expect(answer.citations[0]).to.include({ content: '', chunkIndex: 1 });
      expect(answer.citations[0].metadata).to.include({ recordId: GONE, recordName: '', recordDeleted: true });
      expect(answer.citations[0].metadata).to.not.have.property('blockText');
      expect(answer.citations[1].content).to.equal(KEPT_TEXT);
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
