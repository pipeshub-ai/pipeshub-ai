import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { buildAiChatRequest, parseChatMode } from '../../../../src/modules/enterprise_search/utils/ai-chat-payload'

const context = (extra: Record<string, unknown> = {}) => ({
  conversationId: 'c1',
  previousConversations: [{ role: 'user_query', content: 'earlier' }],
  isNewConversation: false,
  inProject: false,
  measurementFrames: false,
  ...extra,
})

describe('enterprise_search/utils/ai-chat-payload', () => {
  afterEach(() => sinon.restore())

  describe('parseChatMode', () => {
    it('maps agent and agent:<mode> to agent mode', () => {
      expect(parseChatMode('agent')).to.deep.equal({ chatMode: 'quick', agentMode: true })
      expect(parseChatMode('agent:deep')).to.deep.equal({ chatMode: 'deep', agentMode: true })
    })

    it('passes other modes through and defaults to quick', () => {
      expect(parseChatMode('web_search')).to.deep.equal({ chatMode: 'web_search', agentMode: false })
      expect(parseChatMode(undefined)).to.deep.equal({ chatMode: 'quick', agentMode: false })
    })
  })

  describe('buildAiChatRequest', () => {
    it('sends a search turn to /chat with nulls for absent optional fields', () => {
      const { path, payload } = buildAiChatRequest({ kind: 'assistant' }, { query: 'q', chatMode: 'internal_search' }, context())

      expect(path).to.equal('/api/v1/chat')
      expect(payload).to.deep.equal({
        query: 'q',
        previousConversations: [{ role: 'user_query', content: 'earlier' }],
        filters: {},
        attachments: [],
        modelKey: null,
        modelName: null,
        modelFriendlyName: null,
        reasoningEffort: null,
        timezone: null,
        currentTime: null,
        conversationId: 'c1',
        runId: null,
        chatMode: 'internal_search',
      })
    })

    it("tells an agent's turn what its asker brought with the question, and only such a turn", () => {
      const body = { query: 'q', appliedFilters: { records: [{ id: 'r1', mentioned: true }, { id: 'r2' }] }, attachments: [{ recordId: 'up' }] }
      const sent = (target: Parameters<typeof buildAiChatRequest>[0], turn: Record<string, unknown>) =>
        buildAiChatRequest(target, turn, context()).payload
      const agent = { kind: 'agent' as const, agentKey: 'k' }
      expect(sent(agent, body).askerSources).to.deep.equal(['r1', 'up'])
      expect(sent(agent, { query: 'q' })).not.to.have.property('askerSources')
      expect(sent({ kind: 'assistant' }, body)).not.to.have.property('askerSources')
    })

    it('limits every turn to recordIds through filters.records', () => {
      const body = { query: 'q', recordIds: ['r1', 'r2'], filters: { apps: ['a1'], records: ['r2', 'r0'] } }
      for (const isNewConversation of [true, false]) {
        for (const target of [{ kind: 'assistant' as const }, { kind: 'agent' as const, agentKey: 'k' }]) {
          const { payload } = buildAiChatRequest(target, body, context({ isNewConversation }))
          expect(payload.filters).to.deep.equal({ apps: ['a1'], records: ['r2', 'r0', 'r1'] })
          expect(payload).not.to.have.property('recordIds')
        }
      }
    })

    it('runs an assistant agent turn on the universal agent with tools and capabilities', () => {
      const { path, payload } = buildAiChatRequest(
        { kind: 'assistant' },
        { query: 'q', chatMode: 'agent:deep', tools: ['a.b'], agentCapabilities: { webSearch: false } },
        context(),
      )

      expect(path).to.equal('/api/v1/agent/agentIdPlaceholder/chat')
      expect(payload).to.include({ chatMode: 'deep' })
      expect(payload.tools).to.deep.equal(['a.b'])
      expect(payload.agentCapabilities).to.deep.equal({ webSearch: false })
    })

    it('never forwards tools for a non-agent assistant turn', () => {
      const { payload } = buildAiChatRequest({ kind: 'assistant' }, { query: 'q', tools: ['a.b'] }, context())
      expect(payload).not.to.have.property('tools')
      expect(payload).not.to.have.property('agentCapabilities')
    })

    it('forwards includeRetrievalContext on a non-agent assistant turn of a caller who may have it', () => {
      const { payload } = buildAiChatRequest(
        { kind: 'assistant' },
        { query: 'q', chatMode: 'internal_search', includeRetrievalContext: true },
        context({ measurementFrames: true }),
      )
      expect(payload.includeRetrievalContext).to.equal(true)
    })

    it("drops a member's includeRetrievalContext on every kind of turn", () => {
      for (const target of [{ kind: 'assistant' }, { kind: 'agent', agentKey: 'a1' }] as const) {
        const { payload } = buildAiChatRequest(
          target,
          { query: 'q', chatMode: 'internal_search', includeRetrievalContext: true },
          context(),
        )
        expect(payload).not.to.have.property('includeRetrievalContext')
      }
    })

    it('forwards keywordSearchBudget on assistant, assistant-agent and agent turns', () => {
      for (const [target, body] of [
        [{ kind: 'assistant' }, { query: 'q', chatMode: 'internal_search' }],
        [{ kind: 'assistant' }, { query: 'q', chatMode: 'agent' }],
        [{ kind: 'agent', agentKey: 'a1' }, { query: 'q' }],
      ] as const) {
        const { payload } = buildAiChatRequest(target, { ...body, keywordSearchBudget: 'short' }, context())
        expect(payload.keywordSearchBudget).to.equal('short')
      }
    })

    it('sends no keywordSearchBudget when the request has none, or an unknown one', () => {
      const absent = buildAiChatRequest({ kind: 'assistant' }, { query: 'q', chatMode: 'agent' }, context())
      expect(absent.payload).not.to.have.property('keywordSearchBudget')
      const unknown = buildAiChatRequest(
        { kind: 'assistant' }, { query: 'q', chatMode: 'agent', keywordSearchBudget: 'off' }, context(),
      )
      expect(unknown.payload).not.to.have.property('keywordSearchBudget')
    })

    it('forwards codeVectorScope on assistant, assistant-agent and agent turns', () => {
      for (const [target, body] of [
        [{ kind: 'assistant' }, { query: 'q', chatMode: 'internal_search' }],
        [{ kind: 'assistant' }, { query: 'q', chatMode: 'agent' }],
        [{ kind: 'agent', agentKey: 'a1' }, { query: 'q' }],
      ] as const) {
        for (const scope of ['summary', 'units']) {
          const { payload } = buildAiChatRequest(target, { ...body, codeVectorScope: scope }, context())
          expect(payload.codeVectorScope).to.equal(scope)
        }
      }
    })

    it('sends no codeVectorScope when the request has none, or an unknown one', () => {
      const absent = buildAiChatRequest({ kind: 'assistant' }, { query: 'q', chatMode: 'agent' }, context())
      expect(absent.payload).not.to.have.property('codeVectorScope')
      const unknown = buildAiChatRequest(
        { kind: 'assistant' }, { query: 'q', chatMode: 'agent', codeVectorScope: 'all' }, context(),
      )
      expect(unknown.payload).not.to.have.property('codeVectorScope')
    })

    it('sends an agent turn to its own route, escaping the key, with caller context', () => {
      const { path, payload } = buildAiChatRequest(
        { kind: 'agent', agentKey: 'a/b c' },
        { query: 'q', tools: [], callerDisplayName: ' Ada ', callerEmail: 'ada@example.com', quickMode: true },
        context({ isNewConversation: true }),
      )

      expect(path).to.equal('/api/v1/agent/a%2Fb%20c/chat')
      // Python treats `auto` (or anything unknown) as "run the tier classifier"; a scoped
      // agent is quick-only, so an omitted mode must not fall through to it.
      expect(payload).to.include({ chatMode: 'quick', quickMode: true, callerDisplayName: 'Ada', callerEmail: 'ada@example.com' })
      expect(payload.tools, 'an explicit empty list disables tools').to.deep.equal([])
    })

    it('forwards the answer to a tool approval card on both agent paths', () => {
      const toolApproval = { approvalId: 'ap-1', decision: 'allow', remember: true }
      const agent = buildAiChatRequest({ kind: 'agent', agentKey: 'a1' }, { query: 'q', toolApproval }, context())
      const assistantAgent = buildAiChatRequest({ kind: 'assistant' }, { query: 'q', chatMode: 'agent', toolApproval }, context())
      const search = buildAiChatRequest({ kind: 'assistant' }, { query: 'q', toolApproval }, context())

      expect(agent.payload.toolApproval).to.deep.equal(toolApproval)
      expect(assistantAgent.payload.toolApproval).to.deep.equal(toolApproval)
      // No MCP tools run on the search path.
      expect(search.payload).not.to.have.property('toolApproval')
    })

    it('forwards the row of the card the turn guard bound the answer to', () => {
      const toolApproval = { approvalId: 'ap-1', decision: 'allow', cardRowId: '650000000000000000000a01' }
      const { payload } = buildAiChatRequest({ kind: 'agent', agentKey: 'a1' }, { query: 'Tool approval: allow', toolApproval }, context())
      expect(payload.toolApproval).to.deep.equal(toolApproval)
    })

    it('omits quickMode on an agent follow-up and tools when none were sent', () => {
      const { payload } = buildAiChatRequest({ kind: 'agent', agentKey: 'a1' }, { query: 'q' }, context())
      expect(payload).not.to.have.property('quickMode')
      expect(payload).not.to.have.property('tools')
    })

    it('applies the project scope after the request tools, so the project narrows them', () => {
      sinon.stub(ProjectService, 'buildContext').returns({
        projectId: 'p1',
        instructions: 'Answer as the release team.',
        knowledgeScope: { apps: [], kb: [] },
        tools: ['jira.search'],
        linkedKnowledgeBaseId: null,
      } as never)

      const { payload } = buildAiChatRequest(
        { kind: 'agent', agentKey: 'a1' },
        { query: 'q', tools: ['jira.search', 'gmail.send'] },
        context({ project: {} as never }),
      )

      expect(payload.projectInstructions).to.equal('Answer as the release team.')
      expect(payload.projectId).to.equal('p1')
      expect(payload.tools).to.deep.equal(['jira.search'])
    })

    it('a project turn with every tool turned off has none, for the assistant and for an agent', () => {
      sinon.stub(ProjectService, 'buildContext').returns({
        projectId: 'p1',
        knowledgeScope: { apps: ['app-1'], kb: [] },
        tools: ['jira.search'],
        linkedKnowledgeBaseId: null,
      } as never)
      for (const target of [{ kind: 'assistant' }, { kind: 'agent', agentKey: 'a1' }] as const) {
        const turn = (body: Record<string, unknown>) =>
          buildAiChatRequest(target, { query: 'q', chatMode: 'agent', ...body }, context({ project: {} as never })).payload

        expect(turn({ tools: [] }).tools).to.deep.equal([])
        // The sources are a choice of their own.
        expect(turn({ tools: [] }).filters).to.deep.include({ apps: ['app-1'] })
        // No list sent is nothing turned off.
        expect(turn({}).tools).to.deep.equal(['jira.search'])
      }
    })

    it('a project turn with every source turned off searches only the project\'s own files', () => {
      sinon.stub(ProjectService, 'buildContext').returns({
        projectId: 'p1',
        knowledgeScope: { apps: ['app-1'], kb: ['kb-1'] },
        tools: [],
        linkedKnowledgeBaseId: 'linked-kb',
      } as never)
      const turn = (body: Record<string, unknown>) =>
        buildAiChatRequest({ kind: 'assistant' }, { query: 'q', ...body }, context({ project: {} as never, inProject: true }))
          .payload.filters

      expect(turn({ noSources: true })).to.deep.include({ apps: [], kb: ['linked-kb'] })
      // A loaded project counts by itself.
      const loaded = buildAiChatRequest({ kind: 'assistant' }, { query: 'q', noSources: true }, context({ project: {} as never, inProject: false }))
      expect(loaded.payload.filters).to.deep.include({ apps: [], kb: ['linked-kb'] })
      // Nothing sent and nothing turned off is the whole project.
      expect(turn({})).to.deep.include({ apps: ['app-1'], kb: ['kb-1', 'linked-kb'] })
    })

    it('every source turned off counts only in a project, also when that is not loaded', () => {
      const strict = (target: Parameters<typeof buildAiChatRequest>[0], more: Record<string, unknown> = {}, body: object = { noSources: true }) =>
        buildAiChatRequest(target, { query: 'q', ...body }, context(more)).payload.strictScope

      expect(strict({ kind: 'assistant' }, { inProject: true })).to.equal(true)
      expect(strict({ kind: 'assistant' }, { inProject: true }, {})).to.equal(undefined)
      expect(strict({ kind: 'assistant' })).to.equal(undefined)
      expect(strict({ kind: 'agent', agentKey: 'a1' })).to.equal(undefined)
      expect(strict({ kind: 'assistant' }, {}, { noSources: true, appliedFilters: { apps: [], kb: [] } })).to.equal(undefined)
      expect(strict({ kind: 'assistant' }, {}, { noSources: true, appliedFilters: { apps: [], kb: [], narrowed: false } })).to.equal(undefined)
      // Asked in a project the chat has left since: none stays none.
      expect(strict({ kind: 'assistant' }, {}, { noSources: true, appliedFilters: { apps: [], kb: [], narrowed: true } })).to.equal(true)
      expect(strict({ kind: 'assistant' }, {}, { filters: { strictScope: true } }), 'asked for in the filters').to.equal(true)
    })

    it('asked of no source without a loaded project, the lists are sent empty: one left out is every source to the agent', () => {
      const filters = (body: object, more: Record<string, unknown> = {}, target: Parameters<typeof buildAiChatRequest>[0] = { kind: 'assistant' }) =>
        buildAiChatRequest(target, { query: 'q', noSources: true, ...body }, context(more)).payload.filters
      const none = { apps: [], kb: [] }
      // A tool declined in a chat whose picked sources can't be opened: the page leaves empty filters out.
      const narrowed = { appliedFilters: { ...none, narrowed: true } }

      expect(filters({ ...narrowed, chatMode: 'agent' })).to.deep.equal(none)
      expect(filters(narrowed)).to.deep.equal(none)
      expect(filters(narrowed, {}, { kind: 'agent', agentKey: 'a1' })).to.deep.equal(none)
      expect(filters({ ...narrowed, filters: { people: [{ ids: ['p-1'] }] } })).to.deep.equal({ ...none, people: [{ ids: ['p-1'] }] })
      expect(filters({ chatMode: 'agent' }, { inProject: true }), 'its project is not loaded').to.deep.equal(none)
      expect(filters({ chatMode: 'agent' }) ?? {}, 'ignored for any other question').to.not.have.property('apps')
    })
  })
})
