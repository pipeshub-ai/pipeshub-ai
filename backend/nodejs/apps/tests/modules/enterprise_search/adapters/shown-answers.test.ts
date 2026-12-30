import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { registerUpstreams } from '../../../../src/libs/http/upstream-call';
import { setConversationRepository } from '../../../../src/libs/repositories/conversation';
import { answersShownTo, countedAnswers } from '../../../../src/modules/enterprise_search/adapters/shown-answers';
import { resetVisibility } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility';
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker';
import { configureHeldSources } from '../../../../src/modules/enterprise_search/utils/viewer-redaction';
import { redactRunConversationFor } from '../../../../src/modules/enterprise_search/utils/utils';
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config';
import { FakeAIBackend } from '../controller/chat-test-harness';
import { answersWithoutLabels } from '../helpers/unlabelled-store';

/** Which answers of a shared chat a copy of it may take: those the chat's page shows the person who copies it. */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa';
const OTHER_ORG = 'aaaaaaaaaaaaaaaaaaaaaaab';
const CHAT = 'bbbbbbbbbbbbbbbbbbbbbbbb';
const DANA = 'd00000000000000000000001';
const CAROL = 'c00000000000000000000002';
const appConfig = {
  aiBackend: 'http://ai.test',
  iamBackend: 'http://iam.test',
  jwtSecret: 'test-jwt-secret',
  scopedJwtSecret: 'test-scoped-secret',
} as never;

type Row = Record<string, unknown> & { _id: string; seq: number };
const row = (seq: number, messageType: string, over: Record<string, unknown> = {}): Row => ({
  _id: String(seq).padStart(24, '0'),
  sessionId: CHAT,
  orgId: ORG,
  seq,
  messageType,
  content: `row ${String(seq)}`,
  citations: [],
  createdAt: new Date(seq),
  ...over,
});
const cite = (recordId: string) => ({
  citationId: `c-${recordId}`,
  citationData: { _id: `c-${recordId}`, chunkIndex: 1, metadata: { recordId } },
});
const read = (...recordIds: string[]) => ({ recordIds, complete: true });
/** The label of a turn that a memory learned from the closed file reached; its list says so too. */
const FROM_MEMORY = { label: { complete: true, sources: [], memories: ['mem-1'] } };
/** What the chat loop says of a run that called no tool: nothing of what it was given before the model ran. */
const NO_TOOL = { label: { complete: true, sources: [] } };

