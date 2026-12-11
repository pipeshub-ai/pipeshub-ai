import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Types } from 'mongoose'
import { getProjectRepository } from '../../../../src/libs/repositories/project'
import { getConversationRepository } from '../../../../src/libs/repositories/conversation'
import * as conversationArtifacts from '../../../../src/modules/artifacts/services/conversation-artifacts.service'
import { FakeAIBackend, FakeQuery, InMemoryChatStore, oid } from './chat-test-harness'
import { Users } from '../../../../src/modules/user_management/schema/users.schema'
import { invokeRoute, RouteOutcome } from '../helpers/route-invoker'
import { inRequestOrg } from '../../../helpers/request-org-context'
import { buildRouters, Env } from '../helpers/conversation-world'
import { CONVERSATION_ROUTES, ConversationRoute, urlOf } from '../helpers/conversation-routes'
import { updateAgentFeedback, updateFeedback } from '../../../../src/modules/enterprise_search/controller/es_controller'
import { setConversationContext } from '../../../../src/modules/enterprise_search/services/conversation/http/conversation-context'

/**
 * Nobody reads or changes a conversation that is not theirs, now asked through the routers (guard and handler together).
 */

const ORG = oid()
const OTHER_ORG = oid()
const OWNER = oid()
const STRANGER = oid()
const RECIPIENT = oid()
const OUTSIDER = oid()
const AGENT_KEY = 'agent-1'

type User = { userId: Types.ObjectId; orgId: Types.ObjectId }
const owner: User = { userId: OWNER, orgId: ORG }
const stranger: User = { userId: STRANGER, orgId: ORG }
const recipient: User = { userId: RECIPIENT, orgId: ORG }
const outsider: User = { userId: OUTSIDER, orgId: OTHER_ORG }

interface Setup {
  store: InMemoryChatStore
  ai: FakeAIBackend
  chatId: string
  botMessageId: string
  agentChatId: string
  agentBotMessageId: string
}

function setup(): Setup {
  const store = new InMemoryChatStore()
  const ai = new FakeAIBackend()
  store.install()
  ai.install()

  const chat = store.addSession({
    orgId: ORG,
    userId: OWNER,
    initiator: OWNER,
    title: 'Quarterly numbers',
    sessionType: 'chat',
    isShared: true,
    sharedWith: [{ userId: RECIPIENT, accessLevel: 'read' }],
  })
  store.addMessage(chat, { messageType: 'user_query', content: 'What were Q3 sales?' })
  const bot = store.addMessage(chat, { messageType: 'bot_response', content: 'Q3 sales were 4M.' })

  const agentChat = store.addSession({
    orgId: ORG,
    userId: OWNER,
    initiator: OWNER,
    title: 'Agent chat',
    sessionType: 'agent',
    agentKey: AGENT_KEY,
    conversationSource: 'agent_chat',
  })
  store.addMessage(agentChat, { messageType: 'user_query', content: 'Summarise the roadmap' })
  const agentBot = store.addMessage(agentChat, { messageType: 'bot_response', content: 'The roadmap has 3 themes.' })

  store.writes.length = 0
  return {
    store,
    ai,
    chatId: String(chat._id),
    botMessageId: String(bot._id),
    agentChatId: String(agentChat._id),
    agentBotMessageId: String(agentBot._id),
  }
}

const route = (id: string): ConversationRoute => CONVERSATION_ROUTES.find((r) => r.id === id)!

function asUser(user: User): Record<string, unknown> {
  return { ...user, email: 'someone@example.com' }
}

async function call(
  env: Env,
  id: string,
  user: User,
  s: Setup,
  options: { body?: Record<string, unknown>; conversationId?: string; agentKey?: string } = {},
): Promise<RouteOutcome> {
  const r = route(id)
  return invokeRoute(env[r.kind], {
    method: r.method,
    url: urlOf(r, {
      conversationId: options.conversationId ?? (r.kind === 'agent' ? s.agentChatId : s.chatId),
      messageId: r.kind === 'agent' ? s.agentBotMessageId : s.botMessageId,
      agentKey: options.agentKey ?? AGENT_KEY,
    }),
    body: options.body ?? r.body,
    user: asUser(user),
  })
}

