import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import jwt from 'jsonwebtoken'
import { makeOrgContext, runWithOrgContext } from '../../../../src/libs/context/orgContext'
import { OAuthProviderController } from '../../../../src/modules/oauth_provider/controller/oauth.provider.controller'
import {
  ClientMetadataUnavailableError,
  setClientImageGetter,
} from '../../../../src/modules/oauth_provider/services/client_metadata_document'
import { clearClientLogoCache } from '../../../../src/modules/oauth_provider/services/client-logo'
import { ClientAssertionReplayStoreError } from '../../../../src/modules/oauth_provider/services/client_assertion'
import { NotFoundError } from '../../../../src/libs/errors/http.errors'
import {
  InvalidClientError,
  InvalidScopeError,
  AccessDeniedError,
} from '../../../../src/libs/errors/oauth.errors'
import { Users } from '../../../../src/modules/user_management/schema/users.schema'
import { Org } from '../../../../src/modules/user_management/schema/org.schema'
import { ScopeValidatorService } from '../../../../src/modules/oauth_provider/services/scope.validator.service'
import type { z } from 'zod'
import type { authorizeConsentSchema } from '../../../../src/modules/oauth_provider/validators/oauth.validators'
import type { TokenRequest } from '../../../../src/modules/oauth_provider/types/oauth.types'
import { useTelemetryPlugin } from '../../../helpers/telemetry-plugin'
import { eventBuffer } from '../../../../src/plugins/telemetry/event-buffer'
import { setIdentityLookup, type IdentityLookup } from '../../../../src/libs/repositories/identity-lookup'
import { getCurrentOrgId } from '../../../../src/libs/context/orgContext'

type ConsentRequest = Parameters<OAuthProviderController['authorizeConsent']>[0]
type TokenHttpRequest = Parameters<OAuthProviderController['token']>[0]

// Express types `body` as any, so the body is typed separately to keep the fixture checked.
function consentRequest(body: z.infer<typeof authorizeConsentSchema>['body']): ConsentRequest {
  const req: Pick<ConsentRequest, 'body' | 'user'> = {
    body,
    user: { userId: 'u1', orgId: 'o1', email: 'u1@example.com' },
  }
  return req as ConsentRequest
}

// The session middleware binds the signed-in person's org before these handlers run.
function asCaller<T>(req: { user?: { orgId?: string; userId?: string } }, fn: () => T): T {
  const orgId = req.user?.orgId
  if (!orgId) return fn()
  return runWithOrgContext(makeOrgContext({ orgId, userId: req.user?.userId ?? null, kind: 'user', source: 'test' }), fn)
}

function tokenRequest(body: TokenRequest): TokenHttpRequest {
  const req: Pick<TokenHttpRequest, 'body' | 'headers'> = { body, headers: {} }
  return req as TokenHttpRequest
}

function stubOrgLookup(org: unknown) {
  const chainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(org) }
  return sinon.stub(Org, 'findOne').returns(chainable as any)
}

import {
  CLIENT_CREDENTIALS_TOKEN_WITH_LIMIT_MESSAGE,
  CLIENT_CREDENTIALS_UNREADABLE_LIMIT_MESSAGE,
  clientCredentialsKnowledgeLimitDefault,
  setClientCredentialsKnowledgeLimit,
} from '../../../../src/modules/oauth_provider/services/client-credentials-knowledge-limit'
const basic = (clientId: string, secret: string): string =>
  `Basic ${Buffer.from(`${clientId}:${secret}`).toString('base64')}`

