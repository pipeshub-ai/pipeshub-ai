import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import type { NextFunction, Response } from 'express'
import { ServiceTokenController } from '../../../../src/modules/oauth_provider/controller/service-token.controller'
import type { ServiceTokenService } from '../../../../src/modules/oauth_provider/services/service-token.service'
import type { ScopeValidatorService } from '../../../../src/modules/oauth_provider/services/scope.validator.service'
import type { AuthenticatedUserRequest } from '../../../../src/libs/middlewares/types'

/** Only the members this controller reaches for, each one a stub the test drives. */
interface ServiceTokenStubs {
  getAvailableScopes: sinon.SinonStub
  createToken: sinon.SinonStub
  listTokens: sinon.SinonStub
  revokeToken: sinon.SinonStub
  updateKnowledgeLimit: sinon.SinonStub
  findAccountToBrowseAs: sinon.SinonStub
}

interface ScopeValidatorStubs {
  getScopeDefinitions: sinon.SinonStub
}

interface ResponseStubs {
  json: sinon.SinonStub
  status: sinon.SinonStub
}

describe('ServiceTokenController', () => {
  let controller: ServiceTokenController
  let mockServiceTokens: ServiceTokenStubs
  let mockScopeValidator: ScopeValidatorStubs
  let mockReq: AuthenticatedUserRequest
  let mockRes: ResponseStubs
  let mockNext: sinon.SinonStub
  let findUnreachable: sinon.SinonStub

  beforeEach(() => {
    findUnreachable = sinon.stub().resolves([])
    mockServiceTokens = {
      getAvailableScopes: sinon.stub(),
      createToken: sinon.stub(),
      listTokens: sinon.stub(),
      revokeToken: sinon.stub(),
      updateKnowledgeLimit: sinon.stub(),
      findAccountToBrowseAs: sinon.stub(),
    }
    mockScopeValidator = { getScopeDefinitions: sinon.stub().returns([]) }
    controller = new ServiceTokenController(
      // The stubs stand in for the two services, carrying only the members the
      // controller calls; the cast is what keeps that partial shape honest
      // rather than widening either type to `any`.
      mockServiceTokens as unknown as ServiceTokenService,
      mockScopeValidator as unknown as ScopeValidatorService,
    )
    mockReq = {
      user: { orgId: 'org-1', userId: 'user-1' },
      query: {},
      params: {},
      body: {},
    } as unknown as AuthenticatedUserRequest
    mockRes = { json: sinon.stub(), status: sinon.stub().returnsThis() }
    mockNext = sinon.stub()
  })

  afterEach(() => sinon.restore())

  describe('listScopes', () => {
    it('describes each permission, rather than returning bare names', async () => {
      mockServiceTokens.getAvailableScopes.resolves(['kb:read', 'semantic:write'])
      const defs = [
        {
          name: 'kb:read',
          description: 'Read knowledge bases and records',
          category: 'Knowledge Base',
          requiresUserConsent: true,
        },
        {
          name: 'semantic:write',
          description: 'Execute semantic search queries',
          category: 'Semantic',
          requiresUserConsent: true,
        },
      ]
      mockScopeValidator.getScopeDefinitions.returns(defs)

      await controller.listScopes(
        mockReq,
        mockRes as unknown as Response,
        mockNext as unknown as NextFunction,
      )

      expect(mockRes.json.calledWith({ scopes: defs })).to.be.true
    })

    it('describes exactly the scopes a service token may hold, and no others', async () => {
      // The wording comes from the shared scope catalogue, so a permission
      // reads the same here as on the personal access token screen. What this
      // endpoint decides is which scopes are on offer.
      mockServiceTokens.getAvailableScopes.resolves(['kb:read', 'user:read'])

      await controller.listScopes(
        mockReq,
        mockRes as unknown as Response,
        mockNext as unknown as NextFunction,
      )

      expect(
        mockScopeValidator.getScopeDefinitions.calledOnceWithExactly([
          'kb:read',
          'user:read',
        ]),
      ).to.be.true
    })

    it('hands a failure to the error handler rather than answering', async () => {
      mockServiceTokens.getAvailableScopes.rejects(new Error('etcd unreachable'))

      await controller.listScopes(
        mockReq,
        mockRes as unknown as Response,
        mockNext as unknown as NextFunction,
      )

      expect(mockNext.calledOnce).to.be.true
      expect(mockRes.json.called).to.be.false
    })
  })

  describe('createToken', () => {
    const limit = { apps: ['3f1c2a4e-9b7d-4c1a-8e2f-5a6b7c8d9e0f'], recordGroups: [], records: [] }

    it('refuses a limit naming something the account cannot see, and mints nothing', async () => {
      mockServiceTokens.findAccountToBrowseAs.resolves('sa-1')
      findUnreachable.resolves([limit.apps[0]])
      mockReq.body = { serviceAccountId: 'sa-1', name: 'nightly', scopes: ['kb:read'], knowledgeLimit: limit }

      await controller.createToken(
        mockReq,
        mockRes as unknown as Response,
        mockNext as unknown as NextFunction,
        findUnreachable,
      )

      expect(findUnreachable.calledOnceWithExactly('sa-1', 'org-1', limit)).to.be.true
      expect(mockServiceTokens.createToken.called).to.be.false
      expect(mockNext.firstCall.args[0]).to.have.property('statusCode', 400)
    })

    it('mints a token whose limit the account can see', async () => {
      mockServiceTokens.findAccountToBrowseAs.resolves('sa-1')
      mockServiceTokens.createToken.resolves({ id: 't1' })
      mockReq.body = { serviceAccountId: 'sa-1', name: 'nightly', scopes: ['kb:read'], knowledgeLimit: limit }

      await controller.createToken(
        mockReq,
        mockRes as unknown as Response,
        mockNext as unknown as NextFunction,
        findUnreachable,
      )

      expect(mockServiceTokens.createToken.calledOnce).to.be.true
      expect(mockRes.status.calledWith(201)).to.be.true
    })

    it('does not check a token without a limit', async () => {
      mockServiceTokens.createToken.resolves({ id: 't1' })
      mockReq.body = { serviceAccountId: 'sa-1', name: 'nightly', scopes: ['kb:read'] }

      await controller.createToken(
        mockReq,
        mockRes as unknown as Response,
        mockNext as unknown as NextFunction,
        findUnreachable,
      )

      expect(findUnreachable.called).to.be.false
      expect(mockServiceTokens.createToken.calledOnce).to.be.true
    })
  })

  describe('updateKnowledgeLimit', () => {
    const limit = { apps: ['3f1c2a4e-9b7d-4c1a-8e2f-5a6b7c8d9e0f'], recordGroups: [], records: [] }

    it('changes the limit of the named token on the named account, and answers with the token', async () => {
      const token = { id: 't1', name: 'nightly', knowledgeLimit: limit }
      mockServiceTokens.updateKnowledgeLimit.resolves(token)
      mockReq.params = { tokenId: 't1' }
      mockReq.query = { serviceAccountId: 'sa-1' }
      mockReq.body = { knowledgeLimit: limit }

      await controller.updateKnowledgeLimit(
        mockReq,
        mockRes as unknown as Response,
        mockNext as unknown as NextFunction,
        findUnreachable,
      )

      expect(mockServiceTokens.updateKnowledgeLimit.firstCall.args.slice(0, 4)).to.deep.equal(['org-1', 'sa-1', 't1', limit])
      expect(mockRes.json.calledWith({ token })).to.be.true
    })

    it('passes null through, which lifts the limit', async () => {
      mockServiceTokens.updateKnowledgeLimit.resolves({ id: 't1' })
      mockReq.params = { tokenId: 't1' }
      mockReq.query = { serviceAccountId: 'sa-1' }
      mockReq.body = { knowledgeLimit: null }

      await controller.updateKnowledgeLimit(
        mockReq,
        mockRes as unknown as Response,
        mockNext as unknown as NextFunction,
        findUnreachable,
      )

      expect(mockServiceTokens.updateKnowledgeLimit.firstCall.args[3]).to.equal(null)
    })

    // The service finds the token first and only then runs the check it is
    // handed, so a token of another account is 404 whatever the limit names.
    const runsTheCheck = () =>
      mockServiceTokens.updateKnowledgeLimit.callsFake(
        async (_org: string, _sa: string, _token: string, given: unknown, assertAllowed: (id: string, l: unknown) => Promise<void>) => {
          await assertAllowed('sa-1', given)
          return { id: 't1' }
        },
      )

    it('hands the service a check of the limit as the account it found', async () => {
      runsTheCheck()
      mockReq.params = { tokenId: 't1' }
      mockReq.query = { serviceAccountId: 'sa-1' }
      mockReq.body = { knowledgeLimit: limit }

      await controller.updateKnowledgeLimit(
        mockReq,
        mockRes as unknown as Response,
        mockNext as unknown as NextFunction,
        findUnreachable,
      )

      expect(findUnreachable.calledOnceWithExactly('sa-1', 'org-1', limit)).to.be.true
      expect(mockServiceTokens.findAccountToBrowseAs.called).to.be.false
      expect(mockRes.json.calledWith({ token: { id: 't1' } })).to.be.true
    })

    it('refuses a limit naming something the account cannot see', async () => {
      runsTheCheck()
      findUnreachable.resolves([limit.apps[0]])
      mockReq.params = { tokenId: 't1' }
      mockReq.query = { serviceAccountId: 'sa-1' }
      mockReq.body = { knowledgeLimit: limit }

      await controller.updateKnowledgeLimit(
        mockReq,
        mockRes as unknown as Response,
        mockNext as unknown as NextFunction,
        findUnreachable,
      )

      expect(mockNext.firstCall.args[0]).to.have.property('statusCode', 400)
      expect(mockRes.json.called).to.be.false
    })

    it('does not check when the limit is lifted', async () => {
      mockServiceTokens.updateKnowledgeLimit.resolves({ id: 't1' })
      mockReq.params = { tokenId: 't1' }
      mockReq.query = { serviceAccountId: 'sa-1' }
      mockReq.body = { knowledgeLimit: null }

      await controller.updateKnowledgeLimit(
        mockReq,
        mockRes as unknown as Response,
        mockNext as unknown as NextFunction,
        findUnreachable,
      )

      expect(findUnreachable.called).to.be.false
      expect(mockServiceTokens.updateKnowledgeLimit.calledOnce).to.be.true
    })

    it('hands a refusal to the error handler rather than answering', async () => {
      mockServiceTokens.updateKnowledgeLimit.rejects(new Error('Service token not found'))
      mockReq.params = { tokenId: 't1' }
      mockReq.query = { serviceAccountId: 'sa-1' }
      mockReq.body = { knowledgeLimit: null }

      await controller.updateKnowledgeLimit(
        mockReq,
        mockRes as unknown as Response,
        mockNext as unknown as NextFunction,
        findUnreachable,
      )

      expect(mockNext.calledOnce).to.be.true
      expect(mockRes.json.called).to.be.false
    })
  })

  describe('browseKnowledgeHubAs', () => {
    const ACCOUNT = '507f1f77bcf86cd799439012'
    const browseRequest = (): AuthenticatedUserRequest =>
      ({
        user: { orgId: 'org-1', userId: 'admin-1' },
        headers: {
          authorization: 'Bearer admin-session-jwt',
          cookie: 'session=admin',
          'x-request-id': 'req-7',
        },
        query: { serviceAccountId: ACCOUNT, q: 'budget', limit: '20' },
        params: { parentType: 'app', parentId: 'kb-1' },
        body: {},
      }) as unknown as AuthenticatedUserRequest

    it("asks the knowledge hub with the account's own short-lived token and nothing of the administrator's", async () => {
      mockServiceTokens.findAccountToBrowseAs.resolves(ACCOUNT)
      const mint = sinon.stub().returns('browse-token')
      const forward = sinon.stub().resolves()
      const req = browseRequest()

      await controller.browseKnowledgeHubAs(req, mockRes as unknown as Response, mockNext as unknown as NextFunction, mint, forward)

      expect(mockServiceTokens.findAccountToBrowseAs.calledOnceWithExactly('org-1', ACCOUNT)).to.equal(true)
      expect(mint.calledOnceWithExactly(ACCOUNT, 'org-1')).to.equal(true)
      const forwarded = forward.firstCall.args[0] as AuthenticatedUserRequest
      // The administrator's bearer token and cookies are not passed on.
      expect(forwarded.headers).to.deep.equal({ authorization: 'Bearer browse-token', 'x-request-id': 'req-7' })
      // The browse query passes through; the account it names does not.
      expect(forwarded.query).to.deep.equal({ q: 'budget', limit: '20' })
      expect(forwarded.params).to.deep.equal({ parentType: 'app', parentId: 'kb-1' })
      // The request it came from is left as it was.
      expect(req.headers.authorization).to.equal('Bearer admin-session-jwt')
      expect(mockNext.called).to.equal(false)
    })

    it('mints nothing and forwards nothing for an account that is not found', async () => {
      const notFound = new Error('Service account not found')
      mockServiceTokens.findAccountToBrowseAs.rejects(notFound)
      const mint = sinon.stub()
      const forward = sinon.stub()

      await controller.browseKnowledgeHubAs(browseRequest(), mockRes as unknown as Response, mockNext as unknown as NextFunction, mint, forward)

      expect(mint.called).to.equal(false)
      expect(forward.called).to.equal(false)
      expect(mockNext.calledOnceWithExactly(notFound)).to.equal(true)
    })
  })
})