const errorCode = (out: RouteOutcome): string | undefined => (out.body as { error?: { code?: string } } | undefined)?.error?.code

describe('es_controller ownership: nobody reads or changes a conversation that is not theirs', () => {
  let env: Env
  let artifactCleanup: sinon.SinonStub
  before(() => {
    env = buildRouters({ stop: false })
  })
  beforeEach(() => {
    artifactCleanup = sinon.stub(conversationArtifacts, 'deleteConversationArtifacts').resolves()
  })
  afterEach(() => {
    sinon.restore()
  })

  interface DenialCase {
    name: string
    id: string
    body?: Record<string, unknown>
  }

  const denialCases: DenialCase[] = [
    { name: 'getConversationById', id: 'C5' },
    { name: 'addMessage', id: 'C1', body: { query: 'And Q4?' } },
    { name: 'updateTitle', id: 'C13', body: { title: 'Hijacked' } },
    { name: 'updateFeedback', id: 'C14', body: { isHelpful: false } },
    { name: 'archiveConversation', id: 'C15' },
    { name: 'deleteConversationById', id: 'C6' },
    { name: 'shareConversationById', id: 'C7', body: { userIds: [String(oid())] } },
    { name: 'unshareConversationById', id: 'C8', body: { userIds: [String(RECIPIENT)] } },
    { name: 'setConversationProject', id: 'C9', body: { projectId: null } },
    { name: 'setConversationProjectVisibility', id: 'C10', body: { visibility: 'project' } },
    { name: 'cancelConversationStream', id: 'C12' },
  ]

  // Agent routes: strangers, recipients and wrong agent keys are refused by the route guard; see agent-routes.access.test.ts.
  for (const c of denialCases) {
    it(`${c.name}: another user in the same org gets 404 and nothing is written or sent to the AI service`, async () => {
      const s = setup()
      const before = JSON.stringify(s.store.sessions.map((d) => d.toObject()))

      const out = await call(env, c.id, stranger, s, { body: c.body })

      expect(out.error?.statusCode, `${c.name} response`).to.equal(404)
      expect(out.status).to.equal(404)
      expect(errorCode(out)).to.equal('CONVERSATION_NOT_FOUND')
      expect(s.store.writes, 'writes').to.deep.equal([])
      expect(JSON.stringify(s.store.sessions.map((d) => d.toObject()))).to.equal(before)
      expect(s.ai.calls, 'AI service calls').to.deep.equal([])
      expect(artifactCleanup.called, 'artifact cleanup').to.equal(false)
    })
  }

  for (const c of denialCases.filter((x) => x.name !== 'getConversationById' && x.name !== 'updateFeedback')) {
    it(`${c.name}: a read-only recipient of a shared conversation gets 404 and nothing is written`, async () => {
      const s = setup()

      const out = await call(env, c.id, recipient, s, { body: c.body })

      expect(out.error?.statusCode).to.equal(404)
      expect(s.store.writes).to.deep.equal([])
    })
  }

  // SS0: `write` is the collaborator role. Until SS2 it adds nothing a manager could use: the
  // owner alone shares, deletes, archives and sends turns (the turn guard answers with a code).
  // Asked through the routers, as every case here: the conversation guard decides, then the handler. Pin, unpin and a
  // message fork are not in the shared route table, so they are named by path.
  const ownersOnly: Array<{ name: string; method: string; url: (s: Setup) => string; body?: Record<string, unknown> }> = [
    ...denialCases
      .filter((x) => x.name !== 'getConversationById' && x.name !== 'updateFeedback')
      .map((c) => ({
        name: c.name,
        method: route(c.id).method,
        url: (s: Setup) => urlOf(route(c.id), { conversationId: s.chatId, messageId: s.botMessageId }),
        body: c.body ?? route(c.id).body,
      })),
    { name: 'pinConversation', method: 'patch', url: (s) => `/${s.chatId}/pin` },
    { name: 'unpinConversation', method: 'patch', url: (s) => `/${s.chatId}/unpin` },
    { name: 'forkConversation', method: 'post', url: (s) => `/${s.chatId}/message/${s.botMessageId}/fork` },
  ]
  for (const c of ownersOnly) {
    it(`RO-6 ${c.name}: a collaborator (write share) gets 404 and nothing is written`, async () => {
      const s = setup()
      s.store.session(s.chatId)?.set({ sharedWith: [{ userId: RECIPIENT, accessLevel: 'write' }] })

      const out = await invokeRoute(env.chat, { method: c.method as ConversationRoute['method'], url: c.url(s), body: c.body, user: asUser(recipient) })

      expect(out.error?.statusCode).to.equal(404)
      expect(s.store.writes).to.deep.equal([])
    })
  }

  it('RO-7 getConversationById: access.role names the reader\'s role', async () => {
    const s = setup()
    // Real requests carry the user id as a string.
    const role = async (user: User): Promise<unknown> => {
      const out = await invokeRoute(env.chat, {
        method: 'get',
        url: urlOf(route('C5'), { conversationId: s.chatId }),
        user: { ...asUser(user), userId: String(user.userId) },
      })
      return (out.body as { conversation: { access: unknown } }).conversation.access
    }
    expect(await role(owner)).to.deep.equal({ isOwner: true, accessLevel: 'read', role: 'owner' })
    expect(await role(recipient)).to.deep.equal({ isOwner: false, accessLevel: 'read', role: 'viewer' })
    s.store.session(s.chatId)?.set({ sharedWith: [{ userId: RECIPIENT, accessLevel: 'write' }] })
    expect(await role(recipient)).to.deep.equal({ isOwner: false, accessLevel: 'write', role: 'collaborator' })
  })

  it(`getConversationById: a user from another organisation gets 404 even with the right id`, async () => {
    const s = setup()
    const out = await call(env, 'C5', outsider, s)
    expect(out.error?.statusCode).to.equal(404)
  })

  it('getConversationById: the owner and a recipient it was shared with can read it', async () => {
    const s = setup()
    for (const user of [owner, recipient]) {
      const out = await call(env, 'C5', user, s)
      expect(out.status).to.equal(200)
      const conversation = (out.body as { conversation: { title: string; messages: unknown[] } }).conversation
      expect(conversation.title).to.equal('Quarterly numbers')
      expect(conversation.messages).to.have.length(2)
    }
  })

  it(`getConversationById: a project member reads a chat only when its owner made it visible to the project`, async () => {
    const s = setup()
    const projectId = oid()
    const chat = s.store.session(s.chatId)
    chat?.set({ projectId, projectVisibility: 'private' })
    sinon.stub(getProjectRepository(), 'getLive').resolves({
      _id: String(projectId),
      orgId: String(ORG),
      userId: String(OWNER),
      visibility: 'private',
      members: [{ principalType: 'user', principalId: String(STRANGER), role: 'viewer' }],
      aclVersion: 0,
    } as never)

    const hidden = await call(env, 'C5', stranger, s)
    expect(hidden.error?.statusCode).to.equal(404)

    chat?.set({ projectVisibility: 'project' })
    const visible = await call(env, 'C5', stranger, s)
    expect(visible.status).to.equal(200)
  })

  it('updateFeedback: the owner and a recipient it was shared with can rate an answer', async () => {
    const s = setup()
    for (const user of [owner, recipient]) {
      const out = await call(env, 'C14', user, s, { body: { isHelpful: true } })
      expect(out.status, 'feedback status').to.equal(200)
    }
    const feedback = s.store.messagesOf(s.chatId)[1]?.feedback as Array<{ feedbackProvider: Types.ObjectId }>
    expect(feedback.map((f) => String(f.feedbackProvider))).to.deep.equal([String(OWNER), String(RECIPIENT)])
  })

  it("updateFeedback: a recipient rating the owner's answer is answered with the rating it gave, as the owner is", async () => {
    const s = setup()
    const given = async (user: typeof owner) => {
      const out = await call(env, 'C14', user, s, { body: { isHelpful: true, categories: ['excellent_answer'] } })
      expect(out.status, 'feedback status').to.equal(200)
      // Who gave it, when and the metrics differ between the two ratings by nature; the rating itself must not.
      const rest = { ...(out.body as { feedback: Record<string, unknown> }).feedback }
      for (const key of ['timestamp', 'metrics', 'feedbackProvider']) delete rest[key]
      return rest
    }
    const owners = await given(owner)
    expect(owners).to.deep.equal({ isHelpful: true, categories: ['excellent_answer'] })
    expect(await given(recipient)).to.deep.equal(owners)
  })

  it(`updateFeedback: sharing a conversation with one person does not let the rest of the org rate it`, async () => {
    const s = setup()
    const out = await call(env, 'C14', stranger, s, { body: { isHelpful: false } })
    expect(out.error?.statusCode).to.equal(404)
    expect(s.store.messagesOf(s.chatId)[1]?.feedback).to.deep.equal([])
  })

  it('owner controls still work: rename, archive and delete change the owner’s own conversation', async () => {
    const s = setup()
    const renamed = await call(env, 'C13', owner, s, { body: { title: 'Q3 review' } })
    expect(renamed.status).to.equal(200)
    expect(s.store.session(s.chatId)?.title).to.equal('Q3 review')

    const archived = await call(env, 'C15', owner, s)
    expect(archived.status).to.equal(200)
    expect(s.store.session(s.chatId)?.isArchived).to.equal(true)

    const deletedAgent = await call(env, 'A8', owner, s)
    expect(deletedAgent.status).to.equal(200)
    expect(s.store.session(s.agentChatId)?.isDeleted).to.equal(true)
  })

  // The handler-level version asserted an idempotent 200 for a granted conversation that is gone or belongs to another
  // agent. The route guard now answers 404 first, so the conversation is never touched.
  it(`deleteAgentConversationById: a conversation that is gone or belongs to another agent is a 404, and nothing is deleted`, async () => {
    const s = setup()
    const attempts = [
      await call(env, 'A8', owner, s, { agentKey: 'agent-2' }),
      await call(env, 'A8', owner, s, { conversationId: String(oid()) }),
    ]
    for (const out of attempts) {
      expect(out.error?.statusCode).to.equal(404)
      expect(errorCode(out)).to.equal('CONVERSATION_NOT_FOUND')
    }
    expect(s.store.writes).to.deep.equal([])
    expect(s.store.session(s.agentChatId)?.isDeleted).to.equal(false)
    expect(artifactCleanup.called, 'artifact cleanup').to.equal(false)
  })

  it('deleteAgentConversationById: a database failure during the lookup is an error, not a delete', async () => {
    const s = setup()
    const failure = new Error('connection to mongo-0.internal:27017 closed')
    // The guard's lookup goes through the conversation repository.
    sinon.stub(getConversationRepository(), 'findLive').rejects(failure)

    const out = await call(env, 'A8', owner, s)

    expect(out.status).to.equal(500)
    expect(out.error?.message).to.match(/mongo-0/)
    expect(JSON.stringify(out.body)).to.not.match(/mongo-0/)
    expect(s.store.session(s.agentChatId)?.isDeleted).to.equal(false)
  })

  for (const [name, id] of [
    ['deleteConversation', 'C6'],
    ['archiveConversation', 'C15'],
    ['unarchiveConversation', 'C16'],
  ] as const) {
    it(`${name}: a write recipient gets 404 and nothing is written`, async () => {
      const s = setup()
      const shared = s.store.addSession({
        orgId: ORG, userId: OWNER, initiator: OWNER, title: 'Shared', sessionType: 'chat',
        isShared: true, isArchived: name === 'unarchiveConversation',
        sharedWith: [{ userId: RECIPIENT, accessLevel: 'write' }],
      })
      s.store.writes.length = 0
      const out = await call(env, id, recipient, s, { conversationId: String(shared._id) })
      expect(out.error?.statusCode).to.equal(404)
      expect(s.store.writes).to.deep.equal([])
    })
  }

  describe('shareConversationById access level', () => {
    function shareSetup(existing: Array<{ userId: Types.ObjectId; accessLevel: string }> = []) {
      const s = setup()
      s.store.stubNotifications()
      // Recipients are checked against the org's users in Mongo; every id named here is one.
      ;(Users.find as unknown as sinon.SinonStub).callsFake(((filter: { _id?: { $in?: unknown[] } }) =>
        new FakeQuery(() => (filter?._id?.$in ?? []).map((id) => ({ _id: id })))) as never)
      const chat = s.store.addSession({
        orgId: ORG, userId: OWNER, initiator: OWNER, title: 'To share', sessionType: 'chat',
        isShared: existing.length > 0, sharedWith: existing,
      })
      return { s, id: String(chat._id) }
    }

    it('write is stored as write, with no warning (OWD-19)', async () => {
      const { s, id } = shareSetup()
      const out = await call(env, 'C7', owner, s, { conversationId: id, body: { userIds: [String(RECIPIENT)], accessLevel: 'write' } })
      expect(out.error).to.equal(undefined)
      expect(out.status).to.equal(200)
      expect(out.body).to.not.have.property('warnings')
      const rows = s.store.session(id)?.sharedWith as Array<{ userId: unknown; accessLevel: string }>
      expect(rows.map((r) => [String(r.userId), r.accessLevel])).to.deep.equal([[String(RECIPIENT), 'write']])
    })

    it('re-sharing an existing write row at read stores read', async () => {
      const { s, id } = shareSetup([{ userId: RECIPIENT, accessLevel: 'write' }])
      const out = await call(env, 'C7', owner, s, { conversationId: id, body: { userIds: [String(RECIPIENT)], accessLevel: 'read' } })
      expect(out.status).to.equal(200)
      const rows = s.store.session(id)?.sharedWith as Array<{ accessLevel: string }>
      expect(rows.map((r) => r.accessLevel)).to.deep.equal(['read'])
    })

    it('read or omitted access level stores read with no warning', async () => {
      const { s, id } = shareSetup()
      const out = await call(env, 'C7', owner, s, { conversationId: id, body: { userIds: [String(RECIPIENT)] } })
      expect(out.status).to.equal(200)
      expect(out.body).to.not.have.property('warnings')
    })
  })

  describe('a bare isShared flag grants no regenerate', () => {
    it(`regenerateAnswers: a same-org stranger gets 404 and nothing reaches the AI`, async () => {
      const s = setup()
      const open = s.store.addSession({
        orgId: ORG, userId: OWNER, initiator: OWNER, title: 'Flagged shared', sessionType: 'chat',
        isShared: true, sharedWith: [],
      })
      const bot = s.store.addMessage(open, { messageType: 'bot_response', content: 'answer' })
      s.store.writes.length = 0
      const r = route('C11')
      const out = await invokeRoute(env.chat, {
        method: r.method,
        url: urlOf(r, { conversationId: String(open._id), messageId: String(bot._id) }),
        body: r.body,
        user: asUser(stranger),
      })
      expect(out.error?.statusCode).to.equal(404)
      expect(out.res.headersSent, 'no SSE header before the denial').to.equal(false)
      expect(out.res.headers['content-type']).to.equal(undefined)
      expect(out.res.eventsOf('RUN_ERROR')).to.have.length(0)
      expect(s.ai.streamCalls).to.deep.equal([])
      expect(s.store.writes).to.deep.equal([])
    })
  })

  const streamCases = [
    { name: 'addMessageStream', id: 'C3', body: { query: 'And Q4?', chatMode: 'internal_search' } },
    // An assistant mode: the assistant's routes take only its own.
    { name: 'regenerateAnswers', id: 'C11', body: { chatMode: 'internal_search' } },
  ]

  for (const c of streamCases) {
    for (const [who, user] of [['another user', stranger], ['a read-only recipient', recipient]] as const) {
      it(`${c.name}: ${who} is told the conversation was not found, and no answer is generated or saved`, async () => {
        const s = setup()

        // the guard denies before any SSE header, so the client gets a JSON 404 rather than a RUN_ERROR frame.
        const out = await call(env, c.id, user, s, { body: c.body })
        expect(out.error?.statusCode).to.equal(404)
        expect(out.res.body).to.equal('')
        expect(out.res.eventsOf('RUN_ERROR')).to.have.length(0)
        expect(s.ai.streamCalls).to.deep.equal([])
        expect(s.store.writes.filter((w) => w.startsWith('message.'))).to.deep.equal([])
        expect(s.store.messagesOf(s.chatId)).to.have.length(2)
        expect(s.store.messagesOf(s.agentChatId)).to.have.length(2)
      })
    }
  }
})