describe('OAuthProviderController', () => {
  useTelemetryPlugin()

  let controller: OAuthProviderController
  let mockLogger: any
  let mockOAuthAppService: any
  let mockOAuthTokenService: any
  let mockAuthCodeService: any
  let mockScopeValidatorService: any
  let mockOAuthDeviceService: any
  let mockRes: any
  let mockNext: any

  // Client resolution goes through the DCR service; for a registered client id it is the app lookup.
  const passThroughDcr = (): any => ({
    register: sinon.stub(),
    authenticateMetadataClient: sinon.stub().resolves(),
    resolveAuthorizeClient: async (id: string) => {
      const app = await mockOAuthAppService.getAppByClientId(id)
      return { app, store: async () => app }
    },
  })

  beforeEach(() => {
    mockLogger = { info: sinon.stub(), warn: sinon.stub(), error: sinon.stub(), debug: sinon.stub() }
    mockOAuthAppService = {
      getAppByClientId: sinon.stub(),
      validateRedirectUriForApp: sinon.stub(),
      verifyClientCredentials: sinon.stub(),
      isGrantTypeAllowed: sinon.stub(),
      workspaceSwitchDetails: sinon.stub().resolves(null),
    }
    mockOAuthTokenService = {
      audienceFor: sinon.stub().returns(undefined),
      generateTokens: sinon.stub(),
      revokeToken: sinon.stub(),
      revokeAgentToken: sinon.stub().resolves(false),
      introspectToken: sinon.stub(),
      refreshTokens: sinon.stub(),
    }
    mockAuthCodeService = {
      generateCode: sinon.stub(),
      exchangeCode: sinon.stub(),
      wasReplayed: sinon.stub().resolves(false),
    }
    mockScopeValidatorService = {
      parseScopes: sinon.stub().returns(['org:read']),
      validateScopesForApp: sinon.stub(),
      resolveGrantedScopes: sinon.stub().returns({ granted: ['org:read'], notGranted: [] }),
      getScopeDefinitions: sinon.stub().returns([{ name: 'org:read', description: 'Read org', category: 'Organization' }]),
      getGrantedScopes: sinon.stub().callsFake((requested: string[], allowed: string[]) =>
        new ScopeValidatorService().getGrantedScopes(requested, allowed),
      ),
    }
    mockOAuthDeviceService = {
      poll: sinon.stub(),
      createAuthorization: sinon.stub(),
      getConsentData: sinon.stub(),
      approve: sinon.stub(),
      allowedScopesOf: sinon.stub().callsFake((a: any) => a.allowedScopes),
    }
    controller = new OAuthProviderController(
      mockLogger,
      mockOAuthAppService,
      mockOAuthTokenService,
      mockAuthCodeService,
      mockScopeValidatorService,
      passThroughDcr(),
      mockOAuthDeviceService,
    )
    mockRes = {
      json: sinon.stub(),
      status: sinon.stub().returnsThis(),
      setHeader: sinon.stub(),
      send: sinon.stub(),
    }
    mockNext = sinon.stub()
  })

  afterEach(() => { sinon.restore() })

  describe('authorize', () => {
    it('should return 400 for invalid client_id', async () => {
      mockOAuthAppService.getAppByClientId.rejects(new InvalidClientError('bad client'))
      const req = {
        query: { client_id: 'bad', redirect_uri: 'https://example.com/cb', scope: 'org:read' },
        user: { userId: 'u1', orgId: 'o1', email: 'u@e.com' },
      } as any

      await asCaller(req, () => controller.authorize(req, mockRes, mockNext))
      expect(mockRes.status.calledWith(400)).to.be.true
    })

    it('should return consent data for valid request', async () => {
      stubOrgLookup({ registeredName: 'Acme Inc.' })
      const mockApp = { orgId: 'o1',
        name: 'App', description: 'Desc', allowedScopes: ['org:read'],
        isConfidential: true, logoUrl: null, homepageUrl: null, privacyPolicyUrl: null,
        createdBy: { toString: () => 'u1' },
      }
      mockOAuthAppService.getAppByClientId.resolves(mockApp)
      const req = {
        query: {
          client_id: 'cid', redirect_uri: 'https://example.com/cb',
          scope: 'org:read', state: 'state1',
        },
        user: { userId: 'u1', orgId: 'o1', email: 'u@e.com', fullName: 'Test User' },
      } as any

      await asCaller(req, () => controller.authorize(req, mockRes, mockNext))
      expect(mockRes.json.calledOnce).to.be.true
      const response = mockRes.json.firstCall.args[0]
      expect(response.requiresConsent).to.be.true
      expect(response.consentData.workspace).to.deep.equal({ name: 'Acme Inc.' })
    })

    it('says who registered an app that was not dynamically registered', async () => {
      stubOrgLookup(null)
      const creatorId = '507f1f77bcf86cd799439013'
      const usersFind = sinon.stub(Users, 'find').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({
            exec: sinon.stub().resolves([{ _id: creatorId, fullName: 'Mallory', email: 'mallory@example.com' }]),
          }),
        }),
      } as any)
      mockOAuthAppService.getAppByClientId.resolves({
        orgId: '507f1f77bcf86cd799439012', name: 'Payroll', allowedScopes: ['org:read'], isConfidential: true, createdBy: creatorId,
      })
      const req = {
        query: { client_id: 'cid', redirect_uri: 'https://example.com/cb', scope: 'org:read', state: 's' },
        user: { userId: 'u1', orgId: '507f1f77bcf86cd799439012', email: 'u@e.com' },
      } as any

      await asCaller(req, () => controller.authorize(req, mockRes, mockNext))

      expect(mockRes.json.firstCall.args[0].consentData.app.registeredBy).to.equal('Mallory')
      // Looked up in the signed-in person's org.
      const filter = usersFind.firstCall.args[0] as unknown as Record<string, unknown>
      expect(String(filter.orgId)).to.equal('507f1f77bcf86cd799439012')
    })

    it('names no registrant for a dynamically registered app', async () => {
      stubOrgLookup(null)
      const usersFind = sinon.stub(Users, 'find')
      mockOAuthAppService.getAppByClientId.resolves({
        orgId: 'o1', isDynamic: true, name: 'Agent', allowedScopes: ['org:read'], isConfidential: true,
        createdBy: '507f1f77bcf86cd799439013',
      })
      const req = {
        query: { client_id: 'cid', redirect_uri: 'https://example.com/cb', scope: 'org:read', state: 's' },
        user: { userId: 'u1', orgId: 'o1', email: 'u@e.com' },
      } as any

      await asCaller(req, () => controller.authorize(req, mockRes, mockNext))

      expect(mockRes.json.firstCall.args[0].consentData.app).to.not.have.property('registeredBy')
      expect(usersFind.called).to.equal(false)
    })

    it('answers an app of another workspace exactly as an unknown client_id', async () => {
      mockOAuthAppService.getAppByClientId.resolves({ orgId: 'other-org', name: 'App', allowedScopes: ['org:read'] })
      const req = {
        query: { client_id: 'cid', redirect_uri: 'https://example.com/cb', scope: 'org:read', state: 'state1' },
        user: { userId: 'u1', orgId: 'o1', email: 'u@e.com' },
      } as any

      await asCaller(req, () => controller.authorize(req, mockRes, mockNext))
      expect(mockRes.status.calledWith(400)).to.be.true
      expect(mockRes.json.firstCall.args[0]).to.deep.equal({ error: 'invalid_client', error_description: 'Invalid client_id' })
    })

    it('names the owning workspace only when the build says the caller may switch to it', async () => {
      mockOAuthAppService.getAppByClientId.resolves({ orgId: 'other-org', name: 'App', allowedScopes: ['org:read'] })
      mockOAuthAppService.workspaceSwitchDetails.resolves({ org_id: 'other-org' })
      const req = {
        query: { client_id: 'cid', redirect_uri: 'https://example.com/cb', scope: 'org:read', state: 'state1' },
        user: { userId: 'u1', orgId: 'o1', email: 'u@e.com' },
      } as any

      await asCaller(req, () => controller.authorize(req, mockRes, mockNext))
      expect(mockOAuthAppService.workspaceSwitchDetails.calledOnceWith('cid', req.user)).to.be.true
      expect(mockRes.status.calledWith(403)).to.be.true
      expect(mockRes.json.firstCall.args[0]).to.include({ error: 'access_denied', org_id: 'other-org' })
      expect(mockRes.json.firstCall.args[0].requiresConsent).to.be.undefined
    })

    it('should return consent data for a dynamic app from another workspace', async () => {
      stubOrgLookup({ registeredName: 'Acme Inc.' })
      mockOAuthAppService.getAppByClientId.resolves({
        orgId: 'other-org', isDynamic: true, isConfidential: true, name: 'App', allowedScopes: ['org:read'],
      })
      const req = {
        query: { client_id: 'cid', redirect_uri: 'https://example.com/cb', scope: 'org:read', state: 'state1' },
        user: { userId: 'u1', orgId: 'o1', email: 'u@e.com' },
      } as any

      await asCaller(req, () => controller.authorize(req, mockRes, mockNext))
      expect(mockRes.json.firstCall.args[0].requiresConsent).to.be.true
    })

    it('asks consent only for allowed scopes and lists the rest as not granted', async () => {
      stubOrgLookup(null)
      const realController = new OAuthProviderController(
        mockLogger,
        mockOAuthAppService,
        mockOAuthTokenService,
        mockAuthCodeService,
        new ScopeValidatorService(),
        passThroughDcr(),
      )
      mockOAuthAppService.getAppByClientId.resolves({
        orgId: 'o1', name: 'App', allowedScopes: ['kb:read', 'conversation:chat'],
        isConfidential: true, createdBy: { toString: () => 'u1' },
      })
      const req = {
        query: {
          client_id: 'cid', redirect_uri: 'https://example.com/cb',
          scope: 'openid offline_access kb:read conversation:chat agent:read',
          state: 'state1',
        },
        user: { userId: 'u1', orgId: 'o1', email: 'u@e.com' },
      } as any

      await asCaller(req, () => realController.authorize(req, mockRes, mockNext))

      const { consentData } = mockRes.json.firstCall.args[0]
      expect(consentData.scopes.map((s: any) => s.name))
        .to.deep.equal(['kb:read', 'conversation:chat'])
      expect(consentData.notGrantedScopes.map((s: any) => s.name))
        .to.deep.equal(['openid', 'offline_access', 'agent:read'])
    })

    // RFC 6749 §3.3; MCP clients that ignore scopes_supported register and authorize without one.
    for (const [label, scope] of [['leaves scope out', undefined], ['sends an empty scope', '  ']] as const) {
      it(`asks consent for every scope the app may hold when the client ${label}`, async () => {
        stubOrgLookup(null)
        const realController = new OAuthProviderController(
          mockLogger,
          mockOAuthAppService,
          mockOAuthTokenService,
          mockAuthCodeService,
          new ScopeValidatorService(),
          passThroughDcr(),
          {} as any,
          {} as any,
          {} as any,
        )
        mockOAuthAppService.getAppByClientId.resolves({
          orgId: 'o1', name: 'App', allowedScopes: ['offline_access', 'kb:read', 'conversation:chat'],
          isConfidential: false, isDynamic: true, createdBy: { toString: () => 'u1' },
        })
        const req = {
          query: {
            client_id: 'cid', redirect_uri: 'http://127.0.0.1:21738/callback',
            ...(scope === undefined ? {} : { scope }),
            state: 'state1', code_challenge: 'c'.repeat(43), code_challenge_method: 'S256',
          },
          user: { userId: 'u1', orgId: 'o1', email: 'u@e.com' },
        } as any

        await asCaller(req, () => realController.authorize(req, mockRes, mockNext))

        const response = mockRes.json.firstCall.args[0]
        expect(response.requiresConsent).to.equal(true)
        expect(response.consentData.scopes.map((s: any) => s.name))
          .to.deep.equal(['offline_access', 'kb:read', 'conversation:chat'])
        expect(response.consentData.notGrantedScopes).to.deep.equal([])
      })
    }

    for (const [held, allowedScopes] of [
      ['none', []],
      ['only a retired one', ['config:write']],
    ] as const) {
    it(`redirects with invalid_scope, and asks no consent, when scope is left out and the app may hold ${held}`, async () => {
      const realController = new OAuthProviderController(
        mockLogger,
        mockOAuthAppService,
        mockOAuthTokenService,
        mockAuthCodeService,
        new ScopeValidatorService(),
        passThroughDcr(),
        {} as any,
        {} as any,
        {} as any,
      )
      mockOAuthAppService.getAppByClientId.resolves({
        orgId: 'o1', name: 'App', allowedScopes: [...allowedScopes],
        isConfidential: true, createdBy: { toString: () => 'u1' },
      })
      const req = {
        query: { client_id: 'cid', redirect_uri: 'https://example.com/cb', state: 'state1' },
        user: { userId: 'u1', orgId: 'o1', email: 'u@e.com' },
      } as any

      await asCaller(req, () => realController.authorize(req, mockRes, mockNext))

      const response = mockRes.json.firstCall.args[0]
      expect(response.requiresConsent).to.be.undefined
      expect(response.redirectUrl).to.include('error=invalid_scope')
      expect(response.redirectUrl).to.include('state=state1')
    })
    }

    it('still asks consent, with nothing to grant, when the request names only a retired scope', async () => {
      stubOrgLookup(null)
      const realController = new OAuthProviderController(
        mockLogger,
        mockOAuthAppService,
        mockOAuthTokenService,
        mockAuthCodeService,
        new ScopeValidatorService(),
        passThroughDcr(),
        {} as any,
        {} as any,
        {} as any,
      )
      mockOAuthAppService.getAppByClientId.resolves({
        orgId: 'o1', name: 'App', allowedScopes: ['config:write'],
        isConfidential: true, createdBy: { toString: () => 'u1' },
      })
      const req = {
        query: { client_id: 'cid', redirect_uri: 'https://example.com/cb', scope: 'config:write', state: 'state1' },
        user: { userId: 'u1', orgId: 'o1', email: 'u@e.com' },
      } as any

      await asCaller(req, () => realController.authorize(req, mockRes, mockNext))

      const response = mockRes.json.firstCall.args[0]
      expect(response.requiresConsent).to.equal(true)
      expect(response.consentData.scopes).to.deep.equal([])
    })

    it('redirects with invalid_scope when no requested scope is allowed', async () => {
      const realController = new OAuthProviderController(
        mockLogger,
        mockOAuthAppService,
        mockOAuthTokenService,
        mockAuthCodeService,
        new ScopeValidatorService(),
        passThroughDcr(),
      )
      mockOAuthAppService.getAppByClientId.resolves({
        orgId: 'o1', name: 'App', allowedScopes: ['kb:read'],
        isConfidential: true, createdBy: { toString: () => 'u1' },
      })
      const req = {
        query: {
          client_id: 'cid', redirect_uri: 'https://example.com/cb',
          scope: 'agent:read', state: 'state1',
        },
        user: { userId: 'u1', orgId: 'o1', email: 'u@e.com' },
      } as any

      await asCaller(req, () => realController.authorize(req, mockRes, mockNext))

      const response = mockRes.json.firstCall.args[0]
      expect(response.requiresConsent).to.be.undefined
      expect(response.redirectUrl).to.include('error=invalid_scope')
    })
  })

  describe('authorizeConsent', () => {
    it('refuses an app of another workspace as an unknown client_id and issues no code', async () => {
      mockOAuthAppService.getAppByClientId.resolves({ orgId: 'other-org', allowedScopes: ['org:read'] })
      const req = {
        body: {
          client_id: 'cid', redirect_uri: 'https://example.com/cb',
          scope: 'org:read', state: 'state1', consent: 'granted',
        },
        user: { userId: 'u1', orgId: 'o1' },
      } as any

      await asCaller(req, () => controller.authorizeConsent(req, mockRes, mockNext))
      const forwarded = mockNext.firstCall.args[0]
      expect(forwarded).to.be.instanceOf(InvalidClientError)
      expect(forwarded.message).to.equal('Invalid client_id')
      expect(mockRes.json.called).to.be.false
      expect(mockAuthCodeService.generateCode.called).to.be.false
    })

    it('should return redirect URL with code when consent granted', async () => {
      mockOAuthAppService.getAppByClientId.resolves({ orgId: 'o1',
        allowedScopes: ['org:read'],
        isConfidential: true,
        createdBy: { toString: () => 'u1' },
      })
      mockAuthCodeService.generateCode.resolves('auth-code-123')
      const req = {
        body: {
          client_id: 'cid', redirect_uri: 'https://example.com/cb',
          scope: 'org:read', state: 'state1', consent: 'granted',
        },
        user: { userId: 'u1', orgId: 'o1' },
      } as any

      await asCaller(req, () => controller.authorizeConsent(req, mockRes, mockNext))
      const response = mockRes.json.firstCall.args[0]
      expect(response.redirectUrl).to.include('code=auth-code-123')
      // AuthorizationCodeService / OAuthTokenService log the event; the controller adds no twin.
      expect(mockLogger.info.called).to.be.false
    })

    it('should issue a code for any authenticated user (not limited to app creator)', async () => {
      mockOAuthAppService.getAppByClientId.resolves({ orgId: 'o1',
        allowedScopes: ['org:read'],
        isConfidential: true,
        createdBy: { toString: () => 'other-user' },
      })
      mockAuthCodeService.generateCode.resolves('code-for-member')
      const req = {
        body: {
          client_id: 'cid', redirect_uri: 'https://example.com/cb',
          scope: 'org:read', state: 'state1', consent: 'granted',
        },
        user: { userId: 'u1', orgId: 'o1' },
      } as any

      await asCaller(req, () => controller.authorizeConsent(req, mockRes, mockNext))
      const response = mockRes.json.firstCall.args[0]
      expect(response.redirectUrl).to.include('code=code-for-member')
    })

    it('should return error redirect when consent denied', async () => {
      mockOAuthAppService.getAppByClientId.resolves({ orgId: 'o1',
        allowedScopes: ['org:read'],
        createdBy: { toString: () => 'u1' },
      })
      const req = {
        body: {
          client_id: 'cid', redirect_uri: 'https://example.com/cb',
          scope: 'org:read', state: 'state1', consent: 'denied',
        },
        user: { userId: 'u1', orgId: 'o1' },
      } as any

      await asCaller(req, () => controller.authorizeConsent(req, mockRes, mockNext))
      const response = mockRes.json.firstCall.args[0]
      expect(response.redirectUrl).to.include('access_denied')
    })

    // PKCE enforcement on the code-issuing POST (GHSA-cxgc-52jq-fcx9)
    describe('PKCE for public clients', () => {
      const validChallenge = 'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM'

      it('answers a public client that omits code_challenge with invalid_request and issues no code', async () => {
        mockOAuthAppService.getAppByClientId.resolves({
          orgId: 'o1',
          allowedScopes: ['org:read'],
          isConfidential: false,
          createdBy: { toString: () => 'u1' },
        })
        const req = consentRequest({
          client_id: 'cid', redirect_uri: 'https://example.com/cb',
          scope: 'org:read', state: 'state1', consent: 'granted',
        })

        await asCaller(req, () => controller.authorizeConsent(req, mockRes, mockNext))

        expect(mockAuthCodeService.generateCode.called).to.be.false
        const response = mockRes.json.firstCall.args[0]
        const url = new URL(response.redirectUrl)
        expect(url.searchParams.get('error')).to.equal('invalid_request')
        expect(url.searchParams.get('error_description')).to.include('code_challenge')
        expect(url.searchParams.get('state')).to.equal('state1')
        expect(url.searchParams.get('code')).to.be.null
      })

      it('issues a code for a public client that supplies a code_challenge', async () => {
        mockOAuthAppService.getAppByClientId.resolves({
          orgId: 'o1',
          allowedScopes: ['org:read'],
          isConfidential: false,
          createdBy: { toString: () => 'u1' },
        })
        mockAuthCodeService.generateCode.resolves('pkce-code')
        const req = consentRequest({
          client_id: 'cid', redirect_uri: 'https://example.com/cb',
          scope: 'org:read', state: 'state1', consent: 'granted',
          code_challenge: validChallenge, code_challenge_method: 'S256',
        })

        await asCaller(req, () => controller.authorizeConsent(req, mockRes, mockNext))

        expect(mockAuthCodeService.generateCode.calledOnce).to.be.true
        expect(mockAuthCodeService.generateCode.firstCall.args[5]).to.equal(validChallenge)
        expect(mockAuthCodeService.generateCode.firstCall.args[6]).to.equal('S256')
        expect(mockRes.json.firstCall.args[0].redirectUrl).to.include('code=pkce-code')
      })

      it('still issues a code for a confidential client without code_challenge', async () => {
        mockOAuthAppService.getAppByClientId.resolves({
          orgId: 'o1',
          allowedScopes: ['org:read'],
          isConfidential: true,
          createdBy: { toString: () => 'u1' },
        })
        mockAuthCodeService.generateCode.resolves('conf-code')
        const req = consentRequest({
          client_id: 'cid', redirect_uri: 'https://example.com/cb',
          scope: 'org:read', state: 'state1', consent: 'granted',
        })

        await asCaller(req, () => controller.authorizeConsent(req, mockRes, mockNext))

        expect(mockAuthCodeService.generateCode.calledOnce).to.be.true
        expect(mockRes.json.firstCall.args[0].redirectUrl).to.include('code=conf-code')
      })
    })

    // Scope capping (GHSA-5f37-vxfm-885c): uses the real ScopeValidatorService
    // so the assertion is about the actual intersection rule, not a stub.
    describe('scope capping at consent', () => {
      let realController: OAuthProviderController

      beforeEach(() => {
        realController = new OAuthProviderController(
          mockLogger,
          mockOAuthAppService,
          mockOAuthTokenService,
          mockAuthCodeService,
          new ScopeValidatorService(),
          passThroughDcr(),
        )
      })

      it('drops a scope outside the client registration and issues the code without it', async () => {
        mockOAuthAppService.getAppByClientId.resolves({
          orgId: 'o1',
          allowedScopes: ['org:read'],
          isConfidential: true,
          createdBy: { toString: () => 'u1' },
        })
        mockAuthCodeService.generateCode.resolves('code-1')
        const req = {
          body: {
            client_id: 'cid', redirect_uri: 'https://example.com/cb',
            scope: 'org:read org:admin', state: 'state1', consent: 'granted',
          },
          user: { userId: 'u1', orgId: 'o1', role: 'admin' },
        } as any

        await asCaller(req, () => realController.authorizeConsent(req, mockRes, mockNext))

        expect(mockNext.called).to.be.false
        expect(mockAuthCodeService.generateCode.calledOnce).to.be.true
        expect(mockAuthCodeService.generateCode.firstCall.args[4]).to.deep.equal(['org:read'])
      })

      it('rejects consent when no requested scope is in the client registration and issues no code', async () => {
        mockOAuthAppService.getAppByClientId.resolves({
          orgId: 'o1',
          allowedScopes: ['org:read'],
          isConfidential: true,
          createdBy: { toString: () => 'u1' },
        })
        const req = {
          body: {
            client_id: 'cid', redirect_uri: 'https://example.com/cb',
            scope: 'org:admin', state: 'state1', consent: 'granted',
          },
          user: { userId: 'u1', orgId: 'o1', role: 'admin' },
        } as any

        await asCaller(req, () => realController.authorizeConsent(req, mockRes, mockNext))

        expect(mockAuthCodeService.generateCode.called).to.be.false
        expect(mockRes.json.called).to.be.false
        expect(mockNext.calledOnce).to.be.true
        expect(mockNext.firstCall.args[0]).to.be.instanceOf(InvalidScopeError)
      })

      it('stores exactly the requested subset of registered scopes on the code', async () => {
        mockOAuthAppService.getAppByClientId.resolves({
          orgId: 'o1',
          allowedScopes: ['org:read', 'org:admin', 'offline_access'],
          isConfidential: true,
          createdBy: { toString: () => 'u1' },
        })
        mockAuthCodeService.generateCode.resolves('code-1')
        const req = {
          body: {
            client_id: 'cid', redirect_uri: 'https://example.com/cb',
            scope: 'org:read', state: 'state1', consent: 'granted',
          },
          user: { userId: 'u1', orgId: 'o1' },
        } as any

        await asCaller(req, () => realController.authorizeConsent(req, mockRes, mockNext))

        expect(mockAuthCodeService.generateCode.calledOnce).to.be.true
        expect(mockAuthCodeService.generateCode.firstCall.args[4]).to.deep.equal(['org:read'])
      })
    })
  })

  describe('token', () => {
    it('should return 400 for unsupported grant type', async () => {
      const req = {
        body: { grant_type: 'password', client_id: 'cid' },
        headers: {},
      } as any

      await controller.token(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(400)).to.be.true
    })

    it('should return error for missing client_id', async () => {
      const req = {
        body: { grant_type: 'authorization_code' },
        headers: {},
      } as any

      await controller.token(req, mockRes, mockNext)
      expect(mockRes.status.called).to.be.true
    })

    it('should parse Basic auth header', async () => {
      const basicAuth = Buffer.from('client-id:client-secret').toString('base64')
      mockOAuthAppService.getAppByClientId.resolves({ orgId: 'o1',
        isConfidential: false,
        allowedGrantTypes: ['authorization_code'],
        allowedScopes: ['org:read'],
      })
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      mockAuthCodeService.exchangeCode.resolves({
        userId: 'u1', orgId: 'o1', scopes: ['org:read'],
      })
      mockOAuthTokenService.generateTokens.resolves({
        accessToken: 'at', tokenType: 'Bearer', expiresIn: 3600, scope: 'org:read',
      })

      // Stub mongoose models to prevent DB access
      const chainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(null) }
      sinon.stub(Users, 'findOne').returns(chainable as any)
      sinon.stub(Org, 'findOne').returns(chainable as any)

      const req = {
        body: {
          grant_type: 'authorization_code',
          code: 'auth-code',
          redirect_uri: 'https://example.com/cb',
        },
        headers: { authorization: `Basic ${basicAuth}` },
      } as any

      await controller.token(req, mockRes, mockNext)
      expect(mockRes.setHeader.calledWith('Cache-Control', 'no-store')).to.be.true
      expect(mockRes.json.firstCall.args[0].access_token).to.equal('at')
      // AuthorizationCodeService / OAuthTokenService log the event; the controller adds no twin.
      expect(mockLogger.info.called).to.be.false
    })

    describe('metadata document clients with private_key_jwt', () => {
      const CIMD = 'https://chatgpt.example.com/oauth/app/client.json'
      const assertionFor = (sub: string) => jwt.sign({ iss: sub, sub, aud: 'x', jti: 'j' }, 'k', { expiresIn: 60 })
      let dcr: any

      beforeEach(() => {
        dcr = passThroughDcr()
        controller = new OAuthProviderController(
          mockLogger, mockOAuthAppService, mockOAuthTokenService, mockAuthCodeService,
          mockScopeValidatorService, dcr, mockOAuthDeviceService,
          // Token exchange and agent registration: not reached by these grants.
          {} as any, {} as any,
        )
        mockOAuthAppService.getAppByClientId.resolves({ orgId: 'o1', isConfidential: false, allowedGrantTypes: ['authorization_code', 'refresh_token'], allowedScopes: ['org:read'] })
        mockOAuthAppService.isGrantTypeAllowed.returns(true)
        mockAuthCodeService.exchangeCode.resolves({ userId: 'u1', orgId: 'o1', scopes: ['org:read'] })
        mockOAuthTokenService.generateTokens.resolves({ accessToken: 'at', tokenType: 'Bearer', expiresIn: 3600, scope: 'org:read' })
        const chainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(null) }
        sinon.stub(Users, 'findOne').returns(chainable as any)
        sinon.stub(Org, 'findOne').returns(chainable as any)
      })

      it('authenticates the client with its assertion, taking the client id from it when none is sent', async () => {
        const body = {
          grant_type: 'authorization_code', code: 'c', redirect_uri: 'https://chatgpt.example.com/cb', code_verifier: 'v'.repeat(43),
          client_assertion_type: 'urn:ietf:params:oauth:client-assertion-type:jwt-bearer',
          client_assertion: assertionFor(CIMD),
        }
        await controller.token({ body, headers: {} } as any, mockRes, mockNext)
        expect(dcr.authenticateMetadataClient.calledOnceWith(CIMD, body)).to.be.true
        expect(mockAuthCodeService.exchangeCode.firstCall.args[1]).to.equal(CIMD)
        expect(mockRes.json.firstCall.args[0].access_token).to.equal('at')
      })

      it('authenticates on refresh too', async () => {
        mockOAuthTokenService.refreshTokens = sinon.stub().resolves({ accessToken: 'at2', tokenType: 'Bearer', expiresIn: 3600, scope: 'org:read' })
        mockOAuthTokenService.verifyRefreshToken = sinon.stub().resolves({ orgId: 'o1' })
        const body = { grant_type: 'refresh_token', refresh_token: 'rt', client_id: CIMD, client_assertion: assertionFor(CIMD) }
        await controller.token({ body, headers: {} } as any, mockRes, mockNext)
        expect(dcr.authenticateMetadataClient.calledOnceWith(CIMD, body)).to.be.true
      })

      it('refuses, before any grant runs, a client the assertion check rejects', async () => {
        dcr.authenticateMetadataClient.rejects(new InvalidClientError('client_assertion is not valid: invalid signature'))
        const body = { grant_type: 'authorization_code', code: 'c', redirect_uri: 'https://x/cb', client_id: CIMD }
        await controller.token({ body, headers: {} } as any, mockRes, mockNext)
        expect(mockRes.status.calledWith(401)).to.be.true
        expect(mockAuthCodeService.exchangeCode.called).to.be.false
      })

      it('answers 503, not invalid_client, when the client\'s host cannot answer', async () => {
        dcr.authenticateMetadataClient.rejects(new ClientMetadataUnavailableError('Could not fetch the client metadata document: HTTP 503'))
        const body = { grant_type: 'refresh_token', refresh_token: 'rt', client_id: CIMD, client_assertion: assertionFor(CIMD) }
        await controller.token({ body, headers: {} } as any, mockRes, mockNext)
        expect(mockRes.status.calledWith(503)).to.be.true
        expect(mockRes.json.firstCall.args[0].error).to.equal('temporarily_unavailable')
      })

      it('does not send WWW-Authenticate with the 503 of a host that cannot answer', async () => {
        dcr.authenticateMetadataClient.rejects(new ClientMetadataUnavailableError('Could not fetch the client metadata document: HTTP 503'))
        const body = { grant_type: 'refresh_token', refresh_token: 'rt', client_id: CIMD }
        const headers = { authorization: `Basic ${Buffer.from(`${encodeURIComponent(CIMD)}:x`).toString('base64')}` }
        await controller.token({ body, headers } as any, mockRes, mockNext)
        expect(mockRes.status.calledWith(503)).to.be.true
        expect(dcr.authenticateMetadataClient.calledOnce).to.be.true
        expect(mockRes.setHeader.calledWith('WWW-Authenticate')).to.be.false
      })

      it('answers 503 when the shared replay store cannot answer', async () => {
        dcr.authenticateMetadataClient.rejects(new ClientAssertionReplayStoreError('Could not record the client_assertion id: connection lost'))
        const body = { grant_type: 'refresh_token', refresh_token: 'rt', client_id: CIMD, client_assertion: assertionFor(CIMD) }
        await controller.token({ body, headers: {} } as any, mockRes, mockNext)
        expect(mockRes.status.calledWith(503)).to.be.true
        expect(mockRes.json.firstCall.args[0].error).to.equal('temporarily_unavailable')
      })

      it('refuses an assertion about a different client than client_id', async () => {
        const body = { grant_type: 'authorization_code', code: 'c', redirect_uri: 'https://x/cb', client_id: CIMD, client_assertion: assertionFor('https://evil.example.com/c.json') }
        await controller.token({ body, headers: {} } as any, mockRes, mockNext)
        expect(mockRes.status.calledWith(401)).to.be.true
        expect(dcr.authenticateMetadataClient.called).to.be.false
      })
    })

    it('records oauth_token_issued with the grant, client and channel', async () => {
      mockOAuthAppService.getAppByClientId.resolves({ orgId: 'o1', isConfidential: false, allowedGrantTypes: ['authorization_code'], allowedScopes: ['org:read'] })
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      mockAuthCodeService.exchangeCode.resolves({ userId: 'u1', orgId: 'o1', scopes: ['org:read'] })
      mockOAuthTokenService.generateTokens.resolves({ accessToken: 'secret-at', tokenType: 'Bearer', expiresIn: 3600, scope: 'org:read' })
      const chainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(null) }
      sinon.stub(Users, 'findOne').returns(chainable as any)
      sinon.stub(Org, 'findOne').returns(chainable as any)
      eventBuffer.drain()

      await controller.token({
        body: { grant_type: 'authorization_code', client_id: 'cid', code: 'c', redirect_uri: 'https://example.com/cb' },
        headers: { 'user-agent': 'cursor/1.2', 'x-pipeshub-channel': 'docs' },
      } as any, mockRes, mockNext)

      const events = eventBuffer.drain().filter((e) => e.event === 'oauth_token_issued')
      expect(events).to.have.length(1)
      expect(events[0]!.props).to.deep.equal({
        grant_type: 'authorization_code', client_id: 'cid', user_agent: 'cursor/1.2', channel: 'docs',
      })
      expect(JSON.stringify(events[0])).to.not.include('secret-at')
    })

    it('takes back its own tokens when the code was replayed while it was minting them', async () => {
      mockOAuthAppService.getAppByClientId.resolves({ orgId: 'o1', isConfidential: false, allowedGrantTypes: ['authorization_code'], allowedScopes: ['org:read'] })
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      mockAuthCodeService.exchangeCode.resolves({ userId: 'u1', orgId: 'o1', scopes: ['org:read'] })
      mockOAuthTokenService.generateTokens.resolves({ accessToken: 'at', refreshToken: 'rt', tokenType: 'Bearer', expiresIn: 3600, scope: 'org:read' })
      mockAuthCodeService.wasReplayed.resolves(true)
      const chainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(null) }
      sinon.stub(Users, 'findOne').returns(chainable as any)
      sinon.stub(Org, 'findOne').returns(chainable as any)

      await controller.token({
        body: { grant_type: 'authorization_code', client_id: 'cid', code: 'c', redirect_uri: 'https://example.com/cb' },
        headers: {},
      } as any, mockRes, mockNext)

      expect(mockOAuthTokenService.revokeToken.calledWith('at', 'cid', 'access_token')).to.be.true
      expect(mockOAuthTokenService.revokeToken.calledWith('rt', 'cid', 'refresh_token')).to.be.true
      expect(mockRes.status.calledWith(400)).to.be.true
      expect(mockRes.json.firstCall.args[0]).to.have.property('error', 'invalid_grant')
      expect(mockRes.json.firstCall.args[0].access_token).to.be.undefined
    })

    it('records nothing when no token is issued', async () => {
      eventBuffer.drain()
      await controller.token({ body: { grant_type: 'password', client_id: 'cid' }, headers: {} } as any, mockRes, mockNext)
      expect(eventBuffer.drain().filter((e) => e.event === 'oauth_token_issued')).to.be.empty
    })

    it('refuses a client_credentials grant when the identity is disabled', async () => {
      // These tokens are stored with no userId, so they are invisible to the
      // revocation that runs when a service account is disabled or restored.
      // Issuing one now would outlive that decision instead of being cleaned
      // up by it, so the grant declines rather than minting it.
      const req = {
        body: { grant_type: 'client_credentials', client_id: 'cid', client_secret: 'secret' },
        headers: {},
      } as any
      mockOAuthAppService.verifyClientCredentials.resolves({
        clientId: 'cid',
        orgId: { toString: () => 'org-1' },
        allowedScopes: ['org:read'],
        isConfidential: true,
        createdBy: { toString: () => 'owner-1' },
      })
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      const identity = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves({ fullName: 'Nightly sync', isDisabled: true }) }
      const chainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(null) }
      sinon.stub(Users, 'findOne').returns(identity as any)
      sinon.stub(Org, 'findOne').returns(chainable as any)

      await controller.token(req, mockRes, mockNext)

      expect(mockOAuthTokenService.generateTokens.called).to.be.false
      // RFC 6749 5.2: the client may no longer use this grant.
      expect(mockRes.status.calledWith(400)).to.be.true
      expect(mockRes.json.firstCall.args[0]).to.deep.equal({
        error: 'unauthorized_client',
        error_description: 'The identity this application acts as is disabled',
      })
    })

    it('refuses a client_credentials grant whose identity is gone as unauthorized_client', async () => {
      const req = {
        body: { grant_type: 'client_credentials', client_id: 'cid', client_secret: 'secret' },
        headers: {},
      } as any
      mockOAuthAppService.verifyClientCredentials.resolves({
        clientId: 'cid',
        orgId: { toString: () => 'org-1' },
        allowedScopes: ['org:read'],
        isConfidential: true,
        createdBy: { toString: () => 'owner-1' },
      })
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      const chainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(null) }
      sinon.stub(Users, 'findOne').returns(chainable as any)
      sinon.stub(Org, 'findOne').returns(chainable as any)

      await controller.token(req, mockRes, mockNext)

      expect(mockOAuthTokenService.generateTokens.called).to.be.false
      expect(mockRes.status.calledWith(400)).to.be.true
      expect(mockRes.json.firstCall.args[0].error).to.equal('unauthorized_client')
    })

    it('refuses a client_credentials grant while the identity is being restored', async () => {
      const req = {
        body: { grant_type: 'client_credentials', client_id: 'cid', client_secret: 'secret' },
        headers: {},
      } as any
      mockOAuthAppService.verifyClientCredentials.resolves({
        clientId: 'cid',
        orgId: { toString: () => 'org-1' },
        allowedScopes: ['org:read'],
        isConfidential: true,
        createdBy: { toString: () => 'owner-1' },
      })
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      const identity = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves({ fullName: 'Nightly sync', restoreOpId: 'op-1' }) }
      const chainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(null) }
      sinon.stub(Users, 'findOne').returns(identity as any)
      sinon.stub(Org, 'findOne').returns(chainable as any)

      await controller.token(req, mockRes, mockNext)

      expect(mockOAuthTokenService.generateTokens.called).to.be.false
      // A state that passes: the client retries, it does not give up on its credentials, and is told why.
      expect(mockRes.status.calledWith(503)).to.be.true
      expect(mockRes.json.firstCall.args[0]).to.deep.equal({
        error: 'temporarily_unavailable',
        error_description: 'The identity this application acts as is being restored. Try again once that has finished.',
      })
    })

    it('should set cache control headers on success', async () => {
      const req = {
        body: {
          grant_type: 'client_credentials',
          client_id: 'cid',
          client_secret: 'secret',
        },
        headers: {},
      } as any

      const mockApp = {
        clientId: 'cid',
        orgId: { toString: () => 'org-1' },
        allowedScopes: ['org:read'],
        isConfidential: true,
        createdBy: { toString: () => 'owner-1' },
      }
      mockOAuthAppService.verifyClientCredentials.resolves(mockApp)
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      mockOAuthTokenService.generateTokens.resolves({
        accessToken: 'at', tokenType: 'Bearer', expiresIn: 3600, scope: 'org:read',
      })

      // Stub mongoose models to prevent DB access. The identity the grant
      // would act as has to resolve: it now refuses rather than issuing a
      // bearer for an account that is missing, deleted, disabled or being
      // restored.
      const identity = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves({ fullName: 'Owner' }) }
      const chainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(null) }
      sinon.stub(Users, 'findOne').returns(identity as any)
      sinon.stub(Org, 'findOne').returns(chainable as any)

      await controller.token(req, mockRes, mockNext)
      expect(mockRes.setHeader.calledWith('Cache-Control', 'no-store')).to.be.true
      expect(mockRes.setHeader.calledWith('Pragma', 'no-cache')).to.be.true
      // A scope or knowledge limit changed mid-grant must not survive on this token.
      expect(mockOAuthTokenService.generateTokens.firstCall.args[7]).to.deep.equal({ recheckAppScopes: true })
    })
  })

  describe('token: client credentials in both the header and the body', () => {
    it('refuses a body client_id that differs from the Basic header', async () => {
      const req = {
        body: { grant_type: 'client_credentials', client_id: 'other' },
        headers: { authorization: basic('cid', 'secret') },
      } as any

      await controller.token(req, mockRes, mockNext)
      expect(mockOAuthAppService.getAppByClientId.called).to.be.false
      expect(mockRes.status.calledWith(400)).to.be.true
      expect(mockRes.json.firstCall.args[0].error).to.equal('invalid_request')
      expect(mockRes.setHeader.calledWith('WWW-Authenticate')).to.be.false
    })
  })

  describe('revoke', () => {
    beforeEach(() => {
      mockOAuthAppService.getAppByClientId.resolves({ isConfidential: true })
    })

    it('should return 200 even for invalid token', async () => {
      mockOAuthAppService.verifyClientCredentials.resolves({})
      mockOAuthTokenService.revokeToken.resolves(false)
      const req = {
        body: { token: 'tok', client_id: 'cid', client_secret: 'secret' },
      } as any

      await controller.revoke(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(200)).to.be.true
    })

    it('revokes an agent credential without a client_id, and stops there', async () => {
      mockOAuthTokenService.revokeAgentToken.resolves(true)
      const req = { body: { token: 'agent-token' } } as any

      await controller.revoke(req, mockRes, mockNext)
      expect(mockOAuthTokenService.revokeAgentToken.calledOnceWith('agent-token')).to.be.true
      expect(mockOAuthAppService.getAppByClientId.called).to.be.false
      expect(mockOAuthTokenService.revokeToken.called).to.be.false
      expect(mockRes.status.calledWith(200)).to.be.true
    })

    it('refuses a token that is no agent credential and names no client', async () => {
      const req = { body: { token: 'tok' } } as any

      await controller.revoke(req, mockRes, mockNext)
      expect(mockOAuthTokenService.revokeToken.called).to.be.false
      expect(mockRes.status.calledWith(401)).to.be.true
    })

    it('should return 401 for invalid client credentials', async () => {
      mockOAuthAppService.verifyClientCredentials.rejects(new InvalidClientError('bad'))
      const req = {
        body: { token: 'tok', client_id: 'cid', client_secret: 'wrong' },
      } as any

      await controller.revoke(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(401)).to.be.true
    })

    // The device app is public: before, its revoke hashed an absent secret,
    // threw, and was answered 200 with the token still valid.
    it('revokes for a public client that sends no secret', async () => {
      mockOAuthAppService.getAppByClientId.resolves({ isConfidential: false })
      mockOAuthTokenService.revokeToken.resolves(true)
      const req = {
        body: { token: 'refresh', client_id: 'pipeshub-agent', token_type_hint: 'refresh_token' },
      } as any

      await controller.revoke(req, mockRes, mockNext)
      expect(mockOAuthAppService.verifyClientCredentials.called).to.be.false
      expect(mockOAuthTokenService.revokeToken.calledOnceWith('refresh', 'pipeshub-agent', 'refresh_token')).to.be.true
      expect(mockRes.status.calledWith(200)).to.be.true
    })

    it('refuses a confidential client that sends no secret', async () => {
      const req = { body: { token: 'tok', client_id: 'cid' } } as any

      await controller.revoke(req, mockRes, mockNext)
      expect(mockOAuthTokenService.revokeToken.called).to.be.false
      expect(mockRes.status.calledWith(401)).to.be.true
    })

    it('refuses a confidential client whose secret is not a string', async () => {
      const req = { body: { token: 'tok', client_id: 'cid', client_secret: null } } as any

      await controller.revoke(req, mockRes, mockNext)
      expect(mockOAuthAppService.verifyClientCredentials.called).to.be.false
      expect(mockOAuthTokenService.revokeToken.called).to.be.false
      expect(mockRes.status.calledWith(401)).to.be.true
    })

    it('refuses an unknown client', async () => {
      mockOAuthAppService.getAppByClientId.rejects(new InvalidClientError('Invalid client_id'))
      const req = { body: { token: 'tok', client_id: 'nope' } } as any

      await controller.revoke(req, mockRes, mockNext)
      expect(mockOAuthTokenService.revokeToken.called).to.be.false
      expect(mockRes.status.calledWith(401)).to.be.true
    })

    // RFC 8414: with no revocation auth methods advertised, clients default to client_secret_basic.
    it('revokes for a client that authenticates with client_secret_basic', async () => {
      mockOAuthAppService.verifyClientCredentials.resolves({})
      mockOAuthTokenService.revokeToken.resolves(true)
      const req = { body: { token: 'tok' }, headers: { authorization: basic('cid', 'secret') } } as any

      await controller.revoke(req, mockRes, mockNext)
      expect(mockOAuthAppService.verifyClientCredentials.calledOnceWith('cid', 'secret')).to.be.true
      expect(mockOAuthTokenService.revokeToken.calledOnceWith('tok', 'cid', undefined)).to.be.true
      expect(mockRes.status.calledWith(200)).to.be.true
    })

    it('refuses a wrong secret in the Basic header', async () => {
      mockOAuthAppService.verifyClientCredentials.rejects(new InvalidClientError('Invalid client credentials'))
      const req = { body: { token: 'tok' }, headers: { authorization: basic('cid', 'wrong') } } as any

      await controller.revoke(req, mockRes, mockNext)
      expect(mockOAuthTokenService.revokeToken.called).to.be.false
      expect(mockRes.status.calledWith(401)).to.be.true
      expect(mockRes.json.firstCall.args[0].error).to.equal('invalid_client')
      expect(mockRes.setHeader.calledWith('WWW-Authenticate', 'Basic realm="pipeshub"')).to.be.true
    })

    it('refuses a body client_id that differs from the Basic header', async () => {
      const req = {
        body: { token: 'tok', client_id: 'other' },
        headers: { authorization: basic('cid', 'secret') },
      } as any

      await controller.revoke(req, mockRes, mockNext)
      expect(mockOAuthAppService.getAppByClientId.called).to.be.false
      expect(mockOAuthTokenService.revokeToken.called).to.be.false
      expect(mockRes.status.calledWith(400)).to.be.true
      expect(mockRes.json.firstCall.args[0].error).to.equal('invalid_request')
      expect(mockRes.setHeader.calledWith('WWW-Authenticate')).to.be.false
    })
  })

  describe('introspect', () => {
    beforeEach(() => {
      mockOAuthAppService.getAppByClientId.resolves({ isConfidential: true })
    })

    it('introspects for a public client by client_id alone', async () => {
      mockOAuthAppService.getAppByClientId.resolves({ isConfidential: false })
      mockOAuthTokenService.introspectToken.resolves({ active: true, client_id: 'pipeshub-agent' })
      const req = { body: { token: 'tok', client_id: 'pipeshub-agent' }, headers: {} } as any

      await controller.introspect(req, mockRes, mockNext)
      expect(mockOAuthAppService.verifyClientCredentials.called).to.be.false
      expect(mockOAuthTokenService.introspectToken.calledOnceWith('tok', 'pipeshub-agent')).to.be.true
      expect(mockRes.json.calledWith({ active: true, client_id: 'pipeshub-agent' })).to.be.true
    })

    it('answers inactive when a public client introspects a token of another client', async () => {
      mockOAuthAppService.getAppByClientId.resolves({ isConfidential: false })
      mockOAuthTokenService.introspectToken.resolves({ active: false })
      const req = { body: { token: 'other-client-tok', client_id: 'pipeshub-agent' }, headers: {} } as any

      await controller.introspect(req, mockRes, mockNext)
      expect(mockOAuthTokenService.introspectToken.calledOnceWith('other-client-tok', 'pipeshub-agent')).to.be.true
      expect(mockRes.json.calledWith({ active: false })).to.be.true
    })

    it('refuses a confidential client that sends no secret', async () => {
      mockOAuthAppService.verifyClientCredentials.rejects(new InvalidClientError('client_secret is required'))
      const req = { body: { token: 'tok', client_id: 'cid' }, headers: {} } as any

      await controller.introspect(req, mockRes, mockNext)
      expect(mockOAuthAppService.verifyClientCredentials.calledOnceWith('cid', undefined)).to.be.true
      expect(mockOAuthTokenService.introspectToken.called).to.be.false
      expect(mockRes.status.calledWith(401)).to.be.true
      expect(mockRes.json.firstCall.args[0].error).to.equal('invalid_client')
    })

    it('should return introspection result', async () => {
      mockOAuthAppService.verifyClientCredentials.resolves({})
      mockOAuthTokenService.introspectToken.resolves({ active: true })
      const req = {
        body: { token: 'tok', client_id: 'cid', client_secret: 'secret' },
      } as any

      await controller.introspect(req, mockRes, mockNext)
      expect(mockRes.json.calledWith({ active: true })).to.be.true
    })

    it('should return inactive for a refused token', async () => {
      mockOAuthAppService.verifyClientCredentials.resolves({})
      mockOAuthTokenService.introspectToken.rejects(new NotFoundError('Token not found'))
      const req = {
        body: { token: 'tok', client_id: 'cid', client_secret: 'secret' },
      } as any

      await controller.introspect(req, mockRes, mockNext)
      expect(mockRes.json.calledWith({ active: false })).to.be.true
    })

    it('should answer 503 temporarily_unavailable when it could not read the token', async () => {
      mockOAuthAppService.verifyClientCredentials.resolves({})
      mockOAuthTokenService.introspectToken.rejects(new Error('fail'))
      const req = {
        body: { token: 'tok', client_id: 'cid', client_secret: 'secret' },
      } as any

      await controller.introspect(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(503)).to.be.true
      expect(mockRes.json.firstCall.args[0].error).to.equal('temporarily_unavailable')
    })

    it('introspects for a client that authenticates with client_secret_basic', async () => {
      mockOAuthAppService.verifyClientCredentials.resolves({})
      mockOAuthTokenService.introspectToken.resolves({ active: true })
      const req = { body: { token: 'tok' }, headers: { authorization: basic('cid', 'secret') } } as any

      await controller.introspect(req, mockRes, mockNext)
      expect(mockOAuthAppService.verifyClientCredentials.calledOnceWith('cid', 'secret')).to.be.true
      expect(mockOAuthTokenService.introspectToken.calledOnceWith('tok', 'cid')).to.be.true
      expect(mockRes.json.calledWith({ active: true })).to.be.true
    })

    it('refuses a wrong secret in the Basic header', async () => {
      mockOAuthAppService.verifyClientCredentials.rejects(new InvalidClientError('Invalid client credentials'))
      const req = { body: { token: 'tok' }, headers: { authorization: basic('cid', 'wrong') } } as any

      await controller.introspect(req, mockRes, mockNext)
      expect(mockOAuthTokenService.introspectToken.called).to.be.false
      expect(mockRes.status.calledWith(401)).to.be.true
      expect(mockRes.setHeader.calledWith('WWW-Authenticate', 'Basic realm="pipeshub"')).to.be.true
    })

    it('refuses a request with no client_id in the body or the header', async () => {
      const req = { body: { token: 'tok' }, headers: {} } as any

      await controller.introspect(req, mockRes, mockNext)
      expect(mockOAuthAppService.verifyClientCredentials.called).to.be.false
      expect(mockRes.status.calledWith(401)).to.be.true
      expect(mockRes.json.firstCall.args[0].error).to.equal('invalid_client')
    })

    it('refuses a body client_secret that differs from the Basic header', async () => {
      const req = {
        body: { token: 'tok', client_secret: 'other' },
        headers: { authorization: basic('cid', 'secret') },
      } as any

      await controller.introspect(req, mockRes, mockNext)
      expect(mockOAuthAppService.verifyClientCredentials.called).to.be.false
      expect(mockRes.status.calledWith(400)).to.be.true
      expect(mockRes.json.firstCall.args[0].error).to.equal('invalid_request')
      expect(mockRes.setHeader.calledWith('WWW-Authenticate')).to.be.false
    })
  })

  describe('getErrorStatusCode (private)', () => {
    it('should return correct status codes', () => {
      const getStatus = (controller as any).getErrorStatusCode.bind(controller)
      expect(getStatus(new InvalidClientError('test'))).to.equal(401)
      expect(getStatus(new AccessDeniedError('test'))).to.equal(403)
      expect(getStatus(new Error('test'))).to.equal(400)
    })
  })

  // -----------------------------------------------------------------------
  // authorize – additional branches
  // -----------------------------------------------------------------------
  describe('authorize (extended)', () => {
    it('should return 400 for invalid redirect URI', async () => {
      const { InvalidRedirectUriError } = require('../../../../src/libs/errors/oauth.errors')
      mockOAuthAppService.getAppByClientId.resolves({ orgId: 'o1', name: 'App' })
      mockOAuthAppService.validateRedirectUriForApp.throws(new InvalidRedirectUriError('bad redirect'))

      const req = {
        query: { client_id: 'cid', redirect_uri: 'bad-uri', scope: 'org:read' },
        user: { userId: 'u1', orgId: 'o1', email: 'u@e.com' },
      } as any

      await asCaller(req, () => controller.authorize(req, mockRes, mockNext))
      expect(mockRes.status.calledWith(400)).to.be.true
      const response = mockRes.json.firstCall.args[0]
      expect(response.error).to.equal('invalid_request')
    })

    it('should redirect with PKCE error for public client without code_challenge', async () => {
      const mockApp = { orgId: 'o1',
        name: 'App', description: 'Desc', allowedScopes: ['org:read'],
        isConfidential: false,
        createdBy: { toString: () => 'u1' },
      }
      mockOAuthAppService.getAppByClientId.resolves(mockApp)
      const req = {
        query: {
          client_id: 'cid', redirect_uri: 'https://example.com/cb',
          scope: 'org:read', state: 'state1',
        },
        user: { userId: 'u1', orgId: 'o1', email: 'u@e.com' },
      } as any

      await asCaller(req, () => controller.authorize(req, mockRes, mockNext))
      const response = mockRes.json.firstCall.args[0]
      expect(response.redirectUrl).to.include('PKCE')
      expect(response.redirectUrl).to.include('state=state1')
    })

    it('should redirect with PKCE error without state', async () => {
      const mockApp = { orgId: 'o1',
        name: 'App', description: 'Desc', allowedScopes: ['org:read'],
        isConfidential: false,
        createdBy: { toString: () => 'u1' },
      }
      mockOAuthAppService.getAppByClientId.resolves(mockApp)
      const req = {
        query: {
          client_id: 'cid', redirect_uri: 'https://example.com/cb',
          scope: 'org:read',
        },
        user: { userId: 'u1', orgId: 'o1', email: 'u@e.com' },
      } as any

      await asCaller(req, () => controller.authorize(req, mockRes, mockNext))
      const response = mockRes.json.firstCall.args[0]
      expect(response.redirectUrl).to.include('PKCE')
      expect(response.redirectUrl).to.not.include('state=')
    })

    it('should redirect error when scope validation fails', async () => {
      const { InvalidScopeError: ISE } = require('../../../../src/libs/errors/oauth.errors')
      const mockApp = { orgId: 'o1',
        name: 'App', description: 'Desc', allowedScopes: ['org:read'],
        isConfidential: true,
        createdBy: { toString: () => 'u1' },
      }
      mockOAuthAppService.getAppByClientId.resolves(mockApp)
      mockScopeValidatorService.parseScopes.throws(new ISE('bad scope'))

      const req = {
        query: {
          client_id: 'cid', redirect_uri: 'https://example.com/cb',
          scope: 'invalid:scope', state: 'state1',
        },
        user: { userId: 'u1', orgId: 'o1', email: 'u@e.com' },
      } as any

      await asCaller(req, () => controller.authorize(req, mockRes, mockNext))
      const response = mockRes.json.firstCall.args[0]
      expect(response.redirectUrl).to.include('invalid_scope')
    })

    it('should include code_challenge params in consent response', async () => {
      stubOrgLookup({ registeredName: 'Acme Inc.' })
      const mockApp = { orgId: 'o1',
        name: 'App', description: 'Desc', allowedScopes: ['org:read'],
        isConfidential: true, logoUrl: null, homepageUrl: null, privacyPolicyUrl: null,
        createdBy: { toString: () => 'u1' },
      }
      mockOAuthAppService.getAppByClientId.resolves(mockApp)
      const req = {
        query: {
          client_id: 'cid', redirect_uri: 'https://example.com/cb',
          scope: 'org:read', state: 'state1',
          code_challenge: 'challenge', code_challenge_method: 'S256',
        },
        user: { userId: 'u1', orgId: 'o1', email: 'u@e.com', fullName: 'Test' },
      } as any

      await asCaller(req, () => controller.authorize(req, mockRes, mockNext))
      const response = mockRes.json.firstCall.args[0]
      expect(response.codeChallenge).to.equal('challenge')
      expect(response.codeChallengeMethod).to.equal('S256')
    })

    it('serves the app logo inline, and leaves it out when it is an SVG or cannot be fetched', async () => {
      stubOrgLookup({ registeredName: 'Acme Inc.' })
      mockOAuthAppService.getAppByClientId.resolves({ orgId: 'o1',
        name: 'App', description: 'Desc', allowedScopes: ['org:read'],
        isConfidential: true, logoUrl: 'https://client.example.com/logo.png',
        createdBy: { toString: () => 'u1' },
      })
      const req = {
        query: { client_id: 'cid', redirect_uri: 'https://example.com/cb', scope: 'org:read', state: 'state1' },
        user: { userId: 'u1', orgId: 'o1', email: 'u@e.com', fullName: 'Test' },
      } as any
      const logoFor = async (image: () => Promise<Buffer>) => {
        clearClientLogoCache()
        setClientImageGetter(image)
        mockRes.json.resetHistory()
        await asCaller(req, () => controller.authorize(req, mockRes, mockNext))
        return mockRes.json.firstCall.args[0].consentData.app.logoUrl
      }
      const png = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])

      try {
        expect(await logoFor(async () => png)).to.equal(`data:image/png;base64,${png.toString('base64')}`)
        expect(await logoFor(async () => Buffer.from('<svg/>'))).to.be.undefined
        expect(await logoFor(async () => { throw new Error('HTTP 503') })).to.be.undefined
      } finally {
        setClientImageGetter()
        clearClientLogoCache()
      }
    })

    it('should call next for unknown errors before redirect_uri validation', async () => {
      mockOAuthAppService.getAppByClientId.rejects(new Error('DB error'))

      const req = {
        query: { client_id: 'cid', redirect_uri: 'https://example.com/cb', scope: 'org:read' },
        user: { userId: 'u1', orgId: 'o1', email: 'u@e.com' },
      } as any

      await asCaller(req, () => controller.authorize(req, mockRes, mockNext))
      expect(mockNext.calledOnce).to.be.true
    })
  })

  // -----------------------------------------------------------------------
  // authorizeConsent – additional branches
  // -----------------------------------------------------------------------
  describe('authorizeConsent (extended)', () => {
    it('should call next on error', async () => {
      mockOAuthAppService.getAppByClientId.rejects(new Error('DB error'))
      const req = {
        body: {
          client_id: 'cid', redirect_uri: 'https://example.com/cb',
          scope: 'org:read', state: 'state1', consent: 'granted',
        },
        user: { userId: 'u1', orgId: 'o1' },
      } as any

      await asCaller(req, () => controller.authorizeConsent(req, mockRes, mockNext))
      expect(mockNext.calledOnce).to.be.true
    })

    it('should include PKCE params in code generation', async () => {
      mockOAuthAppService.getAppByClientId.resolves({ orgId: 'o1',
        allowedScopes: ['org:read'],
        createdBy: { toString: () => 'u1' },
      })
      mockAuthCodeService.generateCode.resolves('code-1')
      const req = {
        body: {
          client_id: 'cid', redirect_uri: 'https://example.com/cb',
          scope: 'org:read', state: 'state1', consent: 'granted',
          code_challenge: 'ch', code_challenge_method: 'S256',
        },
        user: { userId: 'u1', orgId: 'o1' },
      } as any

      await asCaller(req, () => controller.authorizeConsent(req, mockRes, mockNext))
      expect(mockAuthCodeService.generateCode.calledOnce).to.be.true
      const args = mockAuthCodeService.generateCode.firstCall.args
      expect(args[5]).to.equal('ch')
      expect(args[6]).to.equal('S256')
    })
  })

  // -----------------------------------------------------------------------
  // token – refresh_token grant
  // -----------------------------------------------------------------------
  describe('token - refresh_token grant', () => {
    it('should return error when refresh_token is missing', async () => {
      const req = {
        body: { grant_type: 'refresh_token', client_id: 'cid' },
        headers: {},
      } as any

      await controller.token(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(400)).to.be.true
      const response = mockRes.json.firstCall.args[0]
      expect(response.error).to.equal('invalid_grant')
    })

    it('should handle refresh token successfully', async () => {
      const mockApp = { orgId: 'o1',
        isConfidential: false,
      }
      mockOAuthAppService.getAppByClientId.resolves(mockApp)
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      mockOAuthTokenService.refreshTokens.resolves({
        accessToken: 'new-at', tokenType: 'Bearer', expiresIn: 3600,
        refreshToken: 'new-rt', scope: 'org:read',
      })

      const req = {
        body: {
          grant_type: 'refresh_token',
          client_id: 'cid',
          refresh_token: 'old-rt',
        },
        headers: {},
      } as any

      await controller.token(req, mockRes, mockNext)
      expect(mockRes.json.calledOnce).to.be.true
      const response = mockRes.json.firstCall.args[0]
      expect(response.access_token).to.equal('new-at')
      expect(response.refresh_token).to.equal('new-rt')
      // AuthorizationCodeService / OAuthTokenService log the event; the controller adds no twin.
      expect(mockLogger.info.called).to.be.false
    })

    it('should require client_secret for confidential clients on refresh', async () => {
      const mockApp = { orgId: 'o1',
        isConfidential: true,
      }
      mockOAuthAppService.getAppByClientId.resolves(mockApp)
      mockOAuthAppService.isGrantTypeAllowed.returns(true)

      const req = {
        body: {
          grant_type: 'refresh_token',
          client_id: 'cid',
          refresh_token: 'rt',
        },
        headers: {},
      } as any

      await controller.token(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(401)).to.be.true
    })

    it('should pass requested scopes to refreshTokens', async () => {
      const mockApp = { orgId: 'o1', isConfidential: false }
      mockOAuthAppService.getAppByClientId.resolves(mockApp)
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      mockScopeValidatorService.parseScopes.returns(['org:read'])
      mockOAuthTokenService.refreshTokens.resolves({
        accessToken: 'at', tokenType: 'Bearer', expiresIn: 3600, scope: 'org:read',
      })

      const req = {
        body: {
          grant_type: 'refresh_token',
          client_id: 'cid',
          refresh_token: 'rt',
          scope: 'org:read',
        },
        headers: {},
      } as any

      await controller.token(req, mockRes, mockNext)
      const args = mockOAuthTokenService.refreshTokens.firstCall.args
      expect(args[2]).to.deep.equal(['org:read'])
    })

    it('refreshes against the scopes the app may grant now (the agent app is cut to MCP_SCOPES), not its stored list', async () => {
      const agent = { clientId: 'pipeshub-agent', orgId: 'o1', isConfidential: false, allowedScopes: ['user:read', 'code:write'] }
      mockOAuthAppService.getAppByClientId.resolves(agent)
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      mockOAuthDeviceService.allowedScopesOf.callsFake(() => ['user:read'])
      mockOAuthTokenService.refreshTokens.resolves({
        accessToken: 'at', tokenType: 'Bearer', expiresIn: 3600, scope: 'user:read',
      })
      const req = {
        body: { grant_type: 'refresh_token', client_id: 'pipeshub-agent', refresh_token: 'rt' },
        headers: {},
      } as any

      await controller.token(req, mockRes, mockNext)
      const [app] = mockOAuthTokenService.refreshTokens.firstCall.args
      expect(app.allowedScopes).to.deep.equal(['user:read'])
      expect(app.clientId).to.equal('pipeshub-agent')
      expect(agent.allowedScopes).to.deep.equal(['user:read', 'code:write']) // the stored app is left as it is
    })
  })

  // -----------------------------------------------------------------------
  // token – authorization_code grant additional branches
  // -----------------------------------------------------------------------
  describe('token - authorization_code grant (extended)', () => {
    it('should return error when code is missing', async () => {
      const req = {
        body: { grant_type: 'authorization_code', client_id: 'cid', redirect_uri: 'https://ex.com/cb' },
        headers: {},
      } as any

      mockOAuthAppService.getAppByClientId.resolves({ orgId: 'o1', isConfidential: false })
      mockOAuthAppService.isGrantTypeAllowed.returns(true)

      await controller.token(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(400)).to.be.true
    })

    it('should return error when redirect_uri is missing', async () => {
      const req = {
        body: { grant_type: 'authorization_code', client_id: 'cid', code: 'code' },
        headers: {},
      } as any

      mockOAuthAppService.getAppByClientId.resolves({ orgId: 'o1', isConfidential: false })
      mockOAuthAppService.isGrantTypeAllowed.returns(true)

      await controller.token(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(400)).to.be.true
    })

    it('should return error when grant type not allowed', async () => {
      const req = {
        body: { grant_type: 'authorization_code', client_id: 'cid', code: 'code', redirect_uri: 'https://ex.com/cb' },
        headers: {},
      } as any

      mockOAuthAppService.getAppByClientId.resolves({ orgId: 'o1', isConfidential: false })
      mockOAuthAppService.isGrantTypeAllowed.returns(false)

      await controller.token(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(400)).to.be.true
    })

    it('should require client_secret for confidential clients', async () => {
      const req = {
        body: { grant_type: 'authorization_code', client_id: 'cid', code: 'code', redirect_uri: 'https://ex.com/cb' },
        headers: {},
      } as any

      mockOAuthAppService.getAppByClientId.resolves({ orgId: 'o1', isConfidential: true })
      mockOAuthAppService.isGrantTypeAllowed.returns(true)

      await controller.token(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(401)).to.be.true
    })

    it('issues tokens with the scopes stored on the code, ignoring a wider scope in the token request', async () => {
      const req = {
        body: {
          grant_type: 'authorization_code', client_id: 'cid', code: 'code',
          redirect_uri: 'https://ex.com/cb', scope: 'org:read org:admin',
        },
        headers: {},
      } as any

      mockOAuthAppService.getAppByClientId.resolves({ clientId: 'cid', orgId: 'o1', isConfidential: false, allowedScopes: ['org:read'] })
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      mockAuthCodeService.exchangeCode.resolves({ userId: 'u1', orgId: 'o1', scopes: ['org:read'] })
      mockOAuthTokenService.generateTokens.resolves({
        accessToken: 'at', tokenType: 'Bearer', expiresIn: 3600, scope: 'org:read',
      })
      const chainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(null) }
      sinon.stub(Users, 'findOne').returns(chainable as any)
      sinon.stub(Org, 'findOne').returns(chainable as any)

      await controller.token(req, mockRes, mockNext)

      expect(mockOAuthTokenService.generateTokens.calledOnce).to.be.true
      expect(mockOAuthTokenService.generateTokens.firstCall.args[3]).to.deep.equal(['org:read'])
      expect(mockRes.json.firstCall.args[0].scope).to.equal('org:read')
    })

    it('refuses a code issued under a limit the app no longer has', async () => {
      const req = tokenRequest({
        grant_type: 'authorization_code', client_id: 'cid', code: 'code',
        redirect_uri: 'https://ex.com/cb',
      })
      const agreed = { apps: [], recordGroups: [], records: ['f1', 'f2'] }
      const narrowed = { apps: [], recordGroups: [], records: ['f1'] }

      mockOAuthAppService.getAppByClientId.resolves({ clientId: 'cid', orgId: 'o1', isConfidential: false, allowedScopes: ['org:read'], knowledgeLimit: narrowed })
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      mockAuthCodeService.exchangeCode.resolves({ userId: 'u1', orgId: 'o1', scopes: ['org:read'], knowledgeLimit: agreed })

      await controller.token(req, mockRes, mockNext)

      expect(mockOAuthTokenService.generateTokens.called).to.be.false
      expect(mockRes.status.calledWith(400)).to.be.true
    })

    it('issues with the limit on the code when the app limit has widened since', async () => {
      const req = tokenRequest({
        grant_type: 'authorization_code', client_id: 'cid', code: 'code',
        redirect_uri: 'https://ex.com/cb',
      })
      const agreed = { apps: [], recordGroups: [], records: ['f1'] }

      mockOAuthAppService.getAppByClientId.resolves({ clientId: 'cid', orgId: 'o1', isConfidential: false, allowedScopes: ['org:read'] })
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      mockAuthCodeService.exchangeCode.resolves({ userId: 'u1', orgId: 'o1', scopes: ['org:read'], knowledgeLimit: agreed })
      mockOAuthTokenService.generateTokens.resolves({
        accessToken: 'at', tokenType: 'Bearer', expiresIn: 3600, scope: 'org:read',
      })
      const chainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(null) }
      sinon.stub(Users, 'findOne').returns(chainable as any)
      sinon.stub(Org, 'findOne').returns(chainable as any)

      await controller.token(req, mockRes, mockNext)

      expect(mockOAuthTokenService.generateTokens.firstCall.args[7]).to.deep.include({
        recheckAppScopes: true,
        grantedKnowledgeLimit: agreed,
      })
    })

    it('issues with no limit for a code issued under none', async () => {
      const req = tokenRequest({
        grant_type: 'authorization_code', client_id: 'cid', code: 'code',
        redirect_uri: 'https://ex.com/cb',
      })

      mockOAuthAppService.getAppByClientId.resolves({ clientId: 'cid', orgId: 'o1', isConfidential: false, allowedScopes: ['org:read'] })
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      mockAuthCodeService.exchangeCode.resolves({ userId: 'u1', orgId: 'o1', scopes: ['org:read'] })
      mockOAuthTokenService.generateTokens.resolves({
        accessToken: 'at', tokenType: 'Bearer', expiresIn: 3600, scope: 'org:read',
      })
      const chainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(null) }
      sinon.stub(Users, 'findOne').returns(chainable as any)
      sinon.stub(Org, 'findOne').returns(chainable as any)

      await controller.token(req, mockRes, mockNext)

      expect(mockOAuthTokenService.generateTokens.firstCall.args[7]).to.have.property('grantedKnowledgeLimit', null)
    })

    it('issues for a code whose limit is the app limit listed in another order', async () => {
      const req = tokenRequest({
        grant_type: 'authorization_code', client_id: 'cid', code: 'code',
        redirect_uri: 'https://ex.com/cb',
      })
      const knowledgeLimit = { apps: [], recordGroups: [], records: ['f2', 'f1'] }

      mockOAuthAppService.getAppByClientId.resolves({ clientId: 'cid', orgId: 'o1', isConfidential: false, allowedScopes: ['org:read'], knowledgeLimit })
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      mockAuthCodeService.exchangeCode.resolves({
        userId: 'u1', orgId: 'o1', scopes: ['org:read'],
        knowledgeLimit: { apps: [], recordGroups: [], records: ['f1', 'f2'] },
      })
      mockOAuthTokenService.generateTokens.resolves({
        accessToken: 'at', tokenType: 'Bearer', expiresIn: 3600, scope: 'org:read',
      })
      const chainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(null) }
      sinon.stub(Users, 'findOne').returns(chainable as any)
      sinon.stub(Org, 'findOne').returns(chainable as any)

      await controller.token(req, mockRes, mockNext)

      expect(mockOAuthTokenService.generateTokens.calledOnce).to.be.true
    })

    it('drops scopes the app lost after the code was issued', async () => {
      const req = tokenRequest({
        grant_type: 'authorization_code', client_id: 'cid', code: 'code',
        redirect_uri: 'https://ex.com/cb',
      })

      mockOAuthAppService.getAppByClientId.resolves({ clientId: 'cid', orgId: 'o1', isConfidential: false, allowedScopes: ['org:read'] })
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      mockAuthCodeService.exchangeCode.resolves({ userId: 'u1', orgId: 'o1', scopes: ['org:read', 'conversation:chat'] })
      mockOAuthTokenService.generateTokens.resolves({
        accessToken: 'at', tokenType: 'Bearer', expiresIn: 3600, scope: 'org:read',
      })
      const chainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(null) }
      sinon.stub(Users, 'findOne').returns(chainable as any)
      sinon.stub(Org, 'findOne').returns(chainable as any)

      await controller.token(req, mockRes, mockNext)

      expect(mockOAuthTokenService.generateTokens.firstCall.args[3]).to.deep.equal(['org:read'])
    })

    it('records the limit the app has at consent on the code', async () => {
      const knowledgeLimit = { apps: ['a1'], recordGroups: [], records: ['f1'] }
      mockOAuthAppService.getAppByClientId.resolves({
        orgId: 'o1', allowedScopes: ['org:read'], isConfidential: true, knowledgeLimit,
      })
      mockAuthCodeService.generateCode.resolves('limited-code')
      const req = {
        body: {
          client_id: 'cid', redirect_uri: 'https://example.com/cb',
          scope: 'org:read', state: 'state1', consent: 'granted',
        },
        user: { userId: 'u1', orgId: 'o1' },
      } as any

      await asCaller(req, () => controller.authorizeConsent(req, mockRes, mockNext))

      expect(mockAuthCodeService.generateCode.firstCall.args[7]).to.deep.equal(knowledgeLimit)
    })

    // GHSA-cxgc-52jq-fcx9: the client type must reach exchangeCode so it can
    // fail closed for public clients whose code carries no challenge.
    it('passes the client type (isConfidential) to exchangeCode', async () => {
      const req = tokenRequest({
        grant_type: 'authorization_code', client_id: 'cid', code: 'code',
        redirect_uri: 'https://ex.com/cb', code_verifier: 'v'.repeat(43),
      })

      mockOAuthAppService.getAppByClientId.resolves({ clientId: 'cid', orgId: 'o1', isConfidential: false, allowedScopes: ['org:read'] })
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      mockAuthCodeService.exchangeCode.resolves({ userId: 'u1', orgId: 'o1', scopes: ['org:read'] })
      mockOAuthTokenService.generateTokens.resolves({
        accessToken: 'at', tokenType: 'Bearer', expiresIn: 3600, scope: 'org:read',
      })
      // Only the select/lean/exec chain is exercised, not the full mongoose Query.
      const chainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(null) }
      sinon.stub(Users, 'findOne').returns(chainable as Partial<ReturnType<typeof Users.findOne>> as ReturnType<typeof Users.findOne>)
      sinon.stub(Org, 'findOne').returns(chainable as Partial<ReturnType<typeof Org.findOne>> as ReturnType<typeof Org.findOne>)

      await controller.token(req, mockRes, mockNext)

      expect(mockAuthCodeService.exchangeCode.calledOnce).to.be.true
      const args = mockAuthCodeService.exchangeCode.firstCall.args
      expect(args[3]).to.equal('v'.repeat(43))
      expect(args[4]).to.equal(false)
    })
  })

  // -----------------------------------------------------------------------
  // token – client_credentials grant additional branches
  // -----------------------------------------------------------------------
  describe('token - client_credentials grant (extended)', () => {
    describe('knowledge limit', () => {
      const storedLimit = { apps: ['a1'], recordGroups: [], records: [] }

      function grant(knowledgeLimit?: typeof storedLimit) {
        mockOAuthAppService.verifyClientCredentials.resolves({
          clientId: 'cid',
          orgId: { toString: () => 'org-1' },
          allowedScopes: ['org:read'],
          isConfidential: true,
          createdBy: { toString: () => 'owner-1' },
          knowledgeLimit,
        })
        mockOAuthAppService.isGrantTypeAllowed.returns(true)
        mockOAuthTokenService.generateTokens.resolves({
          accessToken: 'at', tokenType: 'Bearer', expiresIn: 3600, scope: 'org:read',
        })
        const identity = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves({ fullName: 'Owner' }) }
        const chainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(null) }
        sinon.stub(Users, 'findOne').returns(identity as any)
        sinon.stub(Org, 'findOne').returns(chainable as any)
        return controller.token(
          tokenRequest({ grant_type: 'client_credentials', client_id: 'cid', client_secret: 'secret' }),
          mockRes,
          mockNext,
        )
      }

      afterEach(() => setClientCredentialsKnowledgeLimit(clientCredentialsKnowledgeLimitDefault))

      it('refuses a token while the app stores a limit, and mints nothing', async () => {
        await grant(storedLimit)

        expect(mockOAuthTokenService.generateTokens.called).to.equal(false)
        expect(mockRes.status.calledWith(400)).to.equal(true)
        expect(mockRes.json.firstCall.args[0].error_description).to.equal(CLIENT_CREDENTIALS_TOKEN_WITH_LIMIT_MESSAGE)
      })

      it('refuses a stored limit that names nothing, even under a policy that passes limits on', async () => {
        const tokenLimit = sinon.stub().callsFake((stored) => stored)
        setClientCredentialsKnowledgeLimit({ checkSave: () => Promise.resolve(), tokenLimit })

        await grant({ apps: [], recordGroups: [], records: [] })

        expect(tokenLimit.called).to.equal(false)
        expect(mockOAuthTokenService.generateTokens.called).to.equal(false)
        expect(mockRes.status.calledWith(400)).to.equal(true)
        expect(mockRes.json.firstCall.args[0].error_description).to.equal(CLIENT_CREDENTIALS_UNREADABLE_LIMIT_MESSAGE)
      })

      it('mints a token without a limit when the app stores none', async () => {
        await grant(undefined)

        expect(mockOAuthTokenService.generateTokens.calledOnce).to.equal(true)
        expect(mockOAuthTokenService.generateTokens.firstCall.args[0].knowledgeLimit).to.equal(undefined)
      })

      it('signs the limit the client_credentials policy gives, not the stored one', async () => {
        const given = { apps: ['given'], recordGroups: [], records: [] }
        setClientCredentialsKnowledgeLimit({ checkSave: () => Promise.resolve(), tokenLimit: () => given })

        await grant(storedLimit)

        expect(mockOAuthTokenService.generateTokens.firstCall.args[0].knowledgeLimit).to.deep.equal(given)
      })
    })

    it('should filter user-specific scopes', async () => {
      const mockApp = {
        clientId: 'cid',
        orgId: { toString: () => 'org-1' },
        allowedScopes: ['org:read', 'openid', 'profile', 'email', 'offline_access'],
        isConfidential: true,
        createdBy: { toString: () => 'owner-1' },
      }
      mockOAuthAppService.verifyClientCredentials.resolves(mockApp)
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      mockOAuthTokenService.generateTokens.resolves({
        accessToken: 'at', tokenType: 'Bearer', expiresIn: 3600, scope: 'org:read',
      })

      // The identity the grant acts as has to resolve; it is refused otherwise.
      const identity = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves({ fullName: 'Owner' }) }
      const chainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(null) }
      sinon.stub(Users, 'findOne').returns(identity as any)
      sinon.stub(Org, 'findOne').returns(chainable as any)

      const req = {
        body: { grant_type: 'client_credentials', client_id: 'cid', client_secret: 'secret' },
        headers: {},
      } as any

      await controller.token(req, mockRes, mockNext)
      // generateTokens should be called with filtered scopes (only org:read)
      const args = mockOAuthTokenService.generateTokens.firstCall.args
      expect(args[3]).to.deep.equal(['org:read'])
    })

    it('returns invalid_scope when the app only has user scopes', async () => {
      const mockApp = {
        clientId: 'cid',
        orgId: { toString: () => 'org-1' },
        allowedScopes: ['openid', 'profile', 'email', 'offline_access'],
        isConfidential: true,
        createdBy: { toString: () => 'owner-1' },
      }
      mockOAuthAppService.verifyClientCredentials.resolves(mockApp)
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      mockOAuthTokenService.generateTokens.callsFake(
        async (_app: unknown, _user: unknown, _org: unknown, scopes: string[]) => {
          if (scopes.length === 0) {
            throw new InvalidScopeError('A token must carry at least one scope')
          }
          return { accessToken: 'at', tokenType: 'Bearer', expiresIn: 3600, scope: scopes.join(' ') }
        },
      )

      const identity = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves({ fullName: 'Owner' }) }
      const chainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(null) }
      sinon.stub(Users, 'findOne').returns(identity as any)
      sinon.stub(Org, 'findOne').returns(chainable as any)

      await controller.token(
        tokenRequest({ grant_type: 'client_credentials', client_id: 'cid', client_secret: 'secret' }),
        mockRes,
        mockNext,
      )

      expect(mockOAuthTokenService.generateTokens.firstCall.args[3]).to.deep.equal([])
      expect(mockRes.status.calledWith(400)).to.be.true
      expect(mockRes.json.firstCall.args[0].error).to.equal('invalid_scope')
    })

    it('should use requested scopes when provided', async () => {
      const mockApp = {
        clientId: 'cid',
        orgId: { toString: () => 'org-1' },
        allowedScopes: ['org:read', 'document:read'],
        isConfidential: true,
        createdBy: { toString: () => 'owner-1' },
      }
      mockOAuthAppService.verifyClientCredentials.resolves(mockApp)
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      mockScopeValidatorService.parseScopes.returns(['org:read'])
      mockOAuthTokenService.generateTokens.resolves({
        accessToken: 'at', tokenType: 'Bearer', expiresIn: 3600, scope: 'org:read',
      })

      const chainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(null) }
      sinon.stub(Users, 'findOne').returns(chainable as any)
      sinon.stub(Org, 'findOne').returns(chainable as any)

      const req = {
        body: { grant_type: 'client_credentials', client_id: 'cid', client_secret: 'secret', scope: 'org:read' },
        headers: {},
      } as any

      await controller.token(req, mockRes, mockNext)
      expect(mockScopeValidatorService.validateScopesForApp.calledOnce).to.be.true
    })

    it('should look up user and org for fullName and accountType', async () => {
      const mockApp = {
        clientId: 'cid',
        orgId: { toString: () => 'org-1' },
        allowedScopes: ['org:read'],
        isConfidential: true,
        createdBy: 'creator-id',
      }
      mockOAuthAppService.verifyClientCredentials.resolves(mockApp)
      mockOAuthAppService.isGrantTypeAllowed.returns(true)
      mockOAuthTokenService.generateTokens.resolves({
        accessToken: 'at', tokenType: 'Bearer', expiresIn: 3600, scope: 'org:read',
      })

      const userChainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves({ fullName: 'Creator Name' }) }
      const orgChainable = { select: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves({ accountType: 'premium' }) }
      sinon.stub(Users, 'findOne').returns(userChainable as any)
      sinon.stub(Org, 'findOne').returns(orgChainable as any)

      const req = {
        body: { grant_type: 'client_credentials', client_id: 'cid', client_secret: 'secret' },
        headers: {},
      } as any

      await controller.token(req, mockRes, mockNext)
      const args = mockOAuthTokenService.generateTokens.firstCall.args
      expect(args[5]).to.equal('Creator Name')
      expect(args[6]).to.equal('premium')
      expect(mockRes.json.firstCall.args[0].access_token).to.equal('at')
      // AuthorizationCodeService / OAuthTokenService log the event; the controller adds no twin.
      expect(mockLogger.info.called).to.be.false
    })
  })

  // -----------------------------------------------------------------------
  // revoke – additional branches
  // -----------------------------------------------------------------------
  describe('revoke (extended)', () => {
    beforeEach(() => {
      mockOAuthAppService.getAppByClientId.resolves({ isConfidential: true })
    })

    // RFC 7009 2.2: a token the server does not know is not an error.
    it('should return 200 when the token is refused, not revoked by us', async () => {
      mockOAuthAppService.verifyClientCredentials.resolves({})
      mockOAuthTokenService.revokeToken.rejects(new NotFoundError('token not found'))
      const req = {
        body: { token: 'tok', client_id: 'cid', client_secret: 'secret' },
      } as any

      await controller.revoke(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(200)).to.be.true
    })

    it('should pass token_type_hint to revokeToken', async () => {
      mockOAuthAppService.verifyClientCredentials.resolves({})
      mockOAuthTokenService.revokeToken.resolves()
      const req = {
        body: { token: 'tok', client_id: 'cid', client_secret: 'secret', token_type_hint: 'refresh_token' },
      } as any

      await controller.revoke(req, mockRes, mockNext)
      expect(mockOAuthTokenService.revokeToken.firstCall.args[2]).to.equal('refresh_token')
    })
  })

  // -----------------------------------------------------------------------
  // introspect – additional branches
  // -----------------------------------------------------------------------
  describe('introspect (extended)', () => {
    beforeEach(() => {
      mockOAuthAppService.getAppByClientId.resolves({ isConfidential: true })
    })

    it('should return 401 for invalid client on introspection', async () => {
      mockOAuthAppService.verifyClientCredentials.rejects(new InvalidClientError('bad client'))
      const req = {
        body: { token: 'tok', client_id: 'bad', client_secret: 'secret' },
      } as any

      await controller.introspect(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(401)).to.be.true
    })
  })

  describe('deviceAuthorization', () => {
    it('should return 200 with the device payload', async () => {
      const payload = {
        device_code: 'dc',
        user_code: 'ABCD-EFGH',
        verification_uri: 'http://localhost:3000/oauth/device',
        verification_uri_complete:
          'http://localhost:3000/oauth/device?user_code=ABCD-EFGH',
        expires_in: 600,
        interval: 5,
      }
      mockOAuthDeviceService.createAuthorization.resolves(payload)
      const req = {
        body: { client_id: 'pipeshub-agent', scope: 'user:read' },
        oauthFrontendUrl: 'http://localhost:3000',
      } as any

      await controller.deviceAuthorization(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(200)).to.be.true
      expect(mockRes.json.firstCall.args[0]).to.deep.equal(payload)
      expect(
        mockOAuthDeviceService.createAuthorization.calledWith(
          'pipeshub-agent',
          'user:read',
          'http://localhost:3000',
        ),
      ).to.be.true
    })

    // A missing setting is ours: not the client's bad request, and its name stays out of the answer.
    it('should return 500 when frontendUrl is not configured', async () => {
      const req = { body: { client_id: 'cid' } } as any
      await controller.deviceAuthorization(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(500)).to.be.true
      expect(mockRes.json.firstCall.args[0].error).to.equal('server_error')
      expect(mockRes.json.firstCall.args[0].error_description).to.not.contain('frontendUrl')
      expect(mockOAuthDeviceService.createAuthorization.called).to.be.false
    })
  })

  describe('deviceConsent', () => {
    it('should reject consent values other than granted or denied', async () => {
      const req = {
        body: { user_code: 'ABCD-EFGH', consent: 'maybe' },
        user: { userId: 'u1', orgId: 'o1' },
      } as any
      await controller.deviceConsent(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(400)).to.be.true
      expect(mockOAuthDeviceService.approve.called).to.be.false
    })

    it('should approve with the authenticated user identity', async () => {
      mockOAuthDeviceService.approve.resolves()
      const req = {
        body: { user_code: 'ABCD-EFGH', consent: 'granted' },
        user: { userId: 'u1', orgId: 'o1', email: 'u@e.com' },
      } as any
      await controller.deviceConsent(req, mockRes, mockNext)
      expect(
        mockOAuthDeviceService.approve.calledWith(
          'ABCD-EFGH',
          'u1',
          'o1',
          'granted',
        ),
      ).to.be.true
      expect(mockRes.json.firstCall.args[0]).to.deep.equal({
        ok: true,
        consent: 'granted',
      })
    })
  })

  describe('deviceVerify', () => {
    it('should attach the signed-in user onto consent data', async () => {
      mockOAuthDeviceService.getConsentData.resolves({
        app: { name: 'CLI', isDynamic: false },
        scopes: [{ name: 'user:read' }],
        user: { email: '', name: undefined },
        redirectUri: '',
        state: '',
      })
      const req = {
        body: { user_code: 'ABCD-EFGH' },
        user: { userId: 'u1', orgId: 'o1', email: 'u@e.com', fullName: 'Test' },
      } as any
      await controller.deviceVerify(req, mockRes, mockNext)
      const body = mockRes.json.firstCall.args[0]
      expect(body.requiresConsent).to.equal(true)
      expect(body.consentData.user).to.deep.equal({
        email: 'u@e.com',
        name: 'Test',
      })
    })
  })

  describe('token - device_code grant', () => {
    it('should poll the device service', async () => {
      mockOAuthDeviceService.poll.resolves({
        access_token: 'at',
        token_type: 'Bearer',
        expires_in: 3600,
        refresh_token: 'rt',
        scope: 'user:read',
      })
      const req = {
        body: {
          grant_type: 'urn:ietf:params:oauth:grant-type:device_code',
          client_id: 'cid',
          device_code: 'dc',
        },
        headers: {},
      } as any
      await controller.token(req, mockRes, mockNext)
      expect(mockOAuthDeviceService.poll.calledWith('cid', undefined, 'dc')).to
        .be.true
      expect(mockRes.json.firstCall.args[0].access_token).to.equal('at')
    })

    // The endpoint has no session: the poll runs as the org that holds the device authorization.
    it('polls as the org the lookup names for the device code (PostgreSQL)', async () => {
      process.env.DOC_STORE = 'postgres'
      const asked: unknown[][] = []
      setIdentityLookup({
        resolveDeviceOrg: async (...args: unknown[]) => {
          asked.push(args)
          return 'org-b'
        },
      } as unknown as IdentityLookup)
      let bound: string | undefined
      mockOAuthDeviceService.poll.callsFake(async () => {
        bound = getCurrentOrgId()
        return { access_token: 'at', token_type: 'Bearer', expires_in: 3600, scope: 'user:read' }
      })
      try {
        await controller.token(
          tokenRequest({ grant_type: 'urn:ietf:params:oauth:grant-type:device_code', client_id: 'cid', device_code: 'dc' }),
          mockRes,
          mockNext,
        )
      } finally {
        delete process.env.DOC_STORE
        setIdentityLookup()
      }
      expect(asked).to.deep.equal([['dc', 'cid']])
      expect(bound).to.equal('org-b')
      expect(mockRes.json.firstCall.args[0].access_token).to.equal('at')
    })
  })
})
