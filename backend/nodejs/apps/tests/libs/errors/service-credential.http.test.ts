/**
 * Another PipesHub service refusing a credential Node minted is our failure, answered 502 in our words: never
 * relayed as the browser's own 401 (its session) or 403 (its rights).
 *
 * Real routers, controllers, `executeConnectorCommand` / `upstreamFetch` and `ErrorMiddleware`. Behind Node, real HTTP
 * servers on 127.0.0.1: a storage app with the real `scopedTokenValidator(STORAGE_TOKEN)` holding a rotated scoped
 * secret (so its 401 is genuine), or refusing after the check (403); and a connectors fake answering as Python's
 * `require_service_token` does. A refusal of the browser's own bearer must still be relayed.
 */
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import express, { NextFunction, Request, Response } from 'express'
import http, { IncomingMessage, Server, ServerResponse } from 'http'
import { AddressInfo } from 'net'
import jwt from 'jsonwebtoken'
import { Container } from 'inversify'
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware'
import { AuthMiddleware } from '../../../src/libs/middlewares/auth.middleware'
import { requestContextMiddleware } from '../../../src/libs/middlewares/request.context'
import { AuthTokenService } from '../../../src/libs/services/authtoken.service'
import { Logger } from '../../../src/libs/services/logger.service'
import { ForbiddenError } from '../../../src/libs/errors/http.errors'
import { TokenScopes } from '../../../src/libs/enums/token-scopes.enum'
import { deriveUserActionSecret } from '../../../src/libs/utils/jwtKeys'
import { addUpstreams } from '../../../src/libs/http/upstream-call'
import { serverFailureMessage } from '../../../src/libs/errors/reader-friendly'
import { makeOrgContext, runWithOrgContext } from '../../../src/libs/context/orgContext'
import { createConversationalRouter } from '../../../src/modules/enterprise_search/routes/es.routes'
import { CONVERSATION_TYPES } from '../../../src/modules/enterprise_search/services/conversation/conversation.types'
import { realGuards } from '../../modules/enterprise_search/helpers/guarded-chat'
import { turnDeps } from '../../modules/enterprise_search/helpers/turn-deps'
import { InMemoryChatStore } from '../../modules/enterprise_search/controller/chat-test-harness'
import { createUserAccountRouter } from '../../../src/modules/auth/routes/userAccount.routes'
import { UserAccountController } from '../../../src/modules/auth/controller/userAccount.controller'
import { setUserRepository } from '../../../src/libs/repositories/user'
import { setActivityRepository } from '../../../src/libs/repositories/activity'

const JWT_SECRET = 'test-jwt-secret-0123456789abcdef0123'
const SCOPED_SECRET = 'test-scoped-secret-0123456789abcdef'
// The storage service's copy of the scoped secret after a rotation Node has not picked up.
const STORAGE_SCOPED_SECRET = 'test-rotated-scoped-secret-9876543210'
const ORG = '65a000000000000000000001'
const USER = '65a0000000000000000000aa'
const CONVERSATION = '65a0000000000000000000cc'
const USER_BEARER = 'Bearer the-browsers-own-session-token'
const LEVELS = ['error', 'warn', 'info'] as const

interface Seen { method: string; path: string; authorization: string | undefined }
interface Answer { status: number; body: any; wwwAuthenticate: string | null }

const listen = async (server: Server): Promise<string> => {
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
  return `http://127.0.0.1:${(server.address() as AddressInfo).port}`
}
// Wrapped because `no-misused-promises` reads an Express app as returning a promise.
const serve = (app: express.Express): Server =>
  http.createServer((req, res) => {
    app(req, res)
  })
const close = (server: Server | undefined): Promise<void> =>
  new Promise((resolve) => (server ? server.close(() => resolve()) : resolve()))

/** A Python service: records each call and answers what `reply` says, FastAPI style. */
function pythonService(seen: Seen[], reply: () => { status: number; body: unknown; headers?: Record<string, string> }): Server {
  return http.createServer((req: IncomingMessage, res: ServerResponse) => {
    seen.push({ method: req.method ?? '', path: req.url ?? '', authorization: req.headers.authorization })
    req.resume()
    req.on('end', () => {
      const { status, body, headers } = reply()
      res.writeHead(status, { 'content-type': 'application/json', ...headers }).end(JSON.stringify(body))
    })
  })
}

