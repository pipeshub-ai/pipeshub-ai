import 'reflect-metadata'
import { expect } from 'chai'
import sinon, { SinonStub } from 'sinon'
import jwt from 'jsonwebtoken'
import { AuthMiddleware } from '../../../src/libs/middlewares/auth.middleware'
import { AuthTokenService } from '../../../src/libs/services/authtoken.service'
import { Logger } from '../../../src/libs/services/logger.service'
import { InternalServerError, UnauthorizedError } from '../../../src/libs/errors/http.errors'
import { UserActivities } from '../../../src/modules/auth/schema/userActivities.schema'
import { Users } from '../../../src/modules/user_management/schema/users.schema'
import { Org } from '../../../src/modules/user_management/schema/org.schema'
import { OAuthApp } from '../../../src/modules/oauth_provider/schema/oauth.app.schema'
import { ServiceAccountDelegation } from '../../../src/modules/oauth_provider/schema/service-account-delegation.schema'
import { TokenScopes } from '../../../src/libs/enums/token-scopes.enum'
import { PAT_TOKEN_PREFIX } from '../../../src/modules/oauth_provider/constants/constants'
import { NO_APP_CREATOR } from '../../../src/libs/repositories/oauth-app'
import { AdminOnlyScopes } from '../../../src/modules/oauth_provider/config/scopes.config'
import { getOrgRepository } from '../../../src/libs/repositories/org'

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function createMockRequest(overrides: Record<string, any> = {}): any {
  return {
    headers: {},
    body: {},
    params: {},
    query: {},
    path: '/test',
    method: 'GET',
    ip: '127.0.0.1',
    get: sinon.stub(),
    ...overrides,
  }
}

function createMockResponse(): any {
  const res: any = {
    status: sinon.stub(),
    json: sinon.stub(),
    send: sinon.stub(),
    setHeader: sinon.stub(),
    getHeader: sinon.stub(),
    headersSent: false,
  }
  res.status.returns(res)
  res.json.returns(res)
  res.send.returns(res)
  res.setHeader.returns(res)
  return res
}

function createMockNext(): SinonStub {
  return sinon.stub()
}

function createMockQuery(resolvedValue: any = null) {
  const query: any = {
    select: sinon.stub(),
    sort: sinon.stub(),
    lean: sinon.stub(),
    exec: sinon.stub().resolves(resolvedValue),
  }
  query.select.returns(query)
  query.sort.returns(query)
  query.lean.returns(query)
  return query
}

