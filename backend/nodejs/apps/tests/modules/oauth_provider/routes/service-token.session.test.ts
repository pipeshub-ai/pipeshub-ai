import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { createServiceTokenRouter } from '../../../../src/modules/oauth_provider/routes/service-token.routes'

// Changing what a service token can see may widen it, and browsing as its
// account shows an administrator that account's view: both take an
// interactive session.
describe('Service token routes that grant or show access', () => {
  afterEach(() => sinon.restore())

  it('take an interactive session to change what a token sees or to browse as its account', () => {
    const container = {
      get: sinon.stub().callsFake((key: string) => {
        if (key === 'Logger') return { info: sinon.stub(), debug: sinon.stub(), warn: sinon.stub(), error: sinon.stub() }
        if (key === 'AppConfig') return { maxOAuthClientRequestsPerMinute: 100 }
        if (key === 'AuthMiddleware') return { authenticate: function authenticate() {} }
        return {}
      }),
    }
    const router = createServiceTokenRouter(container as any)
    const routes = (router.stack as any[])
      .filter((l) => l.route)
      .map((l) => ({
        path: l.route.path as string,
        methods: Object.keys(l.route.methods),
        handlers: (l.route.stack as any[]).map((h) => h.name as string),
      }))
    const find = (method: string, path: string) =>
      routes.find((r) => r.path === path && r.methods.includes(method))
    for (const [method, path] of [
      ['patch', '/:tokenId'],
      ['get', '/knowledge-hub/nodes'],
      ['get', '/knowledge-hub/nodes/:parentType/:parentId'],
    ] as const) {
      const route = find(method, path)
      expect(route, `${method} ${path}`).to.exist
      expect(route!.handlers, `${method} ${path}`).to.include('requireSessionAuth')
    }
  })
})
