/**
 * A deleted record's text leaves the histories runs were admitted with and the memories turns proposed
 * (`RunHistoryRecordRedaction`), on MongoDB (`run-history-redaction.mongo.itest.ts`) and PostgreSQL
 * (`run-history-redaction.pg.itest.ts`). Every check reads what the store keeps, through the readers a retry or a
 * resume uses (`RunInputSeal.openInput`, `RunHistoryContent.read`), so a text that is only hidden fails it.
 */
import { expect } from 'chai';
import { randomBytes } from 'node:crypto';
import { RunHistoryContent } from '../../../../src/modules/agent-harness/application/run-history-content';
import { RunHistoryRecordRedaction } from '../../../../src/modules/agent-harness/application/run-history-record-redaction';
import { RunInputSeal } from '../../../../src/modules/agent-harness/application/run-input-seal';
import { parseRunHistoryRef } from '../../../../src/modules/agent-harness/domain/run-history';
import type { HistoryTurnEntry } from '../../../../src/modules/agent-harness/domain/session-audience';
import type { JournalRecordIndex } from '../../../../src/modules/agent-harness/ports/journal-record-index';
import type { MemoryStore } from '../../../../src/modules/agent-harness/ports/memory-store';
import type {
  PayloadReferences,
  PayloadStore,
  TransactionalPayloadStore,
} from '../../../../src/modules/agent-harness/ports/payload-store';
import type { RunHistoryRedactionStore } from '../../../../src/modules/agent-harness/ports/run-history-redaction';
import type { ConversationRepository, NewMessage } from '../../../../src/libs/repositories/conversation';
import { redactMarkedCitationRows } from '../../../../src/modules/enterprise_search/utils/fork-conversation';
import { outsideUnit } from '../../../../src/libs/db/uow';
import { testCipher } from './data-protection';
import { memoryFixture } from './memory-store-contract';

export interface RunHistoryRedactionBackend<Tx> {
  store: RunHistoryRedactionStore<Tx>;
  payloads: PayloadStore & PayloadReferences<Tx> & TransactionalPayloadStore<Tx>;
  index: JournalRecordIndex<Tx>;
  memories: MemoryStore;
  conversations: ConversationRepository;
  transact<T>(work: (tx: Tx) => Promise<T>, orgId: string): Promise<T>;
  /** Runs `work` as `orgId`, as the redaction route binds it. */
  asOrg<T>(orgId: string, work: () => Promise<T>): Promise<T>;
  /** A run document with this input, as admission stores it (the fields this redaction reads). */
  seedRun(orgId: string, sessionId: string, runId: string, input: Record<string, unknown>): Promise<void>;
  storedInput(orgId: string, runId: string): Promise<Record<string, unknown>>;
  /** An admission receipt for the run, as admission stores it: its key, payload hash and the run with this input (none: left out). */
  seedReceipt(orgId: string, sessionId: string, runId: string, scopeKey: string, input: Record<string, unknown> | undefined): Promise<void>;
  /** The receipt a retried admit with this key reads: its payload hash and the run's input (null or absent: none). */
  receipt(orgId: string, scopeKey: string): Promise<{ payloadHash: string; input: Record<string, unknown> | null | undefined } | null>;
  reset?(): Promise<void>;
}

const GONE = 'rec-gone';
const KEPT = 'rec-kept';
const CITED_TEXT = 'Carol earns 185k';
const READ_TEXT = 'Dave earns 190k';
const KEPT_TEXT = 'Q3 grew 12%';
const hex = (): string => randomBytes(12).toString('hex');

const answer = (ref: string, text: string): HistoryTurnEntry => ({
  content: text,
  role: 'bot_response',
  referenceData: [{ name: `${text}.xlsx`, id: `tool-${ref}` }],
  tool_results: [{ tool_name: 'search', result: text }],
  _ref: ref,
  _ver: 'v1',
});

