import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { registerUpstreams } from '../../../../src/libs/http/upstream-call';
import { setConversationRepository } from '../../../../src/libs/repositories/conversation';
import { asOfItsOwner } from '../../../../src/libs/repositories/conversation/chat-files';
import { sourceMessage } from '../../../../src/libs/repositories/agent-harness/session-forks/mongo';
import { SessionForkService } from '../../../../src/modules/agent-harness/application/session-fork-service';
import type { ForkCommit } from '../../../../src/modules/agent-harness/ports/session-forks';
import { answersShownTo } from '../../../../src/modules/enterprise_search/adapters/shown-answers';
import { resetVisibility } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility';
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker';
import { redactConversationFor, viewerOf } from '../../../../src/modules/enterprise_search/utils/viewer-redaction';
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config';
import { FakeAIBackend } from '../controller/chat-test-harness';
import { answersWithoutLabels } from '../helpers/unlabelled-store';

/** "Continue privately" of a chat that was handed over, whose new owner had an earlier owner's question answered again. */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa';
const CHAT = 'bbbbbbbbbbbbbbbbbbbbbbbb';
const COPY = 'cccccccccccccccccccccccc';
const DANA = 'd00000000000000000000001';
const FIRST = 'f00000000000000000000002';
const appConfig = {
  aiBackend: 'http://ai.test',
  iamBackend: 'http://iam.test',
  jwtSecret: 'test-jwt-secret',
  scopedJwtSecret: 'test-scoped-secret',
} as never;

const read = (...recordIds: string[]) => ({ recordIds, complete: true });
type Row = Record<string, unknown>;

