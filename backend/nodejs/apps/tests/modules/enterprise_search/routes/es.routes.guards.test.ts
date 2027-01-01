import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Container } from 'inversify'
import { RequestHandler, Router } from 'express'
import {
  createAgentConversationalRouter,
  createConversationalRouter,
} from '../../../../src/modules/enterprise_search/routes/es.routes'
import { createProjectsRouter } from '../../../../src/modules/projects/routes/project.routes'
import { createArtifactsRouter } from '../../../../src/modules/artifacts/routes/artifacts.routes'
import { CONVERSATION_TYPES } from '../../../../src/modules/enterprise_search/services/conversation/conversation.types'
import { guardMarkOf } from '../../../../src/modules/enterprise_search/services/conversation/http/conversation-guards'
import * as hydrate from '../../../../src/modules/enterprise_search/services/conversation/http/hydrate-scoped-user.middleware'
import { ConversationOperation } from '../../../../src/modules/enterprise_search/services/conversation/domain/types'
import {
  conversationExtensions,
  useConversationExtensions,
} from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { markingGuards } from '../helpers/guarded-chat'
import { turnDeps } from '../helpers/turn-deps'
import { CONVERSATION_ROUTES, routeKey } from '../helpers/conversation-routes'

type Kind = 'chat' | 'agent'
type Mark = Record<string, unknown>
type Layer = { route?: { path: string; methods: Record<string, boolean>; stack: Array<{ handle: RequestHandler }> } }

const HYDRATE = Symbol('hydrateScopedUser')

const passthrough = () => sinon.stub().callsFake((_req, _res, next) => next())

function container(withGuards = true): Container {
  const c = new Container()
  c.bind('AuthMiddleware').toConstantValue({ authenticate: passthrough(), scopedTokenValidator: () => passthrough() })
  c.bind('AppConfig').toConstantValue({ aiBackend: 'http://ai', jwtSecret: 'j', scopedJwtSecret: 's' })
  if (withGuards) c.bind(CONVERSATION_TYPES.ConversationGuards).toConstantValue(markingGuards())
  c.bind(CONVERSATION_TYPES.ConversationTurnDeps).toConstantValue(turnDeps())
  return c
}

interface RouteRow {
  key: string
  path: string
  /** Mark of each handler in mount order; `undefined` for plain middleware. */
  marks: Array<Mark | undefined>
  hydrateAt: number
  length: number
}

function rowsOf(router: Router): RouteRow[] {
  return (router.stack as Layer[])
    .filter((l) => l.route)
    .map((l) => {
      const route = l.route!
      const handlers = route.stack.map((s) => s.handle)
      return {
        key: `${Object.keys(route.methods)[0]!.toUpperCase()} ${route.path}`,
        path: route.path,
        marks: handlers.map((h) => guardMarkOf(h) as Mark | undefined),
        hydrateAt: handlers.findIndex((h) => (h as unknown as Record<symbol, boolean>)[HYDRATE] === true),
        length: handlers.length,
      }
    })
}

const authorize = (op: ConversationOperation, kind: Kind): Mark => ({ op, kind })
const lease = (kind: Kind): Mark => ({ lease: true, kind })

/** Ops whose route also runs `runLease()`: sends and regenerate (5e). Resume rides on the send routes. */
const LEASED_OPS = new Set<ConversationOperation>(['send', 'regenerate'])

/** The guards a conversation route carries, in mount order. */
const expectedGuards = (op: ConversationOperation, kind: Kind): Mark[] => [authorize(op, kind), ...(LEASED_OPS.has(op) ? [lease(kind)] : [])]
const CALLER: Mark = { caller: true }
const list = (kind: Kind | 'any'): Mark => ({ list: true, kind })

const guardsForRoute = (r: (typeof CONVERSATION_ROUTES)[number]): Mark[] => expectedGuards(r.op, r.kind)

/**
 * Conversation routes the access suites do not drive: pin is checked against the owner in its handler
 * after a read guard, and fork and agent sharing have suites of their own.
 */