export function describeRunHistoryRedactionContract<Tx>(
  name: string,
  createBackend: () => RunHistoryRedactionBackend<Tx>,
): void {
  describe(`run history and memory redaction (${name})`, () => {
    let b: RunHistoryRedactionBackend<Tx>;
    const cipher = testCipher();
    const runInput = new RunInputSeal(cipher);
    beforeEach(async () => {
      b = createBackend();
      await b.reset?.();
    });

    const world = async () => {
      const org = hex();
      const user = hex();
      const rows = await b.asOrg(org, async () => {
        const [gone, kept] = await b.conversations.createCitations([
          { content: CITED_TEXT, chunkIndex: 1, citationType: 'vectordb|document', metadata: { orgId: org, recordId: GONE, mimeType: 'text/plain', recordName: 'g', origin: 'UPLOAD' } },
          { content: KEPT_TEXT, chunkIndex: 2, citationType: 'vectordb|document', metadata: { orgId: org, recordId: KEPT, mimeType: 'text/plain', recordName: 'k', origin: 'UPLOAD' } },
        ]);
        const session = (id: string) =>
          b.conversations.openSession(
            { orgId: org, userId: user, initiator: user, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat' },
            { messageType: 'user_query', content: `q ${id}`, createdAt: new Date(), updatedAt: new Date() } as NewMessage,
          );
        const bot = (content: string, over: Record<string, unknown>): NewMessage =>
          ({ messageType: 'bot_response', content, createdAt: new Date(), updatedAt: new Date(), ...over }) as NewMessage;
        const s1 = await session('s1');
        const [citing, reader, keeper] = await b.conversations.appendMessages(s1._id, org, [
          bot(`${CITED_TEXT} [1]`, { citations: [{ citationId: gone!._id }], sourcesRead: { recordIds: [GONE], complete: true } }),
          bot(READ_TEXT, { sourcesRead: { recordIds: [GONE], complete: true } }),
          bot(`${KEPT_TEXT} [2]`, { citations: [{ citationId: kept!._id }], sourcesRead: { recordIds: [KEPT], complete: true } }),
        ]);
        const s2 = await session('s2');
        const [other] = await b.conversations.appendMessages(s2._id, org, [
          bot(KEPT_TEXT, { sourcesRead: { recordIds: [KEPT], complete: true } }),
        ]);
        return { s1: s1._id, s2: s2._id, citing: citing!._id, reader: reader!._id, keeper: keeper!._id, other: other!._id };
      });
      const history = (): HistoryTurnEntry[] => [
        { content: 'what does Carol earn?', role: 'user_query', _ref: 'question' },
        answer(rows.citing, `${CITED_TEXT} [1]`),
        answer(rows.reader, READ_TEXT),
        answer(rows.keeper, `${KEPT_TEXT} [2]`),
      ];
      const content = new RunHistoryContent(cipher, b.payloads, b.payloads);
      const owner = (runId: string, sessionId = rows.s1) => ({ orgId: org, sessionId, runId });
      // A history kept in the document in plaintext (stored before sealing), one sealed in it, one by reference.
      await b.seedRun(org, rows.s1, 'run-inline', { query: 'q', previousConversations: history() });
      await b.seedRun(org, rows.s1, 'run-sealed', {
        query: 'q',
        ...(await runInput.sealInput(org, { runId: 'run-sealed' }, { previousConversations: history() } as never)),
      });
      const ref = await b.transact((tx) => content.store(owner('run-ref'), history(), tx), org);
      await b.seedRun(org, rows.s1, 'run-ref', { query: 'q', historyRef: ref });
      // Another conversation's run: its history names no row of the record.
      await b.seedRun(org, rows.s2, 'run-other', { query: 'q', previousConversations: [answer(rows.other, KEPT_TEXT)] });
      // A run of another conversation read the record (the journal's record index names it).
      await b.index.record(org, [{ recordId: GONE, sessionId: 'elsewhere', streamId: 'elsewhere', runId: 'run-read', seq: 1 }]);
      const memory = (memoryId: string, over: Record<string, unknown>) =>
        b.asOrg(org, () => b.memories.propose(memoryFixture({ orgId: org, memoryId, sessionId: rows.s2, runId: 'run-x', ...over })));
      await memory('m-label', { label: { complete: true, sources: [{ kind: 'indexed', recordId: GONE }] }, content: `${CITED_TEXT} memo` });
      await memory('m-run', { runId: 'run-read', label: { complete: true, sources: [] }, content: `${READ_TEXT} memo` });
      await memory('m-unknown', { sessionId: rows.s1, label: { complete: false, sources: [] }, content: 'unknown memo' });
      await memory('m-kept', { label: { complete: true, sources: [{ kind: 'indexed', recordId: KEPT }] }, content: 'kept memo' });
      const redaction = new RunHistoryRecordRedaction<Tx>({
        store: b.store,
        history: content,
        input: runInput,
        index: b.index,
        memories: b.memories,
        transaction: (work) => b.transact(work, org),
      });
      return { org, rows, ref: ref!, content, owner, redaction };
    };

    /** The history the run would replay, read as a retry or a resume reads it. */
    const replayed = async (w: Awaited<ReturnType<typeof world>>, runId: string): Promise<string> => {
      const stored = await b.storedInput(w.org, runId);
      const ref = parseRunHistoryRef(stored['historyRef']);
      if (ref !== null) return JSON.stringify(await w.content.read(w.owner(runId), ref));
      const opened = await runInput.openInput(w.org, { runId }, stored as never);
      return JSON.stringify((opened as { previousConversations?: unknown }).previousConversations);
    };

    it("clears the record's rows from every history of its conversation, inline, sealed or by reference, and nothing else", async () => {
      const w = await world();

      const result = await b.asOrg(w.org, () => w.redaction.redact(w.org, [GONE]));

      expect(result.runs).to.equal(3);
      // The runs given the record's text, and the run that read it: their pending approvals are expired after.
      expect([...result.runIds].sort()).to.deep.equal(['run-inline', 'run-read', 'run-ref', 'run-sealed']);
      for (const runId of ['run-inline', 'run-sealed', 'run-ref']) {
        const text = await replayed(w, runId);
        expect(text, runId).to.not.include(CITED_TEXT);
        expect(text, runId).to.not.include(READ_TEXT);
        expect(text, runId).to.include(KEPT_TEXT);
        expect(text, runId).to.include('what does Carol earn?');
      }
      // The sealed run keeps no plaintext, and the parts the old reference named are gone.
      expect(JSON.stringify(await b.storedInput(w.org, 'run-sealed'))).to.not.include(KEPT_TEXT);
      let missing: unknown;
      try {
        await w.content.read(w.owner('run-ref'), w.ref);
      } catch (error) {
        missing = error;
      }
      expect(missing, 'the old history parts are deleted').to.be.instanceOf(Error);
      expect(await replayed(w, 'run-other')).to.include(KEPT_TEXT);
    });

    it("clears an answer from before `sourcesRead` that kept only references, after the conversation pass emptied them", async () => {
      const w = await world();
      const LEGACY_TEXT = 'Erin earns 175k';
      const [legacy] = await b.asOrg(w.org, () =>
        b.conversations.appendMessages(w.rows.s1, w.org, [
          {
            messageType: 'bot_response',
            content: LEGACY_TEXT,
            referenceData: [{ name: 'salaries.xlsx', id: GONE }],
            createdAt: new Date(),
            updatedAt: new Date(),
          } as NewMessage,
        ]),
      );
      const legacyTurn: HistoryTurnEntry = { ...answer(legacy!._id, LEGACY_TEXT), referenceData: [{ name: 'salaries.xlsx', id: GONE }] };
      await b.seedRun(w.org, w.rows.s1, 'run-legacy', { query: 'q', previousConversations: [legacyTurn] });
      // As the record delete runs them: the conversation pass first, which empties the row's references.
      await b.asOrg(w.org, () => b.conversations.redactRecordText(w.org, [GONE]));

      await b.asOrg(w.org, () => w.redaction.redact(w.org, [GONE]));

      const text = await replayed(w, 'run-legacy');
      expect(text).to.not.include(LEGACY_TEXT);
      expect(text).to.not.include('salaries.xlsx');
    });

    it('deletes the memories whose label names the record, that a run which read it proposed, or that came from its conversation with no complete label; none is recalled again', async () => {
      const w = await world();

      const result = await b.asOrg(w.org, () => w.redaction.redact(w.org, [GONE]));

      expect(result.memories).to.equal(3);
      const left = await b.asOrg(w.org, () => b.memories.list(w.org, { limit: 50 }));
      expect(left.map((m) => m.memoryId)).to.deep.equal(['m-kept']);
    });

    it("a run admitted while a record delete ran, after the delete found the conversation's runs, keeps no deleted text once its admission check ran", async () => {
      const w = await world();
      const since = Date.now();
      // The delete: the request, the rows, the conversation's runs, then the marking. The run is admitted in between,
      // with the history it read from the rows before they were cleared.
      await b.asOrg(w.org, () =>
        b.conversations.redactRecordText(w.org, [GONE], {
          // Outside the redaction's own unit, as the redact route runs these steps (`redactRecordsEverywhere`).
          beforeMarking: () =>
            outsideUnit(async () => {
              await w.redaction.redact(w.org, [GONE]);
              await b.seedRun(w.org, w.rows.s1, 'run-late', {
                query: 'q',
                previousConversations: [answer(w.rows.citing, `${CITED_TEXT} [1]`), answer(w.rows.reader, READ_TEXT)],
              });
            }),
        }),
      );
      await b.asOrg(w.org, () => b.conversations.finishRedaction(w.org, [GONE]));
      expect(await replayed(w, 'run-late'), 'the delete itself missed it').to.include(CITED_TEXT);

      // The admitted run's check (`admittedHistoryCheck`): a redaction finished since its admission started, so the
      // records its conversation names that a redaction was requested for go again, run histories included.
      expect(await b.asOrg(w.org, () => b.conversations.redactionsSince(w.org, since))).to.equal(true);
      await b.asOrg(w.org, () =>
        redactMarkedCitationRows(w.rows.s1, w.org, b.conversations, async (org, ids, request) => {
          await w.redaction.redact(org, ids);
          await b.conversations.redactRecordText(org, ids, { request, stillRequested: true });
        }),
      );
      const text = await replayed(w, 'run-late');
      expect(text).to.not.include(CITED_TEXT);
      expect(text).to.not.include(READ_TEXT);
    });

    it("rewrites an admission receipt's copy of the history with its run, so a retried admit replays no deleted text", async () => {
      const w = await world();
      for (const runId of ['run-inline', 'run-sealed', 'run-other'])
        await b.seedReceipt(w.org, runId === 'run-other' ? w.rows.s2 : w.rows.s1, runId, `key-${runId}`, await b.storedInput(w.org, runId));
      const before = await b.receipt(w.org, 'key-run-other');

      await b.asOrg(w.org, () => w.redaction.redact(w.org, [GONE]));

      for (const runId of ['run-inline', 'run-sealed']) {
        const receipt = await b.receipt(w.org, `key-${runId}`);
        // The receipt still resolves the retry to its admission: same key, same payload hash.
        expect(receipt?.payloadHash, runId).to.equal(`hash-${runId}`);
        const opened = await runInput.openInput(w.org, { runId }, receipt!.input as never);
        const text = JSON.stringify((opened as { previousConversations?: unknown }).previousConversations);
        expect(text, runId).to.not.include(CITED_TEXT);
        expect(text, runId).to.not.include(READ_TEXT);
        expect(text, runId).to.include(KEPT_TEXT);
        expect(receipt!.input).to.deep.equal(await b.storedInput(w.org, runId));
      }
      expect(await b.receipt(w.org, 'key-run-other'), "another conversation's receipt").to.deep.equal(before);
    });

    it("gives no history to a receipt that left the run's input out (a collaborator's queued turn)", async () => {
      const w = await world();
      await b.seedReceipt(w.org, w.rows.s1, 'run-inline', 'key-queued-turn', undefined);

      await b.asOrg(w.org, () => w.redaction.redact(w.org, [GONE]));

      const receipt = await b.receipt(w.org, 'key-queued-turn');
      expect(receipt?.payloadHash).to.equal('hash-run-inline');
      expect(receipt!.input ?? null).to.equal(null);
    });

    it('a second run changes nothing', async () => {
      const w = await world();
      await b.asOrg(w.org, () => w.redaction.redact(w.org, [GONE]));
      const before = await Promise.all(['run-inline', 'run-sealed', 'run-ref'].map((r) => b.storedInput(w.org, r)));

      const again = await b.asOrg(w.org, () => w.redaction.redact(w.org, [GONE]));
      expect({ runs: again.runs, memories: again.memories }).to.deep.equal({ runs: 0, memories: 0 });
      const after = await Promise.all(['run-inline', 'run-sealed', 'run-ref'].map((r) => b.storedInput(w.org, r)));
      expect(after).to.deep.equal(before);
    });
  });
}
