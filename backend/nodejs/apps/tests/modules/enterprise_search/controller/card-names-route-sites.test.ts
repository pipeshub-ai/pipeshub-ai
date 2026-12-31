import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import * as controller from '../../../../src/modules/enterprise_search/controller/es_controller';
import { MongoConversationRepository } from '../../../../src/libs/repositories/conversation/mongo';
import { storedCardForm } from '../../../../src/libs/utils/card-options-access';
import * as searchUtils from '../../../../src/modules/enterprise_search/utils/utils';
import {
  FakeAIBackend,
  FakeSSEResponse,
  InMemoryChatStore,
  settle,
} from './chat-test-harness';
import {
  AGENT_KEY,
  ORG,
  OWNER,
  appConfig,
  flows,
  finalAnswer,
  seedConversation,
  startStream,
  type Flow,
} from './streaming-flows';
import { behindGuard, realGuards } from '../helpers/guarded-chat';
import { turnDeps } from '../helpers/turn-deps';
import { registerUpstreams } from '../../../../src/libs/http/upstream-call';
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config';

/**
 * Each live chat route builds model history with a memo and then renders the
 * end-of-turn conversation with the same memo. An earlier card of records in the conversation must be named there,
 * only from that render's own access call: a record revoked between the history and the end of the turn is neither
 * shown nor named, a failed end-of-turn check shows none of the card, and model history never carries a name.
 */
const NAMES: Record<string, string> = {
  'rec-a': 'Zq plan north final',
  'rec-b': 'Zq plan south final',
};
const CARD_ROW = {
  messageType: 'tool_call',
  content: '',
  tools: [
    {
      toolName: 'ask_user_question',
      toolResult: storedCardForm({
        name: 'ask_user_question',
        questions: [
          {
            uuid: 'q-earlier',
            question: 'Several documents match. Which one should I use?',
            options: [
              { id: 'o1', label: 'Option 1', recordId: 'rec-a' },
              { id: 'o2', label: 'Option 2', recordId: 'rec-b' },
            ],
          },
        ],
      }),
    },
  ],
};

type Scenario = 'both' | 'revoke-a' | 'end-503';
interface Access {
  calls: Array<{ recordIds: string[]; late: boolean }>;
}

// The model was called (`model` is its address): what the access service answers from here on is the end of the turn's.
const modelCalled = (ai: FakeAIBackend, model: RegExp): boolean =>
  ai.calls.some((c) => model.test(c.url));

const STREAM = /\/stream(\?|$)/;

const accessService = (ai: FakeAIBackend, scenario: Scenario, model: RegExp = STREAM): Access => {
  const seen: Access = { calls: [] };
  ai.replyWith(/\/chat\/records\/access$/, (call) => {
    const body = call.body as { recordIds: string[] };
    const late = modelCalled(ai, model);
    seen.calls.push({ recordIds: body.recordIds, late });
    if (late && scenario === 'end-503')
      return { status: 503, body: { detail: 'down' } };
    const acl =
      late && scenario === 'revoke-a' ? ['rec-b'] : ['rec-a', 'rec-b'];
    // Hostile: names for every id asked, readable or not.
    const names = Object.fromEntries(
      body.recordIds.map((id) => [id, NAMES[id] ?? `Zq ${id}`]),
    );
    return {
      status: 200,
      body: {
        accessible: body.recordIds.filter((r) => acl.includes(r)),
        accessibleUrls: [],
        unmatchedUrls: [],
        names,
      },
    };
  });
  return seen;
};

const withEarlierCard = (store: InMemoryChatStore, session: any): void => {
  const q = store.addMessage(session, {
    messageType: 'user_query',
    content: 'Which plan?',
  });
  const c = store.addMessage(session, CARD_ROW);
  q.set('seq', -1);
  c.set('seq', 0);
};

const labelsIn = (conversation: any): string[] =>
  (conversation?.messages ?? []).flatMap((m: any) =>
    (m.tools ?? []).flatMap((t: any) => {
      const r =
        typeof t.toolResult === 'string'
          ? JSON.parse(t.toolResult)
          : t.toolResult;
      return (r?.questions ?? [])
        .filter((q: any) => q.uuid === 'q-earlier')
        .flatMap((q: any) => q.options.map((o: any) => o.label));
    }),
  );

