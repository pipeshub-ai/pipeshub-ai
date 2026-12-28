import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as fs from 'fs'
import * as path from 'path'
import * as yaml from 'js-yaml'
import { z } from 'zod'
import { ValidationUtils } from '../../../../src/libs/utils/validation.utils'
import { requestFiltersSchema } from '../../../../src/libs/validators/request-filters'
import {
  enterpriseSearchCreateSchema,
  enterpriseSearchStreamCreateSchema,
  conversationIdParamsSchema,
  conversationTitleParamsSchema,
  conversationShareParamsSchema,
  conversationUnshareParamsSchema,
  agentConversationShareParamsSchema,
  agentConversationUnshareParamsSchema,
  forkConversationParamsSchema,
  forkAgentConversationParamsSchema,
  messageIdParamsSchema,
  enterpriseSearchSearchSchema,
  enterpriseSearchRetrieveSchema,
  REQUEST_FILTER_KEYS,
  searchIdParamsSchema,
  agentConversationParamsSchema,
  deleteAgentConversationParamsSchema,
  agentConversationTitleParamsSchema,
  addMessageParamsSchema,
  addMessageStreamParamsSchema,
  regenerateAnswersParamsSchema,
  regenerateAgentAnswersParamsSchema,
  UNIVERSAL_STREAM_CHAT_MODES,
  AGENT_CHAT_MODES,
  agentStreamCreateSchema,
  agentAddMessageParamsSchema,
  updateFeedbackParamsSchema,
  updateAgentFeedbackParamsSchema,
  getAllConversationsQuerySchema,
  listAllArchivesConversationQuerySchema,
  listAllArchivesAgentConversationQuerySchema,
  searchArchivedConversationsQuerySchema,
  FEEDBACK_CATEGORIES,
  attachmentUploadSchema,
  attachmentRecordIdParamsSchema,
  agentAttachmentUploadSchema,
  agentAttachmentRecordIdParamsSchema,
  AGENT_CREATE_TOOLSET_NAMES,
  createAgentSchema,
  getWebSearchProviderUsageRequestSchema,
  getModelUsageRequestSchema,
  updateAgentSchema,
  listAgentsQuerySchema,
  REASONING_EFFORT_VALUES,
  agentCreateConversationSchema,
  agentAddMessageSchema,
} from '../../../../src/modules/enterprise_search/validators/es_validators'

