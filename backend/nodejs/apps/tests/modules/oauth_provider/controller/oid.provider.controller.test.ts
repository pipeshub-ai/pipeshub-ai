import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import crypto from 'crypto'
import { OIDCProviderController } from '../../../../src/modules/oauth_provider/controller/oid.provider.controller'
import { asRequestUser } from '../../../helpers/request-org-context'
import { Logger } from '../../../../src/libs/services/logger.service'

describe('OIDCProviderController', () => {
  let controller: OIDCProviderController
  let mockOAuthTokenService: any
  let mockScopeValidatorService: any
  let mockAppConfig: any
  let mockFirstPartyDeviceAppService: any
  let mockRes: any
  let mockNext: any

  beforeEach(() => {
    delete process.env.PIPESHUB_ENABLE_DCR
    delete process.env.PIPESHUB_ENABLE_DEVICE_GRANT
    mockOAuthTokenService = {
      mcpResource: 'http://localhost:3000/mcp',
      getAlgorithm: sinon.stub().returns('HS256'),
      getPublicKey: sinon.stub().returns(undefined),
      getKeyId: sinon.stub().returns(undefined),
      verifyAccessToken: sinon.stub(),
    }
    mockScopeValidatorService = {
      getAllScopes: sinon.stub().returns([
        { name: 'org:read', description: 'Read org', category: 'Organization', requiresUserConsent: true },
      ]),
    }
    mockAppConfig = {
      oauthIssuer: 'http://localhost:3000',
      mcpScopes: ['org:read'],
    }
    mockFirstPartyDeviceAppService = {
      getOrCreate: sinon.stub().resolves('pipeshub-agent'),
    }
    // Built with discovery offered, so the shared discovery logic is
    // exercised; the answer when it is not offered has its own test below.
    controller = new OIDCProviderController(
      mockOAuthTokenService,
      mockScopeValidatorService,
      mockAppConfig,
      mockFirstPartyDeviceAppService,
      true,
    )
    mockRes = { json: sinon.stub(), status: sinon.stub().returnsThis(), setHeader: sinon.stub() }
    mockNext = sinon.stub()
  })

  afterEach(() => {
    sinon.restore()
    delete process.env.PIPESHUB_ENABLE_DCR
    delete process.env.PIPESHUB_ENABLE_DEVICE_GRANT
  })

  describe('openidConfiguration', () => {
    it('should return valid OIDC configuration', async () => {
      await controller.openidConfiguration({} as any, mockRes, mockNext)
      const config = mockRes.json.firstCall.args[0]
      expect(config.issuer).to.equal('http://localhost:3000')
      expect(config.authorization_endpoint).to.include('/authorize')
      expect(config.token_endpoint).to.include('/token')
      expect(config.userinfo_endpoint).to.include('/userinfo')
      // Only what userinfo gives.
      expect(config.claims_supported).to.have.members([
        'sub', 'user_id', 'name', 'given_name', 'family_name', 'updated_at', 'email', 'email_verified',
      ])
      // The MCP SDK's client refuses a discovery document without it.
      expect(config.id_token_signing_alg_values_supported).to.be.an('array').that.is.not.empty
      expect(config.response_types_supported).to.deep.equal(['code'])
      expect(config.grant_types_supported).to.include('authorization_code')
      // Advertised where delegation exists.
      expect(config.grant_types_supported).to.include(
        'urn:ietf:params:oauth:grant-type:token-exchange',
      )
      expect(config.grant_types_supported).to.include(
        'urn:ietf:params:oauth:grant-type:device_code',
      )
      expect(config.registration_endpoint).to.include('/register')
      expect(config.device_authorization_endpoint).to.include(
        '/device_authorization',
      )
      expect(config.token_endpoint_auth_methods_supported).to.include('none')
      expect(config.revocation_endpoint_auth_methods_supported).to.deep.equal([
        'none',
        'client_secret_basic',
        'client_secret_post',
      ])
      expect(config.introspection_endpoint_auth_methods_supported).to.deep.equal([
        'none',
        'client_secret_basic',
        'client_secret_post',
      ])
    })

    it('does not advertise delegation where the edition does not offer it', async () => {
      const community = new OIDCProviderController(
        mockOAuthTokenService,
        mockScopeValidatorService,
        mockAppConfig,
        mockFirstPartyDeviceAppService,
        false,
      )

      await community.openidConfiguration({} as any, mockRes, mockNext)
      const config = mockRes.json.firstCall.args[0]

      // Listing a grant the token endpoint will always refuse would send an
      // integrator down a road that ends in an error.
      expect(config.grant_types_supported).to.not.include(
        'urn:ietf:params:oauth:grant-type:token-exchange',
      )
      // The rest of discovery is unchanged.
      expect(config.grant_types_supported).to.include('authorization_code')
      expect(config.code_challenge_methods_supported).to.deep.equal(['S256'])
      expect(config.pipeshub_device_client_id).to.equal('pipeshub-agent')
    })

    it('should omit pipeshub_device_client_id when the instance has no org yet', async () => {
      mockFirstPartyDeviceAppService.getOrCreate.resolves(null)
      await controller.openidConfiguration({} as any, mockRes, mockNext)
      const config = mockRes.json.firstCall.args[0]
      expect(config.pipeshub_device_client_id).to.equal(undefined)
      expect(config.device_authorization_endpoint).to.include(
        '/device_authorization',
      )
    })

    it('should advertise registration_endpoint by default', async () => {
      await controller.openidConfiguration({} as any, mockRes, mockNext)
      const config = mockRes.json.firstCall.args[0]
      expect(config.registration_endpoint).to.include('/register')
    })

    it('should omit registration_endpoint when DCR is disabled', async () => {
      process.env.PIPESHUB_ENABLE_DCR = 'false'
      await controller.openidConfiguration({} as any, mockRes, mockNext)
      const config = mockRes.json.firstCall.args[0]
      expect(config.registration_endpoint).to.equal(undefined)
    })

    it('advertises client ID metadata documents unless PIPESHUB_ENABLE_CIMD is false', async () => {
      const saved = process.env.PIPESHUB_ENABLE_CIMD
      try {
        delete process.env.PIPESHUB_ENABLE_CIMD
        await controller.openidConfiguration({} as any, mockRes, mockNext)
        expect(mockRes.json.lastCall.args[0].client_id_metadata_document_supported).to.equal(true)
        process.env.PIPESHUB_ENABLE_CIMD = 'false'
        await controller.openidConfiguration({} as any, mockRes, mockNext)
        expect(mockRes.json.lastCall.args[0].client_id_metadata_document_supported).to.equal(undefined)
      } finally {
        if (saved === undefined) delete process.env.PIPESHUB_ENABLE_CIMD
        else process.env.PIPESHUB_ENABLE_CIMD = saved
      }
    })

    it('should omit device grant metadata when the device grant is disabled', async () => {
      process.env.PIPESHUB_ENABLE_DEVICE_GRANT = 'false'
      await controller.openidConfiguration({} as any, mockRes, mockNext)
      const config = mockRes.json.firstCall.args[0]
      expect(config.device_authorization_endpoint).to.equal(undefined)
      expect(config.grant_types_supported).to.not.include(
        'urn:ietf:params:oauth:grant-type:device_code',
      )
      expect(config.pipeshub_device_client_id).to.equal(undefined)
      expect(mockFirstPartyDeviceAppService.getOrCreate.called).to.be.false
    })

    it('should advertise registration_endpoint for any value but false', async () => {
      for (const value of ['', 'true', 'FALSE', '0', 'off']) {
        process.env.PIPESHUB_ENABLE_DCR = value
        mockRes.json.resetHistory()
        await controller.openidConfiguration({} as any, mockRes, mockNext)
        const config = mockRes.json.firstCall.args[0]
        expect(config.registration_endpoint, value).to.include('/register')
      }
    })
  })

  describe('oauthProtectedResource', () => {
    it('should return protected resource metadata', async () => {
      await controller.oauthProtectedResource({} as any, mockRes, mockNext)
      const meta = mockRes.json.firstCall.args[0]
      expect(meta.resource).to.include('/mcp')
      expect(meta.authorization_servers).to.deep.equal(['http://localhost:3000'])
      expect(meta.bearer_methods_supported).to.deep.equal(['header'])
      expect(meta.pipeshub_device_client_id).to.equal('pipeshub-agent')
    })

    it('should list only the MCP_SCOPES the MCP tools use', async () => {
      mockAppConfig.mcpScopes = ['openid', 'email', 'offline_access', 'semantic:write', 'conversation:write', 'kb:read']
      await controller.oauthProtectedResource({} as any, mockRes, mockNext)
      const meta = mockRes.json.firstCall.args[0]
      expect(meta.scopes_supported).to.deep.equal(['offline_access', 'semantic:write', 'kb:read'])
    })

    it('should omit pipeshub_device_client_id when the device grant is disabled', async () => {
      process.env.PIPESHUB_ENABLE_DEVICE_GRANT = 'false'
      await controller.oauthProtectedResource({} as any, mockRes, mockNext)
      const meta = mockRes.json.firstCall.args[0]
      expect(meta.pipeshub_device_client_id).to.equal(undefined)
      expect(mockFirstPartyDeviceAppService.getOrCreate.called).to.be.false
    })
  })

  // /auth.md: an agent's instructions for getting a credential, built from the same settings as discovery.
  describe('authMd', () => {
    const md = async (extra: (origin: string) => string[] = () => []) => {
      const res = { type: sinon.stub().returnsThis(), send: sinon.stub() }
      await controller.authMd({} as any, res as any, mockNext, extra)
      expect(res.type.firstCall.args[0]).to.include('text/markdown')
      return res.send.firstCall.args[0] as string
    }

    it('gives the device sign-in with this instance\'s client id and endpoints, and the MCP endpoint', async () => {
      const out = await md()
      expect(out).to.include('client_id=pipeshub-agent')
      expect(out).to.include('http://localhost:3000/api/v1/oauth2/device_authorization')
      expect(out).to.include('pipeshub login --url http://localhost:3000 --no-wait')
      expect(out).to.include('`http://localhost:3000/mcp`')
      expect(out).to.include('resource_metadata="http://localhost:3000/.well-known/oauth-protected-resource/mcp"')
    })

    // The scope is spelled out: the listed scopes, plus offline_access only where it is offered, so the token can refresh.
    it('gives a raw device sign-in the exact scope, with offline_access only where it is offered', async () => {
      mockAppConfig.mcpScopes = ['offline_access', 'kb:read', 'semantic:write']
      let out = await md()
      expect(out).to.include('`scope=semantic:write kb:read offline_access`')
      expect(out).to.include('plus `offline_access` so it can refresh')
      expect(out).to.include('comes with a refresh token')
      expect(out).to.include('grant_type=refresh_token')
      // Refresh tokens rotate; reusing a spent one revokes the sign-in.
      expect(out).to.include('keep the `refresh_token` from the device-code response')
      expect(out).to.include('store it in place of the old one')
      // A pending poll is HTTP 400; a client that stops on 400 never finishes.
      expect(out).to.include('authorization_pending`: keep polling')
      expect(out).to.include('slow_down')
      mockAppConfig.mcpScopes = ['kb:read']
      out = await md()
      expect(out).to.include('`scope=kb:read`')
      expect(out).to.not.include('offline_access')
      expect(out).to.not.include('refresh token')
      expect(out).to.not.include('and refreshes it')
    })

    it('lists only the agent scopes this instance offers', async () => {
      mockAppConfig.mcpScopes = ['openid', 'kb:read', 'semantic:write', 'org:admin']
      const out = await md()
      expect(out).to.include('`semantic:write`, `kb:read`')
      expect(out).to.not.include('org:admin')
    })

    it('leaves out the device sign-in when it is off, and offers registration only with DCR on', async () => {
      process.env.PIPESHUB_ENABLE_DEVICE_GRANT = 'false'
      process.env.PIPESHUB_ENABLE_DCR = 'false'
      let out = await md()
      expect(out).to.not.include('device_authorization')
      expect(out).to.not.include('/register')
      expect(out).to.include('Personal access tokens')
      process.env.PIPESHUB_ENABLE_DCR = 'true'
      out = await md()
      expect(out).to.include('http://localhost:3000/api/v1/oauth2/register')
    })

    // An agent that reads only auth.md must learn the registration discovery advertises, and never one it doesn't.
    it('offers email sign-up exactly when discovery advertises agent_auth', async () => {
      const discovery = async () => {
        const res = { json: sinon.stub(), status: sinon.stub().returnsThis(), setHeader: sinon.stub() }
        await controller.openidConfiguration({} as any, res as any, mockNext)
        return res.json.firstCall.args[0]
      }
      let out = await md()
      expect((await discovery()).agent_auth).to.exist
      expect(out).to.include('`service_auth`')
      expect(out).to.include('http://localhost:3000/api/v1/agent/identity')
      expect(out).to.include('grant_type=urn:workos:agent-auth:grant-type:claim')
      expect(out).to.include('grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer')
      expect(out).to.include('lasts 30 days')
      expect(out).to.not.include('anonymous')
      // The code lapses long before the claim window: without the restart step an agent polls a dead link for a day.
      expect(out).to.include('polling keeps answering `authorization_pending` after they lapse')
      expect(out).to.include('{"claim_token": "<claim_token>", "email": "<the same email>"}')
      expect(out).to.include('`claim_attempt`')
      // A 401 sends an email sign-up back to its assertion, not to signing in again.
      expect(out).to.match(/- `401`: .*identity_assertion.*jwt-bearer/)
      process.env.PIPESHUB_ENABLE_DEVICE_GRANT = 'false'
      out = await md()
      expect((await discovery()).agent_auth).to.not.exist
      expect(out).to.not.include('/agent/identity')
      expect(out).to.not.include('service_auth')
      expect(out).to.not.include('identity_assertion')
    })

    it('adds the edition\'s sections after the built-in ways in', async () => {
      const out = await md((origin) => [`### Extra way in for ${origin}`])
      expect(out).to.include('### Extra way in for http://localhost:3000')
      expect(out.indexOf('### Extra way in')).to.be.greaterThan(out.indexOf('### A personal access token'))
    })

    it('passes a failure to next instead of answering', async () => {
      mockFirstPartyDeviceAppService.getOrCreate.rejects(new Error('db down'))
      const res = { type: sinon.stub().returnsThis(), send: sinon.stub() }
      await controller.authMd({} as any, res as any, mockNext, () => [])
      expect(mockNext.calledOnce).to.be.true
      expect(res.send.called).to.be.false
    })
  })

  describe('jwks', () => {
    it('should return empty keys for HS256', async () => {
      await controller.jwks({} as any, mockRes, mockNext)
      const jwks = mockRes.json.firstCall.args[0]
      expect(jwks.keys).to.deep.equal([])
    })

    it('should return JWK for RS256 with valid public key', async () => {
      const { publicKey } = crypto.generateKeyPairSync('rsa', {
        modulusLength: 2048,
        publicKeyEncoding: { type: 'spki', format: 'pem' },
        privateKeyEncoding: { type: 'pkcs8', format: 'pem' },
      })
      mockOAuthTokenService.getAlgorithm.returns('RS256')
      mockOAuthTokenService.getPublicKey.returns(publicKey)
      mockOAuthTokenService.getKeyId.returns('test-kid')

      await controller.jwks({} as any, mockRes, mockNext)
      const jwks = mockRes.json.firstCall.args[0]
      expect(jwks.keys).to.have.lengthOf(1)
      expect(jwks.keys[0].kty).to.equal('RSA')
      expect(jwks.keys[0].kid).to.equal('test-kid')
    })

    it('should return empty keys for RS256 without public key', async () => {
      mockOAuthTokenService.getAlgorithm.returns('RS256')
      mockOAuthTokenService.getPublicKey.returns(undefined)
      mockOAuthTokenService.getKeyId.returns(undefined)

      await controller.jwks({} as any, mockRes, mockNext)
      const jwks = mockRes.json.firstCall.args[0]
      expect(jwks.keys).to.deep.equal([])
    })
  })

  describe('userInfo', () => {
    // the OAuth middleware runs the handler in the org the token names
    const ORG = '507f1f77bcf86cd799439012'
    // getLiveById reads Users.findOne({ _id, isDeleted: false }).lean().exec()
    const stubLiveUser = (value: unknown) => {
      const Users = require('../../../../src/modules/user_management/schema/users.schema').Users
      return sinon.stub(Users, 'findOne').returns({ lean: () => ({ exec: async () => value }) } as any)
    }

    it('answers 401 for a token that names no org, without reading any account', async () => {
      const find = stubLiveUser({ _id: 'user-1', email: 'x@example.com' })
      const req = { oauth: { scopes: ['profile', 'email'], payload: { userId: 'user-1' } } } as any
      await controller.userInfo(req, mockRes, mockNext)
      expect(mockRes.status.calledWith(401)).to.be.true
      expect(find.called).to.be.false
    })

    it('should return 401 when user not found', async () => {
      const find = stubLiveUser(null)

      const req = {
        oauth: {
          scopes: ['profile', 'email'],
          payload: { userId: 'user-1', orgId: ORG },
        },
      } as any

      await asRequestUser(req.oauth.payload, () => controller.userInfo(req, mockRes, mockNext))
      expect(mockRes.status.calledWith(401)).to.be.true
      // A removed account is not read: a token minted by an exchange that finished after the removal answers no one.
      expect(find.firstCall.args[0]).to.include({ _id: 'user-1', isDeleted: false })
    })

    it('answers a failed account read 503 temporarily_unavailable and logs it once, as the bearer check does', async () => {
      const Users = require('../../../../src/modules/user_management/schema/users.schema').Users
      const failure = new Error('database unavailable')
      sinon.stub(Users, 'findOne').returns({ lean: () => ({ exec: async () => { throw failure } }) } as any)
      const logError = sinon.spy(Logger.prototype, 'error')
      const req = {
        oauth: { scopes: ['openid', 'email'], payload: { userId: 'user-1', orgId: ORG } },
      } as any

      await asRequestUser(req.oauth.payload, () => controller.userInfo(req, mockRes, mockNext))
      expect(mockRes.status.calledWith(503)).to.be.true
      expect(mockRes.json.firstCall.args[0]).to.deep.equal({
        error: 'temporarily_unavailable',
        error_description: 'The authorization server could not complete the request',
      })
      expect(logError.calledOnceWith('oauth.request.failed', { error: failure })).to.be.true
      expect(mockNext.called).to.be.false
    })

    it('answers 401 for an account of another org than the token names', async () => {
      stubLiveUser({ _id: 'user-1', orgId: '507f1f77bcf86cd799439099', email: 'x@example.com' })
      const req = {
        oauth: { scopes: ['openid', 'email'], payload: { userId: 'user-1', orgId: ORG } },
      } as any

      await asRequestUser(req.oauth.payload, () => controller.userInfo(req, mockRes, mockNext))
      expect(mockRes.status.calledWith(401)).to.be.true
      expect(mockRes.json.firstCall.args[0].error_description).to.equal('User not found')
    })

    it('answers 401 invalid_token for a disabled account, without its claims', async () => {
      stubLiveUser({ _id: 'user-1', orgId: ORG, email: 'x@example.com', isDisabled: true })
      const debug = sinon.spy(Logger.prototype, 'debug')
      const req = {
        oauth: { scopes: ['openid', 'email'], payload: { userId: 'user-1', orgId: ORG } },
      } as any

      await asRequestUser(req.oauth.payload, () => controller.userInfo(req, mockRes, mockNext))
      expect(mockRes.status.calledWith(401)).to.be.true
      expect(mockRes.json.firstCall.args[0]).to.deep.equal({
        error: 'invalid_token',
        error_description: 'This account is disabled',
      })
      // A refusal writes its one line, as every OAuth refusal does.
      expect(debug.calledWith('oauth.request.refused', { code: 'invalid_token' })).to.be.true
    })

    it('should return user info with profile and email scopes', async () => {
      const mockUser = {
        _id: 'user-1',
        orgId: ORG,
        firstName: 'John',
        lastName: 'Doe',
        email: 'john@example.com',
        hasLoggedIn: true,
        updatedAt: new Date(),
      }
      stubLiveUser(mockUser)

      const req = {
        oauth: {
          scopes: ['profile', 'email'],
          payload: { userId: 'user-1', orgId: ORG },
        },
      } as any

      await asRequestUser(req.oauth.payload, () => controller.userInfo(req, mockRes, mockNext))
      const userInfo = mockRes.json.firstCall.args[0]
      expect(userInfo.name).to.equal('John Doe')
      expect(userInfo.email).to.equal('john@example.com')
      expect(userInfo.email_verified).to.be.true
    })

    // ChatGPT keys the connected account on `sub` and refuses the connection without it.
    it('names the user in `sub` (OIDC Core 5.3.2) as well as `user_id`', async () => {
      const userInfo = await profileFor({ fullName: 'Test Person' })
      expect(userInfo.sub).to.equal('user-1')
      expect(userInfo.user_id).to.equal('user-1')
    })

    const profileFor = async (user: Record<string, unknown>) => {
      stubLiveUser({ _id: 'user-1', orgId: ORG, ...user })
      const req = {
        oauth: { scopes: ['openid', 'profile'], payload: { userId: 'user-1', orgId: ORG } },
      } as any
      await asRequestUser(req.oauth.payload, () => controller.userInfo(req, mockRes, mockNext))
      return mockRes.json.firstCall.args[0]
    }

    it('names a user who has only a full name by that full name, without guessing given or family names', async () => {
      const userInfo = await profileFor({ fullName: 'Test Person' })
      expect(userInfo.name).to.equal('Test Person')
      expect(userInfo).to.not.have.property('given_name')
      expect(userInfo).to.not.have.property('family_name')
    })

    it('prefers the first and last names over the full name when both are stored', async () => {
      const userInfo = await profileFor({ firstName: 'John', lastName: 'Doe', fullName: 'Johnny D' })
      expect(userInfo.name).to.equal('John Doe')
      expect(userInfo.given_name).to.equal('John')
      expect(userInfo.family_name).to.equal('Doe')
    })

    it('gives only the name part that is stored', async () => {
      const userInfo = await profileFor({ firstName: 'John', fullName: 'John Doe' })
      expect(userInfo.name).to.equal('John')
      expect(userInfo.given_name).to.equal('John')
      expect(userInfo).to.not.have.property('family_name')
    })

    it('gives an empty name when no name is stored', async () => {
      const userInfo = await profileFor({ fullName: '   ' })
      expect(userInfo.name).to.equal('')
      expect(userInfo).to.not.have.property('given_name')
      expect(userInfo).to.not.have.property('family_name')
    })
  })
})