const expectFor = (scenario: Scenario): string[] =>
  scenario === 'both'
    ? [NAMES['rec-a']!, NAMES['rec-b']!]
    : scenario === 'revoke-a'
      ? [NAMES['rec-b']!]
      : [];

const conversationsIn = (res: FakeSSEResponse): any[] =>
  res.events().flatMap((e) => {
    const d: any = e.data;
    return [d?.conversation, d?.result?.conversation].filter(
      (c) => c && Array.isArray(c.messages),
    );
  });

describe('each live chat route names an earlier card only from its end-of-turn call', () => {
  beforeEach(() => {
    registerAppUpstreams(appConfig);
    sinon
      .stub(MongoConversationRepository.prototype, 'isConnected')
      .returns(true);
  });
  afterEach(() => {
    registerUpstreams({});
    sinon.restore();
  });

  for (const name of [
    'addMessageStream',
    'regenerateAnswers',
    'addMessageStreamToAgentConversation',
    'regenerateAgentAnswers',
  ]) {
    const flow = flows.find((f) => f.name === name) as Flow;
    for (const scenario of ['both', 'revoke-a', 'end-503'] as Scenario[]) {
      it(`${name} (stream): ${scenario}`, async () => {
        let seen: Access = { calls: [] };
        const wrapped: Flow = {
          ...flow,
          prepare: (store) => {
            const prepared = flow.prepare(store);
            withEarlierCard(store, prepared.existing!);
            return prepared;
          },
        };
        const run = await startStream(wrapped, undefined, (ai) => {
          seen = accessService(ai, scenario);
        });
        run.ai.send('RUN_FINISHED', finalAnswer('A fresh answer.'));
        run.ai.finish();
        await Promise.race([run.res.ended, settle(60)]);
        await settle(10);
        const model = run.ai.streamCalls[0]?.body;
        expect(model, 'the AI stream was called').to.not.equal(undefined);
        expect(JSON.stringify(model), 'a name in model history').to.not.match(
          /Zq /,
        );
        const convs = conversationsIn(run.res);
        expect(
          convs.length,
          `an end-of-turn conversation was sent (events: ${run.res
            .events()
            .map((e) => e.event)
            .join(',')})`,
        ).to.be.greaterThan(0);
        const last = convs.at(-1);
        expect(
          labelsIn(last),
          `card labels (calls: ${JSON.stringify(seen.calls)})`,
        ).to.deep.equal(expectFor(scenario));
        if (scenario !== 'both')
          expect(run.res.body).to.not.contain(NAMES['rec-a']);
        const late = seen.calls.filter((c) => c.late);
        expect(
          late.map((c) => c.recordIds.slice().sort()),
          'the end-of-turn render asks the card records again, once',
        ).to.deep.equal([['rec-a', 'rec-b']]);
        // Model history may name no record option at all (a durable run imports none), so it needs no call of its own;
        // what it was given is checked above to hold no name.
      });
    }
  }

  for (const name of ['addMessage', 'addMessageToAgentConversation']) {
    for (const scenario of ['both', 'revoke-a', 'end-503'] as Scenario[]) {
      it(`${name} (non-streaming): ${scenario}`, async () => {
        const store = new InMemoryChatStore();
        const ai = new FakeAIBackend();
        store.install();
        ai.install();
        const agent = name === 'addMessageToAgentConversation';
        const { session } = seedConversation(store, agent);
        withEarlierCard(store, session);
        const path = agent ? `/api/v1/agent/${AGENT_KEY}/chat` : '/api/v1/chat';
        const seen = accessService(ai, scenario, new RegExp(`${path.replace(/[/]/g, '\\/')}$`));
        ai.reply(new RegExp(`${path.replace(/[/]/g, '\\/')}$`), 200, {
          answer: 'A fresh answer.',
          citations: [],
          confidence: 'High',
        });
        const res = new FakeSSEResponse();
        const next = sinon.stub();
        const req = {
          headers: { authorization: 'Bearer user-token' },
          params: agent
            ? { conversationId: String(session._id), agentKey: AGENT_KEY }
            : { conversationId: String(session._id) },
          body: { query: 'And now?' },
          query: {},
          user: { userId: OWNER, orgId: ORG, email: 'owner@example.com' },
          context: { requestId: 'req-1' },
        };
        const handler = (
          agent
            ? behindGuard(
                realGuards(),
                'send',
                controller.addMessageToAgentConversation(appConfig, turnDeps()) as any,
                'agent',
              )
            : behindGuard(realGuards(), 'send', controller.addMessage(appConfig, turnDeps()) as any)
        ) as any;
        await handler(req, res, next);
        expect(next.called, String(next.firstCall?.args[0]?.message)).to.equal(
          false,
        );
        const model = ai.calls.find((c) => c.url.endsWith(path))!.body;
        expect(JSON.stringify(model), 'a name in model history').to.not.match(
          /Zq /,
        );
        const conv = (res.jsonBody as any).conversation;
        expect(
          labelsIn(conv),
          `card labels (calls: ${JSON.stringify(seen.calls)})`,
        ).to.deep.equal(expectFor(scenario));
        expect(
          seen.calls.filter((c) => c.late).map((c) => c.recordIds.slice().sort()),
        ).to.deep.equal([['rec-a', 'rec-b']]);
      });
    }
  }
});