describe('a private copy and an answer to an earlier owner\'s question', () => {
  let readable: string[];
  let accessStatus: number;
  const chats = new Map<string, Row[]>();

  beforeEach(() => {
    readable = ['rec-open', 'kb-open'];
    accessStatus = 200;
    chats.clear();
    accessCheckBreakers.reset();
    resetVisibility();
    registerAppUpstreams(appConfig);
    const backend = new FakeAIBackend();
    backend.install();
    backend.replyWith(/\/api\/v1\/chat\/records\/access$/, ({ body }) => ({
      status: accessStatus,
      body: {
        accessible: (body.recordIds as string[]).filter((id) => readable.includes(id)),
        deleted: [],
        published: [],
        accessibleUrls: [],
        unmatchedUrls: [],
      },
    }));
    setConversationRepository({
      findHarnessSession: async (id: string, orgId: string) =>
        orgId === ORG && chats.has(id) ? { session: { userId: DANA, initiator: DANA }, sessionType: 'chat', nextSeq: 99 } : null,
      listMessages: async (id: string, q: { orgId: string }) =>
        q.orgId === ORG ? (chats.get(id) ?? []).map((dto) => ({ dto: structuredClone(dto) })) : [],
      listLabelledAnswers: answersWithoutLabels,
      listRedactedRecordIds: async () => [],
      sourcesReadOf: async (_orgId: string, ids: string[]) =>
        new Map([...chats.values()].flat().filter((r) => ids.includes(String(r['_id']))).map((r) => [String(r['_id']), r['sourcesRead']])),
    } as never);
  });

  afterEach(() => {
    setConversationRepository();
    resetVisibility();
    registerUpstreams({});
    sinon.restore();
  });

  const row = (chat: string, seq: number, over: Row): Row => ({
    _id: `${chat[0]!}${String(seq).padStart(23, '0')}`,
    sessionId: chat,
    orgId: ORG,
    seq,
    citations: [],
    createdAt: new Date(seq),
    ...over,
  });

  /** The answer as `chat` shows it to Dana: its words, or that it is hidden. */
  const answerIn = async (chat: string): Promise<string> => {
    const { messages } = await redactConversationFor(appConfig, viewerOf(DANA, ORG), {
      _id: chat, userId: DANA, initiator: DANA, messages: structuredClone(chats.get(chat)!),
    });
    const answer = (messages as Row[]).at(-1)!;
    return answer['answerHidden'] != null ? 'hidden' : String(answer['content']);
  };

  /** Dana's answer (`over`) to FIRST's question, which picked an open and a closed collection; then her private copy. */
  const world = (over: Row, question: Row = {}) => {
    chats.set(CHAT, [
      row(CHAT, 1, { messageType: 'user_query', content: 'asked', appliedFilters: { apps: [], kb: [{ id: 'kb-open', name: 'Open' }, { id: 'kb-closed', name: 'Closed' }] }, ...question }),
      row(CHAT, 2, { messageType: 'bot_response', content: 'It is 4711.', requestedBy: DANA, inReplyTo: `b${'1'.padStart(23, '0')}`, ...over }),
    ].map((dto) => asOfItsOwner(dto as never, { ownerId: DANA, handedOver: [{ from: FIRST, seq: 1 }] }, false) as unknown as Row));
    return async () => {
      let committed: ForkCommit | undefined;
      await new SessionForkService<undefined>({
        store: {
          find: async () => null,
          begin: async () => ({ forkSessionId: COPY, result: null }),
          source: async () => ({
            participants: { ownerId: DANA, shares: [] } as never,
            takenOver: true,
            sessionType: 'chat',
            agentKey: null,
            title: 'Chat',
            modelInfo: null,
            durable: false,
            messages: chats.get(CHAT)!.map((m) => sourceMessage(m, [])),
          }),
          commit: async (fork: ForkCommit) => void (committed = fork),
        } as never,
        runs: { runsOf: async () => [] },
        journal: { lastSeq: async () => ({}) } as never,
        recorder: { forked: async () => undefined } as never,
        citations: { passingAnswers: async () => new Set<string>(), decide: async () => ({ shows: () => true }) } as never,
        shown: answersShownTo(() => appConfig),
        sources: async (_copier, messages) => [...messages],
        artifacts: {} as never,
        copier: null,
        workspaces: { service: { forkSession: async () => null }, objects: {} } as never,
        transaction: (work) => work(undefined),
        newSessionId: () => COPY,
      }).fork({ orgId: ORG, sessionId: CHAT, actorId: DANA, requestKey: 'key-1' });
      chats.set(COPY, committed!.messages.map((m, i) =>
        row(COPY, i + 1, { ...m.fields, messageType: m.messageType, content: m.content, ...(m.foreignTurn ? { foreignTurn: true } : { copied: true }) })));
      return JSON.stringify(chats.get(COPY));
    };
  };

  const OPEN = { sourcesRead: read('rec-open'), sourcesGiven: read() };

  it('one the chat shows is copied, and the copy shows it', async () => {
    const copy = world(OPEN);
    expect(await answerIn(CHAT)).to.equal('It is 4711.');
    await copy();
    expect(await answerIn(COPY)).to.equal('It is 4711.');
  });

  for (const [what, over] of [
    ['it read the closed file', { ...OPEN, sourcesRead: read('rec-closed', 'rec-open') }],
    ['an earlier answer it was given used the closed file', { ...OPEN, sourcesGiven: read('rec-closed') }],
    ['not all it was given is known', { ...OPEN, sourcesGiven: { recordIds: [], complete: false } }],
    ['nothing says what it read', {}],
    ['not all it read is known', { ...OPEN, sourcesRead: { recordIds: ['rec-open'], complete: false } }],
  ] as const)
    it(`one the chat hides stays behind: ${what}`, async () => {
      const copy = world(over);
      expect(await answerIn(CHAT)).to.equal('hidden');
      expect(await copy()).to.not.include('4711');
    });

  it('one given an earlier answer from the closed file: the copy has it only if the chat shows it', async () => {
    const copy = world({ ...OPEN, sourcesGiven: read('rec-closed') });
    const inChat = await answerIn(CHAT);
    expect((await copy()).includes('4711')).to.equal(inChat === 'It is 4711.');
  });

  it('access that cannot be checked refuses the copy, and writes none', async () => {
    const copy = world(OPEN);
    accessStatus = 503;
    let refused: unknown;
    await copy().catch((error: unknown) => (refused = error));
    expect((refused as Error | undefined)?.name).to.equal('HarnessUnavailableError');
    expect(chats.has(COPY)).to.equal(false);
  });

  it('their own question: its answer is copied as before, whatever the chat shows', async () => {
    const copy = world({}, { authorUserId: DANA });
    expect(await answerIn(CHAT)).to.equal('hidden');
    await copy();
    expect(await answerIn(COPY)).to.equal('hidden');
  });
});
