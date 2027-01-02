import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import express from 'express'
import jwt from 'jsonwebtoken'
import http from 'http'
import type { AddressInfo } from 'net'
import { Container } from 'inversify'
import { OAuthTokenService } from '../../../src/modules/oauth_provider/services/oauth_token.service'
import { OAuthAccessToken } from '../../../src/modules/oauth_provider/schema/oauth.access_token.schema'
import { OAuthApp } from '../../../src/modules/oauth_provider/schema/oauth.app.schema'
import { OAuthScopeNames } from '../../../src/libs/enums/oauth-scopes.enum'
import { AuthMiddleware } from '../../../src/libs/middlewares/auth.middleware'
import { AuthTokenService } from '../../../src/libs/services/authtoken.service'
import { Users } from '../../../src/modules/user_management/schema/users.schema'
import { UserActivities } from '../../../src/modules/auth/schema/userActivities.schema'
import { setOrgRepository } from '../../../src/libs/repositories/org'
import { authJwtGenerator } from '../../../src/libs/utils/createJwt'
import { createOpenAICompatRouter } from '../../../src/modules/openai_compat/routes/openai_compat.routes'
import { createOpenAIModelsRouter } from '../../../src/modules/configuration_manager/routes/openai_models.routes'
import { setLabsFlagSettingsSource } from '../../../src/modules/configuration_manager/utils/labs-flag'
import {
  createAgentConversationalRouter,
  createConversationalRouter,
} from '../../../src/modules/enterprise_search/routes/es.routes'

// An admin whose organisation was deleted keeps a token that still verifies. Every router behind the authentication must
// refuse it before anything runs: the model lists must not be read, and no chat may reach the AI backend (it would run on
// the surviving organisation's model and spend its provider key). A token from before sessions carried a start (`sst`), which
// is every token of an organisation deleted before this was deployed, is refused the same way.

const SECRET = 'deleted-org-secret'
const ORG = '6b084565a200e73620f9c79e'
const USER = '6b084565a200e73620f9c79f'

const query = (value: unknown) => {
  const q: any = { select: sinon.stub(), sort: sinon.stub(), lean: sinon.stub(), exec: sinon.stub().resolves(value) }
  q.select.returns(q); q.sort.returns(q); q.lean.returns(q)
  return q
}