/**
 * Node's storage service: the real scoped-token check and error middleware, with its own copy of the
 * scoped secret (read per request, so a test can say whether it was rotated).
 */
function storageService(seen: Seen[], secret: () => string, refuseAfterCheck: () => boolean): Server {
  const logger = sinon.createStubInstance(Logger) as unknown as Logger
  const app = express()
  app.use((req, _res, next) => {
    seen.push({ method: req.method, path: req.url, authorization: req.headers.authorization })
    next()
  })
  app.delete(
    '/api/v1/document/internal/conversations/:conversationId/purge',
    (req: Request, res: Response, next: NextFunction) =>
      new AuthMiddleware(logger, new AuthTokenService(JWT_SECRET, secret()))
        .scopedTokenValidator(TokenScopes.STORAGE_TOKEN)(req, res, next),
    (_req: Request, res: Response, next: NextFunction) => {
      if (refuseAfterCheck()) return next(new ForbiddenError('Not allowed for this organisation'))
      res.json({ purged: 0 })
    },
  )
  app.use(ErrorMiddleware.handleError())
  return serve(app)
}

const answerOf = async (res: globalThis.Response): Promise<Answer> => ({
  status: res.status,
  body: await res.json().catch(() => undefined),
  wwwAuthenticate: res.headers.get('www-authenticate'),
})

