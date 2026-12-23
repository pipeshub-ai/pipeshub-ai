import { withOwnerGrant } from '../helpers/conversation-grant'
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Types } from 'mongoose'
import * as controller from '../../../../src/modules/enterprise_search/controller/es_controller'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { Org } from '../../../../src/modules/user_management/schema/org.schema'
import { EncryptionService } from '../../../../src/libs/encryptor/encryptor'
import { loadConfigurationManagerConfig } from '../../../../src/modules/configuration_manager/config/config'
import { setSlackUserLinkRepository } from '../../../../src/libs/repositories/slack-user-link'
import { SLACK_LINK_REQUIRED_MESSAGE } from '../../../../src/modules/enterprise_search/utils/scoped-request'
import { InMemorySlackUserLinks } from '../../../support/slack/in-memory-slack-links'
import { chatListScope, withCallerScope, withListScope } from '../helpers/list-scope'
import { asRequestUser } from '../../../helpers/request-org-context'
import { FakeAIBackend, FakeSSEResponse, InMemoryChatStore, oid, settle } from './chat-test-harness'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { Project } from '../../../../src/modules/projects/schema/project.schema'
import { behindGuard, realGuards } from '../helpers/guarded-chat'
import { testAcl } from '../helpers/test-extensions'
import { useConversationExtensions } from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { NotificationContainer } from '../../../../src/modules/notification/container/notification.container'
import { CHAT_SECTION_CHANGED_EVENT } from '../../../../src/modules/enterprise_search/utils/chat-section-change'

const chatList = withListScope(controller.getAllConversations as JsonHandler, 'chat', chatListScope)

const appConfig = {
  aiBackend: 'http://ai.test',
  jwtSecret: 'test-jwt-secret',
  scopedJwtSecret: 'test-scoped-secret',
} as never

const ORG = oid()
const OWNER = oid()
const OTHER = oid()
const AGENT_KEY = 'agent-1'

type JsonHandler = (req: never, res: never, next: never) => Promise<unknown>

interface Outcome<T> {
  status: number | undefined
  body: T
  error: (Error & { statusCode?: number }) | undefined
}

async function call<T = Record<string, unknown>>(
  handler: JsonHandler,
  { params = {}, query = {}, body = {}, user = { userId: OWNER, orgId: ORG } }: {
    params?: Record<string, string>
    query?: Record<string, string>
    body?: Record<string, unknown>
    user?: { userId: Types.ObjectId; orgId: Types.ObjectId }
  } = {},
): Promise<Outcome<T>> {
  const res = new FakeSSEResponse()
  const next = sinon.stub()
  const req = withOwnerGrant({ headers: { authorization: 'Bearer token' }, params, query, body, user, context: { requestId: 'req-list' } })
  // As the auth middleware runs it: in the org of the signed-in user, whose ids arrive as strings.
  const signedIn = user?.orgId ? { userId: String(user.userId), orgId: String(user.orgId) } : undefined
  await asRequestUser(signedIn, () => handler(req as never, res as never, next as never))
  await settle()
  return { status: res.statusCode, body: res.jsonBody as T, error: next.firstCall?.args[0] as Outcome<T>['error'] }
}

function fresh(): { store: InMemoryChatStore; ai: FakeAIBackend } {
  const store = new InMemoryChatStore()
  const ai = new FakeAIBackend()
  store.install()
  ai.install()
  return { store, ai }
}

