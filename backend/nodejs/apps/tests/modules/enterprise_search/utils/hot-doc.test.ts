import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { EventEmitter } from 'events'
import mongoose from 'mongoose'
import {
  appendMessageFeedback,
  aliveDuring,
  appendMessages,
  keepRunAlive,
  markConversationFailed,
} from '../../../../src/modules/enterprise_search/utils/utils'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { ChatSessionMessage } from '../../../../src/modules/enterprise_search/schema/chat.session.message.schema'
import { Logger } from '../../../../src/libs/services/logger.service'
import type { LeaseHandle } from '../../../../src/modules/enterprise_search/services/conversation/turn/run-lease'
import type { IChatSessionDocument, IMessage } from '../../../../src/modules/enterprise_search/types/conversation.interfaces'
import { InMemoryChatStore, oid } from '../controller/chat-test-harness'
import { asRequestUser } from '../../../helpers/request-org-context'

/**
 * The session document is read and rewritten on every turn, so the writes to it stay few and its
 * arrays stay bounded.
 */

const ORG = oid()
const OWNER = oid()

function world(fields: Record<string, unknown> = {}) {
  const store = new InMemoryChatStore()
  store.install()
  const session = store.addSession({ orgId: ORG, userId: OWNER, initiator: OWNER, ...fields })
  // The handlers work on their own copy of the session, as they do after a read.
  return { store, session, doc: ChatSession.hydrate(session.toObject()) as unknown as IChatSessionDocument }
}

const question = (): IMessage => ({ messageType: 'user_query', content: 'q' }) as IMessage