const GUARDED_ELSEWHERE: Array<{ kind: Kind; key: string; op: ConversationOperation }> = [
  { kind: 'chat', key: 'POST /:conversationId/message/:messageId/fork', op: 'fork' },
  { kind: 'chat', key: 'PATCH /:conversationId/pin', op: 'read' },
  { kind: 'chat', key: 'PATCH /:conversationId/unpin', op: 'read' },
  { kind: 'chat', key: 'DELETE /:conversationId/temporary', op: 'read' },
  // Compare models: the handlers act only on the caller's own chat and branches.
  { kind: 'chat', key: 'POST /:conversationId/compare/branch', op: 'read' },
  { kind: 'chat', key: 'GET /:conversationId/compare', op: 'read' },
  { kind: 'chat', key: 'POST /:conversationId/compare/choose', op: 'read' },
  { kind: 'agent', key: 'POST /:agentKey/conversations/:conversationId/message/:messageId/fork', op: 'fork' },
  { kind: 'agent', key: 'POST /:agentKey/conversations/:conversationId/share', op: 'manageSharing' },
  { kind: 'agent', key: 'POST /:agentKey/conversations/:conversationId/unshare', op: 'manageSharing' },
]

const tableFor = (kind: Kind): Record<string, Mark[]> => ({
  ...Object.fromEntries(
    CONVERSATION_ROUTES.filter((r) => r.kind === kind).map((r) => [routeKey(r), guardsForRoute(r)]),
  ),
  ...Object.fromEntries(
    GUARDED_ELSEWHERE.filter((r) => r.kind === kind).map((r) => [r.key, expectedGuards(r.op, r.kind)]),
  ),
})
const CHAT_ROUTES = tableFor('chat')
const AGENT_ROUTES = tableFor('agent')
const AGENT = '/:agentKey/conversations'

/** Routes without `:conversationId` that carry a caller or list guard; anything else must have no mark at all. */
const CHAT_OTHER: Record<string, Mark | null> = {
  'POST /create': CALLER,
  'POST /internal/create': CALLER,
  'POST /stream': CALLER,
  'POST /internal/stream': CALLER,
  // The shared list includes agent chats; the owned list narrows itself to plain chats.
  'GET /': list('any'),
  'GET /show/archives': list('chat'),
  'GET /show/archives/search': list('chat'),
  // Attachments: the Python service checks the owner (allowlisted).
  'POST /attachments/upload': null,
  'POST /internal/attachments/upload': null,
  'DELETE /attachments/:recordId': null,
  // Service-to-service purge calls: a CONVERSATION_PURGE scoped token, no user to authorize.
  'POST /internal/exists': null,
  'POST /internal/records/redact': null,
  'POST /internal/records/cited': null,
  'POST /internal/records/read': null,
  'POST /internal/records/redacted': null,
  'POST /internal/records/unfinished': null,
  'POST /internal/records/finish': null,
  'POST /internal/records/withdraw': null,
  // Service-to-service: a CONVERSATION_ATTACHMENT_REFS scoped token, no user to authorize.
  'POST /internal/attachments/carried': null,
  // Service-to-service: a CONVERSATION_FILE_READERS scoped token; the handler asks the guards about the named reader.
  'POST /internal/files/readable': null,
}

const AGENT_OTHER: Record<string, Mark | null> = {
  'GET /conversations/show/archives': CALLER, // grouped archive list is owner-only inside the handler
  [`POST ${AGENT}`]: CALLER,
  [`POST ${AGENT}/stream`]: CALLER,
  [`POST ${AGENT}/internal/stream`]: CALLER,
  [`GET ${AGENT}`]: list('agent'),
  [`GET ${AGENT}/show/archives`]: list('agent'),
  [`POST ${AGENT}/attachments/upload`]: null,
  [`POST ${AGENT}/internal/attachments/upload`]: null,
  [`DELETE ${AGENT}/attachments/:recordId`]: null,
  [`POST ${AGENT}/internal/soft-delete`]: null, // service-to-service purge call (CONVERSATION_PURGE scoped token)
  // Agent definition CRUD and usage: no conversation involved.
  'POST /create': null,
  'GET /:agentKey': null,
  'PUT /:agentKey': null,
  'DELETE /:agentKey': null,
  'GET /': null,
  'GET /web-search-usage/:provider': null,
  'GET /model-usage/:model_key': null,
  // An agent's published versions (the agent itself is the draft): no conversation involved.
  'GET /:agentKey/versions': null,
  'GET /:agentKey/versions/:version': null,
  'POST /:agentKey/versions': null,
  'POST /:agentKey/versions/:version/rollback': null,
}

const guardsOf = (row: RouteRow): Mark[] => row.marks.filter((m): m is Mark => m !== undefined)

/**
 * Middleware a route runs between its guards and the handler: delete and archive clear the chat's Compare branches
 * first; a conversation's read adds the harness's active run, and a list its run states; a new conversation's stream
 * (the Slack bot's included) runs the harness's turn admission and its legacy-turn metrics after the caller guard, so
 * a turn the harness takes never reaches the handler.
 */
