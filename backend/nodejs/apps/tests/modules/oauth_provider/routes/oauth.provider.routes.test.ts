import 'reflect-metadata'
import express from 'express'
import type { Server } from 'http'
import { expect } from 'chai'
import sinon from 'sinon'
import { Users } from '../../../../src/modules/user_management/schema/users.schema'
import { createOAuthProviderRouter } from '../../../../src/modules/oauth_provider/routes/oauth.provider.routes'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'
import { UnauthorizedError } from '../../../../src/libs/errors/http.errors'
import { useRateLimitCache } from '../../../../src/libs/middlewares/shared-rate-limit-store'
import { requestContextMiddleware } from '../../../../src/libs/middlewares/request.context'
import { accessLog } from '../../../../src/libs/middlewares/access-log.middleware'
import { captureLogRecords, newRequestId, recordsOf } from '../../../helpers/log-capture'
import { continueAs } from '../../../helpers/request-org-context'

function buildContainer(overrides: Record<string, any> = {}) {
  return {
    get: sinon.stub().callsFake((key: string) => {
      if (key in overrides) return overrides[key]
      if (key === 'Logger') return { info: sinon.stub(), debug: sinon.stub(), warn: sinon.stub(), error: sinon.stub() }
      if (key === 'AuthTokenService') return { verifyToken: sinon.stub() }
      if (key === 'AppConfig') return { frontendUrl: 'http://localhost:3000', maxOAuthClientRequestsPerMinute: 1000 }
      if (key === 'OAuthProviderController') return {}
      if (key === 'OIDCProviderController') return {}
      // Named so the bound layer shows up as 'bound authenticate' in router.stack.
      if (key === 'AuthMiddleware') return { authenticate: function authenticate() {} }
      if (key === 'OAuthAuthMiddleware') return { authenticate: sinon.stub(), requireScopes: sinon.stub().returns(sinon.stub()) }
      return {}
    }),
  }
}

