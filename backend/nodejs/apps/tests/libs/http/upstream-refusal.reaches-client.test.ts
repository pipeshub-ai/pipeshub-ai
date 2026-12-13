import 'reflect-metadata'
import { AddressInfo } from 'net'
import { Server } from 'http'
import express, { NextFunction } from 'express'
import sinon from 'sinon'
import { expect } from 'chai'
import { Container } from 'inversify'
import { createAgentConversationalRouter } from '../../../src/modules/enterprise_search/routes/es.routes'
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware'
import { requestContextMiddleware } from '../../../src/libs/middlewares/request.context'
import { checkUpstreamUrl, isUpstreamRefusal, registerUpstreams } from '../../../src/libs/http/upstream-call'
import { serverFailureMessage } from '../../../src/libs/errors/reader-friendly'
import { registerAppUpstreams } from '../../../src/modules/tokens_manager/config/config'
import { CONVERSATION_TYPES } from '../../../src/modules/enterprise_search/services/conversation/conversation.types'
import { markingGuards } from '../../modules/enterprise_search/helpers/guarded-chat'
import { turnDeps } from '../../modules/enterprise_search/helpers/turn-deps'
import { captureLogRecords, LogRecord, newRequestId, recordsOf } from '../../helpers/log-capture'
import { envGuard } from '../../helpers/env-guard'

/**
 * A URL the upstream check refuses is answered 500 with a fixed sentence: the reason it was refused is ours, so it
 * goes to the log line, never to the client.
 */

const AI = 'http://query:8000'
const USER = { userId: '64c0000000000000000000a2', orgId: '64c000000000000000000a01', email: 'max@acme.test' }
// Words of the check itself; none of them may reach a client.
const INTERNAL_WORDING = /Blocked request|registered PipesHub service|URL scheme|embedded credentials|redirect/i

type Answer = { status: number; body: any }

const listen = (app: express.Express): Promise<Server> =>
  new Promise<Server>((resolve) => {
    const s = app.listen(0, '127.0.0.1', () => resolve(s))
  })

const urlOf = (server: Server, path: string): string =>
  `http://127.0.0.1:${(server.address() as AddressInfo).port}${path}`

const failureLine = (records: LogRecord[], requestId: string): LogRecord => {
  const lines = recordsOf(records, requestId).filter((rec) => rec.message === 'http.request.error')
  expect(lines, 'one http.request.error line').to.have.length(1)
  return lines[0] as LogRecord
}

const expectReasonLogged = (records: LogRecord[], requestId: string, reason: string): void => {
  const record = failureLine(records, requestId)
  const line = JSON.stringify(record)
  expect(record, line).to.include({ level: 'error', error_class: 'internal' })
  expect(line, `log line ${line}`).to.include(reason)
}

const expectGenericAnswer = (r: Answer, requestId: string): void => {
  const body = JSON.stringify(r.body)
  expect(r.status, body).to.equal(500)
  expect(body, `client body ${body}`).to.not.match(INTERNAL_WORDING)
  expect(r.body.error).to.include({
    code: 'HTTP_INTERNAL_SERVER_ERROR',
    message: serverFailureMessage('reach one of its services'),
    requestId,
  })
}

