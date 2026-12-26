import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Types } from 'mongoose'
import * as controller from '../../../../src/modules/enterprise_search/controller/es_controller'
import * as conversationArtifacts from '../../../../src/modules/artifacts/services/conversation-artifacts.service'
import * as durableTransaction from '../../../../src/libs/repositories/agent-harness/durable-transaction'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { Users } from '../../../../src/modules/user_management/schema/users.schema'
import { MongoConversationRepository } from '../../../../src/libs/repositories/conversation/mongo'
import { ConversationOperation } from '../../../../src/modules/enterprise_search/services/conversation/domain/types'
import { behindGuard, realGuards } from '../helpers/guarded-chat'
import { agentArchivesScope, agentListScope, chatListScope, ListScopeEnv, withListScope } from '../helpers/list-scope'
import { turnDeps } from '../helpers/turn-deps'
import { inRequestOrg } from '../../../helpers/request-org-context'
import { FakeAIBackend, FakeSSEResponse, holdMetadataAs, InMemoryChatStore, METADATA_FORMS, oid, settle, textOf } from './chat-test-harness'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'

/**
 * Sharing an agent conversation is read-only: the owner shares, a recipient can
 * open the transcript and nothing else. These tests run the real route guards
 * and controllers, as the router mounts them, against an in-memory store that
 * evaluates the real query filters.
 */

const appConfig = {
  aiBackend: 'http://ai.test',
  iamBackend: 'http://iam.test',
  jwtSecret: 'test-jwt-secret',
  scopedJwtSecret: 'test-scoped-secret',
} as never

const ORG = oid()
const OTHER_ORG = oid()
const OWNER = oid()
const RECIPIENT = oid()
const SECOND_RECIPIENT = oid()
const STRANGER = oid()
const OUTSIDER = oid()
const AGENT_KEY = 'agent-1'
const OTHER_AGENT_KEY = 'agent-2'

type User = { userId: Types.ObjectId; orgId: Types.ObjectId }
const owner: User = { userId: OWNER, orgId: ORG }
const recipient: User = { userId: RECIPIENT, orgId: ORG }
const stranger: User = { userId: STRANGER, orgId: ORG }
const outsider: User = { userId: OUTSIDER, orgId: OTHER_ORG }

interface Setup {
  store: InMemoryChatStore
  ai: FakeAIBackend
  agentChatId: string
  agentBotMessageId: string
  plainChatId: string
}

/** One agent chat and one plain chat, both owned by OWNER and not shared with anyone. */
let hookOrgUsers: () => void = () => undefined

/** The fake AI service of the current test, and the client streams the test opened against it. */
let currentAi: FakeAIBackend | undefined
const openedStreams: FakeSSEResponse[] = []

function setup(): Setup {
  const store = new InMemoryChatStore()
  const ai = new FakeAIBackend()
  currentAi = ai
  store.install()
  store.stubNotifications()
  ai.install()
  hookOrgUsers()

  const agentChat = store.addSession({
    orgId: ORG,
    userId: OWNER,
    initiator: OWNER,
    title: 'Roadmap review',
    sessionType: 'agent',
    agentKey: AGENT_KEY,
    conversationSource: 'agent_chat',
  })
  store.addMessage(agentChat, { messageType: 'user_query', content: 'Summarise the roadmap' })
  const bot = store.addMessage(agentChat, { messageType: 'bot_response', content: 'The roadmap has 3 themes.' })

  const plainChat = store.addSession({
    orgId: ORG,
    userId: OWNER,
    initiator: OWNER,
    title: 'Plain chat',
    sessionType: 'chat',
  })
  store.addMessage(plainChat, { messageType: 'user_query', content: 'Hello' })

  store.writes.length = 0
  return {
    store,
    ai,
    agentChatId: String(agentChat._id),
    agentBotMessageId: String(bot._id),
    plainChatId: String(plainChat._id),
  }
}

const shareWith = (s: Setup, ...users: Types.ObjectId[]): void => {
  s.store.session(s.agentChatId)?.set({
    isShared: true,
    sharedWith: users.map((userId) => ({ userId, accessLevel: 'read' })),
  })
  s.store.writes.length = 0
}

function request(user: User, params: Record<string, string>, body: Record<string, unknown> = {}, query: Record<string, unknown> = {}): never {
  return {
    headers: { authorization: 'Bearer token' },
    params,
    body,
    query,
    // The JWT carries ids as strings; ObjectIds here would hide string-vs-ObjectId comparison bugs.
    user: { userId: String(user.userId), orgId: String(user.orgId), email: 'someone@example.com' },
    context: { requestId: 'req-agent-share' },
  } as never
}

type JsonHandler = (req: never, res: never, next: never) => Promise<unknown>
type StreamHandler = (req: never, res: never) => Promise<unknown>

interface JsonOutcome {
  status: number | undefined
  body: unknown
  error: (Error & { statusCode?: number }) | undefined
}

async function callJson(handler: JsonHandler, req: never): Promise<JsonOutcome> {
  const res = new FakeSSEResponse()
  const next = sinon.stub()
  await inRequestOrg(handler)(req, res as never, next as never)
  await settle()
  return { status: res.statusCode, body: res.jsonBody, error: next.firstCall?.args[0] as JsonOutcome['error'] }
}

type Layer = (req: never, res: never, next: (err?: unknown) => void) => unknown

/** The route's middleware, then its handler; an error from any layer goes to `next(err)`, as in Express. */
function mounted(layers: Layer[], handler: JsonHandler): JsonHandler {
  return (req, res, next) =>
    new Promise<void>((resolve, reject) => {
      const step = (i: number): void => {
        if (i === layers.length) {
          Promise.resolve(handler(req, res, next)).then(() => resolve(), reject)
          return
        }
        void layers[i]!(req, res, (err?: unknown) => {
          if (err !== undefined) {
            ;(next as unknown as (e: unknown) => void)(err)
            resolve()
            return
          }
          step(i + 1)
        })
      }
      step(0)
    })
}

/** `authorize(op, 'agent')` then the handler, as the agent router mounts a per-conversation route. */
const agentRoute = (op: ConversationOperation, handler: JsonHandler): JsonHandler =>
  behindGuard(realGuards(), op, handler, 'agent') as JsonHandler

/** `authorize(op, 'agent')`, `runLease('agent')` and the turn handler, as the send and regenerate routes mount them. */
function agentTurnRoute(op: 'send' | 'regenerate', handler: StreamHandler): StreamHandler {
  const guards = realGuards()
  return mounted(
    [guards.authorize(op, 'agent') as Layer, guards.runLease('agent', { op }) as Layer],
    handler as unknown as JsonHandler,
  ) as unknown as StreamHandler
}

