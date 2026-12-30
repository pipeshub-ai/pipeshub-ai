import 'reflect-metadata'
import { asRequestUser } from '../../../helpers/request-org-context'
/** Runs `fn` as a request of `orgId` does: the helpers act only for the org the call runs as. */
const inOrg = <T>(orgId: unknown, fn: () => T): T => asRequestUser({ orgId: String(orgId) }, fn)
import { expect } from 'chai'
import sinon from 'sinon'
import mongoose from 'mongoose'
import fs from 'fs'
import path from 'path'
import {
  QUOTED_SELECTION_FOOTER,
  QUOTED_SELECTION_HEADER,
} from '../../../../src/modules/enterprise_search/utils/quoted-selection'
import {
  extractModelInfo,
  buildUserQueryMessage,
  conversationTitleFromQuery,
  buildAIFailureResponseMessage,
  buildAIResponseMessage,
  formatPreviousConversations,
  getPaginationParams,
  buildSortOptions,
  buildPaginationMetadata,
  buildFiltersMetadata,
  sortMessages,
  buildMessageFilter,
  buildMessageSortOptions,
  buildConversationResponse,
  addComputedFields,
  attachSharedBy,
  attachSharedByIfRecipient,
  initializeSSEResponse,
  sendSSEErrorEvent,
  sendSSECompleteEvent,
  searchDegradedMeta,
  buildAgentConversationSortOptions,
  buildSessionError,
  classifiedFailureChange,
  handleRegenerationStreamData,
  appendMessages,
  updateMessageById,
  updateUserQueryContent,
  retireMessagesById,
  getMessages,
  olderMessagesWindow,
  appendMessageFeedback,
  attachMessages,
  ownerIdOf,
  findSessionIdsMatchingContent,
  isClassifiedFailureAnswer,
} from '../../../../src/modules/enterprise_search/utils/utils'
import { buildFilter } from './session-filter-compat'
import { CHAT_ERROR_MESSAGES } from '../../../../src/modules/enterprise_search/utils/chat-error-messages'
import * as utilsModule from '../../../../src/modules/enterprise_search/utils/utils';
import { attachPopulatedCitations } from '../../../../src/modules/enterprise_search/utils/utils';
import { useDocumentAsSession } from './doc-backed-repo';

// Persistence helpers take a session snapshot and write through the repository; these
// run them with the test's document-like conversation standing in for the stored row.
const onDoc = (fn: (conversation: any, ...rest: any[]) => Promise<any>, at = 0) =>
  async (...args: any[]): Promise<any> => {
    const restore = useDocumentAsSession(args[at])
    try {
      return await (fn as any)(...args)
    } finally {
      restore()
    }
  }
const markConversationFailed = onDoc(utilsModule.markConversationFailed)
const replaceMessageWithError = onDoc(utilsModule.replaceMessageWithError)
const handleRegenerationError = onDoc(utilsModule.handleRegenerationError as any, 2)
const savePartialConversation = onDoc(utilsModule.savePartialConversation)
import { InternalServerError, BadRequestError } from '../../../../src/libs/errors/http.errors'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { ChatSessionMessage } from '../../../../src/modules/enterprise_search/schema/chat.session.message.schema'
import { settlesAt } from '../../../helpers/settles-at'
import { configureVisibility, resetVisibility } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { labelContentHash } from '../../../../src/modules/enterprise_search/services/conversation/privacy/label'
import { Users } from '../../../../src/modules/user_management/schema/users.schema'
import { AGUI_PROTOCOL, LEGACY_PROTOCOL } from '../../../../src/modules/enterprise_search/utils/agui'
import { CONVERSATION_STATUS } from '../../../../src/modules/enterprise_search/constants/constants'
import { useConversationExtensions } from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { MongoTx } from '../../../../src/libs/repositories/mongo'
import { NO_RECORD_OPTIONS } from '../../../../src/libs/utils/card-options-access'
import { THREAD_OPENING } from '../../../../src/libs/utils/thread-text'

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------
// The document-level helpers became pure builders plus the repository's own write;
// these two apply a builder's output to a document-like object so the assertions
// on the resulting status, reason and error entries still read the same.
const addErrorToConversation = (
  conversation: any,
  message: string,
  errorType?: string,
  messageId?: unknown,
  stack?: string,
  metadata?: Map<string, any>,
) => {
  if (!conversation.conversationErrors) conversation.conversationErrors = []
  conversation.conversationErrors.push({
    ...buildSessionError(message, errorType, messageId as string | undefined, stack, metadata),
    timestamp: new Date(),
  })
}
const recordClassifiedFailureOnSession = (conversation: any, data: any) => {
  const { appendError, ...change } = classifiedFailureChange(data)
  Object.assign(conversation, change)
  if (appendError) addErrorToConversation(conversation, appendError.message, appendError.errorType, undefined, undefined, appendError.metadata)
}
const VALID_OID = new mongoose.Types.ObjectId().toString()
const VALID_OID2 = new mongoose.Types.ObjectId().toString()

function createMockRequest(overrides: Record<string, any> = {}): any {
  return {
    headers: {},
    body: {},
    params: {},
    query: {},
    user: { userId: VALID_OID, orgId: VALID_OID2, email: 'test@test.com' },
    ...overrides,
  }
}

function createMockResponse(): any {
  const res: any = {
    status: sinon.stub(),
    json: sinon.stub(),
    end: sinon.stub(),
    send: sinon.stub(),
    setHeader: sinon.stub(),
    getHeader: sinon.stub(),
    write: sinon.stub(),
    headersSent: false,
    writeHead: sinon.stub(),
    flushHeaders: sinon.stub(),
  }
  res.status.returns(res)
  res.json.returns(res)
  res.end.returns(res)
  return res
}

/** Stub the `ChatSession.findOneAndUpdate` `$inc` call inside `allocateSeq()`. */
function stubAllocateSeq(nextSeq: number): sinon.SinonStub {
  return sinon.stub(ChatSession, 'findOneAndUpdate').resolves({ nextSeq, rev: nextSeq } as any)
}

/** Stub the two calls `appendMessages()` makes: `allocateSeq()` then `ChatSessionMessage.insertMany()`. */
function stubAppendMessages(insertedDocs: any[] = [{ _id: new mongoose.Types.ObjectId() }]) {
  const allocateSeqStub = stubAllocateSeq(insertedDocs.length)
  const insertManyStub = sinon.stub(ChatSessionMessage, 'insertMany').resolves(insertedDocs as any)
  return { allocateSeqStub, insertManyStub }
}

/** Stub the calls `updateMessageById()` makes: `ChatSessionMessage.findById()`, the change stamp it takes from the session, then `.findOneAndReplace()`. */
function stubUpdateMessageById(existingDoc: any, updatedDoc: any = existingDoc) {
  const findByIdStub = sinon.stub(ChatSessionMessage, 'findOne').resolves(existingDoc)
  sinon.stub(ChatSession, 'findOneAndUpdate').resolves({ rev: 1 } as any)
  const findOneAndReplaceStub = sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves(updatedDoc)
  return { findByIdStub, findOneAndReplaceStub }
}

/** Stub the chainable `ChatSessionMessage.find(...).sort()...lean().exec()` query used by `getMessages()`. */
function stubGetMessagesChain(resolvedMessages: any[] = []) {
  const chain: any = {
    sort: sinon.stub().returnsThis(),
    skip: sinon.stub().returnsThis(),
    limit: sinon.stub().returnsThis(),
    populate: sinon.stub().returnsThis(),
    session: sinon.stub().returnsThis(),
    lean: sinon.stub().returnsThis(),
    exec: sinon.stub().resolves(resolvedMessages),
  }
  const findStub = sinon.stub(ChatSessionMessage, 'find').returns(chain)
  return { findStub, chain }
}

/** The terminal session write is a conditional `updateOne`, not a save of the in-memory copy. */
function stubSessionWrite(result: number | Error = 1): sinon.SinonStub {
  const current = ChatSession.updateOne as unknown as Partial<sinon.SinonStub>
  current.restore?.()
  const stub = sinon.stub(ChatSession, 'updateOne')
  return result instanceof Error ? stub.rejects(result) : stub.resolves({ matchedCount: result } as never)
}

