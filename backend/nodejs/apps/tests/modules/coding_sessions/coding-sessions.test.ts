import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { readFileSync } from 'fs'
import { join } from 'path'
import yaml from 'js-yaml'
import { xssSanitizationMiddleware } from '../../../src/libs/middlewares/xss-sanitization.middleware'
import * as connectorUtils from '../../../src/modules/tokens_manager/utils/connector.utils'
import { uploadCodingSession } from '../../../src/modules/coding_sessions/controller/coding_sessions.controller'
import { createCodingSessionsRouter } from '../../../src/modules/coding_sessions/routes/coding_sessions.routes'

const SPEC = join(__dirname, '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml')
const SID = '29e3177a-23d7-441c-ba95-336d43de4311'

describe('Coding sessions gateway', () => {
  afterEach(() => sinon.restore())

  const upload = async (user: unknown, answer: unknown = { statusCode: 200, data: { created: 2 } }) => {
    const execute = sinon.stub(connectorUtils, 'executeConnectorCommand').resolves(answer as never)
    const json = sinon.stub()
    const res = { status: sinon.stub().returns({ json }), json, setHeader: sinon.stub() }
    const next = sinon.stub()
    await uploadCodingSession({ connectorBackend: 'http://connector:8088' } as never)(
      {
        user,
        params: { sessionId: SID },
        headers: { authorization: 'Bearer t', cookie: 'x=1', 'x-forwarded-user': 'evil' },
        body: { transcript: '{}' },
      } as never,
      res as never,
      next,
    )
    return { execute, res, next }
  }

  it('forwards the token and the body, and no other header of the client', async () => {
    const { execute, res, next } = await upload({ userId: 'u1' })
    const [url, method, headers, body] = execute.firstCall.args as unknown[]
    expect(url).to.equal(`http://connector:8088/api/v1/coding-sessions/${SID}`)
    expect(method).to.equal('PUT')
    expect(headers).to.deep.equal({ authorization: 'Bearer t' })
    expect(body).to.deep.equal({ transcript: '{}' })
    expect(res.status.calledWith(200)).to.equal(true)
    expect(next.called).to.equal(false)
  })

  it('refuses a request with no user, and passes a refusal of the service on with its status', async () => {
    const anonymous = await upload(undefined)
    expect(anonymous.execute.called).to.equal(false)
    expect(anonymous.next.firstCall.args[0].statusCode).to.equal(401)
    sinon.restore()
    const off = await upload({ userId: 'u1' }, { statusCode: 404, data: { detail: 'Coding session search is not turned on for this server.' } })
    expect(off.next.firstCall.args[0].statusCode).to.equal(404)
  })

  it('serves the route the spec documents', () => {
    const spec = yaml.load(readFileSync(SPEC, 'utf8')) as { paths: Record<string, Record<string, any>> }
    expect(spec.paths['/coding-sessions/{sessionId}'].put.security[1].oauth2).to.deep.equal(['kb:upload'])
    const router: any = createCodingSessionsRouter({
      isBound: () => false,
      get: (key: string) => (key === 'AuthMiddleware' ? { authenticate: () => undefined } : {}),
    } as never)
    const routes = router.stack.filter((l: any) => l.route).map((l: any) => [l.route.path, Object.keys(l.route.methods)])
    expect(routes).to.deep.equal([['/:sessionId', ['put']]])
  })

  it('leaves markup in a transcript as it was written, on this route only', () => {
    const run = (path: string, method: string) => {
      const next = sinon.stub()
      const body = { transcript: '<script>alert(1)</script>' }
      xssSanitizationMiddleware({ path, method, body, query: {}, params: {}, headers: {} } as never, {} as never, next)
      return next.firstCall.args.length === 0 && body.transcript.startsWith('<script>')
    }
    expect(run(`/api/v1/coding-sessions/${SID}`, 'PUT')).to.equal(true)
    expect(run(`/api/v1/coding-sessions/${SID}`, 'POST')).to.equal(false)
    expect(run(`/api/v1/coding-sessions/${SID}/other`, 'PUT')).to.equal(false)
  })
})
