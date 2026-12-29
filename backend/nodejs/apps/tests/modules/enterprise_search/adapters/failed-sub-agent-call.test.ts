import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { registerUpstreams } from '../../../../src/libs/http/upstream-call';
import { setConversationRepository } from '../../../../src/libs/repositories/conversation';
import { ExecutionService } from '../../../../src/modules/agent-harness/application/execution-service';
import { JournalService } from '../../../../src/modules/agent-harness/application/journal-service';
import type { JournalEvent, JournalEventInput } from '../../../../src/modules/agent-harness/domain/journal';
import type { ExecutionStore } from '../../../../src/modules/agent-harness/ports/execution-store';
import type { RunTranscript } from '../../../../src/modules/agent-harness/ports/conversation-writer';
import { answersShownTo, countedAnswers } from '../../../../src/modules/enterprise_search/adapters/shown-answers';
import { configureVisibility, readerView, resetVisibility } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility';
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker';
import { compareRowsFor } from '../../../../src/modules/enterprise_search/utils/fork-conversation';
import { senderHistoryCheck } from '../../../../src/modules/enterprise_search/utils/own-answers';
import { configureHeldSources, historyForModel, viewerOf } from '../../../../src/modules/enterprise_search/utils/viewer-redaction';
import { redactRunConversationFor } from '../../../../src/modules/enterprise_search/utils/utils';
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config';
import { testCipher } from '../../agent-harness/support/data-protection';
import { contractClock, createContractHarness, DURABLE_CAPABILITIES } from '../../agent-harness/support/execution-store-contract';
import { inMemoryBackend } from '../../agent-harness/support/in-memory-backend';
import { workerEvent } from '../../agent-harness/support/journal-fixtures';
import { HARNESS_ENABLED } from '../../agent-harness/support/rollout';
import { FakeAIBackend } from '../controller/chat-test-harness';
import { answersWithoutLabels } from '../helpers/unlabelled-store';

/** An answer whose run, or whose sub-agent, made a call that failed or never ended and left no record of it, as the run's own service writes the answer. */

