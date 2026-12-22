import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  OAuthAuthMiddleware,
  buildWwwAuthenticateHeader,
  createOAuthMiddleware,
  scopeCheck,
} from '../../../../src/modules/oauth_provider/middlewares/oauth.auth.middleware'
import {
  InvalidTokenError,
  ExpiredTokenError,
} from '../../../../src/libs/errors/oauth.errors'
import { setOrgRepository } from '../../../../src/libs/repositories/org'
import { currentOrgContext, getCurrentOrgId } from '../../../../src/libs/context/orgContext'
import { RequestContextStore, getRequestContext, runWithRequestContext } from '../../../../src/libs/context/request-context'
import { Users } from '../../../../src/modules/user_management/schema/users.schema'
import { ServiceAccountDelegation } from '../../../../src/modules/oauth_provider/schema/service-account-delegation.schema'

/** A Mongoose chain that ends in `value`. */
function mockQuery(value: unknown): any {
  return {
    select: sinon.stub().returnsThis(),
    lean: sinon.stub().returnsThis(),
    exec: sinon.stub().resolves(value),
  }
}

describe('OAuthAuthMiddleware', () => {
  let middleware: OAuthAuthMiddleware
  let mockLogger: any
  let mockOAuthTokenService: any
  let mockScopeValidatorService: any
  let mockRes: any
  let mockNext: any

  beforeEach(() => {
    mockLogger = { info: sinon.stub(), warn: sinon.stub(), error: sinon.stub(), debug: sinon.stub() }
    mockOAuthTokenService = {
      verifyAccessToken: sinon.stub(),
      mcpResource: 'https://example.test/mcp',
    }
    mockScopeValidatorService = {
      hasAllScopes: sinon.stub(),
      hasAnyScope: sinon.stub(),
    }
    middleware = new OAuthAuthMiddleware(mockLogger, mockOAuthTokenService, mockScopeValidatorService)
    mockRes = {
      json: sinon.stub(),
      status: sinon.stub().returnsThis(),
      setHeader: sinon.stub(),
    }
    mockNext = sinon.stub()
  })

  afterEach(() => { sinon.restore() })

  describe('authenticate', () => {
    it('should return 401 when no authorization header', async () => {
      const req = { headers: {} } as any
      await middleware.authenticate(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(401)).to.be.true
      expect(mockRes.setHeader.calledOnce).to.be.true
    })

    it('should return 401 when header is not Bearer', async () => {
      const req = { headers: { authorization: 'Basic abc' } } as any
      await middleware.authenticate(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(401)).to.be.true
    })

    it('should attach oauth data and call next for valid token', async () => {
      const payload = {
        client_id: 'cid',
        userId: 'user-1',
        orgId: 'org-1',
        scope: 'org:read org:write',
      }
      mockOAuthTokenService.verifyAccessToken.resolves(payload)
      const req = { headers: { authorization: 'Bearer valid-token' } } as any

      await middleware.authenticate(req, mockRes, mockNext)
      expect(mockNext.calledOnce).to.be.true
      expect(req.oauth.clientId).to.equal('cid')
      expect(req.oauth.scopes).to.deep.equal(['org:read', 'org:write'])
    })

    // The profile endpoint and everything else behind this middleware: a removed organisation's tokens stop with it.
    it('answers 401 invalid_token for a token whose organisation was removed, and runs nothing after it', async () => {
      setOrgRepository({ isActive: async () => false } as never)
      try {
        mockOAuthTokenService.verifyAccessToken.resolves({ client_id: 'cid', userId: 'user-1', orgId: 'org-1', scope: 'openid' })
        const req = { headers: { authorization: 'Bearer valid-token' } } as any

        await middleware.authenticate(req, mockRes, mockNext)

        expect(mockRes.status.calledWith(401)).to.be.true
        expect(mockRes.json.firstCall.args[0]).to.deep.equal({
          error: 'invalid_token',
          error_description: 'Organization not found or has been removed',
        })
        expect(mockNext.called).to.be.false
        expect(req.oauth).to.equal(undefined)
      } finally {
        setOrgRepository()
      }
    })

    it('answers 401 invalid_token for a token that names no org, before reading the organisation', async () => {
      const asked: string[] = []
      // As the PostgreSQL store reads it: the org of the call, failing closed when none is bound.
      setOrgRepository({ isActive: async (id: string) => { asked.push(String(currentOrgContext().orgId), id); return true } } as never)
      try {
        mockOAuthTokenService.verifyAccessToken.resolves({ client_id: 'cid', userId: 'user-1', scope: 'openid' })
        const req = { headers: { authorization: 'Bearer valid-token' } } as any

        await middleware.authenticate(req, mockRes, mockNext)

        expect(mockRes.status.calledWith(401)).to.be.true
        expect(mockRes.json.firstCall.args[0].error).to.equal('invalid_token')
        expect(asked).to.deep.equal([])
        expect(mockNext.called).to.be.false
        expect(req.oauth).to.equal(undefined)
      } finally {
        setOrgRepository()
      }
    })

    it('asks about the organisation the token names, as that organisation', async () => {
      const asked: Array<string | undefined> = []
      setOrgRepository({ isActive: async (id: string) => { asked.push(id, getCurrentOrgId()); return true } } as never)
      try {
        mockOAuthTokenService.verifyAccessToken.resolves({ client_id: 'cid', userId: 'user-1', orgId: 'org-1', scope: 'openid' })
        await middleware.authenticate({ headers: { authorization: 'Bearer valid-token' } } as any, mockRes, mockNext)
        expect(asked).to.deep.equal(['org-1', 'org-1'])
        expect(mockNext.calledOnce).to.be.true
      } finally {
        setOrgRepository()
      }
    })

    it('runs the handlers after it in the token organisation', async () => {
      mockOAuthTokenService.verifyAccessToken.resolves({
        client_id: 'cid',
        userId: 'user-1',
        orgId: 'org-1',
        scope: 'openid',
      })
      let boundInNext: string | undefined
      const next = sinon.stub().callsFake(() => {
        boundInNext = getCurrentOrgId()
      })
      const req = { headers: { authorization: 'Bearer valid-token' } } as any

      await middleware.authenticate(req, mockRes, next)

      expect(boundInNext).to.equal('org-1')
    })

    it('puts the token org and user on the log context', async () => {
      mockOAuthTokenService.verifyAccessToken.resolves({ client_id: 'cid', userId: 'user-1', orgId: 'org-1', scope: 'openid' })
      let seen: RequestContextStore | undefined
      const next = sinon.stub().callsFake(() => {
        seen = getRequestContext()
      })
      await runWithRequestContext({ rootId: 'r1' }, () =>
        middleware.authenticate({ headers: { authorization: 'Bearer valid-token' } } as any, mockRes, next),
      )
      expect(seen).to.deep.equal({ rootId: 'r1', orgId: 'org-1', userId: 'user-1' })
    })

    it('should return 401 when the token carries no scopes', async () => {
      mockOAuthTokenService.verifyAccessToken.resolves({
        client_id: 'cid',
        userId: 'user-1',
        orgId: 'org-1',
        scope: '   ',
      })
      const req = { headers: { authorization: 'Bearer empty-scope' } } as any

      await middleware.authenticate(req, mockRes, mockNext)

      expect(mockNext.called).to.be.false
      expect(mockRes.status.calledWith(401)).to.be.true
      expect(mockRes.json.firstCall.args[0].error).to.equal('invalid_token')
      expect(mockRes.json.firstCall.args[0].error_description).to.equal(
        'Token carries no scopes',
      )
    })

    it('accepts a token bound to /mcp that carries openid, as ChatGPT sends to read who signed in', async () => {
      const payload = {
        client_id: 'https://chatgpt.com/oauth/abc/client.json',
        userId: 'user-1',
        orgId: 'org-1',
        scope: 'openid email offline_access kb:read',
        aud: 'https://example.test/mcp',
      }
      mockOAuthTokenService.verifyAccessToken.resolves(payload)
      const req = { headers: { authorization: 'Bearer mcp-token' } } as any

      await middleware.authenticate(req, mockRes, mockNext)

      expect(mockRes.status.called).to.be.false
      expect(mockNext.calledOnce).to.be.true
      expect(req.oauth.userId).to.equal('user-1')
      expect(req.oauth.scopes).to.include('openid')
    })

    for (const [what, scope, aud] of [
      ['a token bound to /mcp without openid', 'email offline_access kb:read', 'https://example.test/mcp'],
      ['a token bound to another audience, even with openid', 'openid profile email', 'https://example.test/other'],
    ] as const) {
      it(`refuses ${what}, and runs nothing after it`, async () => {
        mockOAuthTokenService.verifyAccessToken.resolves({
          client_id: 'cid',
          userId: 'user-1',
          orgId: 'org-1',
          scope,
          aud,
        })
        const req = { headers: { authorization: 'Bearer mcp-token' } } as any

        await middleware.authenticate(req, mockRes, mockNext)

        expect(mockNext.called).to.be.false
        expect(req.oauth).to.be.undefined
        expect(mockRes.status.calledWith(401)).to.be.true
        expect(mockRes.json.firstCall.args[0]).to.deep.equal({
          error: 'invalid_token',
          error_description: 'This token is only valid at /mcp',
        })
        expect(mockRes.setHeader.calledWith(
          'WWW-Authenticate',
          sinon.match('error="invalid_token"'),
        )).to.be.true
        expect(mockLogger.debug.calledOnceWithExactly(
          'oauth.request.refused',
          { code: 'invalid_token' },
        )).to.be.true
        expect(mockLogger.error.called).to.be.false
      })
    }

    it('should return 401 for expired token', async () => {
      mockOAuthTokenService.verifyAccessToken.rejects(new ExpiredTokenError('expired'))
      const req = { headers: { authorization: 'Bearer expired-token' } } as any

      await middleware.authenticate(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(401)).to.be.true
      const response = mockRes.json.firstCall.args[0]
      expect(response.error).to.equal('invalid_token')
    })

    it('should return 401 for invalid token', async () => {
      mockOAuthTokenService.verifyAccessToken.rejects(new InvalidTokenError('invalid'))
      const req = { headers: { authorization: 'Bearer bad-token' } } as any

      await middleware.authenticate(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(401)).to.be.true
    })

    // An unknown error is ours (a store read, a dropped connection), not the token's.
    it('should return 503 for unknown errors', async () => {
      mockOAuthTokenService.verifyAccessToken.rejects(new Error('unknown'))
      const req = { headers: { authorization: 'Bearer token' } } as any

      await middleware.authenticate(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(503)).to.be.true
      expect(mockLogger.error.calledOnce).to.be.true
    })
  })

  /**
   * The OIDC endpoints go through this middleware rather than AuthMiddleware,
   * so the rules behind a delegated token have to be re-checked here too.
   * Without it, `/oauth2/userinfo` keeps answering with the person's name and
   * email for the rest of the five minutes after the permission behind the
   * token was withdrawn.
   */
  describe('authenticate - delegated token', () => {
    const delegated = {
      client_id: 'cid',
      userId: 'the-person',
      orgId: 'org-1',
      scope: 'openid profile email',
      act: { sub: 'the-service-account' },
    }

    it('lets a delegated token through while the allow-list row is there', async () => {
      mockOAuthTokenService.verifyAccessToken.resolves(delegated)
      const users = sinon.stub(Users, 'findOne')
      users.onFirstCall().returns(mockQuery({ role: 'member', kind: 'human', isDisabled: false }))
      users.onSecondCall().returns(mockQuery({ isDisabled: false }))
      sinon.stub(ServiceAccountDelegation, 'findOne').returns(mockQuery({ _id: 'row-1' }))

      const req = { headers: { authorization: 'Bearer delegated' } } as any
      await middleware.authenticate(req, mockRes, mockNext)

      expect(mockNext.calledOnce).to.be.true
      expect(req.oauth.userId).to.equal('the-person')
    })

    it('refuses it once the allow-list row is gone', async () => {
      mockOAuthTokenService.verifyAccessToken.resolves(delegated)
      const users = sinon.stub(Users, 'findOne')
      users.onFirstCall().returns(mockQuery({ role: 'member', kind: 'human', isDisabled: false }))
      users.onSecondCall().returns(mockQuery({ isDisabled: false }))
      sinon.stub(ServiceAccountDelegation, 'findOne').returns(mockQuery(null))

      const req = { headers: { authorization: 'Bearer delegated' } } as any
      await middleware.authenticate(req, mockRes, mockNext)

      expect(mockNext.called).to.be.false
      expect(mockRes.status.calledWith(401)).to.be.true
      expect(mockRes.json.firstCall.args[0].error_description)
        .to.contain('may no longer act as this person')
    })

    it('refuses it once the person has been promoted to administrator', async () => {
      mockOAuthTokenService.verifyAccessToken.resolves(delegated)
      sinon.stub(Users, 'findOne').returns(
        mockQuery({ role: 'admin', kind: 'human', isDisabled: false }),
      )

      const req = { headers: { authorization: 'Bearer delegated' } } as any
      await middleware.authenticate(req, mockRes, mockNext)

      expect(mockNext.called).to.be.false
      expect(mockRes.status.calledWith(401)).to.be.true
      expect(mockRes.json.firstCall.args[0].error_description)
        .to.contain('now an administrator')
    })

    it('refuses it once the service account behind it is switched off', async () => {
      mockOAuthTokenService.verifyAccessToken.resolves(delegated)
      const users = sinon.stub(Users, 'findOne')
      users.onFirstCall().returns(mockQuery({ role: 'member', kind: 'human', isDisabled: false }))
      // The disable race the issuing path cannot close: the token exists, the
      // actor does not pass any more.
      users.onSecondCall().returns(mockQuery({ isDisabled: true }))

      const req = { headers: { authorization: 'Bearer delegated' } } as any
      await middleware.authenticate(req, mockRes, mockNext)

      expect(mockNext.called).to.be.false
      expect(mockRes.status.calledWith(401)).to.be.true
      expect(mockRes.json.firstCall.args[0].error_description)
        .to.contain('no longer active')
    })

    it('does not dress a failed read up as a withdrawn permission', async () => {
      mockOAuthTokenService.verifyAccessToken.resolves(delegated)
      const users = sinon.stub(Users, 'findOne')
      users.onFirstCall().returns(mockQuery({ role: 'member', kind: 'human', isDisabled: false }))
      users.onSecondCall().returns({
        select: sinon.stub().returnsThis(),
        lean: sinon.stub().returnsThis(),
        exec: sinon.stub().rejects(new Error('connection 7 to mongo timed out')),
      } as any)

      const req = { headers: { authorization: 'Bearer delegated' } } as any
      await middleware.authenticate(req, mockRes, mockNext)

      // Still refused, because failing open on an unreadable allow-list would
      // be worse than any wording; but 503, not 401: the token may be fine.
      expect(mockNext.called).to.be.false
      expect(mockRes.status.calledWith(503)).to.be.true
      expect(mockRes.json.firstCall.args[0].error).to.equal('temporarily_unavailable')

      // But not with the driver's text, and not silently: an outage must not
      // read like an administrator having withdrawn a permission.
      const description = mockRes.json.firstCall.args[0].error_description
      expect(description).to.equal('The authorization server could not complete the request')
      expect(description).to.not.contain('mongo')
      expect(mockLogger.error.called).to.be.true
    })

    it('leaves an ordinary token alone, with no extra reads', async () => {
      mockOAuthTokenService.verifyAccessToken.resolves({
        client_id: 'cid',
        userId: 'user-1',
        orgId: 'org-1',
        scope: 'openid',
      })
      const users = sinon.stub(Users, 'findOne')

      const req = { headers: { authorization: 'Bearer ordinary' } } as any
      await middleware.authenticate(req, mockRes, mockNext)

      expect(mockNext.calledOnce).to.be.true
      // No `act` claim, so the delegation rules never run and this costs an
      // ordinary OAuth request nothing.
      expect(users.called).to.be.false
    })
  })

  describe('requireScopes', () => {
    it('should return 401 when not authenticated', async () => {
      const mw = middleware.requireScopes('org:read')
      const req = {} as any
      await mw(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(401)).to.be.true
    })

    it('should return 403 for insufficient scopes', async () => {
      mockScopeValidatorService.hasAllScopes.returns(false)
      const mw = middleware.requireScopes('org:read', 'org:write')
      const req = { oauth: { scopes: ['org:read'] } } as any
      await mw(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(403)).to.be.true
      const response = mockRes.json.firstCall.args[0]
      expect(response.error).to.equal('insufficient_scope')
    })

    // Our failure, answered 500 with a fixed text, and logged once with the error (not its message alone).
    it('should answer a failed scope check 500 and log it once', async () => {
      const failure = new TypeError('scopes is not iterable')
      mockScopeValidatorService.hasAllScopes.throws(failure)
      const mw = middleware.requireScopes('org:read')
      await mw({ oauth: { scopes: ['org:read'] } } as any, mockRes, mockNext)
      expect(mockRes.status.calledWith(500)).to.be.true
      expect(mockRes.json.firstCall.args[0].error_description).to.equal('Scope validation failed')
      expect(mockLogger.error.calledOnceWith('oauth.request.failed', { error: failure })).to.be.true
    })

    it('should call next when all scopes present', async () => {
      mockScopeValidatorService.hasAllScopes.returns(true)
      const mw = middleware.requireScopes('org:read')
      const req = { oauth: { scopes: ['org:read'] } } as any
      await mw(req, mockRes, mockNext)
      expect(mockNext.calledOnce).to.be.true
    })
  })

  describe('requireAnyScope', () => {
    it('should return 401 when not authenticated', async () => {
      const mw = middleware.requireAnyScope('org:read')
      const req = {} as any
      await mw(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(401)).to.be.true
    })

    it('should return 403 when no scope matches', async () => {
      mockScopeValidatorService.hasAnyScope.returns(false)
      const mw = middleware.requireAnyScope('org:admin')
      const req = { oauth: { scopes: ['org:read'] } } as any
      await mw(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(403)).to.be.true
    })

    it('should answer a failed scope check 500 and log it once', async () => {
      const failure = new TypeError('scopes is not iterable')
      mockScopeValidatorService.hasAnyScope.throws(failure)
      const mw = middleware.requireAnyScope('org:read')
      await mw({ oauth: { scopes: ['org:read'] } } as any, mockRes, mockNext)
      expect(mockRes.status.calledWith(500)).to.be.true
      expect(mockLogger.error.calledOnceWith('oauth.request.failed', { error: failure })).to.be.true
    })

    it('should call next when any scope matches', async () => {
      mockScopeValidatorService.hasAnyScope.returns(true)
      const mw = middleware.requireAnyScope('org:read', 'org:write')
      const req = { oauth: { scopes: ['org:read'] } } as any
      await mw(req, mockRes, mockNext)
      expect(mockNext.calledOnce).to.be.true
    })
  })
})