describe('OAuth Provider Routes', () => {
  afterEach(() => { sinon.restore() })

  describe('createOAuthProviderRouter', () => {
    it('should be a function', () => {
      expect(createOAuthProviderRouter).to.be.a('function')
    })

    it('should create a router when given a valid container', () => {
      const router = createOAuthProviderRouter(buildContainer() as any)
      expect(router).to.exist
      expect(router.stack).to.be.an('array')
      const routes = (router as any).stack
        .filter((layer: any) => layer.route)
        .map((layer: any) => {
          const method = Object.keys(layer.route.methods).find(
            (m: string) => layer.route.methods[m],
          )
          return `${method}:${layer.route.path}`
        })
      expect(routes).to.include('post:/device_authorization')
      expect(routes).to.include('post:/device/verify')
      expect(routes).to.include('post:/device/consent')
      expect(routes).to.include('post:/register')
      expect(routes).to.include('post:/token')
    })

    it('should guard POST /authorize with requireSessionAuth right after authenticate', () => {
      const router = createOAuthProviderRouter(buildContainer() as any)
      const consent = router.stack.find(
        (layer: any) => layer.route?.path === '/authorize' && layer.route.methods.post,
      )
      expect(consent).to.exist
      const names = consent!.route!.stack.map((s: any) => s.name)
      const authIdx = names.indexOf('bound authenticate')
      expect(authIdx).to.be.greaterThan(-1)
      expect(names[authIdx + 1]).to.equal('requireSessionAuth')
    })

    it('should guard the device consent routes with requireSessionAuth right after authenticate', () => {
      const router = createOAuthProviderRouter(buildContainer() as any)
      for (const path of ['/device/verify', '/device/consent']) {
        const layer = router.stack.find(
          (l: any) => l.route?.path === path && l.route.methods.post,
        )
        expect(layer, path).to.exist
        const names = layer!.route!.stack.map((s: any) => s.name)
        const authIdx = names.indexOf('bound authenticate')
        expect(authIdx, path).to.be.greaterThan(-1)
        expect(names[authIdx + 1], path).to.equal('requireSessionAuth')
      }
    })

    it('should not put requireSessionAuth on the client-authenticated token endpoints', () => {
      const router = createOAuthProviderRouter(buildContainer() as any)
      for (const path of ['/token', '/revoke', '/introspect']) {
        const layer = router.stack.find((l: any) => l.route?.path === path)
        expect(layer, path).to.exist
        const names = layer!.route!.stack.map((s: any) => s.name)
        expect(names, path).to.not.include('requireSessionAuth')
      }
    })
  })

  // Exercises the real middleware chain over HTTP for the consent POST: only
  // the authenticate step (decides what req.user looks like) and the
  // controller (records whether the request got through) are stubbed.
  describe('POST /authorize token-type enforcement (GHSA-5f37-vxfm-885c)', () => {
    let app: express.Express
    let server: Server | undefined
    let principal: Record<string, any> | undefined
    let controller: {
      authorizeConsent: sinon.SinonStub
      token: sinon.SinonStub
      deviceVerify: sinon.SinonStub
      deviceConsent: sinon.SinonStub
    }

    beforeEach(() => {
      principal = undefined
      // refuseServiceAccountCaller looks the caller up in Mongo; answer as a
      // person so the session-positive cases reach the controller.
      sinon.stub(Users, 'findOne').returns({
        select: () => ({ lean: () => ({ exec: async () => ({ kind: 'individual' }) }) }),
      } as any)
      controller = {
        authorizeConsent: sinon.stub().callsFake((_req: any, res: any) =>
          res.status(200).json({ redirectUrl: 'https://client.example/cb?code=issued' }),
        ),
        token: sinon.stub().callsFake((_req: any, res: any) =>
          res.status(200).json({ access_token: 'at' }),
        ),
        deviceVerify: sinon.stub().callsFake((_req: any, res: any) =>
          res.status(200).json({ requiresConsent: true, consentData: {} }),
        ),
        deviceConsent: sinon.stub().callsFake((_req: any, res: any) =>
          res.status(200).json({ ok: true, consent: 'granted' }),
        ),
      }
      const container = buildContainer({
        OAuthProviderController: controller,
        AuthMiddleware: {
          authenticate: (req: any, _res: any, next: any) => {
            if (!principal) {
              return next(Object.assign(new Error('No token provided'), { statusCode: 401 }))
            }
            req.user = principal
            continueAs(principal, next)
          },
        },
      })
      app = express()
      app.use(express.json())
      app.use('/api/v1/oauth2', createOAuthProviderRouter(container as any))
      app.use((err: any, _req: any, res: any, _next: any) => {
        res.status(err.statusCode || 500).json({ message: err.message })
      })
    })

    afterEach(async () => {
      if (server) {
        await new Promise<void>((resolve, reject) => {
          server!.close((err) => (err ? reject(err) : resolve()))
        })
        server = undefined
      }
    })

    async function listen(): Promise<number> {
      return new Promise((resolve, reject) => {
        server = app.listen(0, () => {
          const addr = server!.address()
          if (addr && typeof addr === 'object') resolve(addr.port)
          else reject(new Error('no port'))
        })
      })
    }

    const consentBody = {
      client_id: 'attacker-client',
      redirect_uri: 'https://client.example/cb',
      scope: 'org:admin',
      state: 'st',
      consent: 'granted',
    }

    it('lets a session-authenticated user submit consent', async () => {
      principal = { userId: 'u1', orgId: 'o1', role: 'member' }
      const port = await listen()

      const res = await fetch(`http://127.0.0.1:${port}/api/v1/oauth2/authorize`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(consentBody),
      })
      expect(res.status).to.equal(200)
      expect(controller.authorizeConsent.calledOnce).to.be.true
    })

    it('rejects consent driven by an OAuth access token with 403, never reaching the controller', async () => {
      principal = {
        userId: 'u1', orgId: 'o1', role: 'member',
        isOAuth: true, oauthClientId: 'attacker-client', oauthScopes: ['org:read'],
      }
      const port = await listen()

      const res = await fetch(`http://127.0.0.1:${port}/api/v1/oauth2/authorize`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(consentBody),
      })
      expect(res.status).to.equal(403)
      expect(controller.authorizeConsent.called).to.be.false
    })

    it('rejects consent driven by a personal access token with 403', async () => {
      principal = {
        userId: 'u1', orgId: 'o1', role: 'admin',
        isOAuth: true, oauthClientId: 'pat-system:o1', oauthScopes: ['org:read'],
      }
      const port = await listen()

      const res = await fetch(`http://127.0.0.1:${port}/api/v1/oauth2/authorize`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(consentBody),
      })
      expect(res.status).to.equal(403)
      expect(controller.authorizeConsent.called).to.be.false
    })

    // RFC 8628: approving a device grant issues a token to the polling device
    // as the approver, so the same rule applies as for the consent POST above.
    for (const [path, handler, body] of [
      ['/device/verify', 'deviceVerify', { user_code: 'ABCD-EFGH' }],
      ['/device/consent', 'deviceConsent', { user_code: 'ABCD-EFGH', consent: 'granted' }],
    ] as const) {
      it(`rejects POST ${path} driven by an OAuth access token with 403, never reaching the controller`, async () => {
        principal = {
          userId: 'u1', orgId: 'o1', role: 'member',
          isOAuth: true, oauthClientId: 'attacker-client', oauthScopes: ['org:read'],
        }
        const port = await listen()

        const res = await fetch(`http://127.0.0.1:${port}/api/v1/oauth2${path}`, {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify(body),
        })
        expect(res.status).to.equal(403)
        expect(controller[handler].called).to.be.false
      })

      it(`rejects POST ${path} driven by a personal access token with 403`, async () => {
        principal = {
          userId: 'u1', orgId: 'o1', role: 'admin',
          isOAuth: true, oauthClientId: 'pat-system:o1', oauthScopes: ['org:read'],
        }
        const port = await listen()

        const res = await fetch(`http://127.0.0.1:${port}/api/v1/oauth2${path}`, {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify(body),
        })
        expect(res.status).to.equal(403)
        expect(controller[handler].called).to.be.false
      })
    }

    it('lets a session-authenticated user approve a device grant', async () => {
      principal = { userId: 'u1', orgId: 'o1', role: 'member' }
      const port = await listen()

      const res = await fetch(`http://127.0.0.1:${port}/api/v1/oauth2/device/consent`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ user_code: 'ABCD-EFGH', consent: 'granted' }),
      })
      expect(res.status).to.equal(200)
      expect(controller.deviceConsent.calledOnce).to.be.true
    })

    it('leaves POST /token (client-authenticated, no user session) unaffected', async () => {
      const port = await listen()

      const res = await fetch(`http://127.0.0.1:${port}/api/v1/oauth2/token`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ grant_type: 'client_credentials', client_id: 'c1', client_secret: 's' }),
      })
      expect(res.status).to.equal(200)
      expect(controller.token.calledOnce).to.be.true
    })
  })
})

