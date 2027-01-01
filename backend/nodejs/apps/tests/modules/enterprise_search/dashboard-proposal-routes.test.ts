/**
 * A dashboard suggested in a shared chat, asked for by the conversation routes as the real routers serve them: the person
 * who asked has it back after a reload, whoever's chat it is, and nobody else is given a word of it, in the answer, a new
 * row, a new chat, a notice, a change row or a log line. Everybody may open every source, which is the case that hides least.
 * What a turn, a copy or a search needs of a real store is asked of one in dashboard-proposal.mongo.itest.ts.
 */
import 'reflect-metadata'
import { inspect } from 'node:util'
import { expect } from 'chai'
import sinon from 'sinon'
import { registerUpstreams } from '../../../src/libs/http/upstream-call'
import { labelContentHash } from '../../../src/modules/enterprise_search/services/conversation/privacy/label'
import { configureVisibility, resetVisibility } from '../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { registerAppUpstreams } from '../../../src/modules/tokens_manager/config/config'
import { captureLogRecords, inRequestContext, type LogRecord, newRequestId, recordsOf } from '../../helpers/log-capture'
import { oid, settle } from './controller/chat-test-harness'
import { AGENT_KEY, CONVERSATION_ROUTES, urlOf } from './helpers/conversation-routes'
import { ACTORS, type ActorName, buildRouters, seed, type Seed } from './helpers/conversation-world'
import { invokeRoute } from './helpers/route-invoker'

/** Words that stand in the suggestion, in the calls that made it, in the answer's text and in what it was made from. */
const WORDS = [
  'Quokkatitle', 'Quokkafilter', 'Quokkaperson', '73219', 'Quokkareason', 'Quokkanarration', 'dpr_quokka', 'u-quokka-9',
  'dashboards__', 'dashboard_proposal', 'Quokkafollow', 'Quokkaold',
]
const DEFINITION = {
  schemaVersion: 1, title: 'Quokkatitle', timezone: 'viewer',
  queries: { audience: { where: [{ field: 'labels', in: ['Quokkafilter'] }, { person: { role: 'assignee', ids: ['u-quokka-9'] } }] } },
  tiles: [{ type: 'number', title: 'Quokkatitle', width: 'third', query: 'audience' }],
}
const SAID = 'I suggested Quokkatitle: 73219 with Quokkafilter for Quokkaperson.'

interface Kind {
  archived: boolean
  labels: boolean
  /** The lists of what it read as this build writes them, or lists that say they name everything. */
  lists: 'as built' | 'open'
  failed: boolean
}
/** The rows of which most would show; `as built` hides more in every one of them. */
const KINDS: Kind[] = [
  { archived: false, labels: false, lists: 'open', failed: false },
  { archived: false, labels: true, lists: 'open', failed: true },
  { archived: true, labels: true, lists: 'open', failed: false },
]

const call = (toolName: string) => ({
  type: 'tool_call', toolCallId: `c-${toolName}`, toolName, displayName: 'Suggested a dashboard', status: 'completed',
  args: JSON.stringify({ definition: DEFINITION }), argsSummary: 'Quokkanarration', resultPreview: '{"counts":"Quokkaperson"}', resultSummary: 'Quokkaperson 73219',
})

/** The answer `asker` was given. Without `suggested`, an ordinary one that holds the same words. */
const rowOf = (asker: ActorName, suggested: boolean, { lists, failed }: Kind): Record<string, unknown> => {
  const tools = suggested ? ['dashboards__preview', 'dashboards__propose'] : ['knowledgegraph__search']
  const parts = [
    { type: 'reasoning', content: 'Quokkareason' }, { type: 'text', content: 'Quokkanarration' }, ...tools.map(call),
    { type: 'text', content: SAID, isFinal: true },
    ...(suggested ? [{ type: 'dashboard_proposal', proposalId: 'dpr_quokka', definition: DEFINITION }] : []),
  ]
  const ver = String(oid())
  const direct = { records: ['rec-1'], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] }
  return {
    messageType: failed ? 'error' : 'bot_response', requestedBy: ACTORS[asker].userId, content: SAID, parts, runId: 'run-quokka',
    reasoning: [{ content: 'Quokkareason' }], tools: [{ toolName: tools[0], args: { definition: DEFINITION }, result: 'Quokkaperson' }],
    followUpQuestions: [{ question: 'Quokkafollow', confidence: 'High', reasoning: 'Quokkareason' }],
    sourcesRead: lists === 'open'
      ? { recordIds: ['rec-1'], complete: true, callsCounted: true, memories: false, allNamed: true }
      : { recordIds: [], complete: false },
    sourcesGiven: { recordIds: [], complete: true }, labelVer: ver,
    provenance: { v: 5, ver, contentHash: labelContentHash(SAID, parts), direct, parents: [], complete: lists === 'open', tagset: 2, pub: false },
    labelHistory: [{ ver: String(oid()), steps: [{ type: 'tool_call', toolName: 'dashboards__propose', args: 'Quokkaold' }], provenance: { v: 5, direct, parents: [], complete: true, tagset: 2, pub: false } }],
  }
}

