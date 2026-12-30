import { expect } from 'chai';
import sinon from 'sinon';
import { setConversationRepository } from '../../../src/libs/repositories/conversation';
import { rowWithoutRecords } from '../../../src/libs/repositories/conversation/record-redaction';
import { registerUpstreams } from '../../../src/libs/http/upstream-call';
import { registerAppUpstreams } from '../../../src/modules/tokens_manager/config/config';
import { accessCheckBreakers } from '../../../src/modules/enterprise_search/utils/access-check-breaker';
import { senderHistoryCheck } from '../../../src/modules/enterprise_search/utils/own-answers';
import { FakeAIBackend } from '../enterprise_search/controller/chat-test-harness';
import { ExecutionService } from '../../../src/modules/agent-harness/application/execution-service';
import { JournalService } from '../../../src/modules/agent-harness/application/journal-service';
import { configureVisibility, readerView, resetVisibility } from '../../../src/modules/enterprise_search/services/conversation/privacy/visibility';
import { viewerOf } from '../../../src/modules/enterprise_search/utils/viewer-redaction';
import { contractClock, createContractHarness, DURABLE_CAPABILITIES } from './support/execution-store-contract';
import { inMemoryBackend } from './support/in-memory-backend';
import { testCipher } from './support/data-protection';
import { HARNESS_ENABLED } from './support/rollout';
import { workerEvent } from './support/journal-fixtures';
import { answersWithoutLabels } from '../enterprise_search/helpers/unlabelled-store';

/**
 * The answers of a chat others read, stored as a run's real ending stores them, once its asker can't open a source of an
 * earlier answer any more: the next runs are given their history without that answer. Another reader is shown them by
 * what they were given.
 */