describe('hot session document', () => {
  afterEach(() => {
    sinon.restore()
  })

  describe('an append moves lastActivityAt in the same write', () => {
    it('forward to now, with no second session write', async () => {
      const { store, session } = world({ lastActivityAt: 1 })
      const before = Date.now()

      await appendMessages(session._id, ORG, [question()])

      expect(store.session(session._id)?.get('lastActivityAt')).to.be.at.least(before)
      expect(store.writes.filter((w) => w.startsWith('chatSession.'))).to.deep.equal(['chatSession.allocateSeq'])
    })

    it('never backwards', async () => {
      const later = Date.now() + 60_000
      const { store, session } = world({ lastActivityAt: later })

      await appendMessages(session._id, ORG, [question()])

      expect(store.session(session._id)?.get('lastActivityAt')).to.equal(later)
    })
  })

  describe('keepRunAlive', () => {
    const lease = { runId: 'run-1' } as LeaseHandle

    it('writes nothing for a run that holds a lease', () => {
      const clock = sinon.useFakeTimers()
      const update = sinon.stub(ChatSession, 'updateOne').resolves({ matchedCount: 1 } as never)

      keepRunAlive(new EventEmitter(), oid(), undefined, lease)
      clock.tick(5 * 60_000)

      expect(update.called).to.equal(false)
    })

    it('beats every 15 seconds for a run without one, until its stream closes', async () => {
      const clock = sinon.useFakeTimers()
      const update = sinon.stub(ChatSession, 'updateOne').resolves({ matchedCount: 1 } as never)
      const stream = new EventEmitter()

      // The beats run in the request's org, as the chat routes run them.
      await asRequestUser({ orgId: String(ORG), userId: String(OWNER) }, async () => {
        keepRunAlive(stream, oid(), 'reservation-1')
        await clock.tickAsync(2 * 60_000)
        stream.emit('close')
        await clock.tickAsync(2 * 60_000)
      })

      expect(update.callCount).to.equal(8)
    })

    it('goes on after a failed write, which reaches nobody', async () => {
      const clock = sinon.useFakeTimers()
      const warn = sinon.stub(Logger.prototype, 'warn')
      const update = sinon.stub(ChatSession, 'updateOne').rejects(new Error('database away'))
      const stream = new EventEmitter()

      const answer = await asRequestUser({ orgId: String(ORG), userId: String(OWNER) }, async () => {
        keepRunAlive(stream, oid(), 'reservation-1')
        const work = aliveDuring(new Promise((resolve) => setTimeout(() => { resolve('answer') }, 60_000)), oid())
        await clock.tickAsync(60_000)
        stream.emit('close')
        return work
      })

      expect(answer).to.equal('answer')
      expect(update.callCount).to.be.at.least(7)
      expect(warn.callCount).to.equal(update.callCount)
    })

    it('stops when the work it covers fails', async () => {
      const clock = sinon.useFakeTimers()
      const update = sinon.stub(ChatSession, 'updateOne').resolves({ matchedCount: 1 } as never)

      await asRequestUser({ orgId: String(ORG), userId: String(OWNER) }, async () => {
        const failed = aliveDuring(Promise.reject(new Error('no answer')), oid()).catch(() => 'failed')
        expect(await failed).to.equal('failed')
        await clock.tickAsync(2 * 60_000)
      })

      expect(update.called).to.equal(false)
    })

    it('sends one write at a time, and another beside one that hangs for a minute', async () => {
      const clock = sinon.useFakeTimers()
      const settle: Array<() => void> = []
      const update = sinon.stub(ChatSession, 'updateOne')
        .callsFake((() => new Promise<void>((resolve) => { settle.push(resolve) })) as never)
      const stream = new EventEmitter()

      await asRequestUser({ orgId: String(ORG), userId: String(OWNER) }, async () => {
        keepRunAlive(stream, oid(), 'reservation-1')
        await clock.tickAsync(60_000)
        expect(update.callCount).to.equal(1)
        await clock.tickAsync(15_000)
        expect(update.callCount).to.equal(2)
        // The first one ends late: the second is still waited for.
        settle[0]?.()
        await clock.tickAsync(45_000)
        expect(update.callCount).to.equal(2)
        settle[1]?.()
        await clock.tickAsync(15_000)
        expect(update.callCount).to.equal(3)
        stream.emit('close')
      })
    })
  })

  describe('conversationErrors', () => {
    it('keeps the newest 50', async () => {
      const old = Array.from({ length: 50 }, (_, i) => ({ message: `old ${String(i)}`, errorType: 'internal_error' }))
      const { store, session, doc } = world({ conversationErrors: old })

      await markConversationFailed(doc, 'It failed')

      const errors = store.session(session._id)?.toObject().conversationErrors as Array<{ message: string }>
      expect(errors).to.have.length(50)
      expect(errors[0]?.message).to.equal('old 1')
      expect(errors[49]?.message).to.equal('It failed')
    })

    it('keeps a stack off the session document and out of the logs: a stack starts with the error text', async () => {
      const logged = (['error', 'warn', 'info', 'debug'] as const).map((level) => sinon.stub(Logger.prototype, level))
      const { store, session, doc } = world()

      await markConversationFailed(doc, 'It failed', null, 'internal_error', 'Error: boom\n    at handler.ts:1')

      const errors = store.session(session._id)?.toObject().conversationErrors as Array<{ stack?: string }>
      expect(errors[0]?.stack).to.equal(undefined)
      expect(JSON.stringify(logged.map((stub) => stub.args))).to.not.contain('boom')
    })
  })

  describe('feedback', () => {
    async function answered() {
      const w = world()
      const [bot] = await appendMessages(w.session._id, ORG, [{ messageType: 'bot_response', content: 'a' } as IMessage])
      const feedbackOf = (): Array<{ feedbackProvider: mongoose.Types.ObjectId; isHelpful?: boolean; comments?: { positive?: string } }> =>
        w.store.messagesOf(w.session._id)[0]?.feedback as never
      return { ...w, botId: bot!._id, feedbackOf }
    }

    it('keeps one entry per person: a second vote replaces the first, and leaves other people’s', async () => {
      const { botId, feedbackOf } = await answered()
      const other = oid()

      await appendMessageFeedback(botId, ORG, { isHelpful: true, feedbackProvider: OWNER })
      await appendMessageFeedback(botId, ORG, { isHelpful: true, feedbackProvider: other })
      await appendMessageFeedback(botId, ORG, { isHelpful: false, feedbackProvider: OWNER })

      expect(feedbackOf().map((f) => [String(f.feedbackProvider), f.isHelpful])).to.deep.equal([
        [String(other), true],
        [String(OWNER), false],
      ])
    })

    it('checks an entry against the schema before writing, and drops fields it does not know', async () => {
      const { botId, feedbackOf } = await answered()

      let caught: unknown
      try {
        await appendMessageFeedback(botId, ORG, { ratings: { accuracy: 9 }, feedbackProvider: OWNER })
      } catch (error) {
        caught = error
      }
      expect(caught).to.be.instanceOf(mongoose.Error.ValidationError)
      expect(feedbackOf()).to.deep.equal([])

      await appendMessageFeedback(botId, ORG, { isHelpful: true, feedbackProvider: OWNER, unknownField: 1 })
      expect(feedbackOf()[0]).to.not.have.property('unknownField')
    })

    it('stores text that looks like a field reference as written, never as an expression', async () => {
      const { botId } = await answered()

      await appendMessageFeedback(botId, ORG, { isHelpful: true, feedbackProvider: OWNER, comments: { positive: '$content' } })

      const [, pipeline] = (ChatSessionMessage.findOneAndUpdate as sinon.SinonStub).lastCall.args as [unknown, Array<Record<string, any>>]
      const added = pipeline[0]?.$set.feedback.$concatArrays[1]
      expect(added.$literal[0].comments).to.deep.equal({ positive: '$content' })
    })
  })
})
