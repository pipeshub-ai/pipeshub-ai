import 'reflect-metadata'
import { expect } from 'chai'
import mongoose, { Types } from 'mongoose'
import sinon from 'sinon'
import * as controller from '../../../../src/modules/enterprise_search/controller/es_controller'
import { CHAT_ERROR_MESSAGES } from '../../../../src/modules/enterprise_search/utils/chat-error-messages'
import { conversationExtensions } from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { replaceMessageWithError } from '../../../../src/modules/enterprise_search/utils/utils'
import { resetActiveRunsForTests, stopAllRuns } from '../../../../src/modules/enterprise_search/utils/active-runs'
import Citation from '../../../../src/modules/enterprise_search/schema/citation.schema'
import { DETACHED_RUN_MAX_MS } from '../../../../src/modules/enterprise_search/utils/stream-lifecycle'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { FakeAIBackend, FakeSSEResponse, InMemoryChatStore, settle } from './chat-test-harness'
import { AGENT_KEY, ORG, OWNER, appConfig, asOwnerRequest, finalAnswer, seedConversation } from './streaming-flows'
import { turnDeps } from '../helpers/turn-deps'
import { withOwnerGrant } from '../helpers/conversation-grant'
import { inRequestOrg } from '../../../helpers/request-org-context'

/** A regenerate that fails leaves the answer it was to replace as stored, so a reload shows it. */

type Row = Record<string, unknown>

/** What an answer holds besides its text. */
const KEPT = {
  attachments: [{ recordId: 'rec-1', recordName: 'plan.pdf' }],
  feedback: [{ isHelpful: true, timestamp: 1 }],
  modelInfo: { modelKey: 'old-key', modelName: 'old-model' },
  citations: [{ citationId: new Types.ObjectId(), relevanceScore: 0.9, excerpt: 'As planned.' }],
}

function world(agent: boolean) {
  const store = new InMemoryChatStore()
  const ai = new FakeAIBackend()
  store.install()
  ai.install()
  const { session, botId } = seedConversation(store, agent)
  const row = (id = botId): Row => JSON.parse(JSON.stringify(store.messagesOf(session._id).find((m) => String(m._id) === id))) as Row
  const answer = () => store.messages.find((m) => String(m._id) === botId)!
  const status = () => store.session(String(session._id))!.toObject() as unknown as Row

  const regenerate = async (messageId = botId, body: Row = {}) => {
    const res = new FakeSSEResponse()
    const req = withOwnerGrant({
      headers: { authorization: 'Bearer token' },
      params: { conversationId: String(session._id), messageId, ...(agent && { agentKey: AGENT_KEY }) },
      body,
      query: {},
      user: { userId: OWNER, orgId: ORG },
      context: { requestId: 'req-regenerate' },
    })
    const handler = agent ? controller.regenerateAgentAnswers(appConfig, turnDeps()) : controller.regenerateAnswers(appConfig, turnDeps())
    void inRequestOrg(handler)(req as never, res as never, sinon.stub() as never)
    await settle()
    return res
  }
  const half = () => ai.send('TEXT_MESSAGE_CONTENT', { runId: 'run-root', messageId: 'm1', delta: 'Half of a new' })
  return { store, ai, session, botId, answer, row, status, regenerate, half }
}