describe('each live chat route formats model history with the sender\'s own check of the card records', () => {
  beforeEach(() => {
    registerAppUpstreams(appConfig);
    sinon
      .stub(MongoConversationRepository.prototype, 'isConnected')
      .returns(true);
  });
  afterEach(() => {
    registerUpstreams({});
    sinon.restore();
  });

  // The turn before the one sent or answered again, whose answer carries the card.
  const withCardTurnBefore = (store: InMemoryChatStore, session: any, regenerate: boolean): void => {
    const rows = [
      { messageType: 'user_query', content: 'Which plan?' },
      { messageType: 'bot_response', content: 'Which one?', tools: CARD_ROW.tools },
    ].map((row) => store.addMessage(session, row));
    // A regenerate answers the seeded question again, so the card turn goes before it.
    if (regenerate) rows.forEach((row, i) => row.set('seq', i - rows.length));
  };

  // As the app binds them: the turn dependencies carry `appConfig`, so the follow-up's own history check runs.
  const followUpHandlers: Record<string, Flow['handler']> = {
    addMessageStream: (c) =>
      behindGuard(realGuards(), 'send', c.addMessageStream(appConfig, turnDeps({ appConfig })) as any) as any,
    addMessageStreamToAgentConversation: (c) =>
      c.addMessageStreamToAgentConversation(appConfig, turnDeps({ appConfig })) as any,
  };

  for (const name of [
    'addMessageStream',
    'regenerateAnswers',
    'addMessageStreamToAgentConversation',
    'regenerateAgentAnswers',
  ]) {
    const base = flows.find((f) => f.name === name) as Flow;
    const flow: Flow = { ...base, handler: followUpHandlers[name] ?? base.handler };
    it(`${name}: rec-a, which the sender can read, is readable to the history and rec-b is not`, async () => {
      const format = sinon.spy(searchUtils, 'formatPreviousConversations');
      const wrapped: Flow = {
        ...flow,
        prepare: (store) => {
          const prepared = flow.prepare(store);
          withCardTurnBefore(store, prepared.existing!, flow.regenerate);
          return prepared;
        },
      };
      const run = await startStream(wrapped, undefined, (ai) => {
        ai.replyWith(/\/chat\/records\/access$/, (call) => {
          const ids = (call.body as { recordIds: string[] }).recordIds;
          return {
            status: 200,
            body: { accessible: ids.filter((r) => r === 'rec-a'), accessibleUrls: [], unmatchedUrls: [], names: {} },
          };
        });
      });
      run.ai.send('RUN_FINISHED', finalAnswer('A fresh answer.'));
      run.ai.finish();
      await Promise.race([run.res.ended, settle(60)]);
      await settle(10);
      const access = format.getCalls().map((c) => c.args[1]);
      expect(access, 'model history was formatted').to.not.have.length(0);
      expect(access.some((a) => a?.readable('rec-a') === true), 'rec-a is readable to it').to.equal(true);
      expect(access.some((a) => a?.readable('rec-b') === true), 'rec-b is not').to.equal(false);
      expect(JSON.stringify(run.ai.streamCalls[0]?.body?.previousConversations)).to.not.include('rec-b');
    });
  }
});