describe('the answers a copy of a chat may take', () => {
  let rows: Row[];
  let readable: Record<string, string[]>;
  let accessStatus: number;
  /** The places of the answers shown to `actorId`. */
  let shownTo: (actorId: string, orgId?: string) => Promise<number[]>;
  /** Of the last such read, the answers hidden only because their access could not be checked. */
  let unconfirmedOf: number[];

  beforeEach(() => {
    accessStatus = 200;
    readable = { [CAROL]: ['rec-open'], [DANA]: ['rec-open', 'rec-closed'] };
    accessCheckBreakers.reset();
    resetVisibility();
    registerAppUpstreams(appConfig);
    const backend = new FakeAIBackend();
    backend.install();
    setConversationRepository({
      findHarnessSession: async (id: string, orgId: string) =>
        id === CHAT && orgId === ORG
          ? { session: { userId: DANA, initiator: DANA, isShared: true, sharedWith: [{ userId: CAROL }] }, sessionType: 'chat', nextSeq: 99 }
          : null,
      listMessages: async (id: string, q: { orgId: string }) =>
        rows.filter(() => id === CHAT && q.orgId === ORG).map((dto) => ({ dto: structuredClone(dto) })),
      listLabelledAnswers: answersWithoutLabels,
      listRedactedRecordIds: async () => [],
    } as never);
    configureHeldSources(async (_reader, ids) => new Map(ids.map((id) => [id, [{ kind: 'indexed', recordId: 'rec-closed' }]])));
    let reader = CAROL;
    backend.replyWith(/\/api\/v1\/chat\/records\/access$/, ({ body }) => ({
      status: accessStatus,
      body: {
        accessible: (body.recordIds as string[]).filter((id) => readable[reader]?.includes(id)),
        deleted: [],
        published: [],
        accessibleUrls: [],
        unmatchedUrls: [],
      },
    }));
    shownTo = async (actorId, orgId = ORG) => {
      reader = actorId;
      const { shown, unconfirmed } = await answersShownTo(() => appConfig)({ orgId, sessionId: CHAT, actorId });
      unconfirmedOf = rows.filter((r) => unconfirmed.has(r._id)).map((r) => r.seq);
      return rows.filter((r) => shown.has(r._id)).map((r) => r.seq);
    };
  });

  afterEach(() => {
    configureHeldSources(undefined);
    setConversationRepository();
    resetVisibility();
    registerUpstreams({});
    sinon.restore();
  });

  it('without a tool call: an answer from two files, one of them closed to the reader, is not among them, nor any after it that was given it', async () => {
    rows = [
      row(1, 'user_query'),
      row(2, 'bot_response', { ...NO_TOOL, citations: [cite('rec-open')], sourcesRead: read('rec-open'), sourcesGiven: read() }),
      row(3, 'user_query'),
      row(4, 'bot_response', { ...NO_TOOL, citations: [cite('rec-open'), cite('rec-closed')], sourcesRead: read('rec-open', 'rec-closed'), sourcesGiven: read() }),
      row(5, 'user_query'),
      // As its run is given the chat: both answers before it, so the closed file with them.
      row(6, 'bot_response', { ...NO_TOOL, citations: [cite('rec-open')], sourcesRead: read('rec-open'), sourcesGiven: read('rec-closed', 'rec-open') }),
      row(7, 'user_query'),
      // The asker had lost the file as they asked: this run was given neither answer that used it.
      row(8, 'bot_response', { ...NO_TOOL, citations: [cite('rec-open')], sourcesRead: read('rec-open'), sourcesGiven: read('rec-open') }),
    ];
    expect(await shownTo(CAROL)).to.deep.equal([2, 8]);
    readable[CAROL]!.push('rec-closed');
    expect(await shownTo(CAROL)).to.deep.equal([2, 4, 6, 8]);
  });

  it('nor one that cites only the open file and was given the closed one', async () => {
    rows = [
      row(1, 'user_query'),
      row(2, 'bot_response', { ...NO_TOOL, citations: [cite('rec-open')], sourcesRead: read('rec-closed', 'rec-open'), sourcesGiven: read() }),
    ];
    expect(await shownTo(CAROL)).to.deep.equal([]);
  });

  it('nor one that repeats an earlier answer of it and names no source of its own', async () => {
    rows = [
      row(1, 'user_query'),
      row(2, 'bot_response', { ...NO_TOOL, sourcesRead: read(), sourcesGiven: read() }),
      row(3, 'user_query'),
      row(4, 'bot_response', { ...NO_TOOL, sourcesRead: read(), sourcesGiven: read('rec-closed') }),
    ];
    expect(await shownTo(CAROL)).to.deep.equal([2]);
    expect(await shownTo(DANA)).to.deep.equal([2, 4]);
  });

  it('a copy that is shared and copied again is judged the same way', async () => {
    const copied = { ...NO_TOOL, copied: true };
    for (const closed of [
      { citations: [cite('rec-open')], sourcesRead: read('rec-closed', 'rec-open'), sourcesGiven: read() },
      { sourcesRead: read(), sourcesGiven: read('rec-closed') },
    ]) {
      rows = [
        row(1, 'user_query', { copied: true }),
        row(2, 'bot_response', { ...copied, sourcesRead: read('rec-open'), sourcesGiven: read() }),
        row(3, 'user_query', { copied: true }),
        row(4, 'bot_response', { ...copied, ...closed }),
      ];
      expect(await shownTo(CAROL), JSON.stringify(closed)).to.deep.equal([2]);
    }
  });

  it('a durable run told of the closed file by a memory: its answer is not among them', async () => {
    const run = { runId: 'run-1', senderId: DANA, label: { complete: true, sources: [{ kind: 'indexed', recordId: 'rec-closed' }] } };
    rows = [
      row(1, 'user_query', { senderId: DANA }),
      row(2, 'bot_response', { ...run, sourcesRead: read('rec-closed'), sourcesGiven: read() }),
    ];
    expect(await shownTo(CAROL)).to.deep.equal([]);
    expect(await shownTo(DANA)).to.deep.equal([2]);
  });

  for (const [what, picks] of [
    ['nothing picked', {}],
    ['an open collection picked', { appliedFilters: { kb: [{ id: 'kb-open', name: 'Open' }] }, given: { picked: ['kb-open'] } }],
  ] as const) {
    it(`an answer from a memory of the closed file, with ${what}, is hidden for that file and nothing else`, async () => {
      const { given = {}, ...question } = picks as { given?: object; appliedFilters?: object };
      rows = [
        row(1, 'user_query', { senderId: DANA, ...question }),
        row(2, 'bot_response', { ...FROM_MEMORY, runId: 'run-1', senderId: DANA, sourcesRead: { ...read('rec-closed'), memories: true }, sourcesGiven: { ...read(), ...given } }),
      ];
      readable[CAROL] = ['kb-open'];
      expect(await shownTo(CAROL)).to.deep.equal([]);
      readable[CAROL] = ['kb-open', 'rec-closed'];
      expect(await shownTo(CAROL)).to.deep.equal([2]);
    });
  }

  it('the end of a run\'s stream shows a reader the answers the page does', async () => {
    const told = (seq: number, ...recordIds: string[]) => [
      row(seq, 'user_query', { senderId: DANA }),
      row(seq + 1, 'bot_response', {
        ...(recordIds.length > 0 && FROM_MEMORY), runId: `run-${String(seq)}`, senderId: DANA,
        sourcesRead: { ...read(...recordIds), memories: recordIds.length > 0 }, sourcesGiven: read(),
      }),
    ];
    // From a memory of the closed file alone, and from it beside a search that found the open one.
    for (const closed of [['rec-closed'], ['rec-closed', 'rec-open']]) {
      rows = [...told(1), ...told(3, ...closed)];
      expect(await shownTo(CAROL), closed.join()).to.deep.equal([2]);
      const stream = await redactRunConversationFor(
        appConfig,
        { userId: CAROL, orgId: ORG },
        { _id: CHAT, userId: DANA, initiator: DANA, messages: structuredClone(rows) },
        { citationsDecided: false, checkFailed: false },
      );
      const answers = (stream['messages'] as Row[]).filter((r) => r.messageType === 'bot_response');
      expect(answers.map((r) => r['answerHidden'] == null), closed.join()).to.deep.equal([true, false]);
      expect(JSON.stringify(answers[1])).to.not.include('row ');
    }
  });

  it('none while the access check is down, and none of a chat of another organization', async () => {
    rows = [
      row(1, 'user_query'),
      row(2, 'bot_response', { ...NO_TOOL, citations: [cite('rec-open')], sourcesRead: read('rec-open'), sourcesGiven: read() }),
    ];
    expect(await shownTo(CAROL, OTHER_ORG)).to.deep.equal([]);
    expect(unconfirmedOf).to.deep.equal([]);
    accessStatus = 503;
    expect(await shownTo(CAROL)).to.deep.equal([]);
    expect(unconfirmedOf, 'trying again may show it').to.deep.equal([2]);
    accessStatus = 200;
    accessCheckBreakers.reset();
    readable[CAROL] = [];
    expect(await shownTo(CAROL)).to.deep.equal([]);
    expect(unconfirmedOf, 'one she may not read is settled').to.deep.equal([]);
  });
});