describe('POST /token validation errors', () => {
  let server: Server | undefined
  let token: sinon.SinonStub

  afterEach(async () => {
    if (server) {
      await new Promise<void>((resolve, reject) => {
        server!.close((err) => (err ? reject(err) : resolve()))
      })
      server = undefined
    }
    sinon.restore()
  })

  async function postToken(body: Record<string, unknown>): Promise<Response> {
    token = sinon.stub().callsFake((_req: any, res: any) => res.status(200).json({ access_token: 'at' }))
    const app = express()
    app.use(express.json())
    app.use('/api/v1/oauth2', createOAuthProviderRouter(buildContainer({ OAuthProviderController: { token } }) as any))
    // Stands in for the app's generic handler, whose body is not the OAuth shape.
    app.use((err: any, _req: any, res: any, _next: any) => {
      res.status(err.statusCode || 500).json({ code: 'VALIDATION_ERROR', message: err.message })
    })
    const port = await new Promise<number>((resolve, reject) => {
      server = app.listen(0, () => {
        const addr = server!.address()
        if (addr && typeof addr === 'object') resolve(addr.port)
        else reject(new Error('no port'))
      })
    })
    return fetch(`http://127.0.0.1:${port}/api/v1/oauth2/token`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(body),
    })
  }

  it('answers an unknown grant_type with the RFC 6749 unsupported_grant_type body', async () => {
    const res = await postToken({ grant_type: 'unsupported_grant', client_id: 'c1', client_secret: 's' })
    expect(res.status).to.equal(400)
    const body = await res.json()
    expect(Object.keys(body).sort()).to.deep.equal(['error', 'error_description'])
    expect(body.error).to.equal('unsupported_grant_type')
    expect(body.error_description).to.be.a('string').and.not.empty
    expect(token.called).to.be.false
  })

  for (const [label, body] of [
    ['a missing grant_type', { client_id: 'c1' }],
    ['an empty grant_type', { grant_type: '', client_id: 'c1' }],
  ] as const) {
    it(`answers ${label} with the RFC 6749 invalid_request body`, async () => {
      const res = await postToken(body)
      expect(res.status).to.equal(400)
      const json = await res.json()
      expect(json.error).to.equal('invalid_request')
      expect(json).to.not.have.property('code')
      expect(token.called).to.be.false
    })
  }
})