describe('upstream refusal: the client gets a fixed sentence, the log keeps the reason', function () {
  this.timeout(10_000)
  let records: LogRecord[]

  describe('GET /api/v1/agents (real router, AIServiceCommand, upstreamFetch, error middleware)', () => {
    let server: Server
    let fetchStub: sinon.SinonStub

    // Calls to the fake query service get `answer`; the test's own call to the app goes out for real.
    const pythonSays = (answer: () => Promise<Response>): void => {
      const realFetch = (fetchStub.wrappedMethod as typeof fetch).bind(globalThis)
      fetchStub.callsFake((input: any, init?: any) =>
        String(input?.url ?? input).startsWith(AI) ? answer() : realFetch(input, init),
      )
    }

    const list = async (requestId: string): Promise<Answer> => {
      const r = await fetch(urlOf(server, '/api/v1/agents/?page=1&limit=20'), { headers: { 'x-request-id': requestId } })
      return { status: r.status, body: await r.json() }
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
      server = await listen(app)
      fetchStub = sinon.stub(globalThis, 'fetch')
      pythonSays(() => Promise.reject(new Error('not stubbed')))
    })

    afterEach(async () => {
      sinon.restore()
      registerUpstreams({})
      await new Promise((resolve) => server.close(resolve))
    })

    it('a service base missing from the registry: nothing is sent, the 500 says nothing about the check', async () => {
      registerUpstreams({})
      const requestId = newRequestId('refused-unregistered')
      const r = await list(requestId)
      expect(fetchStub.getCalls().filter((c) => String(c.args[0]).startsWith(AI))).to.have.length(0)
      expectReasonLogged(records, requestId, 'not a registered PipesHub service')
      expectGenericAnswer(r, requestId)
    })

    it('a redirect to an unregistered host: the 500 says nothing about the check', async () => {
      pythonSays(async () => new Response(null, { status: 307, headers: { location: 'http://elsewhere.test:9/x' } }))
      const requestId = newRequestId('refused-hop')
      const r = await list(requestId)
      expectReasonLogged(records, requestId, 'not a registered PipesHub service')
      expectGenericAnswer(r, requestId)
    })
  })

  describe('error middleware, one case per reason checkUpstreamUrl gives', () => {
    let server: Server
    const env = envGuard()

    const refusalOf = (url: string): unknown => {
      try {
        checkUpstreamUrl(url)
      } catch (error) {
        return error
      }
      throw new Error(`not refused: ${url}`)
    }

    const answerOf = async (error: unknown, requestId: string): Promise<Answer> => {
      const app = express()
      app.use(requestContextMiddleware)
      app.get('/refused', (_req: express.Request, _res: express.Response, next: NextFunction) => next(error))
      app.use(ErrorMiddleware.handleError())
      server = await listen(app)
      const res = await fetch(urlOf(server, '/refused'), { headers: { 'x-request-id': requestId } })
      return { status: res.status, body: await res.json() }
    }

    beforeEach(() => {
      env.snapshot()
      registerUpstreams({ query: [AI] })
      records = captureLogRecords()
    })

    afterEach(async () => {
      env.restore()
      sinon.restore()
      registerUpstreams({})
      if (server) await new Promise((resolve) => server.close(resolve))
    })

    for (const [what, url, reason] of [
      ['an invalid URL', 'not a url', 'URL is not valid'],
      ['a non-http scheme', 'ftp://query:8000/x', 'URL scheme must be http or https'],
      ['embedded credentials', 'http://u:p@query:8000/x', 'URL must not contain embedded credentials'],
      ['an unregistered origin', 'http://elsewhere.test:9/x', 'not a registered PipesHub service'],
    ] as const) {
      it(`${what}: a fixed 500 to the client, "${reason}" in the log line`, async () => {
        const error = refusalOf(url)
        expect(isUpstreamRefusal(error)).to.equal(true)
        const requestId = newRequestId('refused-mw')
        const answer = await answerOf(error, requestId)
        expectReasonLogged(records, requestId, reason)
        expectGenericAnswer(answer, requestId)
      })
    }

    it('in development, where the middleware also sends metadata: the body is exactly the fixed sentence', async () => {
      process.env.NODE_ENV = 'development'
      const requestId = newRequestId('refused-mw-dev')
      const answer = await answerOf(refusalOf('http://elsewhere.test:9/x'), requestId)
      expect(answer.status).to.equal(500)
      expect(answer.body).to.deep.equal({
        error: {
          code: 'HTTP_INTERNAL_SERVER_ERROR',
          message: serverFailureMessage('reach one of its services'),
          requestId,
        },
      })
    })
  })
})
