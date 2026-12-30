/**
 * What the model is told of a chat's earlier turns, asked through the streaming handlers over a real store: only the
 * AI service is replaced, and what it is sent is read. A chat that was handed over keeps the turns of its earlier
 * owner; to the model they are another person's, whatever the way of asking.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import { DeadlockDetected } from '../../../src/libs/db/errors';
import { activeUnit } from '../../../src/libs/db/uow';
import { docStore } from '../../../src/libs/repositories/store-select';
import * as searchUtils from '../../../src/modules/enterprise_search/utils/utils';
import * as visibility from '../../../src/modules/enterprise_search/services/conversation/privacy/visibility';
import { resetActiveRunsForTests, stopAllRuns } from '../../../src/modules/enterprise_search/utils/active-runs';
import { getConversationRepository, type ConversationRepository, type NewMessage } from '../../../src/libs/repositories/conversation';
import { configureHeldSources, historyForModel, redactWithTurns, storedAnswerShown, viewerOf } from '../../../src/modules/enterprise_search/utils/viewer-redaction';
import {
  addMessage,
  addMessageStream,
  addMessageStreamToAgentConversation,
  addMessageToAgentConversation,
  archiveAgentConversation,
  archiveConversation,
  deleteAgentConversationByIdWith,
  getAllAgentConversations,
  getAllConversations,
  listAllArchivesAgentConversation,
  listAllArchivesConversation,
  searchArchivedConversations,
  forkAgentConversation,
  forkConversation,
  getAgentConversationById,
  getConversationById,
  regenerateAgentAnswers,
  regenerateAnswers,
  shareConversationById,
} from '../../../src/modules/enterprise_search/controller/es_controller';
import { getProjectConversations } from '../../../src/modules/projects/controller/project.controller';
import { ProjectService } from '../../../src/modules/projects/services/project.service';
import type * as compareController from '../../../src/modules/enterprise_search/controller/compare.controller';
import { ConversationSharing } from '../../../src/modules/enterprise_search/services/conversation/sharing/conversation-sharing';
import * as conversationArtifacts from '../../../src/modules/artifacts/services/conversation-artifacts.service';
import { historyForSender } from '../../../src/modules/enterprise_search/utils/follow-up-turn';
import { senderHistoryCheck } from '../../../src/modules/enterprise_search/utils/own-answers';
import { withUnnamedWords } from '../../../src/modules/agent-harness/domain/sources-given';
import { UNTITLED_CHAT } from '../../../src/libs/utils/quoted-selection';
import { formatUntrustedThreadContextQuery } from '../../../src/integrations/slack-bot/src/helpers';
import { DefaultConversationGuards } from '../../../src/modules/enterprise_search/services/conversation/http/default-conversation-guards';
import { threadTurn } from '../../../src/modules/enterprise_search/services/conversation/http/thread-turn';
import { accessCheckBreakers } from '../../../src/modules/enterprise_search/utils/access-check-breaker';
import { registerUpstreams } from '../../../src/libs/http/upstream-call';
import { registerAppUpstreams } from '../../../src/modules/tokens_manager/config/config';
import { FakeAIBackend, FakeSSEResponse, streamCalled, type RecordedCall } from '../../modules/enterprise_search/controller/chat-test-harness';
import { behind, behindGuard, realGuards } from '../../modules/enterprise_search/helpers/guarded-chat';
import { turnDeps } from '../../modules/enterprise_search/helpers/turn-deps';
import { chatsShowingWords } from '../../../src/modules/enterprise_search/utils/shown-matches';
import { filesReadableThroughChats } from '../../../src/modules/enterprise_search/services/conversation/sharing/readable-chat-files';
import { compareRowsFor, createCompareBranch, FORK_COPY_BATCH_SIZE, sourcesForCopier } from '../../../src/modules/enterprise_search/utils/fork-conversation';
import { answersShownTo } from '../../../src/modules/enterprise_search/adapters/shown-answers';
import { HarnessRecordReadAccess } from '../../../src/modules/enterprise_search/adapters/harness-record-access';
import { SessionForkService } from '../../../src/modules/agent-harness/application/session-fork-service';
import { SharedCitationService } from '../../../src/modules/agent-harness/application/shared-citations';
import { PgHarnessSessionForkStore } from '../../../src/libs/repositories/agent-harness/session-forks/pg';
import { HarnessSessionForkStore } from '../../../src/libs/repositories/agent-harness/session-forks/mongo';
import { inPgDurableTransaction } from '../../../src/libs/repositories/agent-harness/durable-transaction/pg';
import { inMongoDurableTransaction } from '../../../src/libs/repositories/agent-harness/durable-transaction/mongo';
import { PgConversationRepository } from '../../../src/libs/repositories/conversation/pg';
import { inOrg } from '../pg-store-harness';

const appConfig = { aiBackend: 'http://ai.test', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' } as never;

/** The Compare handlers as a process of the store under test has them: they pick their store as they are loaded. */
const compareHandlers = (): typeof compareController => {
  const at = require.resolve('../../../src/modules/enterprise_search/controller/compare.controller');
  const loaded = require.cache[at];
  delete require.cache[at];
  try {
    return require(at) as typeof compareController;
  } finally {
    if (loaded) require.cache[at] = loaded;
  }
};

export interface EarlierTurnsFixture {
  repo: ConversationRepository;
  newId: () => string;
  /** Whether a failed unit of work is rolled back: not on a MongoDB without a replica set. */
  transactional: boolean;
  /** Whether Compare can branch a chat: the PostgreSQL store keeps no branches. */
  branches: boolean;
  /** Takes the version off every row of a chat, as the rows stored before there was one have none. */
  withoutVersions: (sessionId: string) => Promise<void>;
}

const ASKS = ['follow-up', 'regenerate', 'edit'] as const;

interface ToldChat {
  chatId: string;
  lastAnswer: string;
  /** The agent whose chat it is. */
  agentKey?: string;
}