/** The account a reset link names is live (`live`), with the given session-ending rows since the link was issued. */
function stubResetLinkAccount(live: unknown, ended: unknown[] = []) {
  const users = sinon.stub(Users, 'findOne').returns(createMockQuery(live))
  const activities = sinon.stub(UserActivities, 'find').returns(createMockQuery(ended))
  return { users, activities }
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe('AuthMiddleware', () => {
  let authMiddleware: AuthMiddleware
  let tokenService: sinon.SinonStubbedInstance<AuthTokenService>
  let logger: sinon.SinonStubbedInstance<Logger>
  let oauthTokenServiceFactory: SinonStub

  beforeEach(() => {
    logger = sinon.createStubInstance(Logger)
    tokenService = sinon.createStubInstance(AuthTokenService)
    oauthTokenServiceFactory = sinon.stub().returns(null)
    authMiddleware = new AuthMiddleware(
      logger as unknown as Logger,
      tokenService as unknown as AuthTokenService,
      oauthTokenServiceFactory,
    )
  })

  afterEach(() => {
    sinon.restore()
  })

  // -----------------------------------------------------------------------
  // extractToken
  // -----------------------------------------------------------------------
  describe('extractToken', () => {
    it('should return null when no authorization header is present', () => {
      const req = createMockRequest()
      const result = authMiddleware.extractToken(req)
      expect(result).to.be.null
    })

    it('should return null when authorization header has wrong scheme', () => {
      const req = createMockRequest({ headers: { authorization: 'Basic abc123' } })
      const result = authMiddleware.extractToken(req)
      expect(result).to.be.null
    })

    it('should return null when Bearer has no token', () => {
      const req = createMockRequest({ headers: { authorization: 'Bearer ' } })
      const result = authMiddleware.extractToken(req)
      expect(result).to.be.null
    })

    it('should return token when valid Bearer token is present', () => {
      const req = createMockRequest({ headers: { authorization: 'Bearer my-token' } })
      const result = authMiddleware.extractToken(req)
      expect(result).to.equal('my-token')
    })

    it('should return null when authorization header is empty', () => {
      const req = createMockRequest({ headers: { authorization: '' } })
      const result = authMiddleware.extractToken(req)
      expect(result).to.be.null
    })

    it('should strip the phpat_ prefix from a personal access token', () => {
      const req = createMockRequest({
        headers: { authorization: `Bearer ${PAT_TOKEN_PREFIX}my-jwt` },
      })
      const result = authMiddleware.extractToken(req)
      expect(result).to.equal('my-jwt')
    })

    // Several controllers forward req.headers.authorization verbatim to the
    // Python services, which know nothing about the prefix. Returning a bare
    // token is not enough — the header itself has to be normalised, or those
    // requests fail downstream with "Could not validate credentials".
    it('should rewrite the authorization header so forwarded requests carry a bare JWT', () => {
      const req = createMockRequest({
        headers: { authorization: `Bearer ${PAT_TOKEN_PREFIX}my-jwt` },
      })
      authMiddleware.extractToken(req)
      expect(req.headers.authorization).to.equal('Bearer my-jwt')
    })

    it('should leave a non-prefixed authorization header untouched', () => {
      const req = createMockRequest({ headers: { authorization: 'Bearer plain-jwt' } })
      authMiddleware.extractToken(req)
      expect(req.headers.authorization).to.equal('Bearer plain-jwt')
    })
  })

  // -----------------------------------------------------------------------
  // authenticate - no token
  // -----------------------------------------------------------------------
  describe('authenticate - no token', () => {
    it('should call next with UnauthorizedError when no token is provided', async () => {
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(UnauthorizedError)
      expect(error.message).to.equal('No token provided')
    })
  })

  // -----------------------------------------------------------------------
  // authenticate - regular token (non-OAuth)
  // -----------------------------------------------------------------------
  describe('authenticate - regular token', () => {
    const validToken = 'regular-token'

    beforeEach(() => {
      sinon.stub(jwt, 'decode').returns({ userId: 'user1', orgId: 'org1' })
      const userQuery = createMockQuery({ _id: 'user1', orgId: 'org1', isDeleted: false })
      sinon.stub(Users, 'findOne').returns(userQuery)
    })

    it('should authenticate and call next() on valid regular token with no logout/password activity', async () => {
      const decoded = {
        userId: 'user1',
        orgId: 'org1',
        role: 'member',
        iat: Math.floor(Date.now() / 1000),
        sst: Date.now(),
      }
      tokenService.verifyToken.resolves(decoded)

      const mockQuery = createMockQuery(null)
      sinon.stub(UserActivities, 'findOne').returns(mockQuery)

      const req = createMockRequest({ headers: { authorization: `Bearer ${validToken}` } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
      expect(req.user).to.deep.equal(decoded)
    })

    it("keeps the web app's client name on a session token", async () => {
      tokenService.verifyToken.resolves({ userId: 'user1', orgId: 'org1', role: 'member', iat: Math.floor(Date.now() / 1000), sst: Date.now() })
      sinon.stub(UserActivities, 'findOne').returns(createMockQuery(null))

      const req = createMockRequest({ headers: { authorization: `Bearer ${validToken}`, 'client-name': 'pipeshub-ai' } })
      await authMiddleware.authenticate(req, createMockResponse(), createMockNext())

      expect(req.headers['client-name']).to.equal('pipeshub-ai')
    })

    it('rejects a session belonging to a disabled account', async () => {
      // Sessions handed out before the account was disabled have to stop too,
      // or disabling only prevents the next sign-in.
      sinon.restore()
      sinon.stub(jwt, 'decode').returns({ userId: 'user1', orgId: 'org1' })
      sinon
        .stub(Users, 'findOne')
        .returns(createMockQuery({ _id: 'user1', orgId: 'org1', isDisabled: true }))
      sinon.stub(UserActivities, 'findOne').returns(createMockQuery(null))
      tokenService = { verifyToken: sinon.stub(), verifyScopedToken: sinon.stub() } as any
      authMiddleware = new AuthMiddleware(logger as unknown as Logger, tokenService as unknown as AuthTokenService)
      tokenService.verifyToken.resolves({
        userId: 'user1',
        orgId: 'org1',
        role: 'member',
        iat: Math.floor(Date.now() / 1000),
        sst: Date.now(),
      })

      const req = createMockRequest({ headers: { authorization: `Bearer ${validToken}` } })
      const next = createMockNext()

      await authMiddleware.authenticate(req, createMockResponse(), next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError)
      expect(next.firstCall.args[0].message).to.contain('disabled')
    })

    it('rejects a session that claims to belong to a service account', async () => {
      sinon.restore()
      sinon.stub(jwt, 'decode').returns({ userId: 'user1', orgId: 'org1' })
      sinon
        .stub(Users, 'findOne')
        .returns(createMockQuery({ _id: 'user1', orgId: 'org1', kind: 'service' }))
      sinon.stub(UserActivities, 'findOne').returns(createMockQuery(null))
      tokenService = { verifyToken: sinon.stub(), verifyScopedToken: sinon.stub() } as any
      authMiddleware = new AuthMiddleware(logger as unknown as Logger, tokenService as unknown as AuthTokenService)
      tokenService.verifyToken.resolves({
        userId: 'user1',
        orgId: 'org1',
        role: 'member',
        iat: Math.floor(Date.now() / 1000),
        sst: Date.now(),
      })

      const req = createMockRequest({ headers: { authorization: `Bearer ${validToken}` } })
      const next = createMockNext()

      await authMiddleware.authenticate(req, createMockResponse(), next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError)
      expect(next.firstCall.args[0].message).to.contain('cannot sign in')
    })

    it('should reject token if logout activity is newer than token iat', async () => {
      const tokenIat = Math.floor(Date.now() / 1000) - 3600 // 1 hour ago
      const decoded = {
        userId: 'user1',
        orgId: 'org1',
        role: 'member',
        iat: tokenIat,
        sst: tokenIat * 1000,
      }
      tokenService.verifyToken.resolves(decoded)

      const logoutActivity = {
        activityType: 'LOGOUT',
        createdAt: { getTime: () => Date.now() }, // now (after token + delay)
      }
      const mockQuery = createMockQuery(logoutActivity)
      sinon.stub(UserActivities, 'findOne').returns(mockQuery)

      const req = createMockRequest({ headers: { authorization: `Bearer ${validToken}` } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(UnauthorizedError)
      expect(error.message).to.equal('Session expired, please login again')
    })

    it('refuses an access token issued in the same second the account was deleted', async () => {
      const tokenIat = Math.floor(Date.now() / 1000) - 3600
      tokenService.verifyToken.resolves({ userId: 'user1', orgId: 'org1', role: 'member', iat: tokenIat, sst: tokenIat * 1000 })
      // A re-invite restores the account and leaves the deletion recorded.
      const deletion = { activityType: 'ACCOUNT DELETED', createdAt: new Date(tokenIat * 1000 + 500) }
      sinon.stub(UserActivities, 'findOne').returns(createMockQuery(deletion))

      const req = createMockRequest({ headers: { authorization: `Bearer ${validToken}` } })
      const next = createMockNext()
      await authMiddleware.authenticate(req, createMockResponse(), next)

      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError)
    })

    it('ends the session of a password change recorded in the token\'s own second: there is no allowance', async () => {
      const tokenIat = Math.floor(Date.now() / 1000) - 3600
      tokenService.verifyToken.resolves({ userId: 'user1', orgId: 'org1', role: 'member', iat: tokenIat, sst: tokenIat * 1000 })
      const change = { activityType: 'PASSWORD CHANGED', createdAt: new Date(tokenIat * 1000 + 500) }
      sinon.stub(UserActivities, 'findOne').returns(createMockQuery(change))

      const req = createMockRequest({ headers: { authorization: `Bearer ${validToken}` } })
      const next = createMockNext()
      await authMiddleware.authenticate(req, createMockResponse(), next)

      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError)
    })

    it('refuses a session token that does not say when its session began', async () => {
      tokenService.verifyToken.resolves({ userId: 'user1', orgId: 'org1', role: 'member', iat: Math.floor(Date.now() / 1000) })
      sinon.stub(UserActivities, 'findOne').returns(createMockQuery(null))

      const next = createMockNext()
      await authMiddleware.authenticate(createMockRequest({ headers: { authorization: `Bearer ${validToken}` } }), createMockResponse(), next)

      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError)
    })

    it('should allow token if activity timestamp is before token iat + delay', async () => {
      const tokenIat = Math.floor(Date.now() / 1000)
      const decoded = {
        userId: 'user1',
        orgId: 'org1',
        role: 'admin',
        iat: tokenIat,
        sst: tokenIat * 1000,
      }
      tokenService.verifyToken.resolves(decoded)

      // Activity happened before token issuance
      const oldActivity = {
        activityType: 'PASSWORD CHANGED',
        createdAt: { getTime: () => (tokenIat * 1000) - 5000 }, // 5s before token
      }
      const mockQuery = createMockQuery(oldActivity)
      sinon.stub(UserActivities, 'findOne').returns(mockQuery)

      const req = createMockRequest({ headers: { authorization: `Bearer ${validToken}` } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })

    it('should reject token when JWT role claim is missing', async () => {
      const decoded = {
        userId: 'user1',
        orgId: 'org1',
        iat: Math.floor(Date.now() / 1000),
        sst: Date.now(),
      }
      tokenService.verifyToken.resolves(decoded)

      const req = createMockRequest({
        headers: { authorization: `Bearer ${validToken}` },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(UnauthorizedError)
      expect(error.message).to.equal('Session expired, please login again')
    })

    it('should reject token if role-changed activity is newer than token iat', async () => {
      const tokenIat = Math.floor(Date.now() / 1000) - 3600
      const decoded = {
        userId: 'user1',
        orgId: 'org1',
        role: 'member',
        iat: tokenIat,
        sst: tokenIat * 1000,
      }
      tokenService.verifyToken.resolves(decoded)

      const roleChangedActivity = {
        activityType: 'ROLE CHANGED',
        createdAt: { getTime: () => Date.now() },
      }
      const mockQuery = createMockQuery(roleChangedActivity)
      sinon.stub(UserActivities, 'findOne').returns(mockQuery)

      const req = createMockRequest({
        headers: { authorization: `Bearer ${validToken}` },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(UnauthorizedError)
      expect(error.message).to.equal('Session expired, please login again')
    })

    it('should call next with error when tokenService.verifyToken throws', async () => {
      tokenService.verifyToken.rejects(new UnauthorizedError('Invalid token'))

      const req = createMockRequest({ headers: { authorization: `Bearer ${validToken}` } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(UnauthorizedError)
    })

    it('fails closed when UserActivities.findOne throws: a failed read is not "never signed out"', async () => {
      const decoded = {
        userId: 'user1',
        orgId: 'org1',
        role: 'member',
        iat: Math.floor(Date.now() / 1000),
        sst: Date.now(),
      }
      tokenService.verifyToken.resolves(decoded)

      const mockQuery = createMockQuery(null)
      mockQuery.exec.rejects(new Error('DB error'))
      sinon.stub(UserActivities, 'findOne').returns(mockQuery)

      const req = createMockRequest({ headers: { authorization: `Bearer ${validToken}` } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.be.instanceOf(Error)
      expect(next.firstCall.args[0].message).to.equal('DB error')
      // A failed read must not read as "no logout recorded": that would revive ended sessions.
      expect(next.firstCall.args[0]).to.not.be.instanceOf(UnauthorizedError)
    })

    it('refuses a session that names no org, without reading its activity', async () => {
      const decoded = { role: 'member', iat: Math.floor(Date.now() / 1000), sst: Date.now() }
      tokenService.verifyToken.resolves(decoded)

      const findOneStub = sinon.stub(UserActivities, 'findOne')

      const req = createMockRequest({ headers: { authorization: `Bearer ${validToken}` } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(findOneStub.called).to.be.false
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError)
    })
  })

  // -----------------------------------------------------------------------
  // authenticate - OAuth token
  // -----------------------------------------------------------------------
  describe('authenticate - OAuth token', () => {
    let mockOAuthTokenService: any

    beforeEach(() => {
      mockOAuthTokenService = {
        verifyAccessToken: sinon.stub(),
      }
      oauthTokenServiceFactory.returns(mockOAuthTokenService)
    })

    it('should fail as our own error (500), not a 401, if oauth factory returns null (not configured)', async () => {
      oauthTokenServiceFactory.returns(null)

      sinon.stub(jwt, 'decode').returns({
        tokenType: 'oauth',
        client_id: 'client123',
        iss: 'https://example.com',
      })

      const req = createMockRequest({ headers: { authorization: 'Bearer oauth-token' } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(InternalServerError)
      expect(error.message).to.equal('OAuth authentication is not configured')
    })

    it('should authenticate an authorization_code OAuth token and set req.user', async () => {
      sinon.stub(jwt, 'decode').returns({
        tokenType: 'oauth',
        client_id: 'client123',
        iss: 'https://example.com',
      })

      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'user1',
        orgId: 'org1',
        client_id: 'client123',
        scope: 'user:read kb:read',
        fullName: 'Test User',
        accountType: 'premium',
      })

      const userQuery = createMockQuery({
        email: 'test@example.com',
        fullName: 'Test User',
        role: 'admin',
      })
      sinon.stub(Users, 'findOne').returns(userQuery)

      const req = createMockRequest({ headers: { authorization: 'Bearer oauth-token' } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
      expect(req.user).to.deep.include({
        userId: 'user1',
        orgId: 'org1',
        email: 'test@example.com',
        fullName: 'Test User',
        role: 'admin',
        isOAuth: true,
        oauthClientId: 'client123',
      })
      expect(req.user.oauthScopes).to.deep.equal(['user:read', 'kb:read'])
      expect(req.user).to.not.have.property('knowledgeLimit')
    })

    describe("a personal access token's admin-only scopes follow its owner's live role", () => {
      async function authenticateAs(scope: string, account: Record<string, unknown>, clientId = 'pat-system:org1') {
        sinon.stub(jwt, 'decode').returns({ tokenType: 'oauth', client_id: clientId, iss: 'https://example.com' })
        mockOAuthTokenService.verifyAccessToken.resolves({ userId: 'user1', orgId: 'org1', client_id: clientId, scope })
        sinon.stub(Users, 'findOne').returns(createMockQuery({ email: 'test@example.com', ...account }))
        const req = createMockRequest({ headers: { authorization: 'Bearer phpat_token' } })
        const next = createMockNext()
        await authMiddleware.authenticate(req, createMockResponse(), next)
        return { req, next }
      }

      it("keeps an admin's admin-only scopes", async () => {
        const { req, next } = await authenticateAs('kb:read org:admin user:invite', { role: 'admin' })
        expect(next.firstCall.args).to.have.length(0)
        expect(req.user.oauthScopes).to.deep.equal(['kb:read', 'org:admin', 'user:invite'])
      })

      it("drops them from a demoted owner's token and keeps the rest", async () => {
        const { req, next } = await authenticateAs('kb:read org:admin team:write crawl:write', { role: 'member' })
        expect(next.firstCall.args).to.have.length(0)
        expect(req.user.role).to.equal('member')
        expect(req.user.oauthScopes).to.deep.equal(['kb:read'])
      })

      it('leaves a member token without admin-only scopes as it was', async () => {
        const { req } = await authenticateAs('kb:read semantic:read', { role: 'member' })
        expect(req.user.oauthScopes).to.deep.equal(['kb:read', 'semantic:read'])
      })

      for (const scope of ['org:admin data_explorer:read', 'config:write org:admin']) {
        it(`refuses a token left with nothing it may use (${scope})`, async () => {
          const { req, next } = await authenticateAs(scope, { role: 'member' })
          expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError)
          expect(next.firstCall.args[0].message).to.equal('Token carries no scopes this account may use')
          expect(req.user).to.equal(undefined)
        })
      }

      it('still authenticates a token that only ever held a retired scope, with none', async () => {
        const { req, next } = await authenticateAs('config:write', { role: 'member' })
        expect(next.firstCall.args).to.have.length(0)
        expect(req.user.oauthScopes).to.deep.equal([])
      })

      it('reads the shared set, so a scope a module adds at startup is dropped too', async () => {
        AdminOnlyScopes.add('test:admin-only')
        try {
          const { req } = await authenticateAs('kb:read test:admin-only', { role: 'member' })
          expect(req.user.oauthScopes).to.deep.equal(['kb:read'])
        } finally {
          AdminOnlyScopes.delete('test:admin-only')
        }
      })

      it("leaves a member's authorization-code or device token from an admin-registered app as it was", async () => {
        const { req, next } = await authenticateAs('kb:read team:write', { role: 'member' }, 'client123')
        expect(next.firstCall.args).to.have.length(0)
        expect(req.user.oauthScopes).to.deep.equal(['kb:read', 'team:write'])
      })
    })

    it('SYNCMAIN2: carries a limited OAuth app token\'s signed limit on req.user for the harness, apart from a PAT\'s', async () => {
      sinon.stub(jwt, 'decode').returns({ tokenType: 'oauth', client_id: 'client123', iss: 'https://example.com' })
      const knowledgeLimit = { apps: ['app-1'], recordGroups: [], records: [] }
      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'user1', orgId: 'org1', client_id: 'client123', scope: 'kb:read', knowledgeLimit,
      })
      sinon.stub(Users, 'findOne').returns(createMockQuery({ email: 'test@example.com', fullName: 'T', role: 'member' }))
      const req = createMockRequest({ headers: { authorization: 'Bearer oauth-token' } })

      await authMiddleware.authenticate(req, createMockResponse(), createMockNext())

      expect(req.user.oauthAppKnowledgeLimit).to.deep.equal(knowledgeLimit)
      expect(req.user).to.not.have.property('knowledgeLimit')
    })

    it("puts a personal access token's current knowledge limit on req.user", async () => {
      const limit = { apps: [], recordGroups: ['rg-1'], records: [] }
      sinon.stub(jwt, 'decode').returns({ tokenType: 'oauth', client_id: 'pat-system:org1', iss: 'https://example.com' })
      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'user1', orgId: 'org1', client_id: 'pat-system:org1', scope: 'kb:read', knowledgeLimit: limit,
      })
      sinon.stub(Users, 'findOne').returns(createMockQuery({ email: 'test@example.com', role: 'member' }))

      const req = createMockRequest({ headers: { authorization: 'Bearer phpat_token' } })
      await authMiddleware.authenticate(req, createMockResponse(), createMockNext())

      expect(req.user.knowledgeLimit).to.deep.equal(limit)
    })

    it('marks a personal access token with no limit as seeing everything (null)', async () => {
      sinon.stub(jwt, 'decode').returns({ tokenType: 'oauth', client_id: 'pat-system:org1', iss: 'https://example.com' })
      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'user1', orgId: 'org1', client_id: 'pat-system:org1', scope: 'kb:read',
      })
      sinon.stub(Users, 'findOne').returns(createMockQuery({ email: 'test@example.com', role: 'member' }))

      const req = createMockRequest({ headers: { authorization: 'Bearer phpat_token' } })
      await authMiddleware.authenticate(req, createMockResponse(), createMockNext())

      expect(req.user.knowledgeLimit).to.equal(null)
    })

    it("leaves an OAuth app token's req.user without a knowledge limit", async () => {
      sinon.stub(jwt, 'decode').returns({ tokenType: 'oauth', client_id: 'client123', iss: 'https://example.com' })
      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'user1', orgId: 'org1', client_id: 'client123', scope: 'kb:read',
        knowledgeLimit: { apps: ['a'], recordGroups: [], records: [] },
      })
      sinon.stub(Users, 'findOne').returns(createMockQuery({ email: 'test@example.com', role: 'member' }))

      const req = createMockRequest({ headers: { authorization: 'Bearer oauth-token' } })
      await authMiddleware.authenticate(req, createMockResponse(), createMockNext())

      expect(req.user).to.not.have.property('knowledgeLimit')
    })

    describe('a token bound to /mcp', () => {
      const MCP = 'https://example.com/mcp'

      beforeEach(() => {
        mockOAuthTokenService.mcpResource = MCP
        sinon.stub(jwt, 'decode').returns({
          tokenType: 'oauth',
          client_id: 'client123',
          iss: 'https://example.com',
        })
        mockOAuthTokenService.verifyAccessToken.resolves({
          userId: 'user1',
          orgId: 'org1',
          client_id: 'client123',
          scope: 'kb:read',
          aud: MCP,
        })
        sinon.stub(Users, 'findOne').returns(
          createMockQuery({ email: 'test@example.com', role: 'member' }),
        )
      })

      const run = async (req: any) => {
        const next = createMockNext()
        await authMiddleware.authenticate(req, createMockResponse(), next)
        return next.firstCall.args[0]
      }

      it('is refused on another API route', async () => {
        const error = await run(
          createMockRequest({
            headers: { authorization: 'Bearer oauth-token' },
            baseUrl: '/api/v1/knowledgeBase',
            path: '/',
          }),
        )
        expect(error).to.be.instanceOf(UnauthorizedError)
        expect(error.message).to.equal('This token is only valid at /mcp')
      })

      it('is accepted at /mcp', async () => {
        const error = await run(
          createMockRequest({
            headers: { authorization: 'Bearer oauth-token' },
            baseUrl: '/mcp',
            path: '/',
          }),
        )
        expect(error).to.be.undefined
      })

      it('is refused on the role lookup without the relay header', async () => {
        const error = await run(
          createMockRequest({
            method: 'GET',
            headers: { authorization: 'Bearer oauth-token' },
            baseUrl: '/api/v1/users',
            path: '/me/role',
          }),
        )
        expect(error).to.be.instanceOf(UnauthorizedError)
      })

      it('is accepted on an API call relayed by an /mcp tool call', async () => {
        tokenService.isMcpRelay.returns(true)
        const error = await run(
          createMockRequest({
            headers: { authorization: 'Bearer oauth-token' },
            baseUrl: '/api/v1/knowledgeBase',
            path: '/',
          }),
        )
        expect(error).to.be.undefined
      })
    })

    it('should reject an OAuth token that carries no scopes', async () => {
      sinon.stub(jwt, 'decode').returns({
        tokenType: 'oauth',
        client_id: 'client123',
        iss: 'https://example.com',
      })

      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'user1',
        orgId: 'org1',
        client_id: 'client123',
        scope: '',
      })

      const req = createMockRequest({ headers: { authorization: 'Bearer oauth-token' } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(UnauthorizedError)
      expect(error.message).to.equal('Token carries no scopes')
    })

    it("can't claim the web app's client name, which lets a run wait for a person's approval", async () => {
      sinon.stub(jwt, 'decode').returns({ tokenType: 'oauth', client_id: 'client123', iss: 'https://example.com' })
      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'user1', orgId: 'org1', client_id: 'client123', scope: 'conversation:chat',
      })
      sinon.stub(Users, 'findOne').returns(createMockQuery({ email: 'test@example.com', fullName: 'Test User', role: 'member' }))

      const spoofed = createMockRequest({ headers: { authorization: 'Bearer oauth-token', 'client-name': 'PipesHub-AI' } })
      await authMiddleware.authenticate(spoofed, createMockResponse(), createMockNext())
      expect(spoofed.headers['client-name']).to.equal('api')

      const other = createMockRequest({ headers: { authorization: 'Bearer oauth-token', 'client-name': 'my-script' } })
      await authMiddleware.authenticate(other, createMockResponse(), createMockNext())
      expect(other.headers['client-name']).to.equal('my-script')
    })

    it('should reject OAuth tokens without a userId', async () => {
      sinon.stub(jwt, 'decode').returns({
        tokenType: 'oauth',
        client_id: 'client123',
        iss: 'https://example.com',
      })

      mockOAuthTokenService.verifyAccessToken.resolves({
        orgId: 'org1',
        client_id: 'client123',
        scope: 'user:read',
        fullName: 'Test User',
        accountType: 'premium',
      })

      const req = createMockRequest({ headers: { authorization: 'Bearer oauth-token' } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(UnauthorizedError)
      expect(error.message).to.equal('OAuth token missing user identity')
    })

    for (const [label, claims] of [
      ['no org', { userId: 'user1' }],
      ['an empty org', { userId: 'user1', orgId: '' }],
      ['neither org nor user', {}],
      ['no org, as a client_credentials token', { userId: 'client123', createdBy: 'user1' }],
    ] as const) {
      it(`refuses a token naming ${label} with 401, before anything is read for it`, async () => {
        sinon.stub(jwt, 'decode').returns({ tokenType: 'oauth', client_id: 'client123', iss: 'https://example.com' })
        mockOAuthTokenService.verifyAccessToken.resolves({ ...claims, client_id: 'client123', scope: 'kb:read' })
        const users = sinon.stub(Users, 'findOne').returns(createMockQuery({ email: 'test@example.com', role: 'member' }))
        const apps = sinon.stub(OAuthApp, 'findOne').returns(createMockQuery({ createdBy: 'user1' }))
        const orgs = sinon.stub(getOrgRepository(), 'isActive').resolves(true)

        const req = createMockRequest({ headers: { authorization: 'Bearer oauth-token' } })
        const next = createMockNext()
        await authMiddleware.authenticate(req, createMockResponse(), next)

        expect(next.calledOnce).to.be.true
        expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError)
        expect(next.firstCall.args[0].message).to.equal('Token names no organization')
        expect(users.called).to.be.false
        expect(apps.called).to.be.false
        expect(orgs.called).to.be.false
        expect(req.user).to.equal(undefined)
      })
    }

    it('answers 401, not a server error, for a token whose payload is not JSON', async () => {
      tokenService.verifyToken.rejects(new UnauthorizedError('Invalid token'))
      const [header, , signature] = jwt.sign({ userId: 'user1' }, 'test-secret').split('.')
      const damaged = `${header}.${Buffer.from('{"userId":"us\u0001').toString('base64url')}.${signature}`
      const next = createMockNext()

      await authMiddleware.authenticate(
        createMockRequest({ headers: { authorization: `Bearer ${damaged}` } }),
        createMockResponse(),
        next,
      )

      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError)
    })

    it('should route a phpat_-prefixed personal access token to OAuth auth, not regular auth', async () => {
      // Deliberately does not stub jwt.decode — this exercises the real
      // type-detection peek in authenticate(), which is what missed the
      // phpat_ prefix before extractToken started stripping it.
      const rawJwt = jwt.sign(
        { tokenType: 'oauth', client_id: 'client123', iss: 'https://example.com' },
        'test-secret',
      )

      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'user1',
        orgId: 'org1',
        client_id: 'client123',
        scope: 'user:read',
        fullName: 'Test User',
        accountType: 'premium',
      })

      const userQuery = createMockQuery({ email: 'test@example.com', fullName: 'Test User' })
      sinon.stub(Users, 'findOne').returns(userQuery)

      const req = createMockRequest({
        headers: { authorization: `Bearer ${PAT_TOKEN_PREFIX}${rawJwt}` },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.firstCall.args).to.have.length(0)
      expect(mockOAuthTokenService.verifyAccessToken.calledOnceWith(rawJwt)).to.be.true
      expect(tokenService.verifyToken.called).to.be.false
      expect(req.user).to.deep.include({ userId: 'user1', orgId: 'org1', isOAuth: true })
    })

    it('resolves client_credentials from the app record', async () => {
      // The identity comes from the application, not from the token's own
      // userId. A token whose claim disagrees with the application is refused
      // rather than silently remapped — covered by the test below.
      sinon.stub(jwt, 'decode').returns({
        tokenType: 'oauth',
        client_id: 'client123',
        iss: 'https://example.com',
      })

      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'client123',
        orgId: 'org1',
        client_id: 'client123',
        scope: 'kb:read',
        createdBy: 'real-owner-id',
        accountType: 'premium',
      })

      sinon
        .stub(OAuthApp, 'findOne')
        .returns(createMockQuery({ createdBy: 'real-owner-id' }))
      const userQuery = createMockQuery({ email: 'owner@example.com', fullName: 'Owner' })
      sinon.stub(Users, 'findOne').returns(userQuery)

      const req = createMockRequest({ headers: { authorization: 'Bearer oauth-token' } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.firstCall.args).to.have.length(0)
      expect(req.user.userId).to.equal('real-owner-id')
    })

    it("marks a service account's own token as no person, keeping the account as the user", async () => {
      // Minted against the org's svc-system: client with userId = the account and
      // no act claim. Its userId differs from client_id, so comparing those two
      // fields alone would call it a person.
      sinon.stub(jwt, 'decode').returns({
        tokenType: 'oauth',
        client_id: 'svc-system:org1',
        iss: 'https://example.com',
      })
      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'the-service-account',
        orgId: 'org1',
        client_id: 'svc-system:org1',
        scope: 'conversation:chat',
        createdBy: 'the-admin',
      })
      const appLookup = sinon.stub(OAuthApp, 'findOne')
      sinon.stub(Users, 'findOne').returns(
        createMockQuery({ email: 'svc@example.com', fullName: 'Sync', role: 'member', kind: 'service' }),
      )

      const req = createMockRequest({ headers: { authorization: 'Bearer phsvc_token' } })
      const next = createMockNext()
      await authMiddleware.authenticate(req, createMockResponse(), next)

      expect(next.firstCall.args).to.have.length(0)
      expect(req.user.principalKind).to.equal('service_account')
      expect(req.user.userId).to.equal('the-service-account')
      expect(appLookup.called).to.equal(false)
    })

    it('marks a client_credentials token as an app', async () => {
      sinon.stub(jwt, 'decode').returns({ tokenType: 'oauth', client_id: 'client123', iss: 'https://example.com' })
      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'client123',
        orgId: 'org1',
        client_id: 'client123',
        scope: 'kb:read',
        createdBy: 'real-owner-id',
        accountType: 'premium',
      })
      sinon.stub(OAuthApp, 'findOne').returns(createMockQuery({ createdBy: 'real-owner-id' }))
      sinon.stub(Users, 'findOne').returns(createMockQuery({ email: 'owner@example.com', fullName: 'Owner' }))

      const req = createMockRequest({ headers: { authorization: 'Bearer oauth-token' } })
      const next = createMockNext()
      await authMiddleware.authenticate(req, createMockResponse(), next)

      expect(next.firstCall.args).to.have.length(0)
      expect(req.user.principalKind).to.equal('app')
    })

    it("leaves a client_credentials token's admin-only scopes as they were, whatever its identity's role", async () => {
      sinon.stub(jwt, 'decode').returns({ tokenType: 'oauth', client_id: 'client123', iss: 'https://example.com' })
      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'client123', orgId: 'org1', client_id: 'client123', scope: 'kb:read team:write crawl:write',
        createdBy: 'svc-account', accountType: 'enterprise',
      })
      sinon.stub(OAuthApp, 'findOne').returns(createMockQuery({ createdBy: 'admin1', tokenIdentityUserId: 'svc-account' }))
      sinon.stub(Users, 'findOne').returns(createMockQuery({ email: 'svc@example.com', role: 'member', kind: 'service' }))

      const req = createMockRequest({ headers: { authorization: 'Bearer oauth-token' } })
      const next = createMockNext()
      await authMiddleware.authenticate(req, createMockResponse(), next)

      expect(next.firstCall.args).to.have.length(0)
      expect(req.user.oauthScopes).to.deep.equal(['kb:read', 'team:write', 'crawl:write'])
    })

    for (const act of [{}, 'the-service-account', null, { sub: 'the-person' }]) {
      it(`refuses a token whose act claim no minting path produces (${JSON.stringify(act)})`, async () => {
        sinon.stub(jwt, 'decode').returns({ tokenType: 'oauth', client_id: 'svc-system:org1', iss: 'https://example.com' })
        mockOAuthTokenService.verifyAccessToken.resolves({
          userId: 'the-person',
          orgId: 'org1',
          client_id: 'svc-system:org1',
          scope: 'kb:read',
          act,
        })
        const users = sinon.stub(Users, 'findOne')

        const req = createMockRequest({ headers: { authorization: 'Bearer phsvc_token' } })
        const next = createMockNext()
        await authMiddleware.authenticate(req, createMockResponse(), next)

        expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError)
        expect(next.firstCall.args[0].message).to.equal('Token not recognised')
        expect(users.called).to.equal(false)
      })
    }

    it('authenticates a delegated token as the person, not the service account', async () => {
      // The keystone of delegation. The issued token names the person in
      // `userId`, so it travels this path as an ordinary user token and every
      // check downstream — here and in the Python services, which read the
      // same claim — treats it as that person without knowing delegation
      // exists. The `act` claim records who was really calling and is
      // deliberately not read for authorisation.
      sinon.stub(jwt, 'decode').returns({
        tokenType: 'oauth',
        client_id: 'svc-system:org1',
        iss: 'https://example.com',
      })
      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'the-person',
        orgId: 'org1',
        client_id: 'svc-system:org1',
        scope: 'kb:read',
        act: { sub: 'the-service-account' },
        createdBy: 'the-service-account',
      })

      const appLookup = sinon.stub(OAuthApp, 'findOne')
      const users = sinon.stub(Users, 'findOne')
      // First the person the token speaks as, then the service account behind
      // it — both re-read on every request, so neither can go stale.
      users.onFirstCall().returns(
        createMockQuery({
          email: 'person@example.com',
          fullName: 'A Person',
          role: 'member',
          kind: 'human',
        }),
      )
      users.onSecondCall().returns(createMockQuery({ isDisabled: false }))
      const delegations = sinon
        .stub(ServiceAccountDelegation, 'findOne')
        .returns(createMockQuery({ _id: 'delegation-1' }))

      const req = createMockRequest({ headers: { authorization: 'Bearer phsvc_delegated' } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.firstCall.args).to.have.length(0)
      expect(req.user.userId).to.equal('the-person')
      expect(req.user.principalKind).to.equal('human')
      // `createdBy` names the service account on a delegated token, and must
      // not be substituted the way a client_credentials token's is. That
      // substitution happens only when userId === client_id, which is the
      // reason this works — so the app lookup is never even reached.
      expect(appLookup.called).to.equal(false)
      expect(req.user.email).to.equal('person@example.com')
      expect(req.user.role).to.equal('member')
      // The allow-list entry is read on every request, scoped to the actor
      // and the person the token speaks as.
      expect(delegations.firstCall.args[0]).to.deep.equal({
        orgId: { $eq: 'org1' },
        serviceAccountId: { $eq: 'the-service-account' },
        subjectUserId: { $eq: 'the-person' },
      })
    })

    it('refuses a delegated token once the permission is withdrawn', async () => {
      // An administrator withdrawing a permission is the most deliberate way
      // of saying stop, and it was the one rule of the three that did not take
      // effect until the token expired. It also closes the window the issuing
      // path cannot: a revocation landing between the allow-list read and the
      // token insert leaves a token that never had a live row behind it.
      sinon.stub(jwt, 'decode').returns({
        tokenType: 'oauth',
        client_id: 'svc-system:org1',
        iss: 'https://example.com',
      })
      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'the-person',
        orgId: 'org1',
        client_id: 'svc-system:org1',
        scope: 'kb:read',
        act: { sub: 'the-service-account' },
      })
      const users = sinon.stub(Users, 'findOne')
      users.onFirstCall().returns(
        createMockQuery({
          email: 'person@example.com',
          role: 'member',
          kind: 'human',
        }),
      )
      users.onSecondCall().returns(createMockQuery({ isDisabled: false }))
      sinon
        .stub(ServiceAccountDelegation, 'findOne')
        .returns(createMockQuery(null))

      const req = createMockRequest({ headers: { authorization: 'Bearer phsvc_delegated' } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError)
      expect(next.firstCall.args[0].message).to.contain('may no longer act as')
    })

    it('refuses a delegated token once its subject becomes an administrator', async () => {
      // Delegation refuses administrators when the token is minted, but the
      // token then lives for five minutes and the middleware reads the live
      // record. Without this the promotion would hand a machine credential
      // admin rights for the rest of that window — the exact thing service
      // accounts exist to prevent.
      //
      // Refused rather than downgraded on purpose: the Python services ask
      // `/api/v1/users/me/role`, which re-reads the user document rather than
      // trusting the request, so a clamp here would leave the two halves
      // disagreeing. There is no value to clamp to that both would honour.
      sinon.stub(jwt, 'decode').returns({
        tokenType: 'oauth',
        client_id: 'svc-system:org1',
        iss: 'https://example.com',
      })
      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'the-person',
        orgId: 'org1',
        client_id: 'svc-system:org1',
        scope: 'kb:read',
        act: { sub: 'the-service-account' },
      })
      sinon.stub(Users, 'findOne').returns(
        createMockQuery({
          email: 'person@example.com',
          role: 'admin',
          kind: 'human',
        }),
      )

      const req = createMockRequest({ headers: { authorization: 'Bearer phsvc_delegated' } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError)
      expect(next.firstCall.args[0].message).to.contain('administrator')
    })

    it('refuses a delegated token once its service account is disabled', async () => {
      // The person named in the token is a colleague in good standing, so the
      // disabled-account check above passes. Checking the actor here is what
      // makes disabling a service account take effect at once, and closes the
      // race where an exchange inserts its token just after the revocation
      // sweep has run.
      sinon.stub(jwt, 'decode').returns({
        tokenType: 'oauth',
        client_id: 'svc-system:org1',
        iss: 'https://example.com',
      })
      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'the-person',
        orgId: 'org1',
        client_id: 'svc-system:org1',
        scope: 'kb:read',
        act: { sub: 'the-service-account' },
      })
      const users = sinon.stub(Users, 'findOne')
      users.onFirstCall().returns(
        createMockQuery({
          email: 'person@example.com',
          role: 'member',
          kind: 'human',
        }),
      )
      users.onSecondCall().returns(createMockQuery({ isDisabled: true }))

      const req = createMockRequest({ headers: { authorization: 'Bearer phsvc_delegated' } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError)
      expect(next.firstCall.args[0].message).to.contain('no longer active')
      // The lookup has to be the actor named in `act`, in this organisation,
      // and restricted to live service accounts — otherwise the stub above
      // would answer for any query at all and this would pass without the
      // check being right.
      expect(users.secondCall.args[0]).to.deep.equal({
        _id: { $eq: 'the-service-account' },
        orgId: { $eq: 'org1' },
        kind: 'service',
        isDeleted: false,
      })
    })

    it('refuses a delegated token whose service account has been deleted', async () => {
      sinon.stub(jwt, 'decode').returns({
        tokenType: 'oauth',
        client_id: 'svc-system:org1',
        iss: 'https://example.com',
      })
      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'the-person',
        orgId: 'org1',
        client_id: 'svc-system:org1',
        scope: 'kb:read',
        act: { sub: 'the-service-account' },
      })
      const users = sinon.stub(Users, 'findOne')
      users.onFirstCall().returns(
        createMockQuery({
          email: 'person@example.com',
          role: 'member',
          kind: 'human',
        }),
      )
      // The `kind: 'service'` and `isDeleted: false` clauses are part of the
      // query, so a deleted account simply is not found.
      users.onSecondCall().returns(createMockQuery(null))

      const req = createMockRequest({ headers: { authorization: 'Bearer phsvc_delegated' } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError)
      expect(next.firstCall.args[0].message).to.contain('no longer active')
      expect(users.secondCall.args[0]).to.deep.equal({
        _id: { $eq: 'the-service-account' },
        orgId: { $eq: 'org1' },
        kind: 'service',
        isDeleted: false,
      })
    })

    it('refuses a token minted for an identity the app no longer acts as', async () => {
      // Substituting the live identity would leave Node authorising as the
      // new one while the Python services, which read the claim rather than
      // the record, went on reading as the previous person's documents.
      sinon.stub(jwt, 'decode').returns({
        tokenType: 'oauth',
        client_id: 'client123',
        iss: 'https://example.com',
      })
      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'client123',
        orgId: 'org1',
        client_id: 'client123',
        scope: 'kb:read',
        createdBy: 'the-person-it-used-to-act-as',
        accountType: 'premium',
      })
      sinon.stub(OAuthApp, 'findOne').returns(
        createMockQuery({
          createdBy: 'the-person-it-used-to-act-as',
          tokenIdentityUserId: 'the-service-account',
        }),
      )

      const req = createMockRequest({ headers: { authorization: 'Bearer oauth-token' } })
      const next = createMockNext()

      await authMiddleware.authenticate(req, createMockResponse(), next)

      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError)
      expect(next.firstCall.args[0].message).to.contain('no longer acts as')
    })

    it('prefers the app token identity over its creator', async () => {
      sinon.stub(jwt, 'decode').returns({
        tokenType: 'oauth',
        client_id: 'client123',
        iss: 'https://example.com',
      })

      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'client123',
        orgId: 'org1',
        client_id: 'client123',
        scope: 'kb:read',
        // Minted after the application was pointed at the service account, so
        // the claim matches the identity it acts as now.
        createdBy: 'the-service-account',
        accountType: 'premium',
      })

      sinon.stub(OAuthApp, 'findOne').returns(
        createMockQuery({
          createdBy: 'the-person-who-made-it',
          tokenIdentityUserId: 'the-service-account',
        }),
      )
      sinon
        .stub(Users, 'findOne')
        .returns(createMockQuery({ email: 'svc@service.pipeshub.internal', kind: 'service' }))

      const req = createMockRequest({ headers: { authorization: 'Bearer oauth-token' } })
      const next = createMockNext()

      await authMiddleware.authenticate(req, createMockResponse(), next)

      expect(next.firstCall.args).to.have.length(0)
      expect(req.user.userId).to.equal('the-service-account')
      // A service account is never an admin, whatever the record says.
      expect(req.user.role).to.equal('member')
    })

    it('should resolve client_credentials via OAuthApp when createdBy absent', async () => {
      sinon.stub(jwt, 'decode').returns({
        tokenType: 'oauth',
        client_id: 'client123',
        iss: 'https://example.com',
      })

      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'client123',
        orgId: 'org1',
        client_id: 'client123',
        scope: 'kb:read',
        accountType: 'premium',
      })

      const appQuery = createMockQuery({ createdBy: 'db-owner-id' })
      sinon.stub(OAuthApp, 'findOne').returns(appQuery)

      const userQuery = createMockQuery({ email: 'o@example.com', fullName: 'O' })
      sinon.stub(Users, 'findOne').returns(userQuery)

      const req = createMockRequest({ headers: { authorization: 'Bearer oauth-token' } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.firstCall.args).to.have.length(0)
      expect(req.user.userId).to.equal('db-owner-id')
    })

    it('refuses a client_credentials token of an app no person created, instead of acting as nobody', async () => {
      sinon.stub(jwt, 'decode').returns({
        tokenType: 'oauth',
        client_id: 'client123',
        iss: 'https://example.com',
      })
      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'client123',
        orgId: 'org1',
        client_id: 'client123',
        scope: 'kb:read',
      })
      sinon.stub(OAuthApp, 'findOne').returns(createMockQuery({ createdBy: NO_APP_CREATOR }))
      const users = sinon.stub(Users, 'findOne').returns(createMockQuery({ email: 'o@example.com' }))

      const req = createMockRequest({ headers: { authorization: 'Bearer oauth-token' } })
      const next = createMockNext()
      await authMiddleware.authenticate(req, createMockResponse(), next)

      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError)
      expect(users.called).to.equal(false)
    })

    it('should throw when OAuth app missing for client_credentials without createdBy', async () => {
      sinon.stub(jwt, 'decode').returns({
        tokenType: 'oauth',
        client_id: 'client123',
        iss: 'https://example.com',
      })

      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'client123',
        orgId: 'org1',
        client_id: 'client123',
        scope: 'kb:read',
      })

      const appQuery = createMockQuery(null)
      sinon.stub(OAuthApp, 'findOne').returns(appQuery)

      const req = createMockRequest({ headers: { authorization: 'Bearer oauth-token' } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError)
      expect((next.firstCall.args[0] as UnauthorizedError).message).to.equal(
        'OAuth app not found or revoked',
      )
    })

    it('should pass the store error on, not a 401, when Org lookup fails for client_credentials missing accountType', async () => {
      sinon.stub(jwt, 'decode').returns({
        tokenType: 'oauth',
        client_id: 'client123',
        iss: 'https://example.com',
      })

      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'client123',
        orgId: 'org1',
        client_id: 'client123',
        scope: 'kb:read',
      })

      // The identity is read from the app record now, so it has to exist.
      sinon
        .stub(OAuthApp, 'findOne')
        .returns(createMockQuery({ createdBy: 'owner-id' }))
      const userQuery = createMockQuery({ email: 'user@test.com', fullName: 'User' })
      sinon.stub(Users, 'findOne').returns(userQuery)

      const orgQuery = createMockQuery(null)
      const storeError = new Error('Org DB failure')
      orgQuery.exec.rejects(storeError)
      // The first read asks whether the token's organisation still exists; the second looks up its account type.
      const orgRead = sinon.stub(Org, 'findOne')
      orgRead.onFirstCall().returns(createMockQuery({ _id: 'org1' }))
      orgRead.onSecondCall().returns(orgQuery)

      const req = createMockRequest({ headers: { authorization: 'Bearer oauth-token' } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.equal(storeError)
    })

    it('should use fullName from user DB when not in payload', async () => {
      sinon.stub(jwt, 'decode').returns({
        tokenType: 'oauth',
        client_id: 'client123',
        iss: 'https://example.com',
      })

      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'user1',
        orgId: 'org1',
        client_id: 'client123',
        scope: 'user:read',
        accountType: 'basic',
        // no fullName in payload
      })

      const userQuery = createMockQuery({ email: 'user@test.com', fullName: 'DB Name' })
      sinon.stub(Users, 'findOne').returns(userQuery)

      const req = createMockRequest({ headers: { authorization: 'Bearer oauth-token' } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(req.user.fullName).to.equal('DB Name')
    })

    it('should reject the request when Users.findOne fails during OAuth user lookup', async () => {
      sinon.stub(jwt, 'decode').returns({
        tokenType: 'oauth',
        client_id: 'client123',
        iss: 'https://example.com',
      })

      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'user1',
        orgId: 'org1',
        client_id: 'client123',
        scope: 'user:read',
        accountType: 'basic',
        fullName: 'Payload Name',
      })

      // Make Users.findOne throw an error
      const userQuery = createMockQuery(null)
      userQuery.exec.rejects(new Error('Users DB error'))
      sinon.stub(Users, 'findOne').returns(userQuery)

      const req = createMockRequest({ headers: { authorization: 'Bearer oauth-token' } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      // A lookup failure must fail closed, the same as any other auth
      // error — an OAuth/PAT token must not authenticate on a hunch that
      // the user still exists.
      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(Error)
      expect(error.message).to.equal('Users DB error')
    })

    it('should reject an OAuth/PAT token whose user has been deleted', async () => {
      sinon.stub(jwt, 'decode').returns({
        tokenType: 'oauth',
        client_id: 'client123',
        iss: 'https://example.com',
      })

      mockOAuthTokenService.verifyAccessToken.resolves({
        userId: 'user1',
        orgId: 'org1',
        client_id: 'client123',
        scope: 'user:read',
        accountType: 'basic',
        fullName: 'Payload Name',
      })

      // Users.findOne(..., isDeleted: false) finds nothing for a removed user
      const userQuery = createMockQuery(null)
      sinon.stub(Users, 'findOne').returns(userQuery)

      const req = createMockRequest({ headers: { authorization: 'Bearer oauth-token' } })
      const res = createMockResponse()
      const next = createMockNext()

      await authMiddleware.authenticate(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(UnauthorizedError)
      expect(error.message).to.equal('User not found, please login again')
    })

  })

  // -----------------------------------------------------------------------
  // scopedTokenValidator
  // -----------------------------------------------------------------------
  describe('scopedTokenValidator', () => {
    it('should call next() on valid scoped token', async () => {
      const decoded = { userId: 'user1', orgId: 'org1', iat: Math.floor(Date.now() / 1000), scopes: ['mail:send'] }
      tokenService.verifyScopedToken.resolves(decoded)

      const middleware = authMiddleware.scopedTokenValidator('mail:send')
      const req = createMockRequest({ headers: { authorization: 'Bearer scoped-token' } })
      const res = createMockResponse()
      const next = createMockNext()

      await middleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
      expect(req.tokenPayload).to.deep.equal(decoded)
    })

    it('passes an audience requirement to scoped token verification', async () => {
      const decoded = {
        orgId: 'org1',
        workerId: 'worker1',
        aud: 'pipeshub-agent-harness',
        scopes: ['agent-run:claim'],
      }
      tokenService.verifyScopedToken.resolves(decoded)
      const middleware = authMiddleware.scopedTokenValidator(
        'agent-run:claim',
        'pipeshub-agent-harness',
      )
      const req = createMockRequest({ headers: { authorization: 'Bearer scoped-token' } })
      const next = createMockNext()

      await middleware(req, createMockResponse(), next)

      expect(tokenService.verifyScopedToken.calledOnceWithExactly(
        'scoped-token',
        'agent-run:claim',
        'pipeshub-agent-harness',
      )).to.be.true
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })

    it('should call next with error when no token provided', async () => {
      const middleware = authMiddleware.scopedTokenValidator('mail:send')
      const req = createMockRequest()
      const res = createMockResponse()
      const next = createMockNext()

      await middleware(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(UnauthorizedError)
      expect(error.message).to.equal('No token provided')
    })

    it('should call next with error when scoped token verification fails', async () => {
      tokenService.verifyScopedToken.rejects(new UnauthorizedError('Invalid token'))

      const middleware = authMiddleware.scopedTokenValidator('mail:send')
      const req = createMockRequest({ headers: { authorization: 'Bearer bad-token' } })
      const res = createMockResponse()
      const next = createMockNext()

      await middleware(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(UnauthorizedError)
    })

    it('should reject password reset scoped token if password was changed after token iat', async () => {
      const tokenIat = Math.floor(Date.now() / 1000) - 3600 // 1 hour ago
      const decoded = {
        userId: 'user1',
        orgId: 'org1',
        iat: tokenIat,
        scopes: [TokenScopes.PASSWORD_RESET],
      }
      tokenService.verifyScopedToken.resolves(decoded)

      const activity = {
        activityType: 'PASSWORD CHANGED',
        createdAt: { getTime: () => Date.now() }, // now - after token
      }
      const mockQuery = createMockQuery(activity)
      sinon.stub(UserActivities, 'findOne').returns(mockQuery)

      const middleware = authMiddleware.scopedTokenValidator(TokenScopes.PASSWORD_RESET)
      const req = createMockRequest({ headers: { authorization: 'Bearer scoped-token' } })
      const res = createMockResponse()
      const next = createMockNext()

      await middleware(req, res, next)

      expect(next.calledOnce).to.be.true
      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(UnauthorizedError)
      expect(error.message).to.include('Password reset link expired')
    })

    it('says an email link was used, not a password link, when the address was changed since', async () => {
      tokenService.verifyScopedToken.resolves({
        userId: 'user1',
        orgId: 'org1',
        iat: Math.floor((Date.now() - 100000) / 1000),
        scopes: [TokenScopes.VALIDATE_EMAIL],
      })
      sinon.stub(UserActivities, 'findOne').returns(
        createMockQuery({ activityType: 'PASSWORD CHANGED', createdAt: new Date() }),
      )

      const next = createMockNext()
      await authMiddleware.scopedTokenValidator(TokenScopes.VALIDATE_EMAIL)(
        createMockRequest({ headers: { authorization: 'Bearer scoped-token' } }),
        createMockResponse(),
        next,
      )

      const error = next.firstCall.args[0]
      expect(error).to.be.instanceOf(UnauthorizedError)
      expect(error.message).to.include('This email link was already used or has expired')
      expect(error.message).not.to.match(/password/i)
    })

    it('should allow password reset token if no recent password change activity', async () => {
      const decoded = {
        userId: 'user1',
        orgId: 'org1',
        iat: Math.floor(Date.now() / 1000),
        scopes: [TokenScopes.PASSWORD_RESET],
      }
      tokenService.verifyScopedToken.resolves(decoded)

      const mockQuery = createMockQuery(null) // no activity
      sinon.stub(UserActivities, 'findOne').returns(mockQuery)
      stubResetLinkAccount({ _id: 'user1' })

      const middleware = authMiddleware.scopedTokenValidator(TokenScopes.PASSWORD_RESET)
      const req = createMockRequest({ headers: { authorization: 'Bearer scoped-token extra' } })
      const res = createMockResponse()
      const next = createMockNext()

      await middleware(req, res, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
      // Handlers identify the link by the token verified here, not the raw header.
      expect(req.verifiedToken).to.equal('scoped-token')
    })

    for (const [what, live, ended] of [
      ['the account is removed or purged', null, []],
      ['the account was removed after the link was issued (and restored since)', { _id: 'user1' }, [{ activityType: 'ACCOUNT DELETED', orgId: 'org1' }]],
    ] as const) {
      it(`rejects a password reset or invite link when ${what}`, async () => {
        tokenService.verifyScopedToken.resolves({
          userId: 'user1',
          orgId: 'org1',
          iat: Math.floor(Date.now() / 1000) - 60,
          scopes: [TokenScopes.PASSWORD_RESET],
        })
        sinon.stub(UserActivities, 'findOne').returns(createMockQuery(null))
        stubResetLinkAccount(live, [...ended])

        const middleware = authMiddleware.scopedTokenValidator(TokenScopes.PASSWORD_RESET)
        const req = createMockRequest({ headers: { authorization: 'Bearer scoped-token' } })
        const next = createMockNext()
        await middleware(req, createMockResponse(), next)

        expect(next.calledOnce).to.be.true
        const error = next.firstCall.args[0]
        expect(error).to.be.instanceOf(UnauthorizedError)
        expect(error.message).to.include('Password reset link expired')
      })
    }

    it('a sign-out since the link was issued does not void it', async () => {
      tokenService.verifyScopedToken.resolves({
        userId: 'user1',
        orgId: 'org1',
        iat: Math.floor(Date.now() / 1000) - 60,
        scopes: [TokenScopes.PASSWORD_RESET],
      })
      sinon.stub(UserActivities, 'findOne').returns(createMockQuery(null))
      stubResetLinkAccount({ _id: 'user1' }, [{ activityType: 'LOGOUT', orgId: 'org1' }])

      const middleware = authMiddleware.scopedTokenValidator(TokenScopes.PASSWORD_RESET)
      const next = createMockNext()
      await middleware(createMockRequest({ headers: { authorization: 'Bearer scoped-token' } }), createMockResponse(), next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })

    it('should not check password activity for non-password-reset scopes', async () => {
      const decoded = {
        userId: 'user1',
        orgId: 'org1',
        iat: Math.floor(Date.now() / 1000),
        scopes: ['mail:send'],
      }
      tokenService.verifyScopedToken.resolves(decoded)

      const findOneStub = sinon.stub(UserActivities, 'findOne')

      const middleware = authMiddleware.scopedTokenValidator('mail:send')
      const req = createMockRequest({ headers: { authorization: 'Bearer scoped-token' } })
      const res = createMockResponse()
      const next = createMockNext()

      await middleware(req, res, next)

      expect(findOneStub.called).to.be.false
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args).to.have.length(0)
    })

    it('should refuse (next(error), not a pass) if UserActivities lookup throws for PASSWORD_RESET scope', async () => {
      const decoded = {
        userId: 'user1',
        orgId: 'org1',
        iat: Math.floor(Date.now() / 1000),
        scopes: [TokenScopes.PASSWORD_RESET],
      }
      tokenService.verifyScopedToken.resolves(decoded)

      const mockQuery = createMockQuery(null)
      mockQuery.exec.rejects(new Error('DB error'))
      sinon.stub(UserActivities, 'findOne').returns(mockQuery)
      stubResetLinkAccount({ _id: 'user1' })

      const middleware = authMiddleware.scopedTokenValidator(TokenScopes.PASSWORD_RESET)
      const req = createMockRequest({ headers: { authorization: 'Bearer scoped-token' } })
      const res = createMockResponse()
      const next = createMockNext()

      await middleware(req, res, next)

      // A used reset link must not work while the password-change lookup fails.
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.be.instanceOf(Error)
    })
  })
})