const [A, B] = ['rec-A', 'rec-B'];
const READER = 'c00000000000000000000002';
const appConfig = { aiBackend: 'http://ai.test', iamBackend: 'http://iam.test', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' } as never;
type Turn = { q: string; reads?: string[]; cites?: string[]; code?: boolean; old?: boolean; };

describe('answers asked for after a source of an earlier one was closed', () => {
  afterEach(() => { setConversationRepository(); registerUpstreams({}); resetVisibility(); sinon.restore(); });
  type Seen = Record<'asker' | 'reader', string[]>;
  const run = async (before: Turn[], change: 'delete' | 'delete, not finished' | 'asker loses' | 'both lose' | 'reader loses', after: Turn[]) => {
    const clock = contractClock();
    const mem = inMemoryBackend(clock);
    const h = createContractHarness(mem, clock);
    h.setRollout({ ...HARNESS_ENABLED, harnessMajor: 2 });
    const { orgId } = h.tenant;
    const transcripts: any[] = [];
    const store = new Proxy(mem.executionStore, { get: (t: any, p) => {
      if (p === 'commit') return (...a: any[]) => { if (a[2] !== undefined) transcripts.push(a[2]); return t.commit(...a); };
      const v = Reflect.get(t, p, t); return typeof v === 'function' ? v.bind(t) : v;
    } }) as any;
    const service = new ExecutionService({ store, journal: mem.journal, journals: new JournalService(mem.payloads, testCipher()), capabilities: DURABLE_CAPABILITIES });
    let rows: any[] = [];
    let actor = '';
    const open: Record<string, string[]> = { reader: [A, B], asker: [A, B] };
    let trashed: string[] = []; let removed: string[] = [];
    configureVisibility({ appConfig: () => appConfig } as any); accessCheckBreakers.reset(); registerAppUpstreams(appConfig);
    const backend = new FakeAIBackend(); backend.install();
    backend.replyWith(/\/api\/v1\/chat\/records\/access$/, ({ body, headers }: any) => {
      const auth = String(headers?.authorization ?? headers?.Authorization ?? '');
      const claims = JSON.parse(Buffer.from(auth.split('.')[1] ?? '', 'base64url').toString() || '{}');
      const mine = open[claims.userId === READER ? 'reader' : 'asker'] ?? [];
      return { status: 200, body: { accessible: body.recordIds.filter((i: string) => mine.includes(i) && !trashed.includes(i)), deleted: body.recordIds.filter((i: string) => trashed.includes(i)), published: [], accessibleUrls: [], unmatchedUrls: [] } };
    });
    setConversationRepository({
      findHarnessSession: async () => ({ session: { userId: actor }, sessionType: 'chat', nextSeq: 99 }),
      listMessages: async (_id: string, q: any) => { const f = rows.filter((r) => r.seq <= (q.maxSeq ?? Infinity)); return (q.order === 'desc' ? [...f].reverse() : f).slice(0, q.limit ?? 999).map((dto) => ({ dto: structuredClone(dto) })); },
      listMessageLabels: async () => new Map(),
      // A store that keeps what a run read apart from its answer is asked for it.
      sourcesReadOf: async () => new Map(),
      listLabelledAnswers: answersWithoutLabels,
      listRedactedRecordIds: async (_o: string, ids: string[]) => ids.filter((i) => removed.includes(i)),
    } as never);
    h.setSenderHistory(async (q: any) => { actor = q.actorId; return senderHistoryCheck(() => appConfig)(q); });
    let sessionId: string | undefined; let pinned = false; const reached = new Set<string>(); let coded = false;
    const seen = async (): Promise<Seen> => {
      const out: Seen = { asker: [], reader: [] };
      for (const [who, id] of [['asker', actor], ['reader', READER]] as const) {
        const view: any[] = (await readerView(viewerOf(id, orgId) as any, { _id: sessionId, orgId, userId: actor } as any, structuredClone(rows), { ownerId: actor })).rows;
        out[who] = view.filter((m) => m.messageType === 'bot_response').map((m) => m.answerHidden?.reason ?? (m.content === '' ? 'emptied' : 'open'));
      }
      return out;
    };
    let n = 0;
    const turn = async (t: Turn) => {
      n += 1; clock.set(1_000 + n * 100);
      const adm: any = await h.admit(sessionId === undefined ? {} : { sessionId }, `run-${n}`);
      sessionId = adm.run.sessionId; actor ||= adm.run.actorId;
      const r: any = (await service.claim({ orgId, runId: `run-${n}`, workerId: 'w', attemptId: `at-${n}`, leaseDurationMs: 60_000 })).run;
      const isPinned = r.historyWithheld === true; pinned ||= isPinned; coded ||= t.code === true;
      for (const i of t.reads ?? []) reached.add(i);
      const note = (type: string, data: Record<string, unknown>) => workerEvent(type, data, { critical: false });
      const own = (t.reads ?? []).map((recordId) => ({ kind: 'indexed', recordId }));
      const events = [
        ...(own.length ? [note('x.pipeshub.citations.recorded', { callId: 'c1', records: Object.fromEntries((t.reads ?? []).map((i) => [`v-${i}`, { id: i }])) })] : []),
        // The worker's own rule: listed only where a label can't say, and never once a run of the session was pinned (every_source).
        ...(coded && !pinned ? [note('x.pipeshub.citations.recorded', { skillLabels: [{ skill: 'harness/answer_sources', label: { complete: true, sources: [...reached].map((recordId) => ({ kind: 'indexed', recordId })), unnamedReads: false } }] })] : []),
        note('x.pipeshub.answer.finalized', { outcome: 'answered', answer: `a:${t.q}`, partTexts: [`a:${t.q}`], citations: [], confidence: null, label: { complete: t.code !== true, sources: own, integrity: 'first_party' } }),
      ];
      await service.commit({ commandId: `c-${n}`, orgId, runId: r.runId, workerId: 'w', attemptId: `at-${n}`, fence: r.fence, events, legacyEvents: [], outbox: [], transition: { status: 'completed', outcome: 'answer' } } as any);
      const { completion, label } = transcripts.at(-1);
      rows.push(
        { _id: String(n * 2 - 1).padStart(24, '0'), orgId, sessionId, seq: n * 2 - 1, messageType: 'user_query', content: t.q, citations: [], createdAt: new Date(n * 1000) },
        { _id: String(n * 2).padStart(24, '0'), orgId, sessionId, seq: n * 2, runId: r.runId, messageType: 'bot_response', content: completion.answer, requestedBy: actor, createdAt: new Date(n * 1000 + 1),
          citations: (t.cites ?? []).map((i) => ({ citationId: `c-${i}`, citationData: { _id: `c-${i}`, chunkIndex: 1, metadata: { recordId: i } } })),
          parts: t.code ? [{ type: 'tool_call', toolCallId: 't', toolName: 'run_code', status: 'completed' }] : [],
          ...(t.old ? {} : { sourcesRead: completion.sourcesRead, sourcesGiven: r.sourcesGiven, label: isPinned ? { complete: false, sources: [] } : label }) });
    };
    for (const t of before) await turn(t);
    if (change === 'delete' || change === 'delete, not finished') {
      trashed = [A]; if (change === 'delete') removed = [A];
      rows = rows.map((r) => { const reads = r.sourcesRead?.recordIds?.includes(A) === true; const cites = r.citations.some((c: any) => c.citationId === `c-${A}`);
        if (r.messageType !== 'bot_response' || (!reads && !cites)) return r;
        r.citations.forEach((c: any) => { if (c.citationId === `c-${A}`) c.citationData.metadata.recordDeleted = true; });
        return { ...r, ...rowWithoutRecords(r, { records: new Set([A]), citations: new Set([`c-${A}`]), names: new Set() } as never, reads) }; });
    } else if (change === 'reader loses') { open.reader = [B]; } else { open.asker = [B]; if (change === 'both lose') open.reader = [B]; }
    for (const t of after) await turn(t);
    return seen();
  };
  const PLAIN: Turn[] = [{ q: 'first' }, { q: 'A', reads: [A], cites: [A] }, { q: 'A once more' }];
  const AFTER: Turn[] = [{ q: 'what is 7 times 6?' }, { q: 'B', reads: [B], cites: [B] }, { q: 'thanks' }];
  const OPEN = ['open', 'open', 'open'];
  const CLOSED = ['no_access', 'no_access', 'no_access'];

  for (const [before, turns] of [['', PLAIN], [' and a turn that ran code', [{ q: 'code', code: true }, ...PLAIN]]] as Array<[string, Turn[]]>) {
    for (const change of ['delete', 'asker loses', 'both lose'] as const)
      it(`show to asker and reader: ${change}${before}`, async () => {
        const { asker, reader } = await run(turns, change, AFTER);
        expect(asker.slice(-3), 'asker').to.deep.equal(OPEN);
        expect(reader.slice(-3), 'reader').to.deep.equal(OPEN);
        // The answer that used the source, and the one that repeats it, stay as they were.
        for (const place of [-5, -4]) {
          expect(asker.at(place), 'asker').to.not.equal('open');
          if (change !== 'asker loses') expect(reader.at(place), 'reader').to.not.equal('open');
        }
      });
    it(`are given that answer while the asker can still open it, and hide from a reader who can't${before}`, async () => {
      const { asker, reader } = await run(turns, 'reader loses', AFTER);
      expect(asker.slice(-3)).to.deep.equal(OPEN);
      expect(reader.slice(-3)).to.deep.equal(CLOSED);
    });
  }

  // The deleted file's answer is the last one. While the file is still being taken out everywhere, its emptied answer is
  // hidden from the reader and no loss to its asker: the first turn after it is an ordinary one, and a later one is the
  // first whose history is given without that file.
  for (const change of ['delete', 'delete, not finished'] as const)
    for (const [before, code] of [['', []], [' and a turn that ran code', [{ q: 'code', code: true }]]] as Array<[string, Turn[]]>)
      it(`show after the answer of a deleted file: ${change}${before}`, async () => {
        const { asker, reader } = await run([...code, { q: 'first' }, { q: 'A', reads: [A], cites: [A] }], change, AFTER);
        expect(asker.slice(-3), 'asker').to.deep.equal(OPEN);
        expect(reader.slice(-3), 'reader').to.deep.equal(OPEN);
        for (const seen of [asker, reader]) expect(seen.at(-4), 'the answer of the deleted file').to.not.equal('open');
      });

  for (const change of ['both lose', 'reader loses'] as const)
    it(`stay hidden after answers stored without a list: ${change}`, async () => {
      const { reader } = await run(PLAIN.map((turn) => ({ ...turn, old: true })), change, AFTER);
      expect(reader.slice(-3)).to.deep.equal(CLOSED);
    });
});