export function describeEarlierTurnsContract(fx: EarlierTurnsFixture): void {
  const { repo } = fx;
  /** The records nobody here can open themself: only an agent's run read them. */
  const [CITED, READ, OWN] = ['rec-cited', 'rec-read', 'rec-own'];
  /** The agent whose runs read them, in chats of its own: only there does a run read as an agent. */
  const AGENT = 'agent-1';
  const ofAgent = { sessionType: 'agent', agentKey: AGENT, conversationSource: 'agent_chat' };
  /** The records that were deleted: nobody opens them, and the access check says so. */
  let deleted: string[] = [];
  /** The access check: a person can open the `open` records, the agent every one it `reads`. */
  const access =
    (open: string[], reads: string[] = [CITED, READ, OWN]) =>
    ({ body }: RecordedCall) => {
      const { agentKey, recordIds = [] } = body as { agentKey?: string; recordIds?: string[] };
      // The service says which agent it answered for.
      const accessible = (agentKey === undefined ? open : agentKey === AGENT ? reads : []).filter((id) => !deleted.includes(id));
      return { status: 200, body: { ...(agentKey && { agentKey }), accessible, accessibleUrls: [], unmatchedUrls: [], deleted: recordIds.filter((id) => deleted.includes(id)) } };
    };

  beforeEach(() => registerAppUpstreams(appConfig));
  afterEach(() => {
    deleted = [];
    sinon.restore();
    registerUpstreams({});
  });

  const question = (content: string): NewMessage => ({ messageType: 'user_query', content, createdAt: new Date(), updatedAt: new Date() });

  const kindOf = (chat: ToldChat): 'chat' | 'agent' => (chat.agentKey ? 'agent' : 'chat');
  const paramsOf = (chat: ToldChat): object => ({ conversationId: chat.chatId, ...(chat.agentKey && { agentKey: chat.agentKey }) });

  /** One turn: its answer read `recordId` as the agent, and cites it when `cites`. */
  const turn = async (org: string, content: string, recordId: string, cites: boolean): Promise<NewMessage[]> => {
    const [citation] = cites
      ? await repo.createCitations([{ content: 'c', chunkIndex: 0, citationType: 't', metadata: { orgId: org, mimeType: 'm', recordId, recordName: 'n', origin: 'o' } } as never])
      : [];
    return [
      question(`${content} asked`),
      {
        messageType: 'bot_response',
        content: `${content} answered`,
        createdAt: new Date(),
        updatedAt: new Date(),
        ...(citation && { citations: [{ citationId: citation._id }] }),
        sourcesRead: { recordIds: [recordId], complete: true, asAgent: true },
      } as unknown as NewMessage,
    ];
  };

  /** A turn of a person's own run, and what its answer says of where it came from. */
  const plainTurn = (content: string, answer: object = {}, asked: object = {}): NewMessage[] => [
    { ...question(`${content} asked`), ...asked } as NewMessage,
    { messageType: 'bot_response', content: `${content} answered`, createdAt: new Date(), updatedAt: new Date(), ...answer } as unknown as NewMessage,
  ];

  /** The earlier owner's answers of their own runs, by what each used, naming who asked as the harness-off path stores them. */
  const plainTurns = (bob: string): NewMessage[] => [
    ...plainTurn('lark', { sourcesRead: { recordIds: [READ], complete: true } }),
    ...plainTurn('martin'),
    ...plainTurn('oriole', { sourcesRead: { recordIds: [], complete: false } }),
  ].map((row) => ({ ...row, ...(row.messageType === 'user_query' ? { authorUserId: bob } : { requestedBy: bob }) }) as NewMessage);

  /** Those the check of what an answer names holds back; every later answer of someone else then goes with them. */
  const namingTurns = async (org: string): Promise<NewMessage[]> => {
    const [, citing] = await turn(org, 'kestrel', CITED, true);
    return [
      ...plainTurn('kestrel', { citations: (citing as { citations?: unknown }).citations, sourcesRead: { recordIds: [CITED], complete: true } }),
      ...plainTurn('nuthatch', {}, { attachments: [{ recordId: READ, recordName: 'f.pdf', mimeType: 'application/pdf', extension: 'pdf', virtualRecordId: 'v1' }] }),
    ];
  };

  /** A chat of `bob`'s, `ann`'s since; its last turn is hers. */
  const handedOver = async (org: string, bob: string, ann: string, theirs?: NewMessage[]): Promise<ToldChat> => {
    // The first three name nobody, as the durable harness stores its owner's turns.
    const [first, ...rest] = theirs ?? [...(await turn(org, 'heron', CITED, true)), ...(await turn(org, 'osprey', READ, false)), ...plainTurn('redwing', { sourcesRead: { recordIds: [READ], complete: true } }), ...plainTurns(bob)];
    const chat = await repo.openSession(
      { orgId: org, userId: bob, initiator: bob, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', ...ofAgent } as never,
      first!,
    );
    await repo.appendMessages(chat._id, org, rest);
    expect(await repo.transferOwners(org, [chat._id], bob, ann)).to.deep.equal([chat._id]);
    await repo.appendMessages(chat._id, org, [...(await turn(org, 'plover', OWN, true)), ...(await turn(org, 'curlew', OWN, false))]);
    // Turns copied in since. The first two name who asked for them and no note says who said them; of the last two the
    // note alone says it: `bob`, and nobody.
    const copyOf = (rows: NewMessage[], of: (row: NewMessage) => object) =>
      repo.appendMessages(chat._id, org, rows.map((row) => ({ ...row, ...of(row), copied: true }) as NewMessage));
    const asked = (row: NewMessage) => (row.messageType === 'user_query' ? { authorUserId: bob } : { requestedBy: bob });
    await copyOf([...(await turn(org, 'wigeon', CITED, true)), ...(await turn(org, 'gadwall', READ, false))], asked);
    await copyOf(await turn(org, 'pintail', CITED, true), () => ({ metadata: { partAuthorId: bob } }));
    await copyOf(await turn(org, 'smew', READ, false), () => ({ metadata: { partAuthorId: null } }));
    // An older copy, with neither.
    await copyOf([...(await turn(org, 'swift', CITED, true)), ...(await turn(org, 'dunlin', READ, false))], () => ({}));
    const rows = await repo.appendMessages(chat._id, org, [
      question('the last question'),
      { messageType: 'bot_response', content: 'the last answer', createdAt: new Date(), updatedAt: new Date() },
    ] as NewMessage[]);
    return { chatId: chat._id, lastAnswer: rows[1]!._id, agentKey: AGENT };
  };

  /**
   * A chat of `ann`'s, shared with `bob`, who asked in it too; its last turn is hers. Only the durable harness takes a
   * question of his, and it stores his turns with him as the sender; she asks on after it was turned off.
   */
  const writtenByTwo = async (org: string, bob: string, ann: string): Promise<ToldChat> => {
    const [first, ...rest] = await turn(org, 'plover', OWN, true);
    const chat = await repo.openSession(
      { orgId: org, userId: ann, initiator: ann, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', ...ofAgent, isShared: true, sharedWith: [{ userId: bob, accessLevel: 'write' }] } as never,
      first!,
    );
    const bobs = [
      ...(await turn(org, 'teal', CITED, true)),
      ...(await turn(org, 'stint', READ, false)),
      ...plainTurn('knot', { sourcesRead: { recordIds: [READ], complete: true } }),
    ].map((row) => ({ ...row, senderId: bob }) as NewMessage);
    const rows = await repo.appendMessages(chat._id, org, [...rest, ...bobs, ...(await turn(org, 'curlew', OWN, false)), ...plainTurn('the last')]);
    return { chatId: chat._id, lastAnswer: rows.at(-1)!._id, agentKey: AGENT };
  };

  /** `user`'s private copy of the whole chat, made while they can open every record. */
  const copied = async (org: string, user: string, chat: ToldChat): Promise<ToldChat> => {
    accessCheckBreakers.reset();
    const ai = new FakeAIBackend();
    ai.install();
    ai.replyWith(/\/chat\/records\/access/, access([CITED, READ, OWN]));
    const out: { body?: { id?: unknown }; error?: unknown } = {};
    const res = { status: () => res, json: (body: { id?: unknown }) => ((out.body = body), res), end: () => res };
    await inOrg(
      org,
      () =>
        behindGuard(realGuards(), 'fork', (chat.agentKey ? forkAgentConversation : forkConversation)(appConfig) as never, kindOf(chat))(
          {
            headers: { authorization: 'Bearer token' },
            params: { ...paramsOf(chat), messageId: chat.lastAnswer },
            body: {},
            query: {},
            user: { userId: user, orgId: org, email: 'ann@example.com' },
            context: { requestId: 'req-0' },
          } as never,
          res as never,
          ((error: unknown) => (out.error = error)) as never,
        ),
      user,
    );
    sinon.restore();
    expect(out.error, 'the copy').to.equal(undefined);
    const chatId = String(out.body!.id);
    const rows = await inOrg(org, () => repo.listMessages(chatId, { orgId: org }), user);
    return { ...chat, chatId, lastAnswer: rows.at(-1)!.dto._id };
  };

  /** What the AI service is told came before the question `user` asks. */
  const told = async (how: (typeof ASKS)[number], org: string, user: string, chat: ToldChat, open: string[] = [], reads?: string[]): Promise<Array<{ role: string; content: string }>> =>
    (await sentFor(how, org, user, chat, { open, reads })).previousConversations as Array<{ role: string; content: string }>;

  /** All the AI service is sent for the question `user` asks; `channel`: the bot asks it, in a thread there. */
  const sentFor = async (
    how: (typeof ASKS)[number], org: string, user: string, chat: ToldChat, { open = [], reads, channel, query = 'the next question' }: { open?: string[]; reads?: string[]; channel?: string; query?: string },
  ): Promise<Record<string, unknown>> => {
    accessCheckBreakers.reset();
    const ai = new FakeAIBackend();
    ai.install();
    // Of the records, a person can open only the `open` ones.
    ai.replyWith(/\/chat\/records\/access/, access(open, reads));
    ai.refuseStream(503, {});
    const deps = turnDeps({ appConfig });
    const [followUp, regenerate] = chat.agentKey ? [addMessageStreamToAgentConversation, regenerateAgentAnswers] : [addMessageStream, regenerateAnswers];
    const answered = how === 'follow-up' ? followUp(appConfig, deps) : regenerate(appConfig, deps);
    const handler =
      channel === undefined
        ? answered
        : (req: never, response: never, next: never) => (threadTurn(req, response, (() => undefined) as never), (answered as unknown as (...args: never[]) => unknown)(req, response, next));
    const res = new FakeSSEResponse();
    let refused: unknown;
    await inOrg(
      org,
      () =>
        behindGuard(realGuards(), how === 'follow-up' ? 'send' : 'regenerate', handler as never, kindOf(chat))(
          {
            headers: { authorization: 'Bearer token' },
            params: { ...paramsOf(chat), ...(how !== 'follow-up' && { messageId: chat.lastAnswer }) },
            body: how === 'regenerate' ? {} : { query, ...(channel !== undefined && { slackThread: { channel, threadTs: '1792183630.868055' } }) },
            query: {},
            user: { userId: user, orgId: org, email: 'ann@example.com' },
            context: { requestId: 'req-1' },
          } as never,
          res as never,
          ((error: unknown) => (refused = error)) as never,
        ),
      user,
    );
    expect(refused, 'refused').to.equal(undefined);
    expect(ai.streamCalls, res.body.replace(/\s+/g, ' ')).to.have.length(1);
    return ai.streamCalls[0]!.body as Record<string, unknown>;
  };

  /** What the model is given of that turn's answer. */
  const answersOf = (all: Array<{ content: string }>, turnName: string): string[] =>
    all.map((t) => t.content).filter((content) => content.includes(`${turnName} answered`));

  type PageRow = { messageType: string; content: string; answerHidden?: { reason?: string } };
  /** The questions and answers `user` reads on the chat's page; of the records they can open only the `open` ones. */
  const pageShownTo = async (org: string, user: string, chat: ToldChat, open: string[] = [], limit = 100, page = 1): Promise<PageRow[]> => {
    accessCheckBreakers.reset();
    const ai = new FakeAIBackend();
    ai.install();
    ai.replyWith(/\/chat\/records\/access/, access(open));
    const out: { body?: { conversation?: { messages?: PageRow[] } }; error?: unknown } = {};
    const res = { status: () => res, json: (body: object) => ((out.body = body), res), end: () => res, setHeader: () => res };
    await inOrg(
      org,
      () =>
        behindGuard(realGuards(), 'read', (chat.agentKey ? getAgentConversationById : getConversationById)(appConfig) as never, kindOf(chat))(
          {
            headers: { authorization: 'Bearer token' },
            params: paramsOf(chat),
            body: {},
            query: { page: String(page), limit: String(limit) },
            user: { userId: user, orgId: org, email: 'ann@example.com' },
            context: { requestId: 'req-2' },
          } as never,
          res as never,
          ((error: unknown) => (out.error = error)) as never,
        ),
      user,
    );
    sinon.restore();
    expect(out.error, 'the page').to.equal(undefined);
    // Whom a copied row's note names is the server's alone.
    expect(JSON.stringify(out.body)).to.not.contain('partAuthorId');
    return out.body!.conversation!.messages!;
  };
  /** The answers of that page. */
  const shownTo = async (...of: Parameters<typeof pageShownTo>): Promise<PageRow[]> =>
    (await pageShownTo(...of)).filter((m) => m.messageType === 'bot_response');

  it('a model is given no answer the page leaves out; what the page shows beside is copied rows nobody is known to have said', async () => {
    const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
    const chat = await inOrg(org, () => handedOver(org, bob, ann), ann);
    const names = ['heron', 'osprey', 'redwing', 'lark', 'martin', 'oriole', 'plover', 'curlew', 'wigeon', 'gadwall', 'pintail', 'smew', 'swift', 'dunlin'];
    const among = (rows: Array<{ content: string }>) => names.filter((name) => answersOf(rows, name).length > 0);
    const page = among(await shownTo(org, ann, chat));
    const model = among(await told('follow-up', org, ann, chat));
    expect(model).to.deep.equal(['plover', 'curlew']);
    // The two that name no source and come after the copied one that is not shown aren't shown either.
    expect(page).to.deep.equal(['plover', 'curlew', 'swift']);
  });

  describe('an answer whose label names a record its lists do not', () => {
    const NAMES = ['wren', 'rook', 'dove'];
    const label = (...recordIds: string[]) => ({ complete: true, sources: recordIds.map((recordId) => ({ kind: 'indexed', recordId })) });
    const none = { recordIds: [], complete: true, memories: false };
    const lists = { sourcesRead: { ...none, callsCounted: true }, sourcesGiven: none };
    const reads = (...recordIds: string[]) => ({ sourcesRead: { ...lists.sourcesRead, recordIds }, sourcesGiven: none });
    beforeEach(() => {
      configureHeldSources(undefined, async () => false);
      visibility.configureVisibility({ appConfig: () => appConfig });
    });
    afterEach(() => {
      configureHeldSources(undefined);
      visibility.resetVisibility();
    });

    /** A chat of `bob`'s with these rows; `ann`'s since, when named. */
    const chatWith = (org: string, bob: string, ann: string | undefined, kind: object, [first, ...rest]: NewMessage[]): Promise<ToldChat> =>
      inOrg(org, async () => {
        const chat = await repo.openSession({ orgId: org, userId: bob, initiator: bob, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat', ...kind } as never, first!);
        const rows = await repo.appendMessages(chat._id, org, rest);
        if (ann !== undefined) expect(await repo.transferOwners(org, [chat._id], bob, ann)).to.deep.equal([chat._id]);
        return { chatId: chat._id, lastAnswer: rows.at(-1)!._id, ...('agentKey' in kind && { agentKey: AGENT }) };
      }, bob);
    const turnOf = (bob: string, name: string, answer: object): NewMessage[] =>
      plainTurn(name, { requestedBy: bob, runId: `run-${name}`, ...answer }, { authorUserId: bob });
    /** Three turns of his, the first with `READ` in its label. */
    const rowsOf = (bob: string, listed: boolean): NewMessage[] =>
      NAMES.flatMap((name, i) => turnOf(bob, name, { ...(listed && lists), ...(i === 0 && { label: label(READ) }) }));
    const chatOf = (org: string, bob: string, ann: string | undefined, kind: object, listed: boolean): Promise<ToldChat> =>
      chatWith(org, bob, ann, kind, rowsOf(bob, listed));
    const among = (rows: Array<{ content: string }>) => NAMES.filter((name) => answersOf(rows, name).length > 0);
    /** Those a model is given for `user`'s next question. */
    const given = async (org: string, user: string, chat: ToldChat, open?: string[]): Promise<string[]> => {
      const names = among(await told('follow-up', org, user, chat, open));
      sinon.restore();
      return names;
    };

    for (const [where, kind] of [['a chat', {}], ["an agent's chat", ofAgent]] as const)
      for (const listed of [true, false])
        it(`${where}, ${listed ? 'its lists whole' : 'no lists kept'}: it and what follows go by that record for everyone but their asker, on the page, for a model and in a copy`, async () => {
          const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
          const theirs = await chatOf(org, bob, ann, kind, listed);
          expect(among(await shownTo(org, ann, theirs)), 'page').to.deep.equal([]);
          expect(among(await shownTo(org, ann, theirs, [READ])), 'page, open').to.deep.equal(NAMES);
          // His answers in a copy of hers, as one keeps them.
          const copy = await chatWith(org, ann, undefined, kind, (rowsOf(bob, listed) as unknown as Array<Record<string, unknown>>).map((row) =>
            ({ ...Object.fromEntries(Object.entries(row).filter(([key]) => !['requestedBy', 'authorUserId', 'runId'].includes(key))), copied: true, metadata: { partAuthorId: bob } }) as never));
          expect(among(await shownTo(org, ann, copy)), 'copy').to.deep.equal([]);
          expect(among(await shownTo(org, ann, copy, [READ])), 'copy, open').to.deep.equal(NAMES);
          // A model is given nobody else's words in a chat that was handed over, and in a copy those its page shows.
          expect(await given(org, ann, copy), 'model').to.deep.equal([]);
          // One that lists nothing its run read is never told to it.
          expect(await given(org, ann, copy, [READ]), 'model, open').to.deep.equal(listed ? NAMES : []);
          const own = await chatOf(org, bob, undefined, kind, listed);
          expect(among(await shownTo(org, bob, own)), 'its asker').to.deep.equal(NAMES);
        });

    it('while the labels of its chat cannot be read, an answer is shown to its asker alone', async () => {
      const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
      const theirs = await chatOf(org, bob, ann, {}, true);
      const failed = sinon.stub(repo, 'listLabelledAnswers').rejects(new Error('the store does not answer'));
      const rows = await shownTo(org, ann, theirs, [READ]);
      expect(failed.called).to.equal(true);
      expect(among(rows)).to.deep.equal([]);
      sinon.restore();
      expect(among(await shownTo(org, ann, theirs, [READ])), 'read again').to.deep.equal(NAMES);
      const own = await chatOf(org, bob, undefined, {}, true);
      sinon.stub(repo, 'listLabelledAnswers').rejects(new Error('the store does not answer'));
      expect(among(await shownTo(org, bob, own)), 'its asker').to.deep.equal(NAMES);
      sinon.restore();
    });

    /** The answers in the frame a turn of `user`'s ends with, which carries the whole chat. */
    const framedTo = async (org: string, user: string, chat: ToldChat, open: string[] = []): Promise<PageRow[]> => {
      accessCheckBreakers.reset();
      const ai = new FakeAIBackend();
      ai.install();
      ai.replyWith(/\/chat\/records\/access/, access(open));
      const frame = await inOrg(org, async () =>
        searchUtils.conversationForViewer(appConfig, viewerOf(user, org), (await searchUtils.attachPopulatedCitations(await repo.findById(chat.chatId), [], [], null, user)) as { messages: PageRow[] }), user);
      sinon.restore();
      return frame.messages.filter((m) => m.messageType === 'bot_response');
    };

    it("a turn's frame shows an answer by its label, as the page does", async () => {
      const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
      const chat = await chatOf(org, bob, ann, {}, true);
      for (const stored of ['with versions', 'before versions']) {
        if (stored === 'before versions') await fx.withoutVersions(chat.chatId);
        expect(among(await framedTo(org, ann, chat, [READ])), stored).to.deep.equal(NAMES);
        expect(among(await framedTo(org, ann, chat)), stored).to.deep.equal([]);
      }
    });

    // The answer is written again after its words were read, before its label is.
    for (const [view, shownBy] of [['a page', shownTo], ["a turn's frame", framedTo]] as const)
    for (const versions of [true, false])
    for (const [what, before, after, open] of [
      ['a label that names less', { ...lists, label: label(READ) }, { ...lists, label: label(OWN) }, [OWN]],
      ['no label', { ...lists, label: label(READ) }, lists, [OWN]],
      ['a label that names more', { ...lists, label: label(OWN) }, { ...lists, label: label(READ) }, [OWN, READ]],
    ] as const)
      it(`an answer${versions ? '' : ' from before versions'} remade with ${what} while ${view} is read is unconfirmed there alone, and never for its asker`, async () => {
        const org = fx.newId(), bob = fx.newId(), ann = fx.newId(), eve = fx.newId();
        const chat = await chatWith(org, bob, ann, {}, turnOf(bob, 'wren', before));
        if (!versions) await fx.withoutVersions(chat.chatId);
        const [, remade] = turnOf(bob, 'rook', after);
        const read = repo.listLabelledAnswers.bind(repo);
        let remakes = 0;
        sinon.stub(repo, 'listLabelledAnswers').callsFake(async (...of) => {
          if (remakes++ === 0) expect(await repo.replaceMessage(chat.lastAnswer, org, remade!)).to.not.equal(null);
          return read(...of);
        });
        const during = await shownBy(org, ann, chat, [...open]);
        expect(during.map((row) => row.answerHidden?.reason), 'that time').to.deep.equal(['access_check_unavailable']);
        expect(JSON.stringify(during)).to.not.include('answered');
        sinon.restore();
        expect(among(await shownBy(org, ann, chat, [...open])), 'the next time').to.deep.equal(['rook']);
        expect(among(await shownBy(org, ann, chat)), 'nothing open').to.deep.equal(what === 'no label' ? ['rook'] : []);
        const own = await chatWith(org, eve, undefined, {}, turnOf(eve, 'wren', before));
        if (!versions) await fx.withoutVersions(own.chatId);
        const [, theirs] = turnOf(eve, 'rook', after);
        const stub = sinon.stub(repo, 'listLabelledAnswers').callsFake(async (...of) => {
          await repo.replaceMessage(own.lastAnswer, org, theirs!);
          return read(...of);
        });
        expect(among(await shownBy(org, eve, own)), 'its asker').to.deep.equal(['wren']);
        stub.restore();
        sinon.restore();
      });

    for (const [view, shownBy] of [['a page', shownTo], ["a turn's frame", framedTo]] as const)
    for (const versions of [true, false])
      it(`an answer${versions ? '' : ' from before versions'} removed while ${view} is read is unconfirmed there`, async () => {
        const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
        const chat = await chatWith(org, bob, ann, {}, turnOf(bob, 'wren', { ...lists, label: label(READ) }));
        if (!versions) await fx.withoutVersions(chat.chatId);
        const read = repo.listLabelledAnswers.bind(repo);
        let removed = 0;
        sinon.stub(repo, 'listLabelledAnswers').callsFake(async (...of) => {
          const count = await repo.deleteMessages([chat.lastAnswer], org, undefined, chat.chatId);
          removed += count;
          return read(...of);
        });
        const during = await shownBy(org, ann, chat, [OWN]);
        expect(removed).to.equal(1);
        expect(during.map((row) => row.answerHidden?.reason), 'that time').to.deep.equal(['access_check_unavailable']);
        expect(JSON.stringify(during)).to.not.include('answered');
        sinon.restore();
        expect(await shownBy(org, ann, chat, [OWN]), 'the next time').to.deep.equal([]);
      });

    // A frame's rows don't say their place in the chat, so it is looked up.
    for (const versions of [true, false])
      it(`an answer${versions ? '' : ' from before versions'} removed before a turn's frame looks up its place is unconfirmed there, and never for its asker`, async () => {
        const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
        const read = repo.listMessageLabels.bind(repo);
        const framedWhileRemoved = async (user: string, owner?: string) => {
          const chat = await chatWith(org, bob, owner, {}, turnOf(bob, 'wren', { ...lists, label: label(READ) }));
          if (!versions) await fx.withoutVersions(chat.chatId);
          let removed = 0;
          sinon.stub(repo, 'listMessageLabels').callsFake(async (...of) => {
            // Two look-ups may run at once: the first to end removes it, and neither finds it.
            const count = of[1].includes(chat.lastAnswer) ? await repo.deleteMessages([chat.lastAnswer], org, undefined, chat.chatId) : 0;
            removed += count;
            return read(...of);
          });
          const labels = sinon.spy(repo, 'listLabelledAnswers');
          const rows = await framedTo(org, user, chat, [OWN]);
          const labelReads = labels.callCount;
          sinon.restore();
          return { rows, removed, labelReads, next: await framedTo(org, user, chat, [OWN]) };
        };
        const { rows, removed, labelReads, next } = await framedWhileRemoved(ann, ann);
        expect(removed, 'its place was looked up').to.equal(1);
        expect(labelReads, 'with no place, no label is read for it').to.equal(0);
        expect(rows.map((row) => row.answerHidden?.reason), 'that time').to.deep.equal(['access_check_unavailable']);
        expect(JSON.stringify(rows)).to.not.include('answered');
        expect(next, 'the next time').to.deep.equal([]);
        // His own answer may need no look-up, so it may still be stored.
        const own = await framedWhileRemoved(bob);
        expect(among(own.rows), 'its asker').to.deep.equal(['wren']);
        expect(among(own.next), 'its asker, the next time').to.deep.equal(own.removed === 0 ? ['wren'] : []);
      });

    // Its asker lets others read an answer as it is, of which they can't open the source.
    for (const [whom, agents] of [["the agent's users", [AGENT]], ['everyone', undefined]] as const)
      for (const [names, answer] of [
        ['nothing', lists],
        ['its source beside its list', { ...reads(READ), label: label(READ) }],
        ['its source alone', { ...lists, label: label(READ) }],
      ] as const)
        it(`an answer shared with ${whom}, whose label names ${names}, is shown to whom the share covers and to no one else`, async () => {
          const org = fx.newId(), bob = fx.newId(), eve = fx.newId(), dan = fx.newId();
          visibility.configureVisibility({
            appConfig: () => appConfig, labelRule: async () => true, switchAt: async () => Date.now() - 86_400_000,
            canUseAgent: async (who, key) => key === AGENT && who.userId !== dan,
            sharedText: (text) => text,
          });
          const direct = { records: [READ], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] };
          const [asked, answered] = turnOf(bob, 'wren', { ...answer, parts: [{ type: 'text', content: 'wren answered' }], provenance: { v: 5, direct, parents: [], complete: true, tagset: 1, pub: false } });
          const kept = agents && { agentUsersOnly: [...agents] };
          const chat = await chatWith(org, bob, undefined, {}, [{ ...asked!, ...kept } as NewMessage, { ...answered!, ...kept } as NewMessage]);
          // Where the store keeps whose users alone a row is for, anyone else is not told it is there.
          const stored = (await inOrg(org, () => repo.listMessageLabels(org, [chat.lastAnswer]), bob)).get(chat.lastAnswer);
          const isKept = stored?.agentUsersOnly !== undefined;
          await inOrg(org, () => repo.setSharing({ kind: 'chat' }, chat.chatId, { isShared: true, sharedWith: [eve, dan].map((userId) => ({ userId, accessLevel: 'read' as const })), orgId: org }), bob);
          const shownIn = async (user: string, open: string[] = []) => (await shownTo(org, user, chat, open)).map((row) => row.answerHidden?.reason ?? row.content);
          const whole = ['wren answered'];
          expect(await shownIn(eve), 'can not open its source').to.deep.equal(['no_access']);
          expect(await shownIn(eve, [READ]), 'can').to.deep.equal(whole);
          expect(await shownIn(dan, [READ]), 'can, but not use the agent').to.deep.equal(isKept ? [] : whole);
          const { labelVer } = (await inOrg(org, () => repo.listMessages(chat.chatId, { orgId: org }), bob)).at(-1)!.dto as { labelVer: string };
          const consent = { by: bob, at: new Date(), ver: labelVer, scope: 'everyone' as const, ...(agents && { agents: [...agents] }) };
          await inOrg(org, () => repo.setAnswerConsent({ orgId: org, sessionId: chat.chatId, messageId: chat.lastAnswer }, { labelVer, expected: null, consent, covers: 'everyone' }), bob);
          expect(await shownIn(eve), 'shared').to.deep.equal(whole);
          expect(await shownIn(dan), 'shared, but can not use the agent').to.deep.equal(isKept ? [] : agents ? ['no_access'] : whole);
          expect(await shownIn(bob, [READ]), 'its asker').to.deep.equal(whole);
          expect(await shownIn(bob), 'its asker, who can not open its source').to.deep.equal(names === 'its source beside its list' ? ['no_longer_accessible'] : whole);
        });

    it('one stored before its version was goes by its label as any other', async () => {
      const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
      const chat = await chatOf(org, bob, ann, {}, true);
      await fx.withoutVersions(chat.chatId);
      const rows = (await inOrg(org, () => repo.listMessages(chat.chatId, { orgId: org }), bob)).map(({ dto }) => dto as { labelVer?: string });
      expect(rows.map((row) => row.labelVer)).to.deep.equal(rows.map(() => undefined));
      expect(among(await shownTo(org, ann, chat, [READ]))).to.deep.equal(NAMES);
      expect(among(await shownTo(org, ann, chat))).to.deep.equal([]);
    });

    it('an answer with no whole label rests on what an earlier one off the page names, read or not', async () => {
      const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
      const chat = await chatWith(org, bob, ann, {}, [
        ...turnOf(bob, 'wren', { ...lists, label: label(READ) }),
        ...turnOf(bob, 'rook', { ...lists, label: label(OWN) }),
        ...turnOf(bob, 'dove', lists),
      ]);
      const last = async (open: string[]) => among((await pageShownTo(org, ann, chat, open, 2, 1)).filter((m) => m.messageType === 'bot_response'));
      expect(await last([OWN, READ])).to.deep.equal(['dove']);
      expect(await last([OWN]), 'the first one closed').to.deep.equal([]);
      expect(await last([READ]), 'the one between closed').to.deep.equal([]);
      expect(among(await shownTo(org, ann, chat, [OWN])), 'whole page').to.deep.equal(['rook']);
    });

    for (const [what, first, later] of [
      ['whose lists name it, with its own label', { ...reads(READ), label: label(READ) }, { ...reads(OWN), label: label(OWN) }],
      ['whose lists name it, with no label', { ...reads(READ), label: label(READ) }, reads(OWN)],
      ['whose label alone names it, with its own label', { ...lists, label: label(READ) }, { ...reads(OWN), label: label(OWN) }],
    ] as const)
      it(`an answer that was not given the one before it, ${what}, goes by its own sources`, async () => {
        const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
        const chat = await chatWith(org, bob, ann, {}, [...turnOf(bob, 'wren', first), ...turnOf(bob, 'rook', later)]);
        expect(among(await shownTo(org, ann, chat, [OWN]))).to.deep.equal(['rook']);
        expect(among(await shownTo(org, ann, chat, [READ]))).to.deep.equal(['wren']);
        expect(among(await shownTo(org, ann, chat, [READ, OWN]))).to.deep.equal(['wren', 'rook']);
      });

    /** The Compare branch `user` makes of the whole chat, of the records only the `open` ones theirs to open. */
    const branched = async (org: string, user: string, chat: ToldChat, open: string[]): Promise<ToldChat> => {
      const [question] = await inOrg(org, () => repo.appendMessages(chat.chatId, org, [{ ...plainTurn('compared')[0]!, authorUserId: user } as NewMessage]), user);
      accessCheckBreakers.reset();
      const ai = new FakeAIBackend();
      ai.install();
      ai.replyWith(/\/chat\/records\/access/, access(open));
      const source = await inOrg(org, () => repo.findById(chat.chatId), user);
      const { conversation } = await inOrg(org, () => createCompareBranch(source!, question! as never, user, org, undefined, repo), user);
      sinon.restore();
      return { ...chat, chatId: conversation._id };
    };
    // Its lists say it read the one record, its label another too.
    const more = { ...reads(OWN), label: label(OWN, READ) };
    const stored = async (org: string, user: string, chat: ToldChat): Promise<string[]> =>
      among((await inOrg(org, () => repo.listMessages(chat.chatId, { orgId: org }), user)).map(({ dto }) => dto as { content: string }));

    // Continuing privately leaves such an answer behind, whatever its reader can open.
    it("Compare takes another person's answer only while every record its label names can be opened, and the copy follows them too", async () => {
      const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
      const theirs = () => chatWith(org, bob, ann, {}, turnOf(bob, 'wren', more));
      const without = await branched(org, ann, await theirs(), [OWN]);
      expect(await stored(org, ann, without), 'not open').to.deep.equal([]);
      expect(await given(org, ann, without, [OWN, READ]), 'a model, not open').to.deep.equal([]);
      const made = await branched(org, ann, await theirs(), [OWN, READ]);
      const [row] = (await inOrg(org, () => repo.listMessages(made.chatId, { orgId: org, withLabels: true }), ann)).map(({ dto }) => dto).filter(({ content }) => content === 'wren answered');
      expect(row, 'open').to.deep.include({ label: more.label, sourcesRead: more.sourcesRead }).and.have.property('sourcesGiven');
      expect(among(await shownTo(org, ann, made, [OWN, READ]))).to.deep.equal(['wren']);
      expect(await given(org, ann, made, [OWN, READ]), 'a model').to.deep.equal(['wren']);
      expect(among(await shownTo(org, ann, made, [OWN])), 'closed since').to.deep.equal([]);
      expect(await given(org, ann, made, [OWN]), 'a model, closed since').to.deep.equal([]);
    });

    for (const [how, copy] of [
      ['Compare makes', (org: string, bob: string, chat: ToldChat) => branched(org, bob, chat, [])],
      ['continuing privately makes', (org: string, bob: string, chat: ToldChat) => copied(org, bob, chat)],
      ['continuing from a message makes', async (org: string, bob: string, chat: ToldChat) => {
        const [question] = await inOrg(org, () => repo.appendMessages(chat.chatId, org, turnOf(bob, 'rook', lists)), bob);
        expect(question).to.not.equal(undefined);
        return copied(org, bob, chat);
      }],
    ] as const)
      it(`the copy ${how} of one's own answer follows every record its label names, for whoever it is shared with next`, async () => {
        const org = fx.newId(), bob = fx.newId(), eve = fx.newId();
        const made = await copy(org, bob, await chatWith(org, bob, undefined, {}, turnOf(bob, 'wren', more)));
        await inOrg(org, () => repo.setSharing({ kind: 'chat' }, made.chatId, { isShared: true, sharedWith: [{ userId: eve, accessLevel: 'read' }], orgId: org }), bob);
        expect(among(await shownTo(org, eve, made, [OWN])), 'one of them closed').to.deep.equal([]);
        expect(among(await shownTo(org, eve, made, [OWN, READ])), 'both open').to.deep.equal(['wren']);
        expect(among(await shownTo(org, bob, made, [OWN])), 'its asker').to.deep.equal(['wren']);
      });

    // What the asker, and a reader who could open the record too, see: while it is there, once it is deleted, and once what
    // was made from it is removed. A `removed` answer is an empty one.
    for (const [what, cites, fields, asker, reader] of [
      ['its label alone names', undefined, { ...lists, label: label(READ) }, ['shown', 'shown', 'shown'], ['shown', 'no_access', 'no_access']],
      ['its run read', undefined, { ...reads(READ), label: label(READ) }, ['shown', 'deleted', 'removed'], ['shown', 'no_access', 'removed']],
      ['its run read, beside another it cites,', OWN, { ...reads(READ, OWN), label: label(READ, OWN) }, ['shown', 'shown', 'removed'], ['shown', 'no_access', 'removed']],
      [
        'an earlier answer it was given used', undefined, { ...lists, sourcesGiven: { ...none, recordIds: [READ] }, label: label(READ) },
        ['shown', 'no_longer_accessible', 'no_longer_accessible'], ['shown', 'no_access', 'no_access'],
      ],
      ['it cites', READ, { ...reads(READ), label: label(READ) }, ['shown', 'deleted', 'removed'], ['shown', 'no_access', 'removed']],
    ] as const)
      it(`an answer after a record ${what} is deleted, on the page of who asked and of a reader`, async () => {
        const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
        const chatFor = async (to?: string): Promise<ToldChat> => {
          const [, citing] = cites === undefined ? [] : await turn(org, 'wren', cites, true);
          return chatWith(org, bob, to, {}, [
            ...turnOf(bob, 'wren', { ...fields, ...(citing && { citations: (citing as { citations?: unknown }).citations }) }),
            // One that has nothing to do with the record stays, whatever happens to it.
            ...turnOf(bob, 'dove', { ...reads(OWN), label: label(OWN) }),
          ]);
        };
        const own = await inOrg(org, () => chatFor(), bob);
        const theirs = await inOrg(org, () => chatFor(ann), bob);
        const seenBy = async (user: string, chat: ToldChat): Promise<string> => {
          const [first, other] = await shownTo(org, user, chat, deleted.length > 0 ? [OWN] : [OWN, READ]);
          expect(other?.content, 'the other answer').to.equal('dove answered');
          if (first!.content === 'wren answered') return 'shown';
          expect(JSON.stringify(first)).to.not.include('wren answered');
          return first!.answerHidden?.reason ?? (first!.content === '' ? 'removed' : first!.content);
        };
        const seen: Array<[string, string]> = [];
        const look = async () => seen.push([await seenBy(bob, own), await seenBy(ann, theirs)]);
        await look();
        deleted = [READ];
        await look();
        await inOrg(org, async () => {
          await repo.redactRecordText(org, [READ]);
          await repo.finishRedaction(org, [READ]);
        }, bob);
        await look();
        expect(seen.map(([first]) => first), 'its asker').to.deep.equal(asker);
        expect(seen.map(([, second]) => second), 'a reader').to.deep.equal(reader);
      });

    describe('after an answer a deleted record emptied', () => {
      const older = { sourcesRead: { ...none, callsCounted: true }, sourcesGiven: { ...none, readCut: true, olderText: true } };
      /**
       * `wren` cites the record; `rook` came after it, and says of what it was given what its kind says; `dove` lists all it was
       * given, and nothing of theirs. Per state, whom of these the asker, a reader with the record and one
       * without it are shown. `most`: no rule may show more than these once the record is removed; the asker sees exactly these.
       */
      const KINDS: Record<string, { wren: object; rook: object; cites?: true; there: string[]; deleted: string[]; most: string[]; removed: string[] }> = {
        'says nothing, as the first': {
          wren: {}, rook: {},
          there: ['wren rook dove', 'wren rook dove', ''], deleted: ['dove', '', ''], most: ['rook dove', 'rook dove', 'rook dove'], removed: ['rook dove', '', ''],
        },
        'was given the text of older ones': {
          wren: reads(READ), rook: older,
          there: ['wren rook dove', 'wren rook dove', ''], deleted: ['rook dove', '', ''], most: ['rook dove', 'rook dove', 'rook dove'], removed: ['rook dove', '', ''],
        },
        'lists that it was given that record': {
          wren: reads(READ), rook: { ...lists, sourcesGiven: { ...none, recordIds: [READ] } },
          there: ['wren rook dove', 'wren rook dove', 'dove'], deleted: ['dove', 'dove', 'dove'], most: ['dove', 'dove', 'dove'], removed: ['dove', 'dove', 'dove'],
        },
        'lists all it was given, and not that record': {
          wren: reads(READ), rook: lists,
          there: ['wren rook dove', 'wren rook dove', 'rook dove'], deleted: ['rook dove', 'rook dove', 'rook dove'],
          most: ['rook dove', 'rook dove', 'rook dove'], removed: ['rook dove', 'rook dove', 'rook dove'],
        },
        'is emptied too': {
          wren: {}, rook: {}, cites: true,
          there: ['wren rook dove', 'wren rook dove', ''], deleted: ['dove', '', ''], most: ['dove', 'dove', 'dove'], removed: ['dove', 'dove', 'dove'],
        },
      };
      const citing = (org: string, bob: string): Promise<object> =>
        inOrg(org, async () => ({ citations: ((await turn(org, 'wren', READ, true))[1] as { citations?: unknown }).citations }), bob);
      /** Three turns of `bob`'s. */
      const threeTurns = async (org: string, bob: string, kind: string): Promise<NewMessage[]> => {
        const { wren, rook, cites } = KINDS[kind]!;
        return [
          ...turnOf(bob, 'wren', { ...wren, ...(await citing(org, bob)) }),
          ...turnOf(bob, 'rook', { ...rook, ...(cites && (await citing(org, bob))) }),
          ...turnOf(bob, 'dove', lists),
        ];
      };
      /** A chat of `bob`'s that `ann` may read. */
      const sharedChat = async (org: string, bob: string, ann: string, kind: string): Promise<ToldChat> => {
        const chat = await chatWith(org, bob, undefined, {}, await threeTurns(org, bob, kind));
        await shareWith(org, bob, ann, chat);
        return chat;
      };
      const shareWith = (org: string, bob: string, ann: string, chat: ToldChat): Promise<unknown> =>
        inOrg(org, () => repo.setSharing({ kind: 'chat' }, chat.chatId, { isShared: true, sharedWith: [{ userId: ann, accessLevel: 'read' }], orgId: org } as never), bob);
      const remove = (org: string, user: string): Promise<unknown> => {
        deleted = [READ];
        return inOrg(org, async () => {
          await repo.redactRecordText(org, [READ]);
          await repo.finishRedaction(org, [READ]);
        }, user);
      };
      const seen = async (org: string, bob: string, ann: string, chat: ToldChat, limit?: number): Promise<string[]> => {
        const open = deleted.length > 0 ? [OWN] : [OWN, READ];
        const names: string[] = [];
        for (const [user, opens] of [[bob, open], [ann, open], [ann, [OWN]]] as const)
          names.push(among(await shownTo(org, user, chat, [...opens], limit)).join(' '));
        return names;
      };

      for (const [kind, { there, deleted: gone, most, removed }] of Object.entries(KINDS))
        it(`one that ${kind}: as shown while the record is there, once it is deleted and once it is removed`, async () => {
          const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
          const chat = await sharedChat(org, bob, ann, kind);
          expect(await seen(org, bob, ann, chat), 'there').to.deep.equal(there);
          deleted = [READ];
          expect(await seen(org, bob, ann, chat), 'deleted').to.deep.equal(gone);
          // Its removal is asked for and not finished: as deleted, not as removed.
          await inOrg(org, () => repo.redactRecordText(org, [READ]), bob);
          const [asker, ...readers] = await seen(org, bob, ann, chat);
          expect(readers, 'being removed').to.deep.equal(gone.slice(1));
          expect([gone[0], removed[0]], 'its asker, being removed').to.include(asker);
          await remove(org, bob);
          const now = await seen(org, bob, ann, chat);
          now.forEach((names, i) => expect(most[i]!.split(' '), 'no more than these').to.include.members(names.split(' ').filter(Boolean)));
          expect(now[0], 'the asker keeps what they had').to.equal(most[0]);
          expect(now, 'removed').to.deep.equal(removed);
        });

      /**
       * A chat of `owner`'s with these turns of `bob`'s and a last one of its owner's. With another owner it is one handed over
       * before chats kept that: the rows alone say whose they are, so a model is given them as the page shows them.
       */
      const askedNext = async (org: string, owner: string, turns: NewMessage[]): Promise<ToldChat> =>
        chatWith(org, owner, undefined, {}, [...turns, ...plainTurn('the last', { requestedBy: owner, ...lists }, { authorUserId: owner })]);

      for (const [kind, { removed }] of Object.entries(KINDS))
        for (const how of ASKS)
          it(`one that ${kind}: a model is given no more than the page shows whoever asks, ${how}`, async () => {
            for (const isAsker of [false, true]) {
              deleted = [];
              const org = fx.newId(), bob = fx.newId(), owner = isAsker ? bob : fx.newId();
              const chat = await askedNext(org, owner, await threeTurns(org, bob, kind));
              await remove(org, owner);
              const shown = removed[isAsker ? 0 : 1]!;
              expect(among(await shownTo(org, owner, chat, [OWN])).join(' '), 'the page').to.equal(shown);
              const model = among(await told(how, org, owner, chat, [OWN])).join(' ');
              sinon.restore();
              // Someone else's answer the history leaves out for its source takes along every later one of theirs.
              const isCut = !isAsker && kind === 'lists that it was given that record';
              expect(model, isAsker ? 'its asker' : 'someone else').to.equal(isCut ? '' : shown);
            }
          });

      for (const how of ASKS)
        it(`none emptied, after a question of someone else that came with what a thread says: a model is not given a later answer without a list, ${how}`, async () => {
          for (const [asked, isAnswered, shown] of [
            ['wren asked', false, ['rook']],
            [formatUntrustedThreadContextQuery('wren asked', ['Bob: threadonly']), false, []],
            [formatUntrustedThreadContextQuery('wren asked', ['Bob: threadonly']), true, []],
          ] as const) {
            const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
            const first = { ...question(asked), authorUserId: bob } as NewMessage;
            const chat = await askedNext(org, ann, [first, ...(isAnswered ? [turnOf(bob, 'wren', {})[1]!] : []), ...turnOf(bob, 'rook', {})]);
            const which = `${shown.length > 0 ? 'no thread' : 'a thread'}, ${isAnswered ? 'answered' : 'not answered'}`;
            expect(among(await shownTo(org, ann, chat, [OWN])), `the page, ${which}`).to.deep.equal(shown);
            const model = among(await told(how, org, ann, chat, [OWN]));
            sinon.restore();
            expect(model, which).to.deep.equal(shown);
          }
        });

      for (const kind of ['says nothing, as the first', 'was given the text of older ones']) {
        it(`one that ${kind}: on a page that starts after the emptied one`, async () => {
          const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
          const chat = await sharedChat(org, bob, ann, kind);
          await remove(org, bob);
          expect(await seen(org, bob, ann, chat, 4)).to.deep.equal(KINDS[kind]!.removed);
        });

        it(`one that ${kind}: in a copy of the chat its asker makes and shares`, async () => {
          const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
          const chat = await sharedChat(org, bob, ann, kind);
          await remove(org, bob);
          const copy = await copied(org, bob, chat);
          await shareWith(org, bob, ann, copy);
          const rows = await inOrg(org, () => repo.listMessages(copy.chatId, { orgId: org }), bob);
          expect(rows[1]!.dto).to.include({ content: '', sourceRemoved: true });
          // The copy asks for the record's removal once more: as while it is being removed, until that is through.
          expect(await seen(org, bob, ann, copy), 'just copied').to.deep.equal(KINDS[kind]!.deleted);
          await remove(org, bob);
          expect(await seen(org, bob, ann, copy)).to.deep.equal(KINDS[kind]!.removed);
        });

        it(`one that ${kind}: where the emptied one was generated again before`, async () => {
          const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
          const chat = await sharedChat(org, bob, ann, kind);
          await inOrg(org, async () => {
            const [, first] = await repo.listMessages(chat.chatId, { orgId: org });
            const [, again] = turnOf(bob, 'wren', { ...KINDS[kind]!.wren, citations: ((await turn(org, 'wren', READ, true))[1] as { citations?: unknown }).citations });
            expect(await repo.replaceMessage(first!.dto._id, org, again!)).to.not.equal(null);
          }, bob);
          await remove(org, bob);
          expect(await seen(org, bob, ann, chat)).to.deep.equal(KINDS[kind]!.removed);
        });

        it(`one that ${kind}: in what Compare copies for the chat's owner, who did not ask it`, async () => {
          const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
          const [, citing] = await inOrg(org, () => turn(org, 'wren', READ, true), bob);
          const { wren, rook } = KINDS[kind]!;
          const chat = await chatWith(org, ann, undefined, {}, [
            ...turnOf(ann, 'heron', lists),
            ...[...turnOf(bob, 'wren', { ...wren, citations: (citing as { citations?: unknown }).citations }), ...turnOf(bob, 'rook', rook)].map((row) => ({ ...row, senderId: bob }) as NewMessage),
          ]);
          await remove(org, bob);
          const ai = new FakeAIBackend();
          ai.install();
          ai.replyWith(/\/chat\/records\/access/, access([OWN]));
          const rows = await inOrg(org, async () => {
            const session = await repo.findHarnessSession(chat.chatId, org);
            const stored = await repo.listMessages(chat.chatId, { orgId: org, withLabels: true, withCitations: true });
            return compareRowsFor(session!.session, stored, ann, { userId: ann, orgId: org });
          }, ann);
          const answers = rows.map(({ dto }) => dto as unknown as { messageType: string; content: string; foreignTurn?: boolean }).filter((dto) => dto.messageType === 'bot_response');
          expect(answers[0]!.content).to.equal('heron answered');
          expect(JSON.stringify(answers)).to.not.include('rook answered');
          expect(answers[2]!.foreignTurn, 'it stands in its place').to.equal(true);
        });
      }

      for (const when of ['before', 'after'] as const)
        it(`a shared copy that leaves out an answer, made ${when} its record is removed: what was given its text stays with whoever made the copy`, async () => {
          const org = fx.newId(), bob = fx.newId(), ann = fx.newId(), carol = fx.newId();
          const chat = await chatWith(org, ann, undefined, {}, [
            ...turnOf(bob, 'wren', { ...reads(READ), ...(await citing(org, bob)) }), ...turnOf(ann, 'rook', older), ...turnOf(ann, 'dove', lists),
          ]);
          await shareWith(org, ann, carol, chat);
          // Whoever a chat is shared with asks nothing in it: what a model would be told for them, by what a turn asks.
          const toldFor = async (user: string, of: ToldChat, open: string[]): Promise<string> => {
            accessCheckBreakers.reset();
            const ai = new FakeAIBackend();
            ai.install();
            ai.replyWith(/\/chat\/records\/access/, access(open));
            const history = await inOrg(org, async () => {
              const { session } = (await repo.findHarnessSession(of.chatId, org))!;
              const rows = await repo.listMessages(of.chatId, { orgId: org, withLabels: true, withCitations: true, withSenders: true });
              return historyForSender({ appConfig } as never, { conversation: { ...session, orgId: org }, run: { requestedBy: user } } as never, rows.map(({ dto }) => dto) as never[]);
            }, user);
            sinon.restore();
            return among(history as unknown as Array<{ content: string }>).join(' ');
          };
          /** What the copy's maker and a reader are shown and a model is told for them; `whole`: the chat, to one who can open every file. */
          const agree = async (copy: ToldChat, open: string[], whole: string, state: string): Promise<void> => {
            for (const [where, of, theirs] of [['the chat', chat, whole], ['the copy', copy, 'rook dove']] as const) {
              expect(among(await shownTo(org, ann, of, open)).join(' '), `${state}, ${where}, its owner`).to.equal(theirs);
              expect((await given(org, ann, of, open)).join(' '), `${state}, ${where}, a model for its owner`).to.equal(theirs);
            }
            for (const [where, of, everyFile] of [['the chat', chat, whole === 'wren rook dove' ? whole : ''], ['the copy', copy, '']] as const)
              for (const [who, opens, theirs] of [['a reader', [OWN], ''], ['a reader with every file', [OWN, READ], everyFile]] as const) {
                expect(among(await shownTo(org, carol, of, [...opens])).join(' '), `${state}, ${where}, ${who}`).to.equal(theirs);
                expect(await toldFor(carol, of, [...opens]), `${state}, ${where}, a model for ${who}`).to.equal(theirs);
              }
          };
          if (when === 'after') await remove(org, ann);
          const copy = await copied(org, ann, chat);
          await shareWith(org, ann, carol, copy);
          if (when === 'before') {
            await agree(copy, [OWN, READ], 'wren rook dove', 'there');
            deleted = [READ];
            await agree(copy, [OWN], 'rook dove', 'deleted');
            await remove(org, ann);
          }
          await agree(copy, [OWN], 'rook dove', 'removed');
        });

      it('a shared copy that leaves nothing out is read as the chat is', async () => {
        const kind = 'was given the text of older ones';
        const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
        const copy = await copied(org, bob, await sharedChat(org, bob, ann, kind));
        await shareWith(org, bob, ann, copy);
        const rows = await inOrg(org, () => repo.listMessages(copy.chatId, { orgId: org }), bob);
        expect(rows[3]!.dto.sourcesGiven).to.include({ olderText: true });
        expect(await seen(org, bob, ann, copy)).to.deep.equal(KINDS[kind]!.there);
      });
    });

    it('a copy made once that record is removed holds no tool result of it', async () => {
      const org = fx.newId(), bob = fx.newId();
      const parts = [{ type: 'tool_call', toolCallId: 't1', toolName: 'knowledgegraph__search', args: '{}', resultPreview: 'the tool found this', status: 'completed' }];
      const chat = await inOrg(org, async () => {
        const [, citing] = await turn(org, 'rook', READ, true);
        return chatWith(org, bob, undefined, {}, [
          ...turnOf(bob, 'wren', { ...lists, label: label(READ), parts }),
          ...turnOf(bob, 'rook', { ...reads(READ), citations: (citing as { citations?: unknown }).citations }),
          ...turnOf(bob, 'dove', { ...lists, label: label(OWN), parts }),
        ]);
      }, bob);
      await inOrg(org, () => repo.redactRecordText(org, [READ]), bob);
      const copy = await copied(org, bob, chat);
      const rows = (await inOrg(org, () => repo.listMessages(copy.chatId, { orgId: org }), bob)).map(({ dto }) => dto);
      expect(rows.filter((row) => JSON.stringify(row).includes('the tool found this')).map((row) => row.content)).to.deep.equal(['dove answered']);
    });
  });

  describe("another person's answer copied into one's own chat", () => {
    let org: string, bob: string, ann: string, chat: ToldChat;
    const NAMES = ['dunnock', 'siskin', 'plover', 'linnet', 'redpoll'];
    beforeEach(async () => {
      [org, bob, ann] = [fx.newId(), fx.newId(), fx.newId()];
      chat = await inOrg(org, async () => {
        const copy = async (name: string, said: string, lists: object): Promise<NewMessage[]> => {
          const [, citing] = await turn(org, name, CITED, true);
          return plainTurn(name, { citations: (citing as { citations?: unknown }).citations, ...lists })
            .map((row) => ({ ...row, copied: true, metadata: { partAuthorId: said } }) as NewMessage);
        };
        const lists = { sourcesRead: { recordIds: [CITED, READ], complete: true, memories: false }, sourcesGiven: { recordIds: [], complete: true, memories: false } };
        const cited = { recordIds: [CITED], complete: true, memories: false };
        const [first, ...rest] = [
          // One of his without a list: judged by what it cites.
          ...(await copy('dunnock', bob, {})),
          // His and hers, which list all.
          ...(await copy('siskin', bob, lists)),
          ...(await copy('plover', ann, lists)),
          // Hers, given more than could be kept, and one of his that doesn't say what it was given: shown while his before them is.
          ...(await copy('linnet', ann, { sourcesRead: cited, sourcesGiven: { recordIds: [], readCut: true, tooMany: true, complete: false } })),
          ...(await copy('redpoll', bob, { sourcesRead: cited })),
        ];
        const opened = await repo.openSession({ orgId: org, userId: ann, initiator: ann, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat' } as never, first!);
        await repo.appendMessages(opened._id, org, rest);
        return { chatId: opened._id, lastAnswer: '' };
      }, ann);
    });
    afterEach(() => visibility.resetVisibility());
    /** `read` with only the `open` records hers to open. */
    const reading = async <T>(open: string[], read: () => Promise<T>): Promise<T> => {
      accessCheckBreakers.reset();
      const ai = new FakeAIBackend();
      ai.install();
      ai.replyWith(/\/chat\/records\/access/, access(open));
      try {
        return await inOrg(org, read, ann);
      } finally {
        sinon.restore();
      }
    };
    const shownOn: Record<string, (open: string[]) => Promise<string[]>> = {
      'the page': async (open) => {
        const rows = await shownTo(org, ann, chat, open);
        sinon.restore();
        expect(JSON.stringify(rows)).to.not.include(bob);
        return NAMES.filter((name) => answersOf(rows, name).length > 0);
      },
      "a turn's frame": async (open) => {
        const frame = await reading(open, async () =>
          searchUtils.conversationForViewer(appConfig, viewerOf(ann, org), (await searchUtils.attachPopulatedCitations(await repo.findById(chat.chatId), [], [], null, ann)) as never));
        expect(JSON.stringify(frame)).to.not.include(bob);
        return NAMES.filter((name) => answersOf((frame as { messages: Array<{ content: string }> }).messages, name).length > 0);
      },
      'the search': async (open) => {
        visibility.configureVisibility({ appConfig: () => appConfig });
        const rows = await inOrg(org, () => repo.listMessages(chat.chatId, { orgId: org }), ann);
        const out: string[] = [];
        for (const name of NAMES) {
          const { dto } = rows.find((row) => row.dto.content === `${name} answered`)!;
          const at = { _id: dto._id, sessionId: chat.chatId, seq: dto.seq as number };
          if ((await reading(open, () => chatsShowingWords({ orgId: org, userId: ann }, `${name} answered`, [at]))).length > 0) out.push(name);
        }
        return out;
      },
    };
    for (const [where, shown] of Object.entries(shownOn))
      it(`${where}: stays while everything its run read can be opened, and one's own while what it cites can`, async () => {
        expect(await shown([CITED, READ]), 'both open').to.deep.equal(NAMES);
        expect(await shown([CITED]), 'only the cited one open').to.deep.equal(['dunnock', 'plover']);
        expect(await shown([READ]), 'only the other one open').to.deep.equal([]);
      });
  });

  // The copy is written in one transaction, which a MongoDB without a replica set does not have.
  if (fx.transactional) describe('a private copy of a chat with a reply to a question card', () => {
    const PICKS = 'User selections:\n1. "Lead with 4.2M?" \u2192 Yes, 4.2M';
    const WITHHELD = visibility.CARD_PICKS_WITHHELD;
    /** Ann's chat, open to Bob: she answers a card, and the answer after it is labelled with the record its run read. */
    const cardChat = async (org: string, ann: string, bob: string, reply = PICKS, last: object = {}): Promise<ToldChat> => {
      const sharing = { isShared: true, sharedWith: [{ userId: bob, accessLevel: 'write' }] };
      const chat = await repo.openSession(
        { orgId: org, userId: ann, initiator: ann, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat', ...sharing } as never,
        { ...question('budget?'), authorUserId: ann } as never,
      );
      await repo.setSharing({ kind: 'chat' }, chat._id, sharing as never);
      const at = { createdAt: new Date(), updatedAt: new Date() };
      const read = (runId: string) => ({
        ...at,
        requestedBy: ann,
        senderId: ann,
        runId,
        label: { complete: true, sources: [{ kind: 'indexed', recordId: READ }] },
        sourcesRead: { recordIds: [READ], complete: true, memories: false },
        sourcesGiven: { recordIds: [READ], complete: true, memories: false },
      });
      const rows = await repo.appendMessages(chat._id, org, [
        { messageType: 'bot_response', content: 'Before I go on:', ...read('run-1') },
        { ...question(reply), authorUserId: ann, senderId: ann, runId: 'run-2' },
        { messageType: 'bot_response', content: 'plover answered', ...read('run-2'), ...last },
      ] as never);
      return { chatId: chat._id, lastAnswer: rows.at(-1)!._id };
    };
    /** The copy `user` makes, with the real check of each turn's label; `checked`: how often that check was asked. */
    const continued = async (org: string, user: string, chat: ToldChat, open: string[]): Promise<{ copy: ToldChat; stored: string[]; checked: number }> => {
      accessCheckBreakers.reset();
      const ai = new FakeAIBackend();
      ai.install();
      ai.replyWith(/\/chat\/records\/access/, access(open));
      let checked = 0;
      ai.replyWith(/\/api\/v1\/records\/access$/, ({ body }) => {
        checked += 1;
        const { references } = body as { references: Array<{ recordId: string }> };
        const status = ({ recordId }: { recordId: string }) => (open.includes(recordId) ? 'readable' : 'denied');
        return { status: 200, body: { readable: references.filter((r) => status(r) === 'readable').map((r) => r.recordId), decisions: references.map((source) => ({ source, status: status(source) })) } };
      });
      const pg = repo instanceof PgConversationRepository;
      const service = new SessionForkService({
        store: pg ? new PgHarnessSessionForkStore() : new HarnessSessionForkStore(),
        runs: { runsOf: async () => [] },
        journal: { lastSeq: async () => ({}) },
        recorder: { forked: async () => undefined },
        citations: new SharedCitationService(new HarnessRecordReadAccess(() => 'http://ai.test')),
        shown: answersShownTo(() => appConfig),
        sources: sourcesForCopier,
        artifacts: {},
        copier: null,
        // The chat has no files of its own: nothing of its workspace to copy.
        workspaces: { service: { forkSession: async () => null } },
        transaction: pg ? inPgDurableTransaction : inMongoDurableTransaction,
        newSessionId: () => fx.newId(),
      } as never);
      const { sessionId } = await inOrg(org, () => service.fork({ orgId: org, sessionId: chat.chatId, actorId: user, requestKey: 'key-1', authorization: 'Bearer token' }), user);
      sinon.restore();
      const rows = await inOrg(org, () => repo.listMessages(sessionId, { orgId: org }), user);
      return { copy: { chatId: sessionId, lastAnswer: rows.at(-1)!.dto._id }, stored: rows.map((row) => row.dto.content ?? ''), checked };
    };
    const contentsOf = (rows: PageRow[]): string[] => rows.map((row) => row.content);

    it('keeps the reply as the page shows it', async () => {
      const org = fx.newId(), ann = fx.newId(), bob = fx.newId();
      const chat = await inOrg(org, () => cardChat(org, ann, bob), ann);
      const page = contentsOf(await pageShownTo(org, bob, chat, [READ]));
      expect(page).to.deep.equal(['budget?', 'Before I go on:', WITHHELD, 'plover answered']);
      const { copy, stored, checked } = await continued(org, bob, chat, [READ]);
      expect(checked, 'the label was checked').to.be.greaterThan(0);
      expect(stored, 'the turn is in the copy').to.include('plover answered');
      expect(stored).to.deep.equal(page);
      expect(contentsOf(await pageShownTo(org, bob, copy, [READ]))).to.deep.equal(page);
      expect(JSON.stringify(await sentFor('follow-up', org, bob, copy, { open: [READ] }))).to.not.contain('4.2M');
    });

    it('keeps it so when a source of the turn is no longer open', async () => {
      const org = fx.newId(), ann = fx.newId(), bob = fx.newId();
      const chat = await inOrg(org, () => cardChat(org, ann, bob), ann);
      const { copy, stored } = await continued(org, bob, chat, [READ]);
      expect(stored, 'the turn is in the copy').to.include('plover answered');
      const after = await pageShownTo(org, bob, copy, []);
      expect(after.filter((row) => row.answerHidden !== undefined)).to.have.lengthOf(2);
      expect(JSON.stringify(after)).to.not.contain('4.2M');
      expect(JSON.stringify(after)).to.not.contain("couldn't check");
    });

    it('leaves the turn out when its source is not open', async () => {
      const org = fx.newId(), ann = fx.newId(), bob = fx.newId();
      const chat = await inOrg(org, () => cardChat(org, ann, bob), ann);
      const { stored } = await continued(org, bob, chat, []);
      expect(stored.join()).to.not.match(/plover|4\.2M|budget/);
    });

    it('leaves the reply out when a record only the label of its answer names is not open', async () => {
      const org = fx.newId(), ann = fx.newId(), bob = fx.newId();
      const more = { label: { complete: true, sources: [READ, CITED].map((recordId) => ({ kind: 'indexed', recordId })) } };
      const chat = await inOrg(org, () => cardChat(org, ann, bob, PICKS, more), ann);
      const { stored } = await continued(org, bob, chat, [READ]);
      expect(stored, 'the turn before it is in the copy').to.include('Before I go on:');
      expect(stored.join()).to.not.match(/plover|4\.2M|User selections/);
    });

    describe('typed freely', () => {
      const TYPED = 'The board deck, 4.2M';
      it('keeps it as the page shows it, where the store does not record which card it answers', async () => {
        const org = fx.newId(), ann = fx.newId(), bob = fx.newId();
        const chat = await inOrg(org, () => cardChat(org, ann, bob, TYPED), ann);
        const page = contentsOf(await pageShownTo(org, bob, chat, [READ]));
        const { stored } = await continued(org, bob, chat, [READ]);
        expect(stored).to.include('plover answered');
        expect(stored).to.deep.equal(page);
      });

      it('keeps it as the page shows it, where the card is recorded with it', async () => {
        const org = fx.newId(), ann = fx.newId(), bob = fx.newId();
        const chat = await inOrg(org, () => cardChat(org, ann, bob, TYPED), ann);
        const card = fx.newId();
        // Neither store here keeps the card of a reply: it is added to what they read.
        if (!(repo instanceof PgConversationRepository)) {
          const { modifiedCount } = await mongoose.model('ChatSessionMessage').collection.updateOne({ content: TYPED, orgId: new mongoose.Types.ObjectId(org) }, { $set: { answersCard: card } });
          expect(modifiedCount).to.equal(1);
        }
        const bind = (value: unknown, depth = 0): void => {
          if (value === null || typeof value !== 'object' || value instanceof Date || depth > 6) return;
          if ((value as { content?: unknown }).content === TYPED) (value as { answersCard?: string }).answersCard = card;
          Object.values(value).forEach((held) => bind(held, depth + 1));
        };
        const own = repo as unknown as Record<string, unknown>;
        const names = Object.getOwnPropertyNames(Object.getPrototypeOf(repo)).filter((name) => name !== 'constructor' && typeof own[name] === 'function');
        for (const name of names) {
          const read = own[name] as (...args: unknown[]) => unknown;
          own[name] = (...args: unknown[]) => {
            const got = read.apply(repo, args);
            return got instanceof Promise ? got.then((value: unknown) => (bind(value), value)) : got;
          };
        }
        try {
          const page = contentsOf(await pageShownTo(org, bob, chat, [READ]));
          expect(page).to.include(visibility.CARD_ANSWER_WITHHELD);
          const { stored } = await continued(org, bob, chat, [READ]);
          expect(stored).to.include('plover answered');
          expect(stored).to.deep.equal(page);
        } finally {
          for (const name of names) delete own[name];
        }
      });
    });

    it('keeps the reply of the one who copies as they wrote it', async () => {
      const org = fx.newId(), ann = fx.newId(), bob = fx.newId();
      const chat = await inOrg(org, () => cardChat(org, ann, bob), ann);
      const { stored } = await continued(org, ann, chat, [READ]);
      expect(stored).to.deep.equal(['budget?', 'Before I go on:', PICKS, 'plover answered']);
    });
  });

  it('a copy of a copy still says that who said a turn is not known, and a model is not given it', async () => {
    const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
    const first = await copied(org, ann, await inOrg(org, () => handedOver(org, bob, ann), ann));
    const second = await copied(org, ann, first);
    for (const { chatId } of [first, second]) {
      const rows = (await inOrg(org, () => repo.listMessages(chatId, { orgId: org }), ann)).map((row) => row.dto);
      for (const name of ['smew', 'swift', 'dunlin'])
        expect(rows.filter((row) => row.content === `${name} answered`).map((row) => (row.metadata as { partAuthorId?: unknown }).partAuthorId), name).to.deep.equal([null]);
    }
    const all = await told('follow-up', org, ann, second);
    expect(['smew', 'swift', 'dunlin'].flatMap((name) => answersOf(all, name))).to.deep.equal([]);
    expect(answersOf(all, 'plover')).to.have.length(1);
  });

  /** Bob's copied answer and Ann's own, in Ann's chat: `memory` is what their lists say of memories. */
  const beside = (org: string, bob: string, ann: string, memory: { memories?: false }) => {
    const used = {
      sourcesRead: { recordIds: [READ], complete: true, ...memory },
      // A copied answer that keeps no list of what its run was given is unconfirmed to everyone but who asked for it.
      sourcesGiven: { recordIds: [], complete: true, ...memory },
      parts: [{ type: 'tool_call', toolCallId: 't1', toolName: 'knowledgegraph__search', args: '{"query":"plans"}', result: 'the tool found this', status: 'completed' }],
      referenceData: [{ name: 'the reference', id: READ, type: 'record' }],
    };
    return inOrg(
      org,
      async () => {
        const opened = await repo.openSession(
          { orgId: org, userId: ann, initiator: ann, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat' } as never,
          question('start'),
        );
        const bobs = plainTurn('avocet', used).map((row) => ({ ...row, copied: true, ...(row.messageType === 'user_query' ? { authorUserId: bob } : { requestedBy: bob }) }) as NewMessage);
        const rows = await repo.appendMessages(opened._id, org, [...bobs, ...plainTurn('plover', used), ...plainTurn('the last')]);
        return { chatId: opened._id, lastAnswer: rows.at(-1)!._id };
      },
      ann,
    );
  };

  // A copy names no run to ask, so its lists have to say that no memory reached it, as the copy writes them.
  it("another person's copied answer whose every record can be opened goes as its text, as the page shows it: without what its tools returned", async () => {
    const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
    const made = () => beside(org, bob, ann, { memories: false });
    const page = await shownTo(org, ann, await made(), [READ]);
    expect(answersOf(page, 'avocet')).to.have.length(1);
    for (const how of ASKS) {
      const all = await told(how, org, ann, await made(), [READ]);
      sinon.restore();
      const [theirs, own] = ['avocet', 'plover'].map((name) => all.find((t) => t.content === `${name} answered`));
      expect(theirs, how).to.not.equal(undefined);
      expect(theirs, how).to.not.have.any.keys('tool_results', 'referenceData');
      // Her own answer beside it goes with all of it.
      expect(own, how).to.include.keys('tool_results', 'referenceData');
    }
  });

  it("another person's copied answer whose lists don't say whether a memory reached it is not on the page, and goes to no model", async () => {
    const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
    const made = () => beside(org, bob, ann, {});
    const page = await shownTo(org, ann, await made(), [READ]);
    expect(answersOf(page, 'avocet')).to.deep.equal([]);
    expect(answersOf(page, 'plover')).to.have.length(1);
    for (const how of ASKS) {
      const all = await told(how, org, ann, await made(), [READ]);
      sinon.restore();
      expect(JSON.stringify(all), how).to.include('plover answered').and.not.include('avocet answered');
    }
  });

  for (const [where, between] of [['in one batch', 0], ['in two batches', FORK_COPY_BATCH_SIZE]] as const)
    it(`an answer that was given nothing a memory reached is copied saying so, after one a memory reached, ${where}`, async () => {
      const org = fx.newId(), ann = fx.newId();
      const none = { recordIds: [], complete: true };
      const chat = await inOrg(
        org,
        async () => {
          const opened = await repo.openSession(
            { orgId: org, userId: ann, initiator: ann, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat' } as never,
            question('start'),
          );
          const rows = await repo.appendMessages(opened._id, org, [
            ...plainTurn('avocet', { label: null, sourcesRead: { ...none, memories: true }, sourcesGiven: none }),
            ...Array.from({ length: between }, (_, i) => question(`between ${i}`)),
            ...plainTurn('plover', { label: null, sourcesRead: none, sourcesGiven: { ...none, memories: false } }),
          ]);
          return { chatId: opened._id, lastAnswer: rows.at(-1)!._id };
        },
        ann,
      );
      const copy = await copied(org, ann, chat);
      const rows = await inOrg(org, () => repo.listMessages(copy.chatId, { orgId: org, withLabels: true }), ann);
      const saidBy = (name: string) => rows.find(({ dto }) => dto.content === `${name} answered`)?.dto.sourcesRead;
      expect(saidBy('avocet')).to.include({ memories: true });
      expect(saidBy('plover')).to.include({ memories: false });
    });

  for (const named of [false, true])
    it(`an earlier owner's answer from before one said what its run read is shown on the page by what it names, and goes to a model as another person's turn (${named ? 'naming' : 'not naming'} them)`, async () => {
      const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
      const parts = [{ type: 'tool_call', toolCallId: 't1', toolName: 'knowledgegraph__search', args: '{"query":"plans"}', result: 'the tool found this', status: 'completed' }];
      const made = () => inOrg(
        org,
        async () => {
          const [, citing] = await turn(org, 'dotterel', CITED, true);
          const theirs = [
            ...plainTurn('siskin', { parts }),
            ...plainTurn('brambling', { parts, referenceData: [{ name: 'the reference', id: READ, type: 'record' }] }),
            // Cites a record she can't open.
            ...plainTurn('dotterel', { parts, citations: (citing as { citations?: unknown }).citations }),
          ].map((row) => ({ ...row, ...(named && (row.messageType === 'user_query' ? { authorUserId: bob } : { requestedBy: bob })) }) as NewMessage);
          return handedOver(org, bob, ann, theirs);
        },
        ann,
      );
      const names = ['siskin', 'brambling', 'dotterel'];
      const among = (rows: Array<{ content: string }>) => names.filter((name) => answersOf(rows, name).length > 0);
      expect(among(await shownTo(org, ann, await made(), [READ])), 'the page').to.deep.equal(['siskin', 'brambling']);
      for (const how of ASKS) {
        const all = await told(how, org, ann, await made(), [READ]);
        sinon.restore();
        expect(among(all), how).to.deep.equal([]);
        // Hers beside them go as they are.
        expect(answersOf(all, 'plover'), how).to.have.length(1);
        expect(JSON.stringify(all), how).to.not.include('the tool found this').and.not.include('the reference');
      }
    });

  it('an answer someone was given while the chat was another person’s stays out of what a model is given once the chat is theirs', async () => {
    // The harness stored it with them as the sender, and a turn that names a sender goes as a placeholder. The page shows it.
    const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
    const chat = await inOrg(
      org,
      async () => {
        const opened = await repo.openSession(
          { orgId: org, userId: bob, initiator: bob, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat', isShared: true, sharedWith: [{ userId: ann, accessLevel: 'write' }] } as never,
          question('start'),
        );
        await repo.appendMessages(opened._id, org, plainTurn('avocet').map((row) => ({ ...row, senderId: ann }) as NewMessage));
        expect(await repo.transferOwners(org, [opened._id], bob, ann)).to.deep.equal([opened._id]);
        await repo.appendMessages(opened._id, org, plainTurn('plover'));
        return { chatId: opened._id, lastAnswer: '' };
      },
      ann,
    );
    expect(answersOf(await shownTo(org, ann, chat), 'avocet')).to.have.length(1);
    const all = await told('follow-up', org, ann, chat);
    expect(answersOf(all, 'avocet')).to.deep.equal([]);
    expect(answersOf(all, 'plover')).to.have.length(1);
  });

  describe('a question asked again with an edit is saved with its new answer, or neither is', () => {
    const FILE = { recordId: OWN, recordName: 'f.pdf', mimeType: 'application/pdf', extension: 'pdf', virtualRecordId: 'v1' };
    const [OLD, NEW, OTHER] = ['the last answered', 'the new answer', "the other run's answer"];
    /** As the AI service sends it: with all its run read, here nothing. Without that, others are not shown a new answer. */
    const answer = (words: string) => ({ runId: 'r', result: { answer: words, citations: [], confidence: 'High', sourcesRead: { recordIds: [], complete: true } } });

    /** What a turn that went through a question card stores between its question and its answer. */
    const CARD = [
      { messageType: 'bot_response', content: 'Which one do you enjoy?' },
      { messageType: 'tool_call', content: 'the card', tools: [{ toolName: 'ask_user_question', toolCallId: 'ask_1' }] },
      { messageType: 'user_query', content: 'User selections:\n1. "What do you enjoy?" → Pop' },
    ].map((row) => ({ ...row, createdAt: new Date(), updatedAt: new Date() }) as unknown as NewMessage);

    /** A chat of `ann`'s that `bob` reads; its last question was asked with `files`, and its answer lists nothing of what its run read, as older ones do. */
    const chatWith = async (files: object[], last: { card?: true; failed?: true } = {}) => {
      const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
      const chat = await inOrg(
        org,
        async () => {
          const opened = await repo.openSession(
            { orgId: org, userId: ann, initiator: ann, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat' } as never,
            question('start'),
          );
          await repo.setSharing({ kind: 'chat' }, opened._id, { isShared: true, sharedWith: [{ userId: bob, accessLevel: 'read' }] });
          const [asked, answered] = plainTurn('the last', last.failed && { messageType: 'error' }, { attachments: files });
          const rows = await repo.appendMessages(opened._id, org, [asked!, ...(last.card ? CARD : []), answered!]);
          return { chatId: opened._id, lastAnswer: rows.at(-1)!._id };
        },
        ann,
      );
      const rows = () => inOrg(org, async () => (await repo.listMessages(chat.chatId, { orgId: org, withSenders: true })).map((row) => row.dto), ann);
      const turnOf = async () => {
        const all = await rows();
        const at = all.map((row) => row.messageType).lastIndexOf('user_query');
        return { files: (all[at]!.attachments ?? []).map((f) => f.recordId), rows: all.slice(at).map((row) => row.content) };
      };
      return { org, bob, ann, ...chat, rows, turnOf, status: async () => (await inOrg(org, () => repo.findById(chat.chatId), ann))!.status };
    };
    type Chat = Awaited<ReturnType<typeof chatWith>>;

    /** A request of `ann`'s, as far as its stream being open; `finish` sends its end and waits for the response. */
    const ask = async (chat: Chat, how: 'follow-up' | 'regenerate', body: object) => {
      (globalThis.fetch as unknown as { restore?: () => void }).restore?.();
      accessCheckBreakers.reset();
      const ai = new FakeAIBackend();
      ai.install();
      ai.replyWith(/\/chat\/records\/access/, () => ({ status: 200, body: { accessible: [OWN], accessibleUrls: [], unmatchedUrls: [] } }));
      const deps = turnDeps({ appConfig });
      const handler = how === 'follow-up' ? addMessageStream(appConfig, deps) : regenerateAnswers(appConfig, deps);
      const res = new FakeSSEResponse();
      let refused: unknown;
      const done = inOrg(
        chat.org,
        () =>
          behindGuard(realGuards(), how === 'follow-up' ? 'send' : 'regenerate', handler as never)(
            {
              headers: { authorization: 'Bearer token' },
              params: { conversationId: chat.chatId, ...(how === 'regenerate' && { messageId: chat.lastAnswer }) },
              body,
              query: {},
              user: { userId: chat.ann, orgId: chat.org, email: 'ann@example.com' },
              context: { requestId: 'req-3' },
            } as never,
            res as never,
            ((failed: unknown) => (refused = failed)) as never,
          ),
        chat.ann,
      ) as unknown as Promise<unknown>;
      while (ai.streamCalls.length === 0 && refused === undefined && !res.writableEnded) await new Promise((resolve) => setTimeout(resolve, 5));
      expect(refused, 'refused').to.equal(undefined);
      expect(ai.streamCalls, res.body).to.have.length(1);
      await streamCalled(ai, 1);
      return {
        res,
        send: (type: string, payload: Record<string, unknown>) => ai.send(type, payload),
        finish: async (type: string, payload: Record<string, unknown>) => {
          ai.send(type, payload);
          ai.finish();
          await res.ended;
          await done;
        },
      };
    };

    /** The chat shows no life of its run any more, so the next request takes it, as it does from a process that died. */
    const silent = (chat: Chat) => inOrg(chat.org, () => repo.patchTurnSession(chat.chatId, chat.org, { lastActivityAt: Date.now() - 60 * 60_000 }), chat.ann);

    /** What `bob` reads on the page and what a model is told for him, of the records only the `open` ones being his. */
    const readBy = async (chat: Chat, open: string[]) => {
      (globalThis.fetch as unknown as { restore?: () => void }).restore?.();
      const page = (await shownTo(chat.org, chat.bob, chat, open)).map((row) => row.content);
      accessCheckBreakers.reset();
      const access = new FakeAIBackend();
      access.install();
      access.replyWith(/\/chat\/records\/access/, () => ({ status: 200, body: { accessible: open, accessibleUrls: [], unmatchedUrls: [] } }));
      const stored = await chat.rows();
      const told = await inOrg(chat.org, () => historyForModel(appConfig, viewerOf(chat.bob, chat.org), stored as never, undefined, { agentKey: undefined, ownerId: chat.ann }), chat.bob);
      sinon.restore();
      return { page, model: told.map((row) => (row as unknown as { content: string }).content) };
    };

    const EDITS = [
      ['attaches a file', [], [FILE]],
      ['takes its file off', [FILE], []],
    ] as const;

    for (const [what, before, after] of EDITS) {
      const edit = { query: 'the edited question', attachments: [...after] };

      it(`an edit that ${what}: the question and the answer change together`, async () => {
        const chat = await chatWith([...before]);
        await (await ask(chat, 'regenerate', edit)).finish('RUN_FINISHED', answer(NEW));
        expect(await chat.turnOf()).to.deep.equal({ files: after.map((f) => f.recordId), rows: ['the edited question', NEW] });
        const read = await readBy(chat, []);
        for (const [where, all] of Object.entries(read)) expect(all.includes(NEW), where).to.equal(after.length === 0);
        for (const all of Object.values(await readBy(chat, [OWN]))) expect(all).to.include(NEW);
      });

      it(`an edit that ${what}, whose answer cannot be stored, changes nothing`, async function () {
        if (!fx.transactional) return this.skip();
        const chat = await chatWith([...before]);
        const run = await ask(chat, 'regenerate', edit);
        // The last write of the unit fails once; what records the failure after it goes through.
        const patch = sinon.stub(getConversationRepository(), 'patchTurnSession').callThrough();
        patch.onFirstCall().rejects(new Error('the store went away'));
        await run.finish('RUN_FINISHED', answer(NEW));
        expect(patch.callCount).to.be.greaterThan(1);
        expect(await chat.turnOf()).to.deep.equal({ files: before.map((f) => f.recordId), rows: ['the last asked', OLD] });
        expect(await chat.status()).to.equal('Failed');
        expect(await readBy(chat, [])).to.satisfy((read: { page: string[]; model: string[] }) => [read.page, read.model].every((all) => all.includes(OLD) === (before.length === 0)));
      });

      for (const other of ['regenerate', 'follow-up'] as const)
        for (const [ends, type, payload] of [
          ['answer', 'RUN_FINISHED', answer(NEW)],
          ['failure', 'RUN_ERROR', { runId: 'r', message: 'The model is down.', code: 'llm_error' }],
        ] as const)
          it(`an edit that ${what}, overtaken by a ${other}, writes neither the question nor its ${ends}`, async () => {
            const chat = await chatWith([...before]);
            const first = await ask(chat, 'regenerate', edit);
            await silent(chat);
            await (await ask(chat, other, other === 'follow-up' ? { query: 'the next question' } : {})).finish('RUN_FINISHED', answer(OTHER));
            const [rows, status] = [await chat.rows(), await chat.status()];
            expect(rows.map((row) => row.content)).to.include(OTHER);
            expect(status).to.equal('Complete');

            await first.finish(type, payload);
            expect(await chat.rows()).to.deep.equal(rows);
            expect(await chat.status()).to.equal('Complete');
            // The question the older answer is judged by names its file still.
            const files = rows.find((row) => row.content === 'the last asked')!.attachments ?? [];
            expect(files.map((f) => f.recordId)).to.deep.equal(before.map((f) => f.recordId));
            const judged = other === 'regenerate' ? OTHER : OLD;
            for (const [where, all] of Object.entries(await readBy(chat, []))) expect(all.includes(judged), where).to.equal(before.length === 0);
            for (const all of Object.values(await readBy(chat, [OWN]))) expect(all).to.include(judged);
          });
    }

    /** `turn` once more: the first run of the unit that saves the answer ends in a collision, just before it would commit. */
    const collidingOnce = () => {
      const patch = sinon.stub(getConversationRepository(), 'patchTurnSession').callThrough();
      const collision = docStore() === 'postgres' ? new DeadlockDetected() : new mongoose.mongo.MongoServerError({ message: 'write conflict' });
      if (collision instanceof mongoose.mongo.MongoServerError) collision.addErrorLabel('TransientTransactionError');
      patch.onFirstCall().rejects(collision);
      return patch;
    };
    const shape = async (chat: Chat) =>
      (await chat.rows()).map((row) => ({
        type: row.messageType,
        content: row.content,
        files: (row.attachments ?? []).map((f) => f.recordId),
        putBy: ((row as { filesPutBy?: Array<{ recordId: string; userId: string }> }).filesPutBy ?? []).map((f) => [f.recordId, f.userId]),
      }));
    const titleOf = async (chat: Chat) => (await inOrg(chat.org, () => repo.findById(chat.chatId), chat.ann))!.title;

    for (const card of [undefined, true] as const) {
      const what = card ? 'a card turn asked again with an edit' : 'an edit';
      const edit = { query: 'the edited question', attachments: [FILE] };

      it(`${what}, whose unit is run a second time after a collision, is stored as if it had run once`, async function () {
        // Without transactions a unit is never run again.
        if (!fx.transactional) return this.skip();
        const [once, twice] = [await chatWith([], { card }), await chatWith([], { card })];
        await (await ask(once, 'regenerate', edit)).finish('RUN_FINISHED', answer(NEW));
        const run = await ask(twice, 'regenerate', edit);
        const patch = collidingOnce();
        await run.finish('RUN_FINISHED', answer(NEW));
        expect(patch.callCount, 'it ran twice').to.equal(2);
        patch.restore();
        const as = async (chat: Chat) => (await shape(chat)).map((row) => ({ ...row, putBy: row.putBy.map(([file, by]) => [file, by === chat.ann ? 'ann' : by]) }));
        expect(await as(twice)).to.deep.equal(await as(once));
        expect(await titleOf(twice)).to.equal(await titleOf(once));
        expect(await twice.status()).to.equal('Complete');
      });
    }

    it('a card turn asked again: its card goes and the question changes with the answer', async () => {
      const chat = await chatWith([], { card: true });
      await (await ask(chat, 'regenerate', { query: 'the edited question' })).finish('RUN_FINISHED', answer(NEW));
      expect((await chat.rows()).map((row) => row.content)).to.deep.equal(['start', 'the edited question', NEW]);
    });

    it('a card turn asked again, whose answer cannot be stored, keeps its question, its card and its answer', async function () {
      if (!fx.transactional) return this.skip();
      const chat = await chatWith([], { card: true });
      const before = await shape(chat);
      const run = await ask(chat, 'regenerate', { query: 'the edited question' });
      const patch = sinon.stub(getConversationRepository(), 'patchTurnSession').callThrough();
      patch.onFirstCall().rejects(new Error('the store went away'));
      await run.finish('RUN_FINISHED', answer(NEW));
      expect(patch.callCount).to.be.greaterThan(1);
      expect(await shape(chat)).to.deep.equal(before);
    });

    for (const card of [undefined, true] as const)
      for (const [what, before, after] of [...EDITS, ['changes its words alone', [FILE], undefined]] as const) {
        const edit = { query: 'the edited question', ...(after && { attachments: [...after] }) };
        const turn = card ? 'a card turn' : 'a question';

        it(`${turn} asked again with an edit that ${what} is as it was when the store refuses the new answer`, async () => {
          const chat = await chatWith([...before], { card });
          const stored = async () => (await shape(chat)).map(({ type, content, files }) => ({ type, content, files }));
          const was = await stored();
          const title = await titleOf(chat);
          const run = await ask(chat, 'regenerate', edit);
          const replace = repo.replaceMessage.bind(repo);
          const refused = sinon.stub(repo, 'replaceMessage').callsFake((id, org, row, ...rest) =>
            row.content === NEW ? Promise.reject(new Error('the store went away')) : replace(id, org, row, ...rest),
          );
          await run.finish('RUN_FINISHED', answer(NEW));
          expect(refused.called).to.equal(true);
          expect(await stored()).to.deep.equal(was);
          expect(await titleOf(chat)).to.equal(title);
          expect(await chat.status()).to.equal('Failed');
        });

        it(`${turn} asked again with an edit that ${what} loses neither its words, its files nor its card when the store refuses the new words`, async () => {
          const chat = await chatWith([...before], { card });
          const stored = async () => (await shape(chat)).map(({ type, content, files }) => ({ type, content, files }));
          const was = await stored();
          const run = await ask(chat, 'regenerate', edit);
          const rewrite = repo.updateUserQueryContent.bind(repo);
          const refused = sinon.stub(repo, 'updateUserQueryContent').callsFake((id, org, session, content, ...rest) =>
            content === edit.query ? Promise.reject(new Error('the store went away')) : rewrite(id, org, session, content, ...rest),
          );
          await run.finish('RUN_FINISHED', answer(NEW));
          expect(refused.called).to.equal(true);
          expect(await chat.status()).to.equal('Failed');
          if (fx.transactional) return void expect(await stored()).to.deep.equal(was);
          // One after the other: the new answer is there, beside a question that names every file either answer used.
          const asked = was.findIndex((row) => row.content === 'the last asked');
          const files = [...new Set([...before, ...(after ?? [])].map((f) => f.recordId))];
          expect(await stored()).to.deep.equal(was.map((row, i) => ({ ...row, ...(i === asked && { files }), ...(i === was.length - 1 && { content: NEW }) })));
        });
      }

    for (const card of [undefined, true] as const)
      for (const [ends, failed] of [['answer', undefined], ['partial answer', true]] as const)
        it(`${card ? 'a card turn' : 'a question'} asked again, overtaken by a follow-up, changes nothing with its ${ends}`, async () => {
          const chat = await chatWith([], { card, failed });
          const first = await ask(chat, 'regenerate', { query: 'the edited question' });
          first.send('TEXT_MESSAGE_CONTENT', { runId: 'r', messageId: 'm1', delta: 'Two ' });
          await silent(chat);
          await (await ask(chat, 'follow-up', { query: 'the next question' })).finish('RUN_FINISHED', answer(OTHER));
          const [rows, status] = [await chat.rows(), await chat.status()];
          if (failed) {
            // The server ends the run: a partial answer is what it has.
            try {
              expect(await stopAllRuns(20_000)).to.equal(1);
            } finally {
              resetActiveRunsForTests();
            }
          } else await first.finish('RUN_FINISHED', answer(NEW));
          expect(await chat.rows()).to.deep.equal(rows);
          expect(await chat.status()).to.equal(status);
        });

    it('a partial answer of a run that has the chat is stored with the edited question', async () => {
      const chat = await chatWith([], { failed: true });
      const run = await ask(chat, 'regenerate', { query: 'the edited question' });
      run.send('TEXT_MESSAGE_CONTENT', { runId: 'r', messageId: 'm1', delta: 'Two ' });
      await new Promise((resolve) => setTimeout(resolve, 50));
      try {
        expect(await stopAllRuns(20_000)).to.equal(1);
      } finally {
        resetActiveRunsForTests();
      }
      expect((await chat.rows()).map((row) => row.content)).to.deep.equal(['start', 'the edited question', 'Two ']);
    });

    it('stores what later checks need of the new answer once its unit has committed, with no unit inside it', async () => {
      const chat = await chatWith([]);
      const run = await ask(chat, 'regenerate', {});
      const inUnit: boolean[] = [];
      const make = visibility.rememberAnswerClosures;
      sinon.stub(visibility, 'rememberAnswerClosures').callsFake((org, rows) => {
        inUnit.push(activeUnit() !== undefined);
        return make(org, rows);
      });
      await run.finish('RUN_FINISHED', answer(NEW));
      expect(inUnit.length).to.be.greaterThan(0);
      if (docStore() === 'postgres') expect(inUnit).to.not.include(true);
    });
  });

  for (const agentKey of [undefined, 'ag'])
    describe(`a follow-up that is not streamed, in ${agentKey ? "an agent's chat" : 'a chat'}`, () => {
      const path = agentKey ? `/api/v1/agent/${agentKey}/chat` : '/api/v1/chat';
      const open = async () => {
        const org = fx.newId(), ann = fx.newId();
        const chatId = await inOrg(
          org,
          async () => {
            const chat = await repo.openSession(
              { orgId: org, userId: ann, initiator: ann, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', ...(agentKey ? { sessionType: 'agent', agentKey, conversationSource: 'agent_chat' } : { sessionType: 'chat' }) } as never,
              question('start'),
            );
            await repo.appendMessages(chat._id, org, plainTurn('the last'));
            return chat._id;
          },
          ann,
        );
        const chat = () => inOrg(org, () => repo.findById(chatId), ann);
        const contents = async () => (await inOrg(org, () => repo.listMessages(chatId, { orgId: org }), ann)).map((row) => row.dto.content);
        return { org, ann, chatId, chat, contents };
      };
      type Chat = Awaited<ReturnType<typeof open>>;

      const send = (chat: Chat, streamed: boolean, query: string, set: (ai: FakeAIBackend) => void = () => undefined) => {
        (globalThis.fetch as unknown as { restore?: () => void }).restore?.();
        accessCheckBreakers.reset();
        const ai = new FakeAIBackend();
        ai.install();
        ai.replyWith(/\/chat\/records\/access/, () => ({ status: 200, body: { accessible: [], accessibleUrls: [], unmatchedUrls: [] } }));
        set(ai);
        const deps = turnDeps({ appConfig });
        const make = streamed ? (agentKey ? addMessageStreamToAgentConversation : addMessageStream) : agentKey ? addMessageToAgentConversation : addMessage;
        const res = new FakeSSEResponse();
        const out: { failed?: unknown } = {};
        const done = inOrg(
          chat.org,
          () =>
            behindGuard(realGuards(), 'send', make(appConfig, deps) as never, agentKey ? 'agent' : 'chat')(
              {
                headers: { authorization: 'Bearer token' },
                params: { conversationId: chat.chatId, ...(agentKey && { agentKey }) },
                body: { query },
                query: {},
                user: { userId: chat.ann, orgId: chat.org, email: 'ann@example.com' },
                context: { requestId: 'req-4' },
              } as never,
              res as never,
              ((failed: unknown) => (out.failed = failed)) as never,
            ),
          chat.ann,
        ) as unknown as Promise<unknown>;
        return { ai, res, out, done };
      };
      const until = async (what: () => boolean) => {
        while (!what()) await new Promise((resolve) => setTimeout(resolve, 5));
      };
      const streaming = async (chat: Chat, query: string) => {
        const run = send(chat, true, query);
        await until(() => run.ai.streamCalls.length > 0 || run.res.writableEnded);
        expect(run.ai.streamCalls, run.res.body).to.have.length(1);
        await streamCalled(run.ai, 1);
        return {
          ...run,
          finish: async (words: string) => {
            run.ai.send('RUN_FINISHED', { runId: 'r', result: { answer: words, citations: [], confidence: 'High' } });
            run.ai.finish();
            await run.res.ended;
            await run.done;
          },
        };
      };
      const plain = async (chat: Chat, query: string, words: string) => {
        const run = send(chat, false, query, (ai) => ai.reply(new RegExp(`${path}$`), 200, { answer: words, citations: [], confidence: 'High' }));
        await run.done;
        expect(run.out.failed, 'refused').to.equal(undefined);
        expect(run.res.statusCode).to.equal(200);
      };
      const refused = async (chat: Chat) => {
        // A chat that is busy is waited for; no longer than this here.
        const reserve = searchUtils.reserveRun;
        const short = sinon.stub(searchUtils, 'reserveRun').callsFake((scope, id, actor) => reserve(scope, id, actor, 0));
        const run = send(chat, true, 'refused asked');
        await run.done;
        short.restore();
        expect(run.ai.streamCalls).to.have.length(0);
        expect(run.res.eventsOf('RUN_ERROR')).to.have.length(1);
      };

      it('is answered beside a streamed one and leaves it the chat: its answer is stored, and nothing else starts meanwhile', async () => {
        const chat = await open();
        const a = await streaming(chat, 'A asked');
        const running = (await chat.chat())!;
        await plain(chat, 'N asked', 'N answered');
        const beside = (await chat.chat())!;
        expect(beside.status).to.equal('Inprogress');
        expect(Number(beside.lastActivityAt), 'no sign of life of the other run').to.equal(Number(running.lastActivityAt));
        await refused(chat);
        await a.finish('A answered');
        expect((await chat.contents()).slice(-4)).to.deep.equal(['A asked', 'N asked', 'N answered', 'A answered']);
        expect((await chat.chat())!.status).to.equal('Complete');
      });

      it('leaves the streamed one the chat when it fails', async () => {
        const chat = await open();
        const a = await streaming(chat, 'A asked');
        const n = send(chat, false, 'N asked', (ai) => ai.reply(new RegExp(`${path}$`), 500, { detail: 'down' }));
        await n.done;
        expect(n.out.failed).to.not.equal(undefined);
        const beside = (await chat.chat())!;
        expect(beside.status).to.equal('Inprogress');
        expect(beside.failReason ?? null).to.equal(null);
        await a.finish('A answered');
        expect(await chat.contents()).to.include('A answered');
        expect((await chat.chat())!.status).to.equal('Complete');
      });

      it('settles a chat whose last run is over, and one a dead run left', async () => {
        const chat = await open();
        await (await streaming(chat, 'A asked')).finish('A answered');
        await plain(chat, 'N asked', 'N answered');
        expect((await chat.chat())!.status).to.equal('Complete');
        await streaming(chat, 'B asked');
        await inOrg(chat.org, () => repo.patchTurnSession(chat.chatId, chat.org, { lastActivityAt: Date.now() - 60 * 60_000 }), chat.ann);
        await plain(chat, 'M asked', 'M answered');
        expect((await chat.chat())!.status).to.equal('Complete');
        await (await streaming(chat, 'C asked')).finish('C answered');
        expect((await chat.contents()).at(-1)).to.equal('C answered');
      });

      it('holds a free chat while it is answered', async () => {
        const chat = await open();
        const n = send(chat, false, 'N asked', (ai) => ai.stall(new RegExp(`${path}$`)));
        await until(() => n.ai.calls.some((call) => call.url.endsWith(path)));
        expect((await chat.chat())!.status).to.equal('Inprogress');
        await refused(chat);
        n.res.disconnect();
        await n.done;
        expect((await chat.chat())!.status).to.not.equal('Inprogress');
      });

      for (const streamed of [true, false])
        it(`asks nothing when the chat is gone since the request was let in (${streamed ? 'streamed' : 'not streamed'})`, async () => {
          const chat = await open();
          const before = await chat.contents();
          sinon.stub(getConversationRepository(), 'reserveRun').resolves(null);
          const run = send(chat, streamed, 'never asked');
          await run.done;
          expect(run.ai.calls.filter((call) => /\/chat(\/stream)?$/.test(call.url))).to.deep.equal([]);
          expect(await chat.contents()).to.deep.equal(before);
          if (streamed) expect(run.res.eventsOf('RUN_ERROR')).to.have.length(1);
          else expect((run.out.failed as { statusCode?: number }).statusCode).to.equal(404);
        });
    });

  it("a follow-up in the owner's private copy of the chat leaves out what the page leaves out", async () => {
    const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
    const words = (
      await told('follow-up', org, ann, await copied(org, ann, await inOrg(org, () => handedOver(org, bob, ann), ann)))
    ).map((t) => t.content);
    // A copy leaves another person's answer from before labels behind, and a question left with no answer goes with it.
    expect(words).to.include.members(['plover asked', 'plover answered', 'curlew asked', 'curlew answered']);
    expect(words).to.not.include.members(['heron answered']);
    expect(words).to.not.include.members(['osprey answered']);
  });

  for (const agentKey of [undefined, AGENT])
    describe(`the Slack bot's next turn in ${agentKey ? "an agent's chat" : 'a chat'} its person also used in the web app`, () => {
      const file = { recordId: 'rec-webonly', recordName: 'webonly.pdf', mimeType: 'application/pdf', extension: 'pdf', virtualRecordId: 'virtual-webonly' };
      const sent = async (end: 'answered' | 'failed', channel: string): Promise<Record<string, unknown>> => {
        const org = fx.newId(), ann = fx.newId();
        const chat = await inOrg(
          org,
          async (): Promise<ToldChat> => {
            const [first, ...rest] = plainTurn('thread', { sourcesRead: { recordIds: [], complete: true } });
            const { _id } = await repo.openSession(
              { orgId: org, userId: ann, initiator: ann, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', ...(agentKey ? ofAgent : { sessionType: 'chat' }) } as never,
              first!,
            );
            const [asked, answer] = plainTurn('webonly', {
              sourcesRead: { recordIds: [READ], complete: true },
              parts: [{ type: 'tool_call', toolCallId: 'c1', toolName: 'search', args: { query: 'webonly' }, status: 'success', result: 'webonly result' }],
            }, { attachments: [file] });
            const rows = await repo.appendMessages(_id, org, [
              ...rest,
              asked!,
              end === 'answered' ? answer! : ({ ...question('webonly failed'), messageType: 'error' } as NewMessage),
            ]);
            return { chatId: _id, lastAnswer: rows.at(-1)!._id, ...(agentKey && { agentKey }) };
          },
          ann,
        );
        return sentFor('follow-up', org, ann, chat, { open: [READ, file.recordId], channel });
      };

      for (const end of ['answered', 'failed'] as const) {
        it(`in a channel is sent nothing of a turn typed there that ${end}, and none of the chat's files`, async () => {
          const body = await sent(end, 'C0123456789');
          expect(body.previousConversations).to.deep.equal([]);
          expect(body.thisRunFilesOnly).to.equal(true);
          // The label of the answer keeps the ids of what the earlier turns read; the model is not told them.
          const { sourcesGiven, ...told } = body;
          expect(sourcesGiven).to.be.an('object');
          expect(JSON.stringify(told)).to.not.contain('webonly');
        });

        it(`in a direct message is sent the chat's turns as before, one typed there that ${end} too`, async () => {
          const body = await sent(end, 'D0123456789');
          expect(JSON.stringify(body.previousConversations)).to.contain('thread answered').and.to.contain('webonly asked');
          expect(body).to.not.have.property('thisRunFilesOnly');
        });
      }

      it("keeps what its person typed, and a later turn is given that alone, whose thread's words an older chat kept too", async () => {
        const org = fx.newId(), ann = fx.newId();
        const inThread = (typed: string): string => formatUntrustedThreadContextQuery(typed, ['Bob: threadonly']);
        const now = { createdAt: new Date(), updatedAt: new Date() };
        const chatId = await inOrg(
          org,
          async () => {
            const { _id } = await repo.openSession(
              { orgId: org, userId: ann, initiator: ann, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', ...(agentKey ? ofAgent : { sessionType: 'chat' }) } as never,
              { messageType: 'user_query', content: inThread('an older question'), ...now } as NewMessage,
            );
            await repo.appendMessages(_id, org, [{ messageType: 'error', content: 'It stopped.', ...now } as NewMessage]);
            return _id;
          },
          ann,
        );
        const chat: ToldChat = { chatId, lastAnswer: '', ...(agentKey && { agentKey }) };
        const sent = await sentFor('follow-up', org, ann, chat, { channel: 'C0123456789', query: inThread('and now?') });
        expect(sent.query).to.contain('threadonly');
        const kept = await inOrg(org, () => repo.listMessages(chatId, { orgId: org } as never), ann);
        const titled = await inOrg(org, async () => (await repo.setTitle(chatId, inThread('x').slice(0, 100)), repo.listTitles(org, [chatId])), ann);
        expect(titled.get(chatId)).to.equal('Untitled');
        expect(kept.map(({ dto }) => dto).filter((row) => row.messageType === 'user_query').at(-1)!.content).to.equal('and now?');
        sinon.restore();
        const later = await sentFor('follow-up', org, ann, chat, {});
        expect(JSON.stringify(later)).to.contain('an older question').and.to.contain('and now?').and.to.not.contain('threadonly');
      });

      it('is still labelled as made from what the earlier answers read, which the thread can repeat', async () => {
        const channel = await sent('answered', 'C0123456789');
        sinon.restore();
        const direct = await sent('answered', 'D0123456789');
        expect(channel.sourcesGiven).to.deep.equal(direct.sourcesGiven);
        expect(JSON.stringify(channel.sourcesGiven)).to.contain(READ);
      });
    });

  describe("a chat that keeps a question with what its Slack thread said, as its person reads and finds it", () => {
    const asked = formatUntrustedThreadContextQuery('the typed words', ['Bob: threadonly']);
    const alone = 'Slack thread context:\nBob: threadonly\n\nCurrent slack message/query: the typed words';
    const FROM = { forkedFromConversationId: 'f'.repeat(24), forkedFromMessageId: 'e'.repeat(24) };
    /** Its rows as its owner's page shows them, and whether a search of their chats for the words finds it. */
    const read = async (content: string, over: object = {}, metadata?: object) => {
      const org = fx.newId(), carol = fx.newId();
      const now = { createdAt: new Date(), updatedAt: new Date() };
      const answer = { messageType: 'bot_response', sourcesRead: { recordIds: [], complete: true, callsCounted: true, memories: false }, sourcesGiven: { recordIds: [], complete: true }, ...now };
      return inOrg(
        org,
        async () => {
          const { _id } = await repo.openSession(
            { orgId: org, userId: carol, initiator: carol, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat', ...(metadata && { metadata }) } as never,
            { messageType: 'user_query', content, ...now, ...over } as NewMessage,
          );
          await repo.appendMessages(_id, org, [
            { ...answer, content: 'forty', ...over },
            { messageType: 'user_query', content: 'a later question', ...now },
            { ...answer, content: 'fifty' },
          ] as NewMessage[]);
          const rows = (await repo.listMessages(_id, { orgId: org } as never)).map(({ dto }) => dto);
          const session = { _id, orgId: org, userId: carol, sharedWith: [] };
          const page = await visibility.readerView({ userId: carol, orgId: org, member: true }, session, rows, { ownerId: carol, member: true });
          const found = async (words: string) => {
            const part = { scope: { access: { kind: 'chat', owned: true, shareRows: false, projectIds: [] } }, archived: 'no' };
            const { sessionIds } = await repo.findContentCandidates({ orgId: org, userId: carol, parts: [part] } as never, words, { sessions: 5, answers: 5, answersPerSession: 3 });
            const { ids } = await repo.findIdsByContent(org, carol, words);
            expect(ids, words).to.deep.equal(sessionIds);
            return ids.length === 1;
          };
          return {
            shown: page.rows.map((row) => (row as { answerHidden?: { reason: string } }).answerHidden?.reason ?? row.content),
            found: [await found('threadonly'), await found('THE TYPED w'), await found('query: the typed'), await found('later')],
          };
        },
        carol,
      );
    };

    for (const [form, content] of [['others write in', asked], ['its person is alone in', alone]] as const) {
      it(`their own chat, of a thread ${form}: the typed words, and the answer`, async () => {
        expect(await read(content)).to.deep.equal({ shown: ['the typed words', 'forty', 'a later question', 'fifty'], found: [false, true, false, true] });
      });

      for (const [which, over, metadata] of [
        ["whose rows are noted as another person's", { metadata: { partAuthorId: 'a'.repeat(24) } }, { ...FROM, forkedMessageCount: 2 }],
        ["whose rows are noted as nobody's", { copied: true, metadata: { partAuthorId: null } }, { ...FROM, forkedMessageCount: 2 }],
        ['from before rows kept a note', {}, { ...FROM, forkedMessageCount: 2 }],
      ] as const)
        it(`a copy of a chat, of a thread ${form}, ${which}: the typed words, and the sources of its answer are not known`, async () => {
          const { shown, found } = await read(content, over, metadata);
          expect(shown).to.deep.equal(['the typed words', 'sources_not_known', 'a later question', 'fifty']);
          expect(found).to.deep.equal([false, true, false, true]);
        });
    }

    it('typed words that hold the mark of the other form are found from their start', async () => {
      const typed = 'THE TYPED words\n\nCurrent slack message/query: the typed end';
      const { found } = await read(asked.replace('the typed words', typed));
      expect(found).to.deep.equal([false, true, true, true]);
    });

    it('what was asked after the copied rows is their own', async () => {
      const { shown } = await read(asked, {}, { ...FROM, forkedMessageCount: 0 });
      expect(shown).to.deep.equal(['the typed words', 'forty', 'a later question', 'fifty']);
    });

    const known = { sourcesRead: { recordIds: [], complete: true, memories: false }, sourcesGiven: { recordIds: [], complete: true, memories: false } };
    /** Which views show `ann` the answer of a chat's one turn, asked in a thread. */
    const viewsShowing = async (org: string, ann: string, chat: ToldChat): Promise<string[]> => {
      const pages = { page: await shownTo(org, ann, chat), 'page of one': await shownTo(org, ann, chat, [], 1) };
      const model = answersOf(await told('follow-up', org, ann, chat), 'threaded').length > 0;
      sinon.restore();
      const viewer = viewerOf(ann, org);
      const [stored, alone, ended, found] = await inOrg(
        org,
        async () => {
          const rows = (await repo.listMessages(chat.chatId, { orgId: org } as never)).map(({ dto }) => dto);
          return [
            await redactWithTurns(undefined, viewer, rows, () => ann),
            await storedAnswerShown(undefined, viewer, chat.chatId, rows[1]!.seq, () => ann),
            await searchUtils.redactRunConversationFor(
              appConfig,
              viewer,
              { _id: chat.chatId, orgId: org, userId: ann, initiator: ann, messages: rows },
              { citationsDecided: false, checkFailed: false },
            ),
            await searchUtils.findSessionIdsMatchingContent(org, 'threaded answered', {
              ownerId: ann,
              parts: [{ scope: { access: { kind: 'chat', owned: true, shareRows: false, projectIds: [] } }, archived: 'no' }] as never,
            }),
          ] as const;
        },
        ann,
      );
      return [
        ...Object.entries(pages).filter(([, rows]) => answersOf(rows, 'threaded').length > 0).map(([name]) => name),
        ...(model ? ['model'] : []),
        ...(answersOf(stored as Array<{ content: string }>, 'threaded').length > 0 ? ['stored rows'] : []),
        ...(alone ? ['one stored row'] : []),
        ...(answersOf(ended.messages as Array<{ content: string }>, 'threaded').length > 0 ? ['end of a run'] : []),
        ...(found.length > 0 ? ['search'] : []),
      ];
    };
    const ofOneTurn = (org: string, ann: string, over: object, metadata?: object): Promise<ToldChat> =>
      inOrg(
        org,
        async () => {
          const [first, answer] = plainTurn('threaded', known).map((row) => ({ ...row, ...over }));
          const { _id } = await repo.openSession(
            { orgId: org, userId: ann, initiator: ann, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat', ...(metadata && { metadata }) } as never,
            { ...first!, content: asked } as NewMessage,
          );
          const [row] = await repo.appendMessages(_id, org, [answer!] as NewMessage[]);
          return { chatId: _id, lastAnswer: row!._id };
        },
        ann,
      );

    it('the chat a turn was asked in shows its answer to who asked it in every view, and tells it to their next turn', async () => {
      const org = fx.newId(), ann = fx.newId();
      expect(await viewsShowing(org, ann, await ofOneTurn(org, ann, {}))).to.have.members(['page', 'page of one', 'model', 'stored rows', 'one stored row', 'end of a run', 'search']);
    });

    for (const [whose, noteOf] of [
      ['its reader', (ann: string) => ({ metadata: { partAuthorId: ann } })],
      ['another person', () => ({ metadata: { partAuthorId: 'a'.repeat(24) } })],
      ['nobody', () => ({ metadata: { partAuthorId: null } })],
      [undefined, () => ({})],
    ] as const)
      for (const marked of [true, false])
        it(`no view shows it in a copy, its rows ${marked ? 'marked' : 'not marked'} as copies and ${whose === undefined ? 'without a note' : `noted as said by ${whose}`}, nor in a copy of that`, async () => {
          const org = fx.newId(), ann = fx.newId();
          const copy = await ofOneTurn(org, ann, { ...noteOf(ann), ...(marked && { copied: true }) }, { ...FROM, forkedMessageCount: 2 });
          expect(await viewsShowing(org, ann, copy)).to.deep.equal([]);
          expect(await viewsShowing(org, ann, await copied(org, ann, copy)), 'a copy of it').to.deep.equal([]);
        });

    describe('a file made in a chat that is shared', () => {
      const LINES = 'Slack thread context:\nBob: threadonly\n\nCurrent slack message/query: And now?';
      const chatOf = async (org: string, ann: string, readers: string[], agentKey: string | undefined, asked: Partial<NewMessage>): Promise<string> =>
        inOrg(
          org,
          async () => {
            const { _id } = await repo.openSession(
              { orgId: org, userId: ann, initiator: ann, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', ...(agentKey ? ofAgent : { sessionType: 'chat' }) } as never,
              { ...question('asked'), ...asked },
            );
            await repo.appendMessages(_id, org, [plainTurn('made', known)[1]!]);
            await repo.setSharing(agentKey ? { kind: 'agent', agentKey } : { kind: 'chat' }, _id, { isShared: true, sharedWith: readers.map((userId) => ({ userId, accessLevel: 'read' as const })), orgId: org });
            return _id;
          },
          ann,
        );
      const opens = (org: string, readerId: string, ownerId: string, conversationId: string): Promise<{ readable: string[]; undecided: string[] }> =>
        inOrg(org, () => filesReadableThroughChats(realGuards(), org, { readerId, teamIds: [], files: [{ recordId: 'made-file', ownerId, conversationId }] }), readerId);

      for (const agentKey of [undefined, AGENT]) {
        const where = agentKey ? "an agent's chat" : 'a plain chat';
        for (const [form, asked] of [['stored with what its thread said', { content: LINES }], ['marked as asked in a thread', { content: 'And now?', carriedThread: true }]] as const)
          it(`${where} with a question ${form}: the chat opens it to nobody else`, async () => {
            const [org, ann, bob, cem] = [fx.newId(), fx.newId(), fx.newId(), fx.newId()];
            const chatId = await chatOf(org, ann, [bob, cem], agentKey, asked);
            for (const reader of [bob, cem]) expect(await opens(org, reader, ann, chatId)).to.deep.equal({ readable: [], undecided: [] });
          });
        it(`${where} with nothing of a thread: the chat opens it to those it is shared with`, async () => {
          const [org, ann, bob, eve] = [fx.newId(), fx.newId(), fx.newId(), fx.newId()];
          const chatId = await chatOf(org, ann, [bob], agentKey, {});
          expect((await opens(org, bob, ann, chatId)).readable).to.deep.equal(['made-file']);
          expect((await opens(org, eve, ann, chatId)).readable).to.deep.equal([]);
        });
      }

      describe('through another chat it is held in', () => {
        let org: string, ann: string, bob: string, cem: string;
        beforeEach(() => ([org, ann, bob, cem] = [fx.newId(), fx.newId(), fx.newId(), fx.newId()]));
        const threads = [['with nothing of a thread', {}], ['with a question asked in a thread', { content: LINES }]] as const;
        const attaching = (over: object = {}): NewMessage => ({ ...question('with a file'), authorUserId: ann, attachments: [{ recordId: OWN, recordName: 'f' }], ...over }) as unknown as NewMessage;
        const nobody = { authorUserId: undefined };
        const add = (chatId: string, rows: NewMessage[]) => inOrg(org, () => repo.appendMessages(chatId, org, rows), ann);
        /** Whether each of the two chats, one of them with a thread's text, opens Ann's file, made in chat `madeIn`, to Cem once `rows` are in it. */
        const openIn = async (rows: () => Promise<NewMessage[]>, { madeIn = fx.newId(), then = (chatId: string) => Promise.resolve(chatId) }: { madeIn?: string | null; then?: (chatId: string) => Promise<string> } = {}): Promise<boolean[]> => {
          const out: boolean[] = [];
          for (const [, asked] of threads) {
            const chatId = await chatOf(org, ann, [bob, cem], undefined, asked);
            await add(chatId, await rows());
            const holding = await then(chatId);
            const conversationId = madeIn === 'here' ? holding : madeIn === 'the original' ? chatId : madeIn;
            const { readable } = await inOrg(org, () => filesReadableThroughChats(realGuards(), org, { readerId: cem, teamIds: [], files: [{ recordId: OWN, ownerId: ann, ...(conversationId && { conversationId }) }] }), cem);
            out.push(readable.includes(OWN));
            // The next one is asked about alone.
            for (const id of new Set([chatId, holding])) await unshare(id);
          }
          return out;
        };
        const share = (chatId: string) =>
          inOrg(org, () => repo.setSharing({ kind: 'chat' }, chatId, { isShared: true, sharedWith: [{ userId: cem, accessLevel: 'read' }], orgId: org }), ann);
        const unshare = (chatId: string) => inOrg(org, () => repo.setSharing({ kind: 'chat' }, chatId, { isShared: false, sharedWith: [], orgId: org }), ann);
        const citing = async (): Promise<NewMessage[]> => {
          const [citation] = await inOrg(org, () => repo.createCitations([{ content: 'c', chunkIndex: 0, citationType: 't', metadata: { orgId: org, recordId: OWN, connector: 'ATTACHMENTS', mimeType: 'm', recordName: 'n', origin: 'UPLOAD' } } as never]), ann);
          return plainTurn('citing', { citations: [{ citationId: citation!._id }] });
        };

        it('one its maker attached there is open, wherever it was made', async () => {
          expect(await openIn(async () => [attaching()])).to.deep.equal([true, true]);
          // As the durable harness stores it: a note on a question that names nobody.
          expect(await openIn(async () => [attaching({ ...nobody, filesPutBy: [{ recordId: OWN, userId: ann }] })])).to.deep.equal([true, true]);
          expect(await openIn(async () => [attaching()], { madeIn: 'here' })).to.deep.equal([true, true]);
        });

        it('one only made there, or only cited there, is not open where a thread came with a question', async () => {
          expect(await openIn(async () => [], { madeIn: 'here' })).to.deep.equal([true, false]);
          expect(await openIn(citing)).to.deep.equal([true, false]);
        });

        it('one somebody else attached there is not open', async () => {
          expect(await openIn(async () => [attaching({ authorUserId: bob })])).to.deep.equal([false, false]);
          expect(await openIn(async () => [attaching({ filesPutBy: [{ recordId: OWN, userId: bob }] })])).to.deep.equal([false, false]);
        });

        /** Ann's copy of the chat, shared with Cem in its place. */
        const copy = async (chatId: string): Promise<string> => {
          const rows = await inOrg(org, () => repo.listMessages(chatId, { orgId: org }), ann);
          const { chatId: made } = await copied(org, ann, { chatId, lastAnswer: rows.at(-1)!.dto._id });
          await share(made);
          await unshare(chatId);
          return made;
        };

        it('one a copy only cites is not open where a thread came with a question', async () => {
          expect(await openIn(citing, { then: copy, madeIn: 'the original' })).to.deep.equal([true, false]);
        });

        it("one a copy holds, whoever attached it in the original, is not open where a thread came with a question; one attached to the copy is", async () => {
          const answer = plainTurn('after')[1]!;
          for (const by of [{}, nobody, { authorUserId: bob }])
            expect((await openIn(async () => [attaching(by), answer], { then: copy }))[1], JSON.stringify(by)).to.equal(false);
          expect((await openIn(async () => [attaching(), answer], { then: copy }))[0], 'with nothing of a thread').to.equal(true);
          expect(await openIn(async () => [answer], { then: async (chatId) => { const made = await copy(chatId); await add(made, [attaching()]); return made; } })).to.deep.equal([true, true]);
        });

        it('a note filled in later, and a question that names nobody, do not say that its maker attached it', async () => {
          expect(await openIn(async () => [attaching({ filesPutBy: [{ recordId: OWN, userId: ann, assumed: true }] })])).to.deep.equal([true, false]);
          expect(await openIn(async () => [attaching(nobody)])).to.deep.equal([true, false]);
        });

        it('nor does it in a chat whose hand-over was filled in later', async () => {
          for (const [by, there] of [[nobody, false], [{ authorUserId: ann }, true]] as const) {
            const out: boolean[] = [];
            for (const [, asked] of threads) {
              const chatId = await inOrg(org, async () => {
                const { _id } = await repo.openSession(
                  { orgId: org, userId: ann, initiator: ann, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat', metadata: { handedOver: [{ from: bob, seq: 1, filled: true }] } } as never,
                  attaching({ ...by, ...asked }),
                );
                return _id;
              }, ann);
              await share(chatId);
              const { readable } = await inOrg(org, () => filesReadableThroughChats(realGuards(), org, { readerId: cem, teamIds: [], files: [{ recordId: OWN, ownerId: ann, conversationId: fx.newId() }] }), cem);
              out.push(readable.includes(OWN));
              await unshare(chatId);
            }
            expect(out, JSON.stringify(by)).to.deep.equal([true, there]);
          }
        });

        it('in a chat handed over since, what its maker attached while it was theirs is open, and what the next owner attached is not', async () => {
          const toBob = async (chatId: string): Promise<string> => {
            await inOrg(org, async () => expect(await repo.transferOwners(org, [chatId], ann, bob)).to.deep.equal([chatId]), bob);
            return chatId;
          };
          for (const by of [{}, { ...nobody, filesPutBy: [{ recordId: OWN, userId: ann }] }])
            expect(await openIn(async () => [attaching(by)], { then: toBob }), JSON.stringify(by)).to.deep.equal([true, true]);
          expect(await openIn(async () => [attaching(nobody)], { then: toBob }), 'nobody named').to.deep.equal([true, false]);
          expect(await openIn(async () => [attaching({ filesPutBy: [{ recordId: OWN, userId: bob }] })], { then: toBob }), 'noted for the next owner').to.deep.equal([false, false]);
          for (const by of [nobody, { authorUserId: bob }]) {
            const nextOwners = async (chatId: string) => (await add(await toBob(chatId), [attaching(by)]), chatId);
            expect(await openIn(async () => [], { then: nextOwners }), 'attached by the next owner').to.deep.equal([false, false]);
            expect(await openIn(async () => [], { madeIn: 'here', then: nextOwners }), 'made there before').to.deep.equal([true, false]);
          }
        });

        it('a file nobody made in a chat is open as ever', async () => {
          expect(await openIn(async () => [attaching()], { madeIn: null })).to.deep.equal([true, true]);
          expect(await openIn(citing, { madeIn: null })).to.deep.equal([true, true]);
        });
      });
    });

    describe('a chat shared with someone, its question kept as typed and asked in a thread, then a next one in the web app', () => {
      /** A next question that quotes the thread's answer. */
      const QUOTING = 'Quoted excerpt:\n"""\nthreaded answered\n"""\n\nquoting asked';
      const handled = async (org: string, user: string, handler: unknown, req: object): Promise<Record<string, any>> => {
        accessCheckBreakers.reset();
        const ai = new FakeAIBackend();
        ai.install();
        ai.replyWith(/\/chat\/records\/access/, access([]));
        const out: { body?: Record<string, any>; error?: unknown } = {};
        const res = { status: () => res, json: (body: Record<string, any>) => ((out.body = body), res), end: () => res, setHeader: () => res };
        await inOrg(
          org,
          () =>
            (handler as (...args: unknown[]) => Promise<unknown>)(
              { headers: { authorization: 'Bearer token' }, params: {}, body: {}, query: {}, user: { userId: user, orgId: org, email: 'x@example.com' }, context: { requestId: 'req-3' }, ...req },
              res,
              (error: unknown) => (out.error = error),
            ),
          user,
        );
        sinon.restore();
        if (out.error) throw out.error instanceof Error ? out.error : new Error('refused', { cause: out.error });
        return out.body!;
      };

      /** `ann` asks through the streaming handler, and the AI service answers `answer`, calling all it used known. */
      const answered = async (org: string, ann: string, chat: ToldChat, answer: string, body: Record<string, unknown>, frames?: string[]): Promise<Record<string, unknown>> => {
        accessCheckBreakers.reset();
        const ai = new FakeAIBackend();
        ai.install();
        ai.replyWith(/\/chat\/records\/access/, access([]));
        const handler = (chat.agentKey ? addMessageStreamToAgentConversation : addMessageStream)(appConfig, turnDeps({ appConfig })) as unknown as (...args: never[]) => unknown;
        const res = new FakeSSEResponse();
        let refused: unknown;
        const done = inOrg(
          org,
          () =>
            behindGuard(
              realGuards(),
              'send',
              ((req: never, response: never, next: never) => {
                if ('slackThread' in body) void threadTurn(req, response, (() => undefined) as never);
                return handler(req, response, next);
              }) as never,
              kindOf(chat),
            )(
              { headers: { authorization: 'Bearer token' }, params: paramsOf(chat), body: { chatMode: 'quick', ...body }, query: {}, user: { userId: ann, orgId: org, email: 'ann@example.com' }, context: { requestId: 'req-4' } } as never,
              res as never,
              ((error: unknown) => (refused = error)) as never,
            ),
          ann,
        );
        for (let i = 0; i < 400 && ai.streamCalls.length === 0 && refused === undefined; i += 1) await new Promise((resolve) => setTimeout(resolve, 10));
        expect(refused).to.equal(undefined);
        const sent = ai.streamCalls[0]!.body as Record<string, unknown>;
        ai.send('TEXT_MESSAGE_CONTENT', { runId: 'run-root', messageId: 'm1', delta: answer });
        ai.send('RUN_FINISHED', { runId: 'run-root', result: { answer, citations: [], confidence: 'High', sourcesRead: known.sourcesRead, label: { complete: true, sources: [] } } });
        ai.finish();
        await done;
        // The last frame is written once the answer is stored.
        if (frames) {
          await res.ended;
          frames.push(res.body);
        }
        sinon.restore();
        expect(res.body).to.contain(answer);
        const isStored = async () => (await inOrg(org, () => repo.listMessages(chat.chatId, { orgId: org }), ann)).some(({ dto }) => dto.content === answer);
        for (let i = 0; i < 400 && !(await isStored()); i += 1) await new Promise((resolve) => setTimeout(resolve, 10));
        return sent;
      };

      /** The chat, its rows as the chat loop's handlers or the durable harness's writer store them. */
      const threaded = async (org: string, ann: string, bob: string, loop: 'chat loop' | 'durable harness', kind: 'chat' | 'agent'): Promise<ToldChat> => {
        const chat = await inOrg(
          org,
          async (): Promise<ToldChat> => {
            const { _id } = await repo.openSession(
              { orgId: org, userId: ann, initiator: ann, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', ...(kind === 'agent' ? ofAgent : { sessionType: 'chat' }) } as never,
              plainTurn('plover', known)[0]!,
            );
            await repo.setSharing(kind === 'agent' ? { kind: 'agent', agentKey: AGENT } : { kind: 'chat' }, _id, { isShared: true, sharedWith: [{ userId: bob, accessLevel: 'read' }], orgId: org });
            const [row] = await repo.appendMessages(_id, org, [plainTurn('plover', known)[1]!]);
            return { chatId: _id, lastAnswer: row!._id, ...(kind === 'agent' && { agentKey: AGENT }) };
          },
          ann,
        );
        if (loop === 'chat loop') {
          const sent = await answered(org, ann, chat, 'threaded answered', { query: formatUntrustedThreadContextQuery('threaded asked', ['Bob: threadonly']), slackThread: { channel: 'C0123456789', threadTs: '1792183630.868055' } });
          expect(sent.query).to.contain('threadonly');
          await answered(org, ann, chat, 'following answered', { query: 'following asked' });
          await answered(org, ann, chat, 'quoting answered', { query: QUOTING });
        } else {
          registerAppUpstreams(appConfig);
          const store = (rows: NewMessage[]) => inOrg(org, () => repo.appendMessages(chat.chatId, org, rows), ann);
          await store(plainTurn('threaded', { sourcesRead: known.sourcesRead, sourcesGiven: withUnnamedWords({ recordIds: [], complete: true }) }));
          for (const [name, asked] of [['following', 'following asked'], ['quoting', QUOTING]] as const) {
            accessCheckBreakers.reset();
            const ai = new FakeAIBackend();
            ai.install();
            ai.replyWith(/\/chat\/records\/access/, access([]));
            const checked = await inOrg(org, () => senderHistoryCheck(() => appConfig)({ orgId: org, actorId: ann, sessionId: chat.chatId, ...(chat.agentKey && { agentKey: chat.agentKey }) } as never), ann);
            sinon.restore();
            await store(plainTurn(name, { sourcesRead: known.sourcesRead, sourcesGiven: checked!.given }, { content: asked }));
          }
        }
        const rows = (await inOrg(org, () => repo.listMessages(chat.chatId, { orgId: org }), ann)).map(({ dto }) => dto);
        expect(rows.map((row) => row.content)).to.deep.equal(['plover asked', 'plover answered', 'threaded asked', 'threaded answered', 'following asked', 'following answered', QUOTING, 'quoting answered']);
        return { ...chat, lastAnswer: rows.at(-1)!._id };
      };

      const NAMES = ['plover', 'threaded', 'following', 'quoting'];
      const named = (rows: ReadonlyArray<{ content?: unknown }>): string[] => NAMES.filter((name) => rows.some((row) => row.content === `${name} answered`));

      /** The same chat as a release before the typed words were kept alone stored it: its rows say nothing of what was read. */
      const storedBefore = async (org: string, ann: string, bob: string, form: string, kind: 'chat' | 'agent'): Promise<ToldChat> =>
        inOrg(
          org,
          async (): Promise<ToldChat> => {
            const { _id } = await repo.openSession(
              { orgId: org, userId: ann, initiator: ann, title: form.slice(0, 100), lastActivityAt: Date.now(), status: 'Complete', ...(kind === 'agent' ? ofAgent : { sessionType: 'chat' }) } as never,
              plainTurn('plover')[0]!,
            );
            await repo.setSharing(kind === 'agent' ? { kind: 'agent', agentKey: AGENT } : { kind: 'chat' }, _id, { isShared: true, sharedWith: [{ userId: bob, accessLevel: 'read' }], orgId: org });
            const rows = await repo.appendMessages(_id, org, [
              plainTurn('plover')[1]!,
              ...plainTurn('threaded', {}, { content: form }),
              ...plainTurn('following'),
              ...plainTurn('quoting', {}, { content: QUOTING }),
            ]);
            return { chatId: _id, lastAnswer: rows.at(-1)!._id, ...(kind === 'agent' && { agentKey: AGENT }) };
          },
          ann,
        );

      /** What each view of the chat shows `user` of its three answers. */
      const seenBy = async (org: string, ann: string, user: string, chat: ToldChat): Promise<Record<string, string[]>> => {
        /** A view that refuses the reader the whole chat. */
        const refusedAs = (error: unknown): string[] => {
          sinon.restore();
          if (!/NotFoundError: Conversation n/.test(String(error))) throw error;
          return ['refused'];
        };
        const pageOf = async () => named(await shownTo(org, user, chat));
        const page = await pageOf();
        /** Whether a view holds the thread's answer anywhere, the question that quotes it included. */
        const quotes = (view: unknown): string[] => (JSON.stringify(view).includes('threaded answered') ? ['threaded'] : []);
        const pageQuotes = quotes(await pageShownTo(org, user, chat));
        const newestQuotes = quotes(await pageShownTo(org, user, chat, [], 2));
        /** The views that hold what the thread itself said. */
        const holding: string[] = [];
        const look = (name: string, view: unknown): void => {
          const at = (v: unknown, path: string): string[] =>
            typeof v === 'string' ? (/threadonly|SLACK THREAD|Slack thread context/.test(v) ? [path] : []) : v && typeof v === 'object' ? Object.entries(JSON.parse(JSON.stringify(v)) as object).flatMap(([k, x]) => at(x, `${path}.${k}`)) : [];
          holding.push(...at(view, name));
        };
        look('page', await pageShownTo(org, user, chat));
        look('page of the newest', await pageShownTo(org, user, chat, [], 2));
        const newest = named(await shownTo(org, user, chat, [], 1));
        const viewer = viewerOf(user, org);
        const reading = async <T>(read: () => Promise<T>): Promise<T> => {
          accessCheckBreakers.reset();
          const ai = new FakeAIBackend();
          ai.install();
          ai.replyWith(/\/chat\/records\/access/, access([]));
          visibility.configureVisibility({ appConfig: () => appConfig });
          try {
            return await inOrg(org, read, user);
          } finally {
            sinon.restore();
          }
        };
        const rows = (await inOrg(org, () => repo.listMessages(chat.chatId, { orgId: org }), user)).map(({ dto }) => dto);
        const session = { _id: chat.chatId, orgId: org, userId: ann, initiator: ann, isShared: true, sharedWith: [{ userId: rows.length > 0 && user !== ann ? user : ann, accessLevel: 'read' }], ...(chat.agentKey && ofAgent) };
        const stored = await reading(() => redactWithTurns(appConfig, viewer, rows as never[], () => ann));
        const one: string[] = [];
        for (const name of NAMES) {
          const { seq } = rows.find((row) => row.content === `${name} answered`)!;
          if (await reading(() => storedAnswerShown(appConfig, viewer, chat.chatId, seq as number, () => ann))) one.push(name);
        }
        const ended = await reading(() => searchUtils.redactRunConversationFor(appConfig, viewer, { ...session, messages: rows } as never, { citationsDecided: false, checkFailed: false }));
        const frame = await reading(async () =>
          searchUtils.conversationForViewer(appConfig, viewer, (await searchUtils.attachPopulatedCitations(await repo.findById(chat.chatId), [], [], null, user)) as never));
        for (const [name, view] of Object.entries({ 'end of a run': ended, "a turn's frame": frame })) look(name, view);
        const finds = async (archived: boolean): Promise<string[]> => {
          const out: string[] = [];
          for (const name of [...NAMES, 'threadonly']) {
            const req = { query: { search: name === 'threadonly' ? name : `${name} answered`, page: '1', limit: '20', ...(!archived && { source: user === ann ? 'owned' : 'shared' }) } };
            visibility.configureVisibility({ appConfig: () => appConfig });
            const { conversations } = await handled(org, user, archived
              ? behind(realGuards().listScope('chat', { archived: 'only' }), searchArchivedConversations(appConfig) as never)
              : behind(realGuards().listScope('any', { includeOwned: user === ann, includeShared: user !== ann, archived: 'exclude' }), getAllConversations as never), req);
            if ((conversations as Array<{ _id: unknown }>).some((c) => String(c._id) === chat.chatId)) out.push(name);
          }
          return out;
        };
        const found = await finds(false);
        /** The answers whose words a list's response holds anywhere; the chat is in it. */
        const lists = async (handler: unknown, kind: 'chat' | 'agent' | 'any', scope: object, req: object = {}): Promise<string[]> => {
          visibility.configureVisibility({ appConfig: () => appConfig });
          const text = JSON.stringify(await handled(org, user, behind(realGuards().listScope(kind, scope as never), handler as never), { query: { page: '1', limit: '20' }, params: { ...(chat.agentKey && { agentKey: chat.agentKey }) }, ...req }));
          listed.push(text.includes(chat.chatId));
          look('a list', text);
          return NAMES.filter((name) => text.includes(`${name} answered`));
        };
        const listed: boolean[] = [];
        const history = chat.agentKey
          ? await lists(getAllAgentConversations, 'agent', { shareRows: 'never', sharedWithMeList: true, archived: 'exclude' })
          : await lists(getAllConversations, 'any', { includeOwned: user === ann, includeShared: user !== ann, archived: 'exclude' }, { query: { page: '1', limit: '20', source: user === ann ? 'owned' : 'shared' } });
        const copy = await copied(org, user, chat).catch(refusedAs);
        const ofCopy: Record<string, string[]> = Array.isArray(copy)
          ? { 'a copy': copy }
          : await (async () => {
              const shown = await pageShownTo(org, user, copy);
              look('a copy', shown);
              look('the copied chat', await inOrg(org, () => repo.findById(copy.chatId), user));
              const toldNext = await told('follow-up', org, user, copy);
              look("the model of a copy's next turn", toldNext);
              const next = named(toldNext);
              sinon.restore();
              const sent = JSON.stringify(await sentFor('follow-up', org, user, copy, { query: 'Quoted excerpt:\n"""\nplover answered\n"""\n\nwhat of it' }));
              sinon.restore();
              return {
                'a copy': named(shown),
                'the quote in a copy': quotes(shown),
                "the model of a copy's next turn": next,
                'all a model is sent for a question that quotes': NAMES.filter((name) => sent.includes(`${name} answered`)),
              };
            })();
        await handled(org, ann, behindGuard(realGuards(), 'archiveSelf', (chat.agentKey ? archiveAgentConversation : archiveConversation) as never, kindOf(chat)), { params: paramsOf(chat) });
        const archive = await finds(true);
        const archivedPage = await pageOf().catch(refusedAs);
        const archivedList = await lists(chat.agentKey ? listAllArchivesAgentConversation() : listAllArchivesConversation(appConfig), kindOf(chat), { archived: 'only' });
        visibility.resetVisibility();
        return {
          page, 'page of the newest': newest, 'stored rows': named(stored as never[]), 'one stored row': one,
          'end of a run': named((ended as { messages: never[] }).messages), "a turn's frame": named((frame as { messages: never[] }).messages),
          search: found, ...ofCopy, 'search of the archive': archive, 'an archived page': archivedPage,
          'the quote on the page': pageQuotes, 'the quote on the newest page': newestQuotes,
          'the quote at the end of a run': quotes(ended), "the quote in a turn's frame": quotes(frame),
          'the chat list': history, 'the archive list': archivedList, 'in the lists': listed.map(String), 'the words of the thread': holding,
        };
      };

      for (const kind of ['chat', 'agent'] as const)
        it(`${kind === 'agent' ? "an agent's chat" : 'a plain chat'}: a step on a page without its run's answer goes with that answer`, async () => {
          const org = fx.newId(), ann = fx.newId(), bob = fx.newId();
          const made = (inThread: boolean) => inOrg(org, async (): Promise<ToldChat> => {
            const { _id } = await repo.openSession(
              { orgId: org, userId: ann, initiator: ann, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', ...(kind === 'agent' ? ofAgent : { sessionType: 'chat' }) } as never,
              { ...question('threaded asked'), authorUserId: ann, ...(inThread && { carriedThread: true }) } as never,
            );
            await repo.setSharing(kind === 'agent' ? { kind: 'agent', agentKey: AGENT } : { kind: 'chat' }, _id, { isShared: true, sharedWith: [{ userId: bob, accessLevel: 'read' }], orgId: org });
            const rows = await repo.appendMessages(_id, org, [
              { messageType: 'tool_call', content: 'stepwords', runId: 'run-1', requestedBy: ann, createdAt: new Date(), updatedAt: new Date(), tools: [{ toolName: 'ask_user_question', toolResult: { question: 'stepwords' } }] } as never,
              plainTurn('threaded', { ...known, ...(inThread && { sourcesGiven: withUnnamedWords({ recordIds: [], complete: true }) }), runId: 'run-1', requestedBy: ann })[1]!,
            ]);
            return { chatId: _id, lastAnswer: rows.at(-1)!._id, ...(kind === 'agent' && { agentKey: AGENT }) };
          }, ann);
          const stepOf = async (user: string, chat: ToldChat) => {
            const cut = await pageShownTo(org, user, chat, [], 1, 2);
            expect(cut.map((m) => m.messageType)).to.deep.equal(['tool_call']);
            const whole = await pageShownTo(org, user, chat);
            return {
              reason: cut[0]!.answerHidden?.reason,
              words: JSON.stringify(cut).includes('stepwords') || JSON.stringify(whole).includes('stepwords'),
              asItsAnswer: [whole.find((m) => m.messageType === 'tool_call'), whole.at(-1)].every((m) => m!.answerHidden?.reason === cut[0]!.answerHidden?.reason),
            };
          };
          const [threaded, typed] = [await made(true), await made(false)];
          expect(await stepOf(bob, threaded)).to.deep.equal({ reason: 'sources_not_known', words: false, asItsAnswer: true });
          expect(await stepOf(bob, typed)).to.deep.equal({ reason: undefined, words: false, asItsAnswer: true });
          for (const chat of [threaded, typed]) expect(await stepOf(ann, chat)).to.deep.equal({ reason: undefined, words: true, asItsAnswer: true });
        });

      for (const loop of ['chat loop', 'durable harness'] as const)
        for (const kind of ['chat', 'agent'] as const)
          it(`${loop}, ${kind === 'agent' ? "an agent's chat" : 'a plain chat'}: who asked reads all in every view, the other person none given from the thread or after it`, async () => {
            const org = fx.newId(), ann = fx.newId(), bob = fx.newId();
            const own = await seenBy(org, ann, ann, await threaded(org, ann, bob, loop, kind));
            const other = await seenBy(org, ann, bob, await threaded(org, ann, bob, loop, kind));
            const VIEWS = ['page', 'stored rows', 'one stored row', 'end of a run', "a turn's frame"];
            for (const view of VIEWS) {
              expect(own[view], view).to.deep.equal(NAMES);
              expect(other[view], view).to.deep.equal(['plover']);
            }
            for (const view of Object.keys(own).filter((name) => name.startsWith('the quote')))
              expect(own[view], view).to.deep.equal(['threaded']);
            for (const [view, names] of Object.entries(other)) {
              expect(names, view).to.not.include('threaded');
              expect(names, view).to.not.include('following');
              expect(names, view).to.not.include('quoting');
            }
          });

      for (const [form, content] of [['others write in', asked], ['its person is alone in', alone]] as const)
        for (const kind of ['chat', 'agent'] as const)
          it(`stored by an earlier release, of a thread ${form}, ${kind === 'agent' ? "an agent's chat" : 'a plain chat'}: the other person is given none of it, nor of the thread's words`, async () => {
            const org = fx.newId(), ann = fx.newId(), bob = fx.newId();
            const own = await seenBy(org, ann, ann, await storedBefore(org, ann, bob, content, kind));
            const other = await seenBy(org, ann, bob, await storedBefore(org, ann, bob, content, kind));
            expect(own.page).to.deep.equal(NAMES);
            // Rows as they are stored, before the page puts each after the ones it was given: only the thread's own answer.
            const { 'stored rows': stored, 'one stored row': one, ...views } = other;
            for (const rows of [stored, one]) expect(rows).to.not.include('threaded');
            for (const [view, names] of Object.entries(views))
              for (const name of ['threaded', 'following', 'quoting', 'threadonly']) expect(names, view).to.not.include(name);
            expect(other['the words of the thread']).to.deep.equal([]);
            expect(own['the words of the thread']).to.deep.equal([]);
          });

      type Turns = (name: string) => NewMessage[];
      /**
       * A chat of `ann`'s stored by an earlier release and `cem`'s since: his turn, hers (`between`) and two more of his,
       * each answer with `lists`. The answers he and a third person read there, in his copy of it and in a copy of that.
       */
      const handedOn = async (kind: 'chat' | 'agent', lists: object, between: (hers: Turns, his: Turns) => NewMessage[]) => {
        const org = fx.newId(), ann = fx.newId(), cem = fx.newId(), eve = fx.newId();
        const his: Turns = (name) => plainTurn(name, { ...lists, requestedBy: cem }, { authorUserId: cem });
        const hers: Turns = (name) => plainTurn(name, { ...known, requestedBy: ann }, { authorUserId: ann });
        const chat = await inOrg(org, async (): Promise<ToldChat> => {
          const { _id } = await repo.openSession(
            { orgId: org, userId: ann, initiator: ann, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', ...(kind === 'agent' ? ofAgent : { sessionType: 'chat' }) } as never,
            his('early')[0]!,
          );
          await repo.appendMessages(_id, org, [his('early')[1]!, ...between(hers, his), ...his('after'), ...his('second')]);
          expect(await repo.transferOwners(org, [_id], ann, cem)).to.deep.equal([_id]);
          return { chatId: _id, lastAnswer: '', ...(kind === 'agent' && { agentKey: AGENT }) };
        }, cem);
        /** What he and `eve` read of it. */
        const readOf = async (of: ToldChat) => {
          const [own, third] = [await pageShownTo(org, cem, of), await pageShownTo(org, eve, of)].map((rows) =>
            ['early', 'after', 'second', 'later', 'last'].filter((name) => answersOf(rows, name).length > 0));
          return { own, third };
        };
        return { org, ann, cem, eve, chat, readOf };
      };
      const copiedOn = async (kind: 'chat' | 'agent', ...of: [lists: object, between: (hers: Turns, his: Turns) => NewMessage[]]) => {
        const { org, cem, eve, chat, readOf } = await handedOn(kind, ...of);
        const readIn = async (of: ToldChat) => {
          await inOrg(org, () => repo.setSharing(kind === 'agent' ? { kind: 'agent', agentKey: AGENT } : { kind: 'chat' }, of.chatId, { isShared: true, sharedWith: [{ userId: eve, accessLevel: 'read' }], orgId: org }), cem);
          return readOf(of);
        };
        const copyOf = async (of: ToldChat, next: string): Promise<ToldChat> => {
          const rows = await inOrg(org, () => repo.listMessages(of.chatId, { orgId: org }), cem);
          const copy = await copied(org, cem, { ...of, lastAnswer: rows.at(-1)!.dto._id });
          await answered(org, cem, copy, `${next} answered`, { query: `${next} asked` });
          return copy;
        };
        const inChat = await readIn(chat);
        const copy = await copyOf(chat, 'later');
        return { inChat, inCopy: await readIn(copy), inCopyOfCopy: await readIn(await copyOf(copy, 'last')) };
      };
      const HIS = ['early', 'after', 'second'];
      const label = { v: 1, complete: true, sources: [] };

      for (const kind of ['chat', 'agent'] as const) {
        const where = `${kind === 'agent' ? "an agent's chat" : 'a plain chat'} stored by an earlier release that is someone else's since, copied by them`;
        for (const [first, content] of [["a thread's question", asked], ['a typed one', 'threaded asked']] as const)
          for (const [says, lists] of [['its lists', known], ['its lists and its label', { ...known, label }], ['its label alone', { label }], ['nothing', {}]] as const)
            it(`${where}, after ${first}: their own answers, known by ${says}, as they and a third person read them`, async () => {
              const third = content === asked ? ['early'] : HIS;
              // An answer that does not list what it was given is not known in a copy, whatever came before it.
              const inCopy = 'sourcesGiven' in lists ? third : [];
              expect(await copiedOn(kind, lists, (hers) => [{ ...hers('threaded')[0]!, content }, hers('threaded')[1]!])).to.deep.equal({
                inChat: { own: HIS, third },
                inCopy: { own: [...HIS, 'later'], third: inCopy },
                inCopyOfCopy: { own: [...HIS, 'later', 'last'], third: inCopy },
              });
            });

        for (const [first, content] of [["a thread's question", asked], ['a typed one', 'threaded asked']] as const) {
          it(`${where}, after ${first} whose turn failed: their own answers as they and a third person read them`, async () => {
            const third = content === asked ? ['early'] : HIS;
            expect(await copiedOn(kind, known, (hers) => [{ ...hers('threaded')[0]!, content }, { ...hers('threaded')[1]!, messageType: 'error', content: 'It failed.' }])).to.deep.equal({
              inChat: { own: HIS, third },
              inCopy: { own: [...HIS, 'later'], third },
              inCopyOfCopy: { own: [...HIS, 'later', 'last'], third },
            });
          });

          it(`${where}, more than a batch of rows after ${first}: their own answers as they and a third person read them`, async () => {
            const between = (hers: Turns, his: Turns) => [
              { ...hers('threaded')[0]!, content },
              hers('threaded')[1]!,
              ...Array.from({ length: FORK_COPY_BATCH_SIZE / 2 }, (_, i) => his(`filling ${String(i)}`)).flat(),
            ];
            // The newest page holds no row from before them.
            const own = ['after', 'second'];
            const third = content === asked ? [] : own;
            expect(await copiedOn(kind, known, between)).to.deep.equal({
              inChat: { own, third },
              inCopy: { own: [...own, 'later'], third },
              inCopyOfCopy: { own: [...own, 'later', 'last'], third },
            });
          });
        }
      }

      for (const [first, content] of [["a thread's question", asked], ['a typed one', 'threaded asked']] as const) {
        const third = content === asked ? ['early'] : HIS;
        for (const kind of ['chat', 'agent'] as const)
          it(`${kind === 'agent' ? "an agent's chat" : 'a plain chat'} stored by an earlier release that is someone else's since, after ${first} nothing answered: their own answers as they and a third person read them`, async () => {
            expect(await copiedOn(kind, known, (hers) => [{ ...hers('threaded')[0]!, content }])).to.deep.equal({
              inChat: { own: HIS, third },
              inCopy: { own: [...HIS, 'later'], third },
              inCopyOfCopy: { own: [...HIS, 'later', 'last'], third },
            });
          });

        for (const how of ['answered', 'not answered'] as const)
          it(`a chat stored by an earlier release that is someone else's since, after ${first} ${how}: the newest rows as a third person reads them, the page of its owner and what their model is given`, async () => {
            const { org, cem, eve, chat } = await handedOn('chat', known, (hers) => [{ ...hers('threaded')[0]!, content }, ...(how === 'answered' ? [hers('threaded')[1]!] : []), ...hers('hers')]);
            const names = (rows: Array<{ content: string }>) => ['early', 'hers', 'after', 'second'].filter((name) => answersOf(rows, name).length > 0);
            await inOrg(org, () => repo.setSharing({ kind: 'chat' }, chat.chatId, { isShared: true, sharedWith: [{ userId: eve, accessLevel: 'read' }], orgId: org }), cem);
            const newest = names(await pageShownTo(org, eve, chat, [], 4));
            const owner = names(await pageShownTo(org, cem, chat));
            expect({ newest, owner, model: names(await told('follow-up', org, cem, chat)) }).to.deep.equal(
              content === asked
                ? { newest: [], owner: HIS, model: HIS }
                : { newest: ['after', 'second'], owner: ['early', 'hers', 'after', 'second'], model: HIS },
            );
          });

        if (fx.branches) for (const how of ['answered', 'failed', 'not answered'] as const)
          for (const [says, lists] of [['its lists', known], ['its lists and its label', { ...known, label }], ['its label alone', { label }], ['nothing', {}]] as const)
            it(`the branch Compare makes of a chat stored by an earlier release that is someone else's since, after ${first} ${how}, known by ${says}: their own answers as they and a third person read them`, async () => {
              const { org, cem, eve, chat, readOf } = await handedOn('chat', lists, (hers) => {
                const [question, answer] = [{ ...hers('threaded')[0]!, content }, hers('threaded')[1]!];
                return how === 'answered' ? [question, answer] : how === 'failed' ? [question, { ...answer, messageType: 'error', content: 'It failed.' }] : [question];
              });
              const rows = await inOrg(org, () => repo.listMessages(chat.chatId, { orgId: org }), cem);
              const compared = rows.find(({ dto }) => dto.content === 'second asked')!.dto._id;
              const made = await handled(org, cem, behindGuard(realGuards(), 'read', compareHandlers().createCompareBranchHandler() as never, 'chat'), { params: { conversationId: chat.chatId }, body: { userMessageId: compared } });
              const branch = { ...chat, chatId: String(made.branchConversationId) };
              sinon.stub(ConversationSharing.prototype as unknown as { assertOrgUsers: () => Promise<void> }, 'assertOrgUsers').resolves();
              await handled(org, cem, behindGuard(realGuards(), 'manageSharing', shareConversationById(appConfig) as never, 'chat'), { params: { conversationId: branch.chatId }, body: { userIds: [eve] } });
              expect(await readOf(branch)).to.deep.equal({ own: ['early', 'after'], third: third.filter((name) => name !== 'second') });
            });
      }

      for (const [form, content] of [['others write in', asked], ['its person is alone in', alone]] as const)
        for (const kind of ['chat', 'agent'] as const) {
          it(`stored by an earlier release, of a thread ${form}, ${kind === 'agent' ? "an agent's chat" : 'a plain chat'}, and someone else's since: the frames of their own turn hold nothing of the thread`, async () => {
            const org = fx.newId(), ann = fx.newId(), bob = fx.newId(), cem = fx.newId();
            const chat = await storedBefore(org, ann, bob, content, kind);
            expect(await inOrg(org, () => repo.transferOwners(org, [chat.chatId], ann, cem), cem)).to.deep.equal([chat.chatId]);
            const frames: string[] = [];
            const sent = await answered(org, cem, chat, 'next answered', { query: 'next asked' }, frames);
            expect(frames[0], 'the last frame holds the chat').to.match(/"RUN_FINISHED".*plover asked/);
            for (const out of [frames[0]!, JSON.stringify(sent)]) {
              expect(out).to.not.match(/threadonly|SLACK THREAD|Slack thread context/);
              for (const name of ['threaded', 'following']) expect(out).to.not.include(`${name} answered`);
            }
            if (kind === 'chat') return;
            const remove = (req: never, res: never, next: never) => {
              sinon.stub(conversationArtifacts, 'deleteConversationArtifacts').resolves();
              return behindGuard(realGuards(), 'delete', deleteAgentConversationByIdWith(appConfig) as never, 'agent')(req, res, next);
            };
            const { conversation } = await handled(org, cem, remove, { params: paramsOf(chat) });
            expect(conversation).to.include({ title: UNTITLED_CHAT, _id: chat.chatId });
            expect(JSON.stringify(conversation)).to.not.match(/threadonly|SLACK THREAD|Slack thread context/);
          });

          // The project's list holds plain chats only.
          if (kind === 'chat') it(`stored by an earlier release, of a thread ${form}: its project's list names it for nobody by the thread's words`, async () => {
            const org = fx.newId(), ann = fx.newId(), bob = fx.newId(), eve = fx.newId(), projectId = fx.newId();
            const chat = await storedBefore(org, ann, bob, content, kind);
            await inOrg(org, () => repo.setProjectLink({ kind }, chat.chatId, { projectId, projectVisibility: 'project' }), ann);
            for (const user of [ann, bob, eve]) {
              const list = async (req: never, res: never, next: never) => {
                sinon.stub(ProjectService, 'assertAccess').resolves({ _id: projectId } as never);
                await behind(new DefaultConversationGuards({ projects: { accessibleProjectIds: async () => [projectId] } } as never).listScope('chat', { archived: 'exclude' }), getProjectConversations(appConfig) as never)(req, res, next);
              };
              const { conversations } = await handled(org, user, list, { params: { projectId }, query: { page: 1, limit: 20 } });
              expect(conversations.map((row: { _id: unknown; title: string }) => [String(row._id), row.title])).to.deep.equal([[chat.chatId, UNTITLED_CHAT]]);
              expect(JSON.stringify(conversations)).to.not.match(/threadonly|SLACK THREAD|Slack thread context/);
            }
          });
        }
    });

    it('a copy of a copy from before rows kept a note is read as that one is', async () => {
      const org = fx.newId(), ann = fx.newId();
      const [first, ...rest] = plainTurn('threaded', known);
      const old = await inOrg(
        org,
        async (): Promise<ToldChat> => {
          const { _id } = await repo.openSession(
            { orgId: org, userId: ann, initiator: ann, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat', metadata: { ...FROM, forkedMessageCount: 2 } } as never,
            { ...first!, content: asked },
          );
          const rows = await repo.appendMessages(_id, org, [...rest, ...plainTurn('plover', known)]);
          return { chatId: _id, lastAnswer: rows.at(-1)!._id };
        },
        ann,
      );
      const once = await copied(org, ann, old);
      for (const chat of [old, once, await copied(org, ann, once)]) {
        const page = await shownTo(org, ann, chat);
        expect(answersOf(page, 'threaded')).to.deep.equal([]);
        expect(page[0]!.answerHidden).to.deep.equal({ redacted: true, reason: 'sources_not_known' });
        expect(answersOf(page, 'plover')).to.have.length(1);
        const all = await told('follow-up', org, ann, chat);
        expect(JSON.stringify(all)).to.contain('plover answered').and.to.not.contain('threadonly');
        sinon.restore();
      }
    });

    for (const over of [{}, { copied: true, metadata: { partAuthorId: null } }])
      it(`a copy of a chat with nothing of a thread loses nothing, its rows ${'copied' in over ? 'noted' : 'not noted'}`, async () => {
        const { shown } = await read('a plain question', over, { ...FROM, forkedMessageCount: 2 });
        expect(shown).to.deep.equal(['a plain question', 'forty', 'a later question', 'fifty']);
      });
  });

  for (const how of ASKS)
    describe(`by a ${how}`, () => {
      const ask = async (theirs?: (org: string) => Promise<NewMessage[]>) => {
        const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
        const chat = await inOrg(org, async () => handedOver(org, bob, ann, await theirs?.(org)), ann);
        return told(how, org, ann, chat);
      };

      it('leaves out what the page leaves out: an answer by what it cites', async () => {
        expect(answersOf(await ask(), 'heron')).to.deep.equal([]);
      });

      it('leaves out what the page leaves out: an answer by what its run read', async () => {
        expect(answersOf(await ask(), 'osprey')).to.deep.equal([]);
      });

      for (const [name, used] of [
        ['redwing', 'read a source and does not cite it, stored without a name'],
        ['lark', 'read a source and does not cite it'],
        ['martin', 'names no source'],
        ['oriole', 'does not say all it read'],
      ] as const)
        it(`leaves out an earlier owner's answer of their own run that ${used}`, async () => {
          expect(answersOf(await ask(), name)).to.deep.equal([]);
        });

      it("leaves out an earlier owner's answer of their own run that cites a source, or was asked with a file", async () => {
        const all = await ask(namingTurns);
        expect(['kestrel', 'nuthatch'].flatMap((name) => answersOf(all, name))).to.deep.equal([]);
      });

      it("leaves out a copied answer that names or notes somebody else, or is noted as nobody's", async () => {
        const all = await ask();
        expect(['wigeon', 'gadwall', 'pintail', 'smew'].flatMap((name) => answersOf(all, name))).to.deep.equal([]);
      });

      it('leaves out a copied answer with neither a name nor a note', async () => {
        const all = await ask();
        expect(['swift', 'dunlin'].flatMap((name) => answersOf(all, name))).to.deep.equal([]);
      });

      it("leaves out the answers of someone else who writes in the chat, which never changed owner, as the page does", async () => {
        const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
        const all = await told(how, org, ann, await inOrg(org, () => writtenByTwo(org, bob, ann), ann));
        expect(['teal', 'stint', 'knot'].flatMap((name) => answersOf(all, name))).to.deep.equal([]);
        expect(all.map((t) => t.content)).to.include.members(['plover answered', 'curlew answered']);
      });

      it("keeps the owner's own answers, with what an agent read for them", async () => {
        const all = await ask();
        const words = all.map((t) => t.content);
        expect(words).to.include.members(['plover asked', 'plover answered', 'curlew asked', 'curlew answered']);
      });

      it("leaves out the owner's own answers once the agent can no longer open what it read for them", async () => {
        const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
        const all = await told(how, org, ann, await inOrg(org, () => handedOver(org, bob, ann), ann), [], []);
        expect(['plover', 'curlew'].flatMap((name) => answersOf(all, name))).to.deep.equal([]);
      });
    });
}