describe('buildWwwAuthenticateHeader', () => {
  it('should build basic header with realm', () => {
    const header = buildWwwAuthenticateHeader()
    expect(header).to.equal('Bearer realm="oauth"')
  })

  it('should include error when provided', () => {
    const header = buildWwwAuthenticateHeader('invalid_token')
    expect(header).to.include('error="invalid_token"')
  })

  it('should include error description when provided', () => {
    const header = buildWwwAuthenticateHeader('invalid_token', 'Token expired')
    expect(header).to.include('error_description="Token expired"')
  })

  it('should escape quotes in description', () => {
    const header = buildWwwAuthenticateHeader('invalid_token', 'Token "bad"')
    expect(header).to.include('error_description="Token \\"bad\\""')
  })

  it('should include scope when provided', () => {
    const header = buildWwwAuthenticateHeader('insufficient_scope', 'Need scopes', 'org:read')
    expect(header).to.include('scope="org:read"')
  })

  it('should use custom realm', () => {
    const header = buildWwwAuthenticateHeader(undefined, undefined, undefined, 'custom')
    expect(header).to.include('realm="custom"')
  })
})

describe('createOAuthMiddleware', () => {
  it('should create middleware instance', () => {
    const mockLogger = { info: sinon.stub(), warn: sinon.stub(), error: sinon.stub(), debug: sinon.stub() } as any
    const result = createOAuthMiddleware({} as any, {} as any, mockLogger)
    expect(result).to.be.instanceOf(OAuthAuthMiddleware)
  })
})