describe('a deleted organisation\'s token on the routers that read models or run chats', () => {
  // Nothing saved: the Labs switches read their defaults (on). Without a source they would take their safe value, off.
  before(() => setLabsFlagSettingsSource(() => ({ store: async () => ({ get: async () => null }) })))
  after(() => setLabsFlagSettingsSource())

  let orgActive: boolean
  let upstreamHits: string[]
  let modelReads: number
  let upstream: http.Server
  let app: http.Server
  let base: string

  const token = () => authJwtGenerator(SECRET, 'admin@x.test', USER, ORG, 'Admin', 'business', 'admin')
  const legacyToken = () =>
    jwt.sign({ userId: USER, orgId: ORG, email: 'admin@x.test', role: 'admin', accountType: 'business' }, SECRET, { expiresIn: '1h' })

  const ISSUER = 'https://deleted-org.invalid'
  const nowS = () => Math.floor(Date.now() / 1000)
  const oauthJwt = (clientId: string) =>
    jwt.sign(
      {
        userId: USER, orgId: ORG, iss: ISSUER, iat: nowS() - 60, exp: nowS() + 3600, jti: `j-${clientId}`,
        scope: Object.values(OAuthScopeNames).join(' '), client_id: clientId, tokenType: 'oauth',
      },
      SECRET,
    )
  // A personal access token (its own app) and a token of an OAuth app, both for the organisation.
  const patToken = () => `phpat_${oauthJwt('pat-system:deleted-org')}`
  const appToken = () => oauthJwt('client-1')

  let savedKey: string | undefined
  before(async () => {
    savedKey = process.env.SECRET_KEY
    process.env.SECRET_KEY = process.env.SECRET_KEY ?? 'deleted-org-test-secret-key-0123456789'
    upstream = http.createServer((req, res) => {
      upstreamHits.push(`${req.method} ${req.url}`)
      res.writeHead(200, { 'content-type': 'application/json' }).end('{}')
    })
    await new Promise<void>((r) => upstream.listen(0, '127.0.0.1', r))
  })
  after(async () => {
    if (savedKey === undefined) delete process.env.SECRET_KEY
    else process.env.SECRET_KEY = savedKey
    await new Promise<void>((r) => void upstream.close(() => r()))
  })

  beforeEach(async () => {
    orgActive = true
    upstreamHits = []
    modelReads = 0
    setOrgRepository({ isActive: async () => orgActive } as never)
    sinon.stub(Users, 'findOne').callsFake((() => query({ _id: USER, isDisabled: false, role: 'admin' })) as never)
    sinon.stub(UserActivities, 'findOne').callsFake((() => query(null)) as never)
    const logger = { debug() {}, info() {}, warn() {}, error() {} } as never
    const oauth = new OAuthTokenService(logger, { algorithm: 'HS256', secret: SECRET } as never, ISSUER)
    sinon.stub(OAuthAccessToken, 'findOne').callsFake((() => query({ _id: 't1', lastUsedAt: new Date() })) as never)
    sinon.stub(OAuthAccessToken, 'updateOne').resolves({} as never)
    sinon.stub(OAuthApp, 'findOne').callsFake((() => query({ createdBy: USER, tokenIdentityUserId: null })) as never)
    const auth = new AuthMiddleware(logger, new AuthTokenService(SECRET, SECRET), (() => oauth) as never)
    const kv = {
      get: async () => {
        modelReads += 1
        return JSON.stringify({ llm: [{ provider: 'openai', configuration: { model: 'gpt-x', apiKey: 'k' }, isDefault: true }] })
      },
    }
    const container = new Container()
    container.bind('AuthMiddleware').toConstantValue(auth)
    container.bind('KeyValueStoreService').toConstantValue(kv)
    container.bind('Logger').toConstantValue(logger)
    const aiBackend = `http://127.0.0.1:${(upstream.address() as AddressInfo).port}`
    container.bind('AppConfig').toConstantValue({ aiBackend, cmBackend: aiBackend, connectorBackend: aiBackend, jwtSecret: SECRET, scopedJwtSecret: SECRET, frontendUrl: aiBackend })
    // A build whose conversation routes resolve guards and turn dependencies when they are built binds stand-ins (the
    // guards let every request through: this test is about the token, not about what a conversation allows).
    const typesPath = '../../../src/modules/enterprise_search/services/conversation/conversation.types'
    try {
      const { CONVERSATION_TYPES } = await import(typesPath)
      const through = () => (_req: unknown, _res: unknown, next: () => void) => next()
      container.bind(CONVERSATION_TYPES.ConversationGuards).toConstantValue({ authorize: through, listScope: through, caller: through, runLease: through })
      container.bind(CONVERSATION_TYPES.ConversationTurnDeps).toConstantValue({})
    } catch {
      // this build has no such module
    }
    const server = express()
    server.use(express.json())
    server.use('/api/v1/openai', createOpenAICompatRouter(container))
    server.use('/api/v1', createOpenAIModelsRouter(container))
    server.use('/api/v1/conversations', createConversationalRouter(container))
    server.use('/api/v1/agents', createAgentConversationalRouter(container))
    app = http.createServer(server as unknown as http.RequestListener)
    await new Promise<void>((r) => app.listen(0, '127.0.0.1', r))
    base = `http://127.0.0.1:${(app.address() as AddressInfo).port}`
  })
  afterEach(async () => {
    sinon.restore()
    setOrgRepository()
    if (app) await new Promise<void>((r) => void app.close(() => r()))
  })

  const call = async (method: string, path: string, tok: string, body?: unknown) => {
    const res = await fetch(base + path, {
      method,
      headers: { authorization: `Bearer ${tok}`, 'content-type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    return res.status
  }

  const REACHES_STORE = new Set(['/api/v1/openai/models', '/api/v1/openai/models/gpt-x', '/api/v1/openai/chat/completions', '/api/v1/openai/responses', '/api/v1/models'])
  // Routes whose handler writes to the database get a body the validation refuses right after the authentication: they are
  // shown to be past the authentication without waiting on a database this test does not have.
  const ROUTES: Array<[string, string, string, unknown?]> = [
    ['models list (OpenAI compatible)', 'GET', '/api/v1/openai/models'],
    ['model retrieve (OpenAI compatible)', 'GET', '/api/v1/openai/models/gpt-x'],
    ['chat completions', 'POST', '/api/v1/openai/chat/completions', { model: 'gpt-x', messages: [{ role: 'user', content: 'hi' }] }],
    ['responses', 'POST', '/api/v1/openai/responses', { model: 'gpt-x', input: 'hi' }],
    ['models list (/api/v1/models)', 'GET', '/api/v1/models'],
    ['create a conversation', 'POST', '/api/v1/conversations/create', {}],
    ['stream a conversation', 'POST', '/api/v1/conversations/stream', {}],
    ['add a message to a conversation', 'POST', '/api/v1/conversations/0123456789abcdef01234567/messages', {}],
    ['stream a message of a conversation', 'POST', '/api/v1/conversations/0123456789abcdef01234567/messages/stream', {}],
    ['agent chat: create a conversation', 'POST', '/api/v1/agents/some-agent/conversations', {}],
    ['agent chat: stream a conversation', 'POST', '/api/v1/agents/some-agent/conversations/stream', {}],
    ['agent chat: stream a message', 'POST', '/api/v1/agents/some-agent/conversations/0123456789abcdef01234567/messages/stream', {}],
  ]

  for (const [name, method, path, body] of ROUTES) {
    it(`control, ${name}: the same token gets past the authentication while the organisation is live`, async () => {
      const status = await call(method, path, token(), body)
      expect([401, 403], `answered ${status}`).to.not.include(status)
      // Routes that fail further in (no database here) are only shown to get past the authentication.
      if (REACHES_STORE.has(path)) expect(modelReads + upstreamHits.length, 'the handler was reached').to.be.greaterThan(0)
    })
  }

  // A deleted organisation's personal access token and OAuth app token are refused on the same routes: they outlive the
  // removal of the organisation unless the authentication asks whether it still exists.
  for (const [kind, mint] of [['personal access token', patToken], ['OAuth app token', appToken]] as const) {
    for (const [name, method, path, body] of ROUTES) {
      it(`${name}: a ${kind} of a deleted organisation is refused, nothing is read and nothing is sent upstream`, async () => {
        orgActive = false
        expect(await call(method, path, mint(), body)).to.equal(401)
        expect(modelReads, 'the stored models were read').to.equal(0)
        expect(upstreamHits, 'the AI backend was reached').to.deep.equal([])
      })
    }
    it(`control, ${kind}: gets past the authentication while the organisation is live`, async () => {
      const status = await call('GET', '/api/v1/openai/models', mint())
      expect([401, 403], `answered ${status}`).to.not.include(status)
      expect(modelReads, 'the handler was reached').to.be.greaterThan(0)
    })
  }

  for (const [name, method, path, body] of ROUTES) {
    it(`${name}: a token of a deleted organisation is refused, nothing is read and nothing is sent upstream`, async () => {
      orgActive = false
      expect(await call(method, path, token(), body)).to.equal(401)
      expect(modelReads, 'the stored models were read').to.equal(0)
      expect(upstreamHits, 'the AI backend was reached').to.deep.equal([])
    })

    it(`${name}: a token from before sessions carried a start is refused even when the organisation is live`, async () => {
      expect(await call(method, path, legacyToken(), body)).to.equal(401)
      expect(modelReads).to.equal(0)
      expect(upstreamHits).to.deep.equal([])
    })
  }
})