/** A refusal sent to `next` before any stream opened, if there was one. */
const refusals = new WeakMap<FakeSSEResponse, Error & { statusCode?: number }>()

async function callStream(handler: StreamHandler, req: never): Promise<FakeSSEResponse> {
  const res = new FakeSSEResponse()
  openedStreams.push(res)
  const next = sinon.stub()
  await inRequestOrg(handler as (...args: unknown[]) => Promise<void>)(req, res, next)
  await settle()
  if (next.called) refusals.set(res, next.firstCall.args[0] as Error)
  return res
}

/** The guard refuses before any SSE header: a 404 through `next`, and no stream frame at all. */
function notFoundMessage(res: FakeSSEResponse): string | undefined {
  const refusal = refusals.get(res)
  expect(refusal, 'a refusal passed to next').to.not.equal(undefined)
  expect(refusal?.statusCode).to.equal(404)
  expect(res.eventsOf('RUN_ERROR'), 'no stream after a refusal').to.have.length(0)
  return refusal?.message
}

const agentParams = (s: Setup, extra: Record<string, string> = {}): Record<string, string> => ({
  conversationId: s.agentChatId,
  agentKey: AGENT_KEY,
  ...extra,
})

const sharedWithOf = (s: Setup): string[] =>
  ((s.store.session(s.agentChatId)?.sharedWith ?? []) as Array<{ userId: Types.ObjectId }>).map((e) => String(e.userId))

const share = (userIds: unknown, accessLevel?: string) => ({ userIds, ...(accessLevel ? { accessLevel } : {}) })

