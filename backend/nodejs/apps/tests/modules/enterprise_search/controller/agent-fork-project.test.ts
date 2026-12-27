import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as controller from '../../../../src/modules/enterprise_search/controller/es_controller'
import * as conversationArtifacts from '../../../../src/modules/artifacts/services/conversation-artifacts.service'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { ChatAnswerClosure } from '../../../../src/modules/enterprise_search/schema/chat.answer.closure.schema'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { behindGuard, guardedProject, realGuards } from '../helpers/guarded-chat'
import { FakeSSEResponse, InMemoryChatStore, oid, settle } from './chat-test-harness'

/**
 * A fork through the routes, of a chat that is in a project: a plain chat's fork stays in the project the forker can
 * see, an agent chat's fork is in none (agent chats are never in a project; one left in a project before the start-up
 * move-out must not pass its project on). The route says which kind it forks.
 */
const appConfig = { connectorBackend: 'http://connectors.test' } as never
const ORG = oid()
const OWNER = oid()
const PROJECT = oid()
const AGENT = 'agent-a'

interface Outcome {
  status: number | undefined
  body: { id?: string } | undefined
  error: Error | undefined
}

describe('fork routes: the project of a forked chat', () => {
  let store: InMemoryChatStore
  let assertAccess: sinon.SinonStub

  beforeEach(() => {
    registerAppUpstreams(appConfig)
    store = new InMemoryChatStore()
    store.install()
    // A fork that fails half-way is discarded with its answer closures; stubbed here unless the store harness keeps them.
    if (!('restore' in ChatAnswerClosure.deleteMany)) sinon.stub(ChatAnswerClosure, 'deleteMany').resolves({ deletedCount: 0 } as never)
    sinon.stub(conversationArtifacts, 'deleteConversationArtifacts').resolves()
    // The project the chats are in, which the route's guard reads; the owner made it.
    guardedProject({ _id: PROJECT, orgId: ORG, userId: OWNER }, [])
    // The forker can see the project: a fork that asks keeps the project.
    assertAccess = sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project: { _id: PROJECT } } as never)
  })
  afterEach(() => {
    sinon.restore()
    registerUpstreams({})
  })

  /** A chat in the project with a question and an answer; the answer is the fork point. */
  const seed = (fields: Record<string, unknown>) => {
    const chat = store.addSession({ orgId: ORG, userId: OWNER, initiator: OWNER, title: 'Report', projectId: PROJECT, projectVisibility: 'private', ...fields })
    store.addMessage(chat, { messageType: 'user_query', content: 'write a report' })
    const bot = store.addMessage(chat, { messageType: 'bot_response', content: 'Done' })
    return { chatId: String(chat._id), messageId: String(bot._id) }
  }

  const fork = async (
    route: 'chat' | 'agent',
    at: { chatId: string; messageId: string },
  ): Promise<Outcome> => {
    const res = new FakeSSEResponse()
    const next = sinon.stub()
    const req = {
      headers: { authorization: 'Bearer token' },
      params: { conversationId: at.chatId, messageId: at.messageId, ...(route === 'agent' && { agentKey: AGENT }) },
      body: {},
      query: {},
      user: { userId: OWNER, orgId: ORG, email: 'owner@example.com' },
      context: { requestId: `req-fork-${route}` },
    } as never
    const handler = route === 'agent' ? controller.forkAgentConversation(appConfig) : controller.forkConversation(appConfig)
    await behindGuard(realGuards(), 'fork', handler as (req: never, res: never, next: never) => Promise<unknown>, route)(req, res as never, next as never)
    await settle()
    return { status: res.statusCode, body: res.jsonBody as Outcome['body'], error: next.firstCall?.args[0] as Error | undefined }
  }

  const forked = (out: Outcome) => store.sessions.find((s) => String(s._id) === out.body?.id)

  it('a plain chat in a project: the fork is in the project (the forker can see it)', async () => {
    const out = await fork('chat', seed({ sessionType: 'chat' }))

    expect(out.error).to.equal(undefined)
    expect(out.status).to.equal(201)
    expect(String(forked(out)?.projectId)).to.equal(String(PROJECT))
    expect(assertAccess.calledOnce).to.equal(true)
  })

  it('an agent chat left in a project: the fork through the agent route is in no project, and the project is never asked', async () => {
    const source = seed({ sessionType: 'agent', agentKey: AGENT, conversationSource: 'agent_chat' })
    // The world: the agent chat is in the project, as one linked before agent chats were kept out of projects.
    expect(String(store.sessions.find((s) => String(s._id) === source.chatId)?.projectId)).to.equal(String(PROJECT))

    const out = await fork('agent', source)

    expect(out.error).to.equal(undefined)
    expect(out.status).to.equal(201)
    const copy = forked(out)
    expect(copy, 'the fork was written').to.not.equal(undefined)
    expect(copy).to.include({ sessionType: 'agent', agentKey: AGENT })
    expect(copy?.projectId ?? null).to.equal(null)
    expect(copy?.projectVisibility ?? null).to.equal(null)
    expect(assertAccess.called, 'no project access check for an agent fork').to.equal(false)
  })
})