describe('feedback reloads its conversation by the route\'s kind, whatever the guard granted', () => {
  afterEach(() => sinon.restore())

  /** The handler alone, with a grant on `sessionId`: as if a guard had let the wrong chat through. */
  const rate = async (
    handler: typeof updateFeedback,
    sessionId: string,
    messageId: string,
    agentKey?: string,
  ): Promise<{ status?: number; error?: { statusCode?: number } }> => {
    const req = {
      params: { conversationId: sessionId, messageId, ...(agentKey && { agentKey }) },
      body: { isHelpful: true },
      query: {},
      headers: {},
      user: { userId: String(OWNER), orgId: String(ORG) },
      context: { requestId: 'req-feedback-kind' },
    } as never
    const caller = { userId: String(OWNER), orgId: String(ORG), teamIds: [] }
    setConversationContext(req, {
      caller,
      grant: { session: { _id: new Types.ObjectId(sessionId), orgId: ORG, userId: OWNER } as never, role: 'owner', via: ['owner'] as never, caller },
    })
    let status: number | undefined
    let error: { statusCode?: number } | undefined
    const res = { status: (code: number) => ((status = code), res), json: () => res } as never
    // Behind the auth middleware, in the caller's org.
    await inRequestOrg(handler)(req, res, ((e?: { statusCode?: number }) => {
      error = e
    }) as never)
    return { status, error }
  }

  it('rates the chat the chat route names (control)', async () => {
    const s = setup()
    expect((await rate(updateFeedback, s.chatId, s.botMessageId)).status).to.equal(200)
  })

  it('an agent chat through the chat route is not found', async () => {
    const s = setup()
    const out = await rate(updateFeedback, s.agentChatId, s.agentBotMessageId)
    expect(out.error?.statusCode).to.equal(404)
    expect(s.store.messagesOf(s.agentChatId)[1]?.feedback ?? []).to.deep.equal([])
  })

  it('a chat through the agent route is not found', async () => {
    const s = setup()
    const out = await rate(updateAgentFeedback, s.chatId, s.botMessageId, AGENT_KEY)
    expect(out.error?.statusCode).to.equal(404)
    expect(s.store.messagesOf(s.chatId)[1]?.feedback ?? []).to.deep.equal([])
  })

  it('another agent\'s chat is not found', async () => {
    const s = setup()
    const out = await rate(updateAgentFeedback, s.agentChatId, s.agentBotMessageId, 'agent-2')
    expect(out.error?.statusCode).to.equal(404)
    expect(s.store.messagesOf(s.agentChatId)[1]?.feedback ?? []).to.deep.equal([])
  })
})
