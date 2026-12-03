import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import express from 'express'
import http from 'http'
import { Container } from 'inversify'
import {
  createDataExplorerRouter,
  dataExplorerEnabled,
} from '../../../src/modules/data_explorer/routes/data-explorer.routes'
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware'
import { ForbiddenError, UnauthorizedError } from '../../../src/libs/errors/http.errors'
import { AuthMiddleware } from '../../../src/libs/middlewares/auth.middleware'
import { AppConfig } from '../../../src/modules/tokens_manager/config/config'
import { registerUpstreams } from '../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../src/modules/tokens_manager/config/config'
import * as userAdminService from '../../../src/modules/user_management/services/user-admin.service'

type Who = { mode: 'ok'; user: any } | { mode: 'deny' }
let who: Who = { mode: 'ok', user: { userId: 'admin', orgId: 'o1' } }

function build(access?: express.RequestHandler): express.Express {
  const container = new Container()
  container.bind<AuthMiddleware>('AuthMiddleware').toConstantValue({
    authenticate: (req: any, _res: any, next: any) => {
      if (who.mode === 'deny') return next(new UnauthorizedError('No token provided'))
      req.user = who.user
      next()
    },
  } as any)
  container.bind<AppConfig>('AppConfig').toConstantValue({ aiBackend: 'http://query:8000' } as any)
  const app = express()
  app.use(express.json({ limit: '1mb' }))
  app.use('/api/v1/data-explorer', createDataExplorerRouter(container, { access }))
  app.use(ErrorMiddleware.handleError())
  return app
}

function call(app: express.Express, method: 'GET' | 'POST', path: string, body?: unknown, headers: Record<string, string> = {}) {
  return new Promise<{ status: number; headers: http.IncomingHttpHeaders; body: string }>((resolve, reject) => {
    const server = app.listen(0, () => {
      const data = body === undefined ? '' : JSON.stringify(body)
      const req = http.request(
        {
          port: (server.address() as any).port, path, method,
          headers: { 'content-type': 'application/json', 'content-length': Buffer.byteLength(data), ...headers },
        },
        (res) => {
          const chunks: Buffer[] = []
          res.on('data', (c) => chunks.push(c))
          res.on('end', () => {
            server.close()
            resolve({ status: res.statusCode!, headers: res.headers, body: Buffer.concat(chunks).toString() })
          })
        },
      )
      req.on('error', (e) => { server.close(); reject(e) })
      req.end(data)
    })
  })
}

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

describe('Data explorer routes', () => {
  let fetchStub: sinon.SinonStub
  let isAdmin: sinon.SinonStub
  beforeEach(() => {
    registerAppUpstreams({ aiBackend: 'http://query:8000' })
    who = { mode: 'ok', user: { userId: 'admin', orgId: 'o1' } }
    fetchStub = sinon.stub(globalThis, 'fetch')
    isAdmin = sinon.stub(userAdminService, 'isUserOrgAdmin').callsFake(async (userId: string) => userId === 'admin')
  })
  afterEach(() => {
    sinon.restore()
    registerUpstreams({})
  })

  it('is on only when the operator says so', () => {
    expect(dataExplorerEnabled({})).to.equal(false)
    expect(dataExplorerEnabled({ DATA_EXPLORER_ENABLED: 'false' })).to.equal(false)
    expect(dataExplorerEnabled({ DATA_EXPLORER_ENABLED: 'yes please' })).to.equal(false)
    expect(dataExplorerEnabled({ DATA_EXPLORER_ENABLED: 'true' })).to.equal(true)
    expect(dataExplorerEnabled({ DATA_EXPLORER_ENABLED: ' ON ' })).to.equal(true)
  })

  it('relays an admin read with the session header and answers no-store', async () => {
    fetchStub.resolves(json(200, { nodes: [], edges: [] }))
    const res = await call(build(), 'POST', '/api/v1/data-explorer/graph/search', { collection: 'users' }, {
      authorization: 'Bearer t', 'x-data-explorer-session': 'grant',
    })
    expect(res.status).to.equal(200)
    expect(res.headers['cache-control']).to.equal('private, no-store')
    const [url, init] = fetchStub.firstCall.args
    expect(String(url)).to.equal('http://query:8000/api/v1/data-explorer/graph/search')
    expect(init.headers['x-data-explorer-session']).to.equal('grant')
    expect(init.headers.authorization).to.equal('Bearer t')
    expect(JSON.parse(init.body)).to.deep.equal({ collection: 'users' })
  })

  it('obeys a stricter gate: an org admin it refuses never reaches the query service', async () => {
    const stricter: express.RequestHandler = (_req, _res, next) => next(new ForbiddenError('Not allowed'))
    const res = await call(build(stricter), 'POST', '/api/v1/data-explorer/graph/schema', {})
    expect(res.status).to.equal(403)
    expect(fetchStub.called).to.equal(false)
  })

  it('relays the status as a GET with no body', async () => {
    fetchStub.resolves(json(200, { enabled: true }))
    const res = await call(build(), 'GET', '/api/v1/data-explorer/status')
    expect(res.status).to.equal(200)
    expect(fetchStub.firstCall.args[1].method).to.equal('GET')
    expect(fetchStub.firstCall.args[1].body).to.equal(undefined)
  })

  it('refuses a member, a token without the scope and an anonymous caller before the query service', async () => {
    who = { mode: 'ok', user: { userId: 'member', orgId: 'o1' } }
    const member = await call(build(), 'POST', '/api/v1/data-explorer/graph/schema', {})
    expect(member.status).to.equal(403)
    expect(member.headers['cache-control']).to.equal('private, no-store')
    who = { mode: 'ok', user: { userId: 'admin', orgId: 'o1', isOAuth: true, oauthScopes: ['config:read', 'kb:read'] } }
    expect((await call(build(), 'POST', '/api/v1/data-explorer/graph/schema', {})).status).to.equal(403)
    who = { mode: 'deny' }
    expect((await call(build(), 'POST', '/api/v1/data-explorer/graph/schema', {})).status).to.equal(401)
    expect(fetchStub.called).to.equal(false)
  })

  it('lets an admin token with data_explorer:read through', async () => {
    who = { mode: 'ok', user: { userId: 'admin', orgId: 'o1', isOAuth: true, oauthScopes: ['data_explorer:read'] } }
    fetchStub.resolves(json(200, { enabled: true }))
    expect((await call(build(), 'GET', '/api/v1/data-explorer/status')).status).to.equal(200)
    expect(isAdmin.calledWith('admin', 'o1')).to.equal(true)
  })

  it('keeps the service words of a 4xx and never turns a 503 into data', async () => {
    fetchStub.resolves(json(412, { detail: 'Start an explorer session first.' }))
    const refused = await call(build(), 'POST', '/api/v1/data-explorer/graph/schema', {})
    expect(refused.status).to.equal(412)
    expect(refused.body).to.contain('Start an explorer session first.')
    fetchStub.resolves(json(503, { detail: 'store down at 10.0.0.5' }))
    const down = await call(build(), 'POST', '/api/v1/data-explorer/graph/schema', {})
    expect(down.status).to.equal(503)
    expect(down.body).to.not.contain('10.0.0.5')
  })

  it('has no route for anything else', async () => {
    const res = await call(build(), 'POST', '/api/v1/data-explorer/graph/delete', {})
    expect(res.status).to.equal(404)
    expect(fetchStub.called).to.equal(false)
  })
})