const AFTER_GUARDS: Record<string, number> = {
  'DELETE /:conversationId': 1,
  'PATCH /:conversationId/archive': 1,
  'GET /:conversationId': 1,
  [`GET ${AGENT}/:conversationId`]: 1,
  'GET /': 1,
  [`GET ${AGENT}`]: 1,
  'POST /stream': 2,
  'POST /internal/stream': 2,
  [`POST ${AGENT}/stream`]: 2,
  [`POST ${AGENT}/internal/stream`]: 2,
}

/**
 * The harness's own conversation routes, which carry no conversation guard: its service decides who may use them (the
 * session's participants), and they answer 503 where the harness is off. Continuing a conversation privately (SS3).
 */
const HARNESS_RULED: ReadonlySet<string> = new Set(['POST /:conversationId/fork', `POST ${AGENT}/:conversationId/fork`])

function assertConversationRoute(row: RouteRow, expected: Mark[]): void {
  expect(guardsOf(row), `${row.key}: its guards, authorize first`).to.deep.equal(expected)
  const at = row.marks.findIndex((m) => m !== undefined)
  expect(at, `${row.key}: after auth, scopes and validation`).to.be.greaterThan(1)
  expect(at + expected.length + (AFTER_GUARDS[row.key] ?? 0), `${row.key}: the guards sit just before the handler`).to.equal(row.length - 1)
  if (row.path.includes('/internal/')) {
    expect(row.hydrateAt, `${row.key}: scoped caller is hydrated first`).to.be.greaterThan(-1)
    expect(row.hydrateAt, `${row.key}: hydrateScopedUser runs before the guard`).to.be.lessThan(at)
  }
}

function assertRouter(rows: RouteRow[], conversationRoutes: Record<string, Mark[]>, others: Record<string, Mark | null>): void {
  const seen = new Set<string>()
  for (const row of rows) {
    seen.add(row.key)
    if (HARNESS_RULED.has(row.key)) {
      expect(guardsOf(row), `${row.key}: the harness decides, with no conversation guard`).to.deep.equal([])
      continue
    }
    if (row.path.includes(':conversationId')) {
      expect(conversationRoutes, `${row.key} is in the conversation route table`).to.have.property(row.key)
      assertConversationRoute(row, conversationRoutes[row.key]!)
      continue
    }
    expect(others, `${row.key} must be either guarded or on the explicit allowlist`).to.have.property(row.key)
    const expected = others[row.key]
    expect(guardsOf(row), row.key).to.deep.equal(expected === null ? [] : [expected])
    if (expected !== null) {
      const after = AFTER_GUARDS[row.key] ?? 0
      expect(row.marks[row.length - 2 - after], `${row.key}: guard directly before the handler`).to.deep.equal(expected)
      expect(row.marks.slice(row.length - 1 - after, -1), `${row.key}: no guard after it`).to.deep.equal(Array(after).fill(undefined))
    }
  }
  for (const key of [...Object.keys(conversationRoutes), ...Object.keys(others)]) {
    expect(seen.has(key), `${key} is registered`).to.equal(true)
  }
}

