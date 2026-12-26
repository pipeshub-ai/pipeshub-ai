import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { PatController } from '../../../../src/modules/oauth_provider/controller/pat.controller'
import { useTelemetryPlugin } from '../../../helpers/telemetry-plugin'
import { eventBuffer } from '../../../../src/plugins/telemetry/event-buffer'
import { metricsBackend } from '../../../../src/plugins/telemetry/metrics-backend'
import { makeOrgContext, runWithOrgContext } from '../../../../src/libs/context/orgContext'
import { captureLogRecords, inRequestContext, newRequestId, recordsOf } from '../../../helpers/log-capture'
import * as userAdminService from '../../../../src/modules/user_management/services/user-admin.service'

describe('PatController', () => {
  useTelemetryPlugin()

  let controller: PatController
  let mockPatService: any
  let mockScopeValidatorService: any
  let mockReq: any
  let mockRes: any
  let mockNext: any

  beforeEach(() => {
    mockPatService = {
      createToken: sinon.stub(),
      listTokens: sinon.stub(),
      revokeToken: sinon.stub(),
      getAllowedScopes: sinon.stub(),
      listAllTokens: sinon.stub(),
      adminRevokeToken: sinon.stub(),
    }
    mockScopeValidatorService = {
      getScopeDefinitions: sinon.stub().returns([]),
    }
    controller = new PatController(mockPatService, mockScopeValidatorService)
    mockReq = {
      user: { orgId: 'org-1', userId: 'user-1', fullName: 'Test User' },
      query: {},
      params: {},
      body: {},
      headers: {},
    }
    mockRes = { json: sinon.stub(), status: sinon.stub().returnsThis() }
    mockNext = sinon.stub()
    sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(false)
  })

  afterEach(() => {
    sinon.restore()
  })

  describe('createToken', () => {
    it('creates a token and returns 201, forwarding fullName from req.user', async () => {
      const token = { id: 'tok-1', name: 'my token', scopes: [], createdAt: new Date(), expiresAt: new Date(), accessToken: 'raw' }
      mockPatService.createToken.resolves(token)
      mockReq.body = { name: 'my token' }

      await controller.createToken(mockReq, mockRes, mockNext)

      expect(mockPatService.createToken.firstCall.args).to.deep.equal([
        'org-1',
        'user-1',
        'Test User',
        { name: 'my token' },
      ])
      expect(mockRes.status.calledWith(201)).to.be.true
      expect(mockRes.json.calledWith({ message: 'Personal access token created successfully', token })).to.be.true
    })

    it('calls next on service error', async () => {
      mockPatService.createToken.rejects(new Error('fail'))
      await controller.createToken(mockReq, mockRes, mockNext)
      expect(mockNext.calledOnce).to.be.true
    })

    it('records a pat_created activation event without the token itself', async () => {
      eventBuffer.drain()
      const token = { id: 'tok-1', name: 'agent', scopes: ['semantic:write', 'kb:read'], createdAt: new Date(), expiresAt: new Date(), accessToken: 'raw-secret' }
      mockPatService.createToken.resolves(token)
      mockReq.user.email = 'dev@example.com'
      mockReq.body = { name: 'agent', scopes: token.scopes, expiryDays: 30 }

      await controller.createToken(mockReq, mockRes, mockNext)

      const events = eventBuffer.drain()
      expect(events).to.have.length(1)
      expect(events[0]!.event).to.equal('pat_created')
      expect(events[0]!.props).to.deep.equal({
        orgId: 'org-1',
        userId: 'user-1',
        domain: 'example.com',
        scope_count: 2,
        expiry_days: 30,
      })
      expect(JSON.stringify(events[0])).to.not.include('raw-secret')
      expect(JSON.stringify(events[0])).to.not.include('dev@example.com')
    })

    it('tags pat_created with the client and channel that asked for it', async () => {
      eventBuffer.drain()
      mockPatService.createToken.resolves({ id: 'tok-1', name: 'cli', scopes: ['kb:read'], createdAt: new Date(), expiresAt: new Date() })
      mockReq.headers = { 'user-agent': 'pipeshub-cli/4.7.0 node/22', 'x-pipeshub-channel': 'pipeshub-cli' }
      mockReq.body = { name: 'cli', scopes: ['kb:read'] }

      await controller.createToken(mockReq, mockRes, mockNext)

      const [event] = eventBuffer.drain()
      expect(event!.props).to.include({ user_agent: 'pipeshub-cli/4.7.0', channel: 'pipeshub-cli' })
    })

    it('records the default lifetime when the request omits expiryDays', async () => {
      eventBuffer.drain()
      mockPatService.createToken.resolves({ id: 't', name: 'n', scopes: [], createdAt: new Date(), expiresAt: new Date(), accessToken: 'x' })
      mockReq.body = { name: 'n' }

      await controller.createToken(mockReq, mockRes, mockNext)

      expect(eventBuffer.drain()[0]!.props!.expiry_days).to.equal(30)
    })

    it('counts the token on the Grafana activity counter with org and domain only', async () => {
      mockPatService.createToken.resolves({ id: 't', name: 'n', scopes: [], createdAt: new Date(), expiresAt: new Date(), accessToken: 'x' })
      mockReq.user = { orgId: 'org-pat-metric', userId: 'user-1', email: 'dev@pat-metric.example' }
      mockReq.body = { name: 'n' }

      await controller.createToken(mockReq, mockRes, mockNext)

      const text = await metricsBackend.serialize()
      const line = text.split('\n').find((l) => l.includes('activity="pat_created"') && l.includes('org="org-pat-metric"'))
      expect(line).to.include('domain="pat-metric.example"')
      expect(text).to.not.include('dev@pat-metric.example')
    })
  })

  describe('listTokens', () => {
    it('returns the user\'s tokens', async () => {
      const tokens = [{ id: 'tok-1', name: 't', scopes: [], createdAt: new Date(), expiresAt: new Date() }]
      mockPatService.listTokens.resolves(tokens)

      await controller.listTokens(mockReq, mockRes, mockNext)

      expect(mockPatService.listTokens.calledWith('org-1', 'user-1')).to.be.true
      expect(mockRes.json.calledWith({ tokens })).to.be.true
    })

    it('calls next on service error', async () => {
      mockPatService.listTokens.rejects(new Error('fail'))
      await controller.listTokens(mockReq, mockRes, mockNext)
      expect(mockNext.calledOnce).to.be.true
    })
  })

  describe('revokeToken', () => {
    it('revokes the token by id, forwarding an optional reason', async () => {
      mockPatService.revokeToken.resolves()
      mockReq.params = { tokenId: 'tok-1' }
      mockReq.body = { reason: 'rotated' }

      await controller.revokeToken(mockReq, mockRes, mockNext)

      expect(mockPatService.revokeToken.calledWith('org-1', 'user-1', 'tok-1', 'rotated')).to.be.true
      expect(mockRes.json.calledWith({ message: 'Personal access token revoked successfully' })).to.be.true
    })

    it('passes undefined reason when body has none', async () => {
      mockPatService.revokeToken.resolves()
      mockReq.params = { tokenId: 'tok-1' }

      await controller.revokeToken(mockReq, mockRes, mockNext)

      expect(mockPatService.revokeToken.calledWith('org-1', 'user-1', 'tok-1', undefined)).to.be.true
    })

    it('calls next on service error (e.g. NotFoundError)', async () => {
      mockPatService.revokeToken.rejects(new Error('not found'))
      mockReq.params = { tokenId: 'tok-1' }
      await controller.revokeToken(mockReq, mockRes, mockNext)
      expect(mockNext.calledOnce).to.be.true
    })

    it('records a pat_revoked event with ids only, and none when the revoke fails', async () => {
      eventBuffer.drain()
      mockReq.user.email = 'dev@example.com'
      mockReq.params = { tokenId: 'tok-1' }
      mockPatService.revokeToken.resolves()
      await controller.revokeToken(mockReq, mockRes, mockNext)
      mockPatService.adminRevokeToken.resolves()
      await controller.adminRevokeToken(mockReq, mockRes, mockNext)
      mockPatService.revokeToken.rejects(new Error('not found'))
      await controller.revokeToken(mockReq, mockRes, mockNext)

      const events = eventBuffer.drain()
      expect(events.map((e) => [e.event, e.props])).to.deep.equal([
        ['pat_revoked', { orgId: 'org-1', userId: 'user-1', by_admin: false }],
        ['pat_revoked', { orgId: 'org-1', userId: 'user-1', by_admin: true }],
      ])
      expect(JSON.stringify(events)).not.to.match(/@|tok-1/)
    })
  })

  describe('updateKnowledgeLimit', () => {
    const inOrg = <T>(fn: () => T): T =>
      runWithOrgContext(makeOrgContext({ orgId: 'org-1', userId: 'user-1', kind: 'user', source: 'jwt' }), fn)
    const limit = {
      apps: ['3f1c2a4e-9b7d-4c1a-8e2f-5a6b7c8d9e0f'],
      recordGroups: [],
      records: [],
    }

    it("changes what the caller's own token may see and returns the token", async () => {
      const token = { id: 'tok-1', name: 'ci', scopes: ['kb:read'], knowledgeLimit: limit }
      mockPatService.updateKnowledgeLimit = sinon.stub().resolves(token)
      mockReq.params = { tokenId: 'tok-1' }
      mockReq.body = { knowledgeLimit: limit }

      // The org comes from the bound request context, not from req.user.
      mockReq.user.orgId = 'org-from-the-token-claims'
      await inOrg(() => controller.updateKnowledgeLimit(mockReq, mockRes, mockNext))

      expect(mockPatService.updateKnowledgeLimit.calledWith('org-1', 'user-1', 'tok-1', limit)).to.be.true
      expect(mockRes.json.calledWith({ token })).to.be.true
    })

    it('passes null through so the token sees everything its owner can', async () => {
      mockPatService.updateKnowledgeLimit = sinon.stub().resolves({ id: 'tok-1' })
      mockReq.params = { tokenId: 'tok-1' }
      mockReq.body = { knowledgeLimit: null }

      await inOrg(() => controller.updateKnowledgeLimit(mockReq, mockRes, mockNext))

      expect(mockPatService.updateKnowledgeLimit.firstCall.args[3]).to.equal(null)
    })

    it('records a pat_access_changed event that counts items without naming them', async () => {
      eventBuffer.drain()
      mockPatService.updateKnowledgeLimit = sinon.stub().resolves({ id: 'tok-1', knowledgeLimit: limit })
      mockReq.user.email = 'dev@example.com'
      mockReq.params = { tokenId: 'tok-1' }
      mockReq.body = { knowledgeLimit: limit }

      await inOrg(() => controller.updateKnowledgeLimit(mockReq, mockRes, mockNext))

      const events = eventBuffer.drain()
      expect(events).to.have.length(1)
      expect(events[0].event).to.equal('pat_access_changed')
      expect(events[0].props).to.deep.equal({
        orgId: 'org-1',
        userId: 'user-1',
        domain: 'example.com',
        limited: true,
        item_count: 1,
      })
      expect(JSON.stringify(events[0])).to.not.include(limit.apps[0])
    })

    it('records lifting the limit as not limited', async () => {
      eventBuffer.drain()
      mockPatService.updateKnowledgeLimit = sinon.stub().resolves({ id: 'tok-1' })
      mockReq.params = { tokenId: 'tok-1' }
      mockReq.body = { knowledgeLimit: null }

      await inOrg(() => controller.updateKnowledgeLimit(mockReq, mockRes, mockNext))

      const [event] = eventBuffer.drain()
      expect(event.props).to.include({ limited: false, item_count: 0 })
    })

    it('records nothing when the change fails', async () => {
      eventBuffer.drain()
      mockPatService.updateKnowledgeLimit = sinon.stub().rejects(new Error('not found'))
      mockReq.params = { tokenId: 'tok-1' }
      mockReq.body = { knowledgeLimit: null }

      await inOrg(() => controller.updateKnowledgeLimit(mockReq, mockRes, mockNext))

      expect(eventBuffer.drain()).to.have.length(0)
    })

    it('calls next on service error (e.g. NotFoundError)', async () => {
      mockPatService.updateKnowledgeLimit = sinon.stub().rejects(new Error('not found'))
      mockReq.params = { tokenId: 'tok-1' }
      mockReq.body = { knowledgeLimit: null }
      await inOrg(() => controller.updateKnowledgeLimit(mockReq, mockRes, mockNext))
      expect(mockNext.calledOnce).to.be.true
    })
  })

  describe('listScopes', () => {
    const listScopes = () =>
      runWithOrgContext(
        makeOrgContext({ orgId: 'org-1', userId: 'user-1', kind: 'user', source: 'jwt' }),
        () => controller.listScopes(mockReq, mockRes, mockNext),
      )

    it("returns scope definitions for a member's allowed set, without offline_access", async () => {
      mockPatService.getAllowedScopes.resolves(['openid', 'offline_access', 'kb:read'])
      const defs = [{ name: 'kb:read', description: 'd', category: 'c', requiresUserConsent: true }]
      mockScopeValidatorService.getScopeDefinitions.returns(defs)

      await listScopes()

      expect((userAdminService.isUserOrgAdmin as sinon.SinonStub).calledWith('user-1', 'org-1')).to.be.true
      expect(mockPatService.getAllowedScopes.calledOnceWith(false)).to.be.true
      expect(mockScopeValidatorService.getScopeDefinitions.calledWith(['openid', 'kb:read'])).to.be.true
      expect(mockRes.json.calledWith({ scopes: defs })).to.be.true
    })

    it("asks for an org admin's set when the stored role is admin", async () => {
      ;(userAdminService.isUserOrgAdmin as sinon.SinonStub).resolves(true)
      mockPatService.getAllowedScopes.resolves(['org:admin'])

      await listScopes()

      expect(mockPatService.getAllowedScopes.calledOnceWith(true)).to.be.true
      expect(mockScopeValidatorService.getScopeDefinitions.calledWith(['org:admin'])).to.be.true
    })

    it('calls next on service error', async () => {
      mockPatService.getAllowedScopes.rejects(new Error('fail'))
      await listScopes()
      expect(mockNext.calledOnce).to.be.true
    })
  })

  describe('adminListTokens', () => {
    it('returns every token in the org as a paginated response', async () => {
      const result = {
        data: [
          { id: 'tok-1', name: 't', scopes: [], createdAt: new Date(), expiresAt: new Date(), userId: 'user-2', ownerDeleted: false },
        ],
        pagination: { page: 1, limit: 100, total: 1, totalPages: 1 },
      }
      mockPatService.listAllTokens.resolves(result)

      await controller.adminListTokens(mockReq, mockRes, mockNext)

      expect(mockPatService.listAllTokens.calledWith('org-1', undefined, undefined)).to.be.true
      expect(mockRes.json.calledWith(result)).to.be.true
    })

    it('parses page/limit from the query string', async () => {
      mockPatService.listAllTokens.resolves({ data: [], pagination: { page: 2, limit: 25, total: 0, totalPages: 0 } })
      mockReq.query = { page: '2', limit: '25' }

      await controller.adminListTokens(mockReq, mockRes, mockNext)

      expect(mockPatService.listAllTokens.calledWith('org-1', 2, 25)).to.be.true
    })

    it('calls next on service error', async () => {
      mockPatService.listAllTokens.rejects(new Error('fail'))
      await controller.adminListTokens(mockReq, mockRes, mockNext)
      expect(mockNext.calledOnce).to.be.true
    })
  })

  describe('adminRevokeToken', () => {
    it('revokes any user\'s token by id, forwarding an optional reason', async () => {
      mockPatService.adminRevokeToken.resolves()
      mockReq.params = { tokenId: 'tok-1' }
      mockReq.body = { reason: 'departed employee' }

      await controller.adminRevokeToken(mockReq, mockRes, mockNext)

      expect(mockPatService.adminRevokeToken.calledWith('org-1', 'user-1', 'tok-1', 'departed employee')).to.be.true
      expect(mockRes.json.calledWith({ message: 'Personal access token revoked successfully' })).to.be.true
    })

    it('calls next on service error (e.g. NotFoundError)', async () => {
      mockPatService.adminRevokeToken.rejects(new Error('not found'))
      mockReq.params = { tokenId: 'tok-1' }
      await controller.adminRevokeToken(mockReq, mockRes, mockNext)
      expect(mockNext.calledOnce).to.be.true
    })
  })

  // PatService logs each change once, next to the write; the controller adds no twin (nor the token's name).
  describe('a change that succeeds', () => {
    const changes: Array<[string, () => Promise<void>]> = [
      ['createToken', () => controller.createToken(mockReq, mockRes, mockNext)],
      ['revokeToken', () => controller.revokeToken(mockReq, mockRes, mockNext)],
      ['adminRevokeToken', () => controller.adminRevokeToken(mockReq, mockRes, mockNext)],
    ]
    for (const [name, run] of changes) {
      it(`${name} writes no log line of its own`, async () => {
        mockPatService.createToken.resolves({ id: 'tok-1', name: 'n5a7-pat-label', scopes: [], accessToken: 'raw' })
        mockPatService.revokeToken.resolves()
        mockPatService.adminRevokeToken.resolves()
        mockReq.params = { tokenId: 'tok-1' }
        mockReq.body = { name: 'n5a7-pat-label' }
        const records = captureLogRecords()
        const id = newRequestId('pat')

        await inRequestContext(id, run)

        expect(mockNext.called).to.be.false
        expect(mockRes.json.calledOnce).to.be.true
        expect(recordsOf(records, id)).to.deep.equal([])
      })
    }
  })
})
