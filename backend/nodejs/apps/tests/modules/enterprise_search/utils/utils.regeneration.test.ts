import 'reflect-metadata'
import { asRequestUser } from '../../../helpers/request-org-context'
/** Runs `fn` as a request of `orgId` does: the helpers act only for the org the call runs as. */
const inOrg = <T>(orgId: unknown, fn: () => T): T => asRequestUser({ orgId: String(orgId) }, fn)
import { expect } from 'chai'
import sinon from 'sinon'
import * as chatUtils from '../../../../src/modules/enterprise_search/utils/utils'
import mongoose from 'mongoose'
import type { Response } from 'express'
import * as utilsModule from '../../../../src/modules/enterprise_search/utils/utils'
import { handleRegenerationStreamData } from '../../../../src/modules/enterprise_search/utils/utils'
import { useDocumentAsSession } from './doc-backed-repo'
import { setConversationRepository } from '../../../../src/libs/repositories/conversation'

// The helpers write the session through the repository; these run them with the test's
// document-like conversation standing in for the stored row (its own `save` stub is the write).
// The default repository is put back in afterEach.
const handleRegenerationSuccess = (...args: any[]): Promise<any> => {
  useDocumentAsSession(args[1])
  return (utilsModule.handleRegenerationSuccess as any)(...args)
}
const handleRegenerationError = (...args: any[]): Promise<any> => {
  useDocumentAsSession(args[2])
  return (utilsModule.handleRegenerationError as any)(...args)
}
import { CHAT_ERROR_MESSAGES } from '../../../../src/modules/enterprise_search/utils/chat-error-messages'
import { AGUI_PROTOCOL, frameAGUI } from '../../../../src/modules/enterprise_search/utils/agui'
import { StreamedTranscript } from '../../../../src/modules/enterprise_search/utils/turn-stream'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { InternalServerError } from '../../../../src/libs/errors/http.errors'
import { CONVERSATION_STATUS } from '../../../../src/modules/enterprise_search/constants/constants'
import Citation from '../../../../src/modules/enterprise_search/schema/citation.schema'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { ChatSessionMessage } from '../../../../src/modules/enterprise_search/schema/chat.session.message.schema'
import type { Tx } from '../../../../src/libs/repositories/uow'
import { MongoTx } from '../../../../src/libs/repositories/mongo'
import type {
  IAIModel,
  IAIResponse,
  IChatSessionDocument,
} from '../../../../src/modules/enterprise_search/types/conversation.interfaces'

interface ConversationError {
  message: string
  errorType: string
  messageId?: mongoose.Types.ObjectId
  stack?: string
}

interface FakeConversation {
  _id: mongoose.Types.ObjectId
  orgId: mongoose.Types.ObjectId
  userId?: mongoose.Types.ObjectId
  status: string
  failReason?: string
  lastActivityAt?: number
  agentKey?: string
  modelInfo: Partial<IAIModel>
  conversationErrors: ConversationError[]
  save: sinon.SinonStub
  toObject: () => Record<string, unknown>
}

interface FakeResponse {
  write: sinon.SinonStub
  flush: sinon.SinonStub
  writeHead: sinon.SinonStub
}

interface ReplacedMessage {
  messageType: string
  content: string
  sessionId: mongoose.Types.ObjectId
  orgId: mongoose.Types.ObjectId
  seq: number
  changeRev?: number
  status?: string
  citations?: Array<{ citationId: mongoose.Types.ObjectId }>
}

const makeConversation = (overrides: Partial<FakeConversation> = {}): FakeConversation => {
  const conversation: FakeConversation = {
    _id: new mongoose.Types.ObjectId(),
    orgId: new mongoose.Types.ObjectId(),
    status: CONVERSATION_STATUS.INPROGRESS,
    modelInfo: { modelKey: 'old-key', modelName: 'old-model', modelProvider: 'old', chatMode: 'quick' },
    conversationErrors: [],
    save: sinon.stub(),
    toObject: () => ({ _id: conversation._id, title: 'Quarterly numbers', status: conversation.status }),
    ...overrides,
  }
  if (!overrides.save) conversation.save.resolves(conversation)
  return conversation
}

/** The terminal session write is a conditional `updateOne`, never a whole-document `save()`. */
const stubSessionWrite = (matchedCount = 1): sinon.SinonStub =>
  sinon.stub(ChatSession, 'updateOne').resolves({ matchedCount } as never)

const asDoc = (conversation: FakeConversation): IChatSessionDocument =>
  conversation as unknown as IChatSessionDocument

const at = <T>(items: readonly T[], index = 0): T => {
  const item = items[index]
  if (item === undefined) throw new Error(`expected an element at index ${String(index)}`)
  return item
}

const makeRes = (): FakeResponse => ({
  write: sinon.stub().returns(true),
  flush: sinon.stub(),
  writeHead: sinon.stub(),
})

const asRes = (res: FakeResponse): Response => res as unknown as Response

const written = (res: FakeResponse): string =>
  res.write.getCalls().map((call) => String(call.args[0])).join('')

/** The persistence writes the stream handler starts without awaiting, handed out through its `trackWrite` hook. */
const pendingWrites: Array<Promise<void>> = []

/** Waits for every write the handler started: the writes themselves, not a guess at how many ticks they take. */
const settle = async (): Promise<void> => {
  while (pendingWrites.length > 0) await Promise.all(pendingWrites.splice(0))
}

