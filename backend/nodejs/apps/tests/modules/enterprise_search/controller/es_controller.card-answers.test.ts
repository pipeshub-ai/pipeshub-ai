import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as controller from '../../../../src/modules/enterprise_search/controller/es_controller'
import { FakeAIBackend, FakeSSEResponse, InMemoryChatStore } from './chat-test-harness'
import { AGENT_KEY, ORG, OWNER, appConfig, flows, seedConversation, startStream, type Flow } from './streaming-flows'
import { behindGuard, realGuards } from '../helpers/guarded-chat'
import { turnDeps } from '../helpers/turn-deps'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'

/**
 * A card reply's option ids are stored, and passed on to the AI service, only when each one belongs to a card the
 * conversation saved. An id the client made up is dropped with the rest of that reply's ids, and the reply stays its text.
 */

const CARD = {
  messageType: 'tool_call',
  content: '',
  tools: [
    {
      toolName: 'internaltools__ask_user_question',
      toolResult: { questions: [{ uuid: 'q-1', question: 'Which report?', options: [{ id: 'opt-a', label: 'A' }, { id: 'opt-b', label: 'B' }] }] },
    },
  ],
}
const TEXT = 'User selections:\n1. "Which report?" → A'

const withCard = (flow: Flow, answers: unknown): Flow => ({
  ...flow,
  prepare: (store) => {
    const prepared = flow.prepare(store)
    store.addMessage(prepared.existing!, CARD)
    return { ...prepared, body: { query: TEXT, answers } }
  },
})

const OTHER_CARD_ANSWER = [{ questionUuid: 'q-unknown', optionIds: ['opt-a'] }]
const cases: Array<[string, unknown, unknown]> = [
  ['an option of the card', [{ questionUuid: 'q-1', optionIds: ['opt-a'] }], [{ questionUuid: 'q-1', optionIds: ['opt-a'] }]],
  ["the card's own something-else choice with the person's words", [{ questionUuid: 'q-1', optionIds: ['__something_else__'], text: 'a third one' }], [{ questionUuid: 'q-1', optionIds: ['__something_else__'], text: 'a third one' }]],
  ['an id the card does not have', [{ questionUuid: 'q-1', optionIds: ['opt-forged'] }], undefined],
  ['a valid id beside a made-up one', [{ questionUuid: 'q-1', optionIds: ['opt-a', 'opt-forged'] }], undefined],
  ['a question no card of the conversation asked', OTHER_CARD_ANSWER, undefined],
  ['one valid and one unknown question', [{ questionUuid: 'q-1', optionIds: ['opt-a'] }, ...OTHER_CARD_ANSWER], undefined],
]

describe('a card reply with option ids, through the add-message routes', () => {
  beforeEach(() => registerAppUpstreams(appConfig))
  afterEach(() => {
    registerUpstreams({})
    sinon.restore()
  })

  for (const name of ['addMessageStream', 'addMessageStreamToAgentConversation']) {
    const flow = flows.find((f) => f.name === name) as Flow
    describe(`${name} (stream)`, () => {
      for (const [what, sent, kept] of cases) {
        it(`${kept === undefined ? 'drops' : 'keeps'} ${what}`, async () => {
          const run = await startStream(withCard(flow, sent))
          run.ai.finish()
          await run.res.ended
          const reply = run.messages().find((m) => m.messageType === 'user_query' && m.content === TEXT)
          expect(reply, 'the reply is stored').to.exist
          expect(reply!.answers, 'stored').to.deep.equal(kept)
          const sentBody = run.ai.streamCalls[0]?.body
          expect(sentBody, 'the AI service is called').to.exist
          expect(sentBody!.answers, 'sent to the AI service').to.deep.equal(kept)
          expect(sentBody!.query).to.equal(TEXT)
        })
      }
    })
  }

  describe('the non-streaming routes', () => {
    const run = async (name: string, answers: unknown) => {
      const store = new InMemoryChatStore()
      const ai = new FakeAIBackend()
      store.install()
      ai.install()
      const agent = name === 'addMessageToAgentConversation'
      const { session } = seedConversation(store, agent)
      store.addMessage(session, CARD)
      const path = agent ? `/api/v1/agent/${AGENT_KEY}/chat` : '/api/v1/chat'
      ai.reply(new RegExp(`${path.replace(/[/]/g, '\\/')}$`), 200, { answer: 'ok', citations: [], confidence: 'High' })
      // Behind the guard its route mounts, as the router runs it.
      const handler = behindGuard(realGuards(), 'send', (controller as any)[name](appConfig, turnDeps()), agent ? 'agent' : 'chat') as any
      const res = new FakeSSEResponse()
      const next = sinon.stub()
      const req = {
        headers: { authorization: 'Bearer user-token' },
        params: { conversationId: String(session._id), ...(agent ? { agentKey: AGENT_KEY } : {}) },
        body: { query: TEXT, answers },
        query: {},
        user: { userId: OWNER, orgId: ORG, email: 'owner@example.com' },
        context: { requestId: 'req-card-answers' },
      }
      await handler(req, res, next)
      expect(next.called, String(next.firstCall?.args[0]?.message)).to.equal(false)
      return {
        stored: store.messagesOf(session._id).find((m) => m.messageType === 'user_query' && m.content === TEXT),
        sent: ai.calls.find((c) => c.url.includes('/chat'))?.body,
      }
    }

    for (const name of ['addMessage', 'addMessageToAgentConversation']) {
      for (const [what, sent, kept] of cases) {
        it(`${name} ${kept === undefined ? 'drops' : 'keeps'} ${what}`, async () => {
          const out = await run(name, sent)
          expect(out.stored, 'the reply is stored').to.exist
          expect(out.stored!.answers, 'stored').to.deep.equal(kept)
          expect(out.sent, 'the AI service is called').to.exist
          expect(out.sent!.answers, 'sent to the AI service').to.deep.equal(kept)
          expect(out.sent!.query).to.equal(TEXT)
        })
      }
    }
  })
})