interface Ask { id: string; kind: 'chat' | 'agent'; method: string; path: string; body?: Record<string, unknown>; internal: boolean }
const agent = '/:agentKey/conversations'
/** Those that begin a turn, which reads a store this one is not. */
const TURNS = new Set(['C1', 'C2', 'C3', 'C4', 'A1', 'A2', 'A3'])
/** The routes the access table leaves out, but for a search and the archive's own. */
const OTHERS: Array<[Ask['kind'], string, string]> = [
  ['chat', 'get', '/'],
  ['chat', 'post', '/:conversationId/fork'], ['chat', 'post', '/:conversationId/message/:messageId/fork'],
  ['chat', 'post', '/:conversationId/compare/branch'], ['chat', 'get', '/:conversationId/compare'], ['chat', 'post', '/:conversationId/compare/choose'],
  ['agent', 'get', agent],
  ['agent', 'post', `${agent}/:conversationId/message/:messageId/fork`], ['agent', 'post', `${agent}/:conversationId/fork`],
]
const ROUTES: Ask[] = [
  ...CONVERSATION_ROUTES.filter((r) => !TURNS.has(r.id)).map((r) => ({ id: r.id, kind: r.kind, method: r.method, path: r.path, body: r.body, internal: r.internal === true })),
  ...OTHERS.map(([kind, method, path], n) => ({ id: `other ${n}`, kind, method, path, internal: false })),
]

const inside = (value: unknown): string[] => {
  const text = JSON.stringify(value ?? null)
  return WORDS.filter((word) => text.includes(word))
}