const completeAnswer = (overrides: Partial<IAIResponse> = {}): IAIResponse => ({
  answer: 'Revenue grew 12% quarter on quarter.',
  citations: [],
  reason: '',
  answerMatchType: 'Exact Match',
  documentIndexes: [],
  ...overrides,
} as IAIResponse)

interface StreamCall {
  chunk: string
  buffer?: string
  conversation?: FakeConversation | null
  messageId?: mongoose.Types.ObjectId | string | null
  onComplete?: (data: IAIResponse) => void
  accumulator?: StreamedTranscript
  onUpstreamError?: (code: unknown) => void
  onAskUserQuestion?: (payload: unknown) => void
}

const feed = (res: FakeResponse, call: StreamCall): string => {
  if (call.conversation) useDocumentAsSession(call.conversation)
  // As the AI stream's listener runs it: in the org of the request that regenerates.
  const run = (fn: () => string): string => (call.conversation ? inOrg(call.conversation.orgId, fn) : fn())
  return run(() => handleRegenerationStreamData(
    Buffer.from(call.chunk),
    call.buffer ?? '',
    call.conversation ? asDoc(call.conversation) : null,
    call.messageId ?? null,
    null,
    'req-regen',
    asRes(res),
    call.onComplete ?? ((): void => undefined),
    AGUI_PROTOCOL,
    call.accumulator,
    call.onUpstreamError,
    call.onAskUserQuestion,
    undefined,
    (write) => {
      pendingWrites.push(write)
    },
  ))
}

/** The change stamp a row changed in place takes from the session before it is written. */
const STAMP = 9