describe('conversation routers: guard mounting', () => {
  beforeEach(() => {
    sinon.stub(hydrate, 'hydrateScopedUser').callsFake(() =>
      Object.assign(((_req, _res, next) => next()) as RequestHandler, { [HYDRATE]: true }),
    )
  })
  afterEach(() => sinon.restore())

  it('chat router: every chat route carries their authorize guard (and runLease on sends), the rest are caller/list or allowlisted', () => {
    const rows = rowsOf(createConversationalRouter(container()))
    expect(rows.filter((r) => r.path.includes(':conversationId'))).to.have.length(24)
    assertRouter(rows, CHAT_ROUTES, CHAT_OTHER)
  })

  it('agent router: every agent route carries their authorize guard (and runLease on sends), the rest are caller/list or allowlisted', () => {
    const rows = rowsOf(createAgentConversationalRouter(container()))
    expect(rows.filter((r) => r.path.includes(':conversationId'))).to.have.length(17)
    assertRouter(rows, AGENT_ROUTES, AGENT_OTHER)
  })

  it('runLease follows authorize on exactly the send and regenerate routes', () => {
    const leased = (router: Router) =>
      rowsOf(router)
        .filter((r) => r.marks.some((m) => m?.lease === true))
        .map((r) => r.key)
        .sort()
    expect(leased(createConversationalRouter(container()))).to.deep.equal(
      [
        'POST /:conversationId/messages',
        'POST /:conversationId/messages/stream',
        'POST /internal/:conversationId/messages',
        'POST /internal/:conversationId/messages/stream',
        'POST /:conversationId/message/:messageId/regenerate',
      ].sort(),
    )
    expect(leased(createAgentConversationalRouter(container()))).to.deep.equal(
      [
        `POST ${AGENT}/:conversationId/messages`,
        `POST ${AGENT}/:conversationId/messages/stream`,
        `POST ${AGENT}/internal/:conversationId/messages/stream`,
        `POST ${AGENT}/:conversationId/message/:messageId/regenerate`,
      ].sort(),
    )
  })

  it('projects router: the project list (for its chat counts) and the conversation list are the only guarded routes and list plain chats only', () => {
    const rows = rowsOf(createProjectsRouter(container()))
    const guarded = rows.filter((r) => guardsOf(r).length > 0)
    expect(guarded.map((r) => [r.key, guardsOf(r)])).to.deep.equal([
      ['GET /', [list('chat')]],
      ['GET /:projectId/conversations', [list('chat')]],
    ])
    for (const r of guarded) expect(r.marks[r.length - 2]).to.deep.equal(list('chat'))
    expect(rows.some((r) => r.path.includes(':conversationId'))).to.equal(false)
  })

  it('the artifacts gallery joins conversation titles only behind the list guard, right before the handler', () => {
    const rows = rowsOf(createArtifactsRouter(container()))
    expect(rows.map((r) => [r.key, guardsOf(r)])).to.deep.equal([
      ['GET /', [list('any')]],
      ['GET /:artifactId/versions', []],
      ['GET /:artifactId/permissions', []],
      ['POST /:artifactId/share', []],
      ['POST /:artifactId/unshare', []],
      ['GET /:artifactId/report', []],
      ['GET /:artifactId', [list('any')]],
      ['DELETE /:artifactId', []],
    ])
    for (const r of rows.filter((row) => guardsOf(row).length > 0)) {
      expect(r.marks[r.length - 2]).to.deep.equal(list('any'))
    }
  })

  it('the three internal routes validate the scoped token and hydrate the user, then the guard', () => {
    const internal = [
      ...rowsOf(createConversationalRouter(container())),
      ...rowsOf(createAgentConversationalRouter(container())),
    ].filter((r) => r.path.includes('/internal/') && r.path.includes(':conversationId'))
    expect(internal.map((r) => r.key)).to.have.length(3)
    for (const r of internal) expect(r.hydrateAt, r.key).to.be.greaterThan(-1)
  })

  describe('route extension middleware', () => {
    const SHARE_EXT = (_req: unknown, _res: unknown, next: () => void) => next()
    const FIRST_SEND_EXT = (_req: unknown, _res: unknown, next: () => void) => next()
    const handlersOf = (router: Router, key: string): RequestHandler[] => {
      const layer = (router.stack as Layer[]).find(
        (l) => l.route && `${Object.keys(l.route.methods)[0]!.toUpperCase()} ${l.route.path}` === key,
      )
      return layer!.route!.stack.map((s) => s.handle)
    }

    beforeEach(() => {
      const defaults = conversationExtensions()
      useConversationExtensions({
        routes: { ...defaults.routes, share: () => [SHARE_EXT], firstSend: () => [FIRST_SEND_EXT] },
      })
    })
    afterEach(() => useConversationExtensions(undefined))

    it('runs the share middleware only after validation and the manageSharing guard', () => {
      const router = createConversationalRouter(container())
      for (const key of ['POST /:conversationId/share', 'POST /:conversationId/unshare']) {
        const handlers = handlersOf(router, key)
        const guardAt = handlers.findIndex((h) => (guardMarkOf(h) as Mark | undefined)?.op === 'manageSharing')
        expect(guardAt, key).to.be.greaterThan(-1)
        expect(handlers.indexOf(SHARE_EXT as RequestHandler), key).to.equal(guardAt + 1)
      }
    })

    it('does not run the first-send middleware on the read-only grouped archive list', () => {
      const router = createAgentConversationalRouter(container())
      expect(handlersOf(router, 'GET /conversations/show/archives')).to.not.include(FIRST_SEND_EXT)
      expect(handlersOf(router, `POST ${AGENT}/stream`)).to.include(FIRST_SEND_EXT)
    })
  })

  it('a container without the guards binding fails at boot, for every router', () => {
    for (const build of [createConversationalRouter, createAgentConversationalRouter, createProjectsRouter]) {
      expect(() => build(container(false)), build.name).to.throw()
    }
  })
})