describe('a regenerate that fails keeps the stored answer', () => {
  beforeEach(() => {
    resetActiveRunsForTests()
    registerAppUpstreams(appConfig)
    // The final frame reads the citations of the answers it carries only when connected.
    Object.defineProperty(mongoose.connection, 'readyState', { configurable: true, get: () => 1 })
    sinon.stub(Citation, 'find').returns({ session: () => ({ lean: () => ({ exec: () => Promise.resolve([]) }) }), lean: () => ({ exec: () => Promise.resolve([]) }) } as never)
  })
  afterEach(() => {
    resetActiveRunsForTests()
    registerUpstreams({})
    delete (mongoose.connection as unknown as { readyState?: number }).readyState
    sinon.restore()
  })

  for (const agent of [false, true]) {
    describe(agent ? 'regenerateAgentAnswers' : 'regenerateAnswers', () => {
      type World = ReturnType<typeof world>
      const failures: Array<[string, string, (w: World, res: FakeSSEResponse) => unknown]> = [
        [
          'the AI service reports an error midway',
          'streaming_error',
          (w) => {
            w.half()
            w.ai.send('RUN_ERROR', { message: 'The model stopped.', code: 'internal_error' })
            w.ai.finish()
          },
        ],
        [
          'the stream ends without an answer',
          'no_response',
          (w) => {
            w.half()
            w.ai.finish()
          },
        ],
        [
          'the run ends in an error answer',
          'auth_error',
          (w) => {
            w.half()
            w.ai.send('RUN_FINISHED', { runId: 'run-root', result: { answer: 'The provider rejected the key.', citations: [], errorCode: 'auth_error', answerMatchType: 'Error' } })
            w.ai.finish()
          },
        ],
        [
          'the browser has gone, then the run fails',
          'no_response',
          (w, res) => {
            w.half()
            res.disconnect()
            w.ai.finish()
          },
        ],
        [
          'the server shuts down',
          'interrupted',
          async (w) => {
            w.half()
            await settle()
            await stopAllRuns(5_000)
          },
        ],
      ]
      for (const [name, errorType, fail] of failures) {
        it(name, async () => {
          const gone = name.startsWith('the browser has gone')
          const w = world(agent)
          w.ai.reply(/\/chat\/records\/access$/, 200, { accessible: ['rec-1'], accessibleUrls: [] })
          w.answer().set(KEPT)
          const before = w.row()
          for (const field of ['attachments', 'feedback', 'citations']) expect(before[field], field).to.have.length(1)
          const res = await w.regenerate()

          await fail(w, res)
          if (!gone) await res.ended
          await settle(20)

          expect(w.row(), 'the answer is as it was, to the last field').to.deep.equal(before)
          expect(w.store.messagesOf(w.session._id)).to.have.length(2)
          const chat = w.status()
          expect(chat.status, 'not left in progress').to.equal('Failed')
          const errors = chat.conversationErrors as Row[]
          expect(errors.map((e) => e.errorType), 'the failure is recorded once').to.deep.equal([errorType])
          expect(chat.failReason).to.equal(errors[0]!.message)
          expect(res.eventsOf('RUN_FINISHED'), 'never told as an answer').to.deep.equal([])
          if (!gone) expect(res.eventsOf('RUN_ERROR')).to.have.length(1)
        })
      }

      it('a time limit reached after some text', async () => {
        const w = world(agent)
        const { turns } = conversationExtensions()
        const streamFor = turns.streamFor.bind(turns)
        sinon.stub(turns, 'streamFor').callsFake((...args) => Object.assign(Object.create(streamFor(...args) as object) as ReturnType<typeof streamFor>, { runLimits: () => ({ maxMs: 1_000 }) }))
        const clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['setInterval', 'clearInterval', 'Date'] })
        const before = w.row()
        const res = await w.regenerate()
        w.half()
        await settle()
        asOwnerRequest(() => clock.tick(10_000))
        await settle(20)

        expect(w.row()).to.deep.equal(before)
        expect(w.status()).to.include({ status: 'Failed', failReason: CHAT_ERROR_MESSAGES.timedOut })
        expect(res.eventsOf('RUN_ERROR').map((e) => e.data.message)).to.deep.equal([CHAT_ERROR_MESSAGES.timedOut])
      })

      it('nobody came back to an edited question before the cap: the question stays as it was too', async () => {
        const w = world(agent)
        const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
        const before = w.store.messagesOf(w.session._id)
        const res = await w.regenerate(w.botId, { query: 'What changed in v2?' })
        w.half()
        await settle()
        res.disconnect()
        await settle(10)
        asOwnerRequest(() => clock.tick(DETACHED_RUN_MAX_MS + 1))
        await settle(20)

        expect(w.store.messagesOf(w.session._id)).to.deep.equal(before)
        expect(w.status()).to.include({ status: 'Failed', failReason: CHAT_ERROR_MESSAGES.interrupted })
      })

      it('a finished answer replaces it, also after a failed try', async () => {
        const w = world(agent)
        await w.regenerate()
        w.ai.finish()
        await settle(20)
        const res = await w.regenerate()
        w.ai.send('RUN_FINISHED', finalAnswer('A fresh answer.'))
        w.ai.finish()
        await settle(20)

        expect(res.eventsOf('RUN_ERROR')).to.deep.equal([])
        expect(w.row()).to.include({ messageType: 'bot_response', content: 'A fresh answer.' })
        expect(w.status().status).to.equal('Complete')
      })

      it("an answer that never was (a failed first try) is replaced by the new try's error", async () => {
        const w = world(agent)
        w.store.addMessage(w.session, { messageType: 'user_query', content: 'And now?' })
        const failed = w.store.addMessage(w.session, { messageType: 'error', content: 'The first failure.' })
        await w.regenerate(String(failed._id))
        w.ai.finish()
        await settle(20)

        expect(w.row(String(failed._id))).to.include({ messageType: 'error', content: CHAT_ERROR_MESSAGES.interrupted })
      })

      it("the user's Stop still puts what streamed in its place, stopped", async () => {
        const w = world(agent)
        const res = await w.regenerate()
        w.half()
        w.ai.send('RUN_FINISHED', { runId: 'run-root', result: { answer: 'Half of a new', citations: [], status: 'stopped' } })
        w.ai.finish()
        await settle(20)

        expect(w.row()).to.include({ messageType: 'bot_response', content: 'Half of a new', status: 'stopped' })
        expect(w.status().status).to.equal('Stopped')
        expect(res.eventsOf('RUN_FINISHED')).to.have.length(1)
      })
    })
  }

  for (const agent of [false, true]) {
    const failed: Array<[string, (w: ReturnType<typeof world>) => unknown]> = [
      ['the server shuts down', () => stopAllRuns(5_000)],
      ['the stream ends without an answer', (w) => w.ai.finish()],
      [
        'the run ends in an error answer',
        (w) => {
          w.ai.send('RUN_FINISHED', { runId: 'run-root', result: { answer: 'The provider rejected the key.', citations: [], errorCode: 'auth_error', answerMatchType: 'Error', parts: [{ type: 'tool_call', toolCallId: 'c1', toolName: 'jira__create_issue', status: 'completed', approved: true }] } })
          w.ai.finish()
        },
      ],
    ]
    for (const [how, fail] of failed) {
      it(`${agent ? 'an agent' : 'a chat'}: a failed try that ran an approved action is not made again (${how})`, async () => {
        const w = world(agent)
        await w.regenerate()
        w.half()
        w.ai.send('TOOL_CALL_START', { runId: 'run-root', toolCallId: 'c1', toolCallName: 'jira__create_issue', approved: true })
        await settle()
        await fail(w)
        await settle(20)
        resetActiveRunsForTests()

        const again = await w.regenerate()

        expect(again.eventsOf('RUN_ERROR').map((e) => String(e.data.message)).join(), 'the second try is refused').to.contain('ran an action')
      })
    }

    it(`${agent ? 'an agent' : 'a chat'}: a failed try that ran an approved action is not made again (a time limit)`, async () => {
      const w = world(agent)
      const { turns } = conversationExtensions()
      const streamFor = turns.streamFor.bind(turns)
      sinon.stub(turns, 'streamFor').callsFake((...args) => Object.assign(Object.create(streamFor(...args) as object) as ReturnType<typeof streamFor>, { runLimits: () => ({ maxMs: 1_000 }) }))
      const clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['setInterval', 'clearInterval', 'Date'] })
      const first = await w.regenerate()
      // No text: the time limit has a branch of its own for that.
      if (agent) w.half()
      w.ai.send('TOOL_CALL_START', { runId: 'run-root', toolCallId: 'c1', toolCallName: 'jira__create_issue', approved: true })
      await settle()
      asOwnerRequest(() => clock.tick(10_000))
      await settle(20)
      clock.restore()
      expect(first.eventsOf('RUN_ERROR').map((e) => e.data.message)).to.deep.equal([CHAT_ERROR_MESSAGES.timedOut])

      const again = await w.regenerate()

      expect(again.eventsOf('RUN_ERROR').map((e) => String(e.data.message)).join(), 'the second try is refused').to.contain('ran an action')
    })

    it(`${agent ? 'an agent' : 'a chat'}: a failed try whose action was only asked for, or not allowed, may be made again`, async () => {
      const w = world(agent)
      await w.regenerate()
      w.half()
      w.ai.send('TOOL_CALL_START', { runId: 'run-root', toolCallId: 'c1', toolCallName: 'jira__create_issue' })
      w.ai.send('TOOL_CALL_RESULT', { runId: 'run-root', toolCallId: 'c1', content: 'Denied', status: 'blocked' })
      w.ai.finish()
      await settle(20)

      const again = await w.regenerate()

      expect(again.eventsOf('RUN_ERROR')).to.deep.equal([])
      expect(w.status().status).to.equal('Inprogress')
      w.ai.finish()
      await settle(20)
    })
  }

  for (const [whose, ranBy] of [["the owner's", OWNER], ["another person's", String(new Types.ObjectId())]] as const)
    it(`${whose} failed try that acted is still known once the chat's list of failures has dropped it`, async () => {
      const w = world(false)
      await replaceMessageWithError(w.status() as never, w.botId, 'It failed.', null, 'auth_error', undefined, undefined, { requestedBy: new Types.ObjectId(ranBy), ranAction: () => true })
      expect(w.row().metadata).to.deep.include({ ranAction: 'yes' })
      w.store.session(String(w.session._id))!.set('conversationErrors', [])

      const again = await w.regenerate()
      expect(String(again.eventsOf('RUN_ERROR')[0]?.data.message)).to.contain('ran an action')
    })

  it("another person's failed try that acted is kept without its reason, which the owner is not to read", async () => {
    const w = world(false)
    const other = new Types.ObjectId()
    await replaceMessageWithError(w.status() as never, w.botId, 'It read the plan of Q4.', null, 'auth_error', undefined, undefined, { requestedBy: other, ranAction: () => true })

    const [error, ...more] = JSON.parse(JSON.stringify(w.status().conversationErrors)) as Row[]
    expect(more).to.deep.equal([])
    expect(error).to.deep.include({ message: CHAT_ERROR_MESSAGES.interrupted, messageId: w.botId, requestedBy: String(other) })
    expect(JSON.stringify(w.status())).to.not.contain('Q4')
    const again = await w.regenerate()
    expect(String(again.eventsOf('RUN_ERROR')[0]?.data.message)).to.contain('ran an action')
  })

  it('the error frame checks the kept answer for its reader, as an earlier answer is', async () => {
    const w = world(false)
    w.ai.reply(/\/chat\/records\/access$/, 200, { accessible: [], accessibleUrls: [] })
    w.answer().set({ content: 'A lost answer.', attachments: KEPT.attachments })
    const res = await w.regenerate()
    w.ai.finish()
    await res.ended

    const [error] = res.eventsOf('RUN_ERROR')
    const rows = (error!.data.conversation as { messages: Row[] }).messages
    expect(rows.find((m) => String(m._id) === w.botId)?.answerHidden).to.not.equal(undefined)
    expect(JSON.stringify(rows)).to.not.contain('A lost answer.')
  })
})
