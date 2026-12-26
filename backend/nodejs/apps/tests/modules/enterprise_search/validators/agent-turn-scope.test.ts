import 'reflect-metadata'
import { expect } from 'chai'
import {
  addMessageStreamParamsSchema,
  agentAddMessageParamsSchema,
  agentAddMessageSchema,
  agentCreateConversationSchema,
  agentStreamCreateSchema,
  enterpriseSearchStreamCreateSchema,
  regenerateAgentAnswersParamsSchema,
} from '../../../../src/modules/enterprise_search/validators/es_validators'
import { buildAiChatRequest } from '../../../../src/modules/enterprise_search/utils/ai-chat-payload'
import { buildUserQueryMessage, storedScopeOf } from '../../../../src/modules/enterprise_search/utils/utils'
import { appliedScopeOf } from '../../../../src/modules/enterprise_search/utils/stored-scope'

const CONVERSATION_ID = '507f1f77bcf86cd799439011'
const KB_1 = '43a80a84-1cf0-468f-96ce-e38a9b49e686'
const KB_2 = '56113669-53d5-452b-b8c8-4b9318580250'

// Every agent turn route: first turn and follow-up, streaming and not.
const ROUTES = [
  { name: 'create', schema: agentCreateConversationSchema, params: { agentKey: 'agent-1' } },
  { name: 'create (stream)', schema: agentStreamCreateSchema, params: { agentKey: 'agent-1' } },
  { name: 'follow-up', schema: agentAddMessageSchema, params: { agentKey: 'agent-1', conversationId: CONVERSATION_ID } },
  { name: 'follow-up (stream)', schema: agentAddMessageParamsSchema, params: { agentKey: 'agent-1', conversationId: CONVERSATION_ID } },
]

const parsedBody = (
  route: (typeof ROUTES)[number],
  body: Record<string, unknown>,
): Record<string, unknown> => {
  const parsed = route.schema.safeParse({ params: route.params, body })
  if (!parsed.success) throw new Error(`${route.name} refused ${JSON.stringify(body)}: ${parsed.error.message}`)
  return (parsed.data as { body: Record<string, unknown> }).body
}

describe('agent turns: a scope that is not given runs on the agent\'s own sources', () => {
  for (const route of ROUTES) {
    describe(route.name, () => {
      it('takes filters: null as not given', () => {
        const body = parsedBody(route, { query: 'q', chatMode: 'quick', filters: null })
        expect(body.filters).to.equal(undefined)
        expect(buildAiChatRequest({ kind: 'agent', agentKey: 'agent-1' }, body, { conversationId: 'c', previousConversations: [], isNewConversation: true, inProject: false, measurementFrames: false }).payload.filters).to.deep.equal({})
        expect(storedScopeOf(body)).to.equal(undefined)
      })

      it('still refuses a null unknown key, `where` and `people`', () => {
        for (const filters of [{ typo: null }, { where: null }, { people: null }]) {
          const parsed = route.schema.safeParse({ params: route.params, body: { query: 'q', chatMode: 'quick', filters } })
          expect(parsed.success, JSON.stringify(filters)).to.equal(false)
        }
      })

      it('takes a null list as not given, and keeps the lists that were sent', () => {
        expect(parsedBody(route, { query: 'q', chatMode: 'quick', filters: { kb: null } }).filters).to.deep.equal({})
        expect(parsedBody(route, { query: 'q', chatMode: 'quick', filters: { apps: null, kb: null } }).filters).to.deep.equal({})
        expect(parsedBody(route, { query: 'q', chatMode: 'quick', filters: { apps: null, kb: [KB_1] } }).filters).to.deep.equal({ kb: [KB_1] })
      })

      it('keeps an empty list as "nothing of that kind"', () => {
        expect(parsedBody(route, { query: 'q', chatMode: 'quick', filters: { apps: [], kb: [] } }).filters).to.deep.equal({ apps: [], kb: [] })
      })

      it('still refuses an id that is not one', () => {
        expect(route.schema.safeParse({ params: route.params, body: { query: 'q', chatMode: 'quick', filters: { kb: ['JIRA'] } } }).success).to.be.false
      })
    })
  }
})