const CHAT = 'bbbbbbbbbbbbbbbbbbbbbbbb';
const DANA = 'd00000000000000000000001';
const CAROL = 'c00000000000000000000002';
const SAID = 'The value is 4711.';
const appConfig = { aiBackend: 'http://ai.test', iamBackend: 'http://iam.test', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' } as never;
type Row = Record<string, unknown>;

const note = (type: string, data: Row) => workerEvent(type, data, { critical: false });
const searched = note('x.pipeshub.citations.recorded', { callId: 'c-search', records: { v1: { id: 'rec-1' } } });
const call = (toolId: string, status?: string): JournalEventInput[] => [
  workerEvent('tool.intent', { invocationId: 'i1', toolId, argsDigest: `sha256:${'b'.repeat(64)}`, effect: 'read', sink: { egress: 'none', argsLeaveBoundary: false } }),
  ...(status === undefined ? [] : [workerEvent('tool.outcome', { invocationId: 'i1', status, labels: { integrity: 'internal' } })]),
];
const spawned = (childRunId: string) => workerEvent('child.spawned', { childRunId });
const answered = workerEvent('x.pipeshub.answer.finalized', { outcome: 'answered', answer: SAID, partTexts: [SAID], citations: [], confidence: null, label: { complete: true, sources: [], integrity: 'first_party' } });
const SQL = 'pipeshub@sql/execute_sql_query';
const SEARCH = 'pipeshub@knowledgegraph/search';
const EXPORT = 'pipeshub@knowledgegraph/export_records';
type RanOn = 'loop' | 'engine' | 'unreadable';
/** What the server pinned a run to. */
const pin = (on: RanOn): JournalEventInput => workerEvent('run.spec_pinned', on === 'unreadable' ? {} : { spec: { executor: { kind: on } } });
/** The run's own calls and end, and what each run ran on; a sub-agent left out was never pinned, the run then has the pin of its claim (the loop's). */
interface Ending { own?: JournalEventInput[]; stopped?: boolean; ran?: Record<string, RanOn | undefined> }

describe('an answer whose sub-agent made a call that failed without a record', () => {
  /** The answer as the service stores it, with the sub-agents' own journals beside the run's. */
  const stored = async (children: Record<string, JournalEventInput[]>, childStatus = 'ok', { own = [], stopped = false, ran = {} }: Ending = {}): Promise<{ orgId: string; row: Row }> => {
    const clock = contractClock();
    const backend = inMemoryBackend(clock);
    const h = createContractHarness(backend, clock);
    h.setRollout({ ...HARNESS_ENABLED, harnessMajor: 2 });
    const transcripts: RunTranscript[] = [];
    const store = new Proxy(backend.executionStore, {
      get: (target, property) => {
        if (property === 'commit')
          return (...args: Parameters<ExecutionStore['commit']>) => {
            if (args[2] !== undefined) transcripts.push(args[2]);
            return target.commit(...args);
          };
        const value: unknown = Reflect.get(target, property, target);
        return typeof value === 'function' ? (value.bind(target) as unknown) : value;
      },
    }) as ExecutionStore;
    // The run itself is pinned by its claim: read as the case has it.
    const journal = new Proxy(backend.journal, {
      get: (target, property) => {
        const value: unknown = Reflect.get(target, property, target);
        if (typeof value !== 'function') return value;
        if (property !== 'readStream' && property !== 'readRun') return value.bind(target) as unknown;
        return async (...args: unknown[]) =>
          ((await value.apply(target, args)) as JournalEvent[]).flatMap((event) =>
            event.type !== 'run.spec_pinned' || event.runId !== 'run-1' || !('run-1' in ran) ? [event] : ran['run-1'] === undefined ? [] : [{ ...event, data: pin(ran['run-1']).data }]);
      },
    });
    const service = new ExecutionService({ store, journal, journals: new JournalService(backend.payloads, testCipher()), capabilities: DURABLE_CAPABILITIES });
    const { run: admitted } = await h.admit({}, 'run-1');
    const worker = { workerId: 'worker-a', attemptId: 'attempt-1' };
    const { run } = await service.claim({ orgId: admitted.orgId, runId: 'run-1', ...worker, leaseDurationMs: 60_000 });
    for (const [id, events] of Object.entries({ [run.sessionId]: [spawned('child-1'), workerEvent('child.completed', { childRunId: 'child-1', status: childStatus })], ...children }))
      await backend.journal.append({ orgId: run.orgId, sessionId: run.sessionId, streamId: id, runId: id === run.sessionId ? 'run-1' : id, writer: 'worker', events });
    for (const [id, on] of Object.entries(ran))
      if (id !== 'run-1' && on !== undefined) await backend.journal.append({ orgId: run.orgId, sessionId: run.sessionId, streamId: id, runId: id, writer: 'node', events: [pin(on)] });
    await service.commit({
      commandId: 'commit-1', orgId: run.orgId, runId: 'run-1', ...worker, fence: run.fence,
      events: [searched, ...own, answered], legacyEvents: [], outbox: [], transition: stopped ? { status: 'cancelled' } : { status: 'completed', outcome: 'answer' },
    });
    const transcript = transcripts.at(-1);
    if (transcript?.kind !== 'answer') throw new Error('expected an answer');
    const { completion, label } = transcript;
    return {
      orgId: run.orgId,
      row: {
        _id: '2'.padStart(24, '0'), sessionId: CHAT, orgId: run.orgId, seq: 2, messageType: 'bot_response', content: SAID, runId: 'run-1', citations: [],
        authorUserId: DANA, requestedBy: DANA, senderId: DANA, createdAt: new Date(2000), label, sourcesRead: completion.sourcesRead, sourcesGiven: { recordIds: [], complete: true },
        parts: completion.parts,
      },
    };
  };

  let rows: Row[];
  let orgId: string;
  beforeEach(() => {
    accessCheckBreakers.reset();
    resetVisibility();
    configureVisibility({ appConfig: () => appConfig });
    configureHeldSources(undefined, async () => false);
    registerAppUpstreams(appConfig);
    const backend = new FakeAIBackend();
    backend.install();
    backend.replyWith(/\/api\/v1\/chat\/records\/access$/, () => ({ status: 200, body: { accessible: ['rec-1'], deleted: [], published: [], accessibleUrls: [], unmatchedUrls: [] } }));
    setConversationRepository({
      findHarnessSession: async () => ({ session: { userId: DANA, initiator: DANA, isShared: true, sharedWith: [{ userId: CAROL }] }, sessionType: 'chat', nextSeq: 99 }),
      listMessages: async (_id: string, q: { maxSeq?: number; order?: string }) => {
        const kept = rows.filter((r) => (r['seq'] as number) <= (q.maxSeq ?? Infinity)).map((dto) => ({ dto: structuredClone(dto) }));
        return q.order === 'desc' ? kept.reverse() : kept;
      },
      listMessageLabels: async (_orgId: string, ids: string[]) => new Map(rows.filter((r) => ids.includes(r['_id'] as string)).map((r) => [r['_id'], structuredClone(r)])),
      listLabelledAnswers: answersWithoutLabels,
      listRedactedRecordIds: async () => [],
      sourcesReadOf: async () => new Map(),
      listStepsOfRuns: async () => rows.filter((r) => r['messageType'] === 'bot_response').map(({ runId, parts, sourcesRead }) => ({ runId, removed: false, parts, sourcesRead })),
    } as never);
  });
  afterEach(() => {
    setConversationRepository();
    registerUpstreams({});
    resetVisibility();
    configureHeldSources(undefined);
    sinon.restore();
  });

  /** The places another person of the chat gets the answer's text at. */
  const given = async (): Promise<string[]> => {
    const session = { _id: CHAT, orgId, userId: DANA, sharedWith: [{ userId: CAROL }] } as never;
    const carol = viewerOf(CAROL, orgId);
    const copies = () => structuredClone(rows);
    const reply = { ...rows[0], _id: '3'.padStart(24, '0'), seq: 3, content: 'Is this right?', authorUserId: CAROL, requestedBy: CAROL, senderId: CAROL, createdAt: new Date(3000), replyTo: { messageId: rows[1]!['_id'], kind: 'answer', excerpt: SAID, authorUserId: DANA } };
    const has = (value: unknown) => JSON.stringify(value ?? null).includes(SAID);
    const at: Record<string, boolean> = {
      page: has((await readerView(carol as never, session, copies() as never, { ownerId: DANA })).rows),
      copy: (await answersShownTo(() => appConfig)({ orgId, sessionId: CHAT, actorId: CAROL })).shown.has(rows[1]!['_id'] as string),
      branch: has(await compareRowsFor(session, copies().map((dto) => ({ dto })) as never, DANA, { userId: CAROL, orgId })),
      history: has(await historyForModel(appConfig, carol, copies() as never, undefined, { agentKey: undefined, ownerId: DANA })),
      runs: (await senderHistoryCheck(() => appConfig)({ orgId, actorId: CAROL, sessionId: CHAT }))?.shownRuns?.includes('run-1') === true,
      // The frame a stream they watch ends with, and an answer quoted from off the page.
      frame: has(await redactRunConversationFor(appConfig, carol, { ...(session as object), initiator: DANA, messages: copies() }, { citationsDecided: true, checkFailed: false })),
      quote: has((await readerView(carol as never, session, [reply] as never, { ownerId: DANA })).rows),
      counted: [...(await countedAnswers({ orgId, sessionId: CHAT, runIds: ['run-1'] }))].length > 0,
    };
    return Object.keys(at).filter((place) => at[place]);
  };
  const ALL = ['page', 'copy', 'branch', 'history', 'runs', 'frame', 'quote', 'counted'];

  const open = (toolId: string) => call(toolId, 'cancelled');
  const child = (toolId: string) => ({ 'child-1': [searched, ...open(toolId), answered] });
  const cases: Array<[string, Record<string, JournalEventInput[]>, boolean, string?, Ending?]> = [
    ['whose calls all answered', { 'child-1': [searched, answered] }, true],
    ['whose call failed', { 'child-1': [searched, ...call(SQL, 'error'), answered] }, false],
    ['whose call ran out of time', { 'child-1': [searched, ...call(SQL, 'timeout'), answered] }, false],
    ['whose own sub-agent’s call failed', { 'child-1': [searched, spawned('child-2'), answered], 'child-2': [searched, ...call(SQL, 'error'), answered] }, false],
    ['whose call failed and which ended in an error', { 'child-1': [searched, ...call(SQL, 'error')] }, false, 'error'],
    ['whose call failed before its run was cut off in the next one', { 'child-1': [searched, ...call(SQL, 'error'), workerEvent('tool.intent', { invocationId: 'i2', toolId: SQL })] }, false, 'error'],
    ['whose connector call failed', { 'child-1': [searched, ...call('tracker@1/search', 'error'), answered] }, false],
    ['whose failed call is accounted for by other means', { 'child-1': [searched, ...call('pipeshub@calculator/evaluate_expression', 'error'), answered] }, true],
    ['stopped on the loop with a call open', child(SEARCH), true, 'cancelled', { ran: { 'child-1': 'loop' } }],
    ['which ended on an engine with a call open', child(EXPORT), false, 'ok', { ran: { 'child-1': 'engine' } }],
    ['stopped on an engine with a call open', child(EXPORT), false, 'cancelled', { ran: { 'child-1': 'engine' } }],
    ['which completed on the loop with a call open', { 'child-1': [...child(SEARCH)['child-1'], workerEvent('run.completed', { outcome: 'answer' })] }, false, 'ok', { ran: { 'child-1': 'loop' } }],
    ['which ended with a call open, on nobody knows what', child(SEARCH), false, 'cancelled', { ran: {} }],
    ['which ended with a call open, its pinned spec unreadable', child(SEARCH), false, 'cancelled', { ran: { 'child-1': 'unreadable' } }],
    ['which ended on an engine with a call open that is accounted for by other means', child('pipeshub@calculator/evaluate_expression'), true, 'ok', { ran: { 'child-1': 'engine' } }],
    ['whose call was refused before it ran', { 'child-1': [searched, ...call(SQL, 'error'), workerEvent('tool.denied', { invocationId: 'i1' }), answered] }, true],
    ['whose call was refused before it ran and closed with its run', { 'child-1': [searched, ...open(EXPORT), workerEvent('tool.denied', { invocationId: 'i1' }), answered] }, true, 'ok', { ran: { 'child-1': 'engine' } }],
  ];
  // Beside code its list alone does not keep an answer; the label does.
  const CODE = { type: 'tool_call', toolCallId: 'c1', toolName: 'run_code', status: 'completed', args: '{}', resultPreview: '' };
  for (const [what, children, isGiven, status, ending] of cases) for (const beside of isGiven ? [[]] : [[], [CODE]])
    it(`one ${what} is ${isGiven ? 'given' : 'not given'} to another person of the chat${beside.length > 0 ? ', beside code' : ''}`, async () => {
      const made = await stored(children, status, ending);
      orgId = made.orgId;
      made.row['parts'] = [...beside, ...(made.row['parts'] as object[])];
      rows = [{ _id: '1'.padStart(24, '0'), sessionId: CHAT, orgId, seq: 1, messageType: 'user_query', content: 'a question', citations: [], parts: [], authorUserId: DANA, requestedBy: DANA, senderId: DANA, createdAt: new Date(1000) }, made.row];
      const { complete } = made.row['sourcesRead'] as { complete?: unknown };
      expect((made.row['parts'] as Row[]).find((part) => part['type'] === 'sub_agent')?.['parts'], 'the steps of its part').to.deep.equal([]);
      expect({ complete, given: await given() }).to.deep.equal({ complete: isGiven, given: isGiven ? ALL : [] });
    });

  // The run's own call, still open when it ended.
  const mine: Array<[string, boolean, string, Ending]> = [
    ['completed on an engine, an export open', false, EXPORT, { ran: { 'run-1': 'engine' } }],
    ['stopped on an engine, an export open', false, EXPORT, { stopped: true, ran: { 'run-1': 'engine' } }],
    ['stopped on the loop, a search open', true, SEARCH, { stopped: true }],
    ['completed on the loop, a search open', false, SEARCH, {}],
    ['stopped on nobody knows what, a search open', false, SEARCH, { stopped: true, ran: { 'run-1': undefined } }],
  ];
  for (const [what, isGiven, toolId, ending] of mine)
    it(`one ${what}, is ${isGiven ? 'given' : 'not given'} to another person of the chat`, async () => {
      const made = await stored({ 'child-1': [searched, answered] }, 'ok', { own: open(toolId), ...ending });
      orgId = made.orgId;
      // The page's own reading of the step is not what is asked here.
      made.row['parts'] = [];
      rows = [{ _id: '1'.padStart(24, '0'), sessionId: CHAT, orgId, seq: 1, messageType: 'user_query', content: 'a question', citations: [], parts: [], authorUserId: DANA, requestedBy: DANA, senderId: DANA, createdAt: new Date(1000) }, made.row];
      const { complete } = made.row['sourcesRead'] as { complete?: unknown };
      expect({ complete, given: await given() }).to.deep.equal({ complete: isGiven, given: isGiven ? ALL : [] });
    });
});