describe('es_controller listing and paging', () => {
  beforeEach(() => registerAppUpstreams(appConfig))
  afterEach(() => registerUpstreams({}))
  beforeEach(() => useConversationExtensions({ acl: testAcl }))
  afterEach(() => useConversationExtensions(undefined))

  afterEach(() => {
    sinon.restore()
  })

  describe('older messages of one conversation, newest page first', () => {
    const cases = [
      { name: 'getConversationById', handler: controller.getConversationById(appConfig) as JsonHandler, agent: false },
      { name: 'getAgentConversationById', handler: controller.getAgentConversationById(appConfig) as JsonHandler, agent: true },
    ]

    for (const c of cases) {
      it(`${c.name}: every message appears on exactly one page and a page past the start is empty`, async () => {
        const { store } = fresh()
        const session = store.addSession({
          orgId: ORG,
          userId: OWNER,
          initiator: OWNER,
          sessionType: c.agent ? 'agent' : 'chat',
          ...(c.agent ? { agentKey: AGENT_KEY } : {}),
        })
        for (let i = 1; i <= 5; i += 1) {
          store.addMessage(session, { messageType: i % 2 ? 'user_query' : 'bot_response', content: `m${String(i)}` })
        }
        const params = { conversationId: String(session._id), agentKey: AGENT_KEY }

        const pages: string[][] = []
        const olderFlags: boolean[] = []
        for (const page of ['1', '2', '3', '4']) {
          const out = await call<{ conversation: { messages: Array<{ content: string }>; pagination: { hasNextPage: boolean } } }>(
            c.handler,
            { params, query: { page, limit: '2', sortOrder: 'asc' } },
          )
          expect(out.error, `page ${page}`).to.equal(undefined)
          pages.push(out.body.conversation.messages.map((m) => m.content).sort())
          olderFlags.push(out.body.conversation.pagination.hasNextPage)
        }

        expect(pages).to.deep.equal([['m4', 'm5'], ['m2', 'm3'], ['m1'], []])
        expect(olderFlags).to.deep.equal([true, true, false, false])
      })
    }
  })

  describe('getAllConversations', () => {
    it('lists only the caller’s own chats, newest activity first, one page at a time', async () => {
      const { store } = fresh()
      for (let i = 1; i <= 3; i += 1) {
        store.addSession({ orgId: ORG, userId: OWNER, initiator: OWNER, title: `mine ${String(i)}`, lastActivityAt: i })
      }
      store.addSession({ orgId: ORG, userId: OTHER, initiator: OTHER, title: 'someone else’s' })
      store.addSession({ orgId: ORG, userId: OWNER, initiator: OWNER, title: 'agent chat', sessionType: 'agent', agentKey: AGENT_KEY })
      store.addSession({ orgId: ORG, userId: OWNER, initiator: OWNER, title: 'archived', isArchived: true })
      store.addSession({ orgId: ORG, userId: OWNER, initiator: OWNER, title: 'temporary', isTemporary: true })

      const first = await call<{ conversations: Array<{ title: string }>; pagination: Record<string, unknown> }>(
        chatList,
        { query: { page: '1', limit: '2' } },
      )
      const second = await call<{ conversations: Array<{ title: string }> }>(chatList, {
        query: { page: '2', limit: '2' },
      })

      expect(first.body.conversations.map((c) => c.title)).to.deep.equal(['mine 3', 'mine 2'])
      expect(second.body.conversations.map((c) => c.title)).to.deep.equal(['mine 1'])
      expect(first.body.pagination).to.include({ totalCount: 3, totalPages: 2, hasNextPage: true, hasPrevPage: false })
    })

    it('source=shared lists chats others shared with the caller, and nothing else', async () => {
      const { store } = fresh()
      store.addSession({ orgId: ORG, userId: OTHER, initiator: OTHER, title: 'shared with me', isShared: true, sharedWith: [{ userId: OWNER, accessLevel: 'read' }] })
      store.addSession({ orgId: ORG, userId: OTHER, initiator: OTHER, title: 'shared with someone else', isShared: true, sharedWith: [{ userId: oid(), accessLevel: 'read' }] })
      store.addSession({ orgId: ORG, userId: OWNER, initiator: OWNER, title: 'mine' })

      const out = await call<{ conversations: Array<{ title: string }> }>(chatList, {
        query: { source: 'shared' },
      })

      expect(out.body.conversations.map((c) => c.title)).to.deep.equal(['shared with me'])
    })

    it('rejects an unknown source instead of guessing', async () => {
      fresh()
      const out = await call(chatList, { query: { source: 'everyone' } })
      expect(out.error?.statusCode).to.equal(400)
    })
  })

  describe('listAllArchivesAgentConversation', () => {
    it('pages through the caller’s archived chats with one agent, newest first', async () => {
      const { store } = fresh()
      for (let i = 1; i <= 3; i += 1) {
        store.addSession({ orgId: ORG, userId: OWNER, initiator: OWNER, sessionType: 'agent', agentKey: AGENT_KEY, title: `archived ${String(i)}`, isArchived: true, archivedBy: OWNER, lastActivityAt: i })
      }
      store.addSession({ orgId: ORG, userId: OWNER, initiator: OWNER, sessionType: 'agent', agentKey: AGENT_KEY, title: 'active', lastActivityAt: 9 })
      store.addSession({ orgId: ORG, userId: OWNER, initiator: OWNER, sessionType: 'agent', agentKey: 'agent-2', title: 'other agent', isArchived: true, archivedBy: OWNER })
      store.addSession({ orgId: ORG, userId: OTHER, initiator: OTHER, sessionType: 'agent', agentKey: AGENT_KEY, title: 'not mine', isArchived: true, archivedBy: OTHER })

      const handler = withListScope(controller.listAllArchivesAgentConversation() as JsonHandler, 'agent', { includeShared: false })
      const page1 = await call<{ conversations: Array<{ title: string }>; pagination: Record<string, unknown>; summary: Record<string, unknown> }>(handler, {
        params: { agentKey: AGENT_KEY },
        query: { page: '1', limit: '2' },
      })
      const page2 = await call<{ conversations: Array<{ title: string }> }>(handler, { params: { agentKey: AGENT_KEY }, query: { page: '2', limit: '2' } })

      expect(page1.body.conversations.map((c) => c.title)).to.deep.equal(['archived 3', 'archived 2'])
      expect(page2.body.conversations.map((c) => c.title)).to.deep.equal(['archived 1'])
      expect(page1.body.pagination).to.include({ totalCount: 3, hasNextPage: true })
      expect(page1.body.summary).to.include({ totalArchived: 3 })
    })
  })

  describe('listAllAgentsArchivedConversationsGrouped', () => {
    function stubAggregate(groups: unknown[], totalAgentCount: number): sinon.SinonStub {
      return sinon.stub(ChatSession, 'aggregate').callsFake(((pipeline: Array<Record<string, unknown>>) =>
        Promise.resolve(pipeline.some((stage) => '$count' in stage) ? [{ totalAgentCount }] : groups)) as never)
    }

    it('hides archives of agents that were deleted and reports agent-level paging', async () => {
      const { ai } = fresh()
      ai.reply(/\/api\/v1\/agent\/\?page=1&/, 200, { agents: [{ _key: 'gone-1' }, { id: 7 }, { _key: '' }], pagination: { hasNext: true } })
      ai.reply(/\/api\/v1\/agent\/\?page=2&/, 200, { agents: [{ _key: 'gone-2' }], pagination: { hasNext: false } })
      const conversation = { _id: oid(), userId: OWNER, initiator: OWNER, updatedAt: new Date('2026-01-02'), archivedBy: OWNER, sharedWith: [] }
      const aggregate = stubAggregate([{ agentKey: AGENT_KEY, conversations: [conversation], totalCount: 7 }], 12)

      const out = await call<{ groups: Array<Record<string, unknown>>; agentPagination: Record<string, unknown> }>(
        withCallerScope(controller.listAllAgentsArchivedConversationsGrouped(appConfig) as JsonHandler),
        { query: { agentPage: '2', agentLimit: '5' } },
      )

      const match = (aggregate.firstCall.args[0] as Array<{ $match?: Record<string, unknown> }>)[0]?.$match
      expect(match?.agentKey).to.deep.equal({ $nin: ['gone-1', '7', 'gone-2'] })
      expect(String(match?.userId)).to.equal(String(OWNER))
      expect(String(match?.orgId)).to.equal(String(ORG))
      const dataPipeline = aggregate.secondCall.args[0] as Array<Record<string, unknown>>
      expect(dataPipeline).to.deep.include({ $skip: 5 })
      expect(dataPipeline).to.deep.include({ $limit: 5 })
      expect(out.body.agentPagination).to.include({ page: 2, limit: 5, totalCount: 12, totalPages: 3, hasNextPage: true, hasPrevPage: true })
      const group = out.body.groups[0] as { pagination: Record<string, unknown>; conversations: Array<{ archivedAt: Date }> }
      expect(group.pagination).to.include({ totalCount: 7, hasNextPage: true })
      expect(group.conversations[0]?.archivedAt).to.deep.equal(conversation.updatedAt)
    })

    it('still lists archives when the AI service cannot say which agents were deleted', async () => {
      const { ai } = fresh()
      ai.reply(/\/api\/v1\/agent\/\?/, 503, { detail: 'down' })
      const aggregate = stubAggregate([], 0)

      const out = await call<{ agentPagination: Record<string, unknown> }>(
        withCallerScope(controller.listAllAgentsArchivedConversationsGrouped(appConfig) as JsonHandler),
        { query: { agentPage: '-3', agentLimit: '1000' } },
      )

      const match = (aggregate.firstCall.args[0] as Array<{ $match?: Record<string, unknown> }>)[0]?.$match
      expect(match).to.not.have.property('agentKey')
      expect(out.body.agentPagination).to.include({ page: 1, limit: 100, totalCount: 0, hasNextPage: false })
    })

    it('refuses a request with no signed-in user', async () => {
      fresh()
      const out = await call(controller.listAllAgentsArchivedConversationsGrouped(appConfig) as JsonHandler, { user: {} as never })
      expect(out.error?.statusCode).to.equal(400)
    })
  })

  describe('fetchDeletedAgentKeysForUser', () => {
    it('returns null, not an empty list, when the AI service is unreachable, so nothing is hidden by mistake', async () => {
      const { ai } = fresh()
      ai.failNetwork(/\/api\/v1\/agent\//, Object.assign(new TypeError('fetch failed'), { cause: { code: 'ECONNREFUSED' } }))
      const clock = sinon.useFakeTimers({ toFake: ['setTimeout'] })
      const pending = controller.fetchDeletedAgentKeysForUser(appConfig, { headers: {} } as never)
      await clock.tickAsync(5000)
      clock.restore()
      expect(await pending).to.equal(null)
    })
  })

  describe('agent usage lookups', () => {
    it('getWebSearchProviderUsage: passes the AI service answer through, and a failed check on as an error, never as no agents', async () => {
      const { ai } = fresh()
      ai.reply(/web-search-usage\/tavily/, 200, { success: true, agents: [{ name: 'Research bot' }] })
      ai.reply(/web-search-usage\/serper/, 500, { detail: 'boom' })
      const handler = controller.getWebSearchProviderUsage(appConfig) as JsonHandler

      const used = await call(handler, { params: { provider: 'tavily' } })
      const failed = await call(handler, { params: { provider: 'serper' } })
      const missing = await call(handler, { params: {} })

      expect(used.body).to.deep.equal({ success: true, agents: [{ name: 'Research bot' }] })
      expect(failed.body).to.be.undefined
      expect(failed.error?.statusCode).to.equal(502)
      expect(failed.error?.message).to.not.include('boom')
      expect(missing.error?.statusCode).to.equal(400)
      expect(ai.calls.map((c) => c.url)).to.deep.equal([
        'http://ai.test/api/v1/agent/web-search-usage/tavily',
        'http://ai.test/api/v1/agent/web-search-usage/serper',
      ])
    })

    it('getModelUsage: passes the AI service answer through, and a failed check on as an error, never as no agents', async () => {
      const { ai } = fresh()
      ai.reply(/model-usage\/used/, 200, { success: true, agents: [{ name: 'Research bot' }] })
      ai.reply(/model-usage\/down/, 503, { detail: 'graph down' })
      ai.reply(/model-usage\/refused/, 400, { detail: "We couldn't check where this model is used." })
      const handler = controller.getModelUsage(appConfig) as JsonHandler

      const used = await call(handler, { params: { model_key: 'used' } })
      const down = await call(handler, { params: { model_key: 'down' } })
      const refused = await call(handler, { params: { model_key: 'refused' } })

      expect(used.body).to.deep.equal({ success: true, agents: [{ name: 'Research bot' }] })
      expect(down.body).to.be.undefined
      expect(down.error?.statusCode).to.equal(503)
      expect(refused.error?.statusCode).to.equal(400)
      expect(refused.error?.message).to.equal("We couldn't check where this model is used.")
    })
  })

  describe('cancelConversationStream', () => {
    it('asks the AI service to stop the run for this conversation, and passes a not-found answer back', async () => {
      const { store, ai } = fresh()
      const session = store.addSession({ orgId: ORG, userId: OWNER, initiator: OWNER })
      ai.reply(/\/api\/v1\/chat\/cancel/, 200, { cancelled: true })

      const out = await call(behindGuard(realGuards(), 'cancel', controller.cancelConversationStream(appConfig) as JsonHandler), {
        params: { conversationId: String(session._id) },
        body: { runId: 'run-9' },
      })

      expect(out.body).to.deep.equal({ cancelled: true })
      expect(ai.calls[0]?.body).to.deep.equal({ runId: 'run-9', conversationId: String(session._id) })
    })
  })

  describe('setConversationProjectVisibility', () => {
    it('refuses to change visibility of a chat that is not in a project, and changes it once it is', async () => {
      const { store } = fresh()
      const session = store.addSession({ orgId: ORG, userId: OWNER, initiator: OWNER })
      const params = { conversationId: String(session._id) }

      const refused = await call(behindGuard(realGuards(), 'linkProject', controller.setConversationProjectVisibility as JsonHandler), { params, body: { visibility: 'project' } })
      expect(refused.error?.statusCode).to.equal(400)
      expect(refused.error?.message).to.equal('Conversation is not linked to a project')

      session.set('projectId', oid())
      sinon.stub(Project, 'findOne').returns({ lean: () => Promise.resolve(null) } as never)
      const bump = sinon.spy(testAcl, 'versionBump')
      const changed = await call(behindGuard(realGuards(), 'linkProject', controller.setConversationProjectVisibility as JsonHandler), { params, body: { visibility: 'project' } })
      expect(changed.body).to.deep.include({ projectVisibility: 'project' })
      expect(store.session(session._id)?.projectVisibility).to.equal('project')
      expect(bump.calledOnce).to.equal(true)
    })

    it("tells the owner's open sidebars when the chat becomes readable by the project or private again, with ids only", async () => {
      const { store } = fresh()
      const projectId = oid()
      const session = store.addSession({ orgId: ORG, userId: OWNER, initiator: OWNER, projectId, title: 'Secret plan' })
      const params = { conversationId: String(session._id) }
      sinon.stub(Project, 'findOne').returns({ lean: () => Promise.resolve(null) } as never)
      const emitted: Array<{ room: string; event: string; data: unknown }> = []
      sinon.stub(NotificationContainer, 'getNotificationService').returns({
        emitToRoom: (room: string, event: string, data: unknown) => {
          emitted.push({ room, event, data })
          return true
        },
      } as never)
      const setTo = (visibility: 'private' | 'project') =>
        call(behindGuard(realGuards(), 'linkProject', controller.setConversationProjectVisibility as JsonHandler), {
          params,
          body: { visibility },
        })
      const told = { room: String(OWNER), event: CHAT_SECTION_CHANGED_EVENT, data: { conversationId: String(session._id), projectId: String(projectId) } }

      expect((await setTo('project')).body).to.deep.include({ projectVisibility: 'project' })
      expect(emitted).to.deep.equal([told])
      // Unchanged: nothing moves, nobody is told.
      expect((await setTo('project')).body).to.deep.include({ projectVisibility: 'project' })
      expect(emitted).to.have.length(1)
      expect((await setTo('private')).body).to.deep.include({ projectVisibility: 'private' })
      expect(emitted).to.deep.equal([told, told])
      expect(JSON.stringify(emitted)).to.not.include('Secret')
    })
  })

  describe('hydrateScopedRequestAsUser: a Slack bot asking on behalf of someone', () => {
    const encryptedSlackConfig = (agentIds: string[]): string => {
      const config = loadConfigurationManagerConfig()
      return EncryptionService.getInstance(config.algorithm, config.secretKey).encrypt(
        JSON.stringify({ configs: agentIds.map((agentId) => ({ agentId })) }),
      )
    }
    const kv = (agentIds: string[]): never => ({ get: sinon.stub().resolves(encryptedSlackConfig(agentIds)) }) as never
    const serviceRequest = (): Record<string, unknown> & { headers: Record<string, string>; user?: Record<string, unknown> } => ({
      headers: { authorization: 'Bearer scoped' },
      params: { agentKey: AGENT_KEY },
      // The bot's token names its configuration and the Slack person, who has linked no PipesHub account.
      tokenPayload: { email: 'Guest@Example.com', configId: 'cfg-1', slackTeamId: 'T0HOME', slackUserId: 'U0GUEST' },
      context: {},
    })

    const previousSecret = process.env.SECRET_KEY
    before(() => {
      process.env.SECRET_KEY = previousSecret ?? 'd7a922daee89530615487f64bbffc35f659e9b41be9a88a9881faa08c78be76c'
    })
    after(() => {
      if (previousSecret === undefined) delete process.env.SECRET_KEY
      else process.env.SECRET_KEY = previousSecret
    })

    beforeEach(() => {
      sinon.stub(Org, 'find').returns({
        limit: () => ({ lean: () => ({ exec: async () => [{ _id: ORG }] }) }),
      } as never)
      sinon.stub(Org, 'findOne').resolves({ _id: ORG } as never)
      setSlackUserLinkRepository(new InMemorySlackUserLinks())
    })
    afterEach(() => setSlackUserLinkRepository())

    const cases: Array<{ name: string; agents: string[]; reply?: [number, unknown] }> = [
      { name: 'the agent is set up for Slack and is a service account', agents: [AGENT_KEY], reply: [200, { isServiceAccount: true }] },
      { name: 'the agent is not set up for Slack', agents: ['another-agent'] },
      { name: 'the agent is not a service account', agents: [AGENT_KEY], reply: [200, { isServiceAccount: false }] },
      { name: 'the AI service cannot confirm it', agents: [AGENT_KEY], reply: [500, { detail: 'boom' }] },
    ]
    for (const c of cases) {
      it(`refuses a Slack person without an account, and mints no stand-in caller, when ${c.name}`, async () => {
        const { ai } = fresh()
        if (c.reply) ai.reply(/internal\/service-account/, c.reply[0], c.reply[1])
        const req = serviceRequest()

        let error: (Error & { statusCode?: number }) | undefined
        try {
          await controller.hydrateScopedRequestAsUser(req as never, appConfig, kv(c.agents))
        } catch (e) {
          error = e as Error & { statusCode?: number }
        }

        expect(error?.statusCode).to.equal(401)
        expect(error?.message).to.equal(SLACK_LINK_REQUIRED_MESSAGE)
        expect(req.user).to.equal(undefined)
        expect(req.headers.authorization).to.equal('Bearer scoped')
        // Nothing about the agent decides this, so the AI service is not even asked.
        expect(ai.calls).to.have.length(0)
      })
    }
  })
})