describe('a refused credential Node minted is not the browser\'s 401/403', () => {
  let errorLines: sinon.SinonStub[]
  let connectorsSeen: Seen[]
  let storageSeen: Seen[]
  let connectorsReply: { status: number; body: unknown; headers?: Record<string, string> }
  let storageRotated: boolean
  let storageRefusesAfterCheck: boolean
  let connectors: Server | undefined
  let storage: Server | undefined
  let node: Server | undefined
  let connectorsUrl: string
  let storageUrl: string

  beforeEach(async () => {
    connectorsSeen = []
    storageSeen = []
    connectorsReply = { status: 200, body: { kept: 0 } }
    storageRotated = true
    storageRefusesAfterCheck = false
    connectors = pythonService(connectorsSeen, () => connectorsReply)
    connectorsUrl = await listen(connectors)
    // Not rotated: the storage service shares Node's secret, so only the after-check refusal can fire.
    storage = storageService(
      storageSeen,
      () => (storageRotated ? STORAGE_SCOPED_SECRET : SCOPED_SECRET),
      () => storageRefusesAfterCheck,
    )
    storageUrl = await listen(storage)
    addUpstreams({ connector: [connectorsUrl], storage: [storageUrl] })
    const middlewareLogger = (ErrorMiddleware as unknown as { logger: Logger }).logger
    errorLines = LEVELS.map((level) => sinon.stub(middlewareLogger, level))
  })

  afterEach(async () => {
    await Promise.all([close(node), close(connectors), close(storage)])
    node = undefined
    setUserRepository()
    setActivityRepository()
    sinon.restore()
  })

  /** Node's one `http.request.error` line, with its level. */
  const failureLine = (): Record<string, unknown> => {
    const lines = LEVELS.flatMap((level, i) => errorLines[i]!.getCalls().map((call) => ({ level, call })))
      // The storage fake runs in this process and writes its own line, on the purge route: leave that one out.
      .filter(({ call }) => call.args[0] === 'http.request.error' && !String(call.args[1]?.route).includes('/purge'))
    expect(lines, 'one failure line').to.have.length(1)
    return { level: lines[0]!.level, ...(lines[0]!.call.args[1] as Record<string, unknown>) }
  }

  // ── DELETE /api/v1/conversations/:conversationId (the real conversational router) ──────────────

  async function serveConversations(): Promise<string> {
    const store = new InMemoryChatStore()
    store.install()
    store.addSession({ _id: CONVERSATION, orgId: ORG, userId: USER, initiator: USER, title: 'chat' })
    const container = new Container()
    container.bind('AppConfig').toConstantValue({
      connectorBackend: connectorsUrl,
      storage: { storageType: 'local', endpoint: storageUrl },
      jwtSecret: JWT_SECRET,
      scopedJwtSecret: SCOPED_SECRET,
    })
    // The browser's session was checked and accepted; only `authenticate` is replaced.
    const auth = new AuthMiddleware(sinon.createStubInstance(Logger) as unknown as Logger, new AuthTokenService(JWT_SECRET, SCOPED_SECRET))
    auth.authenticate = (async (req: any, _res: Response, next: NextFunction) => {
      req.user = { userId: USER, orgId: ORG }
      runWithOrgContext(makeOrgContext({ orgId: ORG, userId: USER, kind: 'user', source: 'jwt' }), next)
    }) as AuthMiddleware['authenticate']
    container.bind('AuthMiddleware').toConstantValue(auth)
    container.bind(CONVERSATION_TYPES.ConversationGuards).toConstantValue(realGuards())
    container.bind(CONVERSATION_TYPES.ConversationTurnDeps).toConstantValue(turnDeps())
    const app = express()
    app.use(requestContextMiddleware)
    app.use(express.json())
    app.use('/api/v1/conversations', createConversationalRouter(container))
    app.use(ErrorMiddleware.handleError())
    node = serve(app)
    return listen(node)
  }

  const deleteConversation = async (base: string): Promise<Answer> =>
    answerOf(await fetch(`${base}/api/v1/conversations/${CONVERSATION}`, {
      method: 'DELETE',
      headers: { authorization: USER_BEARER },
      signal: AbortSignal.timeout(8000),
    }))

  it('storage refusing the storage token Node signed (401) is a 502 in our words, not the browser\'s 401', async () => {
    const answer = await deleteConversation(await serveConversations())

    // The refused credential is Node's own, not the browser's.
    expect(storageSeen).to.have.length(1)
    const minted = String(storageSeen[0]!.authorization).replace(/^Bearer /, '')
    expect(jwt.verify(minted, SCOPED_SECRET)).to.include({ orgId: ORG })
    expect((jwt.decode(minted) as { scopes: string[] }).scopes).to.deep.equal([TokenScopes.STORAGE_TOKEN])
    expect(connectorsSeen[0]!.authorization).to.equal(USER_BEARER)

    expect(answer.status, `answered ${JSON.stringify(answer.body)}`).to.equal(502)
    expect(answer.body.error.code).to.equal('HTTP_BAD_GATEWAY')
    expect(answer.body.error.message).to.equal(serverFailureMessage('delete conversation artifacts'))
  })

  it('storage refusing after its check (403) is a 502, so the browser is not told it lacks permission', async () => {
    storageRotated = false
    storageRefusesAfterCheck = true
    const answer = await deleteConversation(await serveConversations())

    expect(storageSeen).to.have.length(1)
    expect(answer.status, `answered ${JSON.stringify(answer.body)}`).to.equal(502)
    expect(answer.body.error.message).to.equal(serverFailureMessage('delete conversation artifacts'))
  })

  it('the failure line is an ERROR misconfigured (our credential), not an expired session (auth_expired)', async () => {
    await deleteConversation(await serveConversations())

    const line = failureLine()
    expect({ level: line.level, status: line.status, error_class: line.error_class }).to.deep.equal({
      level: 'error',
      status: 502,
      error_class: 'misconfigured',
    })
  })

  it('the connectors service refusing the browser\'s own bearer (401) is still relayed as 401 with its words', async () => {
    connectorsReply = { status: 401, body: { detail: 'Could not validate credentials' }, headers: { 'www-authenticate': 'Bearer' } }
    const answer = await deleteConversation(await serveConversations())

    expect(connectorsSeen[0]!.authorization).to.equal(USER_BEARER)
    expect(storageSeen).to.have.length(0)
    expect(answer.status).to.equal(401)
    expect(answer.body.error.message).to.equal('Could not validate credentials')
  })

  it('the connectors service refusing the browser\'s own bearer (403) is still relayed as 403 with its words', async () => {
    connectorsReply = { status: 403, body: { detail: 'You do not own this conversation' } }
    const answer = await deleteConversation(await serveConversations())

    expect(answer.status).to.equal(403)
    expect(answer.body.error.message).to.equal('You do not own this conversation')
  })

  it('storage accepting Node\'s token deletes the conversation', async () => {
    storageRotated = false
    const answer = await deleteConversation(await serveConversations())

    expect(storageSeen).to.have.length(1)
    expect(answer.status).to.equal(200)
    expect(answer.body).to.include({ id: CONVERSATION, status: 'deleted' })
  })

  // ── PUT /api/v1/userAccount/validateEmailChange (the real user-account router) ─────────────────

  async function serveUserAccount(): Promise<string> {
    const logger = sinon.createStubInstance(Logger) as unknown as Logger
    const tokens = new AuthTokenService(JWT_SECRET, SCOPED_SECRET)
    const controller = new UserAccountController(
      { jwtSecret: JWT_SECRET, scopedJwtSecret: SCOPED_SECRET, connectorBackend: connectorsUrl } as any,
      {} as any, {} as any, {} as any, {} as any,
      logger,
      {} as any,
      { start: sinon.stub().resolves(), publishEvent: sinon.stub().resolves(), stop: sinon.stub().resolves() } as any,
    )
    setUserRepository({
      emailTakenElsewhere: async () => false,
      changeEmail: async () => ({ _id: USER, orgId: ORG, fullName: 'Ada', email: 'new@acme.test' }),
    } as any)
    setActivityRepository({ latestPasswordChange: async () => null, record: async () => undefined } as any)
    const container = new Container()
    container.bind('Logger').toConstantValue(logger)
    container.bind('AppConfig').toConstantValue({ jwtSecret: JWT_SECRET, scopedJwtSecret: SCOPED_SECRET, maxAuthRequestsPerMinute: 1000 })
    container.bind('SessionService').toConstantValue({})
    container.bind('UserAccountController').toConstantValue(controller)
    container.bind('AuthMiddleware').toConstantValue(new AuthMiddleware(logger, tokens))
    container.bind('RedisService').toConstantValue({ increment: async () => 1, expire: async () => true, get: async () => null })
    const app = express()
    app.use(requestContextMiddleware)
    app.use(express.json())
    app.use('/api/v1/userAccount', createUserAccountRouter(container))
    app.use(ErrorMiddleware.handleError())
    node = serve(app)
    return listen(node)
  }

  /** The link in the verification email: the person's own credential for this one change. */
  const emailChangeLink = (secret = deriveUserActionSecret(SCOPED_SECRET)): string =>
    jwt.sign({ userId: USER, orgId: ORG, newEmail: 'new@acme.test', scopes: [TokenScopes.VALIDATE_EMAIL] }, secret, { expiresIn: '1h' })

  const confirmEmailChange = async (base: string, link = emailChangeLink()): Promise<Answer> =>
    answerOf(await fetch(`${base}/api/v1/userAccount/validateEmailChange`, {
      method: 'PUT',
      headers: { authorization: `Bearer ${link}`, 'content-type': 'application/json' },
      body: '{}',
      signal: AbortSignal.timeout(8000),
    }))

  it('the connectors service refusing the entity:user:write token Node signed (401) is a 502, not "your link is bad"', async () => {
    connectorsReply = { status: 401, body: { detail: 'Could not validate credentials' }, headers: { 'www-authenticate': 'Bearer' } }
    const answer = await confirmEmailChange(await serveUserAccount())

    expect(connectorsSeen).to.have.length(1)
    const minted = String(connectorsSeen[0]!.authorization).replace(/^Bearer /, '')
    expect((jwt.verify(minted, SCOPED_SECRET) as { scopes: string[] }).scopes).to.deep.equal([TokenScopes.ENTITY_USER_WRITE])

    expect(answer.status, `answered ${JSON.stringify(answer.body)}`).to.equal(502)
    expect(answer.body.error.message).to.equal(serverFailureMessage('finish changing your email address'))
  })

  it('the connectors service refusing it for a missing scope (403) is a 502', async () => {
    connectorsReply = { status: 403, body: { detail: 'This route requires a service token' } }
    const answer = await confirmEmailChange(await serveUserAccount())

    expect(answer.status, `answered ${JSON.stringify(answer.body)}`).to.equal(502)
    expect(answer.body.error.message).to.equal(serverFailureMessage('finish changing your email address'))
  })

  it('a link signed with the wrong key is still Node\'s own 401, and nothing is called', async () => {
    const answer = await confirmEmailChange(await serveUserAccount(), emailChangeLink('not-our-secret-0123456789abcdef'))

    expect(answer.status).to.equal(401)
    expect(connectorsSeen).to.have.length(0)
  })

  it('the connectors service\'s own verdict on the address (409) is still relayed with its words', async () => {
    connectorsReply = { status: 409, body: { detail: 'Email already belongs to another login user in the graph' } }
    const answer = await confirmEmailChange(await serveUserAccount())

    expect(answer.status).to.equal(409)
    expect(answer.body.error.message).to.equal('Email already belongs to another login user in the graph')
  })
})
