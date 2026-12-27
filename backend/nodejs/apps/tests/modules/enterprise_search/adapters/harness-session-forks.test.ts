import { expect } from 'chai';
import sinon from 'sinon';
import { Types } from 'mongoose';
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema';
import { ChatSessionMessage } from '../../../../src/modules/enterprise_search/schema/chat.session.message.schema';
import { AgentSessionForkModel } from '../../../../src/libs/repositories/agent-harness/session-forks/schema/session-forks.schema';
import {
  HarnessSessionForkStore,
  sourceMessage,
} from '../../../../src/libs/repositories/agent-harness/session-forks/mongo';
import { forkRecordId, forkTranscript } from '../../../../src/modules/agent-harness/domain/session-forks';
import { ForkAlreadyCommittedError } from '../../../../src/modules/agent-harness/ports/session-forks';
import { EMPTY_LEDGER } from '../../../../src/modules/agent-harness/domain/session-import';
import { setConversationRepository } from '../../../../src/libs/repositories/conversation';
import { sessionOf } from '../../../../src/libs/repositories/mongo';
import type { Tx } from '../../../../src/libs/repositories/uow';

const ORG = '507f1f77bcf86cd799439011';
const SOURCE = '507f1f77bcf86cd799439012';
const ACTOR = '507f191e810c19729de860ea';
const FORK = '507f1f77bcf86cd799439013';
const KEY = { orgId: ORG, sourceSessionId: SOURCE, actorId: ACTOR, requestKey: 'k-1' };

const result = {
  sessionId: FORK,
  fromSessionId: SOURCE,
  atSeq: 2,
  role: 'owner',
  counts: { messages: 2, stubs: 0 },
} as never;

const chain = (resolved: unknown, methods: string[]) => {
  const query: Record<string, sinon.SinonStub> = {};
  for (const method of methods) query[method] = sinon.stub().returns(query);
  query.lean = sinon.stub().resolves(resolved);
  return query;
};

