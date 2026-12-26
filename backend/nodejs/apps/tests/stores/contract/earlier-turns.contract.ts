/**
 * What the model is told of a chat's earlier turns, asked through the streaming handlers over a real store: only the
 * AI service is replaced, and what it is sent is read. A chat that was handed over keeps the turns of its earlier
 * owner; to the model they are another person's, whatever the way of asking.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { getConversationRepository, type ConversationRepository, type NewMessage } from '../../../src/libs/repositories/conversation';
import { historyForModel, viewerOf } from '../../../src/modules/enterprise_search/utils/viewer-redaction';
import { addMessageStream, forkConversation, getConversationById, regenerateAnswers } from '../../../src/modules/enterprise_search/controller/es_controller';
import { accessCheckBreakers } from '../../../src/modules/enterprise_search/utils/access-check-breaker';
import { registerUpstreams } from '../../../src/libs/http/upstream-call';
import { registerAppUpstreams } from '../../../src/modules/tokens_manager/config/config';
import { FakeAIBackend, FakeSSEResponse, streamCalled } from '../../modules/enterprise_search/controller/chat-test-harness';
import { behindGuard, realGuards } from '../../modules/enterprise_search/helpers/guarded-chat';
import { turnDeps } from '../../modules/enterprise_search/helpers/turn-deps';
import { inOrg } from '../pg-store-harness';

const appConfig = { aiBackend: 'http://ai.test', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' } as never;

export interface EarlierTurnsFixture {
  repo: ConversationRepository;
  newId: () => string;
}

const ASKS = ['follow-up', 'regenerate', 'edit'] as const;

export function describeEarlierTurnsContract(fx: EarlierTurnsFixture): void {
  const { repo } = fx;
  /** The records nobody here can open themself: only an agent's run read them. */
  const [CITED, READ, OWN] = ['rec-cited', 'rec-read', 'rec-own'];

  beforeEach(() => registerAppUpstreams(appConfig));
  afterEach(() => {
    sinon.restore();
    registerUpstreams({});
  });

  const question = (content: string): NewMessage => ({ messageType: 'user_query', content, createdAt: new Date(), updatedAt: new Date() });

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
  const handedOver = async (org: string, bob: string, ann: string, theirs?: NewMessage[]): Promise<{ chatId: string; lastAnswer: string }> => {
    // The first three name nobody, as the durable harness stores its owner's turns.
    const [first, ...rest] = theirs ?? [...(await turn(org, 'heron', CITED, true)), ...(await turn(org, 'osprey', READ, false)), ...plainTurn('redwing', { sourcesRead: { recordIds: [READ], complete: true } }), ...plainTurns(bob)];
    const chat = await repo.openSession(
      { orgId: org, userId: bob, initiator: bob, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat' } as never,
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
    return { chatId: chat._id, lastAnswer: rows[1]!._id };
  };

  /**
   * A chat of `ann`'s, shared with `bob`, who asked in it too; its last turn is hers. Only the durable harness takes a
   * question of his, and it stores his turns with him as the sender; she asks on after it was turned off.
   */
  const writtenByTwo = async (org: string, bob: string, ann: string): Promise<{ chatId: string; lastAnswer: string }> => {
    const [first, ...rest] = await turn(org, 'plover', OWN, true);
    const chat = await repo.openSession(
      { orgId: org, userId: ann, initiator: ann, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat', isShared: true, sharedWith: [{ userId: bob, accessLevel: 'write' }] } as never,
      first!,
    );
    const bobs = [
      ...(await turn(org, 'teal', CITED, true)),
      ...(await turn(org, 'stint', READ, false)),
      ...plainTurn('knot', { sourcesRead: { recordIds: [READ], complete: true } }),
    ].map((row) => ({ ...row, senderId: bob }) as NewMessage);
    const rows = await repo.appendMessages(chat._id, org, [...rest, ...bobs, ...(await turn(org, 'curlew', OWN, false)), ...plainTurn('the last')]);
    return { chatId: chat._id, lastAnswer: rows.at(-1)!._id };
  };

  /** `user`'s private copy of the whole chat, made while they can open every record. */
  const copied = async (org: string, user: string, chat: { chatId: string; lastAnswer: string }): Promise<{ chatId: string; lastAnswer: string }> => {
    accessCheckBreakers.reset();
    const ai = new FakeAIBackend();
    ai.install();
    ai.replyWith(/\/chat\/records\/access/, () => ({ status: 200, body: { accessible: [CITED, READ, OWN], accessibleUrls: [], unmatchedUrls: [] } }));
    const out: { body?: { id?: unknown }; error?: unknown } = {};
    const res = { status: () => res, json: (body: { id?: unknown }) => ((out.body = body), res), end: () => res };
    await inOrg(
      org,
      () =>
        behindGuard(realGuards(), 'fork', forkConversation(appConfig) as never)(
          {
            headers: { authorization: 'Bearer token' },
            params: { conversationId: chat.chatId, messageId: chat.lastAnswer },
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
    return { chatId, lastAnswer: rows.at(-1)!.dto._id };
  };

  /** What the AI service is told came before the question `user` asks. */
  const told = async (how: (typeof ASKS)[number], org: string, user: string, chat: { chatId: string; lastAnswer: string }, open: string[] = []): Promise<Array<{ role: string; content: string }>> => {
    accessCheckBreakers.reset();
    const ai = new FakeAIBackend();
    ai.install();
    // Of the records, only the `open` ones can be opened, by anybody.
    ai.replyWith(/\/chat\/records\/access/, () => ({ status: 200, body: { accessible: open, accessibleUrls: [], unmatchedUrls: [] } }));
    ai.refuseStream(503, {});
    const deps = turnDeps({ appConfig });
    const handler = how === 'follow-up' ? addMessageStream(appConfig, deps) : regenerateAnswers(appConfig, deps);
    const res = new FakeSSEResponse();
    let refused: unknown;
    await inOrg(
      org,
      () =>
        behindGuard(realGuards(), how === 'follow-up' ? 'send' : 'regenerate', handler as never)(
          {
            headers: { authorization: 'Bearer token' },
            params: { conversationId: chat.chatId, ...(how !== 'follow-up' && { messageId: chat.lastAnswer }) },
            body: how === 'regenerate' ? {} : { query: 'the next question' },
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
    expect(ai.streamCalls, res.body).to.have.length(1);
    return ai.streamCalls[0]!.body.previousConversations as Array<{ role: string; content: string }>;
  };

  /** What the model is given of that turn's answer. */
  const answersOf = (all: Array<{ content: string }>, turnName: string): string[] =>
    all.map((t) => t.content).filter((content) => content.includes(`${turnName} answered`));

  /** The answers `user` reads on the chat's page; of the records they can open only the `open` ones. */
  const shownTo = async (org: string, user: string, chatId: string, open: string[] = []): Promise<Array<{ content: string }>> => {
    accessCheckBreakers.reset();
    const ai = new FakeAIBackend();
    ai.install();
    ai.replyWith(/\/chat\/records\/access/, () => ({ status: 200, body: { accessible: open, accessibleUrls: [], unmatchedUrls: [] } }));
    const out: { body?: { conversation?: { messages?: Array<{ messageType: string; content: string }> } }; error?: unknown } = {};
    const res = { status: () => res, json: (body: object) => ((out.body = body), res), end: () => res, setHeader: () => res };
    await inOrg(
      org,
      () =>
        behindGuard(realGuards(), 'read', getConversationById(appConfig) as never, 'chat')(
          {
            headers: { authorization: 'Bearer token' },
            params: { conversationId: chatId },
            body: {},
            query: { page: '1', limit: '100' },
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
    return out.body!.conversation!.messages!.filter((m) => m.messageType === 'bot_response');
  };

  it('a model is given no answer the page leaves out; what the page shows beside is copied rows nobody is known to have said', async () => {
    const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
    const chat = await inOrg(org, () => handedOver(org, bob, ann), ann);
    const names = ['heron', 'osprey', 'redwing', 'lark', 'martin', 'oriole', 'plover', 'curlew', 'wigeon', 'gadwall', 'pintail', 'smew', 'swift', 'dunlin'];
    const among = (rows: Array<{ content: string }>) => names.filter((name) => answersOf(rows, name).length > 0);
    const page = among(await shownTo(org, ann, chat.chatId));
    const model = among(await told('follow-up', org, ann, chat));
    expect(model).to.deep.equal(['plover', 'curlew']);
    expect(page).to.deep.equal(['plover', 'curlew', 'pintail', 'smew', 'swift', 'dunlin']);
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

  it("another person's copied answer whose every record can be opened goes as its text, as the page shows it: without what its tools returned", async () => {
    const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
    const used = {
      sourcesRead: { recordIds: [READ], complete: true },
      // A copied answer that keeps no list of what its run was given is unconfirmed to everyone but who asked for it.
      sourcesGiven: { recordIds: [], complete: true },
      parts: [{ type: 'tool_call', toolCallId: 't1', toolName: 'search', args: '{"query":"plans"}', result: 'the tool found this', status: 'completed' }],
      referenceData: [{ name: 'the reference', id: READ, type: 'record' }],
    };
    const made = () => inOrg(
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
    const page = await shownTo(org, ann, (await made()).chatId, [READ]);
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

  for (const named of [false, true])
    it(`an earlier owner's answer from before one said what its run read is shown on the page by what it names, and goes to a model as another person's turn (${named ? 'naming' : 'not naming'} them)`, async () => {
      const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
      const parts = [{ type: 'tool_call', toolCallId: 't1', toolName: 'search', args: '{"query":"plans"}', result: 'the tool found this', status: 'completed' }];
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
      expect(among(await shownTo(org, ann, (await made()).chatId, [READ])), 'the page').to.deep.equal(['siskin', 'brambling']);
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
    expect(answersOf(await shownTo(org, ann, chat.chatId), 'avocet')).to.have.length(1);
    const all = await told('follow-up', org, ann, chat);
    expect(answersOf(all, 'avocet')).to.deep.equal([]);
    expect(answersOf(all, 'plover')).to.have.length(1);
  });

  describe('a question asked again with an edit is saved with its new answer, or neither is', () => {
    const FILE = { recordId: OWN, recordName: 'f.pdf', mimeType: 'application/pdf', extension: 'pdf', virtualRecordId: 'v1' };
    const [OLD, NEW, OTHER] = ['the last answered', 'the new answer', "the other run's answer"];
    const answer = (words: string) => ({ runId: 'r', result: { answer: words, citations: [], confidence: 'High' } });

    /** A chat of `ann`'s that `bob` reads; its last question was asked with `files`, and its answer lists nothing of what its run read, as older ones do. */
    const chatWith = async (files: object[]) => {
      const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
      const chat = await inOrg(
        org,
        async () => {
          const opened = await repo.openSession(
            { orgId: org, userId: ann, initiator: ann, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat', isShared: true, sharedWith: [{ userId: bob, accessLevel: 'read' }] } as never,
            question('start'),
          );
          const rows = await repo.appendMessages(opened._id, org, plainTurn('the last', {}, { attachments: files }));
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
      const page = (await shownTo(chat.org, chat.bob, chat.chatId, open)).map((row) => row.content);
      accessCheckBreakers.reset();
      const access = new FakeAIBackend();
      access.install();
      access.replyWith(/\/chat\/records\/access/, () => ({ status: 200, body: { accessible: open, accessibleUrls: [], unmatchedUrls: [] } }));
      const stored = await chat.rows();
      const told = await inOrg(chat.org, () => historyForModel(appConfig, viewerOf(chat.bob, chat.org), chat.ann, stored as never), chat.bob);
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

      it(`an edit that ${what}, whose answer cannot be stored, changes nothing`, async () => {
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
    });
}