describe("the runs whose answer another person's model may be given", () => {
  const step = (toolName: string, status = 'completed') => ({ type: 'tool_call', toolCallId: `c-${toolName}`, toolName, status });
  const text = { type: 'text', content: 'ok' };
  let rows: Row[];
  let asked: unknown[];
  /** Of these runs, oldest first. */
  const counted = async (...runIds: string[]) => [...(await countedAnswers({ orgId: ORG, sessionId: CHAT, runIds: [...runIds].reverse() }))];

  beforeEach(() => {
    asked = [];
    setConversationRepository({
      listStepsOfRuns: async (...args: unknown[]) => {
        asked.push(args);
        return rows.map(({ runId, removedAt, parts, sourcesRead }) => ({ runId, removed: removedAt != null, parts, sourcesRead }));
      },
    } as never);
  });
  afterEach(() => setConversationRepository());

  it('leaves out one that used a connector or MCP tool, answered or failed, an old one too, and every one after it', async () => {
    const whole = { parts: [step('knowledgegraph__search'), text], sourcesRead: read('rec-open') };
    for (const over of [
      { parts: [step('jira__search_issues', 'failed'), text], sourcesRead: read('rec-open') },
      { parts: [step('mcp_tracker__list'), text] },
      { parts: [text], sourcesRead: { recordIds: [], complete: false, callsCounted: true } },
    ]) {
      rows = [
        row(6, 'bot_response', { runId: 'run-3', ...whole }),
        row(2, 'bot_response', { runId: 'run-1', ...whole }),
        row(4, 'bot_response', { runId: 'run-2', ...over }),
      ];
      expect(await counted('run-1', 'run-2', 'run-3'), JSON.stringify(over)).to.deep.equal(['run-1']);
    }
    expect(asked[0]).to.deep.equal([ORG, CHAT, ['run-1', 'run-2', 'run-3']]);
    rows = [row(2, 'bot_response', { runId: 'run-1', ...whole }), row(4, 'bot_response', { runId: 'run-2', ...whole })];
    expect(await counted('run-1', 'run-2')).to.deep.equal(['run-1', 'run-2']);
  });

  it('leaves out one with no answer to ask: none stored, another run\'s, or one removed', async () => {
    rows = [row(2, 'bot_response', { runId: 'run-9', parts: [text] }), row(4, 'bot_response', { runId: 'run-1', removedAt: new Date(5), parts: [] })];
    expect(await counted('run-1', 'run-2')).to.deep.equal([]);
  });

  it('leaves out every one after a removed answer, or one that is not there, whenever it was asked', async () => {
    const whole = { parts: [step('knowledgegraph__search'), text], sourcesRead: read('rec-open') };
    const first = row(2, 'bot_response', { runId: 'run-1', ...whole });
    const third = row(6, 'bot_response', { runId: 'run-3', ...whole });
    rows = [first, row(4, 'bot_response', { runId: 'run-2', removedAt: new Date(5), parts: [] }), third];
    expect(await counted('run-1', 'run-2', 'run-3')).to.deep.equal(['run-1']);
    rows = [first, third];
    expect(await counted('run-1', 'run-2', 'run-3')).to.deep.equal(['run-1']);
  });

  it('asks of the oldest first, some at a time, and stops at the first that is left out', async () => {
    const ids = Array.from({ length: 250 }, (_, i) => `run-${i}`);
    const whole = { parts: [text], sourcesRead: read('rec-open') };
    rows = ids.map((runId, i) => row(i, 'bot_response', { runId, ...whole }));
    expect(await counted(...ids)).to.deep.equal(ids);
    expect(asked.map((args) => (args as string[][])[2]!.length)).to.deep.equal([100, 100, 50]);
    asked = [];
    rows = rows.filter((r) => r['runId'] !== 'run-3');
    expect(await counted(...ids)).to.deep.equal(['run-0', 'run-1', 'run-2']);
    expect(asked).to.have.length(1);
    const stopped = new AbortController();
    stopped.abort();
    asked = [];
    const work = countedAnswers({ orgId: ORG, sessionId: CHAT, runIds: ids, signal: stopped.signal });
    expect(await work.then(() => 'answered', () => 'stopped')).to.equal('stopped');
    expect(asked, 'nobody waits for it').to.have.length(0);
  });
});