describe('storedScopeOf: the scope a question is stored with', () => {
  it('stores none when the turn had none, so the chat reopens on the agent\'s own sources', () => {
    expect(storedScopeOf({})).to.equal(undefined)
    expect(storedScopeOf({ filters: {} })).to.equal(undefined)
    expect(storedScopeOf({ filters: undefined })).to.equal(undefined)
    const message = buildUserQueryMessage('q', storedScopeOf({}))
    expect(message).to.not.have.property('appliedFilters')
  })

  it('stores the ids an API caller narrowed to', () => {
    expect(storedScopeOf({ filters: { kb: [KB_1, KB_2] } })).to.deep.equal({ kb: [{ id: KB_1 }, { id: KB_2 }] })
    expect(storedScopeOf({ filters: { apps: [], kb: [] } })).to.deep.equal({ apps: [], kb: [] })
  })

  it('a question in a project also says whether its sources were narrowed', () => {
    const filters = { apps: [], kb: [] }
    expect(storedScopeOf({ filters }, true)).to.deep.equal({ ...filters, narrowed: false })
    expect(storedScopeOf({ filters: { kb: [KB_1] } }, true)).to.deep.equal({ kb: [{ id: KB_1 }], narrowed: true })
    for (const body of [{ noSources: true }, { filters, noSources: true }, { appliedFilters: filters, noSources: true }]) {
      expect(storedScopeOf(body, true)).to.deep.equal({ ...filters, narrowed: true })
    }
    expect(storedScopeOf({ noSources: true }), 'outside a project').to.equal(undefined)
    expect(storedScopeOf({}, true)).to.equal(undefined)
    expect(storedScopeOf({ filters: {} }, true)).to.equal(undefined)
    // What the page sends says it itself; its lists alone are kept as sent.
    for (const appliedFilters of [filters, { ...filters, narrowed: false }]) {
      expect(storedScopeOf({ appliedFilters }, true)).to.equal(appliedFilters)
    }
  })

  it('stores what the chat UI sent as sent', () => {
    const applied = { apps: [], kb: [{ id: KB_1, name: 'Hosts', nodeType: 'app', connector: 'KB' }] }
    expect(storedScopeOf({ appliedFilters: applied, filters: { kb: [KB_2] } })).to.equal(applied)
  })
})

describe('appliedScopeOf: the scope a durable run stores with its question', () => {
  it('stores none for a run admitted without a scope, whose filters are {}', () => {
    expect(appliedScopeOf({ filters: {} })).to.deep.equal({})
  })

  it('stores the ids an API caller narrowed to, and what the chat UI sent as sent', () => {
    expect(appliedScopeOf({ filters: { kb: [KB_1] } })).to.deep.equal({ appliedFilters: { kb: [{ id: KB_1 }] } })
    const applied = { apps: [{ id: KB_2, name: 'Customers', nodeType: 'app', connector: 'KB' }], kb: [] }
    expect(appliedScopeOf({ appliedFilters: applied, filters: { apps: [KB_2] } })).to.deep.equal({ appliedFilters: applied })
  })
})

describe('stream turns: a chatMode that is not given takes the default', () => {
  const streams = [
    { name: 'assistant new chat', schema: enterpriseSearchStreamCreateSchema, params: undefined, mode: 'agent' },
    { name: 'assistant follow-up', schema: addMessageStreamParamsSchema, params: { conversationId: CONVERSATION_ID }, mode: 'agent' },
    { name: 'agent new chat', schema: agentStreamCreateSchema, params: { agentKey: 'agent-1' }, mode: 'quick' },
    { name: 'agent follow-up', schema: agentAddMessageParamsSchema, params: { agentKey: 'agent-1', conversationId: CONVERSATION_ID }, mode: 'quick' },
  ] as const

  for (const route of streams) {
    describe(route.name, () => {
      const parse = (body: Record<string, unknown>) =>
        (route.schema as { safeParse: (v: unknown) => { success: boolean; data?: unknown; error?: { message: string } } })
          .safeParse(route.params ? { params: route.params, body } : { body })

      it(`runs in ${route.mode} mode when chatMode is left out`, () => {
        const parsed = parse({ query: 'q' })
        expect(parsed.success, parsed.error?.message).to.equal(true)
        expect((parsed.data as { body: { chatMode: string } }).body.chatMode).to.equal(route.mode)
      })

      it('keeps a chatMode that was sent', () => {
        const sent = route.mode === 'agent' ? 'web_search' : 'deep'
        const parsed = parse({ query: 'q', chatMode: sent })
        expect(parsed.success, parsed.error?.message).to.equal(true)
        expect((parsed.data as { body: { chatMode: string } }).body.chatMode).to.equal(sent)
      })

      it('refuses an unknown chatMode and names the accepted ones', () => {
        const parsed = parse({ query: 'q', chatMode: 'turbo' })
        expect(parsed.success).to.equal(false)
        expect(parsed.error?.message).to.include('chatMode must be one of:')
        expect(parsed.error?.message).to.include(route.mode)
      })
    })
  }

  it('still requires a chatMode on an agent regenerate, so a default never changes the answer\'s mode', () => {
    const parsed = regenerateAgentAnswersParamsSchema.safeParse({
      params: { agentKey: 'agent-1', conversationId: CONVERSATION_ID, messageId: CONVERSATION_ID },
      body: {},
    })
    expect(parsed.success).to.equal(false)
  })
})

describe('a stored scope is accepted back as it was stored', () => {
  const stored = storedScopeOf({ filters: { kb: [KB_1, KB_2] } })

  for (const route of ROUTES) {
    it(`${route.name}: takes the id-only scope stored for an API caller as appliedFilters (asking again)`, () => {
      const body = parsedBody(route, { query: 'q', filters: { kb: [KB_1, KB_2] }, appliedFilters: stored })
      expect(body.appliedFilters).to.deep.equal({ kb: [{ id: KB_1 }, { id: KB_2 }] })
    })
  }

  it('still refuses a node without an id', () => {
    const parsed = agentStreamCreateSchema.safeParse({
      params: { agentKey: 'agent-1' },
      body: { query: 'q', appliedFilters: { kb: [{ name: 'Policies' }] } },
    })
    expect(parsed.success).to.equal(false)
  })
})