describe('Regenerating an answer (enterprise search utils)', () => {
  beforeEach(() => {
    sinon.stub(ChatSession, 'findOneAndUpdate').resolves({ rev: STAMP } as never)
  })

  afterEach(() => {
    pendingWrites.length = 0
    sinon.restore()
    setConversationRepository()
  })

  describe('handleRegenerationStreamData on the AG-UI stream', () => {
    it('holds back a frame split across chunks and forwards it whole once it completes', () => {
      const res = makeRes()
      const frame = frameAGUI('TEXT_MESSAGE_CONTENT', { runId: 'run-1', delta: 'Revenue grew' })
      const cut = Math.floor(frame.length / 2)

      const carried = feed(res, { chunk: frame.slice(0, cut) })

      expect(res.write.called).to.equal(false)
      expect(carried).to.equal(frame.slice(0, cut))

      const rest = feed(res, { chunk: frame.slice(cut), buffer: carried })

      expect(rest).to.equal('')
      expect(res.write.calledOnce).to.equal(true)
      expect(written(res)).to.equal(frame)
      expect(res.flush.calledOnce).to.equal(true)
    })

    it('forwards text deltas and remembers only the root run for a partial save', () => {
      const res = makeRes()
      const accumulator = new StreamedTranscript()
      const chunk =
        frameAGUI('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'Revenue ' }) +
        frameAGUI('TEXT_MESSAGE_CONTENT', { runId: 'sub', parentRunId: 'root', delta: '[sub-agent notes]' }) +
        frameAGUI('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'grew 12%.' })

      feed(res, { chunk, accumulator })

      expect(accumulator.getText()).to.equal('Revenue grew 12%.')
      expect(written(res)).to.equal(chunk)
    })

    it('drops a text delta whose data is not valid JSON: only frames it can read reach the browser', () => {
      const res = makeRes()
      const accumulator = new StreamedTranscript()
      const chunk = 'event: TEXT_MESSAGE_CONTENT\ndata: {not json\n\n'

      feed(res, { chunk, accumulator })

      expect(res.write.called).to.equal(false)
      expect(accumulator.hasContent()).to.equal(false)
    })

    it('keeps the tool steps for a stopped regeneration, as the turn stream does', () => {
      const res = makeRes()
      const accumulator = new StreamedTranscript()
      const chunk =
        frameAGUI('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'Checking the report.' }) +
        frameAGUI('TOOL_CALL_START', { runId: 'root', toolCallId: 'c1', toolCallName: 'search' }) +
        frameAGUI('TOOL_CALL_ARGS', { runId: 'root', toolCallId: 'c1', delta: '{}', argsSummary: 'Q3 report' }) +
        frameAGUI('TOOL_CALL_RESULT', { runId: 'root', toolCallId: 'c1', status: 'completed', resultSummary: '2 files' })

      feed(res, { chunk, accumulator })

      expect(written(res)).to.equal(chunk)
      expect(accumulator.getText()).to.equal('')
      expect(accumulator.getParts()).to.deep.equal([
        { type: 'text', content: 'Checking the report.' },
        { type: 'tool_call', toolCallId: 'c1', toolName: 'search', status: 'completed', argsSummary: 'Q3 report', resultSummary: '2 files' },
        { type: 'text', content: '', isFinal: true },
      ])
    })

    it('hands RUN_FINISHED to the caller instead of the client, but keeps the frames around it', () => {
      const res = makeRes()
      const onComplete = sinon.stub()
      const result = completeAnswer()
      const before = frameAGUI('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'Revenue grew 12%.' })
      const after = frameAGUI('STATE_SNAPSHOT', { snapshot: { status: 'running_tool', current_tool: 'search' } })

      feed(res, { chunk: before + frameAGUI('RUN_FINISHED', { result }) + after, onComplete })

      expect(onComplete.calledOnceWithExactly(result)).to.equal(true)
      expect(written(res)).to.equal(before + after)
      expect(written(res)).to.not.include('RUN_FINISHED')
    })

    it('replaces the regenerated message with the error Python reported and forwards RUN_ERROR', async () => {
      const res = makeRes()
      const conversation = makeConversation()
      const messageId = new mongoose.Types.ObjectId()
      const existing = { _id: messageId, sessionId: conversation._id, orgId: conversation.orgId, seq: 4 }
      sinon.stub(ChatSessionMessage, 'findOne').resolves(existing)
      const replace = sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves(existing)
      const sessionWrite = stubSessionWrite()
      const frame = frameAGUI('RUN_ERROR', { message: 'The AI model is not configured.', code: 'llm_config' })

      feed(res, { chunk: frame, conversation, messageId })
      await settle()

      expect(written(res)).to.equal(frame)
      expect(replace.calledOnce).to.equal(true)
      const [filter, replacement] = replace.firstCall.args as [{ _id: mongoose.Types.ObjectId }, ReplacedMessage]
      expect(String(filter._id)).to.equal(String(messageId))
      expect(replacement.messageType).to.equal('error')
      expect(replacement.content).to.equal('The AI model is not configured.')
      expect(replacement.seq).to.equal(4)
      expect(replacement.changeRev).to.equal(STAMP)
      expect(conversation.status).to.equal(CONVERSATION_STATUS.FAILED)
      expect(conversation.failReason).to.equal('The AI model is not configured.')
      expect(at(conversation.conversationErrors).messageId?.toString()).to.equal(messageId.toString())
      expect(sessionWrite.calledOnce).to.equal(true)
      const [writeFilter, update] = sessionWrite.firstCall.args as [Record<string, unknown>, Record<string, any>]
      expect(writeFilter).to.deep.include({ _id: String(conversation._id), isDeleted: false })
      expect(update.$set).to.include({ status: CONVERSATION_STATUS.FAILED, failReason: 'The AI model is not configured.' })
      expect(update.$push.conversationErrors.$each[0].messageId.toString()).to.equal(messageId.toString())
      expect(update.$inc, 'the row took its own stamp; the session write adds none').to.equal(undefined)
    })

    it("reports RUN_ERROR to the caller with Python's raw code", async () => {
      const res = makeRes()
      const onUpstreamError = sinon.spy()

      feed(res, { chunk: frameAGUI('RUN_ERROR', { message: 'nope', code: 'llm_config' }), onUpstreamError })

      expect(onUpstreamError.calledOnceWithExactly('llm_config')).to.equal(true)
    })

    it('neither reports nor passes on a RUN_ERROR whose data is null, so the run ends on the awaited no-answer path', async () => {
      const res = makeRes()
      const conversation = makeConversation()
      const messageId = new mongoose.Types.ObjectId()
      const replace = sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves({ _id: messageId } as never)
      const onUpstreamError = sinon.spy()

      expect(() =>
        feed(res, { chunk: 'event: RUN_ERROR\ndata: null\n\n', conversation, messageId, onUpstreamError }),
      ).to.not.throw()
      await settle()

      expect(onUpstreamError.called).to.equal(false)
      expect(replace.called, 'no detached write').to.equal(false)
      expect(written(res), 'not forwarded').to.equal('')
    })

    it("forwards a sub-agent's RUN_ERROR without reporting it or touching the message", async () => {
      const res = makeRes()
      const conversation = makeConversation()
      const messageId = new mongoose.Types.ObjectId()
      const replace = sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves({ _id: messageId } as never)
      const onUpstreamError = sinon.spy()
      const frame = frameAGUI('RUN_ERROR', { runId: 'child', parentRunId: 'root', message: 'tool timeout', code: 'agent_error' })

      feed(res, { chunk: frame, conversation, messageId, onUpstreamError })
      await settle()

      expect(onUpstreamError.called).to.equal(false)
      expect(replace.called).to.equal(false)
      expect(conversation.failReason).to.equal(undefined)
      expect(written(res), 'forwarded once').to.equal(frame)
    })

    it('saves the standard failure text when RUN_ERROR carries no message', async () => {
      const res = makeRes()
      const conversation = makeConversation()
      const messageId = new mongoose.Types.ObjectId()
      sinon.stub(ChatSessionMessage, 'findOne').resolves({ _id: messageId, seq: 1 })
      const replace = sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves({ _id: messageId })
      stubSessionWrite()

      feed(res, { chunk: frameAGUI('RUN_ERROR', { code: 'boom' }), conversation, messageId })
      await settle()

      const replacement = replace.firstCall.args[1] as ReplacedMessage
      expect(replacement.content).to.equal(CHAT_ERROR_MESSAGES.failed)
      expect(conversation.failReason).to.equal(CHAT_ERROR_MESSAGES.failed)
    })

    it('keeps streaming when saving the RUN_ERROR fails', async () => {
      const res = makeRes()
      const conversation = makeConversation()
      const messageId = new mongoose.Types.ObjectId()
      sinon.stub(ChatSessionMessage, 'findOne').resolves({ _id: messageId, seq: 1 })
      sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves({ _id: messageId })
      sinon.stub(ChatSession, 'updateOne').rejects(new Error('mongo down'))
      const frame = frameAGUI('RUN_ERROR', { message: 'Rate limited' })
      const unhandled = sinon.spy()
      process.on('unhandledRejection', unhandled)

      try {
        expect(() => feed(res, { chunk: frame, conversation, messageId })).to.not.throw()
        await settle()
      } finally {
        process.removeListener('unhandledRejection', unhandled)
      }

      expect(written(res)).to.equal(frame)
      expect(unhandled.called).to.equal(false)
    })

    it('does not touch any message when RUN_ERROR arrives without a message to replace', async () => {
      const res = makeRes()
      const conversation = makeConversation()
      const findById = sinon.stub(ChatSessionMessage, 'findOne')
      const sessionWrite = stubSessionWrite()
      const frame = frameAGUI('RUN_ERROR', { message: 'nope' })

      feed(res, { chunk: frame, conversation, messageId: null })
      await settle()

      expect(written(res)).to.equal(frame)
      expect(findById.called).to.equal(false)
      expect(sessionWrite.called).to.equal(false)
    })

    it('reports an ask_user_question for an agent regeneration and forwards it', async () => {
      const res = makeRes()
      const conversation = makeConversation({ agentKey: 'agent-1' })
      const insert = sinon.stub(ChatSessionMessage, 'insertMany').resolves([])
      const toolData = { question: 'Which region?', options: ['EMEA', 'APAC'] }
      const frame = frameAGUI('CUSTOM', { name: 'ask_user_question', value: { toolData } })
      const onAskUserQuestion = sinon.spy()

      feed(res, { chunk: frame, conversation, onAskUserQuestion })
      await settle()

      expect(written(res)).to.equal(frame)
      expect(onAskUserQuestion.firstCall.args[0]).to.deep.equal(toolData)
      // The payload rides on the regenerated answer itself (see
      // attachAskUserQuestionToMessage) — a second row would outlive the next
      // regeneration and restore a card that answer never asked.
      expect(insert.called).to.equal(false)
    })

    it('reports an ask_user_question for a plain chat regeneration too, so a reload can restore the card', async () => {
      const res = makeRes()
      const conversation = makeConversation()
      const insert = sinon.stub(ChatSessionMessage, 'insertMany').resolves([])
      const toolData = { q: 1 }
      const frame = frameAGUI('CUSTOM', { name: 'ask_user_question', value: { toolData } })
      const onAskUserQuestion = sinon.spy()

      feed(res, { chunk: frame, conversation, onAskUserQuestion })
      await settle()

      expect(written(res)).to.equal(frame)
      expect(onAskUserQuestion.firstCall.args[0]).to.deep.equal(toolData)
      expect(insert.called).to.equal(false)
    })

    it('keeps streaming when an ask_user_question frame has no payload', async () => {
      const res = makeRes()
      const conversation = makeConversation({ agentKey: 'agent-1' })
      const insert = sinon.stub(ChatSessionMessage, 'insertMany')
      const frame = frameAGUI('CUSTOM', { name: 'ask_user_question', value: { toolData: {} } })
      const unhandled = sinon.spy()
      process.on('unhandledRejection', unhandled)

      try {
        feed(res, { chunk: frame, conversation })
        await settle()
      } finally {
        process.removeListener('unhandledRejection', unhandled)
      }

      expect(written(res)).to.equal(frame)
      expect(insert.called).to.equal(false)
      expect(unhandled.called).to.equal(false)
    })

    it('drops a CUSTOM frame it cannot read', () => {
      const res = makeRes()
      const chunk = 'event: CUSTOM\ndata: {broken\n\n'

      feed(res, { chunk, conversation: makeConversation() })

      expect(res.write.called).to.equal(false)
    })

    it('forwards CUSTOM frames untouched when there is no conversation to save to', () => {
      const res = makeRes()
      const insert = sinon.stub(ChatSessionMessage, 'insertMany')
      const frame = frameAGUI('CUSTOM', { name: 'ask_user_question', value: { toolData: {} } })

      feed(res, { chunk: frame, conversation: null })

      expect(written(res)).to.equal(frame)
      expect(insert.called).to.equal(false)
    })
  })

  describe('handleRegenerationSuccess', () => {
    // The repository inserts an answer's citations in one call; their fields are the AI service's, not validated here.
    const stubCitationSave = (): sinon.SinonStub =>
      sinon.stub(Citation, 'insertMany').callsFake(((docs: object[]) => Promise.resolve(docs.map((d) => new Citation(d)))) as never)

    beforeEach(() => {
      stubSessionWrite()
    })

    it('replaces the original message in place and stamps new citations with the caller org', async () => {
      const conversation = makeConversation()
      const messageId = new mongoose.Types.ObjectId()
      const existing = { _id: messageId, sessionId: conversation._id, orgId: conversation.orgId, seq: 6 }
      sinon.stub(ChatSessionMessage, 'findOne').resolves(existing)
      const replace = sinon.stub(ChatSessionMessage, 'findOneAndReplace').callsFake(
        (_filter: unknown, replacement: unknown) =>
          Promise.resolve({ toObject: () => ({ _id: messageId, ...(replacement as object) }) }) as never,
      )
      const citationSave = stubCitationSave()
      const orgId = new mongoose.Types.ObjectId().toString()
      const data = completeAnswer({
        citations: [
          {
            content: 'Q3 revenue: $12M',
            chunkIndex: 2,
            citationType: 'vectordb|document',
            metadata: { recordId: 'rec-1', orgId: 'spoofed-org' },
          },
        ] as unknown as IAIResponse['citations'],
      })
      const modelInfo: IAIModel = {
        modelKey: 'new-key',
        modelName: 'gpt-x',
        modelProvider: 'openai',
        chatMode: 'deep',
      }

      const outcome = await inOrg(conversation.orgId, () => handleRegenerationSuccess(
        data,
        asDoc(conversation),
        messageId,
        orgId,
        null,
        modelInfo,
      ))
      const response: unknown = outcome.conversation
      const { savedCitations } = outcome

      expect(citationSave.calledOnce).to.equal(true)
      expect(savedCitations).to.have.length(1)
      const saved = savedCitations[0] as unknown as { metadata: { orgId: string; recordId: string } }
      expect(saved.metadata.orgId).to.equal(orgId)
      expect(saved.metadata.recordId).to.equal('rec-1')

      const [filter, replacement] = replace.firstCall.args as [{ _id: mongoose.Types.ObjectId }, ReplacedMessage]
      expect(String(filter._id)).to.equal(String(messageId))
      expect(replacement.content).to.equal('Revenue grew 12% quarter on quarter.')
      expect(replacement.messageType).to.equal('bot_response')
      expect(replacement.seq).to.equal(6)
      expect(replacement.changeRev).to.equal(STAMP)
      expect(String(replacement.sessionId)).to.equal(String(conversation._id))
      expect(at(replacement.citations ?? []).citationId.toString()).to.equal(
        (savedCitations[0] as unknown as { _id: mongoose.Types.ObjectId })._id.toString(),
      )

      expect(conversation.status).to.equal(CONVERSATION_STATUS.COMPLETE)
      expect(conversation.modelInfo).to.include({ modelKey: 'new-key', modelName: 'gpt-x', chatMode: 'deep' })
      const [, update] = (ChatSession.updateOne as sinon.SinonStub).firstCall.args as [unknown, Record<string, any>]
      expect(update.$set).to.include({ status: CONVERSATION_STATUS.COMPLETE, 'modelInfo.modelKey': 'new-key', 'modelInfo.chatMode': 'deep' })
      expect(update.$inc, 'the row took its own stamp; the session write adds none').to.equal(undefined)

      const body = response as { title: string; messages: Array<{ content: string; citations: Array<{ citationData?: unknown }> }> }
      expect(body.title).to.equal('Quarterly numbers')
      expect(body.messages).to.have.length(1)
      expect(at(body.messages).content).to.equal('Revenue grew 12% quarter on quarter.')
      expect(at(at(body.messages).citations).citationData).to.equal(savedCitations[0])
    })

    it('stamps ask_user_question onto the replaced bot so a reload can restore the card', async () => {
      const conversation = makeConversation()
      const messageId = new mongoose.Types.ObjectId()
      sinon.stub(ChatSessionMessage, 'findOne').resolves({
        _id: messageId,
        sessionId: conversation._id,
        orgId: conversation.orgId,
        seq: 3,
      })
      const replace = sinon.stub(ChatSessionMessage, 'findOneAndReplace').callsFake(
        (_filter: unknown, replacement: unknown) =>
          Promise.resolve({ toObject: () => ({ _id: messageId, ...(replacement as object) }) }) as never,
      )
      stubCitationSave()
      const askPayload = {
        questions: [{ question: 'Which region?', options: ['EU', 'US'] }],
      }

      await inOrg(conversation.orgId, () => handleRegenerationSuccess(
        completeAnswer({ answer: '', status: 'waiting_input' } as IAIResponse),
        asDoc(conversation),
        messageId,
        conversation.orgId.toString(),
        null,
        undefined,
        askPayload,
      ))

      const replacement = replace.firstCall.args[1] as {
        tools?: Array<{ toolName: string; toolResult: unknown }>
      }
      expect(at(replacement.tools ?? []).toolName).to.equal('ask_user_question')
      expect(at(replacement.tools ?? []).toolResult).to.deep.equal(askPayload)
    })

    it('passes the transaction to citation and conversation saves when one is given', async () => {
      const conversation = makeConversation()
      const messageId = new mongoose.Types.ObjectId()
      const mongoSession = { id: 'txn' } as unknown as mongoose.ClientSession
      const findById = sinon.stub(ChatSessionMessage, 'findOne').resolves({ _id: messageId, seq: 1 })
      sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves({ toObject: () => ({ _id: messageId }) })
      const citationSave = stubCitationSave()

      await inOrg(conversation.orgId, () => handleRegenerationSuccess(
        completeAnswer({ citations: [{ content: 'x', citationType: 'vectordb|document', metadata: {} }] as unknown as IAIResponse['citations'] }),
        asDoc(conversation),
        messageId.toString(),
        new mongoose.Types.ObjectId().toString(),
        new MongoTx(mongoSession),
      ))

      expect(citationSave.firstCall.args[1]).to.deep.equal({ session: mongoSession })
      expect((ChatSession.updateOne as sinon.SinonStub).firstCall.args[2]).to.deep.equal({ session: mongoSession })
      expect(((findById.firstCall.args as unknown[])[2] as { session: unknown }).session).to.equal(mongoSession)
    })

    describe('a failed removal of the stale cards beside the replaced answer', () => {
      const regenerate = async (tx: Tx | null) => {
        const conversation = makeConversation()
        const messageId = new mongoose.Types.ObjectId()
        sinon.stub(ChatSessionMessage, 'findOne').resolves({ _id: messageId, seq: 1 } as never)
        sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves({ toObject: () => ({ _id: messageId }) } as never)
        stubCitationSave()
        useDocumentAsSession(asDoc(conversation))
        const { getConversationRepository } = await import('../../../../src/libs/repositories/conversation')
        const failure = new Error('could not serialize access')
        sinon.stub(getConversationRepository(), 'retireMessages').rejects(failure)
        const out = await inOrg(conversation.orgId, () => (utilsModule.handleRegenerationSuccess as any)(
          completeAnswer(),
          asDoc(conversation),
          messageId.toString(),
          new mongoose.Types.ObjectId().toString(),
          tx,
          undefined,
          undefined,
          [new mongoose.Types.ObjectId()],
        )).then(() => 'saved', (error: unknown) => error)
        return { out, failure }
      }

      it('in a PostgreSQL transaction, fails the write with its own error, so the unit can retry', async () => {
        const kernel = { afterCommit: () => undefined }
        const { out, failure } = await regenerate({ store: 'postgres', pgTx: { kernel } } as unknown as Tx)
        expect(out).to.equal(failure)
      })

      it('with no transaction, is only logged: the answer is saved', async () => {
        const { out } = await regenerate(null)
        expect(out).to.equal('saved')
      })
    })

    it('fails without saving the conversation when the message to replace is gone', async () => {
      const conversation = makeConversation()
      sinon.stub(ChatSessionMessage, 'findOne').resolves(null)
      const replace = sinon.stub(ChatSessionMessage, 'findOneAndReplace')

      let caught: unknown
      try {
        await handleRegenerationSuccess(completeAnswer(), asDoc(conversation), new mongoose.Types.ObjectId(), 'org', null)
      } catch (error) {
        caught = error
      }

      expect(caught).to.be.instanceOf(InternalServerError)
      expect(replace.called).to.equal(false)
      expect((ChatSession.updateOne as sinon.SinonStub).called).to.equal(false)
    })

    it('fails when the conversation cannot be saved', async () => {
      const conversation = makeConversation()
      const messageId = new mongoose.Types.ObjectId()
      sinon.stub(ChatSessionMessage, 'findOne').resolves({ _id: messageId, seq: 1 })
      sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves({ toObject: () => ({}) })
      ;(ChatSession.updateOne as sinon.SinonStub).resolves({ matchedCount: 0 })

      let caught: unknown
      try {
        await inOrg(conversation.orgId, () => handleRegenerationSuccess(completeAnswer(), asDoc(conversation), messageId, 'org', null))
      } catch (error) {
        caught = error
      }

      expect(caught).to.be.instanceOf(InternalServerError)
      expect((caught as Error).message).to.equal('Failed to update conversation with regenerated response')
    })

    it('marks the conversation failed when the regenerated answer is a classified failure', async () => {
      const conversation = makeConversation()
      const messageId = new mongoose.Types.ObjectId()
      sinon.stub(ChatSessionMessage, 'findOne').resolves({ _id: messageId, seq: 1 })
      const replace = sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves({ toObject: () => ({}) })
      const failure = completeAnswer({
        answer: 'Your AI provider rejected the API key. Ask your admin to update it.',
        errorCode: 'auth_error',
      })

      await inOrg(conversation.orgId, () => handleRegenerationSuccess(failure, asDoc(conversation), messageId, 'org', null))

      expect((replace.firstCall.args[1] as ReplacedMessage).messageType).to.equal('error')
      expect(conversation.status).to.equal(CONVERSATION_STATUS.FAILED)
      expect(conversation.failReason).to.equal(failure.answer)
      expect(at(conversation.conversationErrors).errorType).to.equal('auth_error')
    })

    it('keeps a stopped regeneration as a stopped answer', async () => {
      const conversation = makeConversation()
      const messageId = new mongoose.Types.ObjectId()
      sinon.stub(ChatSessionMessage, 'findOne').resolves({ _id: messageId, seq: 1 })
      const replace = sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves({ toObject: () => ({}) })

      await inOrg(conversation.orgId, () => handleRegenerationSuccess(
        completeAnswer({ answer: '', status: 'stopped' }),
        asDoc(conversation),
        messageId,
        'org',
        null,
      ))

      const replacement = replace.firstCall.args[1] as ReplacedMessage
      expect(replacement.status).to.equal('stopped')
      expect(replacement.content).to.equal('')
      expect(conversation.status).to.equal(CONVERSATION_STATUS.STOPPED)
    })

    it("a regeneration requested by someone other than the owner keeps the conversation's stored model; the owner's own sets it", async () => {
      const owner = new mongoose.Types.ObjectId()
      const modelInfo: IAIModel = { modelKey: 'new-key', modelName: 'gpt-x', modelProvider: 'openai', chatMode: 'deep' }
      for (const [requestedBy, sets] of [
        [new mongoose.Types.ObjectId(), false],
        [owner, true],
      ] as const) {
        const conversation = makeConversation({ userId: owner })
        const messageId = new mongoose.Types.ObjectId()
        const findById = sinon.stub(ChatSessionMessage, 'findOne').resolves({ _id: messageId, seq: 1 })
        const replace = sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves({ toObject: () => ({}) } as never)
        const update = ChatSession.updateOne as sinon.SinonStub
        update.resetHistory()

        await inOrg(conversation.orgId, () => handleRegenerationSuccess(completeAnswer(), asDoc(conversation), messageId, 'org', null, modelInfo, undefined, undefined, { requestedBy }))

        const [, change] = update.firstCall.args as [unknown, { $set: Record<string, unknown> }]
        const written = Object.keys(change.$set).filter((field) => field.startsWith('modelInfo'))
        expect(written, `the owner's regeneration: ${String(sets)}`).to.deep.equal(
          sets ? ['modelInfo.modelKey', 'modelInfo.modelName', 'modelInfo.modelProvider', 'modelInfo.chatMode'] : [],
        )
        expect(conversation.modelInfo).to.include(sets ? modelInfo : { modelKey: 'old-key', chatMode: 'quick' })
        findById.restore()
        replace.restore()
      }
    })
  })

  describe('handleRegenerationError', () => {
    const reader = { appConfig: {} as any, userId: 'u', orgId: 'o' }
    const stubMessagesQuery = (messages: unknown[]): sinon.SinonStub => {
      const chain = {
        sort: sinon.stub().returnsThis(),
        skip: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        populate: sinon.stub().returnsThis(),
        session: sinon.stub().returnsThis(),
        lean: sinon.stub().returnsThis(),
        exec: sinon.stub().resolves(messages),
      }
      return sinon.stub(ChatSessionMessage, 'find').returns(chain as never)
    }

    it('shows the plain "unavailable" text and the refreshed conversation, never the raw error', async () => {
      const res = makeRes()
      const conversation = makeConversation()
      const messageId = new mongoose.Types.ObjectId()
      sinon.stub(ChatSessionMessage, 'findOne').resolves({ _id: messageId, seq: 2 })
      sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves({ _id: messageId })
      stubSessionWrite()
      const reloaded = { _id: conversation._id, toObject: () => ({ _id: conversation._id, initiator: 'author-1', title: 'Reloaded', nextSeq: 3 }) }
      const findConversation = sinon.stub(ChatSession, 'findOne').resolves(reloaded as never)
      // The failed answer names who regenerated it, as its write stamps it.
      stubMessagesQuery([{ _id: messageId, messageType: 'error', content: CHAT_ERROR_MESSAGES.unavailable, seq: 2, orgId: 'o', requestedBy: 'u' }])
      const error = Object.assign(new Error('connect ECONNREFUSED 10.0.0.7:8000'), { code: 'ECONNREFUSED' })

      await asRequestUser({ userId: 'u', orgId: String(conversation.orgId) }, () => handleRegenerationError(
        asRes(res), error, asDoc(conversation), messageId, conversation._id.toString(), null, 'req-1', 'regeneration_error', AGUI_PROTOCOL, undefined, undefined, undefined, reader,
      ))

      expect(findConversation.calledOnceWithExactly({ _id: conversation._id.toString(), orgId: conversation.orgId } as never)).to.equal(true)
      const out = written(res)
      expect(out.startsWith('event: RUN_ERROR\n')).to.equal(true)
      const payload = JSON.parse(at(out.split('data: '), 1)) as { message: string; conversation: { title: string; nextSeq?: number; messages: Array<{ content: string; seq?: number }> } }
      expect(payload.message).to.equal(CHAT_ERROR_MESSAGES.unavailable)
      expect(payload.conversation.title).to.equal('Reloaded')
      expect(payload.conversation).to.not.have.property('nextSeq')
      expect(at(payload.conversation.messages).content).to.equal(CHAT_ERROR_MESSAGES.unavailable)
      expect(payload.conversation.messages[0]).to.not.have.property('seq')
      expect(out).to.not.include('10.0.0.7')
      expect(out).to.not.include('ECONNREFUSED')
    })

    it('an error event never carries an answer the reader lost access to', async () => {
      const res = makeRes()
      const conversation = makeConversation()
      const messageId = new mongoose.Types.ObjectId()
      sinon.stub(ChatSessionMessage, 'findOne').resolves({ _id: messageId, seq: 2 })
      sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves({ _id: messageId })
      stubSessionWrite()
      sinon.stub(ChatSession, 'findOne').resolves({ _id: conversation._id, toObject: () => ({ _id: conversation._id, title: 'T' }) } as never)
      stubMessagesQuery([
        { _id: new mongoose.Types.ObjectId(), messageType: 'bot_response', content: 'SECRET-OLD-ANSWER', attachments: [{ recordId: 'rec-lost' }], seq: 1, orgId: 'o' },
        { _id: messageId, messageType: 'error', content: CHAT_ERROR_MESSAGES.unavailable, seq: 2, orgId: 'o' },
      ])
      sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: { accessible: [], accessibleUrls: [] } } as never)
      const secured = { appConfig: { aiBackend: 'http://ai', jwtSecret: 's', scopedJwtSecret: 's2' } as any, userId: 'u', orgId: 'o' }

      await asRequestUser({ userId: 'u', orgId: String(conversation.orgId) }, () => handleRegenerationError(asRes(res), new Error('boom'), asDoc(conversation), messageId, conversation._id.toString(), null, 'req-1', 'regeneration_error', AGUI_PROTOCOL, undefined, undefined, undefined, secured))

      const out = written(res)
      expect(out).to.not.include('SECRET-OLD-ANSWER')
      expect(out).to.include('no_longer_accessible')
    })

    it('an error event has no conversation when it cannot be prepared', async () => {
      const res = makeRes()
      const conversation = makeConversation()
      const messageId = new mongoose.Types.ObjectId()
      sinon.stub(ChatSessionMessage, 'findOne').resolves({ _id: messageId, seq: 2 } as never)
      sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves({ _id: messageId } as never)
      stubSessionWrite()
      sinon.stub(ChatSession, 'findOne').resolves({ _id: conversation._id, toObject: () => ({ _id: conversation._id, title: 'T' }) } as never)
      stubMessagesQuery([{ _id: new mongoose.Types.ObjectId(), messageType: 'bot_response', content: 'EARLIER-ANSWER', seq: 1, orgId: 'o' }])
      const check = sinon.stub(chatUtils, 'conversationForViewer').rejects(new Error('boom'))

      await asRequestUser({ userId: 'u', orgId: String(conversation.orgId) }, () => handleRegenerationError(
        asRes(res), new Error('socket hang up'), asDoc(conversation), messageId, conversation._id.toString(), null, 'req-1', 'regeneration_error', AGUI_PROTOCOL, undefined, undefined, undefined, reader,
      ))

      expect(check.calledOnce).to.equal(true)
      const payload = JSON.parse(at(written(res).split('data: '), 1)) as { message: string; conversation?: unknown }
      expect(payload.message).to.equal(CHAT_ERROR_MESSAGES.interrupted)
      expect(payload).to.not.have.property('conversation')
    })

    it('an error event has no conversation for a caller that names no reader', async () => {
      const res = makeRes()
      const conversation = makeConversation()
      const messageId = new mongoose.Types.ObjectId()
      sinon.stub(ChatSessionMessage, 'findOne').resolves({ _id: messageId, seq: 2 } as never)
      sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves({ _id: messageId } as never)
      stubSessionWrite()
      sinon.stub(ChatSession, 'findOne').resolves({ _id: conversation._id, toObject: () => ({ _id: conversation._id, title: 'T' }) } as never)
      stubMessagesQuery([{ _id: new mongoose.Types.ObjectId(), messageType: 'bot_response', content: 'EARLIER-ANSWER', seq: 1, orgId: 'o' }])

      await asRequestUser({ userId: 'u', orgId: String(conversation.orgId) }, () => handleRegenerationError(
        asRes(res), new Error('socket hang up'), asDoc(conversation), messageId, conversation._id.toString(), null, 'req-1', 'regeneration_error', AGUI_PROTOCOL, undefined, undefined, undefined,
      ))

      const payload = JSON.parse(at(written(res).split('data: '), 1)) as { message: string; conversation?: unknown }
      expect(payload.message).to.equal(CHAT_ERROR_MESSAGES.interrupted)
      expect(payload).to.not.have.property('conversation')
    })

    it('still tells the user when the conversation cannot be reloaded', async () => {
      const res = makeRes()
      const conversation = makeConversation()
      const messageId = new mongoose.Types.ObjectId()
      sinon.stub(ChatSessionMessage, 'findOne').resolves({ _id: messageId, seq: 2 } as never)
      sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves({ _id: messageId })
      stubSessionWrite()
      sinon.stub(ChatSession, 'findOne').resolves(null)

      await asRequestUser({ userId: 'u', orgId: String(conversation.orgId) }, () => handleRegenerationError(
        asRes(res), new Error('socket hang up'), asDoc(conversation), messageId, 'conv-1', null, 'req-1', 'regeneration_error', AGUI_PROTOCOL, undefined, undefined, undefined, reader,
      ))

      const payload = JSON.parse(at(written(res).split('data: '), 1)) as { message: string; conversation?: unknown }
      expect(payload.message).to.equal(CHAT_ERROR_MESSAGES.interrupted)
      expect(payload).to.not.have.property('conversation')
    })

    it('still tells the user when saving the error itself fails', async () => {
      const res = makeRes()
      const conversation = makeConversation()
      const messageId = new mongoose.Types.ObjectId()
      sinon.stub(ChatSessionMessage, 'findOne').resolves({ _id: messageId, seq: 2 } as any)
      sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves({ _id: messageId } as any)
      sinon.stub(ChatSession, 'updateOne').rejects(new Error('write conflict'))
      const reload = sinon.stub(ChatSession, 'findOne')

      await asRequestUser({ userId: 'u', orgId: String(conversation.orgId) }, () => handleRegenerationError(
        asRes(res), new Error('stack overflow in parser at line 7'), asDoc(conversation), messageId, 'conv-1', null, 'req-1', 'regeneration_error', AGUI_PROTOCOL, undefined, undefined, undefined, reader,
      ))

      expect(reload.called).to.equal(false)
      const out = written(res)
      const payload = JSON.parse(at(out.split('data: '), 1)) as { message: string; conversation?: unknown }
      expect(payload.message).to.equal(CHAT_ERROR_MESSAGES.failed)
      expect(payload).to.not.have.property('conversation')
      expect(out).to.not.include('parser')
      expect(out).to.not.include('write conflict')
    })
  })
})