describe('es_controller agent-chat sharing: read-only for recipients, owner-only to change', () => {
  // A turn whose AI stream is left open outlives its test. Under a run limit it ends later, in whatever test runs then and
  // with the store stubs gone, and its chat_stream.end line lands in that test's log capture. Close it while it is ours.
  afterEach(async () => {
    const ai = currentAi
    const streams = openedStreams.splice(0)
    currentAi = undefined
    if (!ai || ai.streamCalls.length === 0) return
    ai.finish()
    await Promise.race([Promise.all(streams.map((res) => res.ended)), settle(40)])
  })
  beforeEach(() => registerAppUpstreams(appConfig))
  afterEach(() => registerUpstreams({}))

  // The users of the caller's organisation, and every filter the recipient lookup was asked with.
  let orgUsers: Set<string>
  let userLookups: Array<Record<string, any>>

  beforeEach(() => {
    sinon.stub(conversationArtifacts, 'deleteConversationArtifacts').resolves()
    orgUsers = new Set([OWNER, RECIPIENT, SECOND_RECIPIENT, STRANGER].map(String))
    userLookups = []
  })

  // Installed after setup(), which installs the store's own Users.find; this one answers from orgUsers.
  hookOrgUsers = (): void => {
    ;(Users.find as unknown as sinon.SinonStub).callsFake((filter: Record<string, any>) => {
      userLookups.push(filter)
      const asked: string[] = ((filter._id?.$in ?? []) as unknown[]).map(String)
      const rows = asked.filter((id) => orgUsers.has(id)).map((id) => ({ _id: new Types.ObjectId(id) }))
      const query = { select: () => query, lean: () => query, exec: async () => rows }
      return query
    })
  }

  afterEach(() => {
    sinon.restore()
  })

  const shareHandler = () => agentRoute('manageSharing', controller.shareAgentConversation(appConfig) as JsonHandler)
  const unshareHandler = () => agentRoute('manageSharing', controller.unshareAgentConversation(appConfig) as JsonHandler)
  const getHandler = () => agentRoute('read', controller.getAgentConversationById(appConfig) as JsonHandler)
  const deleteHandler = () => agentRoute('delete', controller.deleteAgentConversationById(appConfig) as JsonHandler)
  const agentList = (env: ListScopeEnv = {}) =>
    withListScope(controller.getAllAgentConversations as JsonHandler, 'agent', agentListScope, env)

  describe('sharing', () => {
    it('the owner shares with a colleague: it is stored as read access and the response says so', async () => {
      const s = setup()

      const out = await callJson(shareHandler(), request(owner, agentParams(s), share([String(RECIPIENT)])))

      expect(out.status).to.equal(200)
      const body = out.body as { isShared: boolean; sharedWith: Array<{ userId: unknown; accessLevel: string }> }
      expect(body.isShared).to.equal(true)
      expect(body.sharedWith.map((e) => [String(e.userId), e.accessLevel])).to.deep.equal([[String(RECIPIENT), 'read']])
      expect(String(s.store.session(s.agentChatId)?.isShared)).to.equal('true')
      expect(sharedWithOf(s)).to.deep.equal([String(RECIPIENT)])
    })

    it('looks every recipient up in one query, scoped to the caller’s organisation, with no call to another service', async () => {
      const s = setup()

      await callJson(shareHandler(), request(owner, agentParams(s), share([String(RECIPIENT), String(SECOND_RECIPIENT)])))

      expect(userLookups).to.have.length(1)
      expect(String(userLookups[0]?.orgId)).to.equal(String(ORG))
      expect(userLookups[0]?.isDeleted).to.equal(false)
      expect((userLookups[0]?._id.$in as unknown[]).map(String)).to.have.members([String(RECIPIENT), String(SECOND_RECIPIENT)])
      expect(s.ai.calls.some((c) => new URL(c.url).hostname === 'iam.test')).to.equal(false)
    })


    it('grants the recipient the conversation’s artifacts through the AI service, as the owner', async () => {
      const s = setup()

      await callJson(shareHandler(), request(owner, agentParams(s), share([String(RECIPIENT)])))

      const grant = s.ai.calls.find((c) => /\/chat\/artifacts\/permissions$/.test(c.url))
      expect(grant, 'artifact grant call').to.not.equal(undefined)
      expect(grant?.method).to.equal('POST')
      expect(grant?.body).to.deep.equal({ conversationId: s.agentChatId, userIds: [String(RECIPIENT)] })
    })

    it('also grants and later revokes the chat attachments the owner uploaded', async () => {
      const s = setup()
      const chat = s.store.session(s.agentChatId)
      if (chat) s.store.addMessage(chat, { messageType: 'user_query', content: 'See file', attachments: [{ recordId: 'rec-1' }] })
      s.store.writes.length = 0

      await callJson(shareHandler(), request(owner, agentParams(s), share([String(RECIPIENT)])))
      await callJson(unshareHandler(), request(owner, agentParams(s), { userIds: [String(RECIPIENT)] }))

      const calls = s.ai.calls.filter((c) => /\/chat\/attachments\/permissions$/.test(c.url))
      expect(calls.map((c) => c.method)).to.deep.equal(['POST', 'DELETE', 'DELETE'])
      for (const c of calls) expect(c.body).to.deep.equal({ userIds: [String(RECIPIENT)], recordIds: ['rec-1'] })
    })

    it('when the owner deletes a shared conversation its artifacts are removed and the recipient gets 404', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)

      const deleted = await callJson(deleteHandler(), request(owner, agentParams(s)))
      const out = await callJson(getHandler(), request(recipient, agentParams(s)))
      const list = await callJson(agentList(), request(recipient, { agentKey: AGENT_KEY }))

      expect(deleted.status).to.equal(200)
      expect((conversationArtifacts.deleteConversationArtifacts as sinon.SinonStub).calledOnce).to.equal(true)
      expect(out.error?.statusCode).to.equal(404)
      expect((list.body as { sharedWithMeConversations: unknown[] }).sharedWithMeConversations).to.deep.equal([])
    })

    it('sharing twice with the same person, or listing them twice, stores them once', async () => {
      const s = setup()

      await callJson(shareHandler(), request(owner, agentParams(s), share([String(RECIPIENT), String(RECIPIENT)])))
      await callJson(shareHandler(), request(owner, agentParams(s), share([String(RECIPIENT)])))

      expect(sharedWithOf(s)).to.deep.equal([String(RECIPIENT)])
    })

    it('an id written in capitals is the same user: sharing with yourself that way is still refused', async () => {
      const s = setup()

      const out = await callJson(shareHandler(), request(owner, agentParams(s), share([String(OWNER).toUpperCase()])))

      expect(out.error?.statusCode).to.equal(400)
      expect(sharedWithOf(s)).to.deep.equal([])
    })

    it('an id written in capitals is the same user: it does not add a second entry for a recipient', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)

      const out = await callJson(shareHandler(), request(owner, agentParams(s), share([String(RECIPIENT).toUpperCase(), String(RECIPIENT)])))

      expect(out.status).to.equal(200)
      expect(sharedWithOf(s)).to.deep.equal([String(RECIPIENT)])
    })

    it('sharing with a second person keeps the first', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)

      const out = await callJson(shareHandler(), request(owner, agentParams(s), share([String(SECOND_RECIPIENT)])))

      expect(out.status).to.equal(200)
      expect(sharedWithOf(s)).to.have.members([String(RECIPIENT), String(SECOND_RECIPIENT)])
    })

    for (const [who, user] of [
      ['another user in the org', stranger],
      ['a user from another organisation', outsider],
      ['a recipient it was already shared with (no re-sharing)', recipient],
    ] as const) {
      it(`${who} cannot share it: 404 and nothing changes`, async () => {
        const s = setup()
        shareWith(s, RECIPIENT)
        const before = JSON.stringify(s.store.session(s.agentChatId)?.toObject())

        const out = await callJson(shareHandler(), request(user, agentParams(s), share([String(SECOND_RECIPIENT)])))

        expect(out.error?.statusCode).to.equal(404)
        expect(s.store.writes).to.deep.equal([])
        expect(JSON.stringify(s.store.session(s.agentChatId)?.toObject())).to.equal(before)
        expect(s.ai.calls, 'no permission grants').to.deep.equal([])
      })
    }

    it('write access is refused: a read-only share cannot be widened', async () => {
      const s = setup()

      const out = await callJson(shareHandler(), request(owner, agentParams(s), share([String(RECIPIENT)], 'write')))

      expect(out.error?.statusCode).to.equal(400)
      expect(out.error?.message).to.match(/read/i)
      expect(s.store.writes).to.deep.equal([])
      expect(sharedWithOf(s)).to.deep.equal([])
    })

    it('an explicit read access level is accepted', async () => {
      const s = setup()
      const out = await callJson(shareHandler(), request(owner, agentParams(s), share([String(RECIPIENT)], 'read')))
      expect(out.status).to.equal(200)
    })

    it('sharing with yourself is refused', async () => {
      const s = setup()

      const out = await callJson(shareHandler(), request(owner, agentParams(s), share([String(OWNER)])))

      expect(out.error?.statusCode).to.equal(400)
      expect(s.store.writes).to.deep.equal([])
      expect(sharedWithOf(s)).to.deep.equal([])
    })

    it('a user who is not an active member of the organisation (other org, deleted) is refused and nothing is stored', async () => {
      const s = setup()
      orgUsers.delete(String(RECIPIENT))

      const out = await callJson(shareHandler(), request(owner, agentParams(s), share([String(RECIPIENT)])))

      expect(out.error?.statusCode).to.equal(400)
      expect(s.store.writes).to.deep.equal([])
      expect(sharedWithOf(s)).to.deep.equal([])
      expect(s.ai.calls).to.deep.equal([])
    })

    it('one unknown user in a batch refuses the whole batch', async () => {
      const s = setup()
      orgUsers.delete(String(SECOND_RECIPIENT))

      const out = await callJson(shareHandler(), request(owner, agentParams(s), share([String(RECIPIENT), String(SECOND_RECIPIENT)])))

      expect(out.error?.statusCode).to.equal(400)
      expect(sharedWithOf(s)).to.deep.equal([])
    })

    it('a malformed user id is refused', async () => {
      const s = setup()
      const out = await callJson(shareHandler(), request(owner, agentParams(s), share(['not-an-id'])))
      expect(out.error?.statusCode).to.equal(400)
      expect(sharedWithOf(s)).to.deep.equal([])
    })

    it('an empty or missing user list is refused', async () => {
      const s = setup()
      for (const body of [share([]), {}, share('abc')]) {
        const out = await callJson(shareHandler(), request(owner, agentParams(s), body))
        expect(out.error?.statusCode, JSON.stringify(body)).to.equal(400)
      }
      expect(s.store.writes).to.deep.equal([])
    })

    it('the agent in the URL must be the conversation’s agent', async () => {
      const s = setup()
      const out = await callJson(shareHandler(), request(owner, agentParams(s, { agentKey: OTHER_AGENT_KEY }), share([String(RECIPIENT)])))
      expect(out.error?.statusCode).to.equal(404)
      expect(s.store.writes).to.deep.equal([])
    })

    it('a deleted conversation cannot be shared', async () => {
      const s = setup()
      s.store.session(s.agentChatId)?.set({ isDeleted: true })
      const out = await callJson(shareHandler(), request(owner, agentParams(s), share([String(RECIPIENT)])))
      expect(out.error?.statusCode).to.equal(404)
    })

    it('the agent share route cannot share a plain chat, and the plain route cannot share an agent chat', async () => {
      const s = setup()

      const plainViaAgent = await callJson(
        shareHandler(),
        request(owner, { conversationId: s.plainChatId, agentKey: AGENT_KEY }, share([String(RECIPIENT)])),
      )
      const agentViaPlain = await callJson(
        behindGuard(realGuards(), 'manageSharing', controller.shareConversationById(appConfig) as JsonHandler, 'chat') as JsonHandler,
        request(owner, { conversationId: s.agentChatId }, share([String(RECIPIENT)])),
      )

      expect(plainViaAgent.error?.statusCode).to.equal(404)
      expect(agentViaPlain.error?.statusCode).to.equal(404)
      expect(s.store.writes).to.deep.equal([])
    })
  })

  describe('unsharing', () => {
    it('the owner removes one recipient and the other keeps access', async () => {
      const s = setup()
      shareWith(s, RECIPIENT, SECOND_RECIPIENT)

      const out = await callJson(unshareHandler(), request(owner, agentParams(s), { userIds: [String(RECIPIENT)] }))

      expect(out.status).to.equal(200)
      expect(sharedWithOf(s)).to.deep.equal([String(SECOND_RECIPIENT)])
      expect(s.store.session(s.agentChatId)?.isShared).to.equal(true)
    })

    it('removing the last recipient turns sharing off and revokes the artifact grant', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)

      const out = await callJson(unshareHandler(), request(owner, agentParams(s), { userIds: [String(RECIPIENT)] }))

      expect(out.status).to.equal(200)
      expect(s.store.session(s.agentChatId)?.isShared).to.equal(false)
      expect(sharedWithOf(s)).to.deep.equal([])
      const revoke = s.ai.calls.find((c) => /\/chat\/artifacts\/permissions$/.test(c.url))
      expect(revoke?.method).to.equal('DELETE')
      expect(revoke?.body).to.deep.equal({ conversationId: s.agentChatId, userIds: [String(RECIPIENT)] })
    })

    it('after unsharing, the former recipient can no longer open the conversation', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)
      await callJson(unshareHandler(), request(owner, agentParams(s), { userIds: [String(RECIPIENT)] }))

      const out = await callJson(getHandler(), request(recipient, agentParams(s)))

      expect(out.error?.statusCode).to.equal(404)
    })

    it('an id written in capitals still removes that recipient, and the revoke names them in one form', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)

      const out = await callJson(unshareHandler(), request(owner, agentParams(s), { userIds: [String(RECIPIENT).toUpperCase()] }))

      expect(out.status).to.equal(200)
      expect(sharedWithOf(s)).to.deep.equal([])
      expect(s.store.session(s.agentChatId)?.isShared).to.equal(false)
      const revoke = s.ai.calls.find((c) => /\/chat\/artifacts\/permissions$/.test(c.url))
      expect(revoke?.body).to.deep.equal({ conversationId: s.agentChatId, userIds: [String(RECIPIENT)] })
    })

    it('unsharing someone who was never a recipient changes nothing', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)

      const out = await callJson(unshareHandler(), request(owner, agentParams(s), { userIds: [String(STRANGER)] }))

      expect(out.status).to.equal(200)
      expect(sharedWithOf(s)).to.deep.equal([String(RECIPIENT)])
    })

    for (const [who, user] of [
      ['another user in the org', stranger],
      ['a user from another organisation', outsider],
      ['a recipient (cannot remove themselves or others)', recipient],
    ] as const) {
      it(`${who} cannot unshare: 404 and nothing changes`, async () => {
        const s = setup()
        shareWith(s, RECIPIENT, SECOND_RECIPIENT)

        const out = await callJson(unshareHandler(), request(user, agentParams(s), { userIds: [String(SECOND_RECIPIENT)] }))

        expect(out.error?.statusCode).to.equal(404)
        expect(s.store.writes).to.deep.equal([])
        expect(sharedWithOf(s)).to.have.members([String(RECIPIENT), String(SECOND_RECIPIENT)])
        expect(s.ai.calls).to.deep.equal([])
      })
    }

    it('a malformed user id is refused', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)
      const out = await callJson(unshareHandler(), request(owner, agentParams(s), { userIds: ['nope'] }))
      expect(out.error?.statusCode).to.equal(400)
      expect(sharedWithOf(s)).to.deep.equal([String(RECIPIENT)])
    })

    describe('unshare revokes before it removes: a refused revoke changes nothing', () => {
      const ATT = /\/chat\/attachments\/permissions$/
      const ART = /\/chat\/artifacts\/permissions$/
      const withAttachment = (s: Setup): void => {
        const chat = s.store.session(s.agentChatId)
        if (chat) s.store.addMessage(chat, { messageType: 'user_query', content: 'See file', attachments: [{ recordId: 'rec-1' }] })
        s.store.writes.length = 0
      }
      const deletes = (s: Setup): string[] =>
        s.ai.calls.filter((c) => c.method === 'DELETE').map((c) => (ATT.test(c.url) ? 'att' : 'art'))
      const unshareRecipient = (s: Setup, ids = [RECIPIENT]) =>
        callJson(unshareHandler(), request(owner, agentParams(s), { userIds: ids.map(String) }))

      it('artifacts 503 Retry-After: 5 -> 503 with retryAfter, list and store untouched', async () => {
        const s = setup()
        shareWith(s, RECIPIENT)
        s.ai.reply(ART, 503, { detail: 'DATABASE_UNREACHABLE' }, { 'retry-after': '5' })

        const out = await unshareRecipient(s)

        expect(out.status).to.equal(undefined)
        expect(out.error?.statusCode).to.equal(503)
        expect((out.error as any)?.metadata?.retryAfter).to.equal('5')
        expect(sharedWithOf(s)).to.deep.equal([String(RECIPIENT)])
        expect(s.store.writes).to.deep.equal([])
      })

      it('attachments 503 -> 503, no artifacts call, list untouched', async () => {
        const s = setup()
        withAttachment(s)
        shareWith(s, RECIPIENT)
        s.ai.reply(ATT, 503, { detail: 'DATABASE_UNREACHABLE' }, { 'retry-after': '5' })

        const out = await unshareRecipient(s)

        expect(out.error?.statusCode).to.equal(503)
        expect(deletes(s)).to.deep.equal(['att'])
        expect(sharedWithOf(s)).to.deep.equal([String(RECIPIENT)])
      })

      it('attachments 500 -> 5xx, list untouched', async () => {
        const s = setup()
        withAttachment(s)
        shareWith(s, RECIPIENT)
        s.ai.reply(ATT, 500, { detail: 'boom' })

        const out = await unshareRecipient(s)

        expect(out.error?.statusCode).to.be.at.least(500)
        expect(sharedWithOf(s)).to.deep.equal([String(RECIPIENT)])
      })

      it('query service unreachable -> 503, list untouched', async () => {
        const s = setup()
        shareWith(s, RECIPIENT)
        s.ai.failNetwork(ART, Object.assign(new TypeError('fetch failed'), { cause: { code: 'ECONNREFUSED' } }))

        const out = await unshareRecipient(s)

        expect(out.error?.statusCode).to.equal(503)
        expect(sharedWithOf(s)).to.deep.equal([String(RECIPIENT)])
      })

      it('query service timeout -> 504, list untouched', async () => {
        const s = setup()
        shareWith(s, RECIPIENT)
        s.ai.failNetwork(ART, Object.assign(new Error('The operation was aborted due to timeout'), { name: 'TimeoutError' }))

        const out = await unshareRecipient(s)

        expect(out.error?.statusCode).to.equal(504)
        expect(sharedWithOf(s)).to.deep.equal([String(RECIPIENT)])
      })

      it('a chat without attachments sends no attachments DELETE', async () => {
        const s = setup()
        shareWith(s, RECIPIENT)

        const out = await unshareRecipient(s)

        expect(out.status).to.equal(200)
        expect(deletes(s)).to.deep.equal(['art', 'art'])
      })

      it('a chat taken over takes back what each owner it had gave', async () => {
        const s = setup()
        withAttachment(s)
        shareWith(s, RECIPIENT)
        const earlier = 'e'.repeat(24)
        Object.assign(s.store.session(s.agentChatId)!, { metadata: { handedOver: [{ from: earlier, seq: 1 }] } })

        const out = await unshareRecipient(s)

        expect(out.status).to.equal(200)
        const askedAs = s.ai.calls.filter((c) => c.method === 'DELETE').map((c) => {
          const token = String(new Headers(c.headers as never).get('authorization')).split('.')[1]!
          return [(JSON.parse(Buffer.from(token, 'base64url').toString()) as { userId: string }).userId, ATT.test(c.url) ? 'att' : 'art']
        })
        const once = [[String(owner.userId), 'att'], [String(owner.userId), 'art'], [earlier, 'att'], [earlier, 'art']]
        expect(askedAs).to.deep.equal([...once, ...once])
      })

      it('an attachment added while the revokes run is revoked after the commit', async () => {
        const s = setup()
        withAttachment(s)
        shareWith(s, RECIPIENT)
        let added = false
        s.ai.replyWith(ART, () => {
          const chat = s.store.session(s.agentChatId)
          if (!added && chat) {
            added = true
            s.store.addMessage(chat, { messageType: 'user_query', content: 'One more', attachments: [{ recordId: 'rec-2' }] })
          }
          return { status: 200, body: {} }
        })

        const out = await unshareRecipient(s)

        expect(out.status).to.equal(200)
        expect(deletes(s)).to.deep.equal(['att', 'art', 'att', 'art'])
        const repeat = s.ai.calls.filter((c) => c.method === 'DELETE' && ATT.test(c.url))[1]
        expect((repeat?.body as { recordIds: string[] }).recordIds).to.have.members(['rec-1', 'rec-2'])
      })

      it('a failed re-read after the commit still answers 200 and repeats the revoke on the earlier list', async () => {
        const s = setup()
        withAttachment(s)
        shareWith(s, RECIPIENT)
        const read = sinon.stub(MongoConversationRepository.prototype, 'listAttachmentsAndCitedRecords')
        read.callThrough()
        read.onSecondCall().rejects(new Error('store down'))

        const out = await unshareRecipient(s)

        expect(out.status).to.equal(200)
        expect(sharedWithOf(s)).to.deep.equal([])
        expect(deletes(s)).to.deep.equal(['att', 'art', 'att', 'art'])
        const repeat = s.ai.calls.filter((c) => c.method === 'DELETE' && ATT.test(c.url))[1]
        expect((repeat?.body as { recordIds: string[] }).recordIds).to.deep.equal(['rec-1'])
      })

      it('a refused revoke writes no participant-journal event; the retry writes one', async () => {
        const s = setup()
        shareWith(s, RECIPIENT)
        // The real one needs a replica set; the unit of work it wraps is the same either way. The handle has no
        // session, as the unit of work hands out on a standalone server.
        sinon.stub(durableTransaction, 'inDurableTransaction').callsFake((work) => work({ session: undefined } as never))
        const participantsChanged = sinon.stub().resolves()
        // Behind the route's guard, as the router mounts it; the sharing service is the default one.
        const handler = agentRoute(
          'manageSharing',
          controller.unshareAgentConversation(appConfig, undefined, () => ({ participantsChanged }) as never) as JsonHandler,
        )
        const unshare = () => callJson(handler, request(owner, agentParams(s), { userIds: [String(RECIPIENT)] }))
        s.ai.reply(ART, 503, { detail: 'DATABASE_UNREACHABLE' }, { 'retry-after': '5' })

        expect((await unshare()).error?.statusCode).to.equal(503)
        expect(participantsChanged.called).to.equal(false)

        s.ai.resetReplies()
        expect((await unshare()).status).to.equal(200)
        expect(participantsChanged.callCount).to.equal(1)
      })

      it('outage then retry: 200, recipient removed, DELETEs att, art, commit, att, art', async () => {
        const s = setup()
        withAttachment(s)
        shareWith(s, RECIPIENT)
        s.ai.reply(ART, 503, { detail: 'DATABASE_UNREACHABLE' }, { 'retry-after': '5' })
        await unshareRecipient(s)
        s.ai.resetReplies()
        s.ai.calls.length = 0
        const order: string[] = []
        const at = (tag: string) => (): { status: number; body: unknown } => {
          order.push(`${tag}@${s.store.writes.length}`)
          return { status: 200, body: { revoked: 0 } }
        }
        s.ai.replyWith(ATT, at('att'))
        s.ai.replyWith(ART, at('art'))

        const out = await unshareRecipient(s)

        expect(out.status).to.equal(200)
        expect(sharedWithOf(s)).to.deep.equal([])
        expect(order).to.deep.equal(['att@0', 'art@0', 'att@1', 'art@1'])
      })

      it('a 2xx that revoked nothing is a success', async () => {
        const s = setup()
        shareWith(s, RECIPIENT)
        s.ai.reply(ART, 200, { revoked: 0 })

        const out = await unshareRecipient(s)

        expect(out.status).to.equal(200)
        expect(sharedWithOf(s)).to.deep.equal([])
      })

      it('two users, artifacts 503 -> both still listed', async () => {
        const s = setup()
        shareWith(s, RECIPIENT, SECOND_RECIPIENT)
        s.ai.reply(ART, 503, { detail: 'DATABASE_UNREACHABLE' })

        const out = await unshareRecipient(s, [RECIPIENT, SECOND_RECIPIENT])

        expect(out.error?.statusCode).to.equal(503)
        expect(sharedWithOf(s)).to.have.members([String(RECIPIENT), String(SECOND_RECIPIENT)])
      })

      it('the post-commit repeat failing does not fail the unshare', async () => {
        const s = setup()
        shareWith(s, RECIPIENT)
        let n = 0
        s.ai.replyWith(ART, () => (++n === 1 ? { status: 200, body: { revoked: 1 } } : { status: 503, body: { detail: 'x' } }))

        const out = await unshareRecipient(s)

        expect(out.status).to.equal(200)
        expect(sharedWithOf(s)).to.deep.equal([])
        expect(n).to.equal(2)
      })

      for (const status of [401, 403, 422]) {
        it(`a ${status} from the query service fails the unshare as a 500 (never relayed to the owner) and keeps the list`, async () => {
          const s = setup()
          shareWith(s, RECIPIENT)
          s.ai.reply(ART, status, { detail: 'Invalid service token' })

          const out = await unshareRecipient(s)

          expect(out.status).to.equal(undefined)
          expect(out.error?.statusCode).to.equal(500)
          expect(out.error?.message).to.not.include('Invalid service token')
          expect(sharedWithOf(s)).to.deep.equal([String(RECIPIENT)])
        })
      }

      it('the share route stays best-effort: a refused grant still shares', async () => {
        const s = setup()
        s.ai.reply(ART, 503, { detail: 'DATABASE_UNREACHABLE' })

        const out = await callJson(shareHandler(), request(owner, agentParams(s), share([String(RECIPIENT)])))

        expect(out.status).to.equal(200)
        expect(sharedWithOf(s)).to.deep.equal([String(RECIPIENT)])
      })
    })

    it('the agent unshare route cannot touch a plain chat', async () => {
      const s = setup()
      s.store.session(s.plainChatId)?.set({ isShared: true, sharedWith: [{ userId: RECIPIENT, accessLevel: 'read' }] })
      s.store.writes.length = 0

      const out = await callJson(
        unshareHandler(),
        request(owner, { conversationId: s.plainChatId, agentKey: AGENT_KEY }, { userIds: [String(RECIPIENT)] }),
      )

      expect(out.error?.statusCode).to.equal(404)
      expect(s.store.writes).to.deep.equal([])
      expect(s.ai.calls).to.deep.equal([])
    })
  })

  describe('reading a shared conversation', () => {
    it('a recipient opens the transcript; the owner’s identity is shown and the recipient list is not', async () => {
      const s = setup()
      shareWith(s, RECIPIENT, SECOND_RECIPIENT)

      const out = await callJson(getHandler(), request(recipient, agentParams(s)))

      expect(out.status).to.equal(200)
      const conversation = (out.body as { conversation: Record<string, unknown> }).conversation
      expect(conversation.title).to.equal('Roadmap review')
      expect(conversation.messages).to.have.length(2)
      expect(conversation.access).to.deep.equal({ isOwner: false, accessLevel: 'read', role: 'viewer' })
      expect(conversation.sharedWith, 'other recipients stay private').to.equal(undefined)
      expect((conversation.sharedBy as { userId: string }).userId).to.equal(String(OWNER))
    })

    it('opening it writes nothing', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)
      await callJson(getHandler(), request(recipient, agentParams(s)))
      expect(s.store.writes).to.deep.equal([])
    })

    it('catches the recipient up on artifacts created after the share, granting as the owner', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)

      await callJson(getHandler(), request(recipient, agentParams(s)))

      const grant = s.ai.calls.find((c) => /\/chat\/artifacts\/permissions$/.test(c.url))
      expect(grant?.body).to.deep.equal({ conversationId: s.agentChatId, userIds: [String(RECIPIENT)] })
      expect(grant?.headers.authorization).to.match(/^Bearer /)
    })

    it('the owner still sees their own list of recipients and no AI-service grant is made', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)

      const out = await callJson(getHandler(), request(owner, agentParams(s)))

      const conversation = (out.body as { conversation: Record<string, unknown> }).conversation
      expect(conversation.access).to.deep.equal({ isOwner: true, accessLevel: 'read', role: 'owner' })
      expect((conversation.sharedWith as unknown[]).length).to.equal(1)
      expect(conversation.sharedBy).to.equal(undefined)
      expect(s.ai.calls).to.deep.equal([])
    })

    it('someone it was not shared with gets 404, even when the conversation is shared with others', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)
      const out = await callJson(getHandler(), request(stranger, agentParams(s)))
      expect(out.error?.statusCode).to.equal(404)
    })

    it('isShared alone grants nothing: the user must be on the recipient list', async () => {
      const s = setup()
      s.store.session(s.agentChatId)?.set({ isShared: true, sharedWith: [] })
      const out = await callJson(getHandler(), request(stranger, agentParams(s)))
      expect(out.error?.statusCode).to.equal(404)
    })

    it('a recipient entry without isShared grants nothing (a stale or half-written share)', async () => {
      const s = setup()
      s.store.session(s.agentChatId)?.set({ isShared: false, sharedWith: [{ userId: RECIPIENT, accessLevel: 'read' }] })
      const out = await callJson(getHandler(), request(recipient, agentParams(s)))
      expect(out.error?.statusCode).to.equal(404)
    })

    it('a recipient id from another organisation grants nothing', async () => {
      const s = setup()
      s.store.session(s.agentChatId)?.set({ isShared: true, sharedWith: [{ userId: OUTSIDER, accessLevel: 'read' }] })
      const out = await callJson(getHandler(), request(outsider, agentParams(s)))
      expect(out.error?.statusCode).to.equal(404)
    })

    it('the URL’s agent must match: a recipient cannot reach it through another agent’s path', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)
      const out = await callJson(getHandler(), request(recipient, agentParams(s, { agentKey: OTHER_AGENT_KEY })))
      expect(out.error?.statusCode).to.equal(404)
    })

    it('once the owner deletes the conversation the recipient gets 404', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)
      s.store.session(s.agentChatId)?.set({ isDeleted: true })
      const out = await callJson(getHandler(), request(recipient, agentParams(s)))
      expect(out.error?.statusCode).to.equal(404)
    })

    it('once the owner archives the conversation the recipient gets 404 and the owner still opens it', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)
      s.store.session(s.agentChatId)?.set({ isArchived: true, archivedBy: OWNER })

      const asRecipient = await callJson(getHandler(), request(recipient, agentParams(s)))
      const asOwner = await callJson(getHandler(), request(owner, agentParams(s)))

      expect(asRecipient.error?.statusCode).to.equal(404)
      expect(asOwner.status).to.equal(200)
    })

    for (const form of METADATA_FORMS) it(`neither the owner nor a recipient is told whose chat it was before a hand-over (${form})`, async () => {
      const s = setup()
      shareWith(s, RECIPIENT)
      const earlier = String(oid())
      const chat = s.store.session(s.agentChatId)!
      chat.set({
        metadata: { handedOver: [{ from: earlier, seq: 1 }] },
        failedRunBy: earlier,
        conversationErrors: [{ message: 'The model is busy.', requestedBy: earlier }],
      })
      s.store.addMessage(chat, { messageType: 'user_query', content: 'asked before', authorUserId: earlier })
      s.store.addMessage(chat, { messageType: 'bot_response', content: 'answered before', requestedBy: earlier })
      holdMetadataAs(chat, form)
      for (const user of [owner, recipient]) {
        const out = await callJson(getHandler(), request(user, agentParams(s)))
        expect(out.status).to.equal(200)
        expect(textOf(out.body)).to.not.include(earlier)
        expect(textOf(out.body), 'the earlier turns stay').to.include('asked before')
      }
    })

    it('the plain-chat read route does not expose an agent chat shared with the recipient', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)
      const out = await callJson(
        behindGuard(realGuards(), 'read', controller.getConversationById(appConfig) as JsonHandler, 'chat') as JsonHandler,
        request(recipient, { conversationId: s.agentChatId }),
      )
      expect(out.error?.statusCode).to.equal(404)
    })
  })

  describe('listing', () => {
    const list = (user: User, env: ListScopeEnv = {}) => callJson(agentList(env), request(user, { agentKey: AGENT_KEY }))

    it('a shared conversation shows up for the recipient under "shared with me", not in their own list', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)

      const out = await list(recipient)

      const body = out.body as {
        conversations: Array<{ _id: unknown }>
        sharedWithMeConversations: Array<Record<string, unknown>>
      }
      expect(body.conversations).to.deep.equal([])
      expect(body.sharedWithMeConversations.map((c) => String(c._id))).to.deep.equal([s.agentChatId])
      const row = body.sharedWithMeConversations[0] as Record<string, unknown>
      expect(row.isOwner).to.equal(false)
      expect(row.sharedWith, 'recipient list is not leaked in the list').to.equal(undefined)
      expect((row.sharedBy as { userId: string }).userId).to.equal(String(OWNER))
    })

    it('the owner sees it in their own list and not under "shared with me"', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)

      const out = await list(owner)

      const body = out.body as { conversations: Array<{ _id: unknown }>; sharedWithMeConversations: unknown[] }
      expect(body.conversations.map((c) => String(c._id))).to.deep.equal([s.agentChatId])
      expect(body.sharedWithMeConversations).to.deep.equal([])
    })

    it('another user sees nothing', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)
      const out = await list(stranger)
      const body = out.body as { conversations: unknown[]; sharedWithMeConversations: unknown[] }
      expect(body.conversations).to.deep.equal([])
      expect(body.sharedWithMeConversations).to.deep.equal([])
    })

    it('a project member who sees the chat through its project is not told who it was shared with', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)
      const projectId = oid()
      s.store.session(s.agentChatId)?.set({ projectId, projectVisibility: 'project' })
      const membership: ListScopeEnv = { projectIds: [String(projectId)] }

      const asMember = await list(stranger, membership)
      const asOwner = await list(owner, membership)

      const memberRows = (asMember.body as { conversations: Array<Record<string, unknown>> }).conversations
      const ownerRows = (asOwner.body as { conversations: Array<Record<string, unknown>> }).conversations
      expect(memberRows.map((c) => String(c._id))).to.deep.equal([s.agentChatId])
      expect(memberRows[0]?.sharedWith).to.equal(undefined)
      expect((ownerRows[0]?.sharedWith as unknown[]).length).to.equal(1)
    })

    it('a conversation shared under one agent is not listed under another agent', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)
      const out = await callJson(agentList(), request(recipient, { agentKey: OTHER_AGENT_KEY }))
      expect((out.body as { sharedWithMeConversations: unknown[] }).sharedWithMeConversations).to.deep.equal([])
    })

    it('an unshared conversation disappears from the recipient’s list', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)
      await callJson(unshareHandler(), request(owner, agentParams(s), { userIds: [String(RECIPIENT)] }))
      const out = await list(recipient)
      expect((out.body as { sharedWithMeConversations: unknown[] }).sharedWithMeConversations).to.deep.equal([])
    })

    it('the owner’s archived list does not include a conversation merely shared with them', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)
      s.store.session(s.agentChatId)?.set({ isArchived: true, archivedBy: OWNER })
      const out = await callJson(
        withListScope(controller.listAllArchivesAgentConversation() as JsonHandler, 'agent', agentArchivesScope),
        request(recipient, { agentKey: AGENT_KEY }),
      )
      expect((out.body as { conversations: unknown[] }).conversations).to.deep.equal([])
    })
  })

  describe('the global "shared with me" list', () => {
    const listConversations = (user: User, source: 'owned' | 'shared') =>
      callJson(withListScope(controller.getAllConversations as JsonHandler, 'any', chatListScope), request(user, {}, {}, { source }))

    const idsOf = (out: JsonOutcome) => (out.body as { conversations: Array<{ _id: unknown }> }).conversations.map((c) => String(c._id))

    it('includes an agent chat shared with the recipient, with the agent key needed to open it', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)

      const out = await listConversations(recipient, 'shared')

      expect(idsOf(out)).to.deep.equal([s.agentChatId])
      const row = (out.body as { conversations: Array<Record<string, unknown>> }).conversations[0] as Record<string, unknown>
      expect(row.agentKey).to.equal(AGENT_KEY)
      expect(row.isOwner).to.equal(false)
      expect((row.sharedBy as { userId: string }).userId).to.equal(String(OWNER))
    })

    it('does not list an agent chat nobody shared with the user', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)
      expect(idsOf(await listConversations(stranger, 'shared'))).to.deep.equal([])
      expect(idsOf(await listConversations(outsider, 'shared'))).to.deep.equal([])
      expect(s.agentChatId).to.not.equal('')
    })

    it('does not list an agent chat once it is unshared or deleted', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)
      s.store.session(s.agentChatId)?.set({ isDeleted: true })
      expect(idsOf(await listConversations(recipient, 'shared'))).to.deep.equal([])

      s.store.session(s.agentChatId)?.set({ isDeleted: false, isShared: false })
      expect(idsOf(await listConversations(recipient, 'shared'))).to.deep.equal([])
    })

    it('keeps agent chats out of the owner’s own plain-chat list', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)
      expect(idsOf(await listConversations(owner, 'owned'))).to.deep.equal([s.plainChatId])
    })

    it('still lists a plain chat shared with the recipient next to the agent chat', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)
      s.store.session(s.plainChatId)?.set({ isShared: true, sharedWith: [{ userId: RECIPIENT, accessLevel: 'read' }] })
      expect(idsOf(await listConversations(recipient, 'shared'))).to.have.members([s.agentChatId, s.plainChatId])
    })
  })

  describe('a recipient can never change the conversation', () => {
    interface JsonCase {
      name: string
      op: ConversationOperation
      handler: () => JsonHandler
      body?: Record<string, unknown>
    }
    const jsonCases: JsonCase[] = [
      { name: 'updateAgentConversationTitle', op: 'rename', handler: () => controller.updateAgentConversationTitle as JsonHandler, body: { title: 'Hijacked' } },
      { name: 'updateAgentFeedback', op: 'feedback', handler: () => controller.updateAgentFeedback as JsonHandler, body: { isHelpful: false } },
      { name: 'archiveAgentConversation', op: 'archiveSelf', handler: () => controller.archiveAgentConversation as JsonHandler },
      { name: 'unarchiveAgentConversation', op: 'archiveSelf', handler: () => controller.unarchiveAgentConversation as JsonHandler },
      { name: 'cancelAgentConversationStream', op: 'cancel', handler: () => controller.cancelAgentConversationStream(appConfig) as JsonHandler, body: { runId: 'run-1' } },
      { name: 'forkAgentConversation', op: 'fork', handler: () => controller.forkAgentConversation(appConfig) as JsonHandler },
      {
        name: 'setConversationProject',
        op: 'linkProject',
        handler: () => ((req: never, res: never, next: never) => controller.setConversationProject(req, res, next, appConfig)) as JsonHandler,
        body: { projectId: null },
      },
      { name: 'setConversationProjectVisibility', op: 'linkProject', handler: () => controller.setConversationProjectVisibility as JsonHandler, body: { visibility: 'project' } },
    ]

    for (const c of jsonCases) {
      it(`${c.name}: 404, nothing written, nothing sent to the AI service`, async () => {
        const s = setup()
        shareWith(s, RECIPIENT)
        const before = JSON.stringify(s.store.sessions.map((d) => d.toObject()))

        const out = await callJson(agentRoute(c.op, c.handler()), request(recipient, agentParams(s, { messageId: s.agentBotMessageId }), c.body))

        expect(out.error?.statusCode).to.equal(404)
        expect(s.store.writes).to.deep.equal([])
        expect(JSON.stringify(s.store.sessions.map((d) => d.toObject()))).to.equal(before)
        expect(s.ai.calls).to.deep.equal([])
      })
    }

    it('deleteAgentConversationById: 404, nothing is deleted and no artifact is removed', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)

      const out = await callJson(deleteHandler(), request(recipient, agentParams(s)))

      expect(out.error?.statusCode).to.equal(404)
      expect(s.store.session(s.agentChatId)?.isDeleted).to.equal(false)
      expect(s.store.writes).to.deep.equal([])
      expect((conversationArtifacts.deleteConversationArtifacts as sinon.SinonStub).called).to.equal(false)
    })

    it('regenerating is refused for a member the chat is shared with, even at write level', async () => {
      const s = setup()
      s.store.session(s.agentChatId)?.set({
        isShared: true,
        sharedWith: [{ userId: RECIPIENT, accessLevel: 'write' }],
      })
      s.store.writes.length = 0

      const res = await callStream(
        agentTurnRoute('regenerate', controller.regenerateAgentAnswers(appConfig, turnDeps()) as StreamHandler),
        request(recipient, agentParams(s, { messageId: s.agentBotMessageId }), {}),
      )

      expect(notFoundMessage(res)).to.not.equal(undefined)
      expect(s.ai.streamCalls).to.deep.equal([])
    })

    it('regenerating looks up the granted chat only, never one that merely looks shared', async () => {
      const s = setup()
      s.store.session(s.agentChatId)?.set({
        isShared: true,
        sharedWith: [{ userId: RECIPIENT, accessLevel: 'write' }],
      })
      s.store.writes.length = 0

      await callStream(
        agentTurnRoute('regenerate', controller.regenerateAgentAnswers(appConfig, turnDeps()) as StreamHandler),
        request(owner, agentParams(s, { messageId: s.agentBotMessageId }), {}),
      )

      const filters = (ChatSession.findOne as unknown as sinon.SinonStub).getCalls().map((call) => call.args[0] as Record<string, any>)
      const lookups = filters.filter((f) => f.agentKey === AGENT_KEY)
      expect(lookups, 'the lookups of the chat to regenerate').to.not.have.length(0)
      for (const lookup of lookups) {
        expect(String(lookup._id)).to.equal(s.agentChatId)
        expect(lookup).to.not.have.property('$or')
      }
    })

    it('regenerating is refused when the caller owns the row but did not initiate the chat, even if it is shared', async () => {
      const s = setup()
      // isShared is what the old filter let through; only the initiator may regenerate.
      s.store.session(s.agentChatId)?.set({ initiator: STRANGER, isShared: true })
      s.store.writes.length = 0

      const res = await callStream(
        agentTurnRoute('regenerate', controller.regenerateAgentAnswers(appConfig, turnDeps()) as StreamHandler),
        request(owner, agentParams(s, { messageId: s.agentBotMessageId }), {}),
      )

      expect(notFoundMessage(res)).to.not.equal(undefined)
      expect(s.ai.streamCalls).to.deep.equal([])
    })

    const streamCases: Array<{ name: string; op: 'send' | 'regenerate'; handler: () => StreamHandler; body: Record<string, unknown> }> = [
      {
        name: 'addMessageStreamToAgentConversation',
        op: 'send',
        handler: () => controller.addMessageStreamToAgentConversation(appConfig, turnDeps()) as StreamHandler,
        body: { query: 'More detail' },
      },
      { name: 'regenerateAgentAnswers', op: 'regenerate', handler: () => controller.regenerateAgentAnswers(appConfig, turnDeps()) as StreamHandler, body: {} },
    ]
    for (const c of streamCases) {
      it(`${c.name}: the recipient is told the conversation was not found; nothing is generated or saved`, async () => {
        const s = setup()
        shareWith(s, RECIPIENT)

        const res = await callStream(agentTurnRoute(c.op, c.handler()), request(recipient, agentParams(s, { messageId: s.agentBotMessageId }), c.body))

        expect(notFoundMessage(res)).to.match(/not found/i)
        expect(s.ai.streamCalls).to.deep.equal([])
        expect(s.store.writes.filter((w) => w.startsWith('message.'))).to.deep.equal([])
        expect(s.store.messagesOf(s.agentChatId)).to.have.length(2)
      })
    }

    it('the owner can still continue the conversation after sharing it', async () => {
      const s = setup()
      shareWith(s, RECIPIENT)

      const res = await callStream(
        agentTurnRoute('send', controller.addMessageStreamToAgentConversation(appConfig, turnDeps()) as StreamHandler),
        request(owner, agentParams(s), { query: 'More detail' }),
      )

      expect(res.eventsOf('RUN_ERROR')).to.have.length(0)
      expect(s.ai.streamCalls).to.have.length(1)
    })
  })
})
