import 'reflect-metadata'
import { AddressInfo } from 'net'
import { Server } from 'http'
import express from 'express'
import sinon from 'sinon'
import { expect } from 'chai'
import { Container } from 'inversify'
import { createAgentConversationalRouter } from '../../../../src/modules/enterprise_search/routes/es.routes'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'
import { requestContextMiddleware } from '../../../../src/libs/middlewares/request.context'
import { serverFailureMessage } from '../../../../src/libs/errors/reader-friendly'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { CONVERSATION_TYPES } from '../../../../src/modules/enterprise_search/services/conversation/conversation.types'
import { markingGuards } from '../helpers/guarded-chat'
import { turnDeps } from '../helpers/turn-deps'
import { captureLogRecords, LogRecord, newRequestId, recordsOf } from '../../../helpers/log-capture'

/**
 * GET /api/v1/agents through the real router, AIServiceCommand, upstreamFetch and error middleware over a socket.
 * The query service is faked at its client (global fetch). Only its 404 (a user it does not hold yet) is an empty
 * list; every other failure is answered as a failure.
 */

const AI = 'http://query:8000'
const USER = { userId: '64c0000000000000000000a2', orgId: '64c000000000000000000a01', email: 'max@acme.test' }

type Answer = { status: number; headers: Headers; body: any }

const pyAnswer = (status: number, body: unknown, headers: Record<string, string> = {}): Response =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json', ...headers } })

describe('GET /api/v1/agents: the query service failing is not an empty agent list', function () {
  this.timeout(10_000)
  let server: Server
  let base: string
  let fetchStub: sinon.SinonStub
  let records: LogRecord[]
  let requestId: string

  // Calls to the fake query service get `answer`; the test's own call to the app goes out for real.
  const pythonSays = (answer: () => Promise<Response>): void => {
    const realFetch = (fetchStub.wrappedMethod as typeof fetch).bind(globalThis)
    fetchStub.callsFake((input: any, init?: any) =>
      String(input?.url ?? input).startsWith(AI) ? answer() : realFetch(input, init),
    )
  }

  beforeEach(async () => {
    registerAppUpstreams({ aiBackend: AI } as never)
    records = captureLogRecords()
    const container = new Container()
    container.bind('AuthMiddleware').toConstantValue({
      authenticate: (req: any, _res: unknown, next: () => void) => {
        req.user = USER
        next()
      },
      scopedTokenValidator: () => (_req: unknown, _res: unknown, next: () => void) => next(),
    })
    container.bind('AppConfig').toConstantValue({ aiBackend: AI, connectorBackend: 'http://connector:8088' })
    container.bind(CONVERSATION_TYPES.ConversationGuards).toConstantValue(markingGuards())
    container.bind(CONVERSATION_TYPES.ConversationTurnDeps).toConstantValue(turnDeps())
    const app = express()
    app.use(requestContextMiddleware)
    app.use('/api/v1/agents', createAgentConversationalRouter(container))
    app.use(ErrorMiddleware.handleError())
    server = await new Promise<Server>((resolve) => {
      const s = app.listen(0, '127.0.0.1', () => resolve(s))
    })
    base = `http://127.0.0.1:${(server.address() as AddressInfo).port}/api/v1/agents`
    fetchStub = sinon.stub(globalThis, 'fetch')
    pythonSays(() => Promise.reject(new Error('not stubbed')))
  })

  afterEach(async () => {
    sinon.restore()
    registerUpstreams({})
    await new Promise((resolve) => server.close(resolve))
  })

  const list = async (): Promise<Answer> => {
    requestId = newRequestId('agents-list')
    const r = await fetch(`${base}/?page=2&limit=20`, { headers: { 'x-request-id': requestId } })
    return { status: r.status, headers: r.headers, body: await r.json() }
  }

  it('a busy query service (503 + Retry-After) is 503 with Retry-After', async () => {
    pythonSays(async () => pyAnswer(503, { detail: 'busy' }, { 'retry-after': '5' }))
    const r = await list()
    expect(r.status, JSON.stringify(r.body)).to.equal(503)
    expect(r.headers.get('retry-after')).to.equal('5')
    expect(r.body).to.not.have.property('agents')
  })

  it('a slow query service (504 + Retry-After) is 504 with Retry-After', async () => {
    pythonSays(async () => pyAnswer(504, { detail: 'timed out' }, { 'retry-after': '8' }))
    const r = await list()
    expect(r.status, JSON.stringify(r.body)).to.equal(504)
    expect(r.headers.get('retry-after')).to.equal('8')
    expect(r.body).to.not.have.property('agents')
  })

  it('a failing query service (500) is 502 with our sentence, never its own words', async () => {
    pythonSays(async () => pyAnswer(500, { detail: 'graph provider exploded at 10.0.0.4' }))
    const r = await list()
    expect(r.status, JSON.stringify(r.body)).to.equal(502)
    expect(r.body.error.message).to.equal(serverFailureMessage('load your agents'))
    expect(JSON.stringify(r.body)).to.not.include('10.0.0.4')
    expect(r.body).to.not.have.property('agents')
  })

  it("a refusal (403) keeps its status and the query service's words", async () => {
    pythonSays(async () => pyAnswer(403, { detail: 'Your token does not allow reading agents' }))
    const r = await list()
    expect(r.status, JSON.stringify(r.body)).to.equal(403)
    expect(r.body.error.message).to.equal('Your token does not allow reading agents')
  })

  it("a 400 (User email is missing) keeps its status and the query service's words", async () => {
    pythonSays(async () => pyAnswer(400, { detail: 'User email is missing' }))
    const r = await list()
    expect(r.status, JSON.stringify(r.body)).to.equal(400)
    expect(r.body.error.message).to.equal('User email is missing')
    expect(r.body).to.not.have.property('agents')
  })

  it('a query service that does not answer is 503', async () => {
    pythonSays(() => Promise.reject(new TypeError('fetch failed', { cause: { code: 'ECONNREFUSED' } })))
    const r = await list()
    expect(r.status, JSON.stringify(r.body)).to.equal(503)
    expect(r.body).to.not.have.property('agents')
  })

  it('a user the query service does not hold yet (404 User not found) sees an empty list', async () => {
    pythonSays(async () => pyAnswer(404, { detail: 'User not found' }))
    const r = await list()
    expect(r.status).to.equal(200)
    expect(r.body).to.deep.equal({
      success: true,
      agents: [],
      pagination: { currentPage: 2, limit: 20, totalItems: 0, totalPages: 0, hasNext: false, hasPrev: false },
    })
  })

  it('a listed agent is 200 without its internal id', async () => {
    pythonSays(async () =>
      pyAnswer(200, { success: true, agents: [{ _key: 'a1', id: 'internal', name: 'Helper' }], pagination: { hasNext: false } }),
    )
    const r = await list()
    expect(r.status).to.equal(200)
    expect(r.body.agents).to.deep.equal([{ _key: 'a1', name: 'Helper' }])
  })

  it('a failure is logged once, by the error middleware', async () => {
    pythonSays(async () => pyAnswer(503, { detail: 'busy' }))
    const r = await list()
    expect(r.status).to.equal(503)
    const mine = recordsOf(records, requestId)
    expect(mine.filter((rec) => rec.message === 'http.request.error')).to.have.length(1)
    expect(mine.filter((rec) => String(rec.level).toLowerCase() === 'error')).to.deep.equal([])
  })
})