// RFC 6749 §5.2, RFC 7009 §2.2.1, RFC 7662 §2.3, RFC 7591 §3.2.2, RFC 8628 §3.2: these endpoints answer every
// refusal, a schema refusal and a rate limit included, as { error, error_description } with `error` a string.
describe('OAuth endpoints answer a schema refusal and a rate limit in RFC shape', () => {
  let servers: Server[]
  let reached: sinon.SinonStub

  beforeEach(() => {
    servers = []
    reached = sinon.stub().callsFake((_req: any, res: any) => res.status(200).json({ reached: true }))
    sinon.stub(ErrorMiddleware as unknown as { logger: unknown }, 'logger').value({
      info: sinon.stub(), debug: sinon.stub(), warn: sinon.stub(), error: sinon.stub(),
    })
  })
  afterEach(async () => {
    useRateLimitCache(undefined)
    for (const s of servers) await new Promise<void>((resolve) => s.close(() => resolve()))
    sinon.restore()
  })

  /** The real router and the app's real error middleware, as app.ts mounts them; the session check refuses. */
  async function serve(perMinute = 1000): Promise<(path: string, body: unknown) => Promise<{ status: number; body: any; retryAfter: string | null }>> {
    const handlers = { token: reached, revoke: reached, introspect: reached, register: reached, deviceAuthorization: reached, deviceVerify: reached, deviceConsent: reached }
    const app = express()
    app.use(express.json())
    app.use('/api/v1/oauth2', createOAuthProviderRouter(buildContainer({
      OAuthProviderController: handlers,
      AppConfig: { frontendUrl: 'http://localhost:3000', maxOAuthClientRequestsPerMinute: perMinute },
      AuthMiddleware: { authenticate: (_q: any, _s: any, next: any) => next(new UnauthorizedError('No token provided')) },
    }) as any))
    app.use(ErrorMiddleware.handleError())
    const server = app.listen(0, '127.0.0.1')
    servers.push(server)
    await new Promise<void>((resolve) => server.once('listening', () => resolve()))
    const { port } = server.address() as { port: number }
    return async (path, body) => {
      const res = await fetch(`http://127.0.0.1:${port}/api/v1/oauth2${path}`, {
        method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body),
      })
      return { status: res.status, body: await res.json(), retryAfter: res.headers.get('retry-after') }
    }
  }

  for (const [path, body, status, code] of [
    ['/token', { client_id: 'c1' }, 400, 'invalid_request'],
    ['/token', { grant_type: 'password', client_id: 'c1' }, 400, 'unsupported_grant_type'],
    ['/revoke', { unexpected: 1 }, 400, 'invalid_request'],
    ['/device_authorization', { scope: 'org:read' }, 400, 'invalid_request'],
    ['/register', { token_endpoint_auth_method: 'private_key_jwt' }, 400, 'invalid_client_metadata'],
    ['/register', { redirect_uris: [''] }, 400, 'invalid_redirect_uri'],
    // RFC 7662 §2.1: the caller must authenticate, so a malformed client credential is the client's 401.
    // A missing client_id passes the schema (it may be in the Basic header); the controller refuses it.
    ['/introspect', { token: 'pha_at', client_id: 'pha_c', client_secret: 7 }, 401, 'invalid_client'],
    ['/introspect', { client_id: 'pha_c', client_secret: 's' }, 400, 'invalid_request'],
  ] as const) {
    it(`POST ${path} ${JSON.stringify(body)}: ${status} ${code}, not the {error:{code}} envelope`, async () => {
      const post = await serve()
      const res = await post(path, body)

      expect(res.status, JSON.stringify(res.body)).to.equal(status)
      expect(Object.keys(res.body).sort()).to.deep.equal(['error', 'error_description'])
      expect(res.body.error).to.equal(code)
      expect(res.body.error_description).to.be.a('string').and.not.empty
      expect(reached.called).to.equal(false)
    })
  }

  // The router matches case-insensitively and without a strict trailing slash: the body follows the matched route.
  for (const path of ['/token', '/revoke', '/introspect', '/register', '/device_authorization', '/TOKEN', '/token/']) {
    it(`POST ${path} over the limit: 429 temporarily_unavailable with Retry-After`, async () => {
      const post = await serve(1)
      await post(path, {})
      const res = await post(path, {})

      expect(res.status).to.equal(429)
      expect(res.body).to.deep.equal({
        error: 'temporarily_unavailable',
        error_description: 'Too many OAuth client requests. Please try again later.',
      })
      expect(Number(res.retryAfter)).to.be.greaterThan(0)
    })
  }

  // The web app's consent page routes are not RFC endpoints: they keep the REST error body.
  for (const path of ['/device/verify', '/device/consent', '/DEVICE/VERIFY', '/device/consent/']) {
    it(`POST ${path} over the limit keeps the REST 429 body`, async () => {
      const post = await serve(1)
      expect((await post(path, {})).status).to.equal(401)
      const res = await post(path, {})

      expect(res.status).to.equal(429)
      expect(res.body.error.code).to.equal('HTTP_TOO_MANY_REQUESTS')
    })
  }

  // Without the shared cache every limiter counts in-process: one limiter keeps one count for these routes.
  it('the RFC endpoints and the consent page routes share one count when there is no shared cache', async () => {
    const post = await serve(1)
    expect((await post('/token', { grant_type: 'client_credentials', client_id: 'c1' })).status).to.equal(200)

    expect((await post('/device/verify', { user_code: 'ABCD-EFGH' })).status).to.equal(429)
  })

  // A wrong client credential is the caller's bad request, not an expired session (as the controller marks it).
  it('marks a schema-refused client credential on /introspect bad_request on the access line', async () => {
    const records = captureLogRecords()
    const id = newRequestId('oauth-schema')
    const app = express()
    app.use(requestContextMiddleware)
    app.use(accessLog())
    app.use(express.json())
    app.use('/api/v1/oauth2', createOAuthProviderRouter(buildContainer({ OAuthProviderController: { introspect: reached } }) as any))
    app.use(ErrorMiddleware.handleError())
    const server = app.listen(0, '127.0.0.1')
    servers.push(server)
    await new Promise<void>((resolve) => server.once('listening', () => resolve()))
    const res = await fetch(`http://127.0.0.1:${(server.address() as { port: number }).port}/api/v1/oauth2/introspect`, {
      method: 'POST', headers: { 'content-type': 'application/json', 'x-request-id': id }, body: JSON.stringify({ token: 'pha_at', client_id: 'pha_c', client_secret: 7 }),
    })
    expect(res.status).to.equal(401)
    const deadline = Date.now() + 3000
    while (Date.now() < deadline && !recordsOf(records, id).some((r) => r.message === 'http.request.end')) {
      await new Promise((resolve) => setTimeout(resolve, 5))
    }

    expect(recordsOf(records, id).find((r) => r.message === 'http.request.end')!.error_class).to.equal('bad_request')
  })

  it('the RFC endpoints and the consent page routes share one count across replicas', async () => {
    const counts = new Map<string, number>()
    useRateLimitCache({
      increment: async (key: string) => { counts.set(key, (counts.get(key) ?? 0) + 1); return counts.get(key)! },
      delete: async () => {},
    } as any)
    const post = await serve(1)
    expect((await post('/token', { grant_type: 'client_credentials', client_id: 'c1' })).status).to.equal(200)

    expect((await post('/device/verify', { user_code: 'ABCD-EFGH' })).status).to.equal(429)
  })
})