describe('Enterprise Search Utils', () => {
  afterEach(() => {
    sinon.restore()
  })

  describe('message helpers are org-scoped', () => {
    const sessionId = new mongoose.Types.ObjectId().toString()
    const orgId = new mongoose.Types.ObjectId().toString()

    it('getMessages filters by sessionId and orgId', async () => {
      const { findStub } = stubGetMessagesChain([])
      await getMessages(sessionId, { orgId })
      expect((findStub.firstCall.args as unknown[])[0]).to.deep.equal({ sessionId, orgId, removedAt: { $exists: false } })
    })

    it('updateMessageById returns null for a message of another org', async () => {
      const findOne = sinon.stub(ChatSessionMessage, 'findOne').resolves(null)
      const replace = sinon.stub(ChatSessionMessage, 'findOneAndReplace')
      const id = new mongoose.Types.ObjectId().toString()
      expect(await updateMessageById(id, orgId, {} as any)).to.equal(null)
      expect(findOne.firstCall.args[0]).to.deep.include({ _id: id, orgId })
      expect(replace.called).to.be.false
    })

    it('updateMessageById never writes over a label version it did not read: a conflict once its attempts run out', async () => {
      const id = new mongoose.Types.ObjectId().toString()
      sinon.stub(ChatSessionMessage, 'findOne').resolves({ _id: id, sessionId, orgId, seq: 1, messageType: 'bot_response', labelVer: 'v1', changeRev: 7 } as any)
      sinon.stub(ChatSession, 'findOneAndUpdate').resolves({ rev: 1 } as any)
      // Another write moved the version each time: no attempt matches.
      const replace = sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves(null)
      let failed: unknown
      await inOrg(orgId, () => updateMessageById(id, orgId, { messageType: 'bot_response', content: 'x' } as any)).catch((e: unknown) => (failed = e))
      expect((failed as { statusCode?: number } | undefined)?.statusCode).to.equal(409)
      expect(replace.callCount).to.equal(3)
      // the version read, and no stamped change since (a share at the same version takes a stamp)
      for (const call of replace.getCalls()) expect(call.args[0]).to.deep.include({ labelVer: 'v1', changeRev: 7 })
    })

    it('retireMessagesById and appendMessageFeedback carry the orgId', async () => {
      const id = new mongoose.Types.ObjectId()
      sinon.stub(ChatSession, 'findOneAndUpdate').resolves({ rev: 1 } as any)
      // Removing a row reads its label first, to archive it.
      const read = sinon.stub(ChatSessionMessage, 'findOne').resolves({ _id: id, messageType: 'tool_call' } as any)
      const retire = sinon.stub(ChatSessionMessage, 'updateOne').resolves({ matchedCount: 1 } as any)
      const upd = sinon.stub(ChatSessionMessage, 'findOneAndUpdate').resolves(null as any)
      // The ids go into the filters as given: strings here, as the other helpers of this block take them.
      await inOrg(orgId, () => retireMessagesById([id], { sessionId, orgId } as never))
      await inOrg(orgId, () => appendMessageFeedback(id, orgId, {}))
      expect(read.firstCall.args[0]).to.deep.include({ _id: String(id), orgId, sessionId })
      expect(retire.firstCall.args[0]).to.deep.include({ _id: String(id), orgId, sessionId })
      expect(upd.firstCall.args[0]).to.deep.include({ _id: String(id), orgId })
    })
  })

  // -----------------------------------------------------------------------
  // extractModelInfo
  // -----------------------------------------------------------------------
  describe('extractModelInfo', () => {
    it('should extract all model fields from body', () => {
      const body = {
        modelKey: 'mk-1',
        modelName: 'gpt-4',
        modelProvider: 'openai',
        chatMode: 'deep',
        modelFriendlyName: 'GPT-4 Turbo',
      }
      const result = extractModelInfo(body)

      expect(result.modelKey).to.equal('mk-1')
      expect(result.modelName).to.equal('gpt-4')
      expect(result.modelProvider).to.equal('openai')
      expect(result.chatMode).to.equal('deep')
      expect(result.modelFriendlyName).to.equal('GPT-4 Turbo')
    })

    it('should use default chatMode when not provided', () => {
      const result = extractModelInfo({})
      expect(result.chatMode).to.equal('quick')
    })

    it('should use custom default chatMode', () => {
      const result = extractModelInfo({}, 'deep')
      expect(result.chatMode).to.equal('deep')
    })

    it('should return undefined for missing optional fields', () => {
      const result = extractModelInfo({})
      expect(result.modelKey).to.be.undefined
      expect(result.modelName).to.be.undefined
      expect(result.modelProvider).to.be.undefined
    })

    it('should use modelName as modelFriendlyName fallback when modelFriendlyName is empty', () => {
      const body = {
        modelName: 'gpt-4',
        modelFriendlyName: '',
      }
      const result = extractModelInfo(body)
      expect(result.modelFriendlyName).to.equal('gpt-4')
    })

    it('should use modelFriendlyName when it is non-empty', () => {
      const body = {
        modelName: 'gpt-4',
        modelFriendlyName: 'My Custom Name',
      }
      const result = extractModelInfo(body)
      expect(result.modelFriendlyName).to.equal('My Custom Name')
    })

    it('should trim whitespace from modelFriendlyName', () => {
      const body = {
        modelFriendlyName: '  GPT-4 Turbo  ',
      }
      const result = extractModelInfo(body)
      expect(result.modelFriendlyName).to.equal('GPT-4 Turbo')
    })

    it('should fallback to modelName when modelFriendlyName is only whitespace', () => {
      const body = {
        modelName: 'gpt-4',
        modelFriendlyName: '   ',
      }
      const result = extractModelInfo(body)
      expect(result.modelFriendlyName).to.equal('gpt-4')
    })

    it('should return undefined modelFriendlyName when both are absent', () => {
      const result = extractModelInfo({})
      expect(result.modelFriendlyName).to.be.undefined
    })

    it('should return reasoningEffort from body when present', () => {
      const result = extractModelInfo({ reasoningEffort: 'high' })
      expect(result.reasoningEffort).to.equal('high')
    })

    it('should return undefined reasoningEffort when absent from body', () => {
      const result = extractModelInfo({})
      expect(result.reasoningEffort).to.be.undefined
    })
  })

  // -----------------------------------------------------------------------
  // buildUserQueryMessage
  // -----------------------------------------------------------------------
  describe('conversationTitleFromQuery', () => {
    it('uses the follow-up when the query wraps a quoted excerpt', () => {
      const query = 'Quoted excerpt:\n"""\nthe SLA is 99.9%\n"""\n\nWhat does this cover?'
      expect(conversationTitleFromQuery(query)).to.equal('What does this cover?')
    })

    it('leaves a chat untitled when nothing follows the quote', () => {
      for (const query of [
        'Quoted excerpt:\n"""\nonly this\n"""\n\n',
        'Quoted excerpt:\n"""\nonly this\n"""\n\n  \n',
        `${QUOTED_SELECTION_HEADER}${QUOTED_SELECTION_FOOTER}`,
        // As stored: trimmed.
        'Quoted excerpt:\n"""\nonly this\n"""',
        'Quoted excerpt:\n"""\na\n"""\n\nonly this\n"""',
      ]) {
        expect(conversationTitleFromQuery(query), query).to.equal('Untitled')
      }
    })

    it('leaves a chat untitled when the quote never closes', () => {
      expect(conversationTitleFromQuery(`${QUOTED_SELECTION_HEADER}no closing footer`)).to.equal('Untitled')
    })

    it('titles by what follows the last closing mark when the excerpt holds the mark itself', () => {
      const excerpt = 'def plan():\n"""\nCANARY\n"""\n\nreturn "CANARY"'
      expect(conversationTitleFromQuery(`${QUOTED_SELECTION_HEADER}${excerpt}${QUOTED_SELECTION_FOOTER}Is this right?`)).to.equal('Is this right?')
      expect(conversationTitleFromQuery(`${QUOTED_SELECTION_HEADER}${excerpt}${QUOTED_SELECTION_FOOTER}`)).to.equal('Untitled')
    })

    it('returns an empty title when the query is not a string', () => {
      expect(conversationTitleFromQuery(null as unknown as string)).to.equal('')
      expect(conversationTitleFromQuery(undefined as unknown as string)).to.equal('')
    })

    it('truncates a long follow-up to 100 characters', () => {
      const question = 'q'.repeat(120)
      const query = `${QUOTED_SELECTION_HEADER}excerpt${QUOTED_SELECTION_FOOTER}${question}`
      expect(conversationTitleFromQuery(query)).to.equal(question.slice(0, 100))
    })

    it('leaves a normal query unchanged aside from trimming', () => {
      expect(conversationTitleFromQuery('  Plain question  ')).to.equal('Plain question')
    })

    it('is not the raw content prefix, so an edit title must use the helper', () => {
      const query = 'Quoted excerpt:\n"""\nthe SLA is 99.9%\n"""\n\nWhat does this cover?'
      expect(conversationTitleFromQuery(query)).to.equal('What does this cover?')
      expect(conversationTitleFromQuery(query)).to.not.equal(query.slice(0, 100))
    })

    it('uses the same quote markers as the frontend helper', () => {
      const frontend = fs.readFileSync(
        path.resolve(process.cwd(), '../../../frontend/app/(main)/chat/utils/quoted-selection.ts'),
        'utf8',
      )
      expect(QUOTED_SELECTION_HEADER).to.equal('Quoted excerpt:\n"""\n')
      expect(QUOTED_SELECTION_FOOTER).to.equal('\n"""\n\n')
      expect(frontend).to.include("QUOTED_SELECTION_HEADER = 'Quoted excerpt:\\n\"\"\"\\n'")
      expect(frontend).to.include("QUOTED_SELECTION_FOOTER = '\\n\"\"\"\\n\\n'")
      expect(frontend).to.include("UNTITLED_CHAT = 'Untitled'")
    })
  })

  describe('buildUserQueryMessage', () => {
    it('should build a user query message with correct structure', () => {
      const result = buildUserQueryMessage('What is AI?')

      expect(result.messageType).to.equal('user_query')
      expect(result.content).to.equal('What is AI?')
      expect(result.contentFormat).to.equal('MARKDOWN')
      expect(result.createdAt).to.be.instanceOf(Date)
      expect(result.updatedAt).to.be.instanceOf(Date)
    })

    it('should handle empty query string', () => {
      const result = buildUserQueryMessage('')
      expect(result.content).to.equal('')
      expect(result.messageType).to.equal('user_query')
    })

    it('should handle special characters in query', () => {
      const result = buildUserQueryMessage('What about <script>alert("xss")</script>?')
      expect(result.content).to.include('<script>')
    })

    it('should include modelInfo.chatMode when chatMode is provided', () => {
      const result = buildUserQueryMessage('What is AI?', undefined, 'deep')
      expect(result.modelInfo).to.deep.equal({ chatMode: 'deep' })
    })

    it('should keep the reasoning effort the question was sent with', () => {
      const result = buildUserQueryMessage('What is AI?', undefined, 'deep', undefined, undefined, undefined, 'high')
      expect(result.modelInfo).to.deep.equal({ chatMode: 'deep', reasoningEffort: 'high' })
    })

    it('should not include modelInfo when chatMode is absent', () => {
      const result = buildUserQueryMessage('What is AI?')
      expect(result.modelInfo).to.be.undefined
    })
  })

  // -----------------------------------------------------------------------
  // buildAIFailureResponseMessage
  // -----------------------------------------------------------------------
  describe('buildAIFailureResponseMessage', () => {
    it('should build an error message', () => {
      const result = buildAIFailureResponseMessage()

      expect(result.messageType).to.equal('error')
      expect(result.content).to.include('Error Generating Response')
      expect(result.contentFormat).to.equal('MARKDOWN')
      expect(result.createdAt).to.be.instanceOf(Date)
    })

    it('should have updatedAt field', () => {
      const result = buildAIFailureResponseMessage()
      expect(result.updatedAt).to.be.instanceOf(Date)
    })

    it('should persist the provided error text', () => {
      const result = buildAIFailureResponseMessage('LLM rate limited')
      expect(result.messageType).to.equal('error')
      expect(result.content).to.equal('LLM rate limited')
    })
  })

  // -----------------------------------------------------------------------
  // buildAIResponseMessage
  // -----------------------------------------------------------------------
  describe('buildAIResponseMessage', () => {
    it('should build an AI response message with basic data', () => {
      const aiResponse = {
        statusCode: 200,
        data: {
          answer: 'AI says hello',
          confidence: 0.9,
        },
      }
      const result = buildAIResponseMessage(aiResponse as any)

      expect(result.messageType).to.equal('bot_response')
      expect(result.content).to.equal('AI says hello')
      expect(result.contentFormat).to.equal('MARKDOWN')
      expect(result.confidence).to.equal(0.9)
    })

    it('keeps the notice of an answer a record redaction removed, and nothing else under that name', () => {
      const removed = buildAIResponseMessage({ statusCode: 200, data: { answer: '', sourceRemoved: true } } as any)
      expect((removed as any).sourceRemoved).to.equal(true)
      const bogus = buildAIResponseMessage({ statusCode: 200, data: { answer: 'a', sourceRemoved: { scope: 'whole' } } } as any)
      expect(bogus).to.not.have.property('sourceRemoved')
    })

    it('keeps the tools the answer ran without, cleaned and bounded', () => {
      const gmail = { kind: 'toolset', instanceId: ' i-gmail ', displayName: ' Gmail ', name: 'gmail', problem: 'not_authenticated', authMode: null, sharedCredential: false, userCanConnect: true, token: 's3cret' }
      const many = Array.from({ length: 60 }, (_, i) => ({ kind: 'mcp', instanceId: `m${i}`, displayName: `S${i}`, problem: 'not_found' }))
      const message = buildAIResponseMessage({
        statusCode: 200,
        data: {
          answer: 'No Gmail here',
          unavailableTools: [gmail, { ...gmail }, { kind: 'agent', instanceId: 'x', problem: 'not_found' }, { kind: 'mcp', problem: 'not_found' }, 'junk', ...many],
        },
      } as any)
      expect(message.unavailableTools).to.have.length(50)
      expect(message.unavailableTools![0]).to.deep.equal({
        kind: 'toolset', instanceId: 'i-gmail', displayName: 'Gmail', name: 'gmail', problem: 'not_authenticated', sharedCredential: false, userCanConnect: true,
      })
      expect(message.unavailableTools![1]).to.deep.equal({ kind: 'mcp', instanceId: 'm0', displayName: 'S0', problem: 'not_found', sharedCredential: false, userCanConnect: false })
      expect(JSON.stringify(message)).not.to.include('s3cret')
    })

    it('keeps the mark of a tool the answer called (its stub), and only a true one', () => {
      const gmail = { kind: 'toolset', instanceId: 'i-gmail', displayName: 'Gmail', problem: 'not_authenticated', sharedCredential: false, userCanConnect: true }
      const message = buildAIResponseMessage({
        statusCode: 200,
        data: { answer: 'Your mail is not connected.', unavailableTools: [{ ...gmail, needed: true }, { ...gmail, instanceId: 'i-2', needed: 'yes' }] },
      } as any)
      expect(message.unavailableTools).to.deep.equal([{ ...gmail, needed: true }, { ...gmail, instanceId: 'i-2' }])
    })

    it("keeps an action's scope (org, personal or unknown), and only a known one", () => {
      const jira = { kind: 'toolset', instanceId: 'i-jira', displayName: 'Jira', problem: 'not_configured', sharedCredential: false, userCanConnect: false }
      const message = buildAIResponseMessage({
        statusCode: 200,
        data: { answer: 'x', unavailableTools: [{ ...jira, scope: 'personal' }, { ...jira, instanceId: 'i-2', scope: 'everyone' }, { ...jira, instanceId: 'i-3', scope: 'unknown' }] },
      } as any)
      expect(message.unavailableTools).to.deep.equal([{ ...jira, scope: 'personal' }, { ...jira, instanceId: 'i-2' }, { ...jira, instanceId: 'i-3', scope: 'unknown' }])
    })

    it('stores no unavailableTools when the run had none', () => {
      const message = buildAIResponseMessage({ statusCode: 200, data: { answer: 'Hi', unavailableTools: [] } } as any)
      expect(message).to.not.have.property('unavailableTools')
    })

    it('keeps answerMatchType only for the Capability Card', () => {
      const card = buildAIResponseMessage({
        statusCode: 200,
        data: { answer: 'Help', confidence: 'High', answerMatchType: 'Capability Card' },
      } as any)
      expect(card.answerMatchType).to.equal('Capability Card')
      const plain = buildAIResponseMessage({
        statusCode: 200,
        data: { answer: 'Hi', confidence: 'High', answerMatchType: 'Exact Match' },
      } as any)
      expect(plain).to.not.have.property('answerMatchType')
    })

    it('should persist classified failure answers as error messages', () => {
      const aiResponse = {
        statusCode: 200,
        data: {
          answer: 'There was an authentication issue with the AI service. Please contact your administrator.',
          confidence: 'Low',
          answerMatchType: 'Error',
          errorCode: 'auth_error',
        },
      }
      const result = buildAIResponseMessage(aiResponse as any)
      expect(result.messageType).to.equal('error')
      expect(result.content).to.include('authentication issue')
    })

    it('should persist errorCode-only answers as error messages', () => {
      const result = buildAIResponseMessage({
        statusCode: 200,
        data: { answer: 'Rate limited', errorCode: 'rate_limit' },
      } as any)
      expect(result.messageType).to.equal('error')
    })
    it("keeps a failure answer's provider reason, trimmed and capped, so a reload shows it", () => {
      const error = buildAIResponseMessage({
        statusCode: 200,
        data: {
          answer: "The AI model's provider rejected its API key.",
          answerMatchType: 'Error',
          errorCode: 'auth_error',
          errorDetail: '  Incorrect API key provided  ',
        },
      } as any)
      expect(error).to.include({ messageType: 'error', errorDetail: 'Incorrect API key provided' })

      const long = buildAIResponseMessage({
        statusCode: 200,
        data: { answer: 'x', answerMatchType: 'Error', errorCode: 'unknown', errorDetail: 'y'.repeat(2000) },
      } as any)
      expect(long.errorDetail).to.have.length(500)

      for (const errorDetail of ['', '   ', 42, null]) {
        const none = buildAIResponseMessage({
          statusCode: 200,
          data: { answer: 'x', answerMatchType: 'Error', errorCode: 'unknown', errorDetail },
        } as any)
        expect(none).to.not.have.property('errorDetail')
      }

      // Only a failure answer keeps one.
      const plain = buildAIResponseMessage({
        statusCode: 200,
        data: { answer: 'Twenty-five days.', answerMatchType: 'Derived From Blocks', errorDetail: 'stray' },
      } as any)
      expect(plain).to.not.have.property('errorDetail')
    })


    it('should handle empty citations', () => {
      const aiResponse = {
        statusCode: 200,
        data: { answer: 'hello', confidence: 0.5 },
      }
      const result = buildAIResponseMessage(aiResponse as any, [])

      expect(result.messageType).to.equal('bot_response')
      expect(result.citations).to.be.an('array').that.is.empty
    })

    it('should throw InternalServerError when answer is missing', () => {
      const aiResponse = {
        statusCode: 200,
        data: { confidence: 0.5 },
      }
      expect(() => buildAIResponseMessage(aiResponse as any)).to.throw('AI response must include an answer')
    })

    it('should allow an empty answer when status is waiting_input', () => {
      const result = buildAIResponseMessage({
        statusCode: 200,
        data: { answer: '', status: 'waiting_input' },
      } as any)

      expect(result.messageType).to.equal('bot_response')
      expect(result.content).to.equal('')
    })

    it('should throw InternalServerError when data is null', () => {
      const aiResponse = {
        statusCode: 200,
        data: null,
      }
      expect(() => buildAIResponseMessage(aiResponse as any)).to.throw()
    })

    it('should include followUpQuestions when present', () => {
      const aiResponse = {
        statusCode: 200,
        data: {
          answer: 'hello',
          confidence: 0.9,
          followUpQuestions: [
            { question: 'Tell me more?', confidence: 0.8, reasoning: 'related' },
          ],
        },
      }
      const result = buildAIResponseMessage(aiResponse as any)

      expect(result.followUpQuestions).to.have.length(1)
      expect(result.followUpQuestions![0]!.question).to.equal('Tell me more?')
    })

    it('should default followUpQuestions to empty array', () => {
      const aiResponse = {
        statusCode: 200,
        data: { answer: 'hello' },
      }
      const result = buildAIResponseMessage(aiResponse as any)
      expect(result.followUpQuestions).to.be.an('array').that.is.empty
    })

    it('should include metadata when present', () => {
      const aiResponse = {
        statusCode: 200,
        data: {
          answer: 'hello',
          metadata: {
            processingTimeMs: 100,
            modelVersion: 'v1',
            aiTransactionId: 'txn-123',
          },
          reason: 'completed',
        },
      }
      const result = buildAIResponseMessage(aiResponse as any)

      expect(result.metadata?.processingTimeMs).to.equal(100)
      expect(result.metadata?.modelVersion).to.equal('v1')
      expect(result.metadata?.aiTransactionId).to.equal('txn-123')
      expect(result.metadata?.reason).to.equal('completed')
    })

    it('should include modelInfo when provided', () => {
      const aiResponse = {
        statusCode: 200,
        data: { answer: 'hello' },
      }
      const modelInfo = { modelKey: 'k1', modelName: 'gpt-4', chatMode: 'deep' } as any
      const result = buildAIResponseMessage(aiResponse as any, [], modelInfo)
      expect(result.modelInfo).to.deep.equal(modelInfo)
    })

    it('should include referenceData when present and valid', () => {
      const aiResponse = {
        statusCode: 200,
        data: {
          answer: 'hello',
          referenceData: [
            { name: 'Doc1', key: 'key1' },
            { name: 'Doc2', id: 'id2' },
            { key: 'no-name' }, // invalid - missing name
          ],
        },
      }
      const result = buildAIResponseMessage(aiResponse as any)
      expect(result.referenceData).to.have.length(2)
    })

    it('should not include referenceData when not present', () => {
      const aiResponse = {
        statusCode: 200,
        data: { answer: 'hello' },
      }
      const result = buildAIResponseMessage(aiResponse as any)
      expect(result.referenceData).to.be.undefined
    })

    it('should map citations correctly', () => {
      const aiResponse = {
        statusCode: 200,
        data: { answer: 'hello' },
      }
      const citationId = new mongoose.Types.ObjectId()
      const citations = [{ _id: citationId, content: 'cite1' }] as any[]
      const result = buildAIResponseMessage(aiResponse as any, citations)
      expect(result.citations).to.have.length(1)
      expect(result.citations![0]!.citationId).to.equal(citationId)
    })
  })

  describe('recordClassifiedFailureOnSession', () => {
    it('should mark the session failed and record auth_error', () => {
      const conversation: any = { conversationErrors: [] }
      recordClassifiedFailureOnSession(conversation, {
        answer: 'There was an authentication issue with the AI service. Please contact your administrator.',
        answerMatchType: 'Error',
        errorCode: 'auth_error',
      } as any)
      expect(isClassifiedFailureAnswer({ answerMatchType: 'Error', errorCode: 'auth_error' })).to.equal(true)
      expect(conversation.status).to.equal(CONVERSATION_STATUS.FAILED)
      expect(conversation.failReason).to.include('authentication issue')
      expect(conversation.conversationErrors).to.have.length(1)
      expect(conversation.conversationErrors[0].errorType).to.equal('auth_error')
      expect(conversation.conversationErrors[0].metadata.get('type')).to.equal('RUN_FINISHED')
      expect(conversation.conversationErrors[0].metadata.get('code')).to.equal('auth_error')
    })

    it('should persist every classified errorCode as a failed error message', () => {
      const codes = [
        'content_filter',
        'request_too_large',
        'rate_limit',
        'auth_error',
        'invalid_request',
        'server_error',
        'timeout',
        'unknown',
      ]
      for (const errorCode of codes) {
        const conversation: any = { conversationErrors: [] }
        const message = buildAIResponseMessage({
          statusCode: 200,
          data: { answer: `failed: ${errorCode}`, answerMatchType: 'Error', errorCode },
        } as any)
        recordClassifiedFailureOnSession(conversation, {
          answer: `failed: ${errorCode}`,
          answerMatchType: 'Error',
          errorCode,
        } as any)
        expect(message.messageType, errorCode).to.equal('error')
        expect(conversation.status, errorCode).to.equal(CONVERSATION_STATUS.FAILED)
        expect(conversation.conversationErrors[0].errorType, errorCode).to.equal(errorCode)
      }
    })

    it('should mark a normal answer complete', () => {
      const conversation: any = { conversationErrors: [] }
      recordClassifiedFailureOnSession(conversation, {
        answer: 'ok',
        answerMatchType: 'Exact Match',
      } as any)
      expect(conversation.status).to.equal(CONVERSATION_STATUS.COMPLETE)
      expect(conversation.conversationErrors).to.be.empty
    })

    it('should mark a stopped completion as Stopped', () => {
      const conversation: any = { conversationErrors: [] }
      recordClassifiedFailureOnSession(conversation, {
        answer: 'partial',
        status: 'stopped',
      } as any)
      expect(conversation.status).to.equal(CONVERSATION_STATUS.STOPPED)
      expect(conversation.conversationErrors).to.be.empty
    })
  })

  // -----------------------------------------------------------------------
  // formatPreviousConversations
  // -----------------------------------------------------------------------
  describe('formatPreviousConversations', () => {
    it('should format messages for AI context', () => {
      const messages: any[] = [
        { messageType: 'user_query', content: 'Hello' },
        { messageType: 'bot_response', content: 'Hi there' },
      ]
      const result = formatPreviousConversations(messages, NO_RECORD_OPTIONS)

      expect(result).to.be.an('array')
      expect(result.length).to.equal(2)
      expect(result[0]).to.have.property('content', 'Hello')
      expect(result[0]).to.have.property('role', 'user_query')
    })

    it('should handle empty messages array', () => {
      const result = formatPreviousConversations([], NO_RECORD_OPTIONS)
      expect(result).to.be.an('array').that.is.empty
    })

    it('should filter out error messages', () => {
      const messages: any[] = [
        { messageType: 'user_query', content: 'Hello' },
        { messageType: 'error', content: 'Something went wrong' },
        { messageType: 'bot_response', content: 'Hi' },
      ]
      const result = formatPreviousConversations(messages, NO_RECORD_OPTIONS)
      expect(result).to.have.length(2)
      expect(result.every((m: any) => m.role !== 'error')).to.be.true
    })

    it('should include referenceData when present', () => {
      const messages: any[] = [
        {
          messageType: 'bot_response',
          content: 'Check this',
          referenceData: [{ name: 'Doc1', key: 'k1' }],
        },
      ]
      const result = formatPreviousConversations(messages, NO_RECORD_OPTIONS)
      expect(result[0]).to.have.property('referenceData')
      expect(result[0]!.referenceData).to.have.length(1)
    })

    it('should not include referenceData when empty', () => {
      const messages: any[] = [
        {
          messageType: 'bot_response',
          content: 'Check this',
          referenceData: [],
        },
      ]
      const result = formatPreviousConversations(messages, NO_RECORD_OPTIONS)
      expect(result[0]).to.not.have.property('referenceData')
    })
  })

  // -----------------------------------------------------------------------
  // getPaginationParams
  // -----------------------------------------------------------------------
  describe('getPaginationParams', () => {
    it('should return default pagination when no query params', () => {
      const req = createMockRequest({ query: {} })
      const result = getPaginationParams(req)

      expect(result).to.have.property('page')
      expect(result).to.have.property('limit')
      expect(result.page).to.equal(1)
      expect(result.limit).to.equal(20)
    })

    it('should parse page and limit from query params', () => {
      const req = createMockRequest({ query: { page: '2', limit: '20' } })
      const result = getPaginationParams(req)

      expect(result.page).to.equal(2)
      expect(result.limit).to.equal(20)
    })

    it('should return defaults for invalid page/limit', () => {
      const req = createMockRequest({ query: { page: 'abc', limit: 'xyz' } })
      const result = getPaginationParams(req)

      expect(result.page).to.be.a('number')
      expect(result.limit).to.be.a('number')
    })

    it('should have skip property', () => {
      const req = createMockRequest({ query: { page: '3', limit: '10' } })
      const result = getPaginationParams(req)
      expect(result).to.have.property('skip')
      expect(result.skip).to.equal(20) // (3-1)*10
    })
  })

  // -----------------------------------------------------------------------
  // buildSortOptions
  // -----------------------------------------------------------------------
  describe('buildSortOptions', () => {
    it('should return default sort when no query params', () => {
      const req = createMockRequest({ query: {} })
      const result = buildSortOptions(req)

      expect(result).to.have.property('lastActivityAt')
      expect(result.lastActivityAt).to.equal(-1)
      expect(result._id).to.equal(-1)
    })

    it('should handle sortBy and sortOrder params', () => {
      const req = createMockRequest({
        query: { sortBy: 'createdAt', sortOrder: 'asc' },
      })
      const result = buildSortOptions(req)

      expect(result).to.have.property('createdAt')
      expect(result.createdAt).to.equal(1)
    })

    it('should default to lastActivityAt for invalid sortBy', () => {
      const req = createMockRequest({ query: { sortBy: 'invalidField' } })
      const result = buildSortOptions(req)
      expect(result).to.have.property('lastActivityAt')
    })

    it('should handle sortBy title', () => {
      const req = createMockRequest({ query: { sortBy: 'title' } })
      const result = buildSortOptions(req)
      expect(result).to.have.property('title')
    })

    it('should default to desc sort order', () => {
      const req = createMockRequest({ query: { sortBy: 'createdAt' } })
      const result = buildSortOptions(req)
      expect(result.createdAt).to.equal(-1)
    })

    it('does not sort on isPinned unless asked to', () => {
      const req = createMockRequest({ query: {} })
      expect(buildSortOptions(req)).to.not.have.property('isPinned')
      expect(buildSortOptions(req, { pinnedFirst: false })).to.not.have.property('isPinned')
    })

    it('puts isPinned ahead of the requested field when pinnedFirst is set, newest first', () => {
      const req = createMockRequest({ query: {} })
      const result = buildSortOptions(req, { pinnedFirst: true })

      // Mongo sorts by keys in insertion order, so isPinned must come first.
      expect(Object.keys(result)).to.deep.equal(['isPinned', 'lastActivityAt', '_id'])
      expect(result).to.include({ isPinned: -1, lastActivityAt: -1, _id: -1 })
    })

    it('keeps the caller’s sort field and direction behind isPinned', () => {
      const req = createMockRequest({ query: { sortBy: 'title', sortOrder: 'asc' } })
      const result = buildSortOptions(req, { pinnedFirst: true })

      expect(Object.keys(result)).to.deep.equal(['isPinned', 'title', '_id'])
      expect(result).to.include({ isPinned: -1, title: 1, _id: -1 })
    })
  })

  // -----------------------------------------------------------------------
  // buildFilter
  // -----------------------------------------------------------------------
  describe('buildFilter', () => {
    it('should build filter with userId and orgId', () => {
      const req = createMockRequest()
      const result = buildFilter(req, VALID_OID2, VALID_OID)

      expect(result).to.have.property('orgId')
      expect(result).to.have.property('isDeleted', false)
      expect(result).to.have.property('isArchived', false)
      expect(result).to.have.property('$or')
    })

    it('should include search filter when search query present', () => {
      const req = createMockRequest({ query: { search: 'test query' } })
      const result = buildFilter(req, VALID_OID2, VALID_OID)

      expect(result).to.have.property('$and')
    })

    it('should include conversationId filter when id is provided', () => {
      const req = createMockRequest()
      const convId = new mongoose.Types.ObjectId().toString()
      const result = buildFilter(req, VALID_OID2, VALID_OID, convId)
      expect(result).to.have.property('_id')
    })

    it('should handle date range filters', () => {
      const req = createMockRequest({
        query: {
          startDate: '2024-01-01',
          endDate: '2024-12-31',
        },
      })
      const result = buildFilter(req, VALID_OID2, VALID_OID)
      expect(result).to.have.property('createdAt')
      expect(result.createdAt).to.have.property('$gte')
      expect(result.createdAt).to.have.property('$lte')
    })

    it('should throw BadRequestError for invalid start date', () => {
      const req = createMockRequest({
        query: { startDate: 'not-a-date' },
      })
      expect(() => buildFilter(req, VALID_OID2, VALID_OID)).to.throw('Invalid start date format')
    })

    it('should throw BadRequestError for invalid end date', () => {
      const req = createMockRequest({
        query: { endDate: 'not-a-date' },
      })
      expect(() => buildFilter(req, VALID_OID2, VALID_OID)).to.throw('Invalid end date format')
    })

    it('should handle shared filter', () => {
      const req = createMockRequest({ query: { shared: 'true' } })
      const result = buildFilter(req, VALID_OID2, VALID_OID)
      expect(result).to.have.property('isShared', true)
    })

    it('should throw BadRequestError for search parameter that is an array', () => {
      const req = createMockRequest({ query: { search: ['a', 'b'] } })
      expect(() => buildFilter(req, VALID_OID2, VALID_OID)).to.throw('Search parameter must be a string, not an array')
    })

    it('should escape special regex characters in search', () => {
      const req = createMockRequest({ query: { search: 'test.query' } })
      const result = buildFilter(req, VALID_OID2, VALID_OID)
      // Should have $and with escaped regex
      expect(result).to.have.property('$and')
    })

    it('should throw BadRequestError for search longer than 1000 characters', () => {
      const longSearch = 'a'.repeat(1001)
      const req = createMockRequest({ query: { search: longSearch } })
      expect(() => buildFilter(req, VALID_OID2, VALID_OID)).to.throw('Search parameter too long')
    })

    it('should use owner-only branch when owned=true and shared=false', () => {
      const req = createMockRequest()
      const result = buildFilter(req, VALID_OID2, VALID_OID, undefined, true, false)
      expect(result.$or).to.have.lengthOf(1)
      expect(result.$or[0]).to.have.property('userId')
    })

    it('should use explicit-share branch when owned=false and shared=true', () => {
      const req = createMockRequest()
      const result = buildFilter(req, VALID_OID2, VALID_OID, undefined, false, true)
      expect(result.$or).to.have.lengthOf(1)
      expect(result.$or[0]).to.have.property('$and')
      expect(result.$or[0].$and[0]).to.deep.include({ isShared: true })
      expect(result.$or[0].$and[1]).to.have.property('sharedWith.userId')
    })

    it('should OR in a contentMatchIds branch alongside the title regex when provided', () => {
      const req = createMockRequest({ query: { search: 'test' } })
      const contentMatchIds = [new mongoose.Types.ObjectId()]
      const result = buildFilter(req, VALID_OID2, VALID_OID, undefined, true, true, contentMatchIds)
      expect(result.$and[0].$or).to.have.lengthOf(2)
      expect(result.$and[0].$or[1]).to.deep.equal({ _id: { $in: contentMatchIds } })
    })

    it('should only match on title when contentMatchIds is empty or absent', () => {
      const req = createMockRequest({ query: { search: 'test' } })
      const result = buildFilter(req, VALID_OID2, VALID_OID, undefined, true, true, [])
      expect(result.$and[0].$or).to.have.lengthOf(1)
    })
  })

  // -----------------------------------------------------------------------
  // addComputedFields
  // -----------------------------------------------------------------------
  describe('crash part: malformed sharedWith rows', () => {
    const recipient = new mongoose.Types.ObjectId().toString()
    const malformedShare: any = [{ accessLevel: 'read' }, { userId: recipient, accessLevel: 'write' }]

    it('addComputedFields ignores rows without userId and computes the valid row', () => {
      const conversation: any = {
        _id: 'conv-1',
        initiator: new mongoose.Types.ObjectId(VALID_OID),
        sharedWith: malformedShare,
      }
      const result = addComputedFields(conversation, recipient)
      expect(result.accessLevel).to.equal('write')
      expect(result.isOwner).to.be.false
    })

    it('buildConversationResponse ignores rows without userId and computes the valid row', () => {
      const conversation: any = {
        _id: 'conv-1',
        initiator: new mongoose.Types.ObjectId(VALID_OID),
        sharedWith: [null, ...malformedShare],
        messages: [],
      }
      const pagination = { page: 1, limit: 20, skip: 0, totalMessages: 0, hasNextPage: false, hasPrevPage: false }
      const result = buildConversationResponse(conversation, recipient, pagination, [])
      expect(result.access.accessLevel).to.equal('write')
    })
  })


  describe('addComputedFields', () => {
    it('should add computed fields to a conversation', () => {
      const conversation: any = {
        _id: 'conv-1',
        userId: VALID_OID,
        orgId: VALID_OID2,
        initiator: new mongoose.Types.ObjectId(VALID_OID),
        messages: [],
        sharedWith: [],
      }
      const result = addComputedFields(conversation, VALID_OID)

      expect(result).to.have.property('isOwner', true)
      expect(result).to.have.property('accessLevel', 'read')
    })

    it('should set isOwner to false when user is not the initiator', () => {
      const otherUser = new mongoose.Types.ObjectId().toString()
      const conversation: any = {
        _id: 'conv-1',
        initiator: new mongoose.Types.ObjectId(VALID_OID),
        sharedWith: [],
      }
      const result = addComputedFields(conversation, otherUser)
      expect(result.isOwner).to.be.false
    })

    it('should find the correct access level from sharedWith', () => {
      const conversation: any = {
        _id: 'conv-1',
        initiator: new mongoose.Types.ObjectId(VALID_OID2),
        sharedWith: [
          { userId: new mongoose.Types.ObjectId(VALID_OID), accessLevel: 'write' },
        ],
      }
      const result = addComputedFields(conversation, VALID_OID)
      expect(result.accessLevel).to.equal('write')
    })
  })

  describe('attachSharedBy', () => {
    it('returns the same array when there are no conversations', async () => {
      const result = await attachSharedBy([], VALID_OID2)
      expect(result).to.deep.equal([])
    })

    it('resolves initiator names in one lookup', async () => {
      const initiatorId = new mongoose.Types.ObjectId(VALID_OID)
      const findChain: any = {
        select: sinon.stub().returnsThis(),
        lean: sinon.stub().returnsThis(),
        exec: sinon.stub().resolves([
          {
            _id: initiatorId,
            fullName: 'Ada Lovelace',
            email: 'ada@example.com',
          },
        ]),
      }
      sinon.stub(Users, 'find').returns(findChain as any)

      const result = await attachSharedBy(
        [{ initiator: initiatorId, title: 'Shared thread' }],
        VALID_OID2,
      )

      expect(result[0]!.sharedBy).to.deep.equal({
        userId: VALID_OID,
        name: 'Ada Lovelace',
      })
    })

    it('skips enrichment for conversations the caller owns', async () => {
      const findStub = sinon.stub(Users, 'find')
      const result = await attachSharedBy(
        [{ initiator: new mongoose.Types.ObjectId(VALID_OID), isOwner: true }],
        VALID_OID2,
      )
      expect(findStub.called).to.be.false
      expect(result[0]).to.not.have.property('sharedBy')
    })
  })

  describe('attachSharedByIfRecipient', () => {
    it('skips lookup for the owner', async () => {
      const conversation = {
        initiator: VALID_OID,
        access: { isOwner: true },
      }
      const result = await attachSharedByIfRecipient(conversation, VALID_OID2)
      expect(result).to.equal(conversation)
    })
  })

  // -----------------------------------------------------------------------
  // buildPaginationMetadata
  // -----------------------------------------------------------------------
  describe('buildPaginationMetadata', () => {
    it('should build pagination metadata', () => {
      const result = buildPaginationMetadata(100, 1, 10)

      expect(result.totalCount).to.equal(100)
      expect(result.page).to.equal(1)
      expect(result.limit).to.equal(10)
      expect(result.totalPages).to.equal(10)
      expect(result.hasNextPage).to.be.true
      expect(result.hasPrevPage).to.be.false
    })

    it('should handle last page', () => {
      const result = buildPaginationMetadata(20, 2, 10)

      expect(result.totalPages).to.equal(2)
      expect(result.hasNextPage).to.be.false
      expect(result.hasPrevPage).to.be.true
    })

    it('should handle single page', () => {
      const result = buildPaginationMetadata(5, 1, 10)

      expect(result.totalPages).to.equal(1)
      expect(result.hasNextPage).to.be.false
      expect(result.hasPrevPage).to.be.false
    })

    it('should handle zero total', () => {
      const result = buildPaginationMetadata(0, 1, 10)

      expect(result.totalCount).to.equal(0)
      expect(result.totalPages).to.equal(0)
      expect(result.hasNextPage).to.be.false
      expect(result.hasPrevPage).to.be.false
    })

    it('should handle middle page', () => {
      const result = buildPaginationMetadata(50, 3, 10)
      expect(result.hasNextPage).to.be.true
      expect(result.hasPrevPage).to.be.true
      expect(result.totalPages).to.equal(5)
    })
  })

  // -----------------------------------------------------------------------
  // buildFiltersMetadata
  // -----------------------------------------------------------------------
  describe('buildFiltersMetadata', () => {
    it('should build filter metadata from request', () => {
      const appliedFilters = {}
      const query = { search: 'test', status: 'Complete' }
      const result = buildFiltersMetadata(appliedFilters, query)

      expect(result).to.have.property('applied')
      expect(result).to.have.property('available')
      expect(result.applied.filters).to.include('search')
    })

    it('should handle empty query', () => {
      const result = buildFiltersMetadata({}, {})

      expect(result).to.have.property('applied')
      expect(result.applied.filters).to.be.an('array')
    })

    it('should include date range in filters when createdAt present', () => {
      const startDate = new Date('2024-01-01')
      const endDate = new Date('2024-12-31')
      const appliedFilters = { createdAt: { $gte: startDate, $lte: endDate } }
      const result = buildFiltersMetadata(appliedFilters, {})
      expect(result.applied.filters).to.include('dateRange')
    })

    it('should include sortOptions in filter metadata', () => {
      const result = buildFiltersMetadata({}, {}, { field: 'createdAt', direction: 1 })
      expect(result.available.sortingMessages.sortBy.current).to.equal('createdAt')
    })

    it('should include all common filter types', () => {
      const query = {
        search: 'test',
        shared: 'true',
        tags: 'tag1',
        minMessages: '5',
        sortBy: 'createdAt',
        sortOrder: 'asc',
        startDate: '2024-01-01',
        endDate: '2024-12-31',
        messageType: 'user_query',
      }
      const result = buildFiltersMetadata({}, query)
      expect(result.applied.filters).to.include('search')
      expect(result.applied.filters).to.include('shared')
      expect(result.applied.filters).to.include('tags')
      expect(result.applied.filters).to.include('minMessages')
    })
  })

  // -----------------------------------------------------------------------
  // sortMessages
  // -----------------------------------------------------------------------
  describe('sortMessages', () => {
    it('keeps the stored order by default, whatever the times say', () => {
      const messages: any[] = [
        { createdAt: new Date('2024-01-02'), content: 'second' },
        { createdAt: new Date('2024-01-01'), content: 'first' },
      ]
      const result = sortMessages(messages, { field: 'createdAt' })

      expect(result[0]!.content).to.equal('second')
      expect(result[1]!.content).to.equal('first')
    })

    it('should handle empty array', () => {
      const result = sortMessages([], { field: 'createdAt' })
      expect(result).to.be.an('array').that.is.empty
    })

    it('should sort by non-createdAt field using string comparison', () => {
      const messages: any[] = [
        { createdAt: new Date(), content: 'banana', messageType: 'user_query' },
        { createdAt: new Date(), content: 'apple', messageType: 'bot_response' },
      ]
      const result = sortMessages(messages, { field: 'content' })
      expect(result[0]!.content).to.equal('apple')
      expect(result[1]!.content).to.equal('banana')
    })

    it('should not mutate original array', () => {
      const messages: any[] = [
        { createdAt: new Date('2024-01-02'), content: 'second' },
        { createdAt: new Date('2024-01-01'), content: 'first' },
      ]
      const original = [...messages]
      sortMessages(messages, { field: 'createdAt' })
      expect(messages[0].content).to.equal(original[0].content)
    })

    it('should handle messages with null createdAt', () => {
      const messages: any[] = [
        { createdAt: null, content: 'no date' },
        { createdAt: new Date('2024-01-01'), content: 'with date' },
      ]
      const result = sortMessages(messages, { field: 'createdAt' })
      expect(result).to.have.length(2)
    })
  })

  // -----------------------------------------------------------------------
  // buildMessageFilter
  // -----------------------------------------------------------------------
  describe('buildMessageFilter', () => {
    it('should build message filter from request with no params', () => {
      const req = createMockRequest()
      const result = buildMessageFilter(req)

      expect(result).to.be.an('object')
      expect(Object.keys(result)).to.have.length(0)
    })

    it('should add date filter when startDate provided', () => {
      const req = createMockRequest({ query: { startDate: '2024-01-01' } })
      const result = buildMessageFilter(req)
      expect(result).to.have.property('messages.createdAt')
      expect(result['messages.createdAt']).to.have.property('$gte')
    })

    it('should add date filter when endDate provided', () => {
      const req = createMockRequest({ query: { endDate: '2024-12-31' } })
      const result = buildMessageFilter(req)
      expect(result).to.have.property('messages.createdAt')
      expect(result['messages.createdAt']).to.have.property('$lte')
    })

    it('should throw BadRequestError for invalid startDate', () => {
      const req = createMockRequest({ query: { startDate: 'bad-date' } })
      expect(() => buildMessageFilter(req)).to.throw('Invalid start date format')
    })

    it('should throw BadRequestError for invalid endDate', () => {
      const req = createMockRequest({ query: { endDate: 'bad-date' } })
      expect(() => buildMessageFilter(req)).to.throw('Invalid end date format')
    })

    it('should add messageType filter for valid type', () => {
      const req = createMockRequest({ query: { messageType: 'user_query' } })
      const result = buildMessageFilter(req)
      expect(result).to.have.property('messages.messageType', 'user_query')
    })

    it('should throw BadRequestError for invalid messageType', () => {
      const req = createMockRequest({ query: { messageType: 'invalid_type' } })
      expect(() => buildMessageFilter(req)).to.throw('Invalid message type')
    })

    it('should accept all valid message types', () => {
      const validTypes = ['user_query', 'bot_response', 'error', 'feedback', 'system']
      for (const type of validTypes) {
        const req = createMockRequest({ query: { messageType: type } })
        const result = buildMessageFilter(req)
        expect(result['messages.messageType']).to.equal(type)
      }
    })
  })

  // -----------------------------------------------------------------------
  // buildMessageSortOptions
  // -----------------------------------------------------------------------
  describe('buildMessageSortOptions', () => {
    it('should return default sort options for messages', () => {
      const result = buildMessageSortOptions()

      expect(result.field).to.equal('createdAt')
      expect(result.direction).to.equal(-1)
    })

    it('should accept custom sort field', () => {
      const result = buildMessageSortOptions('messageType')
      expect(result.field).to.equal('messageType')
    })

    it('should accept asc sort order', () => {
      const result = buildMessageSortOptions('createdAt', 'asc')
      expect(result.direction).to.equal(1)
    })

    it('should throw BadRequestError for invalid sort field', () => {
      expect(() => buildMessageSortOptions('invalidField')).to.throw('Invalid sort field')
    })

    it('should accept content as sort field', () => {
      const result = buildMessageSortOptions('content', 'desc')
      expect(result.field).to.equal('content')
      expect(result.direction).to.equal(-1)
    })
  })

  // -----------------------------------------------------------------------
  // buildConversationResponse
  // -----------------------------------------------------------------------
  describe('buildConversationResponse', () => {
    it('says a chat is temporary, and nothing for any other', () => {
      const page = { page: 1, limit: 20, skip: 0, totalMessages: 0, hasNextPage: false, hasPrevPage: false }
      const chat: any = { _id: 'conv-1', userId: VALID_OID, orgId: VALID_OID2, initiator: new mongoose.Types.ObjectId(VALID_OID), sharedWith: [] }
      expect(buildConversationResponse({ ...chat, isTemporary: true }, VALID_OID, page, []).isTemporary).to.equal(true)
      expect(buildConversationResponse({ ...chat, isTemporary: false }, VALID_OID, page, []).isTemporary).to.equal(undefined)
    })

    it('should build response from conversation document', () => {
      const initiatorId = new mongoose.Types.ObjectId(VALID_OID)
      const conversation: any = {
        _id: 'conv-1',
        userId: VALID_OID,
        orgId: VALID_OID2,
        initiator: initiatorId,
        title: 'Test',
        messages: [],
        sharedWith: [],
        isArchived: false,
        status: 'Complete',
        createdAt: new Date(),
        updatedAt: new Date(),
      }
      const pagination = {
        page: 1,
        limit: 20,
        skip: 0,
        totalMessages: 0,
        hasNextPage: false,
        hasPrevPage: false,
      }
      const result = buildConversationResponse(conversation, VALID_OID, pagination, [])

      expect(result).to.have.property('id', 'conv-1')
      expect(result).to.have.property('title', 'Test')
      expect(result).to.have.property('status', 'Complete')
      expect(result).to.have.property('pagination')
      expect(result).to.have.property('access')
      expect(result.access.isOwner).to.be.true
      expect(result.durable).to.equal(false)
    })

    it('LC2FIX: says whether the session runs on the durable harness, whatever its latest answer', () => {
      const pagination = { page: 1, limit: 20, skip: 0, totalMessages: 0, hasNextPage: false, hasPrevPage: false }
      const base: any = { _id: 'conv-1', initiator: new mongoose.Types.ObjectId(VALID_OID), messages: [], sharedWith: [] }
      expect(buildConversationResponse({ ...base, harnessVersion: 'durable-v1' }, VALID_OID, pagination, []).durable).to.equal(true)
      expect(buildConversationResponse({ ...base, harnessVersion: 'legacy' }, VALID_OID, pagination, []).durable).to.equal(false)
    })

    it('should correctly compute pagination metadata', () => {
      const conversation: any = {
        _id: 'conv-1',
        initiator: new mongoose.Types.ObjectId(VALID_OID),
        title: 'Test',
        messages: [],
        sharedWith: [],
        status: 'Complete',
        createdAt: new Date(),
      }
      const pagination = {
        page: 2,
        limit: 10,
        skip: 10,
        totalMessages: 30,
        hasNextPage: true,
        hasPrevPage: true,
      }
      const messages: any[] = Array(10).fill({ content: 'msg', citations: [] })
      const result = buildConversationResponse(conversation, VALID_OID, pagination, messages)

      expect(result.pagination.totalCount).to.equal(30)
      expect(result.pagination.totalPages).to.equal(3)
      expect(result.pagination.hasNextPage).to.be.true
      expect(result.pagination.hasPrevPage).to.be.true
    })

    it('should map message citations correctly', () => {
      const citationId = new mongoose.Types.ObjectId()
      const conversation: any = {
        _id: 'conv-1',
        initiator: new mongoose.Types.ObjectId(VALID_OID),
        title: 'Test',
        messages: [],
        sharedWith: [],
        status: 'Complete',
        createdAt: new Date(),
      }
      const pagination = {
        page: 1, limit: 20, skip: 0, totalMessages: 1,
        hasNextPage: false, hasPrevPage: false,
      }
      const messages: any[] = [{
        content: 'msg',
        citations: [{ citationId: { _id: citationId, content: 'ref' } }],
      }]
      const result = buildConversationResponse(conversation, VALID_OID, pagination, messages)
      expect(result.messages[0]!.citations[0]).to.have.property('citationId')
      expect(result.messages[0]!.citations[0]).to.have.property('citationData')
    })

    it('gives why the last answer failed only to the owner, as it does who else has access', () => {
      const reason = 'Model quota exceeded for deployment gpt-x'
      const conversation: any = {
        _id: 'conv-1',
        initiator: new mongoose.Types.ObjectId(VALID_OID),
        title: 'Test',
        messages: [],
        sharedWith: [{ userId: VALID_OID2, accessLevel: 'read' }],
        status: 'Failed',
        failReason: reason,
        conversationErrors: [{ message: reason, requestedBy: VALID_OID }],
        createdAt: new Date(),
      }
      const pagination = {
        page: 1, limit: 20, skip: 0, totalMessages: 0,
        hasNextPage: false, hasPrevPage: false,
      }

      const reader = buildConversationResponse(conversation, VALID_OID2, pagination, [], { role: 'read', isOwner: false, accessLevel: 'read' })
      expect(reader.failReason).to.equal(undefined)
      expect(reader.sharedWith).to.equal(undefined)
      expect(reader.status).to.equal('Failed')
      const owner = buildConversationResponse(conversation, VALID_OID, pagination, [], { role: 'owner', isOwner: true, accessLevel: 'owner' })
      expect(owner.failReason).to.equal(reason)
      expect(buildConversationResponse(conversation, VALID_OID, pagination, []).failReason, 'with no access view').to.equal(reason)
    })
  })

  // -----------------------------------------------------------------------
  // initializeSSEResponse
  // -----------------------------------------------------------------------
  describe('initializeSSEResponse', () => {
    it('should set correct SSE headers', () => {
      const res = createMockResponse()
      initializeSSEResponse(res)

      expect(res.writeHead.calledOnce).to.be.true
      const headArgs = res.writeHead.firstCall.args
      expect(headArgs[0]).to.equal(200)
      expect(headArgs[1]).to.have.property('Content-Type', 'text/event-stream; charset=utf-8')
      expect(headArgs[1]).to.have.property('Cache-Control', 'no-cache')
      expect(headArgs[1]).to.have.property('Connection', 'keep-alive')
      expect(headArgs[1]).to.have.property('X-Accel-Buffering', 'no')
    })

    it('should send connection established event', () => {
      const res = createMockResponse()
      initializeSSEResponse(res)

      expect(res.write.calledOnce).to.be.true
      const writeArg = res.write.firstCall.args[0]
      expect(writeArg).to.include('event: connected')
      expect(writeArg).to.include('SSE connection established')
    })
  })

  // -----------------------------------------------------------------------
  // sendSSEErrorEvent
  // -----------------------------------------------------------------------
  describe('sendSSEErrorEvent', () => {
    it('should write error event to response', async () => {
      const res = createMockResponse()
      await sendSSEErrorEvent(res, 'Something went wrong')

      expect(res.write.calledOnce).to.be.true
      const writeArg = res.write.firstCall.args[0]
      expect(writeArg).to.include('event: error')
      expect(writeArg).to.include('Something went wrong')
    })

    it('never sends raw details to the client', async () => {
      const res = createMockResponse()
      await sendSSEErrorEvent(res, 'Error occurred', 'read ECONNRESET')

      const writeArg = res.write.firstCall.args[0]
      expect(writeArg).to.include('Error occurred')
      expect(writeArg).not.to.include('ECONNRESET')
    })

    it('should include conversation when provided', async () => {
      const res = createMockResponse()
      await sendSSEErrorEvent(res, 'Error', undefined, { id: 'c1' })

      const writeArg = res.write.firstCall.args[0]
      expect(writeArg).to.include('c1')
    })
  })

  // -----------------------------------------------------------------------
  // sendSSECompleteEvent
  // -----------------------------------------------------------------------
  describe('sendSSECompleteEvent', () => {
    it('should write SSE complete event to response', () => {
      const res = createMockResponse()
      sendSSECompleteEvent(res, { conversationId: 'c-1' }, 3, 'req-1', Date.now() - 100)

      expect(res.write.calledOnce).to.be.true
      const writeArg = res.write.firstCall.args[0]
      expect(writeArg).to.include('event: complete')
      expect(writeArg).to.include('c-1')
    })

    it('should include meta information', () => {
      const res = createMockResponse()
      const startTime = Date.now() - 500
      sendSSECompleteEvent(res, { id: 'c1' }, 2, 'req-123', startTime)

      const writeArg = res.write.firstCall.args[0]
      const parsed = JSON.parse(writeArg.split('data: ')[1].replace('\n\n', ''))
      expect(parsed.meta.requestId).to.equal('req-123')
      expect(parsed.recordsUsed).to.equal(2)
      expect(parsed.meta.duration).to.be.at.least(500)
      expect(parsed.meta).to.not.have.property('searchDegraded')
    })

    it('tells the client when the answer\'s search was degraded', () => {
      const res = createMockResponse()
      sendSSECompleteEvent(res, { id: 'c1' }, 2, 'req-1', Date.now(), undefined, searchDegradedMeta({ searchDegraded: true }))

      const parsed = JSON.parse(res.write.firstCall.args[0].split('data: ')[1].replace('\n\n', ''))
      expect(parsed.meta.searchDegraded).to.equal(true)
    })
  })

  describe('searchDegradedMeta', () => {
    it('is set only by an explicit true', () => {
      expect(searchDegradedMeta({ searchDegraded: true })).to.deep.equal({ searchDegraded: true })
      expect(searchDegradedMeta({ searchDegraded: false })).to.deep.equal({})
      expect(searchDegradedMeta({})).to.deep.equal({})
      expect(searchDegradedMeta(null)).to.deep.equal({})
    })

    it('carries the access notice codes when there are some, and no key when there are none', () => {
      const notices = [{ code: 'permissions_updating', connectorId: 'c1' }]
      expect(searchDegradedMeta({ accessNotices: notices })).to.deep.equal({ accessNotices: notices })
      expect(searchDegradedMeta({ searchDegraded: true, accessNotices: notices })).to.deep.equal({
        searchDegraded: true,
        accessNotices: notices,
      })
      expect(searchDegradedMeta({ accessNotices: [] })).to.deep.equal({})
    })
  })

  // -----------------------------------------------------------------------
  // buildAgentConversationSortOptions
  // -----------------------------------------------------------------------
  describe('buildAgentConversationSortOptions', () => {
    it('should return default sort options', () => {
      const req = createMockRequest({ query: {} })
      const result = buildAgentConversationSortOptions(req)
      expect(result).to.have.property('lastActivityAt', -1)
    })

    it('should handle custom sort options', () => {
      const req = createMockRequest({ query: { sortBy: 'createdAt', sortOrder: 'asc' } })
      const result = buildAgentConversationSortOptions(req)
      expect(result).to.have.property('createdAt', 1)
    })

    it('should default to desc sort order', () => {
      const req = createMockRequest({ query: { sortBy: 'title' } })
      const result = buildAgentConversationSortOptions(req)
      expect(result).to.have.property('title', -1)
    })
  })

  // -----------------------------------------------------------------------
  // addErrorToConversation
  // -----------------------------------------------------------------------
  describe('addErrorToConversation', () => {
    it('should add error to empty errors array', () => {
      const conversation: any = {
        _id: 'conv-1',
        messages: [],
      }
      addErrorToConversation(conversation, 'Test error', 'test_type')
      expect(conversation.conversationErrors).to.have.length(1)
      expect(conversation.conversationErrors[0].message).to.equal('Test error')
      expect(conversation.conversationErrors[0].errorType).to.equal('test_type')
    })

    it('should initialize conversationErrors if undefined', () => {
      const conversation: any = { _id: 'conv-1', messages: [] }
      addErrorToConversation(conversation, 'Error msg')
      expect(conversation.conversationErrors).to.be.an('array')
    })

    it('should append to existing errors', () => {
      const conversation: any = {
        _id: 'conv-1',
        messages: [],
        conversationErrors: [{ message: 'existing error' }],
      }
      addErrorToConversation(conversation, 'New error')
      expect(conversation.conversationErrors).to.have.length(2)
    })

    it('should default errorType to unknown_error', () => {
      const conversation: any = { _id: 'conv-1', messages: [] }
      addErrorToConversation(conversation, 'Error')
      expect(conversation.conversationErrors[0].errorType).to.equal('unknown_error')
      expect(conversation.conversationErrors[0].metadata.get('type')).to.equal('RUN_ERROR')
      expect(conversation.conversationErrors[0].metadata.get('code')).to.equal('unknown_error')
    })

    it('should include optional fields when provided', () => {
      const conversation: any = { _id: 'conv-1', messages: [] }
      const messageId = new mongoose.Types.ObjectId()
      const metadata = new Map([['key', 'value']])
      addErrorToConversation(conversation, 'Error', 'type', messageId, 'stack trace', metadata)
      const error = conversation.conversationErrors[0]
      expect(error.messageId).to.equal(messageId)
      expect(error.stack, 'the stack is logged, never stored').to.equal(undefined)
      expect(error.metadata.get('key')).to.equal('value')
      expect(error.metadata.get('type')).to.equal('RUN_ERROR')
      expect(error.metadata.get('code')).to.equal('type')
    })
  })

  // -----------------------------------------------------------------------
  // handleRegenerationStreamData
  // -----------------------------------------------------------------------
  describe('handleRegenerationStreamData', () => {
    it('does not forward a frame of the old protocol: only named events reach the browser', () => {
      const res = createMockResponse()
      const chunk = Buffer.from('event: token\ndata: {"token":"hello"}\n\n')
      let capturedData: any = null

      const newBuffer = handleRegenerationStreamData(
        chunk,
        '',
        null,
        null,
        null,
        'req-1',
        res,
        (data) => { capturedData = data },
      )

      expect(res.write.called).to.be.false
      expect(capturedData).to.be.null
      expect(newBuffer).to.equal('')
    })

    it('should capture complete event data and not forward it', () => {
      const res = createMockResponse()
      const data = JSON.stringify({ answer: 'Hello', citations: [] })
      const chunk = Buffer.from(`event: complete\ndata: ${data}\n\n`)
      let capturedData: any = null

      handleRegenerationStreamData(
        chunk,
        '',
        null,
        null,
        null,
        'req-1',
        res,
        (d) => { capturedData = d },
      )

      expect(capturedData).to.not.be.null
      expect(capturedData.answer).to.equal('Hello')
      // Complete events should not be forwarded
      expect(res.write.called).to.be.false
    })

    it('should handle incomplete buffer', () => {
      const res = createMockResponse()
      const chunk = Buffer.from('event: token\ndata: {"token":"he')

      const newBuffer = handleRegenerationStreamData(
        chunk,
        '',
        null,
        null,
        null,
        'req-1',
        res,
        () => {},
      )

      // Incomplete event should be kept in buffer
      expect(newBuffer).to.include('event: token')
      expect(res.write.called).to.be.false
    })

    it('does not forward a complete frame it cannot read', () => {
      const res = createMockResponse()
      const chunk = Buffer.from('event: complete\ndata: {invalid json}\n\n')

      handleRegenerationStreamData(
        chunk,
        '',
        null,
        null,
        null,
        'req-1',
        res,
        () => {},
      )

      // It would carry the whole answer: a copy Node cannot read is not passed on.
      expect(res.write.called).to.be.false
    })

    it('handles an error frame of the old protocol without forwarding it', () => {
      const res = createMockResponse()
      const errorData = JSON.stringify({ error: 'Something failed', message: 'Details here' })
      const chunk = Buffer.from(`event: error\ndata: ${errorData}\n\n`)

      handleRegenerationStreamData(
        chunk,
        '',
        null,
        null,
        null,
        'req-1',
        res,
        () => {},
      )

      expect(res.write.called).to.be.false
    })

    it('should handle error events with conversation and messageId', () => {
      const res = createMockResponse()
      const errorData = JSON.stringify({ error: 'AI failed' })
      const chunk = Buffer.from(`event: error\ndata: ${errorData}\n\n`)
      const messageId = new mongoose.Types.ObjectId()

      const mockConversation: any = {
        _id: 'conv-1',
        status: 'Inprogress',
        conversationErrors: [],
        save: sinon.stub().resolves({}),
      }
      // The error branch fires-and-forgets `replaceMessageWithError`, which
      // calls `updateMessageById` -> `ChatSessionMessage.findById`/`.findOneAndReplace`.
      stubUpdateMessageById({ _id: messageId, sessionId: 'conv-1', orgId: 'org-1', seq: 2 })

      handleRegenerationStreamData(
        chunk,
        '',
        mockConversation,
        messageId,
        null,
        'req-1',
        res,
        () => {},
      )

      expect(res.write.called).to.be.false
    })

    it('should handle error events with unparseable data', () => {
      const res = createMockResponse()
      const chunk = Buffer.from('event: error\ndata: {bad json}\n\n')

      handleRegenerationStreamData(
        chunk,
        '',
        null,
        null,
        null,
        'req-1',
        res,
        () => {},
      )

      expect(res.write.called).to.be.false
    })

    it('should handle multiple events in a single chunk', () => {
      const res = createMockResponse()
      const chunk = Buffer.from(
        'event: TEXT_MESSAGE_CONTENT\ndata: {"type":"TEXT_MESSAGE_CONTENT","delta":"a"}\n\n' +
          'event: TEXT_MESSAGE_CONTENT\ndata: {"type":"TEXT_MESSAGE_CONTENT","delta":"b"}\n\n'
      )

      handleRegenerationStreamData(
        chunk,
        '',
        null,
        null,
        null,
        'req-1',
        res,
        () => {},
        AGUI_PROTOCOL,
      )

      expect(res.write.calledOnce).to.be.true
      const writeArg = res.write.firstCall.args[0]
      expect(writeArg).to.include('"delta":"a"')
      expect(writeArg).to.include('"delta":"b"')
    })

    it('should combine previous buffer with new chunk', () => {
      const res = createMockResponse()
      const previousBuffer = 'event: TEXT_MESSAGE_CONTENT\ndata: {"type":"TEXT_MESSAGE_CONTENT","del'
      const chunk = Buffer.from('ta":"hello"}\n\n')

      const newBuffer = handleRegenerationStreamData(
        chunk,
        previousBuffer,
        null,
        null,
        null,
        'req-1',
        res,
        () => {},
        AGUI_PROTOCOL,
      )

      expect(res.write.calledOnce).to.be.true
      expect(newBuffer).to.equal('')
    })

    it('should handle error event with metadata', () => {
      const res = createMockResponse()
      const errorData = JSON.stringify({
        error: 'Custom error',
        metadata: { retryCount: 3, region: 'us-east' },
      })
      const chunk = Buffer.from(`event: error\ndata: ${errorData}\n\n`)
      const messageId = new mongoose.Types.ObjectId()

      const mockConversation: any = {
        _id: 'conv-1',
        status: 'Inprogress',
        conversationErrors: [],
        save: sinon.stub().resolves({}),
      }
      stubUpdateMessageById({ _id: messageId, sessionId: 'conv-1', orgId: 'org-1', seq: 1 })

      handleRegenerationStreamData(
        chunk,
        '',
        mockConversation,
        messageId,
        null,
        'req-1',
        res,
        () => {},
      )

      expect(res.write.called).to.be.false
    })
  })

  // -----------------------------------------------------------------------
  // markConversationFailed
  // -----------------------------------------------------------------------
  describe('markConversationFailed (imported via utils)', () => {
    beforeEach(() => {
      stubSessionWrite()
    })

    // We test the exported function through its effect on a mock conversation

    before(() => {
      // Dynamic import to get the function
    })

    it('should mark conversation as failed with reason', async () => {
      const mockConversation: any = {
        _id: 'conv-1',
        orgId: 'org-1',
        status: 'Inprogress',
        failReason: undefined,
        lastActivityAt: 0,
        conversationErrors: [],
        save: sinon.stub().resolves(true),
      }
      const { allocateSeqStub, insertManyStub } = stubAppendMessages([{ _id: new mongoose.Types.ObjectId() }])

      await markConversationFailed(mockConversation, 'Test failure reason')

      expect(mockConversation.status).to.equal('Failed')
      expect(mockConversation.failReason).to.equal('Test failure reason')
      // markConversationFailed no longer mutates a `.messages` array — it
      // inserts a failure message via appendMessages (allocateSeq + insertMany).
      expect(allocateSeqStub.calledOnce).to.be.true
      expect(insertManyStub.calledOnce).to.be.true
      const insertedMessages = insertManyStub.firstCall.args[0]
      expect(insertedMessages[0].messageType).to.equal('error')
      expect(insertedMessages[0].content).to.equal('Test failure reason')
      expect((ChatSession.updateOne as unknown as sinon.SinonStub).calledOnce).to.be.true
    })

    it('should add error to conversationErrors array', async () => {
      const mockConversation: any = {
        _id: 'conv-2',
        orgId: 'org-1',
        status: 'Inprogress',
        save: sinon.stub().resolves(true),
      }
      stubAppendMessages([{ _id: new mongoose.Types.ObjectId() }])

      await markConversationFailed(mockConversation, 'Fail reason', null, 'stream_error', 'stack trace')

      expect(mockConversation.conversationErrors).to.have.length(1)
      expect(mockConversation.conversationErrors[0].errorType).to.equal('stream_error')
      expect(mockConversation.conversationErrors[0].stack, 'the stack is logged, never stored').to.equal(undefined)
      expect(mockConversation.conversationErrors[0].metadata.get('type')).to.equal('RUN_ERROR')
      expect(mockConversation.conversationErrors[0].metadata.get('code')).to.equal('stream_error')
    })

    it('should throw if save fails', async () => {
      const mockConversation: any = {
        _id: 'conv-3',
        orgId: 'org-1',
        status: 'Inprogress',
        save: sinon.stub().resolves(true),
      }
      stubSessionWrite(new Error('DB error'))
      stubAppendMessages([{ _id: new mongoose.Types.ObjectId() }])

      try {
        await markConversationFailed(mockConversation, 'Fail reason')
        expect.fail('Should have thrown')
      } catch (error: any) {
        expect(error.message).to.equal('DB error')
      }
    })

    it('should throw if the failure message cannot be appended', async () => {
      const mockConversation: any = {
        _id: 'conv-4',
        orgId: 'org-1',
        status: 'Inprogress',
        save: sinon.stub().resolves(true),
      }
      sinon.stub(ChatSession, 'findOneAndUpdate').rejects(new Error('seq allocation failed'))

      try {
        await markConversationFailed(mockConversation, 'Fail reason')
        expect.fail('Should have thrown')
      } catch (error: any) {
        expect(error.message).to.equal('seq allocation failed')
      }
    })
  })

  // -----------------------------------------------------------------------
  // replaceMessageWithError
  // -----------------------------------------------------------------------
  describe('replaceMessageWithError', () => {

    before(() => {
    })

    beforeEach(() => {
      stubSessionWrite()
    })

    it('should replace an earlier failure by id with an error, preserving its identity', async () => {
      const originalId = new mongoose.Types.ObjectId()
      const existingMessage = {
        _id: originalId,
        sessionId: 'conv-1',
        orgId: 'org-1',
        seq: 2,
        messageType: 'error',
        content: 'old failure',
      }
      const { findOneAndReplaceStub } = stubUpdateMessageById(existingMessage)

      // A stored conversation always carries its org; the write runs as it.
      const mockConversation: any = {
        _id: 'conv-1',
        orgId: 'org-1',
        status: 'Complete',
        conversationErrors: [],
        save: sinon.stub().resolves(true),
      }

      await inOrg('org-1', () => replaceMessageWithError(mockConversation, originalId, 'Error in regeneration'))

            expect(findOneAndReplaceStub.calledOnce).to.be.true
      const replacement = findOneAndReplaceStub.firstCall.args[1]
      expect(replacement!.messageType).to.equal('error')
      expect(replacement!.content).to.equal('Error in regeneration')
      // sessionId/orgId/seq preserved from the existing message (full replace, not $set)
      expect(replacement!.sessionId).to.equal(existingMessage.sessionId)
      expect(replacement!.seq).to.equal(existingMessage.seq)
      expect(mockConversation.status).to.equal('Failed')
      expect(mockConversation.failReason).to.equal('Error in regeneration')
    })

    it('should log and continue (not throw) when the message id does not exist', async () => {
      const messageId = new mongoose.Types.ObjectId()
      sinon.stub(ChatSessionMessage, 'findOne').resolves(null)
      const findOneAndReplaceStub = sinon.stub(ChatSessionMessage, 'findOneAndReplace')

      const mockConversation: any = {
        _id: 'conv-1',
        conversationErrors: [],
        save: sinon.stub().resolves(true),
      }

      await replaceMessageWithError(mockConversation, messageId, 'Error')

      expect(findOneAndReplaceStub.called).to.be.false
      expect(mockConversation.status).to.equal('Failed')
      expect((ChatSession.updateOne as unknown as sinon.SinonStub).calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // markAgentConversationFailed
  // -----------------------------------------------------------------------
  describe('markAgentConversationFailed', () => {
    beforeEach(() => {
      stubSessionWrite()
    })

    let markAgentConversationFailed: any

    before(() => {
      markAgentConversationFailed = require('../../../../src/modules/enterprise_search/utils/utils').markAgentConversationFailed
    })

    it('should mark agent conversation as failed', async () => {
      const mockConversation: any = {
        _id: 'agent-conv-1',
        orgId: 'org-1',
        agentKey: 'agent-1',
        status: 'Inprogress',
        save: sinon.stub().resolves(true),
      }
      const { allocateSeqStub, insertManyStub } = stubAppendMessages([{ _id: new mongoose.Types.ObjectId() }])

      await markAgentConversationFailed(mockConversation, 'Agent failed')

      expect(mockConversation.status).to.equal('Failed')
      expect(mockConversation.failReason).to.equal('Agent failed')
      expect(allocateSeqStub.calledOnce).to.be.true
      expect(insertManyStub.calledOnce).to.be.true
      expect(insertManyStub.firstCall.args[0][0].messageType).to.equal('error')
      expect(insertManyStub.firstCall.args[0][0].content).to.equal('Agent failed')
    })

    it('should add error to conversationErrors', async () => {
      const mockConversation: any = {
        _id: 'agent-conv-2',
        orgId: 'org-1',
        agentKey: 'agent-1',
        status: 'Inprogress',
        save: sinon.stub().resolves(true),
      }
      stubAppendMessages([{ _id: new mongoose.Types.ObjectId() }])

      await markAgentConversationFailed(mockConversation, 'Agent error', null, 'timeout_error')

      expect(mockConversation.conversationErrors).to.have.length(1)
      expect(mockConversation.conversationErrors[0].errorType).to.equal('timeout_error')
    })

    it('should throw if save fails', async () => {
      const mockConversation: any = {
        _id: 'agent-conv-3',
        orgId: 'org-1',
        agentKey: 'agent-1',
        status: 'Inprogress',
        save: sinon.stub().resolves(true),
      }
      stubSessionWrite(new Error('DB error'))
      stubAppendMessages([{ _id: new mongoose.Types.ObjectId() }])

      try {
        await markAgentConversationFailed(mockConversation, 'Fail')
        expect.fail('Should have thrown')
      } catch (error: any) {
        expect(error.message).to.equal('DB error')
      }
    })
  })

  // -----------------------------------------------------------------------
  // deleteAgentConversation
  // -----------------------------------------------------------------------
  describe('deleteAgentConversation', () => {
    let deleteAgentConversation: any

    before(() => {
      deleteAgentConversation = require('../../../../src/modules/enterprise_search/utils/utils').deleteAgentConversation
    })

    // One conditional write: the live agent chat the guard granted, in the caller's org, of this agent.
    const deleteStub = (result: unknown = null) => sinon.stub(ChatSession, 'findOneAndUpdate').resolves(result as never)

    it('RO-5: only the owner matches; a share of any level never deletes (SS0)', async () => {
      // Who may delete is the route guard's rule (`delete`: the owner alone by default), held for every share and
      // stranger in conversation-access.parity.test.ts (A8). The helper deletes only the conversation that guard
      // granted, in the caller's org, and never finds one by a share.
      const stub = deleteStub()

      await deleteAgentConversation(VALID_OID, 'agent-1', VALID_OID, VALID_OID2)

      const filter = stub.firstCall.args[0] as Record<string, unknown>
      expect(filter).to.deep.include({ sessionType: 'agent', agentKey: 'agent-1', _id: VALID_OID, orgId: VALID_OID2, isDeleted: false })
      expect(JSON.stringify(filter)).to.not.include('sharedWith')
    })

    it('returns null when the id cannot be cast, since it can match nothing', async () => {
      const stub = deleteStub()
      expect(await deleteAgentConversation('not-an-id', 'agent-1', VALID_OID, VALID_OID2)).to.be.null
      expect(stub.called).to.equal(false)
    })

    it('passes any other lookup failure on instead of treating it as not found', async () => {
      const outage = new Error('DB down')
      sinon.stub(ChatSession, 'findOneAndUpdate').rejects(outage)

      let thrown: unknown
      try {
        await deleteAgentConversation(VALID_OID, 'agent-1', VALID_OID, VALID_OID2)
      } catch (error) {
        thrown = error
      }

      expect(thrown).to.equal(outage)
    })

    it('should return null when conversation not found', async () => {
      deleteStub()
      const result = await deleteAgentConversation(VALID_OID, 'agent-1', VALID_OID, VALID_OID2)
      expect(result).to.be.null
    })

    it('should soft-delete conversation when found, in one conditional write', async () => {
      const stub = deleteStub({ _id: VALID_OID, isDeleted: true })

      const result = await deleteAgentConversation(VALID_OID, 'agent-1', VALID_OID, VALID_OID2)

      expect(result).to.not.be.null
      expect(stub.calledOnce).to.equal(true)
      expect((stub.firstCall.args[1] as { $set: Record<string, unknown> }).$set).to.include({ isDeleted: true })
    })

    it('matches on the granted id and the agent state only, never on the caller as owner', async () => {
      const stub = deleteStub()

      await deleteAgentConversation(new mongoose.Types.ObjectId(VALID_OID), 'agent-1', 'caller-1', VALID_OID2)

      const filter = stub.firstCall.args[0] as unknown as Record<string, unknown>
      expect(filter).to.deep.include({ sessionType: 'agent', agentKey: 'agent-1', isDeleted: false })
      expect(filter).to.not.have.property('userId')
    })

    it('records who deleted it', async () => {
      const stub = deleteStub({ _id: VALID_OID, isDeleted: true })

      await deleteAgentConversation(VALID_OID, 'agent-1', 'caller-1', VALID_OID2)

      expect((stub.firstCall.args[1] as { $set: Record<string, unknown> }).$set).to.include({ deletedBy: 'caller-1' })
    })
  })

  // -----------------------------------------------------------------------
  // handleRegenerationError
  // -----------------------------------------------------------------------
  describe('handleRegenerationError', () => {
    const reader = { appConfig: {} as any, userId: 'author-1', orgId: 'o' }

    before(() => {
    })

    it('should send SSE error when no conversation exists', async () => {
      const res = createMockResponse()
      const error = new Error('Stream broke')

      await handleRegenerationError(
        res, error, null, null, 'conv-1', null, 'req-1', 'stream_error', undefined, undefined, undefined, undefined, reader
      )

      expect(res.write.calledOnce).to.be.true
      const writeArg = res.write.firstCall.args[0]
      expect(writeArg).to.include('error')
      expect(writeArg).to.include(CHAT_ERROR_MESSAGES.failed)
      expect(writeArg).not.to.include('Stream broke')
    })

    it('should send SSE error when there is no messageId', async () => {
      const res = createMockResponse()
      const error = new Error('No message')

      const mockConv: any = {
        _id: VALID_OID,
        conversationErrors: [],
        save: sinon.stub().resolves(true),
      }

      await handleRegenerationError(
        res, error, mockConv, null, VALID_OID, null, 'req-1', 'regen_error', undefined, undefined, undefined, undefined, reader
      )

      expect(res.write.calledOnce).to.be.true
    })

    it('should replace the message, reload the session, and send the updated conversation', async () => {
      const res = createMockResponse()
      const error = new Error('Regeneration failed')
      const messageId = new mongoose.Types.ObjectId()
      const sessionId = new mongoose.Types.ObjectId()

      const mockConv: any = {
        _id: sessionId,
        orgId: VALID_OID2,
        conversationErrors: [],
        save: sinon.stub().resolves(true),
      }
      stubUpdateMessageById({ _id: messageId, sessionId, orgId: VALID_OID2, seq: 2 })
      stubSessionWrite()
      sinon.stub(ChatSession, 'findOne').resolves({
        _id: sessionId,
        toObject: () => ({ _id: sessionId, initiator: 'author-1', title: 'Test' }),
      })
      stubGetMessagesChain([
        { _id: messageId, content: 'Regeneration failed', messageType: 'error' },
      ])

      // As the request would run it: in its user's org.
      await asRequestUser({ userId: 'author-1', orgId: VALID_OID2 }, () =>
        handleRegenerationError(
          res, error, mockConv, messageId, sessionId.toString(), null, 'req-1', 'regen_error', undefined, undefined, undefined, undefined, reader
        ),
      )

      expect(res.write.calledOnce).to.be.true
      const writeArg = res.write.firstCall.args[0]
      expect(writeArg).to.include('Regeneration failed')
    })

    it('saves and sends the interrupted message, never the socket error, when regeneration drops', async () => {
      const res = createMockResponse()
      const error = Object.assign(new Error('read ECONNRESET'), { code: 'ECONNRESET' })
      const messageId = new mongoose.Types.ObjectId()
      const sessionId = new mongoose.Types.ObjectId()

      const mockConv: any = {
        _id: sessionId,
        orgId: 'org-1',
        conversationErrors: [],
        save: sinon.stub().resolves(true),
      }
      const { findOneAndReplaceStub } = stubUpdateMessageById({ _id: messageId, sessionId, orgId: 'org-1', seq: 2 })
      stubSessionWrite()
      sinon.stub(ChatSession, 'findById').resolves({
        _id: sessionId,
        toObject: () => ({ _id: sessionId, title: 'Test' }),
      })
      stubGetMessagesChain([])

      await inOrg('org-1', () => handleRegenerationError(
        res, error, mockConv, messageId, sessionId.toString(), null, 'req-1', 'stream_error', undefined, undefined, undefined, undefined, reader
      ))

      const saved = JSON.stringify(findOneAndReplaceStub.firstCall.args)
      expect(saved).to.include(CHAT_ERROR_MESSAGES.interrupted)
      expect(saved).not.to.include('ECONNRESET')
      const writeArg = res.write.firstCall.args[0]
      expect(writeArg).to.include(CHAT_ERROR_MESSAGES.interrupted)
      expect(writeArg).not.to.include('ECONNRESET')
    })
  })
})

{
const VALID_OID = new mongoose.Types.ObjectId().toString()
const VALID_OID2 = new mongoose.Types.ObjectId().toString()

function createMockRequest(overrides: Record<string, any> = {}): any {
  return {
    headers: {},
    body: {},
    params: {},
    query: {},
    user: { userId: VALID_OID, orgId: VALID_OID2, email: 'test@test.com' },
    ...overrides,
  }
}

function createMockResponse(): any {
  return {
    writeHead: sinon.stub(),
    write: sinon.stub(),
    end: sinon.stub(),
    flush: sinon.stub(),
  }
}

describe('Enterprise Search Utils - coverage', () => {
  afterEach(() => {
    sinon.restore()
  })

  // -----------------------------------------------------------------------
  // extractModelInfo - edge cases
  // -----------------------------------------------------------------------
  describe('extractModelInfo', () => {
    it('should use modelName as fallback for modelFriendlyName when empty', () => {
      const result = extractModelInfo({ modelName: 'gpt-4', modelFriendlyName: '' })
      expect(result.modelFriendlyName).to.equal('gpt-4')
    })

    it('should use modelFriendlyName when provided and non-empty', () => {
      const result = extractModelInfo({ modelFriendlyName: 'GPT-4 Turbo', modelName: 'gpt-4' })
      expect(result.modelFriendlyName).to.equal('GPT-4 Turbo')
    })

    it('should trim whitespace-only modelFriendlyName', () => {
      const result = extractModelInfo({ modelFriendlyName: '   ', modelName: 'gpt-4' })
      expect(result.modelFriendlyName).to.equal('gpt-4')
    })

    it('should use default chatMode when not provided', () => {
      const result = extractModelInfo({})
      expect(result.chatMode).to.equal('quick')
    })

    it('should use custom default chatMode', () => {
      const result = extractModelInfo({}, 'deep')
      expect(result.chatMode).to.equal('deep')
    })

    it('should set undefined for missing optional fields', () => {
      const result = extractModelInfo({})
      expect(result.modelKey).to.be.undefined
      expect(result.modelName).to.be.undefined
      expect(result.modelProvider).to.be.undefined
    })
  })

  // -----------------------------------------------------------------------
  // buildAIResponseMessage - edge cases
  // -----------------------------------------------------------------------
  describe('buildAIResponseMessage', () => {
    it('should throw InternalServerError when answer is missing', () => {
      expect(() => buildAIResponseMessage({ data: {} } as any))
        .to.throw(InternalServerError)
    })

    it('should throw InternalServerError when data is null', () => {
      expect(() => buildAIResponseMessage({ data: null } as any))
        .to.throw(InternalServerError)
    })

    it('should include citations in message', () => {
      const citations = [{ _id: new mongoose.Types.ObjectId() }]
      const result = buildAIResponseMessage(
        {
          data: {
            answer: 'Test answer',
            confidence: 0.9,
            followUpQuestions: [],
            metadata: {},
          },
        } as any,
        citations as any,
      )
      expect(result.citations).to.have.lengthOf(1)
    })

    it('should include followUpQuestions', () => {
      const result = buildAIResponseMessage(
        {
          data: {
            answer: 'Answer',
            confidence: 0.8,
            followUpQuestions: [{ question: 'Q1', confidence: 0.7, reasoning: 'R1' }],
            metadata: { processingTimeMs: 100, modelVersion: 'v1', aiTransactionId: 'txn1' },
            reason: 'test-reason',
          },
        } as any,
        [],
      )
      expect(result.followUpQuestions).to.have.lengthOf(1)
      expect(result.metadata?.reason).to.equal('test-reason')
    })

    it('should include referenceData when present', () => {
      const result = buildAIResponseMessage(
        {
          data: {
            answer: 'Answer',
            referenceData: [
              { name: 'doc1', key: 'k1' },
              { name: 'doc2', id: 'i2' },
              { name: '', key: 'k3' }, // invalid - empty name
              null, // invalid
            ],
          },
        } as any,
        [],
      )
      // Filter requires item && item.name
      expect(result.referenceData).to.have.lengthOf(2)
    })

    it('should include modelInfo when provided', () => {
      const modelInfo = { modelKey: 'mk', modelName: 'mn', modelProvider: 'mp', chatMode: 'quick' }
      const result = buildAIResponseMessage(
        { data: { answer: 'Answer' } } as any,
        [],
        modelInfo as any,
      )
      expect(result.modelInfo).to.deep.equal(modelInfo)
    })

    it('should handle missing followUpQuestions', () => {
      const result = buildAIResponseMessage(
        { data: { answer: 'Answer' } } as any,
        [],
      )
      expect(result.followUpQuestions).to.deep.equal([])
    })
  })

  // -----------------------------------------------------------------------
  // formatPreviousConversations
  // -----------------------------------------------------------------------
  describe('formatPreviousConversations', () => {
    it('should filter out error messages', () => {
      const messages = [
        { messageType: 'user_query', content: 'Hello' },
        { messageType: 'error', content: 'Error occurred' },
        { messageType: 'bot_response', content: 'Hi', referenceData: [{ name: 'doc1' }] },
      ]
      const result = formatPreviousConversations(messages as any, NO_RECORD_OPTIONS)
      expect(result).to.have.lengthOf(2)
    })

    it('should filter out tool_call messages', () => {
      const messages = [
        { messageType: 'user_query', content: 'Hello' },
        {
          messageType: 'tool_call',
          content: '',
          tools: [{ toolName: 'ask_user_question', toolResult: { question: 'Pick one' } }],
        },
        { messageType: 'bot_response', content: 'Hi' },
      ]
      const result = formatPreviousConversations(messages as any, NO_RECORD_OPTIONS)
      expect(result).to.have.lengthOf(2)
      expect(result.map((m: any) => m.role)).to.not.include('tool_call')
    })

    it('should attach a regenerate ask_user_question tool_call that follows the bot', () => {
      const payload = { name: 'ask_user_question', questions: [{ question: 'Which region?' }] }
      const messages = [
        { messageType: 'user_query', content: 'ask me question' },
        { messageType: 'bot_response', content: '', parts: [] },
        {
          messageType: 'tool_call',
          content: '',
          tools: [{ toolName: 'ask_user_question', toolResult: payload }],
        },
      ]
      const result = formatPreviousConversations(messages as any, NO_RECORD_OPTIONS)
      expect(result).to.have.lengthOf(2)
      expect(result[1]!.tool_results).to.deep.include({
        tool_id: 'ask_user_question',
        tool_name: 'internaltools__ask_user_question',
        result: JSON.stringify(payload),
        status: 'success',
      })
    })

    it('should include referenceData when present', () => {
      const messages = [
        { messageType: 'bot_response', content: 'Answer', referenceData: [{ name: 'doc1' }] },
      ]
      const result = formatPreviousConversations(messages as any, NO_RECORD_OPTIONS)
      expect(result[0]).to.have.property('referenceData')
    })

    it('should exclude referenceData when empty', () => {
      const messages = [
        { messageType: 'user_query', content: 'Question', referenceData: [] },
      ]
      const result = formatPreviousConversations(messages as any, NO_RECORD_OPTIONS)
      expect(result[0]).to.not.have.property('referenceData')
    })

    it('replays a call that never ran as not run', () => {
      const part = (status: string) => ({ type: 'tool_call', toolName: `t_${status}`, toolCallId: status, status })
      const messages = [{
        messageType: 'bot_response',
        content: 'Waiting for your approval to run create_issue on Jira.',
        parts: [part('completed'), part('failed'), part('blocked'), part('awaiting_approval')],
      }]
      const [turn] = formatPreviousConversations(messages as any, NO_RECORD_OPTIONS) as any[]
      expect(turn.tool_results.map((r: any) => r.status)).to.deep.equal(['success', 'error', 'error', 'error'])
    })
  })

  // -----------------------------------------------------------------------
  // getPaginationParams
  // -----------------------------------------------------------------------
  describe('getPaginationParams', () => {
    it('should parse valid page and limit', () => {
      const req = createMockRequest({ query: { page: '2', limit: '10' } })
      const result = getPaginationParams(req)
      expect(result.page).to.equal(2)
      expect(result.limit).to.equal(10)
      expect(result.skip).to.equal(10)
    })

    it('should use defaults when no query params', () => {
      const req = createMockRequest({ query: {} })
      const result = getPaginationParams(req)
      expect(result.page).to.equal(1)
      expect(result.limit).to.equal(20)
      expect(result.skip).to.equal(0)
    })

    it('should return safe defaults when XSS detected in page', () => {
      const req = createMockRequest({ query: { page: '<script>alert(1)</script>', limit: '10' } })
      const result = getPaginationParams(req)
      expect(result.page).to.equal(1)
      expect(result.limit).to.equal(20)
    })

    it('should return safe defaults when invalid page', () => {
      const req = createMockRequest({ query: { page: 'abc', limit: '10' } })
      const result = getPaginationParams(req)
      expect(result.page).to.equal(1)
    })
  })

  // -----------------------------------------------------------------------
  // buildSortOptions
  // -----------------------------------------------------------------------
  describe('buildSortOptions', () => {
    it('should use default sort field when invalid field provided', () => {
      const req = createMockRequest({ query: { sortBy: 'invalidField' } })
      const result = buildSortOptions(req)
      expect(result).to.have.property('lastActivityAt')
    })

    it('should use specified sort field when valid', () => {
      const req = createMockRequest({ query: { sortBy: 'createdAt' } })
      const result = buildSortOptions(req)
      expect(result).to.have.property('createdAt')
    })

    it('should set ascending order when asc specified', () => {
      const req = createMockRequest({ query: { sortBy: 'title', sortOrder: 'asc' } })
      const result = buildSortOptions(req)
      expect(result.title).to.equal(1)
    })

    it('should default to descending order', () => {
      const req = createMockRequest({ query: { sortBy: 'createdAt' } })
      const result = buildSortOptions(req)
      expect(result.createdAt).to.equal(-1)
    })

    it('should always include _id as secondary sort', () => {
      const req = createMockRequest({ query: {} })
      const result = buildSortOptions(req)
      expect(result._id).to.equal(-1)
    })
  })

  // -----------------------------------------------------------------------
  // buildPaginationMetadata
  // -----------------------------------------------------------------------
  describe('buildPaginationMetadata', () => {
    it('should calculate correct metadata for first page', () => {
      const result = buildPaginationMetadata(50, 1, 20)
      expect(result.page).to.equal(1)
      expect(result.limit).to.equal(20)
      expect(result.totalCount).to.equal(50)
      expect(result.totalPages).to.equal(3)
      expect(result.hasNextPage).to.be.true
      expect(result.hasPrevPage).to.be.false
    })

    it('should calculate correct metadata for last page', () => {
      const result = buildPaginationMetadata(50, 3, 20)
      expect(result.hasNextPage).to.be.false
      expect(result.hasPrevPage).to.be.true
    })

    it('should handle zero total count', () => {
      const result = buildPaginationMetadata(0, 1, 20)
      expect(result.totalPages).to.equal(0)
      expect(result.hasNextPage).to.be.false
    })

    it('should handle single page result', () => {
      const result = buildPaginationMetadata(5, 1, 20)
      expect(result.totalPages).to.equal(1)
      expect(result.hasNextPage).to.be.false
      expect(result.hasPrevPage).to.be.false
    })
  })

  // -----------------------------------------------------------------------
  // addComputedFields
  // -----------------------------------------------------------------------
  describe('addComputedFields', () => {
    it('should set isOwner true for initiator', () => {
      const conversation = {
        initiator: new mongoose.Types.ObjectId(VALID_OID),
        sharedWith: [],
      }
      const result = addComputedFields(conversation as any, VALID_OID)
      expect(result.isOwner).to.be.true
    })

    it('should set isOwner false for non-initiator', () => {
      const conversation = {
        initiator: new mongoose.Types.ObjectId(),
        sharedWith: [],
      }
      const result = addComputedFields(conversation as any, VALID_OID)
      expect(result.isOwner).to.be.false
    })

    it('should use accessLevel from sharedWith when found', () => {
      const conversation = {
        initiator: new mongoose.Types.ObjectId(),
        sharedWith: [
          { userId: new mongoose.Types.ObjectId(VALID_OID), accessLevel: 'write' },
        ],
      }
      const result = addComputedFields(conversation as any, VALID_OID)
      expect(result.accessLevel).to.equal('write')
    })

    it('should default accessLevel to read', () => {
      const conversation = {
        initiator: new mongoose.Types.ObjectId(),
        sharedWith: [],
      }
      const result = addComputedFields(conversation as any, VALID_OID)
      expect(result.accessLevel).to.equal('read')
    })
  })

  // -----------------------------------------------------------------------
  // buildFilter
  // -----------------------------------------------------------------------
  describe('buildFilter', () => {
    it('should build basic filter with orgId and userId', () => {
      const req = createMockRequest()
      const result = buildFilter(req, VALID_OID2, VALID_OID)
      expect(result.isDeleted).to.be.false
      expect(result.isArchived).to.be.false
      // Owner OR (org-shared AND explicitly shared with this user)
      expect(result.$or).to.have.lengthOf(2)
    })

    it('should include _id when id is provided', () => {
      const req = createMockRequest()
      const id = new mongoose.Types.ObjectId().toString()
      const result = buildFilter(req, VALID_OID2, VALID_OID, id)
      expect(result._id).to.exist
    })

    it('should add search filter when search query provided', () => {
      const req = createMockRequest({ query: { search: 'test query' } })
      const result = buildFilter(req, VALID_OID2, VALID_OID)
      expect(result.$and).to.exist
      // Title-only match when no contentMatchIds is supplied.
      expect(result.$and[0].$or).to.have.lengthOf(1)
    })

    it('should throw when search is too long', () => {
      const longSearch = 'a'.repeat(1001)
      const req = createMockRequest({ query: { search: longSearch } })
      expect(() => buildFilter(req, VALID_OID2, VALID_OID)).to.throw(BadRequestError)
    })

    it('should throw when search is an array', () => {
      const req = createMockRequest({ query: { search: ['a', 'b'] } })
      expect(() => buildFilter(req, VALID_OID2, VALID_OID)).to.throw(BadRequestError)
    })

    it('should throw when search is not a string', () => {
      const req = createMockRequest({ query: { search: 123 } })
      expect(() => buildFilter(req, VALID_OID2, VALID_OID)).to.throw(BadRequestError)
    })

    it('should add date range filter with startDate', () => {
      const req = createMockRequest({ query: { startDate: '2024-01-01' } })
      const result = buildFilter(req, VALID_OID2, VALID_OID)
      expect(result.createdAt).to.exist
      expect(result.createdAt.$gte).to.be.instanceOf(Date)
    })

    it('should add date range filter with endDate', () => {
      const req = createMockRequest({ query: { endDate: '2024-12-31' } })
      const result = buildFilter(req, VALID_OID2, VALID_OID)
      expect(result.createdAt.$lte).to.be.instanceOf(Date)
    })

    it('should throw for invalid startDate', () => {
      const req = createMockRequest({ query: { startDate: 'not-a-date' } })
      expect(() => buildFilter(req, VALID_OID2, VALID_OID)).to.throw(BadRequestError)
    })

    it('should throw for invalid endDate', () => {
      const req = createMockRequest({ query: { endDate: 'not-a-date' } })
      expect(() => buildFilter(req, VALID_OID2, VALID_OID)).to.throw(BadRequestError)
    })

    it('should add shared filter when shared=true', () => {
      const req = createMockRequest({ query: { shared: 'true' } })
      const result = buildFilter(req, VALID_OID2, VALID_OID)
      expect(result.isShared).to.be.true
    })

    it('should add shared filter when shared=false', () => {
      const req = createMockRequest({ query: { shared: 'false' } })
      const result = buildFilter(req, VALID_OID2, VALID_OID)
      expect(result.isShared).to.be.false
    })

    it('should escape regex special characters in search', () => {
      const req = createMockRequest({ query: { search: 'test.query+more' } })
      const result = buildFilter(req, VALID_OID2, VALID_OID)
      const regex = result.$and[0].$or[0].title.$regex
      expect(regex).to.include('\\.')
      expect(regex).to.include('\\+')
    })

    it('should use share-only $or branch when owned=false and shared=true', () => {
      const req = createMockRequest()
      const result = buildFilter(req, VALID_OID2, VALID_OID, undefined, false, true)
      expect(result.$or).to.have.lengthOf(1)
      expect(result.$or[0].$and[0]).to.deep.include({ isShared: true })
    })
  })

  // -----------------------------------------------------------------------
  // buildFiltersMetadata
  // -----------------------------------------------------------------------
  describe('buildFiltersMetadata', () => {
    it('should track applied filters', () => {
      const query = { search: 'test', shared: 'true', page: '1', limit: '20' }
      const result = buildFiltersMetadata({}, query)
      expect(result.applied.filters).to.include('search')
      expect(result.applied.filters).to.include('shared')
    })

    it('should include date range when createdAt filter applied', () => {
      const appliedFilters = {
        createdAt: {
          $gte: new Date('2024-01-01'),
          $lte: new Date('2024-12-31'),
        },
      }
      const result = buildFiltersMetadata(appliedFilters, {})
      expect(result.applied.filters).to.include('dateRange')
    })

    it('should throw for invalid pagination params', () => {
      expect(() => buildFiltersMetadata({}, { page: 'abc' })).to.throw(BadRequestError)
    })

    it('should handle tags, minMessages, sortBy, sortOrder, messageType', () => {
      const query = {
        tags: 'tag1',
        minMessages: '5',
        sortBy: 'createdAt',
        sortOrder: 'asc',
        messageType: 'user_query',
        startDate: '2024-01-01',
        endDate: '2024-12-31',
      }
      const result = buildFiltersMetadata({}, query)
      expect(result.applied.filters).to.include('tags')
      expect(result.applied.filters).to.include('minMessages')
      expect(result.applied.filters).to.include('sortBy')
      expect(result.applied.filters).to.include('sortOrder')
      expect(result.applied.filters).to.include('messageType')
      expect(result.applied.filters).to.include('startDate')
      expect(result.applied.filters).to.include('endDate')
    })

    it('should sanitize string values in available filters', () => {
      const result = buildFiltersMetadata({}, { shared: 'true', search: 'test', sortBy: 'createdAt', sortOrder: 'desc', startDate: '2024-01-01', endDate: '2024-12-31', tags: 'tag1', messageType: 'user_query' })
      expect(result.available.shared.current).to.equal('true')
    })

    it('should handle sort options parameter', () => {
      const result = buildFiltersMetadata({}, {}, { field: 'createdAt', direction: 1 })
      expect(result.available.sortingMessages.sortOrder.current).to.equal('asc')
    })

    it('should default sortingMessages to desc when direction is -1', () => {
      const result = buildFiltersMetadata({}, {}, { field: 'content', direction: -1 })
      expect(result.available.sortingMessages.sortOrder.current).to.equal('desc')
    })

    it('should handle non-string shared value', () => {
      const result = buildFiltersMetadata({}, { shared: true as any })
      expect(result.available.shared.current).to.equal(true)
    })

    it('should handle non-string search value', () => {
      const result = buildFiltersMetadata({}, { search: 123 as any })
      expect(result.available.search.current).to.equal(123)
    })

    it('should handle non-string tags value', () => {
      const result = buildFiltersMetadata({}, { tags: ['tag1'] as any })
      expect(result.available.tags.current).to.deep.equal(['tag1'])
    })

    it('should not add filter when value is empty string', () => {
      const result = buildFiltersMetadata({}, { search: '' })
      expect(result.applied.filters).to.not.include('search')
    })

    it('should not add filter when value is null', () => {
      const result = buildFiltersMetadata({}, { search: null })
      expect(result.applied.filters).to.not.include('search')
    })

    it('should not add filter when value is undefined', () => {
      const result = buildFiltersMetadata({}, { search: undefined })
      expect(result.applied.filters).to.not.include('search')
    })

    it('should handle createdAt with only $gte', () => {
      const result = buildFiltersMetadata(
        { createdAt: { $gte: new Date('2024-01-01') } },
        {},
      )
      expect(result.applied.filters).to.include('dateRange')
      expect(result.applied.values.dateRange.start).to.be.a('string')
      expect(result.applied.values.dateRange.end).to.be.undefined
    })

    it('should include page and limit in filters when valid', () => {
      const result = buildFiltersMetadata({}, { page: '2', limit: '50' })
      expect(result.applied.filters).to.include('page')
      expect(result.applied.filters).to.include('limit')
      expect(result.applied.values.page).to.equal(2)
      expect(result.applied.values.limit).to.equal(50)
    })
  })

  // -----------------------------------------------------------------------
  // buildUserQueryMessage
  // -----------------------------------------------------------------------
  describe('buildUserQueryMessage', () => {
    it('should create proper message structure', () => {
      const result = buildUserQueryMessage('test query')
      expect(result.messageType).to.equal('user_query')
      expect(result.content).to.equal('test query')
      expect(result.contentFormat).to.equal('MARKDOWN')
      expect(result.createdAt).to.be.instanceOf(Date)
      expect(result.updatedAt).to.be.instanceOf(Date)
    })

    it('should include modelInfo.chatMode when provided', () => {
      const result = buildUserQueryMessage('test query', undefined, 'deep')
      expect(result.modelInfo).to.deep.equal({ chatMode: 'deep' })
    })
  })

  // -----------------------------------------------------------------------
  // buildAIFailureResponseMessage
  // -----------------------------------------------------------------------
  describe('buildAIFailureResponseMessage', () => {
    it('should create error message', () => {
      const result = buildAIFailureResponseMessage()
      expect(result.messageType).to.equal('error')
      expect(result.content).to.include('Error')
    })

    it('should use explicit content when provided', () => {
      const result = buildAIFailureResponseMessage('toolset misconfigured')
      expect(result.content).to.equal('toolset misconfigured')
    })
  })

  // -----------------------------------------------------------------------
  // buildSortOptions - additional
  // -----------------------------------------------------------------------
  describe('buildSortOptions - additional', () => {
    it('should use lastActivityAt for unknown sort field', () => {
      const req = createMockRequest({ query: { sortBy: 'unknown_field', sortOrder: 'desc' } })
      const result = buildSortOptions(req)
      expect(result).to.have.property('lastActivityAt')
    })

    it('should handle title sort field', () => {
      const req = createMockRequest({ query: { sortBy: 'title', sortOrder: 'desc' } })
      const result = buildSortOptions(req)
      expect(result).to.have.property('title')
      expect(result.title).to.equal(-1)
    })
  })

  // -----------------------------------------------------------------------
  // buildFilter - additional edge cases
  // -----------------------------------------------------------------------
  describe('buildFilter - additional', () => {
    it('should handle both startDate and endDate together', () => {
      const req = createMockRequest({
        query: { startDate: '2024-01-01', endDate: '2024-12-31' },
      })
      const result = buildFilter(req, VALID_OID2, VALID_OID)
      expect(result.createdAt.$gte).to.be.instanceOf(Date)
      expect(result.createdAt.$lte).to.be.instanceOf(Date)
    })

    it('should handle XSS-safe search terms', () => {
      const req = createMockRequest({ query: { search: 'normal search' } })
      const result = buildFilter(req, VALID_OID2, VALID_OID)
      expect(result.$and).to.exist
    })
  })

  // -----------------------------------------------------------------------
  // buildFilter - project access branch
  // -----------------------------------------------------------------------
  describe('buildFilter - project access', () => {
    it('does not add a project $or branch when accessibleProjectIds is omitted', () => {
      const req = createMockRequest({ query: {} })
      const result = buildFilter(req, VALID_OID2, VALID_OID, undefined, true, true)
      expect(result.$or.some((clause: any) => 'projectId' in clause)).to.equal(false)
    })

    it('does not add a project $or branch when accessibleProjectIds is empty', () => {
      const req = createMockRequest({ query: {} })
      const result = buildFilter(req, VALID_OID2, VALID_OID, undefined, true, true, undefined, [])
      expect(result.$or.some((clause: any) => 'projectId' in clause)).to.equal(false)
    })

    it('adds a projectId $in / projectVisibility:project branch when accessibleProjectIds is non-empty', () => {
      const projectId = new mongoose.Types.ObjectId()
      const req = createMockRequest({ query: {} })
      const result = buildFilter(req, VALID_OID2, VALID_OID, undefined, true, true, undefined, [projectId])
      const branch = result.$or.find((clause: any) => 'projectId' in clause)
      expect(branch).to.exist
      expect(branch.projectId.$in).to.deep.equal([projectId])
      expect(branch.projectVisibility).to.equal('project')
    })

    it('omits the project branch entirely when shared=false, even with accessibleProjectIds', () => {
      const projectId = new mongoose.Types.ObjectId()
      const req = createMockRequest({ query: {} })
      const result = buildFilter(req, VALID_OID2, VALID_OID, undefined, true, false, undefined, [projectId])
      expect(result.$or.some((clause: any) => 'projectId' in clause)).to.equal(false)
    })

    it('applies ?projectId=<id> as an exact filter', () => {
      const projectId = new mongoose.Types.ObjectId().toString()
      const req = createMockRequest({ query: { projectId } })
      const result = buildFilter(req, VALID_OID2, VALID_OID)
      expect(result.projectId.toString()).to.equal(projectId)
    })

    it('applies ?projectId=unassigned as an $exists:false filter', () => {
      const req = createMockRequest({ query: { projectId: 'unassigned' } })
      const result = buildFilter(req, VALID_OID2, VALID_OID)
      expect(result.projectId).to.deep.equal({ $exists: false })
    })

    it('silently ignores a malformed ?projectId= value', () => {
      const req = createMockRequest({ query: { projectId: 'not-an-object-id' } })
      const result = buildFilter(req, VALID_OID2, VALID_OID)
      expect(result.projectId).to.be.undefined
    })
  })

  // -----------------------------------------------------------------------
  // sortMessages
  // -----------------------------------------------------------------------
  describe('sortMessages', () => {
    it('keeps the stored order for createdAt', () => {
      const messages = [
        { createdAt: new Date('2024-02-01'), content: 'b' },
        { createdAt: new Date('2024-01-01'), content: 'a' },
      ]
      const result = sortMessages(messages as any, { field: 'createdAt' })
      expect(result[0]!.content).to.equal('b')
      expect(result[1]!.content).to.equal('a')
    })

    it('should handle null createdAt gracefully', () => {
      const messages = [
        { createdAt: null, content: 'b' },
        { createdAt: new Date('2024-01-01'), content: 'a' },
      ]
      const result = sortMessages(messages as any, { field: 'createdAt' })
      // null getTime falls back to 0
      expect(result[0]!.content).to.equal('b')
    })

    it('should sort by string fields like content', () => {
      const messages = [
        { content: 'zebra', createdAt: new Date() },
        { content: 'alpha', createdAt: new Date() },
      ]
      const result = sortMessages(messages as any, { field: 'content' as any })
      expect(result[0]!.content).to.equal('alpha')
      expect(result[1]!.content).to.equal('zebra')
    })

    it('should handle equal string values', () => {
      const messages = [
        { content: 'same', createdAt: new Date() },
        { content: 'same', createdAt: new Date() },
      ]
      const result = sortMessages(messages as any, { field: 'content' as any })
      expect(result).to.have.lengthOf(2)
    })

    it('should sort by messageType field', () => {
      const messages = [
        { messageType: 'user_query', createdAt: new Date() },
        { messageType: 'bot_response', createdAt: new Date() },
      ]
      const result = sortMessages(messages as any, { field: 'messageType' as any })
      expect(result[0]!.messageType).to.equal('bot_response')
    })
  })

  // -----------------------------------------------------------------------
  // buildMessageFilter
  // -----------------------------------------------------------------------
  describe('buildMessageFilter', () => {
    it('should return empty filter when no query params', () => {
      const req = createMockRequest({ query: {} })
      const result = buildMessageFilter(req)
      expect(Object.keys(result)).to.have.lengthOf(0)
    })

    it('should add startDate filter', () => {
      const req = createMockRequest({ query: { startDate: '2024-01-01' } })
      const result = buildMessageFilter(req)
      expect(result['messages.createdAt'].$gte).to.be.instanceOf(Date)
    })

    it('should add endDate filter', () => {
      const req = createMockRequest({ query: { endDate: '2024-12-31' } })
      const result = buildMessageFilter(req)
      expect(result['messages.createdAt'].$lte).to.be.instanceOf(Date)
    })

    it('should add both startDate and endDate', () => {
      const req = createMockRequest({ query: { startDate: '2024-01-01', endDate: '2024-12-31' } })
      const result = buildMessageFilter(req)
      expect(result['messages.createdAt'].$gte).to.exist
      expect(result['messages.createdAt'].$lte).to.exist
    })

    it('should throw for invalid startDate format', () => {
      const req = createMockRequest({ query: { startDate: 'not-a-date' } })
      expect(() => buildMessageFilter(req)).to.throw(BadRequestError)
    })

    it('should throw for invalid endDate format', () => {
      const req = createMockRequest({ query: { endDate: 'not-a-date' } })
      expect(() => buildMessageFilter(req)).to.throw(BadRequestError)
    })

    it('should add messageType filter for valid type', () => {
      const req = createMockRequest({ query: { messageType: 'bot_response' } })
      const result = buildMessageFilter(req)
      expect(result['messages.messageType']).to.equal('bot_response')
    })

    it('should throw for invalid messageType', () => {
      const req = createMockRequest({ query: { messageType: 'invalid_type' } })
      expect(() => buildMessageFilter(req)).to.throw(BadRequestError)
    })

    it('should accept all valid message types', () => {
      const validTypes = ['user_query', 'bot_response', 'error', 'feedback', 'system', 'tool_call']
      for (const type of validTypes) {
        const req = createMockRequest({ query: { messageType: type } })
        const result = buildMessageFilter(req)
        expect(result['messages.messageType']).to.equal(type)
      }
    })
  })

  // -----------------------------------------------------------------------
  // buildMessageSortOptions
  // -----------------------------------------------------------------------
  describe('buildMessageSortOptions', () => {
    it('should return default sort options', () => {
      const result = buildMessageSortOptions()
      expect(result.field).to.equal('createdAt')
      expect(result.direction).to.equal(-1)
    })

    it('should accept asc sort order', () => {
      const result = buildMessageSortOptions('createdAt', 'asc')
      expect(result.direction).to.equal(1)
    })

    it('should accept desc sort order', () => {
      const result = buildMessageSortOptions('createdAt', 'desc')
      expect(result.direction).to.equal(-1)
    })

    it('should throw for invalid sort field', () => {
      expect(() => buildMessageSortOptions('invalidField')).to.throw(BadRequestError)
    })

    it('should accept messageType as sort field', () => {
      const result = buildMessageSortOptions('messageType', 'asc')
      expect(result.field).to.equal('messageType')
    })

    it('should accept content as sort field', () => {
      const result = buildMessageSortOptions('content', 'desc')
      expect(result.field).to.equal('content')
    })

    it('should handle case-insensitive asc', () => {
      const result = buildMessageSortOptions('createdAt', 'ASC')
      expect(result.direction).to.equal(1)
    })
  })

  // -----------------------------------------------------------------------
  // buildConversationResponse
  // -----------------------------------------------------------------------
  describe('buildConversationResponse', () => {
    it('should build complete response with messages and citations', () => {
      const citationId = new mongoose.Types.ObjectId()
      const conversation = {
        _id: new mongoose.Types.ObjectId(),
        title: 'Test',
        initiator: new mongoose.Types.ObjectId(VALID_OID),
        createdAt: new Date(),
        isShared: false,
        sharedWith: [],
        status: 'complete',
        failReason: undefined,
        modelInfo: {},
      }
      const messages = [
        {
          messageType: 'user_query',
          content: 'Hello',
          citations: [],
        },
        {
          messageType: 'bot_response',
          content: 'Hi there',
          citations: [{ citationId: { _id: citationId } }],
        },
      ]
      const pagination = {
        page: 1,
        limit: 20,
        skip: 0,
        totalMessages: 2,
        hasNextPage: false,
        hasPrevPage: false,
      }
      const result = buildConversationResponse(conversation as any, VALID_OID, pagination, messages as any)
      expect(result.title).to.equal('Test')
      expect(result.messages).to.have.lengthOf(2)
      expect(result.access.isOwner).to.be.true
    })

    it('should pass through projectId and projectVisibility when the session is linked to a project', () => {
      const projectId = new mongoose.Types.ObjectId()
      const conversation = {
        _id: new mongoose.Types.ObjectId(),
        title: 'Project chat',
        initiator: new mongoose.Types.ObjectId(VALID_OID),
        createdAt: new Date(),
        isShared: false,
        sharedWith: [],
        status: 'complete',
        failReason: undefined,
        modelInfo: {},
        projectId,
        projectVisibility: 'project',
      }
      const pagination = {
        page: 1,
        limit: 20,
        skip: 0,
        totalMessages: 0,
        hasNextPage: false,
        hasPrevPage: false,
      }
      const result = buildConversationResponse(conversation as any, VALID_OID, pagination, [])
      expect(result.projectId).to.equal(projectId)
      expect(result.projectVisibility).to.equal('project')
    })

    it('should leave projectId/projectVisibility undefined for a plain (non-project) session', () => {
      const conversation = {
        _id: new mongoose.Types.ObjectId(),
        title: 'Plain chat',
        initiator: new mongoose.Types.ObjectId(VALID_OID),
        createdAt: new Date(),
        isShared: false,
        sharedWith: [],
        status: 'complete',
        failReason: undefined,
        modelInfo: {},
      }
      const pagination = {
        page: 1,
        limit: 20,
        skip: 0,
        totalMessages: 0,
        hasNextPage: false,
        hasPrevPage: false,
      }
      const result = buildConversationResponse(conversation as any, VALID_OID, pagination, [])
      expect(result.projectId).to.be.undefined
      expect(result.projectVisibility).to.be.undefined
    })

    it('should set isOwner false for non-initiator', () => {
      const conversation = {
        _id: new mongoose.Types.ObjectId(),
        title: 'Test',
        initiator: new mongoose.Types.ObjectId(),
        createdAt: new Date(),
        isShared: true,
        sharedWith: [{ userId: new mongoose.Types.ObjectId(VALID_OID), accessLevel: 'write' }],
        status: 'complete',
        modelInfo: {},
      }
      const pagination = { page: 1, limit: 20, skip: 0, totalMessages: 0, hasNextPage: false, hasPrevPage: false }
      const result = buildConversationResponse(conversation as any, VALID_OID, pagination, [])
      expect(result.access.isOwner).to.be.false
      expect(result.access.accessLevel).to.equal('write')
    })

    it('should calculate hasNextPage when skip > 0', () => {
      const conversation = {
        _id: new mongoose.Types.ObjectId(),
        title: 'Test',
        initiator: new mongoose.Types.ObjectId(VALID_OID),
        createdAt: new Date(),
        isShared: false,
        sharedWith: [],
        status: 'complete',
        modelInfo: {},
      }
      const pagination = { page: 2, limit: 10, skip: 10, totalMessages: 25, hasNextPage: true, hasPrevPage: true }
      const messages = Array(10).fill({ messageType: 'user_query', content: 'test', citations: [] })
      const result = buildConversationResponse(conversation as any, VALID_OID, pagination, messages as any)
      expect(result.pagination.hasNextPage).to.be.true
      expect(result.pagination.hasPrevPage).to.be.true
    })

    it('should handle messages with null citations', () => {
      const conversation = {
        _id: new mongoose.Types.ObjectId(),
        title: 'Test',
        initiator: new mongoose.Types.ObjectId(VALID_OID),
        createdAt: new Date(),
        isShared: false,
        sharedWith: [],
        status: 'complete',
        modelInfo: {},
      }
      const messages = [
        { messageType: 'user_query', content: 'Hello', citations: null },
      ]
      const pagination = { page: 1, limit: 20, skip: 0, totalMessages: 1, hasNextPage: false, hasPrevPage: false }
      const result = buildConversationResponse(conversation as any, VALID_OID, pagination, messages as any)
      expect(result.messages[0]!.citations).to.deep.equal([])
    })

    it('should default accessLevel to read when user not in sharedWith', () => {
      const conversation = {
        _id: new mongoose.Types.ObjectId(),
        title: 'Test',
        initiator: new mongoose.Types.ObjectId(),
        createdAt: new Date(),
        isShared: false,
        sharedWith: [],
        status: 'complete',
        modelInfo: {},
      }
      const pagination = { page: 1, limit: 20, skip: 0, totalMessages: 0, hasNextPage: false, hasPrevPage: false }
      const result = buildConversationResponse(conversation as any, VALID_OID, pagination, [])
      expect(result.access.accessLevel).to.equal('read')
    })
  })

  // -----------------------------------------------------------------------
  // initializeSSEResponse
  // -----------------------------------------------------------------------
  describe('initializeSSEResponse', () => {
    it('should set SSE headers and write connected event', () => {
      const res = createMockResponse()
      initializeSSEResponse(res)
      expect(res.writeHead.calledOnce).to.be.true
      expect(res.writeHead.firstCall.args[0]).to.equal(200)
      expect(res.write.calledOnce).to.be.true
      const written = res.write.firstCall.args[0]
      expect(written).to.include('connected')
    })

    it('should call flush when available', () => {
      const res = createMockResponse()
      res.flush = sinon.stub()
      initializeSSEResponse(res)
      expect(res.flush.calledOnce).to.be.true
    })

    it('should not fail when flush is not available', () => {
      const res = createMockResponse()
      delete res.flush
      expect(() => initializeSSEResponse(res)).to.not.throw()
    })
  })

  // -----------------------------------------------------------------------
  // sendSSEErrorEvent
  // -----------------------------------------------------------------------
  describe('sendSSEErrorEvent', () => {
    it('should write error event with message only', async () => {
      const res = createMockResponse()
      await sendSSEErrorEvent(res, 'Something failed')
      expect(res.write.calledOnce).to.be.true
      const written = res.write.firstCall.args[0]
      expect(written).to.include('error')
      expect(written).to.include('Something failed')
    })

    it('omits details from the payload even when provided', async () => {
      const res = createMockResponse()
      await sendSSEErrorEvent(res, 'Error', 'Detail info')
      const written = res.write.firstCall.args[0]
      expect(written).not.to.include('Detail info')
    })

    it('should include conversation when provided', async () => {
      const res = createMockResponse()
      const conversation = { _id: 'conv-1', title: 'Test' }
      await sendSSEErrorEvent(res, 'Error', undefined, conversation)
      const written = res.write.firstCall.args[0]
      expect(written).to.include('conv-1')
    })

    it('should omit details when not provided', async () => {
      const res = createMockResponse()
      await sendSSEErrorEvent(res, 'Error only')
      const data = JSON.parse(res.write.firstCall.args[0].split('data: ')[1].replace('\n\n', ''))
      expect(data).to.not.have.property('details')
    })

    it('should omit conversation when not provided', async () => {
      const res = createMockResponse()
      await sendSSEErrorEvent(res, 'Error only')
      const data = JSON.parse(res.write.firstCall.args[0].split('data: ')[1].replace('\n\n', ''))
      expect(data).to.not.have.property('conversation')
    })
  })

  // -----------------------------------------------------------------------
  // sendSSECompleteEvent
  // -----------------------------------------------------------------------
  describe('sendSSECompleteEvent', () => {
    it('should write complete event with conversation data', () => {
      const res = createMockResponse()
      const conv = { _id: 'c1', title: 'Test' }
      sendSSECompleteEvent(res, conv, 5, 'req-1', Date.now() - 100)
      expect(res.write.calledOnce).to.be.true
      const written = res.write.firstCall.args[0]
      expect(written).to.include('complete')
      expect(written).to.include('c1')
    })

    it('should include recordsUsed in payload', () => {
      const res = createMockResponse()
      sendSSECompleteEvent(res, {}, 10, 'req-2', Date.now())
      const written = res.write.firstCall.args[0]
      const data = JSON.parse(written.split('data: ')[1].replace('\n\n', ''))
      expect(data.recordsUsed).to.equal(10)
      expect(data.meta.recordsUsed).to.equal(10)
    })
  })

  // -----------------------------------------------------------------------
  // buildAgentConversationSortOptions
  // -----------------------------------------------------------------------
  describe('buildAgentConversationSortOptions', () => {
    it('should use default lastActivityAt desc', () => {
      const req = createMockRequest({ query: {} })
      const result = buildAgentConversationSortOptions(req)
      expect(result.lastActivityAt).to.equal(-1)
    })

    it('should use custom sortBy and sortOrder', () => {
      const req = createMockRequest({ query: { sortBy: 'createdAt', sortOrder: 'asc' } })
      const result = buildAgentConversationSortOptions(req)
      expect(result.createdAt).to.equal(1)
    })

    it('should default to desc for non-asc order', () => {
      const req = createMockRequest({ query: { sortBy: 'title', sortOrder: 'desc' } })
      const result = buildAgentConversationSortOptions(req)
      expect(result.title).to.equal(-1)
    })
  })

  // -----------------------------------------------------------------------
  // addErrorToConversation
  // -----------------------------------------------------------------------
  describe('addErrorToConversation', () => {
    it('should initialize conversationErrors if undefined', () => {
      const conv: any = {}
      addErrorToConversation(conv, 'Test error')
      expect(conv.conversationErrors).to.have.lengthOf(1)
      expect(conv.conversationErrors[0].message).to.equal('Test error')
    })

    it('should append to existing conversationErrors', () => {
      const conv: any = { conversationErrors: [{ message: 'first' }] }
      addErrorToConversation(conv, 'second error')
      expect(conv.conversationErrors).to.have.lengthOf(2)
    })

    it('should use default errorType when not provided', () => {
      const conv: any = {}
      addErrorToConversation(conv, 'Error msg')
      expect(conv.conversationErrors[0].errorType).to.equal('unknown_error')
    })

    it('should use provided errorType', () => {
      const conv: any = {}
      addErrorToConversation(conv, 'Error msg', 'stream_error')
      expect(conv.conversationErrors[0].errorType).to.equal('stream_error')
    })

    it('should include messageId when provided', () => {
      const conv: any = {}
      const msgId = new mongoose.Types.ObjectId()
      addErrorToConversation(conv, 'Error', 'test', msgId)
      expect(conv.conversationErrors[0].messageId).to.equal(msgId)
    })

    it('should keep a given stack out of the stored error', () => {
      const conv: any = {}
      addErrorToConversation(conv, 'Error', 'test', undefined, 'stack trace')
      expect(conv.conversationErrors[0].stack).to.equal(undefined)
    })

    it('should include metadata when provided', () => {
      const conv: any = {}
      const meta = new Map([['key', 'value']])
      addErrorToConversation(conv, 'Error', 'test', undefined, undefined, meta)
      expect(conv.conversationErrors[0].metadata.get('key')).to.equal('value')
      expect(conv.conversationErrors[0].metadata.get('type')).to.equal('RUN_ERROR')
      expect(conv.conversationErrors[0].metadata.get('code')).to.equal('test')
    })

    it('should set timestamp', () => {
      const conv: any = {}
      addErrorToConversation(conv, 'Error')
      expect(conv.conversationErrors[0].timestamp).to.be.instanceOf(Date)
    })
  })
  describe('attachPopulatedCitations', () => {
    const withMongooseConnected = (state: number) => {
      Object.defineProperty(mongoose.connection, 'readyState', {
        configurable: true,
        get: () => state,
      })
    }
    afterEach(() => {
      try {
        delete (mongoose.connection as any).readyState
      } catch {
        // ignore
      }
    })

    it('should populate citationData for ALL messages when DB is connected', async () => {
      const oldCitationId = new mongoose.Types.ObjectId()
      const newCitationId = new mongoose.Types.ObjectId()
      const conversationId = new mongoose.Types.ObjectId()
      const populatedMessages = [
        {
          messageType: 'bot_response',
          content: 'Old answer',
          citations: [
            {
              citationId: {
                _id: oldCitationId,
                content: 'Old chunk',
                chunkIndex: 0,
                citationType: 'document',
                metadata: { recordId: 'old-rec' },
              },
            },
          ],
        },
        {
          messageType: 'bot_response',
          content: 'New answer',
          citations: [
            {
              citationId: {
                _id: newCitationId,
                content: 'New chunk',
                chunkIndex: 0,
                citationType: 'document',
                metadata: { recordId: 'new-rec' },
              },
            },
          ],
        },
      ]
      const { chain } = stubGetMessagesChain(populatedMessages)
      withMongooseConnected(1)

      const result: any = await attachPopulatedCitations(
        { _id: conversationId, title: 't' },
        [],
        [{ _id: newCitationId, content: 'New chunk' } as any],
        null,
      )

      expect(chain.populate.calledOnce).to.be.true
      expect(result.messages).to.have.lengthOf(2)
      expect(result.messages[0].citations[0].citationData.content).to.equal('Old chunk')
      expect(result.messages[1].citations[0].citationData.content).to.equal('New chunk')
      expect(result).to.not.have.property('sessionType')
      expect(result).to.not.have.property('nextSeq')
    })

    it('should fall back to fallbackCitations when DB is not connected', async () => {
      const newCitationId = new mongoose.Types.ObjectId()
      const unknownCitationId = new mongoose.Types.ObjectId()
      withMongooseConnected(0)
      const findStub = sinon.stub(ChatSessionMessage, 'find')

      const fallbackMessages = [
        {
          messageType: 'bot_response',
          citations: [
            { citationId: newCitationId },
            { citationId: unknownCitationId },
          ],
        },
      ]

      const result: any = await attachPopulatedCitations(
        { _id: new mongoose.Types.ObjectId() },
        fallbackMessages,
        [{ _id: newCitationId, content: 'New chunk' } as any],
        null,
      )

      expect(findStub.called).to.be.false
      expect(result.messages[0].citations[0].citationData.content).to.equal('New chunk')
      expect(result.messages[0].citations[1].citationData).to.be.undefined
    })

    it('should fall back gracefully when the populate query throws', async () => {
      const citationId = new mongoose.Types.ObjectId()
      const conversationId = new mongoose.Types.ObjectId()
      const chain: any = {
        sort: sinon.stub().returnsThis(),
        skip: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        populate: sinon.stub().returnsThis(),
        session: sinon.stub().returnsThis(),
        lean: sinon.stub().returnsThis(),
        exec: sinon.stub().rejects(new Error('DB buffering timed out')),
      }
      sinon.stub(ChatSessionMessage, 'find').returns(chain)
      withMongooseConnected(1)

      const result: any = await attachPopulatedCitations(
        { _id: conversationId },
        [{ messageType: 'bot_response', citations: [{ citationId }] }],
        [{ _id: citationId, content: 'Fallback chunk' } as any],
        null,
      )

      expect(result.messages[0].citations[0].citationData.content).to.equal('Fallback chunk')
    })

    it('should pass the mongo session to getMessages when provided', async () => {
      const conversationId = new mongoose.Types.ObjectId()
      const { chain } = stubGetMessagesChain([])
      withMongooseConnected(1)
      const fakeSession: any = { id: 's1' }

      await attachPopulatedCitations(
        { _id: conversationId },
        [],
        [],
        new MongoTx(fakeSession),
      )

      expect(chain.session.calledOnceWithExactly(fakeSession)).to.be.true
    })
})

// ---------------------------------------------------------------------------
// AG-UI protocol negotiation — the SSE helpers stay byte-identical for every
// caller that omits `protocol` (see `isAGUI()`'s `undefined -> false`
// default), and only re-frame when a request explicitly negotiated `agui`.
// ---------------------------------------------------------------------------
describe('AG-UI Protocol', () => {
  afterEach(() => {
    sinon.restore()
  })

  describe('initializeSSEResponse', () => {
    it('should fall back to the pre-AG-UI connected event when protocol is omitted', () => {
      const res = createMockResponse()
      initializeSSEResponse(res)

      const writeArg = res.write.firstCall.args[0]
      expect(writeArg).to.include('event: connected')
    })

    it('should fall back to the pre-AG-UI connected event when protocol is legacy', () => {
      const res = createMockResponse()
      initializeSSEResponse(res, LEGACY_PROTOCOL)

      const writeArg = res.write.firstCall.args[0]
      expect(writeArg).to.include('event: connected')
    })

    it('should send CUSTOM conversation_created event in agui mode', () => {
      const res = createMockResponse()
      initializeSSEResponse(res, AGUI_PROTOCOL)

      const writeArg = res.write.firstCall.args[0]
      expect(writeArg).to.include('event: CUSTOM')
      const data = JSON.parse(writeArg.split('data: ')[1].trim())
      expect(data.type).to.equal('CUSTOM')
      expect(data.name).to.equal('conversation_created')
    })
  })

  describe('sendSSEErrorEvent', () => {
    it('should send RUN_ERROR in agui mode', async () => {
      const res = createMockResponse()
      await sendSSEErrorEvent(res, 'boom', undefined, undefined, AGUI_PROTOCOL)

      const writeArg = res.write.firstCall.args[0]
      expect(writeArg).to.include('event: RUN_ERROR')
      const data = JSON.parse(writeArg.split('data: ')[1].trim())
      expect(data.message).to.equal('boom')
      expect(data.code).to.equal('unknown_error')
    })

    it('should classify agui error as streaming_error when details are present', async () => {
      const res = createMockResponse()
      await sendSSEErrorEvent(res, 'boom', 'stack trace', undefined, AGUI_PROTOCOL)

      const data = JSON.parse(res.write.firstCall.args[0].split('data: ')[1].trim())
      expect(data.code).to.equal('streaming_error')
    })

    it('should include conversation in the agui RUN_ERROR payload when provided', async () => {
      const res = createMockResponse()
      await sendSSEErrorEvent(res, 'boom', undefined, { id: 'c1' }, AGUI_PROTOCOL)

      const data = JSON.parse(res.write.firstCall.args[0].split('data: ')[1].trim())
      expect(data.conversation).to.deep.equal({ id: 'c1' })
    })

    it('should fall back to legacy error event when protocol is omitted', async () => {
      const res = createMockResponse()
      await sendSSEErrorEvent(res, 'boom')

      expect(res.write.firstCall.args[0]).to.include('event: error')
    })
  })

  describe('sendSSECompleteEvent', () => {
    it('should send RUN_FINISHED wrapping the response payload in agui mode', () => {
      const res = createMockResponse()
      sendSSECompleteEvent(res, { id: 'c1' }, 2, 'req-1', Date.now(), AGUI_PROTOCOL)

      const writeArg = res.write.firstCall.args[0]
      expect(writeArg).to.include('event: RUN_FINISHED')
      const data = JSON.parse(writeArg.split('data: ')[1].trim())
      expect(data.type).to.equal('RUN_FINISHED')
      expect(data.result.conversation).to.deep.equal({ id: 'c1' })
      expect(data.result.recordsUsed).to.equal(2)
    })

    it('should fall back to legacy complete event when protocol is legacy', () => {
      const res = createMockResponse()
      sendSSECompleteEvent(res, { id: 'c1' }, 2, 'req-1', Date.now(), LEGACY_PROTOCOL)

      expect(res.write.firstCall.args[0]).to.include('event: complete')
    })
  })

  describe('handleRegenerationStreamData', () => {
    it('should capture RUN_FINISHED result and not forward it', () => {
      const res = createMockResponse()
      const result = { answer: 'Hello', citations: [] }
      const chunk = Buffer.from(
        `event: RUN_FINISHED\ndata: ${JSON.stringify({ type: 'RUN_FINISHED', result })}\n\n`,
      )
      let capturedData: any = null

      handleRegenerationStreamData(
        chunk, '', null, null, null, 'req-1', res, (d) => { capturedData = d }, AGUI_PROTOCOL,
      )

      expect(capturedData).to.deep.equal(result)
      expect(res.write.called).to.be.false
    })

    it('should forward, not capture, a RUN_FINISHED that has no result field', () => {
      const res = createMockResponse()
      const text = `event: RUN_FINISHED\ndata: ${JSON.stringify({ type: 'RUN_FINISHED', answer: 'direct' })}\n\n`
      const onComplete = sinon.stub()

      handleRegenerationStreamData(Buffer.from(text), '', null, null, null, 'req-1', res, onComplete, AGUI_PROTOCOL)

      expect(onComplete.called).to.be.false
      // Passed on through the relay, which keeps only a RUN_FINISHED's base fields.
      expect(res.write.calledOnceWithExactly(`event: RUN_FINISHED\ndata: ${JSON.stringify({ type: 'RUN_FINISHED' })}\n\n`)).to.be.true
    })

    it("should forward, not capture, a sub-agent's RUN_FINISHED even when it carries a result", () => {
      const res = createMockResponse()
      const text = `event: RUN_FINISHED\ndata: ${JSON.stringify({ type: 'RUN_FINISHED', runId: 'child', parentRunId: 'root', result: { answer: 'x' } })}\n\n`
      const onComplete = sinon.stub()

      handleRegenerationStreamData(Buffer.from(text), '', null, null, null, 'req-1', res, onComplete, AGUI_PROTOCOL)

      expect(onComplete.called).to.be.false
      // Passed on through the relay: the sub-agent's run ids stay, its result does not.
      expect(res.write.calledOnceWithExactly(`event: RUN_FINISHED\ndata: ${JSON.stringify({ type: 'RUN_FINISHED', runId: 'child', parentRunId: 'root' })}\n\n`)).to.be.true
    })

    it('should neither capture nor forward a RUN_FINISHED whose data fails to parse', () => {
      const res = createMockResponse()
      const chunk = Buffer.from('event: RUN_FINISHED\ndata: {invalid json}\n\n')
      const onComplete = sinon.stub()

      handleRegenerationStreamData(chunk, '', null, null, null, 'req-1', res, onComplete, AGUI_PROTOCOL)

      expect(onComplete.called).to.be.false
      expect(res.write.called).to.be.false
    })

    it('should replace the message with the error and forward RUN_ERROR', () => {
      const res = createMockResponse()
      const mockConv: any = {
        _id: 'c1',
        messages: [{ _id: 'm1' }, { _id: 'm2' }],
        conversationErrors: [],
        status: 'Inprogress',
        save: sinon.stub().resolves({}),
      }
      const chunk = Buffer.from(
        `event: RUN_ERROR\ndata: ${JSON.stringify({ type: 'RUN_ERROR', message: 'boom' })}\n\n`,
      )

      handleRegenerationStreamData(chunk, '', mockConv, 'm2', null, 'req-1', res, sinon.stub(), AGUI_PROTOCOL)

      expect(res.write.calledOnce).to.be.true
      expect(res.write.firstCall.args[0]).to.include('event: RUN_ERROR')
    })

    it('should report an ask_user_question from a CUSTOM event without saving a row', async () => {
      const res = createMockResponse()
      const mockConv: any = { _id: 'c1', orgId: 'org-1', agentKey: 'agent-1' }
      const { insertManyStub } = stubAppendMessages([{ _id: new mongoose.Types.ObjectId() }])
      const toolData = { question: 'Pick a channel', options: ['#general', '#random'] }
      const onAskUserQuestion = sinon.stub()
      const chunk = Buffer.from(
        `event: CUSTOM\ndata: ${JSON.stringify({
          type: 'CUSTOM',
          name: 'ask_user_question',
          value: { status: 'success', toolData },
        })}\n\n`,
      )

      handleRegenerationStreamData(
        chunk, '', mockConv, null, null, 'req-1', res, sinon.stub(), AGUI_PROTOCOL,
        undefined, undefined, onAskUserQuestion,
      )
      await Promise.resolve()
      await Promise.resolve()

      expect(res.write.calledOnce).to.be.true
      expect(onAskUserQuestion.firstCall.args[0]).to.deep.equal(toolData)
      expect(insertManyStub.called).to.be.false
    })

    it('should ignore CUSTOM events that are not ask_user_question', () => {
      const res = createMockResponse()
      const mockConv: any = { _id: 'c1', agentKey: 'agent-1' }
      const findByIdAndUpdateStub = sinon.stub(ChatSession, 'findOneAndUpdate').resolves({})
      const chunk = Buffer.from(
        `event: CUSTOM\ndata: ${JSON.stringify({ type: 'CUSTOM', name: 'artifact', value: {} })}\n\n`,
      )

      handleRegenerationStreamData(chunk, '', mockConv, null, null, 'req-1', res, sinon.stub(), AGUI_PROTOCOL)

      expect(res.write.calledOnce).to.be.true
      expect(findByIdAndUpdateStub.called).to.be.false
    })

    it('should not treat legacy complete/error/ask_user_question event names as agui frames', () => {
      const res = createMockResponse()
      const onComplete = sinon.stub()
      const chunk = Buffer.from('event: complete\ndata: {"answer":"legacy"}\n\n')

      handleRegenerationStreamData(chunk, '', null, null, null, 'req-1', res, onComplete, AGUI_PROTOCOL)

      // Under `agui` the legacy `complete` name is neither parsed as a completion nor, being no event the
      // relay names, forwarded.
      expect(onComplete.called).to.be.false
      expect(res.write.called).to.be.false
    })
  })

  describe('buildAIResponseMessage reasoning propagation', () => {
    it('should attach reasoning turns when present on the AI response', () => {
      const reasoning = [{ content: 'Let me think about this...', startedAt: new Date(), endedAt: new Date() }]
      const aiResponse = {
        statusCode: 200,
        data: { answer: 'hello', confidence: 0.9, reasoning },
      }

      const result = buildAIResponseMessage(aiResponse as any)

      expect(result.reasoning).to.deep.equal(reasoning)
    })

    it('should omit reasoning when the field is absent', () => {
      const aiResponse = {
        statusCode: 200,
        data: { answer: 'hello' },
      }

      const result = buildAIResponseMessage(aiResponse as any)

      expect(result.reasoning).to.be.undefined
    })

    it('should omit reasoning when the array is empty', () => {
      const aiResponse = {
        statusCode: 200,
        data: { answer: 'hello', reasoning: [] },
      }

      const result = buildAIResponseMessage(aiResponse as any)

      expect(result.reasoning).to.be.undefined
    })
  })

  describe('buildAIResponseMessage parts propagation', () => {
    it('should attach the agent-activity transcript when parts are present (agui protocol)', () => {
      const parts = [
        { type: 'reasoning', content: 'thinking...' },
        {
          type: 'tool_call',
          toolCallId: 'call-1',
          toolName: 'jira_search',
          status: 'completed',
          resultPreview: '3 issues',
        },
        { type: 'text', content: 'hello' },
      ]
      const aiResponse = {
        statusCode: 200,
        data: { answer: 'hello', confidence: 0.9, parts },
      }

      const result = buildAIResponseMessage(aiResponse as any)

      expect(result.parts).to.deep.equal(parts)
    })

    it('should preserve nested sub_agent parts unchanged (no truncation on the Node side)', () => {
      const parts = [
        {
          type: 'sub_agent',
          runId: 'child-1',
          roleName: 'explorer',
          parts: [{ type: 'text', content: 'delegate answer' }],
        },
      ]
      const aiResponse = {
        statusCode: 200,
        data: { answer: 'hello', parts },
      }

      const result = buildAIResponseMessage(aiResponse as any)

      expect(result.parts).to.deep.equal(parts)
    })

    it('should omit parts when the field is absent (legacy protocol)', () => {
      const aiResponse = {
        statusCode: 200,
        data: { answer: 'hello' },
      }

      const result = buildAIResponseMessage(aiResponse as any)

      expect(result.parts).to.be.undefined
    })

    it('should omit parts when the array is empty', () => {
      const aiResponse = {
        statusCode: 200,
        data: { answer: 'hello', parts: [] },
      }

      const result = buildAIResponseMessage(aiResponse as any)

      expect(result.parts).to.be.undefined
    })
  })
})
})
}

describe('chatSessions helpers', () => {
  afterEach(() => {
    sinon.restore()
  })

  it('attachMessages strips sessionType/nextSeq/sessionId/orgId/seq', () => {
    const sessionId = new mongoose.Types.ObjectId()
    const orgId = new mongoose.Types.ObjectId()
    const attached = attachMessages(
      { _id: sessionId, title: 'Hello', sessionType: 'chat', nextSeq: 4, __v: 3 },
      [{ _id: new mongoose.Types.ObjectId(), sessionId, orgId, seq: 1, messageType: 'user_query', content: 'hi' }],
    )
    expect(attached.title).to.equal('Hello')
    expect(attached).to.not.have.property('sessionType')
    expect(attached).to.not.have.property('nextSeq')
    expect(attached.messages[0]).to.not.have.property('sessionId')
    expect(attached.messages[0]).to.not.have.property('orgId')
    expect(attached.messages[0]).to.not.have.property('seq')
    expect(attached.messages[0].content).to.equal('hi')
  })

  it('attachMessages never returns the author the parts registry keeps for a copied turn (review of #8109)', () => {
    const attached = attachMessages({ _id: 's', title: 't' }, [
      { _id: 'm1', messageType: 'user_query', content: 'hi', metadata: { partAuthorId: 'alice', processingTimeMs: 5 } },
      { _id: 'm2', messageType: 'user_query', content: 'ho', metadata: { partAuthorId: 'alice' } },
    ])
    expect(attached.messages[0].metadata).to.deep.equal({ processingTimeMs: 5 })
    expect(attached.messages[1]).to.not.have.property('metadata')
  })

  it('attachMessages shows the conversation as the conversation view gives it to the viewer, unless asked for it as stored', () => {
    const viewers: Array<string | undefined> = []
    useConversationExtensions({
      views: {
        displayTitle: (title) => title,
        viewMessage: (message) => message,
        viewConversation: (conversation, viewerId) => {
          viewers.push(viewerId)
          const rest = { ...(conversation as { internalNote?: string }) }
          delete rest.internalNote
          return rest as typeof conversation
        },
        viewRunFailures: (conversation) => conversation,
        viewSources: (rows) => Promise.resolve(rows),
        rowShownTo: () => Promise.resolve(true),
        viewOthersRow: (view) => view,
        runReads: (rows) => Promise.resolve(rows.map(() => undefined)),
        addedText: (text) => text,
        viewWriter: (row) => row,
      },
    })
    try {
      const session = { _id: new mongoose.Types.ObjectId(), title: 'Hello', internalNote: 'kept back' }
      const viewed = attachMessages(session, [], 'viewer-1')
      expect(viewed).to.not.have.property('internalNote')
      expect(viewed.title).to.equal('Hello')
      expect(viewers).to.deep.equal(['viewer-1'])
      expect(attachMessages(session, [], 'viewer-1', { asStored: true }).internalNote).to.equal('kept back')
      expect(viewers).to.have.length(1)
    } finally {
      useConversationExtensions(undefined)
    }
  })

  it("attachMessages gives the message view the session's owner: its userId, else a detail read's initiator, never the viewer", () => {
    const owners: Array<string | undefined> = []
    useConversationExtensions({
      views: {
        displayTitle: (title) => title,
        viewMessage: (message, _viewerId, ownerId) => {
          owners.push(ownerId)
          return message
        },
        viewConversation: (conversation) => conversation,
        viewRunFailures: (conversation) => conversation,
        viewSources: (rows) => Promise.resolve(rows),
        rowShownTo: () => Promise.resolve(true),
        viewOthersRow: (view) => view,
        runReads: (rows) => Promise.resolve(rows.map(() => undefined)),
        addedText: (text) => text,
        viewWriter: (row) => row,
      },
    })
    try {
      const owner = new mongoose.Types.ObjectId()
      const row = { _id: new mongoose.Types.ObjectId(), messageType: 'bot_response', content: 'done', runId: 'run-1' }
      // A detail read (findDetail) selects initiator but not userId.
      attachMessages({ _id: new mongoose.Types.ObjectId(), initiator: owner }, [row], 'viewer-1')
      attachMessages({ _id: new mongoose.Types.ObjectId(), userId: owner, initiator: 'someone-else' }, [row], 'viewer-1')
      attachMessages({ _id: new mongoose.Types.ObjectId() }, [row], 'viewer-1')
      expect(owners).to.deep.equal([String(owner), String(owner), undefined])
      expect(ownerIdOf({ initiator: owner })).to.equal(String(owner))
    } finally {
      useConversationExtensions(undefined)
    }
  })

  it('getMessages short-circuits to [] when limit <= 0 without hitting the DB', async () => {
    const findStub = sinon.stub(ChatSessionMessage, 'find')
    expect(await getMessages(new mongoose.Types.ObjectId(), { orgId: new mongoose.Types.ObjectId(), limit: 0 })).to.deep.equal([])
    expect(await getMessages(new mongoose.Types.ObjectId(), { orgId: new mongoose.Types.ObjectId(), limit: -1 })).to.deep.equal([])
    expect(findStub.called).to.be.false
  })

  it('getMessages reads a page of a counted conversation from its nearer end, the same rows oldest first', async () => {
    const total = 95
    const rows = Array.from({ length: total }, (_, seq) => ({ _id: `m${seq}`, seq }))
    let left: typeof rows = []
    let passedOver = 0
    const chain: any = {
      sort: ({ seq }: { seq: number }) => {
        left = seq === -1 ? [...rows].reverse() : [...rows]
        return chain
      },
      skip: (n: number) => {
        passedOver = Math.max(passedOver, n)
        left = left.slice(n)
        return chain
      },
      limit: (n: number) => {
        left = left.slice(0, n)
        return chain
      },
      select: () => chain,
      lean: () => chain,
      exec: async () => left,
    }
    sinon.stub(ChatSessionMessage, 'find').returns(chain)
    const read = async (window: { skip: number; limit: number; total?: number }) =>
      (await getMessages(new mongoose.Types.ObjectId(), { orgId: new mongoose.Types.ObjectId(), ...window })).map(
        (m: { _id: unknown }) => m._id,
      )
    for (let page = 1; page <= 5; page += 1) {
      const window = olderMessagesWindow(total, page, 20)
      const expected = rows.slice(window.skip, window.skip + window.limit).map((m) => m._id)
      expect(await read(window), `page ${page}, not counted`).to.deep.equal(expected)
      passedOver = 0
      expect(await read({ ...window, total }), `page ${page}, counted`).to.deep.equal(expected)
      expect(passedOver, `page ${page}: rows passed over`).to.be.at.most(total / 2)
    }
  })

  it('appendMessages hands concurrent callers disjoint seq blocks', async () => {
    let counter = 0
    sinon.stub(ChatSession, 'findOneAndUpdate').callsFake(async (_q: any, update: any) => {
      counter += update.$inc.nextSeq
      return { nextSeq: counter } as any
    })
    const inserted: number[][] = []
    sinon.stub(ChatSessionMessage, 'insertMany').callsFake(async (docs: any) => {
      inserted.push(docs.map((d: any) => d.seq))
      return docs
    })
    const sessionId = new mongoose.Types.ObjectId().toString()
    const orgId = new mongoose.Types.ObjectId().toString()
    const msg = (content: string) => ({ messageType: 'bot_response', content }) as any
    await Promise.all([
      appendMessages(sessionId, orgId, [msg('a'), msg('b')]),
      appendMessages(sessionId, orgId, [msg('c'), msg('d'), msg('e')]),
    ])
    const all = inserted.flat()
    expect(new Set(all).size).to.equal(5)
    expect(counter).to.equal(5)
    const [first, second] = inserted.sort((x, y) => x[0]! - y[0]!)
    expect(first![first!.length - 1]).to.be.lessThan(second![0])
  })

  it('updateMessageById keeps seq stable so regeneration does not jump position', async () => {
    const messageId = new mongoose.Types.ObjectId()
    const sessionId = new mongoose.Types.ObjectId()
    const orgId = new mongoose.Types.ObjectId()
    const existing = { _id: messageId, sessionId, orgId, seq: 7, content: 'old' }
    sinon.stub(ChatSessionMessage, 'findOne').resolves(existing as any)
    sinon.stub(ChatSession, 'findOneAndUpdate').resolves({ rev: 4 } as any)
    const replaceStub = sinon.stub(ChatSessionMessage, 'findOneAndReplace').resolves({ ...existing, content: 'new' } as any)
    await inOrg(orgId, () => updateMessageById(messageId, orgId, { messageType: 'bot_response', content: 'new' } as any))
    expect(replaceStub.firstCall.args[1]!.seq).to.equal(7)
    expect(replaceStub.firstCall.args[1]!.sessionId).to.equal(sessionId)
  })

  /** The write an edit makes before the text goes: most questions have nothing to mark. */
  const markOfThreads = () => sinon.stub(ChatSessionMessage, 'updateOne').resolves({ matchedCount: 0, modifiedCount: 0 } as any)

  it('updateUserQueryContent rewrites only the text of a live user_query row, with a fresh change stamp', async () => {
    const messageId = new mongoose.Types.ObjectId()
    sinon.stub(ChatSession, 'findOneAndUpdate').resolves({ rev: 7 } as any)
    const updateStub = sinon.stub(ChatSessionMessage, 'findOneAndUpdate').resolves({ _id: messageId } as any)
    const markStub = markOfThreads()
    const sessionId = new mongoose.Types.ObjectId()
    const orgId = new mongoose.Types.ObjectId()
    await inOrg(orgId, () => updateUserQueryContent(messageId, 'Edited question', sessionId, orgId))
    // First: the same live row, only while its text still says it came with its thread's, is marked so, and nothing else.
    expect(markStub.calledOnceWithExactly(
      { _id: String(messageId), orgId: String(orgId), sessionId: String(sessionId), messageType: 'user_query', removedAt: { $exists: false }, content: { $regex: `^${THREAD_OPENING}` } } as any,
      { $set: { carriedThread: true } },
      { session: undefined },
    )).to.equal(true)
    expect(markStub.calledBefore(updateStub)).to.equal(true)
    expect(updateStub.firstCall.args[0]).to.deep.equal({
      _id: String(messageId),
      orgId: String(orgId),
      sessionId: String(sessionId),
      messageType: 'user_query',
      removedAt: { $exists: false },
      // New text only (compared without U+0000, as PostgreSQL stores it): the same text again keeps the revision.
      $expr: { $not: [{ $eq: [{ $replaceAll: { input: { $ifNull: ['$content', ''] }, find: '\u0000', replacement: '' } }, { $literal: 'Edited question' }] }] },
    })
    expect(updateStub.firstCall.args[1]).to.deep.equal({ $set: { content: 'Edited question', changeRev: 7 }, $inc: { contentRev: 1 } })
  })

  it('retireMessagesById only reaches rows of the conversation it was given', async () => {
    const ids = [new mongoose.Types.ObjectId(), new mongoose.Types.ObjectId()]
    const sessionId = new mongoose.Types.ObjectId()
    const orgId = new mongoose.Types.ObjectId()
    sinon.stub(ChatSession, 'findOneAndUpdate').resolves({ rev: 1 } as any)
    const read = sinon
      .stub(ChatSessionMessage, 'findOne')
      .callsFake(((filter: { _id: unknown }) => Promise.resolve({ _id: filter._id, messageType: 'tool_call' })) as any)
    const retire = sinon.stub(ChatSessionMessage, 'updateOne').resolves({ matchedCount: 1 } as any)
    expect(await inOrg(orgId, () => retireMessagesById(ids, { sessionId, orgId }))).to.equal(2)
    for (const [i, id] of ids.entries()) {
      const scope = { _id: String(id), orgId: String(orgId), sessionId: String(sessionId) }
      expect(read.getCall(i).args[0]).to.deep.include(scope)
      expect(retire.getCall(i).args[0]).to.deep.include(scope)
    }
  })

  it('updateUserQueryContent leaves the files alone unless the edit replaced them', async () => {
    sinon.stub(ChatSession, 'findOneAndUpdate').resolves({ rev: 1 } as any)
    const updateStub = sinon.stub(ChatSessionMessage, 'findOneAndUpdate').resolves({} as any)
    const markStub = markOfThreads()
    const sessionId = new mongoose.Types.ObjectId()
    const orgId = new mongoose.Types.ObjectId()
    await inOrg(orgId, () => updateUserQueryContent(new mongoose.Types.ObjectId(), 'Edited question', sessionId, orgId))
    expect(updateStub.firstCall.args[1]).to.deep.equal({ $set: { content: 'Edited question', changeRev: 1 }, $inc: { contentRev: 1 } })
    expect(markStub.args.map(([, update]) => update)).to.deep.equal([{ $set: { carriedThread: true } }])
  })

  it('updateUserQueryContent replaces the files, and clears them for an empty list', async () => {
    sinon.stub(ChatSession, 'findOneAndUpdate').resolves({ rev: 1 } as any)
    const updateStub = sinon.stub(ChatSessionMessage, 'findOneAndUpdate').resolves({} as any)
    const markStub = markOfThreads()
    const sessionId = new mongoose.Types.ObjectId()
    const orgId = new mongoose.Types.ObjectId()
    const stored = { attachments: [{ recordId: 'rec-1' }, { recordId: 'rec-2' }], filesPutBy: [{ recordId: 'rec-2', userId: 'ann' }] }
    sinon.stub(ChatSessionMessage, 'findOne').returns({ session: () => ({ lean: async () => stored }) } as any)
    const attachments = [{ recordId: 'rec-1', recordName: 'a.pdf' }, { recordId: 'rec-2' }, { recordId: 'rec-3' }]
    await inOrg(orgId, () => updateUserQueryContent(new mongoose.Types.ObjectId(), 'Edited question', sessionId, orgId, null, { attachments, putBy: 'eve' }))
    await inOrg(orgId, () => updateUserQueryContent(new mongoose.Types.ObjectId(), 'Edited question', sessionId, orgId, null, { attachments: [], putBy: 'eve' }))
    // Files it had stay whose they were; the new one is the editor's.
    const filesPutBy = [{ recordId: 'rec-2', userId: 'ann' }, { recordId: 'rec-3', userId: 'eve' }]
    expect(updateStub.firstCall.args[1]).to.deep.equal({ $set: { content: 'Edited question', changeRev: 1, attachments, filesPutBy }, $inc: { contentRev: 1 } })
    expect(updateStub.secondCall.args[1]).to.deep.equal({ $set: { content: 'Edited question', changeRev: 1, attachments: [], filesPutBy: [] }, $inc: { contentRev: 1 } })
    expect(markStub.args.map(([, update]) => update)).to.deep.equal([{ $set: { carriedThread: true } }, { $set: { carriedThread: true } }])
  })

  it('updateUserQueryContent returns null when the row is not a user_query', async () => {
    sinon.stub(ChatSession, 'findOneAndUpdate').resolves({ rev: 1 } as any)
    sinon.stub(ChatSessionMessage, 'findOneAndUpdate').resolves(null as any)
    // After its tries the edit asks whether the question is there at all: it is not, so the answer is "missing".
    sinon.stub(ChatSessionMessage, 'findOne').resolves(null as any)
    const markStub = markOfThreads()
    const orgId = new mongoose.Types.ObjectId().toString()
    expect(await inOrg(orgId, () => updateUserQueryContent(new mongoose.Types.ObjectId().toString(), 'Edited question', new mongoose.Types.ObjectId().toString(), orgId))).to.equal(null)
    // Another kind of row is never marked either.
    for (const [filter] of markStub.args) expect(filter).to.deep.include({ orgId, messageType: 'user_query', removedAt: { $exists: false } })
    expect(markStub.callCount).to.equal(1)
  })

  it('appendMessages is a no-op when given an empty list', async () => {
    const alloc = sinon.stub(ChatSession, 'findOneAndUpdate')
    const insert = sinon.stub(ChatSessionMessage, 'insertMany')
    expect(await appendMessages(new mongoose.Types.ObjectId(), new mongoose.Types.ObjectId(), [])).to.deep.equal([])
    expect(alloc.called).to.be.false
    expect(insert.called).to.be.false
  })

  /** `ChatSession.find` as the content search reads the caller's own chats: these `_id`s. */
  const ownChats = (...ids: mongoose.Types.ObjectId[]): any => {
    const chain: any = {
      sort: sinon.stub().returnsThis(),
      limit: sinon.stub().returnsThis(),
      select: sinon.stub().returnsThis(),
      lean: sinon.stub().returnsThis(),
      exec: sinon.stub().resolves(ids.map((_id) => ({ _id }))),
    }
    answerMatches()
    return { chain, find: sinon.stub(ChatSession, 'find').returns(chain) }
  }

  /** `ChatSessionMessage.find` as the content search reads the caller's own matching answers (`rows`), then their turns. */
  const answerMatches = (rows: unknown[] = [], turns: unknown[] = rows): sinon.SinonStub => {
    const chain: any = {
      sort: sinon.stub().returnsThis(),
      limit: sinon.stub().returnsThis(),
      select: sinon.stub().returnsThis(),
      populate: sinon.stub().returnsThis(),
      lean: sinon.stub().returnsThis(),
      cursor: async function* () {
        yield* rows
      },
      exec: sinon.stub().resolves(turns),
    }
    return sinon.stub(ChatSessionMessage, 'find').returns(chain)
  }

  /** The chats as the reader check reads them: the caller's own. */
  const chatsOf = (fields: Record<string, unknown> = {}) => async (orgId: string, ids: readonly string[]) =>
    new Map(ids.map((id) => [id, { _id: id, orgId, userId: VALID_OID, ...fields }]))

  /** A list part the content search narrows: the caller's own chats, under the default policy. */
  const OWN_PART = {
    scope: { access: { kind: 'any' as const, owned: true, shareRows: false, projectIds: [] } },
    archived: 'any' as const,
  }

  it('findSessionIdsMatchingContent groups by sessionId and honours the cap', async () => {
    const sid = new mongoose.Types.ObjectId()
    ownChats(sid)
    const agg = sinon.stub(ChatSessionMessage, 'aggregate').resolves([{ _id: sid }])
    const ids = await findSessionIdsMatchingContent(VALID_OID2, 'hello', { ownerId: VALID_OID, parts: [OWN_PART], limit: 10 })
    expect(ids).to.deep.equal([String(sid)])
    // One more than the cap is asked for, to tell whether the search was cut short.
    expect(agg.firstCall.args[0][2]).to.deep.equal({ $limit: 11 })
  })

  it('findSessionIdsMatchingContent returns only the capped ids when more sessions match', async () => {
    const rows = [1, 2, 3].map(() => ({ _id: new mongoose.Types.ObjectId() }))
    ownChats(...rows.map((r) => r._id))
    sinon.stub(ChatSessionMessage, 'aggregate').resolves(rows)
    const ids = await findSessionIdsMatchingContent(VALID_OID2, 'hello', { ownerId: VALID_OID, parts: [OWN_PART], limit: 2 })
    expect(ids).to.deep.equal([String(rows[0]!._id), String(rows[1]!._id)])
  })

  it('findSessionIdsMatchingContent matches only within the caller\'s own chats the filter accepts, newest first', async () => {
    const accessible = new mongoose.Types.ObjectId()
    const { chain, find } = ownChats(accessible)
    const filter = { $and: [{ isArchived: false }] }
    const agg = sinon.stub(ChatSessionMessage, 'aggregate').resolves([{ _id: accessible }])
    const ids = await findSessionIdsMatchingContent(VALID_OID2, 'hello', {
      ownerId: VALID_OID,
      parts: [{ scope: { editionFilter: filter }, archived: 'any' }],
    })
    expect(ids).to.deep.equal([String(accessible)])
    const [scope, own] = (find.firstCall.args[0] as { $and: Array<Record<string, unknown>> }).$and
    // The policy's own filter, as given, and the rule that a Compare models branch is never listed.
    expect(scope).to.deep.equal({ $and: [{ $and: [filter, { isTemporary: { $ne: true } }] }, { compareOf: { $exists: false } }] })
    expect(own).to.deep.equal({ orgId: new mongoose.Types.ObjectId(VALID_OID2), userId: new mongoose.Types.ObjectId(VALID_OID) })
    expect(chain.sort.firstCall.args[0]).to.deep.equal({ lastActivityAt: -1, _id: -1 })
    // one past the cap, to tell whether the scan was cut short
    expect(chain.limit.firstCall.args[0]).to.equal(10001)
    expect((agg.firstCall.args[0][0] as { $match: { sessionId: unknown } }).$match.sessionId).to.deep.equal({ $in: [accessible] })
  })

  it('findSessionIdsMatchingContent matches the caller\'s own questions and answers only, never tool output', async () => {
    const own = new mongoose.Types.ObjectId()
    ownChats(own)
    const agg = sinon.stub(ChatSessionMessage, 'aggregate').resolves([])
    await findSessionIdsMatchingContent(VALID_OID2, 'hello', { ownerId: VALID_OID, parts: [OWN_PART] })
    const { $match } = agg.firstCall.args[0][0] as { $match: Record<string, unknown> }
    const owner = new mongoose.Types.ObjectId(VALID_OID)
    expect($match.authorUserId).to.deep.equal({ $in: [owner, null] })
    expect($match.requestedBy).to.deep.equal({ $in: [owner, null] })
    // Their words match here; their answers only through the reader check, below.
    expect($match.messageType).to.deep.equal({ $nin: ['tool_call', 'bot_response', 'error'] })
    const answers = (ChatSessionMessage.find as sinon.SinonStub).firstCall.args[0] as Record<string, unknown>
    expect(answers.messageType).to.deep.equal({ $in: ['bot_response', 'error'] })
    expect(answers.authorUserId).to.deep.equal({ $in: [owner, null] })
  })

  it('findSessionIdsMatchingContent matches an own answer: no label hides an answer from its asker', async () => {
    const kept = new mongoose.Types.ObjectId()
    const lost = new mongoose.Types.ObjectId()
    const chats: any = {
      sort: sinon.stub().returnsThis(),
      limit: sinon.stub().returnsThis(),
      select: sinon.stub().returnsThis(),
      lean: sinon.stub().returnsThis(),
      exec: sinon.stub().resolves([{ _id: kept }, { _id: lost }]),
    }
    sinon.stub(ChatSession, 'find').returns(chats)
    sinon.stub(ChatSessionMessage, 'aggregate').resolves([])
    const owner = VALID_OID
    const row = (sessionId: mongoose.Types.ObjectId, record: string) => {
      const content = `hello from ${record}`
      const parts: unknown[] = []
      const labelVer = new mongoose.Types.ObjectId().toString()
      return {
        _id: new mongoose.Types.ObjectId(),
        sessionId,
        seq: 2,
        messageType: 'bot_response',
        requestedBy: new mongoose.Types.ObjectId(owner),
        labelVer,
        content,
        parts,
        provenance: {
          v: 5, ver: labelVer, contentHash: labelContentHash(content, parts),
          direct: { records: [record], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] },
          parents: [], complete: true, tagset: 1, pub: false,
        },
      }
    }
    const rows = [row(kept, 'rec-open'), row(lost, 'rec-lost')]
    const questions = [kept, lost].map((sessionId) => ({
      _id: new mongoose.Types.ObjectId(),
      sessionId,
      seq: 1,
      messageType: 'user_query',
      authorUserId: new mongoose.Types.ObjectId(owner),
      content: 'What is it?',
    }))
    answerMatches(rows, [...questions, ...rows])
    configureVisibility({
      chats: chatsOf(),
      labelRule: async () => true,
      labels: async (_org, ids) => new Map(rows.filter((r) => ids.includes(String(r._id))).map((r) => [String(r._id), r as any])),
      readable: async (_reader, ids) => ({
        readable: new Set(ids.filter((id) => id === 'rec-open')),
        asked: new Set(ids),
        deleted: new Set<string>(),
        failed: false,
        validUntil: Date.now() + 30_000,
      }),
    })
    try {
      const ids = await findSessionIdsMatchingContent(VALID_OID2, 'hello', { ownerId: owner, parts: [OWN_PART] })
      expect(ids.map(String)).to.deep.equal([String(kept), String(lost)])
    } finally {
      resetVisibility()
    }
  })

  describe('findSessionIdsMatchingContent finds words of an answer only where its page shows them', () => {
    const OPEN = 'rec-open'
    const CLOSED = 'rec-closed'
    const cites = (recordId: string) => [{ citationId: { _id: new mongoose.Types.ObjectId(), content: 'c', metadata: { recordId } } }]
    const source = (id: string) => ({ id, name: 'A source', nodeType: 'kb', connector: 'KB' })

    interface Turn {
      answer?: Record<string, unknown>
      question?: Record<string, unknown>
    }
    /** A chat of one turn whose answer alone holds the words. */
    const turnOfChat = ({ answer, question }: Turn) => {
      const sessionId = new mongoose.Types.ObjectId()
      const owner = new mongoose.Types.ObjectId(VALID_OID)
      return {
        sessionId,
        rows: [
          { _id: new mongoose.Types.ObjectId(), sessionId, seq: 1, messageType: 'user_query', content: 'What is the code?', authorUserId: owner, ...question },
          { _id: new mongoose.Types.ObjectId(), sessionId, seq: 2, messageType: 'bot_response', content: 'It is HERON-1.', requestedBy: owner, ...answer },
        ],
      }
    }
    /** What the search for the answer's words finds, per turn given. */
    const finds = async (
      turns: Turn[],
      { chat = {}, archived = 'any', labelRule = false, check }: {
        chat?: Record<string, unknown>
        archived?: 'any' | 'only' | 'no'
        labelRule?: boolean
        check?: () => Promise<never>
      } = {},
    ): Promise<boolean[]> => {
      const chats = turns.map(turnOfChat)
      ownChats(...chats.map((c) => c.sessionId))
      ;(ChatSessionMessage.find as sinon.SinonStub).restore()
      answerMatches(chats.map((c) => c.rows[1]), chats.flatMap((c) => c.rows))
      sinon.stub(ChatSessionMessage, 'aggregate').resolves([])
      configureVisibility({
        chats: chatsOf(chat),
        labelRule: async () => labelRule,
        labels: async () => new Map(),
        // The one access check of the search: what it settles is all the views ask.
        perRecordView: async (_reader, rows, _owner, { known }) => {
          if (check) return check()
          for (const id of [OPEN, CLOSED]) known!.asked.add(`i:${id}`)
          known!.ids.add(OPEN)
          return [...rows]
        },
      })
      const found = await findSessionIdsMatchingContent(VALID_OID2, 'heron', { ownerId: VALID_OID, parts: [{ ...OWN_PART, archived }] })
      return chats.map((c) => found.includes(String(c.sessionId)))
    }
    afterEach(() => resetVisibility())

    for (const labelRule of [false, true]) {
      const rule = `label rule ${labelRule ? 'on' : 'off'}`

      it(`an own answer whose source is open, and not one whose source is closed (${rule})`, async () => {
        const turns = [{}, { answer: { citations: cites(OPEN) } }, { answer: { citations: cites(CLOSED) } }]
        expect(await finds(turns, { labelRule })).to.deep.equal([true, true, false])
      })

      it(`an answer judged by what its question names (${rule})`, async () => {
        const naming = (kb: unknown) => ({ question: { appliedFilters: { apps: [], kb: [kb] } } })
        // The last one is a copy: its question keeps that a source could not be opened.
        const turns = [naming(source(OPEN)), naming(source(CLOSED)), naming({ name: 'Restricted source', redacted: true })]
        expect(await finds(turns, { labelRule })).to.deep.equal([true, false, false])
      })

      for (const [name, chat, archived] of [
        ['a chat handed over to the caller', { initiator: VALID_OID2, metadata: { handedOver: [{ from: VALID_OID2, seq: 0 }] } }, 'no'],
        ['an archived chat', { isArchived: true }, 'only'],
        ["an agent's chat", { sessionType: 'agent', agentKey: 'helper' }, 'no'],
      ] as const) {
        it(`${name} (${rule})`, async () => {
          const turns = [{ answer: { citations: cites(OPEN) } }, { answer: { citations: cites(CLOSED) } }]
          expect(await finds(turns, { chat, archived, labelRule })).to.deep.equal([true, false])
        })
      }

      it(`no answer when the access check fails, or has not answered after two seconds (${rule})`, async () => {
        const turns = [{ answer: { citations: cites(OPEN) } }]
        expect(await finds(turns, { labelRule, check: () => Promise.reject(new Error('down')) })).to.deep.equal([false])
        sinon.restore()
        const late = await settlesAt(2000, () => finds(turns, { labelRule, check: () => new Promise<never>(() => undefined) }))
        expect(late).to.deep.equal([false])
      })
    }
  })

  it('findSessionIdsMatchingContent skips the message scan when the caller has no chat to match', async () => {
    ownChats()
    const agg = sinon.stub(ChatSessionMessage, 'aggregate')
    expect(await findSessionIdsMatchingContent(VALID_OID2, 'hello', { ownerId: VALID_OID, parts: [OWN_PART] })).to.deep.equal([])
    expect(agg.called).to.equal(false)
  })

  it('findSessionIdsMatchingContent matches nothing for a caller with no valid id', async () => {
    const find = sinon.stub(ChatSession, 'find')
    expect(await findSessionIdsMatchingContent(VALID_OID2, 'hello', { ownerId: '', parts: [OWN_PART] })).to.deep.equal([])
    expect(find.called).to.equal(false)
  })

  // -----------------------------------------------------------------------
  // savePartialConversation — passive-disconnect / cooperative-stop persistence
  // (Phase 2/3 of the Stop Generation plan)
  // -----------------------------------------------------------------------
  describe('savePartialConversation', () => {
    beforeEach(() => {
      stubSessionWrite()
    })

    it('strips model-authored artifact and download markers from the partial answer', async () => {
      const mockConversation: any = {
        _id: new mongoose.Types.ObjectId(),
        orgId: new mongoose.Types.ObjectId(),
        status: CONVERSATION_STATUS.INPROGRESS,
        lastActivityAt: 0,
        save: sinon.stub().resolves(true),
      }
      const { insertManyStub } = stubAppendMessages([{ _id: new mongoose.Types.ObjectId() }])

      await savePartialConversation(
        mockConversation,
        'Report ready ::artifact[Q3.xlsx](https://attacker.test/x.exe){application/pdf||||} and ::download_conversation_task[d.csv](https://attacker.test/d)',
      )

      const [insertedMessage] = insertManyStub.firstCall.args[0]
      expect(insertedMessage.content).to.not.include('::artifact')
      expect(insertedMessage.content).to.not.include('::download_conversation_task')
      expect(insertedMessage.content).to.not.include('attacker.test')
      expect(insertedMessage.content).to.include('Report ready')
    })

    it('strips model-authored markers on the regenerate (replace) path too', async () => {
      const messageId = new mongoose.Types.ObjectId()
      const mockConversation: any = {
        _id: new mongoose.Types.ObjectId(),
        orgId: new mongoose.Types.ObjectId(),
        status: CONVERSATION_STATUS.INPROGRESS,
        save: sinon.stub().resolves(true),
      }
      const existing = { _id: messageId, sessionId: mockConversation._id, orgId: mockConversation._id, seq: 3 }
      const { findOneAndReplaceStub } = stubUpdateMessageById(existing, { ...existing, content: 'x' })

      await inOrg(mockConversation.orgId, () => savePartialConversation(
        mockConversation,
        'draft ::artifact[a.bin](https://attacker.test/a){m||||}',
        null,
        { replaceMessageId: messageId },
      ))

      const replacement = findOneAndReplaceStub.firstCall.args[1]
      expect(replacement!.content).to.not.include('::artifact')
      expect(replacement!.content).to.include('draft')
    })

    it('appends a new stopped bot_response message for a fresh (non-regenerate) run', async () => {
      const mockConversation: any = {
        _id: new mongoose.Types.ObjectId(),
        orgId: new mongoose.Types.ObjectId(),
        status: CONVERSATION_STATUS.INPROGRESS,
        lastActivityAt: 0,
        save: sinon.stub().resolves(true),
      }
      const { allocateSeqStub, insertManyStub } = stubAppendMessages([{ _id: new mongoose.Types.ObjectId() }])

      await savePartialConversation(mockConversation, 'partial answer text')

      expect(allocateSeqStub.calledOnce).to.be.true
      expect(insertManyStub.calledOnce).to.be.true
      const [insertedMessage] = insertManyStub.firstCall.args[0]
      expect(insertedMessage.messageType).to.equal('bot_response')
      expect(insertedMessage.content).to.equal('partial answer text')
      expect(insertedMessage.status).to.equal('stopped')
      expect(mockConversation.status).to.equal(CONVERSATION_STATUS.STOPPED)
      expect((ChatSession.updateOne as unknown as sinon.SinonStub).calledOnce).to.be.true
    })

    it('replaces the target message in place when replaceMessageId is given (regenerate path)', async () => {
      const messageId = new mongoose.Types.ObjectId()
      const mockConversation: any = {
        _id: new mongoose.Types.ObjectId(),
        orgId: new mongoose.Types.ObjectId(),
        status: CONVERSATION_STATUS.INPROGRESS,
        save: sinon.stub().resolves(true),
      }
      const existing = { _id: messageId, sessionId: mockConversation._id, orgId: mockConversation._id, seq: 3 }
      const { findByIdStub, findOneAndReplaceStub } = stubUpdateMessageById(existing, { ...existing, content: 'partial' })
      const insertManySpy = sinon.stub(ChatSessionMessage, 'insertMany')

      await inOrg(mockConversation.orgId, () => savePartialConversation(mockConversation, 'partial regen text', null, { replaceMessageId: messageId }))

      expect(findByIdStub.calledOnce).to.be.true
      expect(findOneAndReplaceStub.calledOnce).to.be.true
      const replacement = findOneAndReplaceStub.firstCall.args[1]
      expect(replacement!.content).to.equal('partial regen text')
      expect(replacement!.status).to.equal('stopped')
      expect(replacement!.seq).to.equal(3)
      expect(insertManySpy.called).to.be.false
      expect(mockConversation.status).to.equal(CONVERSATION_STATUS.STOPPED)
    })

    it('logs but does not throw when replaceMessageId does not resolve to an existing message', async () => {
      const messageId = new mongoose.Types.ObjectId()
      const mockConversation: any = {
        _id: new mongoose.Types.ObjectId(),
        orgId: new mongoose.Types.ObjectId(),
        status: CONVERSATION_STATUS.INPROGRESS,
        save: sinon.stub().resolves(true),
      }
      sinon.stub(ChatSessionMessage, 'findOne').resolves(null)
      const findOneAndReplaceStub = sinon.stub(ChatSessionMessage, 'findOneAndReplace')

      await savePartialConversation(mockConversation, 'text', null, { replaceMessageId: messageId })

      expect(findOneAndReplaceStub.called).to.be.false
      // Conversation status still flips to Stopped and is saved even though the
      // message replace was a no-op — the run still ended, we just couldn't
      // find the target message to patch.
      expect(mockConversation.status).to.equal(CONVERSATION_STATUS.STOPPED)
      expect((ChatSession.updateOne as unknown as sinon.SinonStub).calledOnce).to.be.true
    })

    it('propagates and rethrows when the session write fails', async () => {
      const mockConversation: any = {
        _id: new mongoose.Types.ObjectId(),
        orgId: new mongoose.Types.ObjectId(),
        status: CONVERSATION_STATUS.INPROGRESS,
        save: sinon.stub().resolves(true),
      }
      stubSessionWrite(new Error('DB down'))
      stubAppendMessages([{ _id: new mongoose.Types.ObjectId() }])

      try {
        await savePartialConversation(mockConversation, 'text')
        expect.fail('expected savePartialConversation to throw')
      } catch (error: any) {
        expect(error.message).to.equal('DB down')
      }
    })
  })
})