describe('enterprise_search/validators/es_validators', () => {
  afterEach(() => {
    sinon.restore()
  })

  describe('enterpriseSearchCreateSchema', () => {
    it('should accept valid query', () => {
      const data = { body: { query: 'search term' } }
      const result = enterpriseSearchCreateSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject empty query', () => {
      const data = { body: { query: '' } }
      const result = enterpriseSearchCreateSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should reject missing query', () => {
      const data = { body: {} }
      const result = enterpriseSearchCreateSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    // Spaces alone started a blank chat.
    it('should reject a query of whitespace only, with the missing-query message', () => {
      for (const query of ['   ', '\n\t ']) {
        const result = enterpriseSearchCreateSchema.safeParse({ body: { query } })
        expect(result.success).to.be.false
        expect(result.error?.issues[0]?.message).to.equal('Query is required')
      }
      const streamResult = enterpriseSearchStreamCreateSchema.safeParse({
        body: { query: '  ', chatMode: 'internal_search' },
      })
      expect(streamResult.success).to.be.false
      expect(streamResult.error?.issues).to.have.length(1)
      expect(streamResult.error?.issues[0]?.path).to.deep.equal(['body', 'query'])
      expect(streamResult.error?.issues[0]?.message).to.equal('Query is required')
    })

    it('should keep the query as typed, surrounding spaces included', () => {
      const result = enterpriseSearchCreateSchema.safeParse({ body: { query: '  hello ' } })
      expect(result.success).to.be.true
      expect(result.data?.body.query).to.equal('  hello ')
    })

    it('should accept optional filters', () => {
      const data = {
        body: {
          query: 'test',
          filters: { apps: ['550e8400-e29b-41d4-a716-446655440000'] },
        },
      }
      const result = enterpriseSearchCreateSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('accepts record ids, which are UUIDs', () => {
      const data = {
        body: {
          query: 'test',
          recordIds: ['9c65ca7d-feef-4612-910c-d8acf2e9fcc6'],
        },
      }
      const result = enterpriseSearchCreateSchema.safeParse(data)
      expect(result.success).to.be.true
      expect(result.data?.body.recordIds).to.deep.equal(['9c65ca7d-feef-4612-910c-d8acf2e9fcc6'])
    })

    it('rejects a recordId that is not a record id', () => {
      for (const id of ['invalid-id', '507f1f77bcf86cd799439011']) {
        const result = enterpriseSearchCreateSchema.safeParse({ body: { query: 'test', recordIds: [id] } })
        expect(result.success, id).to.be.false
      }
    })

    it('keeps recordIds on a follow-up message', () => {
      const result = addMessageParamsSchema.safeParse({
        params: { conversationId: '507f1f77bcf86cd799439011' },
        body: { query: 'test', recordIds: ['9c65ca7d-feef-4612-910c-d8acf2e9fcc6'] },
      })
      expect(result.success).to.be.true
      expect(result.data?.body.recordIds).to.deep.equal(['9c65ca7d-feef-4612-910c-d8acf2e9fcc6'])
    })

    it('caps recordIds and filters at 200 selected ids together, on every turn route', () => {
      const uuid = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, '0')}`
      const ids = (from: number, count: number) => Array.from({ length: count }, (_, i) => uuid(from + i))
      const params = { conversationId: '507f1f77bcf86cd799439011' }
      const over = { query: 'q', chatMode: 'internal_search', recordIds: ids(0, 200), filters: { records: [uuid(500)] } }
      const exactly = { query: 'q', chatMode: 'internal_search', recordIds: ids(0, 200), filters: { records: [uuid(0)] } }

      for (const [name, parse] of [
        ['create', (body: object) => enterpriseSearchCreateSchema.safeParse({ body })],
        ['add message', (body: object) => addMessageParamsSchema.safeParse({ params, body })],
        ['add message stream', (body: object) => addMessageStreamParamsSchema.safeParse({ params, body })],
      ] as const) {
        expect(parse(over).success, name).to.be.false
        expect(parse(exactly).success, name).to.be.true
      }
    })

    it('should accept attachments and optional chatMode', () => {
      const data = {
        body: {
          query: 'summarize',
          chatMode: 'web_search',
          attachments: [
            {
              recordId: '507f1f77bcf86cd799439011',
              recordName: 'scan.pdf',
              mimeType: 'application/pdf',
              extension: 'pdf',
              virtualRecordId: 'virt-1',
            },
          ],
        },
      }
      const result = enterpriseSearchCreateSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should accept the universal agent chatMode ("agent", no strategy suffix)', () => {
      // Sent by the toolbar's "Agent" query mode when no specific custom
      // agent is selected -- `parseChatMode` (es_controller.ts) routes this
      // to `/api/v1/agent/agentIdPlaceholder/chat/stream`.
      const data = { body: { query: 'hello', chatMode: 'agent' } }
      const result = enterpriseSearchCreateSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    for (const effort of REASONING_EFFORT_VALUES) {
      it(`should accept reasoningEffort '${effort}' (modelFieldsSchema)`, () => {
        const data = { body: { query: 'hello', reasoningEffort: effort } }
        const result = enterpriseSearchCreateSchema.safeParse(data)
        expect(result.success).to.be.true
      })
    }

    it('should accept omitted reasoningEffort', () => {
      const data = { body: { query: 'hello' } }
      const result = enterpriseSearchCreateSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject an invalid reasoningEffort value', () => {
      const data = { body: { query: 'hello', reasoningEffort: 'ultra' } }
      const result = enterpriseSearchCreateSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should reject attachment entries missing recordId', () => {
      const data = {
        body: {
          query: 'test',
          attachments: [{ recordName: 'only-name' }],
        },
      }
      const result = enterpriseSearchCreateSchema.safeParse(data)
      expect(result.success).to.be.false
    })
  })

  describe('conversationIdParamsSchema', () => {
    it('should accept valid ObjectId', () => {
      const data = { params: { conversationId: '507f1f77bcf86cd799439011' } }
      const result = conversationIdParamsSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject invalid ObjectId', () => {
      const data = { params: { conversationId: 'invalid' } }
      const result = conversationIdParamsSchema.safeParse(data)
      expect(result.success).to.be.false
    })
  })

  describe('ASSIST1: the assistant routes declare the harness a turn asks for', () => {
    const id = '507f1f77bcf86cd799439011'
    const routes: Array<[string, (harness: unknown) => { success: boolean }]> = [
      ['new chat', (harness) => enterpriseSearchStreamCreateSchema.safeParse({ body: { query: 'q', chatMode: 'agent', harness } })],
      ['follow-up', (harness) => addMessageStreamParamsSchema.safeParse({ params: { conversationId: id }, body: { query: 'q', chatMode: 'agent', harness } })],
      ['regenerate', (harness) => regenerateAnswersParamsSchema.safeParse({ params: { conversationId: id, messageId: id }, body: { chatMode: 'agent', harness } })],
    ]
    for (const [route, parse] of routes) {
      it(`${route}: accepts durable, legacy or none, and refuses anything else`, () => {
        for (const harness of ['durable', 'legacy', undefined]) {
          expect(parse(harness).success, String(harness)).to.be.true
        }
        for (const harness of ['new', true, 1]) {
          expect(parse(harness).success, String(harness)).to.be.false
        }
      })
    }
  })

  describe('includeRetrievalContext', () => {
    // Zod strips unknown keys, so an undeclared field never reaches the
    // controller — the flag has to survive parsing to do anything at all.
    it('survives parsing on the universal stream route', () => {
      const result = enterpriseSearchStreamCreateSchema.safeParse({
        body: {
          query: 'hello',
          chatMode: UNIVERSAL_STREAM_CHAT_MODES[0],
          includeRetrievalContext: true,
        },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.includeRetrievalContext).to.equal(true)
      }
    })

    it('is optional, and absent means absent', () => {
      const result = enterpriseSearchStreamCreateSchema.safeParse({
        body: { query: 'hello', chatMode: UNIVERSAL_STREAM_CHAT_MODES[0] },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.includeRetrievalContext).to.equal(undefined)
      }
    })

    it('rejects a non-boolean', () => {
      const result = enterpriseSearchStreamCreateSchema.safeParse({
        body: {
          query: 'hello',
          chatMode: UNIVERSAL_STREAM_CHAT_MODES[0],
          includeRetrievalContext: 'yes',
        },
      })
      expect(result.success).to.be.false
    })
  })

  describe('keywordSearchBudget', () => {
    // Undeclared, Zod strips it and the short wait an MCP caller asked for
    // never reaches Python. All four stream routes an MCP chat uses take it.
    const valid = '507f1f77bcf86cd799439011'
    const routes = [
      ['new conversation', () => enterpriseSearchStreamCreateSchema, { chatMode: 'agent' }, {}],
      ['follow-up', () => addMessageStreamParamsSchema, { chatMode: 'agent' }, { conversationId: valid }],
      ['new agent conversation', () => agentStreamCreateSchema, { chatMode: 'quick' }, { agentKey: 'a1' }],
      ['agent follow-up', () => agentAddMessageParamsSchema, { chatMode: 'quick' }, { agentKey: 'a1', conversationId: valid }],
    ] as const

    for (const [name, schema, body, params] of routes) {
      it(`survives parsing on the ${name} route`, () => {
        const result = (schema() as z.ZodTypeAny).safeParse({
          params,
          body: { query: 'hello', ...body, keywordSearchBudget: 'short' },
        })
        expect(result.success, JSON.stringify(result.error?.issues)).to.be.true
        expect((result.data as { body: { keywordSearchBudget: string } }).body.keywordSearchBudget).to.equal('short')
      })
    }

    it('is optional, and rejects anything but short or full', () => {
      const parse = (extra: object) => enterpriseSearchStreamCreateSchema.safeParse({
        body: { query: 'hello', chatMode: 'agent', ...extra },
      })
      const absent = parse({})
      expect(absent.success).to.be.true
      if (absent.success) expect(absent.data.body.keywordSearchBudget).to.equal(undefined)
      expect(parse({ keywordSearchBudget: 'full' }).success).to.be.true
      expect(parse({ keywordSearchBudget: 'off' }).success).to.be.false
    })
  })

  describe('codeVectorScope', () => {
    // Undeclared, Zod strips it and a summary-only search never reaches Python: all four stream routes take it.
    const valid = '507f1f77bcf86cd799439011'
    const routes = [
      ['new conversation', () => enterpriseSearchStreamCreateSchema, { chatMode: 'agent' }, {}],
      ['follow-up', () => addMessageStreamParamsSchema, { chatMode: 'agent' }, { conversationId: valid }],
      ['new agent conversation', () => agentStreamCreateSchema, { chatMode: 'quick' }, { agentKey: 'a1' }],
      ['agent follow-up', () => agentAddMessageParamsSchema, { chatMode: 'quick' }, { agentKey: 'a1', conversationId: valid }],
    ] as const

    for (const [name, schema, body, params] of routes) {
      it(`survives parsing on the ${name} route`, () => {
        const result = (schema() as z.ZodTypeAny).safeParse({
          params,
          body: { query: 'hello', ...body, codeVectorScope: 'summary' },
        })
        expect(result.success, JSON.stringify(result.error?.issues)).to.be.true
        expect((result as { data: { body: { codeVectorScope?: string } } }).data.body.codeVectorScope).to.equal('summary')
      })
    }

    it('is optional on chat and search, and rejects anything but units or summary', () => {
      const chat = (extra: object) => enterpriseSearchStreamCreateSchema.safeParse({
        body: { query: 'hello', chatMode: 'agent', ...extra },
      })
      const search = (extra: object) => enterpriseSearchSearchSchema.safeParse({ body: { query: 'hello', ...extra } })
      for (const parse of [chat, search]) {
        const absent = parse({})
        expect(absent.success).to.be.true
        if (absent.success) expect(absent.data.body.codeVectorScope).to.equal(undefined)
        expect(parse({ codeVectorScope: 'units' }).success).to.be.true
        expect(parse({ codeVectorScope: 'summary' }).success).to.be.true
        expect(parse({ codeVectorScope: 'all' }).success).to.be.false
        expect(parse({ codeVectorScope: 'SUMMARY' }).success).to.be.false
      }
    })

    it('is documented on the chat, agent chat, search and retrieve requests of the spec', () => {
      const spec: any = yaml.load(
        fs.readFileSync(path.resolve(__dirname, '../../../../src/modules/api-docs/pipeshub-openapi.yaml'), 'utf8'),
      )
      for (const name of [
        'CreateConversationRequest', 'AddMessageRequest', 'AgentCreateConversationRequest',
        'AgentAddMessageRequest', 'SemanticSearchRequest', 'RetrieveRequest',
      ]) {
        const field = spec.components.schemas[name].properties.codeVectorScope
        expect(field, name).to.include({ type: 'string' })
        // The SDKs send a declared default with every request, so the description states it instead.
        expect(field, name).to.not.have.property('default')
        expect(field.description, name).to.include('`units` (the default')
        expect(field.enum, name).to.deep.equal(['units', 'summary'])
      }
    })
  })

  describe('forkConversationParamsSchema', () => {
    it('should accept valid conversation and message ids', () => {
      const result = forkConversationParamsSchema.safeParse({
        params: {
          conversationId: '507f1f77bcf86cd799439011',
          messageId: '507f1f77bcf86cd799439012',
        },
      })
      expect(result.success).to.be.true
    })

    it('should reject a missing message id', () => {
      const result = forkConversationParamsSchema.safeParse({
        params: { conversationId: '507f1f77bcf86cd799439011' },
      })
      expect(result.success).to.be.false
    })
  })

  describe('forkAgentConversationParamsSchema', () => {
    it('should accept valid agent, conversation, and message ids', () => {
      const result = forkAgentConversationParamsSchema.safeParse({
        params: {
          agentKey: 'agent-1',
          conversationId: '507f1f77bcf86cd799439011',
          messageId: '507f1f77bcf86cd799439012',
        },
      })
      expect(result.success).to.be.true
    })
  })

  describe('enterpriseSearchStreamCreateSchema — chatMode', () => {
    for (const chatMode of UNIVERSAL_STREAM_CHAT_MODES) {
      it(`should accept required universal stream chatMode ${chatMode}`, () => {
        const result = enterpriseSearchStreamCreateSchema.safeParse({
          body: { query: 'hello', chatMode },
        })
        expect(result.success).to.be.true
      })
    }

    for (const chatMode of ['quick', 'auto', 'deep', 'agent:auto']) {
      it(`should reject unsupported universal stream chatMode ${chatMode}`, () => {
        const result = enterpriseSearchStreamCreateSchema.safeParse({
          body: { query: 'hello', chatMode },
        })
        expect(result.success).to.be.false
      })
    }

    it('runs an omitted universal stream chatMode in agent mode', () => {
      const result = enterpriseSearchStreamCreateSchema.safeParse({
        body: { query: 'hello' },
      })
      expect(result.success).to.be.true
      expect((result as any).data.body.chatMode).to.equal('agent')
    })

    it('keeps the answer to a tool approval card', () => {
      const toolApproval = { approvalId: 'ap-1', decision: 'allow', remember: true }
      const result = enterpriseSearchStreamCreateSchema.safeParse({
        body: { query: 'Tool approval: allow', chatMode: 'agent', toolApproval },
      })
      expect(result.success).to.be.true
      expect((result as any).data.body.toolApproval).to.deep.equal(toolApproval)

      const agent = agentStreamCreateSchema.safeParse({
        params: { agentKey: 'a1' },
        body: { query: 'Tool approval: deny', chatMode: AGENT_CHAT_MODES[0], toolApproval: { approvalId: 'ap-2', decision: 'deny' } },
      })
      expect(agent.success).to.be.true
      expect((agent as any).data.body.toolApproval).to.deep.equal({ approvalId: 'ap-2', decision: 'deny' })
    })

    it('never takes the card\'s row from the caller: the turn guard sets it', () => {
      const conversationId = '650000000000000000000c01'
      const toolApproval = { approvalId: 'ap-1', decision: 'allow', cardRowId: '650000000000000000000a01' }
      for (const [route, result] of [
        ['chat', addMessageStreamParamsSchema.safeParse({ params: { conversationId }, body: { query: 'Tool approval: allow', chatMode: 'agent', toolApproval } })],
        ['agent', agentAddMessageParamsSchema.safeParse({ params: { agentKey: 'a1', conversationId }, body: { query: 'Tool approval: allow', chatMode: AGENT_CHAT_MODES[0], toolApproval } })],
      ] as const) {
        expect(result.success, route).to.be.true
        expect((result as any).data.body.toolApproval, route).to.deep.equal({ approvalId: 'ap-1', decision: 'allow' })
      }
    })

    it('refuses a decision a card doesn\'t offer', () => {
      for (const decision of ['run_anything', 'allow_once', 'allow_chat', 'always']) {
        const result = agentStreamCreateSchema.safeParse({
          params: { agentKey: 'a1' },
          body: { query: 'x', chatMode: AGENT_CHAT_MODES[0], toolApproval: { approvalId: 'ap-1', decision } },
        })
        expect(result.success, decision).to.be.false
      }
    })

    it('should leave the non-stream create schema backward compatible', () => {
      const result = enterpriseSearchCreateSchema.safeParse({
        body: { query: 'hello' },
      })
      expect(result.success).to.be.true
    })
  })

  describe('conversationTitleParamsSchema', () => {
    it('should accept valid title', () => {
      const data = {
        params: { conversationId: '507f1f77bcf86cd799439011' },
        body: { title: 'My Conversation' },
      }
      const result = conversationTitleParamsSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject title exceeding 200 chars', () => {
      const data = {
        params: { conversationId: '507f1f77bcf86cd799439011' },
        body: { title: 'a'.repeat(201) },
      }
      const result = conversationTitleParamsSchema.safeParse(data)
      expect(result.success).to.be.false
    })
  })

  describe('agentConversationParamsSchema', () => {
    it('should accept valid agent key and conversation id', () => {
      const data = {
        params: {
          agentKey: 'my-agent',
          conversationId: '507f1f77bcf86cd799439011',
        },
      }
      const result = agentConversationParamsSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject empty agent key', () => {
      const data = {
        params: { agentKey: '', conversationId: '507f1f77bcf86cd799439011' },
      }
      const result = agentConversationParamsSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should reject invalid conversation id', () => {
      const data = {
        params: { agentKey: 'a1', conversationId: 'not-an-objectid' },
      }
      const result = agentConversationParamsSchema.safeParse(data)
      expect(result.success).to.be.false
    })
  })

  describe('agentConversationTitleParamsSchema', () => {
    it('should accept valid title update', () => {
      const data = {
        params: {
          agentKey: 'agent-1',
          conversationId: '507f1f77bcf86cd799439011',
        },
        body: { title: 'Renamed chat' },
      }
      const result = agentConversationTitleParamsSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject empty title', () => {
      const data = {
        params: {
          agentKey: 'agent-1',
          conversationId: '507f1f77bcf86cd799439011',
        },
        body: { title: '' },
      }
      const result = agentConversationTitleParamsSchema.safeParse(data)
      expect(result.success).to.be.false
    })
  })

  describe('deleteAgentConversationParamsSchema', () => {
    it('should accept valid agent key and conversation id', () => {
      const data = {
        params: {
          agentKey: 'agent-1',
          conversationId: '507f1f77bcf86cd799439011',
        },
      }
      const result = deleteAgentConversationParamsSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject empty agent key', () => {
      const data = {
        params: {
          agentKey: '',
          conversationId: '507f1f77bcf86cd799439011',
        },
      }
      const result = deleteAgentConversationParamsSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should reject invalid conversation id', () => {
      const data = {
        params: {
          agentKey: 'agent-1',
          conversationId: 'not-an-objectid',
        },
      }
      const result = deleteAgentConversationParamsSchema.safeParse(data)
      expect(result.success).to.be.false
    })
  })

  describe('conversationShareParamsSchema', () => {
    it('should accept valid userIds array', () => {
      const data = {
        params: { conversationId: '507f1f77bcf86cd799439011' },
        body: { userIds: ['507f1f77bcf86cd799439012'] },
      }
      const result = conversationShareParamsSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject empty userIds array', () => {
      const data = {
        params: { conversationId: '507f1f77bcf86cd799439011' },
        body: { userIds: [] },
      }
      const result = conversationShareParamsSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    // R38AUTHZ-FU-1: a write share (OWD-19) once lost its level to a stripping validator and was stored as read.
    it('keeps accessLevel read or write, and refuses any other level or field rather than dropping it', () => {
      const params = { conversationId: '507f1f77bcf86cd799439011' }
      const userIds = ['507f1f77bcf86cd799439012']
      for (const accessLevel of ['read', 'write'] as const) {
        const result = conversationShareParamsSchema.safeParse({ params, body: { userIds, accessLevel } })
        expect(result.success, accessLevel).to.be.true
        expect(result.success && result.data.body.accessLevel).to.equal(accessLevel)
      }
      for (const body of [
        { userIds, accessLevel: 'WRITE' },
        { userIds, accessLevel: 'admin' },
        { userIds, accessLevel: ' write' },
        { userIds, accessLevel: true },
        { userIds, accessLevel: 'write', role: 'owner' },
      ]) {
        expect(conversationShareParamsSchema.safeParse({ params, body }).success, JSON.stringify(body)).to.be.false
      }
    })

    it('unshare takes only who to remove, and drops anything else', () => {
      const result = conversationUnshareParamsSchema.safeParse({
        params: { conversationId: '507f1f77bcf86cd799439011' },
        body: { userIds: ['507f1f77bcf86cd799439012'], accessLevel: 'write' },
      })
      expect(result.success).to.be.true
      expect(result.success && result.data.body).to.deep.equal({ userIds: ['507f1f77bcf86cd799439012'] })
    })
  })

  describe('agentConversationShareParamsSchema', () => {
    const params = { agentKey: 'agent-1', conversationId: '507f1f77bcf86cd799439011' }
    const user = '507f1f77bcf86cd799439012'

    it('accepts userIds with no access level, or an explicit read', () => {
      expect(agentConversationShareParamsSchema.safeParse({ params, body: { userIds: [user] } }).success).to.be.true
      expect(agentConversationShareParamsSchema.safeParse({ params, body: { userIds: [user], accessLevel: 'read' } }).success).to.be.true
    })

    it('rejects write access instead of silently dropping it', () => {
      const result = agentConversationShareParamsSchema.safeParse({ params, body: { userIds: [user], accessLevel: 'write' } })
      expect(result.success).to.be.false
    })

    it('rejects an unknown access level and unknown body fields', () => {
      expect(agentConversationShareParamsSchema.safeParse({ params, body: { userIds: [user], accessLevel: 'admin' } }).success).to.be.false
      expect(agentConversationShareParamsSchema.safeParse({ params, body: { userIds: [user], isShared: true } }).success).to.be.false
    })

    it('rejects an empty list, a malformed id and a missing list', () => {
      expect(agentConversationShareParamsSchema.safeParse({ params, body: { userIds: [] } }).success).to.be.false
      expect(agentConversationShareParamsSchema.safeParse({ params, body: { userIds: ['nope'] } }).success).to.be.false
      expect(agentConversationShareParamsSchema.safeParse({ params, body: {} }).success).to.be.false
    })

    it('caps how many users one request may name', () => {
      const ids = (n: number) => Array.from({ length: n }, (_, i) => user.slice(0, -2) + String(10 + (i % 90)))
      expect(agentConversationShareParamsSchema.safeParse({ params, body: { userIds: ids(50) } }).success).to.be.true
      expect(agentConversationShareParamsSchema.safeParse({ params, body: { userIds: ids(51) } }).success).to.be.false
    })

    it('requires a valid agent key and conversation id', () => {
      expect(agentConversationShareParamsSchema.safeParse({ params: { ...params, conversationId: 'x' }, body: { userIds: [user] } }).success).to.be.false
      expect(agentConversationShareParamsSchema.safeParse({ params: { conversationId: params.conversationId }, body: { userIds: [user] } }).success).to.be.false
    })
  })

  describe('agentConversationUnshareParamsSchema', () => {
    const params = { agentKey: 'agent-1', conversationId: '507f1f77bcf86cd799439011' }
    const user = '507f1f77bcf86cd799439012'

    it('accepts a list of user ids', () => {
      expect(agentConversationUnshareParamsSchema.safeParse({ params, body: { userIds: [user] } }).success).to.be.true
    })

    it('rejects an empty list, a malformed id and unknown body fields', () => {
      expect(agentConversationUnshareParamsSchema.safeParse({ params, body: { userIds: [] } }).success).to.be.false
      expect(agentConversationUnshareParamsSchema.safeParse({ params, body: { userIds: ['nope'] } }).success).to.be.false
      expect(agentConversationUnshareParamsSchema.safeParse({ params, body: { userIds: [user], accessLevel: 'read' } }).success).to.be.false
    })
  })

  describe('listAgentsQuerySchema', () => {
    it('should apply documented defaults for omitted sort params', () => {
      const result = listAgentsQuerySchema.safeParse({ query: {} })
      expect(result.success).to.be.true
      expect(result.data?.query).to.deep.equal({
        page: 1,
        limit: 20,
        sort_by: 'updatedAtTimestamp',
        sort_order: 'desc',
      })
    })

    it('should accept and preserve all supported query params', () => {
      const result = listAgentsQuerySchema.safeParse({
        query: {
          page: '2',
          limit: '50',
          search: ' roadmap ',
          sort_by: ' createdAtTimestamp ',
          sort_order: 'asc',
        },
      })

      expect(result.success).to.be.true
      expect(result.data?.query).to.deep.equal({
        page: 2,
        limit: 50,
        search: 'roadmap',
        sort_by: 'createdAtTimestamp',
        sort_order: 'asc',
      })
    })

    it('takes any text as a search word: it is only compared with names', () => {
      for (const search of ['<b>', 'onboarding=2026', '50 %x']) {
        expect(listAgentsQuerySchema.safeParse({ query: { search } }).data?.query.search).to.equal(search)
      }
    })
  })

  describe('getWebSearchProviderUsageRequestSchema', () => {
    it('should normalize a valid provider path param', () => {
      const result = getWebSearchProviderUsageRequestSchema.safeParse({
        params: { provider: '  Serper  ' },
        query: {},
      })

      expect(result.success).to.be.true
      expect(result.data?.params.provider).to.equal('serper')
      expect(result.data?.query).to.deep.equal({})
    })

    it('should reject an empty provider path param', () => {
      const result = getWebSearchProviderUsageRequestSchema.safeParse({
        params: { provider: '   ' },
        query: {},
      })

      expect(result.success).to.be.false
    })

    it('should reject unexpected query params', () => {
      const result = getWebSearchProviderUsageRequestSchema.safeParse({
        params: { provider: 'tavily' },
        query: { page: '1' },
      })

      expect(result.success).to.be.false
    })
  })

  describe('getModelUsageRequestSchema', () => {
    it('should trim a valid model_key path param', () => {
      const result = getModelUsageRequestSchema.safeParse({
        params: { model_key: '  f3a4b5b6-5b6c-4e85-9097-3202cfe696fc  ' },
        query: {},
      })

      expect(result.success).to.be.true
      expect(result.data?.params.model_key).to.equal(
        'f3a4b5b6-5b6c-4e85-9097-3202cfe696fc',
      )
      expect(result.data?.query).to.deep.equal({})
    })

    it('should reject an empty model_key path param', () => {
      const result = getModelUsageRequestSchema.safeParse({
        params: { model_key: '   ' },
        query: {},
      })

      expect(result.success).to.be.false
    })

    it('should reject unexpected query params', () => {
      const result = getModelUsageRequestSchema.safeParse({
        params: { model_key: 'model-1' },
        query: { page: '1' },
      })

      expect(result.success).to.be.false
    })
  })

  describe('messageIdParamsSchema', () => {
    it('should accept valid messageId', () => {
      const data = { params: { messageId: '507f1f77bcf86cd799439011' } }
      const result = messageIdParamsSchema.safeParse(data)
      expect(result.success).to.be.true
    })
  })

  it('replaces half an emoji in a question, and keeps a whole one', () => {
    for (const schema of [enterpriseSearchSearchSchema, enterpriseSearchRetrieveSchema, enterpriseSearchCreateSchema]) {
      const query = (sent: string) => (schema.parse({ body: { query: sent } }).body as { query: string }).query
      expect(query('contratto \ud83d scaduto')).to.equal('contratto \ufffd scaduto')
      expect(query('contratto \ud83d\ude00 è')).to.equal('contratto \ud83d\ude00 è')
    }
  })

  describe('enterpriseSearchSearchSchema', () => {
    it('should accept valid search body', () => {
      const data = { body: { query: 'test query' } }
      const result = enterpriseSearchSearchSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject empty query', () => {
      const data = { body: { query: '' } }
      const result = enterpriseSearchSearchSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('rejects a query of only spaces', () => {
      expect(enterpriseSearchSearchSchema.safeParse({ body: { query: '  \n ' } }).success).to.be.false
    })

    it('keeps a projectId, so a search can run inside a project', () => {
      const result = enterpriseSearchSearchSchema.safeParse({ body: { query: 'q', projectId: '507f1f77bcf86cd799439011' } })
      expect(result.success && result.data.body.projectId).to.equal('507f1f77bcf86cd799439011')
    })

    it('rejects a projectId that is not a project id', () => {
      for (const projectId of ['', 'not-an-id', 123]) {
        expect(enterpriseSearchSearchSchema.safeParse({ body: { query: 'q', projectId } }).success, String(projectId)).to.be.false
      }
    })

    it('should reject a query over 100000 characters, like a chat question', () => {
      const data = { body: { query: 'a'.repeat(100001) } }
      const result = enterpriseSearchSearchSchema.safeParse(data)
      expect(result.success).to.be.false
      expect(result.error!.issues.map((i) => i.message)).to.include(
        'Search query exceeds maximum length of 100000 characters',
      )
    })

    it('should accept a query of exactly 100000 characters', () => {
      const data = { body: { query: 'a'.repeat(100000) } }
      const result = enterpriseSearchSearchSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('applies the documented default limit of 10 when none is sent', () => {
      const result = enterpriseSearchSearchSchema.safeParse({ body: { query: 'q' } })
      expect(result.success && result.data.body.limit).to.equal(10)
    })

    for (const limit of [1, 10, 50, 100]) {
      it(`keeps a limit of ${limit}`, () => {
        const result = enterpriseSearchSearchSchema.safeParse({ body: { query: 'q', limit } })
        expect(result.success && result.data.body.limit).to.equal(limit)
      })
    }

    for (const limit of [0, 101, 2.5]) {
      it(`rejects a limit of ${limit}`, () => {
        expect(enterpriseSearchSearchSchema.safeParse({ body: { query: 'q', limit } }).success).to.be.false
      })
    }

    it('keeps optional created and updated date bounds', () => {
      const data = {
        body: {
          query: 'q',
          createdAfter: '2026-01-01',
          createdBefore: '2026-03-31T23:59:59Z',
          modifiedAfter: ' 2026-09-01 ',
          modifiedBefore: '2026-09-30T12:00:00+05:30',
        },
      }
      const result = enterpriseSearchSearchSchema.safeParse(data)
      expect(result.success).to.be.true
      expect(result.data!.body).to.include({
        createdAfter: '2026-01-01',
        createdBefore: '2026-03-31T23:59:59Z',
        modifiedAfter: '2026-09-01',
        modifiedBefore: '2026-09-30T12:00:00+05:30',
      })
    })

    it('keeps rewriteQuery when the caller sets it, and leaves it out otherwise', () => {
      for (const rewriteQuery of [true, false]) {
        const result = enterpriseSearchSearchSchema.safeParse({ body: { query: 'q', rewriteQuery } })
        expect(result.success).to.be.true
        expect(result.data!.body.rewriteQuery).to.equal(rewriteQuery)
      }
      const omitted = enterpriseSearchSearchSchema.safeParse({ body: { query: 'q' } })
      expect(omitted.success).to.be.true
      expect(omitted.data!.body).to.not.have.property('rewriteQuery')
    })

    it('keeps saveHistory when the caller sets it, and refuses one that is not a boolean', () => {
      for (const saveHistory of [true, false]) {
        const result = enterpriseSearchSearchSchema.safeParse({ body: { query: 'q', saveHistory } })
        expect(result.success).to.be.true
        expect(result.data!.body.saveHistory).to.equal(saveHistory)
      }
      for (const saveHistory of ['false', 0, null]) {
        const result = enterpriseSearchSearchSchema.safeParse({ body: { query: 'q', saveHistory } })
        expect(result.success, JSON.stringify(saveHistory)).to.be.false
      }
    })

    it('rejects a rewriteQuery that is not a boolean', () => {
      for (const rewriteQuery of ['false', 0, null]) {
        const result = enterpriseSearchSearchSchema.safeParse({ body: { query: 'q', rewriteQuery } })
        expect(result.success, JSON.stringify(rewriteQuery)).to.be.false
      }
    })

    it('keeps timeline when the caller sets it, and leaves it out otherwise', () => {
      for (const timeline of ['created', 'modified', 'off']) {
        const result = enterpriseSearchSearchSchema.safeParse({ body: { query: 'q', timeline } })
        expect(result.success).to.be.true
        expect(result.data!.body.timeline).to.equal(timeline)
      }
      const omitted = enterpriseSearchSearchSchema.safeParse({ body: { query: 'q' } })
      expect(omitted.success).to.be.true
      expect(omitted.data!.body).to.not.have.property('timeline')
    })

    it('rejects a timeline that is not created, modified or off', () => {
      for (const timeline of ['updated', '', 'none', true, false, null, 1]) {
        const result = enterpriseSearchSearchSchema.safeParse({ body: { query: 'q', timeline } })
        expect(result.success, JSON.stringify(timeline)).to.be.false
      }
    })

    it('rejects an empty or overlong date bound', () => {
      for (const modifiedAfter of ['', '   ', '2'.repeat(65)]) {
        const result = enterpriseSearchSearchSchema.safeParse({ body: { query: 'q', modifiedAfter } })
        expect(result.success, JSON.stringify(modifiedAfter)).to.be.false
      }
    })

    it('should strip model fields from body (semantic search schema is query-centric)', () => {
      const data = {
        body: {
          query: 'contracts',
          modelKey: 'should-not-appear',
          modelName: 'gpt',
        },
      }
      const result = enterpriseSearchSearchSchema.safeParse(data)
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body).to.not.have.property('modelKey')
        expect(result.data.body).to.not.have.property('modelName')
      }
    })

    it('should accept entityFilters', () => {
      const data = {
        body: {
          query: 'invoices',
          filters: {
            entityFilters: {
              kinds: ['currency'],
              mentionedDate: { from: 1, to: 2 },
              amount: { min: 10, max: 20, currency: 'USD' },
            },
          },
        },
      }
      const result = enterpriseSearchSearchSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should normalise kinds and currency and accept ISO dates', () => {
      const data = {
        body: {
          query: 'invoices',
          filters: {
            entityFilters: {
              kinds: [' Person ', 'CURRENCY'],
              mentionedDate: { from: '2026-03-01', to: '2026-04-01T00:00:00Z' },
              amount: { min: 10, currency: 'usd' },
              percent: { min: 0.1, max: 0.2 },
            },
          },
        },
      }
      const result = enterpriseSearchSearchSchema.safeParse(data)
      expect(result.success).to.be.true
      const filters = result.success ? result.data.body.filters?.entityFilters : undefined
      expect(filters?.kinds).to.deep.equal(['person', 'currency'])
      expect(filters?.amount?.currency).to.equal('USD')
      expect(filters?.mentionedDate).to.deep.equal({ from: 1772323200000, to: 1775001600000 })
    })

    for (const [label, entityFilters] of [
      ['an unknown kind', { kinds: ['spaceship'] }],
      ['a blank name', { name: '   ' }],
      ['a currency that is not an ISO code', { amount: { min: 1, currency: 'dollars' } }],
      ['a date that is neither epoch nor ISO', { mentionedDate: { from: 'last tuesday' } }],
      ['an entity id that is not a uuid', { entityIds: ['not-a-uuid'] }],
      ['an infinite amount', { amount: { min: Infinity } }],
    ] as const) {
      it(`should reject ${label}`, () => {
        const data = { body: { query: 'invoices', filters: { entityFilters } } }
        expect(enterpriseSearchSearchSchema.safeParse(data).success).to.be.false
      })
    }

    it('should reserve filters.where', () => {
      const data = { body: { query: 'invoices', filters: { where: { and: [] } } } }
      expect(enterpriseSearchSearchSchema.safeParse(data).success).to.be.false
    })

    it('should reject a date range whose start is after its end', () => {
      const data = {
        body: {
          query: 'invoices',
          filters: { entityFilters: { mentionedDate: { from: 5, to: 1 } } },
        },
      }
      const result = enterpriseSearchSearchSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    const nodeId = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, '0')}`

    it('should keep a selection below app level', () => {
      const filters = {
        apps: [nodeId(1)],
        recordGroups: [nodeId(2)],
        records: [nodeId(3)],
        recordsExact: [nodeId(4)],
      }
      const result = enterpriseSearchSearchSchema.safeParse({ body: { query: 'q', filters } })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.filters).to.deep.equal(filters)
      }
    })

    it('should reject a selected id that is not a UUID', () => {
      const result = enterpriseSearchSearchSchema.safeParse({
        body: { query: 'q', filters: { records: ['not-a-uuid'] } },
      })
      expect(result.success).to.be.false
    })

    it('should refuse a filter key it does not know, listing the allowed keys', () => {
      const result = enterpriseSearchSearchSchema.safeParse({
        body: { query: 'q', filters: { records: [nodeId(1)], allowedApps: [nodeId(2)], status: ['open'] } },
      })
      expect(result.success).to.be.false
      if (!result.success) {
        const message = result.error.issues[0]!.message
        expect(message).to.contain('Unknown filter key(s): allowedApps, status')
        for (const key of REQUEST_FILTER_KEYS) expect(message).to.contain(key)
      }
    })

    it('should refuse object prototype names as filter keys', () => {
      const filters = JSON.parse('{"toString": [], "constructor": [], "__proto__": []}')
      const result = enterpriseSearchSearchSchema.safeParse({ body: { query: 'q', filters } })
      expect(result.success).to.be.false
      if (!result.success) {
        expect(result.error.issues[0]!.message).to.contain('Unknown filter key(s): toString, constructor')
      }
    })

    it('should keep every known filter key as sent', () => {
      const filters = {
        apps: [nodeId(1)],
        recordGroups: [nodeId(2)],
      }
      const result = enterpriseSearchSearchSchema.safeParse({ body: { query: 'q', filters } })
      expect(result.success).to.be.true
      if (result.success) expect(result.data.body.filters).to.deep.equal(filters)
    })

    it('should refuse a known filter key of the wrong type', () => {
      const result = enterpriseSearchSearchSchema.safeParse({
        body: { query: 'q', filters: { apps: nodeId(1) } },
      })
      expect(result.success).to.be.false
    })

    it('should refuse internal-only taxonomy keys', () => {
      const result = enterpriseSearchSearchSchema.safeParse({
        body: { query: 'q', filters: { departments: ['Finance'] } },
      })
      expect(result.success).to.be.false
    })

    it('should list the same filter keys as the OpenAPI Filters schema', () => {
      const spec = yaml.load(
        fs.readFileSync(path.resolve(__dirname, '../../../../src/modules/api-docs/pipeshub-openapi.yaml'), 'utf8'),
      ) as { components: { schemas: { Filters: { properties: object } } } }
      expect(Object.keys(spec.components.schemas.Filters.properties).filter((k) => k !== 'where').sort()).to.deep.equal(
        [...REQUEST_FILTER_KEYS].sort(),
      )
    })

    describe('people filters', () => {
      type Case = {
        name: string
        filters: Record<string, unknown>
        valid: boolean
        field?: string
        normalized?: Record<string, unknown>
        mustNotContain?: string
      }
      const cases = JSON.parse(
        fs.readFileSync(path.resolve(__dirname, '../../../contract/people-filter-cases.json'), 'utf8'),
      ) as Case[]
      const fieldOf = (issuePath: PropertyKey[]): string =>
        issuePath.reduce<string>(
          (out, part) => (typeof part === 'number' ? `${out}[${part}]` : `${out}.${String(part)}`),
          'filters',
        )

      it('should hold at least thirty cases', () => {
        expect(cases.length).to.be.at.least(30)
      })

      it('people filter cases match the shared table', () => {
        for (const c of cases) {
          const result = requestFiltersSchema.safeParse(c.filters)
          expect(result.success, c.name).to.equal(c.valid)
          if (result.success) {
            if (c.normalized) expect(result.data, c.name).to.deep.equal(c.normalized)
          } else {
            const fields = result.error.issues.map((issue) => fieldOf(issue.path))
            expect(fields, c.name).to.include(c.field)
            if (c.mustNotContain) {
              const formatted = JSON.stringify(ValidationUtils.formatZodError(result.error))
              expect(formatted, c.name).to.not.contain(c.mustNotContain)
            }
          }
        }
      })

      it('should not echo a refused value or key in the formatted error', () => {
        const secret = 'priya@example.com'
        const result = requestFiltersSchema.safeParse({
          people: [
            { roles: ['author'], emails: [`${secret}x`], [secret]: 1 },
            { roles: [secret], self: true },
          ],
        })
        expect(result.success).to.equal(false)
        if (result.success) return
        const formatted = JSON.stringify(ValidationUtils.formatZodError(result.error))
        expect(formatted).to.not.contain(secret)
        expect(formatted).to.not.contain('priya')
      })

      it('self is a boolean only', () => {
        for (const self of ['u-123', 'true', 1, 0, null, {}, []]) {
          const result = enterpriseSearchSearchSchema.safeParse({
            body: { query: 'q', filters: { people: [{ roles: ['author'], self }] } },
          })
          expect(result.success, JSON.stringify(self)).to.equal(false)
        }
        expect(
          enterpriseSearchSearchSchema.safeParse({
            body: { query: 'q', filters: { people: [{ roles: ['author'], self: true }] } },
          }).success,
        ).to.equal(true)
      })

      // A person refines the sources picked: 200 sources and a people filter are not refused, in search or chat.
      it('people ids do not count toward the 200 cap, sources still do', () => {
        const withPeople = (sources: number) => ({
          apps: Array.from({ length: sources }, (_, i) => nodeId(i)),
          people: [
            { roles: ['author'], ids: ['p1'] },
            { roles: ['editor'], ids: ['p2'] },
          ],
        })
        const parse = (filters: unknown) => [
          enterpriseSearchSearchSchema.safeParse({ body: { query: 'q', filters } }).success,
          enterpriseSearchStreamCreateSchema.safeParse({ body: { query: 'q', filters } }).success,
        ]
        expect(parse(withPeople(200))).to.deep.equal([true, true])
        expect(parse(withPeople(201))).to.deep.equal([false, false])
      })

      it('should send the same people through search and the chat schemas', () => {
        const filters = { people: [{ roles: ['Author'], emails: [' A@X.io '] }] }
        const expected = { people: [{ roles: ['author'], emails: ['a@x.io'] }] }
        const search = enterpriseSearchSearchSchema.safeParse({ body: { query: 'q', filters } })
        const create = enterpriseSearchCreateSchema.safeParse({ body: { query: 'q', filters } })
        expect(search.success).to.equal(true)
        expect(create.success).to.equal(true)
        if (search.success) expect(search.data.body.filters).to.deep.equal(expected)
        if (create.success) expect(create.data.body.filters).to.deep.equal(expected)
      })
    })

    it('should accept 200 selected ids and reject 201, counted across keys', () => {
      const ids = Array.from({ length: 200 }, (_, i) => nodeId(i))
      const atLimit = { apps: ids.slice(0, 50), records: ids.slice(50) }
      expect(
        enterpriseSearchSearchSchema.safeParse({ body: { query: 'q', filters: atLimit } }).success,
      ).to.be.true
      const overLimit = { ...atLimit, recordsExact: [nodeId(999)] }
      expect(
        enterpriseSearchSearchSchema.safeParse({ body: { query: 'q', filters: overLimit } }).success,
      ).to.be.false
    })
  })

  describe('addMessageParamsSchema', () => {
    it('should keep whether the question’s project chat was narrowed', () => {
      const appliedFilters = { apps: [], kb: [], narrowed: false }
      const result = addMessageParamsSchema.safeParse({
        params: { conversationId: '507f1f77bcf86cd799439011' },
        body: { query: 'follow up', appliedFilters },
      })
      expect(result.success).to.be.true
      if (result.success) expect(result.data.body.appliedFilters).to.deep.equal(appliedFilters)
    })

    it('should keep which sources named with @ were picked for the chat too', () => {
      const appliedFilters = { apps: [{ id: 'a1', mentioned: true, picked: true }], kb: [] }
      const result = addMessageParamsSchema.safeParse({
        params: { conversationId: '507f1f77bcf86cd799439011' },
        body: { query: 'follow up', appliedFilters },
      })
      expect(result.success).to.be.true
      if (result.success) expect(result.data.body.appliedFilters).to.deep.equal(appliedFilters)
    })

    it('should accept attachments and chatMode with query', () => {
      const data = {
        params: { conversationId: '507f1f77bcf86cd799439011' },
        body: {
          query: 'follow up',
          chatMode: 'internal_search',
          attachments: [{ recordId: 'aaaaaaaaaaaaaaaaaaaaaaaa' }],
        },
      }
      const result = addMessageParamsSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should accept the universal agent chatMode ("agent", no strategy suffix)', () => {
      const data = {
        params: { conversationId: '507f1f77bcf86cd799439011' },
        body: { query: 'follow up', chatMode: 'agent' },
      }
      const result = addMessageParamsSchema.safeParse(data)
      expect(result.success).to.be.true
    })
  })

  describe('follow-up query length', () => {
    const params = { conversationId: '507f1f77bcf86cd799439011' }
    const tooLong = 'a'.repeat(100001)
    const message = 'Query exceeds maximum length of 100000 characters'

    const followUpSchemas = [
      ['addMessageParamsSchema', addMessageParamsSchema, {}],
      ['addMessageStreamParamsSchema', addMessageStreamParamsSchema, { chatMode: 'internal_search' }],
      ['agentAddMessageParamsSchema', agentAddMessageParamsSchema, { chatMode: 'quick' }],
    ] as const

    for (const [name, schema, extra] of followUpSchemas) {
      it(`${name} refuses a query over 100000 characters like a new chat does`, () => {
        const result = (schema as z.ZodTypeAny).safeParse({
          params: { ...params, agentKey: 'agent-1' },
          body: { query: tooLong, ...extra },
        })
        expect(result.success).to.be.false
        expect(result.error!.issues.map((i: z.ZodIssue) => i.message)).to.include(message)
      })

      it(`${name} accepts a query of exactly 100000 characters`, () => {
        const result = (schema as z.ZodTypeAny).safeParse({
          params: { ...params, agentKey: 'agent-1' },
          body: { query: 'a'.repeat(100000), ...extra },
        })
        expect(result.success).to.be.true
      })
    }

    it('a new chat gives the same message for the same query', () => {
      const result = enterpriseSearchCreateSchema.safeParse({ body: { query: tooLong } })
      expect(result.success).to.be.false
      expect(result.error!.issues.map((i) => i.message)).to.include(message)
    })
  })

  describe('addMessageStreamParamsSchema — chatMode', () => {
    const params = { conversationId: '507f1f77bcf86cd799439011' }

    for (const chatMode of UNIVERSAL_STREAM_CHAT_MODES) {
      it(`should accept required universal follow-up chatMode ${chatMode}`, () => {
        const result = addMessageStreamParamsSchema.safeParse({
          params,
          body: { query: 'follow up', chatMode },
        })
        expect(result.success).to.be.true
      })
    }

    it('runs an omitted universal follow-up chatMode in agent mode', () => {
      const result = addMessageStreamParamsSchema.safeParse({
        params,
        body: { query: 'follow up' },
      })
      expect(result.success).to.be.true
      expect((result as any).data.body.chatMode).to.equal('agent')
    })

    it('should leave the non-stream add-message schema backward compatible', () => {
      const result = addMessageParamsSchema.safeParse({
        params,
        body: { query: 'follow up' },
      })
      expect(result.success).to.be.true
    })
  })

  describe('regenerateAnswersParamsSchema', () => {
    it('should accept optional chatMode on regenerate body', () => {
      const data = {
        params: {
          conversationId: '507f1f77bcf86cd799439011',
          messageId: '507f1f77bcf86cd799439012',
        },
        body: { chatMode: 'agent', filters: {} },
      }
      const result = regenerateAnswersParamsSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    const regenParams = {
      conversationId: '507f1f77bcf86cd799439011',
      messageId: '507f1f77bcf86cd799439012',
    }

    // The route passes it to applyProjectScope, as a send does: without it the turn is the whole project again.
    it('keeps noSources on the regenerate body', () => {
      const result = regenerateAnswersParamsSchema.safeParse({
        params: regenParams,
        body: { filters: { apps: [], kb: [] }, noSources: true },
      })
      expect(result.success && result.data.body.noSources).to.equal(true)
    })

    it('keeps an edited question on the regenerate body', () => {
      const result = regenerateAnswersParamsSchema.safeParse({
        params: regenParams,
        body: { query: 'Edited question', filters: {} },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.query).to.equal('Edited question')
      }
    })

    it('still accepts a regenerate body without a question', () => {
      const result = regenerateAnswersParamsSchema.safeParse({ params: regenParams, body: {} })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.query).to.be.undefined
      }
    })

    it('rejects an empty edited question', () => {
      const result = regenerateAnswersParamsSchema.safeParse({ params: regenParams, body: { query: '' } })
      expect(result.success).to.be.false
    })

    it('rejects an edited question over the length limit', () => {
      const result = regenerateAnswersParamsSchema.safeParse({
        params: regenParams,
        body: { query: 'a'.repeat(100001) },
      })
      expect(result.success).to.be.false
    })

    const file = { recordId: 'rec-1', recordName: 'a.pdf', mimeType: 'application/pdf', extension: 'pdf', virtualRecordId: 'v-1' }

    it('keeps the files of an edited question on the regenerate body', () => {
      const result = regenerateAnswersParamsSchema.safeParse({
        params: regenParams,
        body: { query: 'Edited question', attachments: [file] },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.attachments).to.deep.equal([file])
      }
    })

    it('accepts an empty list of files, which removes them all', () => {
      const result = regenerateAnswersParamsSchema.safeParse({ params: regenParams, body: { attachments: [] } })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.attachments).to.deep.equal([])
      }
    })

    it('leaves the files undefined when the body has none', () => {
      const result = regenerateAnswersParamsSchema.safeParse({ params: regenParams, body: { query: 'Edited question' } })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.attachments).to.be.undefined
      }
    })

    it('rejects a file without a record id', () => {
      const result = regenerateAnswersParamsSchema.safeParse({
        params: regenParams,
        body: { attachments: [{ recordName: 'a.pdf' }] },
      })
      expect(result.success).to.be.false
    })

    it('rejects more files than a message can carry', () => {
      const result = regenerateAnswersParamsSchema.safeParse({
        params: regenParams,
        body: { attachments: Array.from({ length: 11 }, (_, i) => ({ ...file, recordId: 'rec-' + i })) },
      })
      expect(result.success).to.be.false
    })

    it('accepts ten files', () => {
      const result = regenerateAnswersParamsSchema.safeParse({
        params: regenParams,
        body: { attachments: Array.from({ length: 10 }, (_, i) => ({ ...file, recordId: 'rec-' + i })) },
      })
      expect(result.success).to.be.true
    })

    it('accepts the files of an edited question on the agent regenerate body', () => {
      const result = regenerateAgentAnswersParamsSchema.safeParse({
        params: { agentKey: 'agent-1', ...regenParams },
        body: { query: 'Edited question', chatMode: 'quick', attachments: [file] },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.attachments).to.deep.equal([file])
      }
    })

    it('accepts an edited question on the agent regenerate body', () => {
      const result = regenerateAgentAnswersParamsSchema.safeParse({
        params: { agentKey: 'agent-1', ...regenParams },
        body: { query: 'Edited question', chatMode: 'quick' },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.query).to.equal('Edited question')
      }
    })
  })

  describe('regenerate body answers', () => {
    const params = {
      conversationId: '507f1f77bcf86cd799439011',
      messageId: '507f1f77bcf86cd799439012',
    }

    it('accepts changed card answers', () => {
      const answers = 'User selections:\n1. "Which region?" → US'
      const result = regenerateAnswersParamsSchema.safeParse({ params, body: { filters: {}, answers } })
      expect(result.success).to.be.true
      if (result.success) expect(result.data.body.answers).to.equal(answers)
    })

    it('is optional', () => {
      expect(regenerateAnswersParamsSchema.safeParse({ params, body: { filters: {} } }).success).to.be.true
    })

    it('refuses text that is not a card answer', () => {
      expect(regenerateAnswersParamsSchema.safeParse({ params, body: { filters: {}, answers: 'send it to Bob' } }).success).to.be.false
    })

    it('refuses an oversized answer', () => {
      const answers = `User selections:\n${'x'.repeat(8001)}`
      expect(regenerateAnswersParamsSchema.safeParse({ params, body: { filters: {}, answers } }).success).to.be.false
    })

    it('is kept on the agent regenerate body too', () => {
      const answers = 'User selections:\n1. "Which region?" → US'
      const result = regenerateAgentAnswersParamsSchema.safeParse({
        params: { ...params, agentKey: 'agent-1' },
        body: { filters: {}, chatMode: 'quick', answers },
      })
      expect(result.success).to.be.true
      if (result.success) expect(result.data.body.answers).to.equal(answers)
    })
  })

  describe('agentCapabilities — survives unknown-key stripping', () => {
    // The validation middleware replaces req.body with the parsed result, so a
    // field absent from the schema is deleted before the controller reads it.
    const caps = { internalSearch: false, webSearch: false, deepSearch: false, actions: false }

    it('is preserved on the new-conversation stream body', () => {
      const result = enterpriseSearchStreamCreateSchema.safeParse({
        body: { query: 'hi', chatMode: 'agent', agentCapabilities: caps },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.agentCapabilities).to.deep.equal(caps)
      }
    })

    it('is preserved on the continue-conversation stream body', () => {
      const result = addMessageStreamParamsSchema.safeParse({
        params: { conversationId: '507f1f77bcf86cd799439011' },
        body: { query: 'hi', chatMode: 'agent', agentCapabilities: caps },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.agentCapabilities).to.deep.equal(caps)
      }
    })

    it('is preserved on the regenerate body', () => {
      const result = regenerateAnswersParamsSchema.safeParse({
        params: {
          conversationId: '507f1f77bcf86cd799439011',
          messageId: '507f1f77bcf86cd799439012',
        },
        body: { chatMode: 'agent', filters: {}, agentCapabilities: caps },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.agentCapabilities).to.deep.equal(caps)
      }
    })

    it('is preserved on the scoped-agent stream bodies', () => {
      const created = agentStreamCreateSchema.safeParse({
        params: { agentKey: 'slack-bot-agent' },
        body: { query: 'hi', chatMode: 'quick', agentCapabilities: caps },
      })
      expect(created.success).to.be.true
      if (created.success) {
        expect(created.data.body.agentCapabilities).to.deep.equal(caps)
      }

      const followUp = agentAddMessageParamsSchema.safeParse({
        params: {
          agentKey: 'slack-bot-agent',
          conversationId: '507f1f77bcf86cd799439011',
        },
        body: { query: 'hi', chatMode: 'quick', agentCapabilities: caps },
      })
      expect(followUp.success).to.be.true
      if (followUp.success) {
        expect(followUp.data.body.agentCapabilities).to.deep.equal(caps)
      }
    })

    it('accepts a partial object (missing flags mean enabled downstream)', () => {
      const result = enterpriseSearchCreateSchema.safeParse({
        body: { query: 'hi', agentCapabilities: { internalSearch: false } },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.agentCapabilities).to.deep.equal({
          internalSearch: false,
        })
      }
    })

    it('stays undefined when the client omits it', () => {
      const result = enterpriseSearchCreateSchema.safeParse({
        body: { query: 'hi' },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.agentCapabilities).to.be.undefined
      }
    })

    it('rejects a non-object value', () => {
      const result = enterpriseSearchCreateSchema.safeParse({
        body: { query: 'hi', agentCapabilities: 'yes' },
      })
      expect(result.success).to.be.false
    })
  })

  it('refuses more than 1024 actions on every turn schema, before a turn is stored', () => {
    const params = { agentKey: 'a1', conversationId: '507f1f77bcf86cd799439011' }
    const tools = Array.from({ length: 1025 }, (_, i) => `t.${i}`)
    for (const schema of [
      enterpriseSearchStreamCreateSchema,
      addMessageStreamParamsSchema,
      agentStreamCreateSchema,
      agentAddMessageParamsSchema,
      agentCreateConversationSchema,
      agentAddMessageSchema,
    ]) {
      expect(schema.safeParse({ params, body: { query: 'q', tools: tools.slice(1) } }).success).to.be.true
      const refused = schema.safeParse({ params, body: { query: 'q', tools } })
      expect(refused.error?.issues[0]?.message).to.equal(
        'Too many actions: maximum 1024 actions are allowed per request.',
      )
    }
  })

  describe('agent stream schemas — attachments', () => {
    it('should accept agent create body with attachments via enterpriseSearchCreateBodySchema', () => {
      const data = {
        params: { agentKey: 'slack-bot-agent' },
        body: {
          query: 'hello',
          chatMode: 'quick',
          attachments: [{ recordId: 'bbbbbbbbbbbbbbbbbbbbbbbb' }],
        },
      }
      const result = agentStreamCreateSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should accept agent add-message body with attachments', () => {
      const data = {
        params: {
          agentKey: 'slack-bot-agent',
          conversationId: '507f1f77bcf86cd799439011',
        },
        body: {
          query: 'more',
          chatMode: 'quick',
          attachments: [{ recordId: 'cccccccccccccccccccccccc' }],
        },
      }
      const result = agentAddMessageParamsSchema.safeParse(data)
      expect(result.success).to.be.true
    })
  })

  describe('agentStreamCreateSchema — chatMode', () => {
    const validParams = { agentKey: 'slack-bot-agent' }

    // LAT1 OR-11: every agent mode on the existing routes; the server routes each.
    it('should accept every agent chat mode', () => {
      expect(AGENT_CHAT_MODES).to.deep.equal(['quick', 'auto', 'react', 'deep', 'planExecute', 'verification'])
      for (const chatMode of AGENT_CHAT_MODES) {
        const result = agentStreamCreateSchema.safeParse({
          params: validParams,
          body: { query: 'hello', chatMode },
        })
        expect(result.success, chatMode).to.be.true
      }
    })

    for (const chatMode of ['internal_search', 'web_search', 'agent', 'image', 'Quick']) {
      it(`should reject unsupported agent chatMode ${chatMode}`, () => {
        const result = agentStreamCreateSchema.safeParse({
          params: validParams,
          body: { query: 'hello', chatMode },
        })
        expect(result.success).to.be.false
      })
    }

    it('runs an omitted agent chatMode in quick mode, as the non-streaming routes do', () => {
      const result = agentStreamCreateSchema.safeParse({
        params: validParams,
        body: { query: 'hello' },
      })
      expect(result.success).to.be.true
      expect((result as any).data.body.chatMode).to.equal('quick')
    })

    it('should strip quickMode and caller context from agent stream create body', () => {
      const data = {
        params: validParams,
        body: {
          query: 'hello',
          chatMode: 'quick',
          quickMode: true,
          callerDisplayName: 'Slack User',
          callerEmail: 'slack-user@example.com',
        },
      }
      const result = agentStreamCreateSchema.safeParse(data)
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body).to.not.have.property('quickMode')
        expect(result.data.body).to.not.have.property('callerDisplayName')
        expect(result.data.body).to.not.have.property('callerEmail')
      }
    })
  })

  describe('agentAddMessageParamsSchema — chatMode', () => {
    const validParams = {
      agentKey: 'slack-bot-agent',
      conversationId: '507f1f77bcf86cd799439011',
    }

    it('should accept quick', () => {
      const result = agentAddMessageParamsSchema.safeParse({
        params: validParams,
        body: { query: 'follow up', chatMode: 'quick' },
      })
      expect(result.success).to.be.true
    })

    for (const chatMode of ['auto', 'react', 'deep', 'planExecute', 'verification']) {
      it(`should accept agent follow-up chatMode ${chatMode} (LAT1)`, () => {
        const result = agentAddMessageParamsSchema.safeParse({
          params: validParams,
          body: { query: 'follow up', chatMode },
        })
        expect(result.success).to.be.true
      })
    }

    for (const chatMode of ['', 'agent:auto', 'internal_search']) {
      it(`should reject unsupported agent follow-up chatMode ${chatMode || '(empty)'}`, () => {
        const result = agentAddMessageParamsSchema.safeParse({
          params: validParams,
          body: { query: 'follow up', chatMode },
        })
        expect(result.success).to.be.false
      })
    }

    it('runs an omitted agent follow-up chatMode in quick mode', () => {
      const result = agentAddMessageParamsSchema.safeParse({
        params: validParams,
        body: { query: 'follow up' },
      })
      expect(result.success).to.be.true
      expect((result as any).data.body.chatMode).to.equal('quick')
    })
  })

  describe('regenerateAgentAnswersParamsSchema — chatMode', () => {
    const params = {
      agentKey: 'slack-bot-agent',
      conversationId: '507f1f77bcf86cd799439011',
      messageId: '507f1f77bcf86cd799439012',
    }

    it('should accept quick', () => {
      const result = regenerateAgentAnswersParamsSchema.safeParse({
        params,
        body: { chatMode: 'quick' },
      })
      expect(result.success).to.be.true
    })

    for (const chatMode of ['auto', 'deep', 'planExecute', 'verification']) {
      it(`should accept agent regenerate chatMode ${chatMode} (LAT1)`, () => {
        const result = regenerateAgentAnswersParamsSchema.safeParse({
          params,
          body: { chatMode },
        })
        expect(result.success).to.be.true
      })
    }

    for (const chatMode of ['internal_search', 'agent:auto']) {
      it(`should reject unsupported agent regenerate chatMode ${chatMode}`, () => {
        const result = regenerateAgentAnswersParamsSchema.safeParse({
          params,
          body: { chatMode },
        })
        expect(result.success).to.be.false
      })
    }

    it('should reject an omitted agent regenerate chatMode', () => {
      const result = regenerateAgentAnswersParamsSchema.safeParse({
        params,
        body: {},
      })
      expect(result.success).to.be.false
    })
  })

  describe('searchIdParamsSchema', () => {
    it('should accept valid searchId', () => {
      const data = { params: { searchId: '507f1f77bcf86cd799439011' } }
      const result = searchIdParamsSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject invalid searchId', () => {
      const data = { params: { searchId: 'bad-id' } }
      const result = searchIdParamsSchema.safeParse(data)
      expect(result.success).to.be.false
    })
  })

  // ---------------------------------------------------------------------------
  // updateFeedbackParamsSchema
  // ---------------------------------------------------------------------------

  describe('updateFeedbackParamsSchema', () => {
    const validParams = {
      conversationId: '507f1f77bcf86cd799439011',
      messageId: '507f1f77bcf86cd799439012',
    }

    it('should accept minimal feedback (isHelpful only)', () => {
      const data = { params: validParams, body: { isHelpful: true } }
      const result = updateFeedbackParamsSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should accept feedback with valid categories', () => {
      const data = {
        params: validParams,
        body: {
          isHelpful: false,
          categories: ['incorrect_information', 'missing_information'],
        },
      }
      const result = updateFeedbackParamsSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject feedback with invalid category values', () => {
      const data = {
        params: validParams,
        body: {
          isHelpful: false,
          categories: ['Out of date'],
        },
      }
      const result = updateFeedbackParamsSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should reject feedback with non-enum category string', () => {
      const data = {
        params: validParams,
        body: {
          isHelpful: false,
          categories: ['some_random_category'],
        },
      }
      const result = updateFeedbackParamsSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should accept all valid category values', () => {
      for (const cat of FEEDBACK_CATEGORIES) {
        const data = {
          params: validParams,
          body: { isHelpful: false, categories: [cat] },
        }
        const result = updateFeedbackParamsSchema.safeParse(data)
        expect(result.success, `Category '${cat}' should be accepted`).to.be.true
      }
    })

    it('should accept feedback with structured comments', () => {
      const data = {
        params: validParams,
        body: {
          isHelpful: false,
          categories: ['other'],
          comments: { negative: 'Not useful' },
        },
      }
      const result = updateFeedbackParamsSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should accept feedback with positive comment', () => {
      const data = {
        params: validParams,
        body: {
          isHelpful: true,
          categories: ['excellent_answer'],
          comments: { positive: 'Great response!' },
        },
      }
      const result = updateFeedbackParamsSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should strip removed submit fields from parsed body', () => {
      const data = {
        params: validParams,
        body: {
          isHelpful: true,
          categories: ['excellent_answer'],
          ratings: { accuracy: 5 },
          metrics: { userInteractionTime: 5000, feedbackSessionId: 'session-1' },
          comments: {
            positive: 'Clear and useful.',
            suggestions: 'Include more details',
          },
        },
      }
      const result = updateFeedbackParamsSchema.safeParse(data)
      expect(result.success).to.be.true
      expect(result.data?.body).to.deep.equal({
        isHelpful: true,
        categories: ['excellent_answer'],
        comments: { positive: 'Clear and useful.' },
      })
    })

    it('should reject invalid conversationId format', () => {
      const data = {
        params: { conversationId: 'not-valid', messageId: '507f1f77bcf86cd799439012' },
        body: { isHelpful: true },
      }
      const result = updateFeedbackParamsSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should reject invalid messageId format', () => {
      const data = {
        params: { conversationId: '507f1f77bcf86cd799439011', messageId: 'bad' },
        body: { isHelpful: true },
      }
      const result = updateFeedbackParamsSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should accept empty body (all fields optional)', () => {
      const data = { params: validParams, body: {} }
      const result = updateFeedbackParamsSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should accept empty categories array', () => {
      const data = {
        params: validParams,
        body: { isHelpful: true, categories: [] },
      }
      const result = updateFeedbackParamsSchema.safeParse(data)
      expect(result.success).to.be.true
    })
  })

  // ---------------------------------------------------------------------------
  // updateAgentFeedbackParamsSchema
  // ---------------------------------------------------------------------------

  describe('updateAgentFeedbackParamsSchema', () => {
    const validParams = {
      agentKey: 'my-agent',
      conversationId: '507f1f77bcf86cd799439011',
      messageId: '507f1f77bcf86cd799439012',
    }

    it('should accept minimal agent feedback', () => {
      const data = { params: validParams, body: { isHelpful: true } }
      const result = updateAgentFeedbackParamsSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject missing agentKey', () => {
      const data = {
        params: {
          agentKey: '',
          conversationId: '507f1f77bcf86cd799439011',
          messageId: '507f1f77bcf86cd799439012',
        },
        body: { isHelpful: true },
      }
      const result = updateAgentFeedbackParamsSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should accept agent feedback with categories and comments', () => {
      const data = {
        params: validParams,
        body: {
          isHelpful: false,
          categories: ['poor_citations', 'unclear_explanation'],
          comments: { negative: 'Citations were wrong' },
        },
      }
      const result = updateAgentFeedbackParamsSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject agent feedback with invalid category', () => {
      const data = {
        params: validParams,
        body: {
          isHelpful: false,
          categories: ['citation_issues'],
        },
      }
      const result = updateAgentFeedbackParamsSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should reject invalid conversationId in agent feedback', () => {
      const data = {
        params: { ...validParams, conversationId: 'bad-id' },
        body: { isHelpful: true },
      }
      const result = updateAgentFeedbackParamsSchema.safeParse(data)
      expect(result.success).to.be.false
    })
  })

  // ---------------------------------------------------------------------------
  // getAllConversationsQuerySchema
  // ---------------------------------------------------------------------------

  describe('getAllConversationsQuerySchema', () => {
    it('should accept empty query (all optional, defaults apply)', () => {
      const data = { query: {} }
      const result = getAllConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.query.source).to.equal('owned')
        expect(result.data.query.page).to.equal(1)
        expect(result.data.query.limit).to.equal(10)
      }
    })

    it('should default source to owned', () => {
      const data = { query: { page: 5 } }
      const result = getAllConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.query.source).to.equal('owned')
      }
    })

    it('should accept valid source=owned', () => {
      const data = { query: { source: 'owned' } }
      const result = getAllConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should accept valid source=shared', () => {
      const data = { query: { source: 'shared' } }
      const result = getAllConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject invalid source', () => {
      const data = { query: { source: 'invalid' } }
      const result = getAllConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should accept page and limit as strings (preprocess)', () => {
      const data = { query: { page: '3', limit: '5' } }
      const result = getAllConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.query.page).to.equal(3)
        expect(result.data.query.limit).to.equal(5)
      }
    })

    it('should reject page=0', () => {
      const data = { query: { page: '0' } }
      const result = getAllConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should reject limit exceeding 100', () => {
      const data = { query: { limit: '101' } }
      const result = getAllConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should accept valid sortBy', () => {
      for (const field of ['createdAt', 'lastActivityAt', 'title']) {
        const data = { query: { sortBy: field } }
        const result = getAllConversationsQuerySchema.safeParse(data)
        expect(result.success, `sortBy '${field}' should be accepted`).to.be.true
      }
    })

    it('should reject invalid sortBy', () => {
      const data = { query: { sortBy: 'invalidField' } }
      const result = getAllConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should accept valid sortOrder', () => {
      for (const order of ['asc', 'desc']) {
        const data = { query: { sortOrder: order } }
        const result = getAllConversationsQuerySchema.safeParse(data)
        expect(result.success, `sortOrder '${order}' should be accepted`).to.be.true
      }
    })

    it('should reject invalid sortOrder', () => {
      const data = { query: { sortOrder: 'none' } }
      const result = getAllConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should accept valid conversationId string', () => {
      const data = { query: { conversationId: '507f1f77bcf86cd799439011' } }
      const result = getAllConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject search exceeding 1000 chars', () => {
      const data = { query: { search: 'a'.repeat(1001) } }
      const result = getAllConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should accept search of 1000 chars', () => {
      const data = { query: { search: 'a'.repeat(1000) } }
      const result = getAllConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should accept valid ISO datetime for startDate', () => {
      const data = { query: { startDate: '2024-01-01T00:00:00Z' } }
      const result = getAllConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject invalid startDate format', () => {
      const data = { query: { startDate: 'not-a-date' } }
      const result = getAllConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should accept valid ISO datetime for endDate', () => {
      const data = { query: { endDate: '2024-12-31T23:59:59+05:30' } }
      const result = getAllConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should accept shared=true/false/1/0', () => {
      for (const val of ['true', 'false', '1', '0']) {
        const data = { query: { shared: val } }
        const result = getAllConversationsQuerySchema.safeParse(data)
        expect(result.success, `shared '${val}' should be accepted`).to.be.true
      }
    })

    it('should reject invalid shared value', () => {
      const data = { query: { shared: 'yes' } }
      const result = getAllConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })
  })

  // ---------------------------------------------------------------------------
  // attachmentUploadSchema
  // ---------------------------------------------------------------------------
  describe('attachmentUploadSchema', () => {
    it('should accept a body with no conversationId', () => {
      const result = attachmentUploadSchema.safeParse({ body: {} })
      expect(result.success).to.be.true
    })

    it('should accept a body with an empty conversationId string', () => {
      const result = attachmentUploadSchema.safeParse({ body: { conversationId: '' } })
      expect(result.success).to.be.true
    })

    it('should accept a body with conversationId explicitly set to null', () => {
      const result = attachmentUploadSchema.safeParse({ body: { conversationId: null } })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.conversationId).to.be.null
      }
    })

    it('should accept a body with a valid ObjectId conversationId', () => {
      const result = attachmentUploadSchema.safeParse({
        body: { conversationId: '507f1f77bcf86cd799439011' },
      })
      expect(result.success).to.be.true
    })

    it('should accept a conversationId with surrounding whitespace (trimmed)', () => {
      const result = attachmentUploadSchema.safeParse({
        body: { conversationId: '  507f1f77bcf86cd799439011  ' },
      })
      expect(result.success).to.be.true
    })

    it('should reject a non-empty conversationId that is not a valid ObjectId', () => {
      const result = attachmentUploadSchema.safeParse({
        body: { conversationId: 'not-an-object-id' },
      })
      expect(result.success).to.be.false
    })
  })

  // ---------------------------------------------------------------------------
  // listAllArchivesConversationQuerySchema
  // ---------------------------------------------------------------------------

  describe('listAllArchivesConversationQuerySchema', () => {
    it('should accept empty query (all optional, defaults apply)', () => {
      const data = { query: {} }
      const result = listAllArchivesConversationQuerySchema.safeParse(data)
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.query.page).to.equal(1)
        expect(result.data.query.limit).to.equal(20)
        expect(result.data.query.sortBy).to.equal('lastActivityAt')
        expect(result.data.query.sortOrder).to.equal('desc')
      }
    })

    it('should default sortBy to lastActivityAt and sortOrder to desc', () => {
      const data = { query: { page: '1' } }
      const result = listAllArchivesConversationQuerySchema.safeParse(data)
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.query.sortBy).to.equal('lastActivityAt')
        expect(result.data.query.sortOrder).to.equal('desc')
      }
    })

    it('should accept page and limit as strings', () => {
      const data = { query: { page: '2', limit: '50' } }
      const result = listAllArchivesConversationQuerySchema.safeParse(data)
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.query.page).to.equal(2)
        expect(result.data.query.limit).to.equal(50)
      }
    })

    it('should reject page=0', () => {
      const data = { query: { page: '0' } }
      const result = listAllArchivesConversationQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should reject page exceeding 1000', () => {
      const data = { query: { page: '1001' } }
      const result = listAllArchivesConversationQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should accept page=1000', () => {
      const data = { query: { page: '1000' } }
      const result = listAllArchivesConversationQuerySchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should accept limit=100', () => {
      const data = { query: { limit: '100' } }
      const result = listAllArchivesConversationQuerySchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject limit exceeding 100', () => {
      const data = { query: { limit: '101' } }
      const result = listAllArchivesConversationQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should accept valid sortBy fields', () => {
      for (const field of ['createdAt', 'lastActivityAt', 'title']) {
        const data = { query: { sortBy: field } }
        const result = listAllArchivesConversationQuerySchema.safeParse(data)
        expect(result.success, `sortBy '${field}' should be accepted`).to.be.true
      }
    })

    it('should accept valid sortOrder values', () => {
      for (const order of ['asc', 'desc']) {
        const data = { query: { sortOrder: order } }
        const result = listAllArchivesConversationQuerySchema.safeParse(data)
        expect(result.success, `sortOrder '${order}' should be accepted`).to.be.true
      }
    })

    it('should accept search within 1000 chars', () => {
      const data = { query: { search: 'query text' } }
      const result = listAllArchivesConversationQuerySchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject search exceeding 1000 chars', () => {
      const data = { query: { search: 'a'.repeat(1001) } }
      const result = listAllArchivesConversationQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should accept shared=true or shared=false', () => {
      for (const val of ['true', 'false']) {
        const data = { query: { shared: val } }
        const result = listAllArchivesConversationQuerySchema.safeParse(data)
        expect(result.success, `shared '${val}' should be accepted`).to.be.true
      }
    })

    it('should accept valid ISO datetime for startDate and endDate', () => {
      const data = {
        query: {
          startDate: '2024-06-01T00:00:00Z',
          endDate: '2024-06-30T23:59:59Z',
        },
      }
      const result = listAllArchivesConversationQuerySchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject invalid startDate format', () => {
      const data = { query: { startDate: 'June 1st 2024' } }
      const result = listAllArchivesConversationQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should accept valid conversationId (ObjectId format)', () => {
      const data = {
        query: { conversationId: '507f1f77bcf86cd799439011' },
      }
      const result = listAllArchivesConversationQuerySchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject invalid conversationId format', () => {
      const data = { query: { conversationId: 'not-an-objectid' } }
      const result = listAllArchivesConversationQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })
  })

  // ---------------------------------------------------------------------------
  // listAllArchivesAgentConversationQuerySchema
  // ---------------------------------------------------------------------------

  describe('listAllArchivesAgentConversationQuerySchema', () => {
    const base = {
      params: { agentKey: 'test-agent-key' },
    }

    it('should accept empty query (pagination defaults apply)', () => {
      const result = listAllArchivesAgentConversationQuerySchema.safeParse({
        ...base,
        query: {},
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.query.page).to.equal(1)
        expect(result.data.query.limit).to.equal(20)
      }
    })

    it('should reject unknown query keys such as shared', () => {
      const result = listAllArchivesAgentConversationQuerySchema.safeParse({
        ...base,
        query: { shared: 'maybe' },
      })
      expect(result.success).to.be.false
    })

    it('should reject invalid startDate format', () => {
      const result = listAllArchivesAgentConversationQuerySchema.safeParse({
        ...base,
        query: { startDate: 'not-a-date' },
      })
      expect(result.success).to.be.false
    })

    it('should reject invalid endDate format', () => {
      const result = listAllArchivesAgentConversationQuerySchema.safeParse({
        ...base,
        query: { endDate: 'still-not-a-date' },
      })
      expect(result.success).to.be.false
    })
  })

  // ---------------------------------------------------------------------------
  // attachmentRecordIdParamsSchema
  // ---------------------------------------------------------------------------
  describe('attachmentRecordIdParamsSchema', () => {
    it('should accept a non-empty recordId', () => {
      const result = attachmentRecordIdParamsSchema.safeParse({
        params: { recordId: 'some-record-uuid' },
      })
      expect(result.success).to.be.true
    })

    it('should reject an empty recordId', () => {
      const result = attachmentRecordIdParamsSchema.safeParse({
        params: { recordId: '' },
      })
      expect(result.success).to.be.false
    })

    it('should reject a recordId that exceeds 256 characters', () => {
      const result = attachmentRecordIdParamsSchema.safeParse({
        params: { recordId: 'a'.repeat(257) },
      })
      expect(result.success).to.be.false
    })

    it('should reject when recordId is missing', () => {
      const result = attachmentRecordIdParamsSchema.safeParse({ params: {} })
      expect(result.success).to.be.false
    })
  })

  // ---------------------------------------------------------------------------
  // searchArchivedConversationsQuerySchema
  // ---------------------------------------------------------------------------

  describe('searchArchivedConversationsQuerySchema', () => {
    it('should accept valid search with pagination', () => {
      const data = { query: { search: 'security breach', page: '1', limit: '10' } }
      const result = searchArchivedConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.query.search).to.equal('security breach')
        expect(result.data.query.page).to.equal(1)
        expect(result.data.query.limit).to.equal(10)
      }
    })

    it('should default page and limit when omitted', () => {
      const data = { query: { search: 'test' } }
      const result = searchArchivedConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.query.page).to.equal(1)
        expect(result.data.query.limit).to.equal(20)
      }
    })

    it('should reject missing search', () => {
      const data = { query: {} }
      const result = searchArchivedConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should reject empty search string', () => {
      const data = { query: { search: '' } }
      const result = searchArchivedConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should reject whitespace-only search', () => {
      const data = { query: { search: '   ' } }
      const result = searchArchivedConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should reject search exceeding 1000 chars', () => {
      const data = { query: { search: 'a'.repeat(1001) } }
      const result = searchArchivedConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should accept search of exactly 1000 chars', () => {
      const data = { query: { search: 'a'.repeat(1000) } }
      const result = searchArchivedConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject page=0', () => {
      const data = { query: { search: 'test', page: '0' } }
      const result = searchArchivedConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should reject page exceeding 1000', () => {
      const data = { query: { search: 'test', page: '1001' } }
      const result = searchArchivedConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should reject limit exceeding 100', () => {
      const data = { query: { search: 'test', limit: '101' } }
      const result = searchArchivedConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should accept page=1000 and limit=100', () => {
      const data = { query: { search: 'test', page: '1000', limit: '100' } }
      const result = searchArchivedConversationsQuerySchema.safeParse(data)
      expect(result.success).to.be.true
    })
  })

  // ---------------------------------------------------------------------------
  // createAgentSchema
  // ---------------------------------------------------------------------------
  describe('createAgentSchema', () => {
    const validModel = {
      modelKey: 'mk1',
      modelName: 'mn1',
      isReasoning: true,
    }

    it('should accept a leading @ and omit the handle when absent', () => {
      const withAt = createAgentSchema.safeParse({
        body: { name: 'My Agent', handle: '@my-agent' },
      })
      const without = createAgentSchema.safeParse({ body: { name: 'My Agent' } })
      expect(withAt.success).to.be.true
      expect(without.success).to.be.true
      if (without.success) expect(without.data.body).to.not.have.property('handle')
    })

    it('should accept minimal valid body', () => {
      const result = createAgentSchema.safeParse({
        body: { name: 'My Agent', models: [validModel] },
      })
      expect(result.success).to.be.true
    })

    // A Zod object drops unknown keys and the middleware writes the parsed
    // body back onto the request, so a field missing from the schema never
    // reaches the service at all -- it is silently dropped, not rejected.
    it('keeps serviceAccountUserId on create', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Nightly agent',
          models: [validModel],
          isServiceAccount: true,
          serviceAccountUserId: '65f1a2b3c4d5e6f701020304',
        },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.serviceAccountUserId).to.equal(
          '65f1a2b3c4d5e6f701020304',
        )
      }
    })

    it('rejects an empty serviceAccountUserId rather than storing one', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Nightly agent',
          models: [validModel],
          isServiceAccount: true,
          serviceAccountUserId: '   ',
        },
      })
      expect(result.success).to.be.false
    })

    it('refuses a binding on create unless the agent is a service agent', () => {
      // Dropping it would create an agent that searches as its creator, the
      // wider identity, while whoever asked believed they had narrowed it.
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Nightly agent',
          models: [validModel],
          serviceAccountUserId: '65f1a2b3c4d5e6f701020304',
        },
      })
      expect(result.success).to.be.false
      if (!result.success) {
        expect(result.error.issues[0]?.path).to.deep.equal([
          'body',
          'serviceAccountUserId',
        ])
      }
    })

    it('refuses a binding on create when the flag is explicitly false', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Nightly agent',
          models: [validModel],
          isServiceAccount: false,
          serviceAccountUserId: '65f1a2b3c4d5e6f701020304',
        },
      })
      expect(result.success).to.be.false
    })

    it('does not require serviceAccountUserId', () => {
      const result = createAgentSchema.safeParse({
        body: { name: 'Nightly agent', models: [validModel], isServiceAccount: true },
      })
      expect(result.success).to.be.true
    })

    it('keeps serviceAccountUserId on update, including null to clear it', () => {
      const bound = updateAgentSchema.safeParse({
        params: { agentKey: 'agent-1' },
        body: { serviceAccountUserId: '65f1a2b3c4d5e6f701020304' },
      })
      expect(bound.success).to.be.true
      if (bound.success) {
        expect(bound.data.body.serviceAccountUserId).to.equal(
          '65f1a2b3c4d5e6f701020304',
        )
      }

      const cleared = updateAgentSchema.safeParse({
        params: { agentKey: 'agent-1' },
        body: { serviceAccountUserId: null },
      })
      expect(cleared.success).to.be.true
      if (cleared.success) {
        expect(cleared.data.body).to.have.property('serviceAccountUserId', null)
      }
    })

    it('should accept dialog-style body with empty optional strings', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Quick Agent',
          description: '',
          startMessage: '',
          systemPrompt: '',
          models: [validModel],
          tags: [],
          shareWithOrg: false,
          isServiceAccount: false,
        },
      })
      expect(result.success).to.be.true
    })

    it('should accept the agent builder create payload shape', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Test agent',
          description: '',
          startMessage: '',
          systemPrompt: '',
          models: [
            {
              provider: 'openAI',
              modelName: 'gpt-5.6-terra',
              modelKey: '8c26d3bf-0e95-42f0-b81d-d65e9d1eecc0',
              isReasoning: true,
            },
          ],
          tags: [],
          shareWithOrg: false,
          isServiceAccount: false,
        },
      })
      expect(result.success).to.be.true
    })

    it('should accept optional toolsets, knowledge, and webSearch', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Full Agent',
          models: [validModel],
          toolsets: [
            {
              name: 'slack',
              displayName: 'Slack',
              type: 'app',
              tools: [{ name: 'send', fullName: 'slack.send' }],
            },
          ],
          knowledge: [{ connectorId: 'conn-1', filters: { recordGroups: [] } }],
          webSearch: { provider: 'serper', providerKey: 'key-1' },
        },
      })
      expect(result.success).to.be.true
    })

    describe('knowledge source filters', () => {
      const GROUP = '29b6f606-2223-4c7a-add6-139061177d00'
      const FOLDER = 'c75f567a-3f77-41f2-9457-151db868bfde'
      const withFilters = (filters: unknown) =>
        createAgentSchema.safeParse({
          body: { name: 'Limited', knowledge: [{ connectorId: 'conn-1', filters }] },
        })
      const savedFilters = (filters: unknown) => {
        const result = withFilters(filters)
        return result.success ? result.data.body.knowledge?.[0]?.filters : undefined
      }

      it('keeps a limit and the names saved beside it', () => {
        const filters = {
          recordGroups: [GROUP],
          records: [FOLDER],
          nodes: [{ id: FOLDER, name: 'Specs', nodeType: 'folder' }],
        }
        expect(savedFilters(filters)).to.deep.equal(filters)
      })

      it('reads a limit sent as JSON text', () => {
        expect(savedFilters(JSON.stringify({ records: [FOLDER] }))).to.deep.equal({ records: [FOLDER] })
      })

      it('reads every older spelling of "no filters" as a whole source', () => {
        for (const filters of [{}, [], '', '  ', '{}']) {
          expect(savedFilters(filters), JSON.stringify(filters)).to.deep.equal({})
        }
        expect(withFilters(undefined).success).to.be.true
      })

      it('refuses a limit it cannot read instead of saving it as no limit', () => {
        const unreadable = [
          '{bad',
          '[1,2]',
          [1, 2],
          7,
          null,
          { records: 'x' },
          { records: [123, null] },
          { recordGroups: ['not-a-uuid'] },
          { records: [FOLDER, ''] },
        ]
        for (const filters of unreadable) {
          expect(withFilters(filters).success, JSON.stringify(filters)).to.be.false
        }
      })

      it('refuses a limit of more than 200 ids across both lists', () => {
        const ids = (n: number) =>
          Array.from({ length: n }, (_, i) => `00000000-0000-4000-8000-${String(i).padStart(12, '0')}`)
        expect(withFilters({ recordGroups: ids(100), records: ids(100) }).success).to.be.true
        expect(withFilters({ recordGroups: ids(100), records: ids(101) }).success).to.be.false
      })

      it('checks an update the same way', () => {
        const result = updateAgentSchema.safeParse({
          params: { agentKey: 'agent-1' },
          body: { knowledge: [{ connectorId: 'conn-1', filters: { records: 'x' } }] },
        })
        expect(result.success).to.be.false
      })
    })

    it('should preserve canonical skill assignments', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Skilled Agent',
          models: [validModel],
          skills: [{ name: 'pdf-extractor' }, { name: 'incident-response' }],
        },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.skills).to.deep.equal([
          { name: 'pdf-extractor' },
          { name: 'incident-response' },
        ])
      }
    })

    for (const skills of [
      ['pdf-extractor'],
      [{ name: '' }],
      [{ name: ' pdf-extractor ' }],
      [{ name: 'Uppercase-Name' }],
      [{ name: 'double--hyphen' }],
      [{ name: 'valid-name', description: 'not accepted on assignments' }],
    ]) {
      it(`should reject malformed skill assignments ${JSON.stringify(skills)}`, () => {
        const result = createAgentSchema.safeParse({
          body: { name: 'Agent', models: [validModel], skills },
        })
        expect(result.success).to.be.false
      })
    }

    it('should strip unknown fields from create-agent payload objects', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Agent',
          models: [
            {
              modelKey: 'mk1',
              modelName: 'mn1',
              isReasoning: true,
              provider: 'openai',
              unexpectedModelField: 'drop-me',
            },
          ],
          toolsets: [
            {
              name: 'slack',
              displayName: 'Slack',
              type: 'app',
              tools: [
                {
                  name: 'send',
                  fullName: 'slack.send',
                  extraToolField: 'drop-me',
                },
              ],
              extraToolsetField: 'drop-me',
            },
          ],
          knowledge: [
            {
              connectorId: 'conn-1',
              filters: { group: 'x' },
              extraKnowledgeField: 'drop-me',
            },
          ],
          webSearch: {
            provider: 'serper',
            providerKey: 'key-1',
            unknownWebSearchField: 'drop-me',
          },
          unexpectedTopLevelField: 'drop-me',
        },
      })

      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body).to.not.have.property('unexpectedTopLevelField')

        const model = result.data.body.models[0]
        expect(typeof model).to.equal('object')
        if (typeof model === 'object') {
          expect(model).to.not.have.property('unexpectedModelField')
        }

        const toolset = result.data.body.toolsets?.[0]
        expect(toolset).to.exist
        expect(toolset).to.not.have.property('extraToolsetField')
        const tool = toolset?.tools?.[0]
        expect(tool).to.exist
        expect(tool).to.not.have.property('extraToolField')

        const knowledge = result.data.body.knowledge?.[0]
        expect(knowledge).to.exist
        expect(knowledge).to.not.have.property('extraKnowledgeField')

        if (result.data.body.webSearch && typeof result.data.body.webSearch === 'object') {
          expect(result.data.body.webSearch).to.not.have.property('unknownWebSearchField')
        }
      }
    })

    it('should reject toolset name with uppercase display-style value', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Agent',
          models: [validModel],
          toolsets: [{ name: 'Jira', displayName: 'Jira', tools: [] }],
        },
      })
      expect(result.success).to.be.false
    })

    it('should accept the Google Docs and Sheets toolsets', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Agent',
          models: [validModel],
          toolsets: [
            { name: 'docs', displayName: 'Docs', tools: [] },
            { name: 'sheets', displayName: 'Sheets', tools: [] },
          ],
        },
      })
      expect(result.success).to.be.true
    })

    it('should list the same toolset names as the OpenAPI AgentCreateToolsetName enum', () => {
      const spec = yaml.load(
        fs.readFileSync(path.resolve(__dirname, '../../../../src/modules/api-docs/pipeshub-openapi.yaml'), 'utf8'),
      ) as { components: { schemas: { AgentCreateToolsetName: { enum: string[] } } } }
      expect([...spec.components.schemas.AgentCreateToolsetName.enum].sort()).to.deep.equal(
        [...AGENT_CREATE_TOOLSET_NAMES].sort(),
      )
    })

    it('should reject unknown toolset name', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Agent',
          models: [validModel],
          toolsets: [{ name: 'unknown_toolset', displayName: 'Unknown', tools: [] }],
        },
      })
      expect(result.success).to.be.false
    })

    it('should accept webSearch as provider string', () => {
      const result = createAgentSchema.safeParse({
        body: { name: 'Agent', models: [validModel], webSearch: 'tavily' },
      })
      expect(result.success).to.be.true
    })

    it('should accept webSearch null', () => {
      const result = createAgentSchema.safeParse({
        body: { name: 'Agent', models: [validModel], webSearch: null },
      })
      expect(result.success).to.be.true
    })

    it('should reject missing name', () => {
      const result = createAgentSchema.safeParse({
        body: { models: [validModel] },
      })
      expect(result.success).to.be.false
    })

    it('should reject blank name', () => {
      const result = createAgentSchema.safeParse({
        body: { name: '   ', models: [validModel] },
      })
      expect(result.success).to.be.false
    })

    it('should accept an empty models array (agent falls back to org default LLM)', () => {
      const result = createAgentSchema.safeParse({
        body: { name: 'Agent', models: [] },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.models).to.deep.equal([])
      }
    })

    it('should accept omitted models and default to an empty array', () => {
      const result = createAgentSchema.safeParse({
        body: { name: 'Agent' },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.models).to.deep.equal([])
      }
    })

    it('should reject non-array models values without throwing', () => {
      for (const models of [null, 'not-an-array', 42]) {
        const result = createAgentSchema.safeParse({
          body: { name: 'Agent', models },
        })
        expect(result.success).to.be.false
      }
    })

    it('should reject null elements in models array without throwing', () => {
      const result = createAgentSchema.safeParse({
        body: { name: 'Agent', models: [null] },
      })
      expect(result.success).to.be.false
    })

    it('should reject models without isReasoning true', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Agent',
          models: [{ modelKey: 'mk1', modelName: 'mn1' }],
        },
      })
      expect(result.success).to.be.false
    })

    it('should reject string-only model entries without a reasoning model', () => {
      const result = createAgentSchema.safeParse({
        body: { name: 'Agent', models: ['mk1_mn1'] },
      })
      expect(result.success).to.be.false
    })

    it('should reject models with dict entries missing modelKey', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Agent',
          models: [{ modelName: 'mn1', isReasoning: true }],
        },
      })
      expect(result.success).to.be.false
    })

    it('should accept unknown webSearch provider strings', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Agent',
          models: [validModel],
          webSearch: { provider: 'invalid' },
        },
      })
      expect(result.success).to.be.true
    })

    it('should reject name exceeding max length', () => {
      const result = createAgentSchema.safeParse({
        body: { name: 'a'.repeat(201), models: [validModel] },
      })
      expect(result.success).to.be.false
    })

    for (const effort of REASONING_EFFORT_VALUES) {
      it(`should accept defaultReasoningEffort '${effort}'`, () => {
        const result = createAgentSchema.safeParse({
          body: { name: 'Agent', models: [validModel], defaultReasoningEffort: effort },
        })
        expect(result.success).to.be.true
      })
    }

    it('should accept omitted defaultReasoningEffort', () => {
      const result = createAgentSchema.safeParse({
        body: { name: 'Agent', models: [validModel] },
      })
      expect(result.success).to.be.true
    })

    it('should accept defaultReasoningEffort null', () => {
      const result = createAgentSchema.safeParse({
        body: { name: 'Agent', models: [validModel], defaultReasoningEffort: null },
      })
      expect(result.success).to.be.true
    })

    it('should reject invalid defaultReasoningEffort', () => {
      const result = createAgentSchema.safeParse({
        body: { name: 'Agent', models: [validModel], defaultReasoningEffort: 'extreme' },
      })
      expect(result.success).to.be.false
    })

    it('AG1 WV-10: passes an engine agent’s settings through to the agents module, on create and update', () => {
      const engine = { engineProfile: { accountKinds: ['org_cloud'] }, modelAccountId: 'cloud/acc-1' }
      const created = createAgentSchema.passthrough().parse({
        body: { name: 'Agent', models: [validModel], ...engine },
      })
      expect(created.body).to.deep.include(engine)
      const updated = updateAgentSchema.passthrough().parse({
        params: { agentKey: 'agent-1' },
        body: { engineProfile: null, modelAccountId: null },
      })
      expect(updated.body).to.deep.include({ engineProfile: null, modelAccountId: null })
      const plain = createAgentSchema.parse({ body: { name: 'Agent', models: [validModel] } })
      expect(plain.body).to.not.have.any.keys('engineProfile', 'modelAccountId')
    })

    it('AG1 WV-10: refuses an engine profile that is not an object, and an empty account id', () => {
      for (const engineProfile of [['org_cloud'], 'plan', 3]) {
        expect(
          createAgentSchema.safeParse({ body: { name: 'Agent', models: [validModel], engineProfile } }).success,
        ).to.be.false
      }
      expect(
        updateAgentSchema.safeParse({ params: { agentKey: 'agent-1' }, body: { modelAccountId: '' } }).success,
      ).to.be.false
    })

    it('should accept sendUserContext true and false', () => {
      expect(
        createAgentSchema.safeParse({
          body: { name: 'Agent', models: [validModel], sendUserContext: true },
        }).success,
      ).to.be.true
      expect(
        createAgentSchema.safeParse({
          body: { name: 'Agent', models: [validModel], sendUserContext: false },
        }).success,
      ).to.be.true
    })

    it('should reject non-boolean sendUserContext', () => {
      const result = createAgentSchema.safeParse({
        body: { name: 'Agent', models: [validModel], sendUserContext: 'yes' },
      })
      expect(result.success).to.be.false
    })

    it('keeps apiToolsetTools, so attached API toolset operations reach Python', () => {
      const entry = `${'a'.repeat(32)}:list_tickets`
      const result = createAgentSchema.safeParse({
        body: { name: 'Agent', models: [validModel], apiToolsetTools: [entry] },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.apiToolsetTools).to.deep.equal([entry])
      }
    })

    it('rejects an apiToolsetTools entry that is not "<toolsetId>:<operation>"', () => {
      for (const entry of ['list_tickets', `${'a'.repeat(32)}:`, `${'a'.repeat(32)}:bad name`, 'abc:list']) {
        const result = createAgentSchema.safeParse({
          body: { name: 'Agent', models: [validModel], apiToolsetTools: [entry] },
        })
        expect(result.success, entry).to.be.false
      }
    })

    it('should accept a valid mcpServers list', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Agent',
          models: [validModel],
          mcpServers: [
            {
              instanceId: 'inst-1',
              name: 'My Jira MCP',
              displayName: 'Jira MCP',
              typeId: 'jira_mcp',
              tools: [{ name: 'search', fullName: 'mcp_jira_mcp_search' }],
            },
          ],
        },
      })
      expect(result.success).to.be.true
    })

    it('should strip unknown fields from mcpServers entries', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Agent',
          models: [validModel],
          mcpServers: [
            {
              instanceId: 'inst-1',
              name: 'My Jira MCP',
              typeId: 'jira_mcp',
              extraMcpField: 'drop-me',
            },
          ],
        },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.mcpServers?.[0]).to.not.have.property('extraMcpField')
      }
    })

    it('keeps allTools on an mcpServers entry, so "All tools" survives the save', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Agent',
          models: [validModel],
          mcpServers: [{ instanceId: 'inst-1', name: 'GitHub', typeId: 'github', allTools: true, tools: [] }],
        },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.mcpServers?.[0]?.allTools).to.equal(true)
      }
    })

    it('keeps allTools on an agent update too', () => {
      const result = updateAgentSchema.safeParse({
        params: { agentKey: 'agent-1' },
        body: { mcpServers: [{ instanceId: 'inst-1', name: 'GitHub', allTools: false, tools: [{ name: 'search' }] }] },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.mcpServers?.[0]?.allTools).to.equal(false)
      }
    })

    it('accepts more tools than Python keeps for an all-tools server, leaving the limit to Python', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Agent',
          models: [validModel],
          mcpServers: [{
            instanceId: 'inst-1',
            name: 'Big MCP',
            allTools: true,
            tools: Array.from({ length: 600 }, (_, i) => ({ name: `tool_${i}` })),
          }],
        },
      })
      expect(result.success).to.be.true
    })

    it('should reject mcpServers entries missing instanceId', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Agent',
          models: [validModel],
          mcpServers: [{ name: 'My Jira MCP', typeId: 'jira_mcp' }],
        },
      })
      expect(result.success).to.be.false
    })

    it('should reject two mcpServers entries with the same typeId', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Agent',
          models: [validModel],
          mcpServers: [
            { instanceId: 'inst-1', name: 'Jira MCP A', typeId: 'jira_mcp' },
            { instanceId: 'inst-2', name: 'Jira MCP B', typeId: 'jira_mcp' },
          ],
        },
      })
      expect(result.success).to.be.false
      if (!result.success) {
        expect(
          result.error.issues.some((i) => i.message.includes('Duplicate MCP server type')),
        ).to.be.true
      }
    })

    it('should accept two mcpServers entries with no typeId (custom servers exempt from dedupe)', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Agent',
          models: [validModel],
          mcpServers: [
            { instanceId: 'inst-1', name: 'Custom MCP A' },
            { instanceId: 'inst-2', name: 'Custom MCP B' },
          ],
        },
      })
      expect(result.success).to.be.true
    })

    it('should reject an mcpServers list exceeding the max of 50', () => {
      const result = createAgentSchema.safeParse({
        body: {
          name: 'Agent',
          models: [validModel],
          mcpServers: Array.from({ length: 51 }, (_, i) => ({
            instanceId: `inst-${i}`,
            name: `MCP ${i}`,
          })),
        },
      })
      expect(result.success).to.be.false
    })
  })

  // ---------------------------------------------------------------------------
  // updateAgentSchema
  // ---------------------------------------------------------------------------
  describe('updateAgentSchema', () => {
    const validModel = {
      modelKey: 'mk1',
      modelName: 'mn1',
      isReasoning: true,
    }

    it('should accept empty body (no fields required for partial update)', () => {
      const result = updateAgentSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: {},
      })
      expect(result.success).to.be.true
    })

    it('should accept partial update with name only', () => {
      const result = updateAgentSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: { name: 'Renamed Agent' },
      })
      expect(result.success).to.be.true
    })

    it('should leave models untouched (undefined) when omitted from a partial update', () => {
      const result = updateAgentSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: { name: 'Renamed Agent' },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.models).to.be.undefined
      }
    })

    it('leaves sharing and the service-account flag out of a description-only update', () => {
      const result = updateAgentSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: { description: 'New description' },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body).to.not.have.any.keys('shareWithOrg', 'isServiceAccount')
      }
    })

    it('should accept models with valid reasoning model', () => {
      const result = updateAgentSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: {
          models: [
            {
              modelKey: 'mk1',
              modelName: 'mn1',
              provider: 'openai',
              isReasoning: true,
            },
          ],
        },
      })
      expect(result.success).to.be.true
    })

    it('should preserve skill assignments and an empty clearing array', () => {
      const assigned = updateAgentSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: { skills: [{ name: 'pdf-extractor' }] },
      })
      expect(assigned.success).to.be.true
      if (assigned.success) {
        expect(assigned.data.body.skills).to.deep.equal([{ name: 'pdf-extractor' }])
      }

      const cleared = updateAgentSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: { skills: [] },
      })
      expect(cleared.success).to.be.true
      if (cleared.success) {
        expect(cleared.data.body.skills).to.deep.equal([])
      }
    })

    it('should reject missing agentKey param', () => {
      const result = updateAgentSchema.safeParse({
        params: {},
        body: { name: 'Some Agent' },
      })
      expect(result.success).to.be.false
    })

    it('should reject empty agentKey param', () => {
      const result = updateAgentSchema.safeParse({
        params: { agentKey: '' },
        body: { name: 'Some Agent' },
      })
      expect(result.success).to.be.false
    })

    it('should accept an empty models array (clears the agent back to org default LLM)', () => {
      const result = updateAgentSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: { models: [] },
      })
      expect(result.success).to.be.true
      if (result.success) {
        expect(result.data.body.models).to.deep.equal([])
      }
    })

    it('should reject models without isReasoning true', () => {
      const result = updateAgentSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: {
          models: [
            {
              modelKey: 'mk1',
              modelName: 'mn1',
              isReasoning: false,
            },
          ],
        },
      })
      expect(result.success).to.be.false
    })

    it('should reject string-only models without a reasoning model', () => {
      const result = updateAgentSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: { models: ['some-model-string'] },
      })
      expect(result.success).to.be.false
    })

    it('should accept a valid mcpServers list on update', () => {
      const result = updateAgentSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: {
          mcpServers: [
            { instanceId: 'inst-1', name: 'Jira MCP', typeId: 'jira_mcp' },
          ],
        },
      })
      expect(result.success).to.be.true
    })

    it('should reject two mcpServers entries with the same typeId on update', () => {
      const result = updateAgentSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: {
          mcpServers: [
            { instanceId: 'inst-1', name: 'Jira MCP A', typeId: 'jira_mcp' },
            { instanceId: 'inst-2', name: 'Jira MCP B', typeId: 'jira_mcp' },
          ],
        },
      })
      expect(result.success).to.be.false
    })

    it('should reject name exceeding max length', () => {
      const result = updateAgentSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: { name: 'a'.repeat(201) },
      })
      expect(result.success).to.be.false
    })

    it('should accept a valid defaultReasoningEffort update', () => {
      const result = updateAgentSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: { defaultReasoningEffort: 'medium' },
      })
      expect(result.success).to.be.true
    })

    it('should accept clearing defaultReasoningEffort with null', () => {
      const result = updateAgentSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: { defaultReasoningEffort: null },
      })
      expect(result.success).to.be.true
    })

    it('should reject an invalid defaultReasoningEffort update', () => {
      const result = updateAgentSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: { defaultReasoningEffort: 'ultra' },
      })
      expect(result.success).to.be.false
    })

    it('should accept sendUserContext false on update', () => {
      const result = updateAgentSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: { sendUserContext: false },
      })
      expect(result.success).to.be.true
    })
  })

  // ---------------------------------------------------------------------------
  // agentAttachmentUploadSchema
  // ---------------------------------------------------------------------------
  describe('agentAttachmentUploadSchema', () => {
    it('should accept valid agentKey and empty body', () => {
      const result = agentAttachmentUploadSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: {},
      })
      expect(result.success).to.be.true
    })

    it('should accept valid agentKey with conversationId explicitly null', () => {
      const result = agentAttachmentUploadSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: { conversationId: null },
      })
      expect(result.success).to.be.true
    })

    it('should accept valid agentKey with a valid ObjectId conversationId', () => {
      const result = agentAttachmentUploadSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: { conversationId: '507f1f77bcf86cd799439011' },
      })
      expect(result.success).to.be.true
    })

    it('should reject an empty agentKey', () => {
      const result = agentAttachmentUploadSchema.safeParse({
        params: { agentKey: '' },
        body: {},
      })
      expect(result.success).to.be.false
    })

    it('should reject a malformed conversationId', () => {
      const result = agentAttachmentUploadSchema.safeParse({
        params: { agentKey: 'my-agent' },
        body: { conversationId: 'not-an-id' },
      })
      expect(result.success).to.be.false
    })
  })

  // ---------------------------------------------------------------------------
  // agentAttachmentRecordIdParamsSchema
  // ---------------------------------------------------------------------------
  describe('agentAttachmentRecordIdParamsSchema', () => {
    it('should accept valid agentKey and recordId', () => {
      const result = agentAttachmentRecordIdParamsSchema.safeParse({
        params: { agentKey: 'my-agent', recordId: 'some-record-id' },
      })
      expect(result.success).to.be.true
    })

    it('should reject a missing agentKey', () => {
      const result = agentAttachmentRecordIdParamsSchema.safeParse({
        params: { recordId: 'some-record-id' },
      })
      expect(result.success).to.be.false
    })

    it('should reject an empty recordId', () => {
      const result = agentAttachmentRecordIdParamsSchema.safeParse({
        params: { agentKey: 'my-agent', recordId: '' },
      })
      expect(result.success).to.be.false
    })

    it('should reject when both agentKey and recordId are missing', () => {
      const result = agentAttachmentRecordIdParamsSchema.safeParse({ params: {} })
      expect(result.success).to.be.false
    })
  })
})
