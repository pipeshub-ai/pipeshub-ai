import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Types } from 'mongoose'
import { OAuthDcrService } from '../../../../src/modules/oauth_provider/services/oauth.dcr.service'
import { OAuthGrantType } from '../../../../src/modules/oauth_provider/schema/oauth.app.schema'
import { Org } from '../../../../src/modules/user_management/schema/org.schema'
import { Users } from '../../../../src/modules/user_management/schema/users.schema'
import { BadRequestError, ForbiddenError, ServiceUnavailableError } from '../../../../src/libs/errors/http.errors'
import { setUserRepository } from '../../../../src/libs/repositories/user'
import { setIdentityPort } from '../../../../src/libs/repositories/identity'
import { createMockLogger, createSnakeCaseLogKeyGuard, MockLogger } from '../../../helpers/mock-logger'
import { NO_APP_CREATOR, setOAuthAppRepository } from '../../../../src/libs/repositories/oauth-app'
import { setClientMetadataGetter } from '../../../../src/modules/oauth_provider/services/client_metadata_document'
import { InvalidClientError, InvalidScopeError } from '../../../../src/libs/errors/oauth.errors'
import { ScopeValidatorService } from '../../../../src/modules/oauth_provider/services/scope.validator.service'
import { mcpDiscoveryScopes } from '../../../../src/modules/oauth_provider/config/scopes.config'

const CONSENTER = { orgId: 'org-2', userId: 'user-2' }