describe('HarnessSessionForkStore', () => {
  afterEach(() => sinon.restore());

  describe('records', () => {
    it("finds a request's record by its key, from the primary", async () => {
      const query = chain({ forkSessionId: FORK }, ['read']);
      const find = sinon.stub(AgentSessionForkModel, 'findById').returns(query as never);
      expect(await new HarnessSessionForkStore().find(KEY)).to.deep.equal({
        forkSessionId: FORK,
        result: null,
      });
      expect(find.firstCall.args[0]).to.equal(forkRecordId(KEY));
      expect(query.read!.firstCall.args[0]).to.equal('primary');

      query.lean!.resolves(null);
      expect(await new HarnessSessionForkStore().find(KEY)).to.equal(null);
    });

    it('begins a request once: an upsert that keeps the first chosen session id', async () => {
      const lean = sinon.stub().resolves({ forkSessionId: 'first', result });
      const upsert = sinon
        .stub(AgentSessionForkModel, 'findOneAndUpdate')
        .returns({ lean } as never);
      expect(await new HarnessSessionForkStore().begin(KEY, FORK, 7)).to.deep.equal({
        forkSessionId: 'first',
        result,
      });
      const [filter, update, options] = upsert.firstCall.args as unknown as [
        unknown,
        { $setOnInsert: Record<string, unknown> },
        Record<string, unknown>,
      ];
      expect(filter).to.deep.equal({ _id: forkRecordId(KEY) });
      expect(update.$setOnInsert).to.deep.include({
        orgId: ORG,
        sourceSessionId: SOURCE,
        actorId: ACTOR,
        forkSessionId: FORK,
        result: null,
        createdAt: 7,
        completedAt: null,
      });
      expect(options).to.deep.include({
        upsert: true,
        returnDocument: 'after',
        writeConcern: { w: 'majority' },
      });
    });
  });

  describe('source', () => {
    const scope = { orgId: ORG, actorId: ACTOR, sessionId: SOURCE };

    it('reads nothing for malformed ids', async () => {
      const find = sinon.stub(ChatSession, 'findOne');
      expect(
        await new HarnessSessionForkStore().source({ ...scope, actorId: 'x' }),
      ).to.equal(null);
      expect(find.called).to.equal(false);
    });

    it('answers null for a session not in the org or of another kind', async () => {
      const session = chain(null, ['select', 'read']);
      const find = sinon.stub(ChatSession, 'findOne').returns(session as never);
      const messages = sinon.stub(ChatSessionMessage, 'find');
      expect(await new HarnessSessionForkStore().source(scope)).to.equal(null);
      expect(find.firstCall.args[0]).to.deep.equal({
        _id: SOURCE,
        orgId: ORG,
        isDeleted: false,
        sessionType: 'chat',
      });
      expect(messages.called).to.equal(false);
    });

    it('copies what a fork keeps of each message and drops citations whose document is gone', async () => {
      const session = chain(
        {
          userId: new Types.ObjectId(ACTOR),
          isShared: true,
          sharedWith: [{ userId: 'u2', accessLevel: 'read' }],
          title: 'Q3 plan',
          modelInfo: { modelKey: 'm' },
          agentKey: 'research-agent',
          harnessVersion: 'durable-v1',
        },
        ['select', 'read'],
      );
      const find = sinon.stub(ChatSession, 'findOne').returns(session as never);
      const stored = [
        {
          messageType: 'user_query',
          senderId: new Types.ObjectId(ACTOR),
          content: 'why?',
          status: null,
          citations: [],
        },
        {
          messageType: 'bot_response',
          content: 42,
          contentFormat: 'MARKDOWN',
          confidence: 'High',
          followUpQuestions: [{ question: 'next?' }],
          _id: 'not copied',
          citations: [
            {
              citationId: {
                _id: 'c1',
                content: 'quoted',
                chunkIndex: 3,
                citationType: 'vectordb|document',
                metadata: { _id: 'meta-id', recordId: 'r1' },
                createdAt: 1,
              },
              relevanceScore: 0.9,
              excerpt: 'ex',
              context: 'ctx',
            },
            { citationId: null, relevanceScore: 0.1 },
            { citationId: { metadata: 'not an object' } },
            'not an object',
          ],
          label: { not: 'a label' },
        },
      ];
      const messageQuery = chain(stored, ['select', 'sort', 'populate', 'read']);
      const findMessages = sinon
        .stub(ChatSessionMessage, 'find')
        .returns(messageQuery as never);

      const source = await new HarnessSessionForkStore().source({
        ...scope,
        agentKey: 'research-agent',
      });

      expect(find.firstCall.args[0]).to.deep.equal({
        _id: SOURCE,
        orgId: ORG,
        isDeleted: false,
        agentKey: 'research-agent',
        sessionType: 'agent',
      });
      const [messageFilter] = findMessages.firstCall.args as unknown as [
        Record<string, Types.ObjectId>,
      ];
      expect(String(messageFilter.sessionId)).to.equal(SOURCE);
      expect(String(messageFilter.orgId)).to.equal(ORG);
      expect(messageQuery.sort!.firstCall.args[0]).to.deep.equal({ seq: 1 });

      expect(source).to.not.equal(null);
      expect(source!.participants).to.deep.equal({
        ownerId: ACTOR,
        isShared: true,
        shares: [{ userId: 'u2', accessLevel: 'read' }],
      });
      expect(source!).to.deep.include({
        sessionType: 'agent',
        agentKey: 'research-agent',
        title: 'Q3 plan',
        modelInfo: { modelKey: 'm' },
        durable: true,
      });
      expect(session.select!.firstCall.args[0]).to.include('+harnessVersion');
      const [question, answer] = source!.messages;
      expect(question).to.deep.equal({
        messageType: 'user_query',
        senderId: ACTOR,
        content: 'why?',
        citations: [],
        fields: {},
        label: null,
      });
      expect(answer!.senderId).to.equal(null);
      expect(answer!.content).to.equal('');
      expect(answer!.fields).to.deep.equal({
        contentFormat: 'MARKDOWN',
        confidence: 'High',
        followUpQuestions: [{ question: 'next?' }],
        label: { not: 'a label' },
      });
      expect(answer!.citations).to.deep.equal([
        {
          data: {
            content: 'quoted',
            chunkIndex: 3,
            citationType: 'vectordb|document',
            metadata: { recordId: 'r1' },
          },
          relevanceScore: 0.9,
          excerpt: 'ex',
          context: 'ctx',
        },
        {
          data: { content: '', chunkIndex: 0, citationType: '', metadata: {} },
        },
      ]);
    });

    it('answers a chat with no title or model as empty', async () => {
      sinon
        .stub(ChatSession, 'findOne')
        .returns(chain({ userId: ACTOR }, ['select', 'read']) as never);
      sinon
        .stub(ChatSessionMessage, 'find')
        .returns(chain([], ['select', 'sort', 'populate', 'read']) as never);
      expect(await new HarnessSessionForkStore().source(scope)).to.deep.include({
        sessionType: 'chat',
        agentKey: null,
        title: '',
        modelInfo: null,
        messages: [],
      });
    });
  });

  describe('commit', () => {
    const data = (content: string) => ({
      content,
      chunkIndex: 0,
      citationType: 't',
      metadata: {},
    });

    const commit = (overrides: Record<string, unknown> = {}) => ({
      key: KEY,
      forkSessionId: FORK,
      source: {
        sessionType: 'agent' as const,
        agentKey: 'research-agent',
        title: 'Q3 plan',
        modelInfo: null,
      },
      messages: [
        {
          messageType: 'user_query',
          content: 'q',
          citations: [],
          fields: {},
          foreignTurn: true,
        },
        {
          messageType: 'bot_response',
          content: 'a',
          citations: [
            { data: data('one'), relevanceScore: 0.5 },
            { data: data('two') },
          ],
          fields: { status: 'Complete' },
          foreignTurn: false,
        },
      ],
      result,
      now: 99,
      ...overrides,
    });

    /** The conversation repository the commit writes through, recording what it was asked. */
    const fakeRepo = (citationIds: string[] = ['new-1', 'new-2']) => {
      const calls = { sessions: [] as unknown[][], citations: [] as unknown[][], messages: [] as unknown[][] };
      setConversationRepository({
        createSession: (...args: unknown[]) => {
          calls.sessions.push(args);
          return Promise.resolve({ _id: FORK });
        },
        createCitations: (...args: unknown[]) => {
          calls.citations.push(args);
          return Promise.resolve(citationIds.map((_id) => ({ _id })));
        },
        appendMessages: (...args: unknown[]) => {
          calls.messages.push(args);
          return Promise.resolve([]);
        },
      } as never);
      return calls;
    };
    afterEach(() => setConversationRepository());

    it('refuses a second commit of the same request before writing anything', async () => {
      sinon
        .stub(AgentSessionForkModel, 'updateOne')
        .resolves({ matchedCount: 0 } as never);
      const calls = fakeRepo();
      let thrown: unknown;
      try {
        await new HarnessSessionForkStore().commit(commit() as never, {} as never);
      } catch (error) {
        thrown = error;
      }
      expect(thrown).to.be.instanceOf(ForkAlreadyCommittedError);
      expect(calls.sessions).to.have.length(0);
    });

    it("writes a private session owned by the forker, new citations, and messages linked to them in order, through the repository", async () => {
      const tx = { id: 'tx' };
      const mark = sinon
        .stub(AgentSessionForkModel, 'updateOne')
        .resolves({ matchedCount: 1 } as never);
      const calls = fakeRepo();

      await new HarnessSessionForkStore().commit(commit() as never, tx as never);

      expect(mark.firstCall.args).to.deep.equal([
        { _id: forkRecordId(KEY), result: null },
        { $set: { result, completedAt: 99 } },
        { session: tx },
      ]);
      const [session, sessionTx] = calls.sessions[0] as [Record<string, unknown>, Tx];
      expect(session).to.deep.equal({
        id: FORK,
        orgId: ORG,
        userId: ACTOR,
        initiator: ACTOR,
        title: 'Q3 plan',
        lastActivityAt: 99,
        status: 'Complete',
        sessionType: 'agent',
        agentKey: 'research-agent',
        conversationSource: 'agent_chat',
        // The copy takes its source's settings (its memory switch) through the repository's one copy rule.
        copyOf: SOURCE,
      });
      expect(sessionOf(sessionTx)).to.equal(tx);

      const [citationData, citationTx] = calls.citations[0] as [unknown[], Tx];
      expect(citationData).to.deep.equal([data('one'), data('two')]);
      expect(sessionOf(citationTx)).to.equal(tx);
      const [sessionId, orgId, rows, rowTx, options] = calls.messages[0] as [
        string,
        string,
        Array<Record<string, unknown>>,
        Tx,
        unknown,
      ];
      expect([sessionId, orgId]).to.deep.equal([FORK, ORG]);
      expect(sessionOf(rowTx)).to.equal(tx);
      // Stored as copied, label and all; the fork's activity is when it was made.
      expect(options).to.deep.equal({ sealed: true, keepActivity: true });
      expect(rows[0]).to.deep.include({ content: 'q', foreignTurn: true, citations: [] });
      expect(rows[1]).to.not.have.property('foreignTurn');
      // FORKFIX: a copied turn is marked so the web app offers no run view for it; a stub is not.
      expect(rows[0]).to.not.have.property('copied');
      expect(rows[1]).to.include({ copied: true });
      expect(rows[1]).to.not.have.property('runId');
      expect(rows[1]).to.deep.include({
        status: 'Complete',
        citations: [
          { relevanceScore: 0.5, citationId: 'new-1' },
          { citationId: 'new-2' },
        ],
      });
    });

    it('writes a chat fork with its model', async () => {
      sinon.stub(AgentSessionForkModel, 'updateOne').resolves({ matchedCount: 1 } as never);
      const calls = fakeRepo([]);
      await new HarnessSessionForkStore().commit(
        commit({
          source: { sessionType: 'chat', agentKey: null, title: 't', modelInfo: { modelKey: 'm' } },
          messages: [
            { messageType: 'user_query', content: 'q', citations: [], fields: {}, foreignTurn: false },
          ],
        }) as never,
        {} as never,
      );
      const [session] = calls.sessions[0] as [Record<string, unknown>];
      expect(session).to.deep.include({ sessionType: 'chat', modelInfo: { modelKey: 'm' } });
      expect(session).to.not.have.property('agentKey');
      expect(calls.citations[0]?.[0]).to.deep.equal([]);
    });

    it('SLASH2: a durable source forks into a durable copy with an empty ledger; a legacy one stays legacy', async () => {
      sinon.stub(AgentSessionForkModel, 'updateOne').resolves({ matchedCount: 1 } as never);
      const calls = fakeRepo([]);
      const write = (durable: boolean) =>
        new HarnessSessionForkStore().commit(
          commit({
            source: { sessionType: 'chat', agentKey: null, title: 't', modelInfo: null, durable },
            messages: [
              { messageType: 'user_query', content: 'q', citations: [], fields: {}, foreignTurn: false },
            ],
          }) as never,
          {} as never,
        );
      await write(true);
      await write(false);
      const [[durable], [legacy]] = calls.sessions as [[Record<string, unknown>], [Record<string, unknown>]];
      expect(durable).to.deep.include({ harnessVersion: 'durable-v1', harnessLedger: EMPTY_LEDGER });
      expect(legacy).to.not.have.property('harnessVersion');
      expect(legacy).to.not.have.property('harnessLedger');
    });

    it('fails rather than link a message to a citation that was not written', async () => {
      sinon.stub(AgentSessionForkModel, 'updateOne').resolves({ matchedCount: 1 } as never);
      const calls = fakeRepo(['only-one']);
      let thrown: unknown;
      try {
        await new HarnessSessionForkStore().commit(commit() as never, {} as never);
      } catch (error) {
        thrown = error;
      }
      expect((thrown as Error).message).to.equal('A copied citation was not written');
      expect(calls.messages).to.have.length(0);
    });
  });

  describe('sourceMessage: who sent a row', () => {
    const BOB = new Types.ObjectId('507f191e810c19729de860eb');
    const ALICE = new Types.ObjectId('507f191e810c19729de860ec');
    const row = (fields: Record<string, unknown>) =>
      sourceMessage({ content: 'x', citations: [], ...fields }, []);

    it("reads a chat-loop question's author and answer's asker as their sender, as the rest of the chat does", () => {
      expect(row({ messageType: 'user_query', authorUserId: BOB }).senderId).to.equal(String(BOB));
      expect(row({ messageType: 'bot_response', requestedBy: BOB }).senderId).to.equal(String(BOB));
      expect(row({ messageType: 'note', authorUserId: BOB }).senderId).to.equal(String(BOB));
      expect(row({ messageType: 'error', requestedBy: BOB }).senderId).to.equal(String(BOB));
    });

    it('takes a harness row\'s senderId over the chat loop\'s fields, and reads a row with none as the owner\'s', () => {
      expect(row({ messageType: 'bot_response', senderId: ALICE, requestedBy: BOB }).senderId).to.equal(String(ALICE));
      expect(row({ messageType: 'bot_response' }).senderId).to.equal(null);
      expect(row({ messageType: 'user_query', senderId: null, authorUserId: null }).senderId).to.equal(null);
    });

    it('names the agent that wrote an answer, so its copy asks that one and not the agent of the chat', () => {
      const answer = {
        ...row({ messageType: 'bot_response', senderId: ALICE, respondingAgentKey: 'guest' }),
        fields: { sourcesRead: { recordIds: ['rec-S'], complete: true, asAgent: true } },
      };
      const copyOf = (message: typeof answer) =>
        forkTranscript([row({ messageType: 'user_query', senderId: ALICE }), message], String(BOB), String(ALICE), new Set(['1']), undefined, 'agent-1')[1]!.fields;
      expect(copyOf(answer).sourcesGiven?.asAgents).to.deep.equal([{ agentKey: 'guest', recordIds: ['rec-S'] }]);
      const own = { ...answer, respondingAgentKey: undefined };
      expect(copyOf(own as never).sourcesGiven?.asAgents).to.deep.equal([{ agentKey: 'agent-1', recordIds: ['rec-S'] }]);
    });

    it("never reads an answer's author field or a question's asker field as its sender", () => {
      expect(row({ messageType: 'bot_response', authorUserId: BOB }).senderId).to.equal(null);
      expect(row({ messageType: 'user_query', requestedBy: BOB }).senderId).to.equal(null);
    });
  });
});
