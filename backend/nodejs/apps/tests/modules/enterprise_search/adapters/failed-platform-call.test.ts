import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { sourcesGivenToRun } from '../../../../src/modules/agent-harness/domain/sources-given';
import { sourcesReadOfRun } from '../../../../src/modules/agent-harness/domain/sources-read';
import { registerUpstreams } from '../../../../src/libs/http/upstream-call';
import { setConversationRepository } from '../../../../src/libs/repositories/conversation';
import { answersShownTo, countedAnswers } from '../../../../src/modules/enterprise_search/adapters/shown-answers';
import {
  configureVisibility,
  readerView,
  resetVisibility,
} from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility';
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker';
import { compareRowsFor } from '../../../../src/modules/enterprise_search/utils/fork-conversation';
import { senderHistoryCheck } from '../../../../src/modules/enterprise_search/utils/own-answers';
import { configureHeldSources, historyForModel, sourcesGivenBy, turnLabelMayLack, viewerOf } from '../../../../src/modules/enterprise_search/utils/viewer-redaction';
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config';
import { FakeAIBackend } from '../controller/chat-test-harness';
import { answersWithoutLabels } from '../helpers/unlabelled-store';

/** An answer whose run asked a database, by whether the call answered or failed. */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa';
const CHAT = 'bbbbbbbbbbbbbbbbbbbbbbbb';
const DANA = 'd00000000000000000000001';
const CAROL = 'c00000000000000000000002';
const SAID = 'The value is 4711.';
const appConfig = { aiBackend: 'http://ai.test', iamBackend: 'http://iam.test', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' } as never;

type Row = Record<string, unknown> & { _id: string; seq: number };
const none = { recordIds: [], complete: true };
const row = (seq: number, messageType: string, over: Record<string, unknown> = {}): Row => ({
  _id: String(seq).padStart(24, '0'), sessionId: CHAT, orgId: ORG, seq, messageType, content: 'a question', citations: [], parts: [],
  authorUserId: DANA, requestedBy: DANA, senderId: DANA, createdAt: new Date(seq * 1000), ...over,
});
/** As the store writes it for the label the worker sent (`test_failed_platform_call_label.py`). */
const asked = (status: 'completed' | 'failed', recordIds: string[] = [], tool = 'sql__execute_sql_query') => {
  const complete = status === 'failed';
  return row(2, 'bot_response', {
    content: SAID, runId: 'run-1', label: { complete, sources: complete ? recordIds.map((recordId) => ({ kind: 'indexed', recordId })) : [] },
    sourcesRead: { recordIds, complete, callsCounted: true }, sourcesGiven: none,
    parts: [{ type: 'tool_call', toolCallId: 'c1', toolName: tool, status, args: '{}', resultPreview: SAID }, { type: 'text', content: SAID, isFinal: true }],
  });
};

describe('an answer whose run asked a database', () => {
  let rows: Row[];
  beforeEach(() => {
    accessCheckBreakers.reset();
    resetVisibility();
    configureVisibility({ appConfig: () => appConfig });
    // No memory reached these runs, whatever lookup a file before this one left behind.
    configureHeldSources(undefined, async () => false);
    registerAppUpstreams(appConfig);
    const backend = new FakeAIBackend();
    backend.install();
    backend.replyWith(/\/api\/v1\/chat\/records\/access$/, () => ({ status: 200, body: { accessible: ['rec-table'], deleted: [], published: [], accessibleUrls: [], unmatchedUrls: [] } }));
    setConversationRepository({
      findHarnessSession: async () => ({ session: { userId: DANA, initiator: DANA, isShared: true, sharedWith: [{ userId: CAROL }] }, sessionType: 'chat', nextSeq: 99 }),
      listMessages: async (_id: string, q: { maxSeq?: number; order?: string }) => {
        const kept = rows.filter((r) => r.seq <= (q.maxSeq ?? Infinity)).map((dto) => ({ dto: structuredClone(dto) }));
        return q.order === 'desc' ? kept.reverse() : kept;
      },
      listMessageLabels: async () => new Map(),
      listLabelledAnswers: answersWithoutLabels,
      listRedactedRecordIds: async () => [],
      sourcesReadOf: async () => new Map(),
      listStepsOfRuns: async () => rows.filter((r) => r.messageType === 'bot_response').map(({ runId, parts, sourcesRead }) => ({ runId, removed: false, parts, sourcesRead })),
    } as never);
  });
  afterEach(() => {
    setConversationRepository();
    registerUpstreams({});
    resetVisibility();
    configureHeldSources(undefined);
    sinon.restore();
  });

  const session = { _id: CHAT, orgId: ORG, userId: DANA, sharedWith: [{ userId: CAROL }] } as never;
  const last = <T>(list: T[]): T => list[list.length - 1] as T;
  /** Whether Carol gets the text of the last answer, by the place it is asked at. */
  const PLACES: Record<string, () => Promise<boolean>> = {
    'the page': async () => JSON.stringify(last((await readerView(viewerOf(CAROL, ORG) as never, session, structuredClone(rows) as never, { ownerId: DANA })).rows as unknown[])).includes(SAID),
    'a copy, continued privately': async () => (await answersShownTo(() => appConfig)({ orgId: ORG, sessionId: CHAT, actorId: CAROL })).shown.has(last(rows)._id),
    'a Compare branch': async () => JSON.stringify(last(await compareRowsFor(session, structuredClone(rows).map((dto) => ({ dto })) as never, DANA, { userId: CAROL, orgId: ORG }))).includes(SAID),
    "her next turn's history": async () => JSON.stringify(last((await historyForModel(appConfig, viewerOf(CAROL, ORG), structuredClone(rows) as never, undefined, { agentKey: undefined, ownerId: DANA })) as unknown[])).includes(SAID),
    'the runs her next run may be given': async () => (await senderHistoryCheck(() => appConfig)({ orgId: ORG, actorId: CAROL, sessionId: CHAT }))?.shownRuns?.includes(String(last(rows).runId)) === true,
  };

  // With no record named at all, and with the table's own record, which the other reader may open.
  for (const records of [[], ['rec-table']]) for (const call of ['completed', 'failed'] as const) {
    const status = `${call}${records.length > 0 ? ', beside a table record she may open' : ''}`;
    // One that answered left the label unknown: that alone closes it.
    if (call === 'failed') it(`${status}: its steps say that the label may lack something`, () => {
      expect(turnLabelMayLack(asked(call, records))).to.equal(true);
    });
    it(`${status}: the next turn is told that what it was given is not all named`, async () => {
      const before = [row(1, 'user_query'), asked(call, records)];
      const given = await sourcesGivenBy(viewerOf(DANA, ORG), before as never, before as never, { ownerId: DANA });
      expect(sourcesGivenToRun(given).complete).to.equal(false);
    });
    if (call === 'failed') it(`${status}: it is not among the counted answers`, async () => {
      rows = [row(1, 'user_query'), asked(call, records)];
      expect([...(await countedAnswers({ orgId: ORG, sessionId: CHAT, runIds: ['run-1'] }))]).to.deep.equal([]);
    });
    for (const [place, isGiven] of Object.entries(PLACES)) {
      it(`${status}: ${place} does not give it to another reader`, async () => {
        rows = [row(1, 'user_query'), asked(call, records)];
        expect(await isGiven()).to.equal(false);
      });
      it(`${status}: ${place} does not give another reader a later answer that repeats it`, async () => {
        const before = [row(1, 'user_query'), asked(call, records)];
        const sourcesGiven = await sourcesGivenBy(viewerOf(DANA, ORG), before as never, before as never, { ownerId: DANA });
        const sourcesRead = { ...none, callsCounted: true, ...(call === 'failed' && { allNamed: true }) };
        rows = [...before, row(3, 'user_query'), row(4, 'bot_response', { content: SAID, runId: 'run-2', label: { complete: false, sources: [] }, sourcesRead, sourcesGiven, parts: [{ type: 'text', content: SAID, isFinal: true }] })];
        expect(await isGiven(), JSON.stringify(sourcesGiven)).to.equal(false);
      });
    }
  }

  // A run that ended badly keeps the text it had written. In a stopped one, a call with no result (`blocked`) or one that waits
  // for a person gave the model nothing: the text stands before it and is judged by what else the run read.
  const ended: Array<[string, Record<string, unknown>]> = [['a failed run', { messageType: 'error' }], ['a stopped run', { status: 'stopped' }]];
  const kinds: Array<[string, Record<string, unknown>]> = [
    ['kept with its run', {}],
    ['of the classic loop', { runId: undefined, label: undefined }],
    ['of the classic loop, which says it named all', { runId: undefined, label: undefined, sourcesRead: { ...none, callsCounted: true, allNamed: true } }],
  ];
  for (const [what, end] of ended) for (const [kind, over] of kinds) for (const step of ['failed', 'blocked', 'running', 'awaiting_approval']) {
    const shown = 'status' in end && (step === 'blocked' || step === 'awaiting_approval');
    it(`${what}, ${kind}, its call stored as ${step}: the page ${shown ? 'gives' : 'does not give'} its text to another reader`, async () => {
      const kept = asked('failed');
      const [call, ...text] = kept['parts'] as object[];
      const cut = { ...call, status: step };
      rows = [row(1, 'user_query'), { ...kept, ...over, ...end, parts: shown ? [...text, cut] : [cut, ...text] }];
      expect(await PLACES['the page']!()).to.equal(shown);
    });
  }

  // Copied into Carol's own chat ("Continue privately"): the row names who asked by its note alone, and keeps its steps and lists.
  const copyOf = (author: string, over: Record<string, unknown>) =>
    ({ ...asked('failed', ['rec-table']), runId: undefined, label: undefined, copied: true, requestedBy: undefined, authorUserId: undefined, senderId: undefined, metadata: { partAuthorId: author }, sourcesGiven: { ...none, memories: false }, ...over });
  const hers = { _id: CHAT, orgId: ORG, userId: CAROL, sharedWith: [] } as never;
  const inHerChat = async (copy: object): Promise<boolean> =>
    JSON.stringify(last((await readerView(viewerOf(CAROL, ORG) as never, hers, structuredClone([row(1, 'user_query'), copy]) as never, { ownerId: CAROL })).rows as unknown[])).includes(SAID);
  const read = { recordIds: ['rec-table'], complete: true, callsCounted: true, memories: false };
  const did = (toolName: string, status: string) => [{ type: 'tool_call', toolCallId: 'c1', toolName, status, args: '{}' }, { type: 'text', content: SAID, isFinal: true }];
  for (const [what, status, sourcesRead] of [
    ['failed', 'failed', read],
    ['was still open', 'running', read],
    ['failed, as its list says', 'failed', { ...read, complete: false }],
  ] as const)
    it(`a copy of another person's answer whose call ${what} is not given, though every record on its list can be opened`, async () => {
      expect(await inHerChat(copyOf(DANA, { sourcesRead, parts: did('sql__execute_sql_query', status) }))).to.equal(false);
    });
  it("a copy of another person's answer is given when the call that failed brings nothing, or when all its calls are on the list", async () => {
    expect(await inHerChat(copyOf(DANA, { sourcesRead: read, parts: did('calculator__evaluate_expression', 'failed') }))).to.equal(true);
    expect(await inHerChat(copyOf(DANA, { sourcesRead: read, parts: did('knowledgegraph__search', 'completed') }))).to.equal(true);
  });
  it('a copy keeps what the journal said of the failed call: its list is not whole, even where no step shows the call', async () => {
    const listed = (toolId: string) => {
      const event = (type: string, data: object) => ({ type, data, runId: 'run-1' });
      const list = sourcesReadOfRun([
        event('x.pipeshub.citations.recorded', { knownRecordIds: ['rec-table'], skillLabels: [] }),
        event('x.pipeshub.provenance.recorded', { invocationId: 't1.0', toolId, rule: 'opaque_failed' }),
      ] as never, 'run-1');
      return { sourcesRead: { ...list, callsCounted: true, memories: false }, parts: [{ type: 'text', content: SAID, isFinal: true }] };
    };
    expect(await inHerChat(copyOf(DANA, listed('pipeshub@sql/execute_sql_query')))).to.equal(false);
    expect(await inHerChat(copyOf(CAROL, listed('pipeshub@sql/execute_sql_query')))).to.equal(true);
    expect(await inHerChat(copyOf(DANA, listed('pipeshub@calculator/evaluate_expression')))).to.equal(true);
  });
  it("a copy of another person's answer is not given for lists that say they name all, once a call of it failed", async () => {
    const sourcesRead = { ...read, allNamed: true };
    expect(await inHerChat(copyOf(DANA, { sourcesRead, parts: did('sql__execute_sql_query', 'failed') }))).to.equal(false);
    expect(await inHerChat(copyOf(DANA, { sourcesRead, parts: did('sql__execute_sql_query', 'completed') }))).to.equal(true);
  });
  it('a copy of her own answer whose call failed stays hers', async () => {
    expect(await inHerChat(copyOf(CAROL, { sourcesRead: read, parts: did('sql__execute_sql_query', 'failed') }))).to.equal(true);
  });
});