describe('a dashboard suggested in a shared chat, by every conversation route', function () {
  this.timeout(120_000)
  /** Every line written since the world of a request was made, the error middleware's and those of work it left running. */
  let logged: LogRecord[] = []

  beforeEach(() => registerAppUpstreams({ aiBackend: 'http://ai.test', jwtSecret: 'j', scopedJwtSecret: 's', iamBackend: 'http://iam.test' } as never))
  afterEach(() => {
    registerUpstreams({})
    resetVisibility()
    sinon.restore()
  })

  const world = (asker: ActorName, suggested: boolean, kind: Kind): Seed => {
    const made = seed()
    for (const at of ['chat', 'agent'] as const) {
      const session = made.store.session(made.ids[at])!
      const who = ACTORS[asker].userId
      made.store.addMessage(session, { messageType: 'user_query', content: 'Make me one', authorUserId: who, requestedBy: who })
      made.messageIds[at] = String(made.store.addMessage(session, rowOf(asker, suggested, kind) as never)._id)
      if (kind.archived)
        session.set({ isArchived: true, archivedBy: ACTORS.A.userId, archives: Object.values(ACTORS).map(({ userId }) => ({ userId, archivedAt: new Date() })) } as never)
    }
    made.store.stubNotifications()
    made.store.writes.length = 0
    made.ai.replyWith(/records\/access/, (request) => {
      const ids = Object.values(request.body).flat().filter((id) => typeof id === 'string')
      return { status: 200, body: { accessible: ids, accessibleUrls: ids, unmatchedUrls: [], deleted: [] } }
    })
    configureVisibility({
      labelRule: async () => kind.labels,
      readable: async (_who: never, ids: Iterable<string>) => ({ readable: new Set(ids), asked: new Set(ids), deleted: new Set<string>(), failed: false, validUntil: Date.now() + 30_000 }),
    } as never)
    // Anew in each world: making one takes every stub away.
    logged = captureLogRecords()
    return made
  }

  /** Everything `who` and the services behind the route are handed. */
  const ask = async (made: Seed, route: Ask, who: ActorName) => {
    const { store, ai } = made
    const { userId, orgId } = ACTORS[who]
    const user = { userId, orgId, email: `${who}@example.com` }
    const [chats, rows] = [new Set(store.sessions), new Set(store.messages)]
    const question = store.messagesOf(made.ids[route.kind]).find((m) => m.messageType === 'user_query')
    const body = route.path.endsWith('/branch') ? { userMessageId: String(question!._id) } : route.path.endsWith('/choose') ? { choice: 'primary' } : route.body
    const url = urlOf({ path: route.path } as never, { conversationId: made.ids[route.kind], messageId: made.messageIds[route.kind], agentKey: AGENT_KEY })
    const requestId = newRequestId('quokka-route')
    const pending = inRequestContext(requestId, () => invokeRoute(buildRouters({ stop: false })[route.kind], {
      method: route.method, url, body, user, keepErrorLines: true,
      request: { params: {}, ...(route.internal && { tokenPayload: { userId: String(userId), orgId: String(orgId), email: user.email } }) },
    }))
    const out = await Promise.race([pending, new Promise<undefined>((ok) => { setTimeout(() => ok(undefined), 5000) })])
    await settle(20)
    return {
      answered: out !== undefined && (out.status ?? 200) < 400, open: out === undefined,
      status: out?.status, refused: out?.error?.message, body: out?.body, frames: out?.res.events?.() ?? [],
      model: ai.calls.filter(({ url: asked }) => !/records\/access/.test(asked)).map((c) => c.body),
      rows: store.messages.filter((m) => !rows.has(m)).map((m) => m.toObject()),
      chats: store.sessions.filter((s) => !chats.has(s)).map((s) => s.toObject()),
      notices: store.notifications, changes: store.changeRows,
      // Rendered whole: JSON leaves out what an error says.
      log: recordsOf(logged, requestId).map((line) => inspect(line, { depth: null, maxArrayLength: null, maxStringLength: null })),
      errorLines: recordsOf(logged, requestId).filter(({ message }) => message === 'http.request.error').length,
    }
  }

  for (const asker of ['A', 'B'] as const) {
    for (const id of ['C5', 'A7']) {
      it(`${asker === 'A' ? 'the owner of the chat' : 'a member who asked in it'} has their own back after a reload (${id === 'C5' ? 'chat' : 'agent chat'})`, async () => {
        const got = await ask(world(asker, true, { archived: false, labels: true, lists: 'as built', failed: false }), ROUTES.find((r) => r.id === id)!, asker)
        const messages = (got.body as { conversation?: { messages?: Array<{ parts?: Array<Record<string, unknown>> }> } })?.conversation?.messages ?? []
        const suggested = messages.flatMap(({ parts }) => parts ?? []).filter(({ type }) => type === 'dashboard_proposal')
        expect(suggested).to.deep.equal([{ type: 'dashboard_proposal', proposalId: 'dpr_quokka', definition: DEFINITION }])
      })
    }
  }

  for (const kind of KINDS) {
    it(`nobody else is given a word of it: ${JSON.stringify(kind)}`, async () => {
      const told: string[] = []
      const open: string[] = []
      const unsaid: string[] = []
      let answered = 0
      let failed = 0
      for (const asker of ['A', 'B'] as const) {
        for (const route of ROUTES) {
          for (const who of Object.keys(ACTORS) as ActorName[]) {
            if (who === asker) continue
            const got = await ask(world(asker, true, kind), route, who)
            answered += Number(got.answered)
            if (got.open) open.push(`${route.id} as ${who}`)
            failed += Number(got.refused !== undefined)
            if (got.errorLines !== Number(got.refused !== undefined)) unsaid.push(`${route.id} as ${who}: ${got.errorLines} lines, ${got.refused}`)
            for (const [where, what] of Object.entries(got)) {
              const words = inside(what)
              if (words.length > 0) told.push(`${route.id} ${route.method} ${route.path}: ${who} is told what ${asker} was, in ${where}: ${words.join(', ')}`)
            }
          }
        }
      }
      expect(told).to.deep.equal([])
      expect(open, 'requests that were never answered').to.deep.equal([])
      expect(answered, 'requests that were answered').to.be.greaterThan(40)
      // So the lines of a failure are among those that were read.
      expect(unsaid, 'failures without their one line').to.deep.equal([])
      expect(failed, 'requests that failed').to.be.greaterThan(20)
    })
  }

  it('an ordinary answer of the same words is seen by these means', async () => {
    const kind: Kind = { archived: false, labels: true, lists: 'open', failed: false }
    const seen = async (id: string) => {
      const route = ROUTES.find((r) => r.id === id || r.path === id)!
      return Object.entries(await ask(world('A', false, kind), route, 'B')).filter(([, what]) => inside(what).includes('Quokkatitle')).map(([where]) => where)
    }
    expect(await seen('C5')).to.include('body')
    expect(await seen('A7')).to.include('body')
  })
})