describe('OAuthDcrService', () => {
  let service: OAuthDcrService
  let mockOAuthAppService: any
  let mockScopeValidatorService: any
  const orgId = new Types.ObjectId()
  const userId = new Types.ObjectId()
  // Every logger a test builds, for the snake_case check after it.
  const madeLoggers: MockLogger[] = []
  const newLogger = (): MockLogger => {
    const logger = createMockLogger()
    madeLoggers.push(logger)
    return logger
  }
  const snakeCaseKeys = createSnakeCaseLogKeyGuard()
  after(() => snakeCaseKeys.report())

  beforeEach(() => {
    delete process.env.PIPESHUB_ENABLE_DCR
    mockOAuthAppService = {
      createDynamicClient: sinon.stub().resolves({
        clientId: 'cid',
        clientSecret: 'secret',
        name: 'Cursor',
        redirectUris: ['http://127.0.0.1/cb'],
        allowedGrantTypes: [
          OAuthGrantType.AUTHORIZATION_CODE,
          OAuthGrantType.REFRESH_TOKEN,
        ],
        allowedScopes: ['user:read'],
      }),
    }
    mockScopeValidatorService = {
      parseScopes: sinon.stub().callsFake((s: string) => s.split(' ').filter(Boolean)),
      getAllowedScopeNamesForRole: sinon.stub().returns([
        'conversation:chat',
        'semantic:write',
        'kb:read',
        'user:read',
        'connector:read',
      ]),
    }
    service = new OAuthDcrService(
      newLogger(),
      mockOAuthAppService,
      mockScopeValidatorService,
      {
        mcpScopes: [
          'conversation:chat',
          'semantic:write',
          'kb:read',
          'user:read',
          'connector:read',
        ],
      } as any,
    )
    const orgQuery: any = {
      sort: sinon.stub().returnsThis(),
      select: sinon.stub().returnsThis(),
      lean: sinon.stub().resolves({ _id: orgId }),
    }
    sinon.stub(Org, 'findOne').returns(orgQuery)
    const userQuery: any = {
      sort: sinon.stub().returnsThis(),
      select: sinon.stub().returnsThis(),
      lean: sinon.stub().resolves({ _id: userId }),
    }
    sinon.stub(Users, 'findOne').returns(userQuery)
  })

  afterEach(function () {
    snakeCaseKeys.check(this, ...madeLoggers.splice(0))
    sinon.restore()
    setUserRepository()
    setIdentityPort()
    delete process.env.PIPESHUB_ENABLE_DCR
  })

  // Anyone may register (RFC 7591), so no person registered the client: it names none, and no user is read for it.
  it('stores a registered client in the instance organisation with no person as its creator', async () => {
    process.env.PIPESHUB_ENABLE_DCR = 'true'
    setIdentityPort({ oldestOrgId: async () => 'org-1' } as any)
    setUserRepository({
      getOldestId: async () => {
        throw new Error('no user is borrowed for a registered client')
      },
    } as any)

    await service.register({ client_name: 'Cursor', redirect_uris: ['http://127.0.0.1/cb'], scope: 'user:read' })

    const created = mockOAuthAppService.createDynamicClient.firstCall.args[0]
    expect(created.orgId).to.equal('org-1')
    expect(created.createdBy).to.equal(NO_APP_CREATOR)
  })

  it('stores a registered client in the organisation it is given, and refuses before the instance has one', async () => {
    process.env.PIPESHUB_ENABLE_DCR = 'true'
    const placed = new OAuthDcrService(
      newLogger(), mockOAuthAppService, mockScopeValidatorService,
      { mcpScopes: ['user:read'] } as any,
      async () => 'org-9',
    )
    await placed.register({ client_name: 'Cursor', redirect_uris: ['http://127.0.0.1/cb'], scope: 'user:read' })
    expect(mockOAuthAppService.createDynamicClient.firstCall.args[0].orgId).to.equal('org-9')

    const empty = new OAuthDcrService(
      newLogger(), mockOAuthAppService, mockScopeValidatorService,
      { mcpScopes: ['user:read'] } as any,
      async () => null,
    )
    const error = await empty
      .register({ client_name: 'Cursor', redirect_uris: ['http://127.0.0.1/cb'], scope: 'user:read' })
      .catch((e: unknown) => e)
    // Not the client's metadata: the instance is not set up yet, so the client may retry (503).
    expect(error).to.be.instanceOf(ServiceUnavailableError)
  })

  it('should register a public client without returning a secret', async () => {
    process.env.PIPESHUB_ENABLE_DCR = 'true'
    const result = await service.register({
      client_name: 'Cursor',
      redirect_uris: ['http://127.0.0.1/cb'],
      token_endpoint_auth_method: 'none',
      scope: 'user:read',
    })
    expect(result.client_id).to.equal('cid')
    expect(result.client_secret).to.equal(undefined)
    expect(result.token_endpoint_auth_method).to.equal('none')
    expect(result.response_types).to.deep.equal(['code'])
    expect(mockOAuthAppService.createDynamicClient.firstCall.args[0].isConfidential).to.be.false
  })

  it('offers a client that names no scope the agent preset as far as MCP_SCOPES allows, leaving out code:write when it is not enabled', async () => {
    process.env.PIPESHUB_ENABLE_DCR = 'true'
    mockScopeValidatorService.getAllowedScopeNamesForRole.returns(['conversation:chat', 'kb:read', 'code:write'])
    ;(service as any).appConfig.mcpScopes = ['conversation:chat', 'kb:read']
    const result = await service.register({
      client_name: 'Cursor',
      redirect_uris: ['http://127.0.0.1/cb'],
      token_endpoint_auth_method: 'none',
    })
    expect(result.client_id).to.equal('cid')
    const granted = mockOAuthAppService.createDynamicClient.firstCall.args[0].allowedScopes
    expect(granted).to.not.include('code:write')
    expect(granted).to.include.members(['conversation:chat', 'kb:read'])
    // asked for by name and not enabled: still refused
    try {
      await service.register({ client_name: 'x', redirect_uris: ['http://127.0.0.1/cb'], token_endpoint_auth_method: 'none', scope: 'code:write' })
      expect.fail('should have thrown')
    } catch (e) {
      expect((e as Error).message).to.contain('not in MCP_SCOPES')
    }
  })

  // The MCP_SCOPES that backend/env.template and the Compose files ship.
  const shippedMcpScopes = 'openid,profile,email,offline_access,semantic:read,semantic:write,conversation:write,conversation:read,conversation:chat,kb:read,kb:write,kb:upload,team:read,user:read,usergroup:read,config:read,agent:read,agent:execute,connector:read,connector:write,connector:sync,code:read,project:read,project:write,project:delete'.split(',')

  // Cursor registers with no scope and then asks /authorize for everything in scopes_supported.
  it('gives a client that names no scope every scope discovery advertises, so its /authorize request is refused nothing and it can refresh', async () => {
    process.env.PIPESHUB_ENABLE_DCR = 'true'
    const realScopes = new ScopeValidatorService()
    mockScopeValidatorService.getAllowedScopeNamesForRole.callsFake((isAdmin: boolean) => realScopes.getAllowedScopeNamesForRole(isAdmin))
    ;(service as any).appConfig.mcpScopes = shippedMcpScopes

    await service.register({ client_name: 'Cursor', redirect_uris: ['http://localhost:8787/callback'] })

    const allowed: string[] = mockOAuthAppService.createDynamicClient.firstCall.args[0].allowedScopes
    expect(allowed).to.include('offline_access')
    const scopesSupported = mcpDiscoveryScopes(shippedMcpScopes)
    expect(allowed).to.include.members(scopesSupported)
    const { notGranted } = realScopes.resolveGrantedScopes(scopesSupported, allowed)
    expect(notGranted).to.deep.equal([])
  })

  it('keeps a client that names no scope inside MCP_SCOPES, leaving out offline_access when the operator has not enabled it', async () => {
    process.env.PIPESHUB_ENABLE_DCR = 'true'
    mockScopeValidatorService.getAllowedScopeNamesForRole.returns(['offline_access', 'kb:read', 'agent:read'])
    ;(service as any).appConfig.mcpScopes = ['kb:read', 'agent:read']

    await service.register({ client_name: 'Cursor', redirect_uris: ['http://127.0.0.1/cb'] })

    expect(mockOAuthAppService.createDynamicClient.firstCall.args[0].allowedScopes).to.have.members(['kb:read', 'agent:read'])
  })

  it('leaves out of the no-scope default a scope a member may not hold instead of refusing the registration', async () => {
    process.env.PIPESHUB_ENABLE_DCR = 'true'
    mockScopeValidatorService.getAllowedScopeNamesForRole.returns(['offline_access', 'kb:read'])
    ;(service as any).appConfig.mcpScopes = ['offline_access', 'kb:read', 'config:read']

    await service.register({ client_name: 'Cursor', redirect_uris: ['http://127.0.0.1/cb'] })

    expect(mockOAuthAppService.createDynamicClient.firstCall.args[0].allowedScopes).to.have.members(['offline_access', 'kb:read'])
  })

  it('should omit response_types code when authorization_code is not granted', async () => {
    process.env.PIPESHUB_ENABLE_DCR = 'true'
    mockOAuthAppService.createDynamicClient.resolves({
      clientId: 'cid',
      clientSecret: 'secret',
      name: 'CLI',
      redirectUris: [],
      allowedGrantTypes: [OAuthGrantType.REFRESH_TOKEN],
      allowedScopes: ['user:read'],
    })
    const result = await service.register({
      client_name: 'CLI',
      grant_types: ['refresh_token'],
      token_endpoint_auth_method: 'none',
      scope: 'user:read',
    })
    expect(result.response_types).to.deep.equal([])
    expect(result.grant_types).to.deep.equal([OAuthGrantType.REFRESH_TOKEN])
  })

  it('should reject response_type code without authorization_code', async () => {
    process.env.PIPESHUB_ENABLE_DCR = 'true'
    try {
      await service.register({
        client_name: 'CLI',
        grant_types: ['refresh_token'],
        response_types: ['code'],
      })
      expect.fail('should have thrown')
    } catch (err) {
      expect(err).to.be.instanceOf(BadRequestError)
    }
  })

  it('should reject unsupported response_types', async () => {
    process.env.PIPESHUB_ENABLE_DCR = 'true'
    try {
      await service.register({
        client_name: 'Cursor',
        response_types: ['token'],
      })
      expect.fail('should have thrown')
    } catch (err) {
      expect(err).to.be.instanceOf(BadRequestError)
    }
  })

  it('should reject client_credentials', async () => {
    process.env.PIPESHUB_ENABLE_DCR = 'true'
    try {
      await service.register({
        grant_types: ['client_credentials'],
        client_name: 'bad',
      })
      expect.fail('should have thrown')
    } catch (err) {
      expect(err).to.be.instanceOf(BadRequestError)
    }
  })

  it('should refuse when DCR is disabled', async () => {
    process.env.PIPESHUB_ENABLE_DCR = 'false'
    try {
      await service.register({ client_name: 'Cursor' })
      expect.fail('should have thrown')
    } catch (err) {
      expect(err).to.be.instanceOf(ForbiddenError)
    }
  })

  it('registers when PIPESHUB_ENABLE_DCR is unset or anything but false', async () => {
    for (const value of [undefined, '', 'true', 'FALSE', '0']) {
      if (value === undefined) delete process.env.PIPESHUB_ENABLE_DCR
      else process.env.PIPESHUB_ENABLE_DCR = value
      mockOAuthAppService.createDynamicClient.resetHistory()
      const result = await service.register({
        client_name: 'Cursor',
        redirect_uris: ['http://127.0.0.1/cb'],
        token_endpoint_auth_method: 'none',
        scope: 'user:read',
      })
      expect(result.client_id, String(value)).to.equal('cid')
      expect(mockOAuthAppService.createDynamicClient.calledOnce, String(value)).to.be.true
    }
  })

  describe('resolveAuthorizeClient (client ID metadata documents)', () => {
    const CID = 'https://client.example.com/oauth/metadata.json'
    const doc = {
      client_id: CID,
      client_name: 'Example Client',
      client_uri: 'https://client.example.com',
      redirect_uris: ['http://localhost/callback'],
      grant_types: ['authorization_code', 'refresh_token', 'urn:ietf:params:oauth:grant-type:device_code'],
      token_endpoint_auth_method: 'none',
      scope: 'user:read kb:read',
    }
    let stored: any
    let setDynamicGrant: sinon.SinonStub

    beforeEach(() => {
      delete process.env.PIPESHUB_ENABLE_CIMD
      stored = null
      setDynamicGrant = sinon.stub().resolves()
      setClientMetadataGetter(async () => JSON.stringify(doc))
      setOAuthAppRepository({ findLiveByClientId: async () => stored, setDynamicGrant } as any)
      setIdentityPort({ oldestOrgId: async () => 'org-1' } as any)
      setUserRepository({ getOldestId: async () => 'user-1' } as any)
      mockOAuthAppService.validateDcrRedirectUris = sinon.stub()
      mockOAuthAppService.getAppByClientId = sinon.stub().callsFake(async (id: string) => {
        if (id !== CID || !stored) throw new InvalidClientError('Invalid client_id')
        return stored
      })
      mockOAuthAppService.createDynamicClient = sinon.stub().callsFake(async (p: any) => {
        stored = { ...p, _id: 'app-1', name: 'stored name', isDynamic: true, status: 'active' }
        return stored
      })
    })

    afterEach(() => {
      setClientMetadataGetter()
      setOAuthAppRepository()
      delete process.env.PIPESHUB_ENABLE_CIMD
    })

    it('stores nothing until store(), then a public dynamic app under the URL', async () => {
      const { app, store } = await service.resolveAuthorizeClient(CID, 'o1')

      expect(mockOAuthAppService.createDynamicClient.called).to.be.false
      expect(app.clientId).to.equal(CID)
      expect(app.name).to.equal('Example Client')
      expect(app.isDynamic).to.be.true
      expect(app.allowedScopes).to.deep.equal(['user:read', 'kb:read'])
      expect(mockOAuthAppService.validateDcrRedirectUris.calledWith(doc.redirect_uris)).to.be.true

      await store(CONSENTER)
      const created = mockOAuthAppService.createDynamicClient.firstCall.args[0]
      expect(created.clientId).to.equal(CID)
      expect(created.isConfidential).to.be.false
      // The person who consented brought the client in: it is theirs and their organisation's, not a borrowed user's.
      expect(created.orgId).to.equal(CONSENTER.orgId)
      expect(created.createdBy).to.equal(CONSENTER.userId)
      expect(created.allowedGrantTypes).to.deep.equal([
        OAuthGrantType.AUTHORIZATION_CODE,
        OAuthGrantType.REFRESH_TOKEN,
      ])
      expect(created.allowedScopes).to.deep.equal(['user:read', 'kb:read'])
    })

    it('stores a metadata document client in the organisation it is given for the person who consented', async () => {
      const asked: unknown[] = []
      const logger = newLogger()
      const placed = new OAuthDcrService(
        logger, mockOAuthAppService, mockScopeValidatorService,
        (service as any).appConfig,
        async (consenter?: unknown) => {
          asked.push(consenter)
          return 'org-shared'
        },
      )
      const { store } = await placed.resolveAuthorizeClient(CID, 'o1')
      await store(CONSENTER)

      expect(asked).to.deep.equal([CONSENTER])
      const created = mockOAuthAppService.createDynamicClient.firstCall.args[0]
      expect(created.orgId).to.equal('org-shared')
      expect(created.createdBy).to.equal(CONSENTER.userId)
      expect(logger.info.args).to.deep.include([
        'Stored client from its metadata document',
        { client_id: CID },
      ])
    })

    it('allows refresh_token when the document names no grant types', async () => {
      setClientMetadataGetter(async () => JSON.stringify({ ...doc, grant_types: undefined }))
      const { app } = await service.resolveAuthorizeClient(CID, 'o1')
      expect(app.allowedGrantTypes).to.deep.equal([
        OAuthGrantType.AUTHORIZATION_CODE,
        OAuthGrantType.REFRESH_TOKEN,
      ])
    })

    it('reuses the stored app and overlays the document fetched now', async () => {
      stored = {
        _id: 'app-1',
        orgId: 'org-1',
        clientId: CID,
        name: 'old name',
        redirectUris: ['http://localhost/old'],
        allowedScopes: ['user:read', 'kb:read'],
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE, OAuthGrantType.REFRESH_TOKEN],
        isDynamic: true,
      }

      const { app } = await service.resolveAuthorizeClient(CID, 'o1')

      expect(mockOAuthAppService.createDynamicClient.called).to.be.false
      expect(setDynamicGrant.called).to.be.false
      expect(app.name).to.equal('Example Client')
      expect(app.redirectUris).to.deep.equal(['http://localhost/callback'])
      expect(app.homepageUrl).to.equal('https://client.example.com')
    })

    it('narrows a stored app to what the document and the instance allow now', async () => {
      stored = {
        _id: 'app-1',
        orgId: 'org-1',
        clientId: CID,
        allowedScopes: ['user:read', 'kb:read', 'kb:write'],
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE, OAuthGrantType.REFRESH_TOKEN],
        isDynamic: true,
      }

      const { app } = await service.resolveAuthorizeClient(CID, 'o1')

      expect(app.allowedScopes).to.deep.equal(['user:read', 'kb:read'])
      expect(setDynamicGrant.calledOnceWith('org-1', 'app-1', {
        allowedScopes: ['user:read', 'kb:read'],
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE, OAuthGrantType.REFRESH_TOKEN],
      })).to.be.true
    })

    it('finds the app another request stored when its own create loses the race', async () => {
      mockOAuthAppService.createDynamicClient = sinon.stub().callsFake(async () => {
        stored = { clientId: CID, name: 'n', redirectUris: [], isDynamic: true }
        throw new Error('Duplicate key')
      })
      const { store } = await service.resolveAuthorizeClient(CID, 'o1')
      const app = await store(CONSENTER)
      expect(app.clientId).to.equal(CID)
    })

    it('gives a document without a scope the /mcp tool scopes, refresh included', async () => {
      setClientMetadataGetter(async () => JSON.stringify({ ...doc, scope: undefined }))
      ;(service as any).appConfig.mcpScopes = ['openid', 'offline_access', 'kb:read', 'user:read', 'org:admin']
      mockScopeValidatorService.getAllowedScopeNamesForRole.returns(['offline_access', 'kb:read', 'user:read'])

      const { app } = await service.resolveAuthorizeClient(CID, 'o1')

      expect(app.allowedScopes).to.deep.equal(['offline_access', 'kb:read', 'user:read'])
    })

    // ChatGPT's document names no scope and its /authorize asks for openid and email; a DCR client that names them gets them.
    it('gives a document without a scope the identity scopes a member may hold, so its consent page grants openid and email', async () => {
      setClientMetadataGetter(async () => JSON.stringify({ ...doc, scope: undefined }))
      const validator = new ScopeValidatorService()
      const real = new OAuthDcrService(newLogger(), mockOAuthAppService, validator, {
        mcpScopes: shippedMcpScopes,
      } as any)

      const { app } = await real.resolveAuthorizeClient(CID, 'o1')

      expect(app.allowedScopes).to.include.members(['openid', 'profile', 'email'])
      expect(app.allowedScopes).to.not.include('usergroup:read')
      const { notGranted } = validator.resolveGrantedScopes(
        ['openid', 'email', 'offline_access', 'kb:read'],
        app.allowedScopes,
      )
      expect(notGranted).to.deep.equal([])
    })

    it('leaves an identity scope out of the no-scope default when MCP_SCOPES leaves it out', async () => {
      setClientMetadataGetter(async () => JSON.stringify({ ...doc, scope: undefined }))
      ;(service as any).appConfig.mcpScopes = ['openid', 'profile', 'offline_access', 'kb:read']
      mockScopeValidatorService.getAllowedScopeNamesForRole.returns(['openid', 'profile', 'email', 'offline_access', 'kb:read'])

      const { app } = await service.resolveAuthorizeClient(CID, 'o1')

      expect(app.allowedScopes).to.deep.equal(['openid', 'profile', 'offline_access', 'kb:read'])
    })

    it('widens a stored no-scope client to the identity scopes at its next authorization', async () => {
      setClientMetadataGetter(async () => JSON.stringify({ ...doc, scope: undefined }))
      ;(service as any).appConfig.mcpScopes = ['openid', 'email', 'offline_access', 'kb:read']
      mockScopeValidatorService.getAllowedScopeNamesForRole.returns(['openid', 'email', 'offline_access', 'kb:read'])
      stored = {
        _id: 'app-1',
        orgId: 'org-1',
        clientId: CID,
        allowedScopes: ['offline_access', 'kb:read'],
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE, OAuthGrantType.REFRESH_TOKEN],
        isDynamic: true,
      }

      const { app } = await service.resolveAuthorizeClient(CID, 'o1')

      expect(app.allowedScopes).to.deep.equal(['openid', 'email', 'offline_access', 'kb:read'])
      expect(setDynamicGrant.calledOnceWith('org-1', 'app-1', {
        allowedScopes: ['openid', 'email', 'offline_access', 'kb:read'],
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE, OAuthGrantType.REFRESH_TOKEN],
      })).to.be.true
    })

    it('refuses a document that names only a retired scope instead of giving it the default', async () => {
      setClientMetadataGetter(async () => JSON.stringify({ ...doc, scope: 'config:write' }))
      try {
        await service.resolveAuthorizeClient(CID, 'o1')
        expect.fail('should have thrown')
      } catch (e) {
        expect(e).to.be.instanceOf(InvalidScopeError)
      }
      expect(setDynamicGrant.called).to.be.false
      expect(mockOAuthAppService.createDynamicClient.called).to.be.false
    })

    it('surfaces a create failure that is not a lost race', async () => {
      mockOAuthAppService.createDynamicClient = sinon.stub().rejects(new Error('db down'))
      const { store } = await service.resolveAuthorizeClient(CID, 'o1')
      try {
        await store(CONSENTER)
        expect.fail('should have thrown')
      } catch (e) {
        expect((e as Error).message).to.equal('db down')
      }
    })

    it('rejects a document without the authorization_code grant', async () => {
      setClientMetadataGetter(async () => JSON.stringify({ ...doc, grant_types: ['refresh_token'] }))
      try {
        await service.resolveAuthorizeClient(CID, 'o1')
        expect.fail('should have thrown')
      } catch (e) {
        expect(e).to.be.instanceOf(InvalidClientError)
      }
      expect(mockOAuthAppService.createDynamicClient.called).to.be.false
    })

    it('looks the client id up as a registered client when CIMD is off', async () => {
      process.env.PIPESHUB_ENABLE_CIMD = 'false'
      mockOAuthAppService.getAppForOrg = sinon.stub().rejects(new InvalidClientError('Invalid client_id'))
      let fetched = false
      setClientMetadataGetter(async () => {
        fetched = true
        return JSON.stringify(doc)
      })
      try {
        await service.resolveAuthorizeClient(CID, 'o1')
        expect.fail('should have thrown')
      } catch (e) {
        expect(e).to.be.instanceOf(InvalidClientError)
      }
      expect(fetched).to.be.false
    })

    it('refuses a metadata document client at the token endpoint when CIMD is off, without fetching', async () => {
      process.env.PIPESHUB_ENABLE_CIMD = 'false'
      let fetched = false
      setClientMetadataGetter(async () => {
        fetched = true
        return JSON.stringify(doc)
      })
      try {
        await service.authenticateMetadataClient(CID, {})
        expect.fail('should have thrown')
      } catch (e) {
        expect(e).to.be.instanceOf(InvalidClientError)
        expect((e as Error).message).to.include('turned off')
      }
      expect(fetched).to.be.false
      // A registered client is not affected.
      await service.authenticateMetadataClient('abc', {})
    })

    it('lets a none metadata document client through the token endpoint without an assertion', async () => {
      setClientMetadataGetter(async () => JSON.stringify(doc))
      await service.authenticateMetadataClient(CID, {})
    })

    it('passes a plain client id to the registered-client lookup of the caller\'s workspace', async () => {
      mockOAuthAppService.getAppForOrg = sinon.stub().resolves({ clientId: 'abc' })
      const { app, store } = await service.resolveAuthorizeClient('abc', 'o1')
      expect(mockOAuthAppService.getAppForOrg.calledOnceWith('abc', 'o1')).to.be.true
      expect(app.clientId).to.equal('abc')
      expect(await store(CONSENTER)).to.equal(app)
    })
  })
})