describe('scopeCheck', () => {
  let mockOAuthTokenService: any
  let mockScopeValidatorService: any
  let mockRes: any
  let mockNext: any

  beforeEach(() => {
    mockOAuthTokenService = { verifyAccessToken: sinon.stub() }
    mockScopeValidatorService = { hasAllScopes: sinon.stub() }
    mockRes = { json: sinon.stub(), status: sinon.stub().returnsThis() }
    mockNext = sinon.stub()
  })

  afterEach(() => { sinon.restore() })

  it('should call next when no Bearer token', async () => {
    const mw = scopeCheck(['org:read'], mockOAuthTokenService, mockScopeValidatorService)
    const req = { headers: {} } as any
    await mw(req, mockRes, mockNext)
    expect(mockNext.calledOnce).to.be.true
  })

  it('should attach oauth and call next for valid token with scopes', async () => {
    const payload = {
      client_id: 'cid', userId: 'u1', orgId: 'o1', scope: 'org:read',
    }
    mockOAuthTokenService.verifyAccessToken.resolves(payload)
    mockScopeValidatorService.hasAllScopes.returns(true)

    const mw = scopeCheck(['org:read'], mockOAuthTokenService, mockScopeValidatorService)
    const req = { headers: { authorization: 'Bearer valid-token' } } as any
    await mw(req, mockRes, mockNext)
    expect(mockNext.calledOnce).to.be.true
    expect(req.oauth).to.exist
  })

  it('puts the token org and user on the log context', async () => {
    mockOAuthTokenService.verifyAccessToken.resolves({ client_id: 'cid', userId: 'u1', orgId: 'o1', scope: 'org:read' })
    mockScopeValidatorService.hasAllScopes.returns(true)
    let seen: RequestContextStore | undefined
    mockNext.callsFake(() => {
      seen = getRequestContext()
    })
    const mw = scopeCheck(['org:read'], mockOAuthTokenService, mockScopeValidatorService)
    await runWithRequestContext({ rootId: 'r1' }, () => mw({ headers: { authorization: 'Bearer valid-token' } } as any, mockRes, mockNext))
    expect(seen).to.deep.equal({ rootId: 'r1', orgId: 'o1', userId: 'u1' })
  })

  it('should return 403 for insufficient scopes', async () => {
    const payload = { client_id: 'cid', userId: 'u1', orgId: 'o1', scope: 'org:read' }
    mockOAuthTokenService.verifyAccessToken.resolves(payload)
    mockScopeValidatorService.hasAllScopes.returns(false)

    const mw = scopeCheck(['org:admin'], mockOAuthTokenService, mockScopeValidatorService)
    const req = { headers: { authorization: 'Bearer token' } } as any
    await mw(req, mockRes, mockNext)
    expect(mockRes.status.calledWith(403)).to.be.true
  })

  it('should return 401 when the token carries no scopes', async () => {
    mockOAuthTokenService.verifyAccessToken.resolves({
      client_id: 'cid', userId: 'u1', orgId: 'o1', scope: '',
    })
    const mw = scopeCheck(['org:read'], mockOAuthTokenService, mockScopeValidatorService)
    const req = { headers: { authorization: 'Bearer token' } } as any
    await mw(req, mockRes, mockNext)
    expect(mockNext.called).to.be.false
    expect(mockRes.status.calledWith(401)).to.be.true
    expect(mockRes.json.firstCall.args[0].error).to.equal('invalid_token')
  })

  it('should return 401 when verification throws for an empty scope', async () => {
    mockOAuthTokenService.verifyAccessToken.rejects(
      new InvalidTokenError('Token carries no scopes'),
    )
    const mw = scopeCheck(['org:read'], mockOAuthTokenService, mockScopeValidatorService)
    const req = { headers: { authorization: 'Bearer token' } } as any
    await mw(req, mockRes, mockNext)
    expect(mockNext.called).to.be.false
    expect(mockRes.status.calledWith(401)).to.be.true
    expect(mockRes.json.firstCall.args[0]).to.deep.equal({
      error: 'invalid_token',
      error_description: 'Token carries no scopes',
    })
  })

  it('should fall through when a different invalid-token error is thrown', async () => {
    mockOAuthTokenService.verifyAccessToken.rejects(
      new InvalidTokenError('Token has been revoked'),
    )
    const mw = scopeCheck(['org:read'], mockOAuthTokenService, mockScopeValidatorService)
    const req = { headers: { authorization: 'Bearer token' } } as any
    await mw(req, mockRes, mockNext)
    expect(mockNext.calledOnce).to.be.true
    expect(mockRes.status.called).to.be.false
  })

  it('should fall through to next middleware on token verification error', async () => {
    mockOAuthTokenService.verifyAccessToken.rejects(new Error('invalid'))
    const mw = scopeCheck(['org:read'], mockOAuthTokenService, mockScopeValidatorService)
    const req = { headers: { authorization: 'Bearer bad-token' } } as any
    await mw(req, mockRes, mockNext)
    expect(mockNext.calledOnce).to.be.true
  })
})
