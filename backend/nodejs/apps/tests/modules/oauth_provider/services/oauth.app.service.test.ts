import 'reflect-metadata'
import { readFileSync } from 'fs'
import { join as pathJoin } from 'path'
import { expect } from 'chai'
import sinon from 'sinon'
import crypto from 'crypto'
import { Types } from 'mongoose'
import { OAuthAppService, isAppUsableInOrg } from '../../../../src/modules/oauth_provider/services/oauth.app.service'
import {
  OAuthApp,
  OAuthAppStatus,
  OAuthGrantType,
} from '../../../../src/modules/oauth_provider/schema/oauth.app.schema'
import {
  InvalidClientError,
  InvalidRedirectUriError,
} from '../../../../src/libs/errors/oauth.errors'
import { NotFoundError, BadRequestError, ConflictError, ForbiddenError } from '../../../../src/libs/errors/http.errors'
import { ALLOWED_CUSTOM_REDIRECT_URIS, PAT_APP_CLIENT_ID_PREFIX, SERVICE_TOKEN_APP_CLIENT_ID_PREFIX, FIRST_PARTY_DEVICE_CLIENT_ID } from '../../../../src/modules/oauth_provider/constants/constants'
import { Users } from '../../../../src/modules/user_management/schema/users.schema'
import { createMockLogger, createSnakeCaseLogKeyGuard } from '../../../helpers/mock-logger'

describe('OAuthAppService', () => {
  let service: OAuthAppService
  let mockLogger: any
  let mockEncryptionService: any
  let mockScopeValidatorService: any
  let mockOAuthTokenService: any

  const fakeOrgId = new Types.ObjectId().toString()
  const fakeUserId = new Types.ObjectId().toString()
  const fakeAppId = new Types.ObjectId().toString()

  beforeEach(() => {
    mockLogger = {
      info: sinon.stub(),
      warn: sinon.stub(),
      error: sinon.stub(),
      debug: sinon.stub(),
    }
    mockEncryptionService = {
      encrypt: sinon.stub().returns('encrypted-secret'),
      decrypt: sinon.stub().returns('decrypted-secret'),
    }
    mockScopeValidatorService = {
      validateRequestedScopes: sinon.stub(),
      getAllowedScopeNamesForRole: sinon.stub().returns(['org:read', 'user:read']),
    }
    mockOAuthTokenService = { revokeAllTokensForApp: sinon.stub().resolves() }
    service = new OAuthAppService(
      mockLogger,
      mockEncryptionService,
      mockScopeValidatorService,
      mockOAuthTokenService,
    )
  })

  const snakeCaseKeys = createSnakeCaseLogKeyGuard()
  after(() => snakeCaseKeys.report())

  afterEach(function () {
    snakeCaseKeys.check(this, mockLogger)
    sinon.restore()
  })

  /**
   * An app that allows client_credentials must name the service account its
   * tokens act as.
   *
   * That grant has no person in it, so without a service account the app
   * falls back to whoever created it — and an app created by an
   * administrator would carry administrator rights for as long as it exists,
   * with nothing on screen saying so. Required at creation rather than
   * offered, because a safety step nobody is asked about is one almost nobody
   * takes.
   */
  describe('client_credentials requires a service account', () => {
    const serviceAccountId = new Types.ObjectId().toString()

    function stubServiceAccount(doc: unknown) {
      return sinon.stub(Users, 'findOne').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({ exec: sinon.stub().resolves(doc) }),
        }),
      } as any)
    }

    it('refuses to create one without a service account', async () => {
      const createStub = sinon.stub(OAuthApp, 'create')

      let message = ''
      try {
        await service.createApp(fakeOrgId, fakeUserId, true, {
          name: 'Nightly export',
          allowedScopes: ['org:read'],
          allowedGrantTypes: [OAuthGrantType.CLIENT_CREDENTIALS],
        })
        expect.fail('Should have thrown')
      } catch (error: any) {
        message = error.message ?? ''
      }

      expect(message).to.contain('service account')
      // Nothing was written: the refusal comes before the app exists.
      expect(createStub.called).to.equal(false)
    })

    it('creates one bound to the service account it was given', async () => {
      stubServiceAccount({ isDisabled: false })
      const createStub = sinon
        .stub(OAuthApp, 'create')
        .resolves({ _id: new Types.ObjectId(), slug: 'x', allowedScopes: ['org:read'] } as any)

      await service.createApp(fakeOrgId, fakeUserId, true, {
        name: 'Nightly export',
        allowedScopes: ['org:read'],
        allowedGrantTypes: [OAuthGrantType.CLIENT_CREDENTIALS],
        tokenIdentityUserId: serviceAccountId,
      })

      const args = createStub.firstCall.args[0] as any
      expect(String(args.tokenIdentityUserId)).to.equal(serviceAccountId)
      // And not the creator, which is the whole point.
      expect(String(args.tokenIdentityUserId)).to.not.equal(fakeUserId)
    })

    it('refuses a disabled service account', async () => {
      stubServiceAccount({ isDisabled: true })
      const createStub = sinon.stub(OAuthApp, 'create')

      let message = ''
      try {
        await service.createApp(fakeOrgId, fakeUserId, true, {
          name: 'Nightly export',
          allowedScopes: ['org:read'],
          allowedGrantTypes: [OAuthGrantType.CLIENT_CREDENTIALS],
          tokenIdentityUserId: serviceAccountId,
        })
        expect.fail('Should have thrown')
      } catch (error: any) {
        message = error.message ?? ''
      }

      expect(message).to.contain('disabled')
      expect(createStub.called).to.equal(false)
    })

    it('refuses a colleague\'s user id, not just a missing one', async () => {
      // `kind: 'service'` is part of the lookup, so an ordinary user simply
      // is not found. Without that, this would be a way to make an app's
      // tokens act as a named person.
      stubServiceAccount(null)
      const createStub = sinon.stub(OAuthApp, 'create')

      let message = ''
      try {
        await service.createApp(fakeOrgId, fakeUserId, true, {
          name: 'Nightly export',
          allowedScopes: ['org:read'],
          allowedGrantTypes: [OAuthGrantType.CLIENT_CREDENTIALS],
          tokenIdentityUserId: new Types.ObjectId().toString(),
        })
        expect.fail('Should have thrown')
      } catch (error: any) {
        message = error.message ?? ''
      }

      // The part that tells someone what to do next, not just that it failed.
      expect(message).to.contain('Workspace \u2192 Service accounts')
      expect(createStub.called).to.equal(false)
    })

    it('refuses a member, because the binding is an admin decision', async () => {
      // Changing this later needs an administrator (userAdminCheck on
      // PUT /oauth-clients/:appId/token-identity), and creating an app does
      // not, so without this a member could set at creation what they would
      // be refused a minute later.
      const createStub = sinon.stub(OAuthApp, 'create')

      let message = ''
      try {
        await service.createApp(fakeOrgId, fakeUserId, false, {
          name: 'Nightly export',
          allowedScopes: ['org:read'],
          allowedGrantTypes: [OAuthGrantType.CLIENT_CREDENTIALS],
          tokenIdentityUserId: serviceAccountId,
        })
        expect.fail('Should have thrown')
      } catch (error: any) {
        message = error.message ?? ''
      }

      expect(message.toLowerCase()).to.contain('admin')
      expect(createStub.called).to.equal(false)
    })

    it('still lets a member create an authorization_code app', async () => {
      const createStub = sinon
        .stub(OAuthApp, 'create')
        .resolves({ _id: new Types.ObjectId(), slug: 'x', allowedScopes: ['org:read'] } as any)

      await service.createApp(fakeOrgId, fakeUserId, false, {
        name: 'A normal app',
        allowedScopes: ['org:read'],
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE],
        redirectUris: ['https://example.com/cb'],
      })

      expect(createStub.calledOnce).to.equal(true)
    })

    it('leaves authorization_code apps alone', async () => {
      const createStub = sinon
        .stub(OAuthApp, 'create')
        .resolves({ _id: new Types.ObjectId(), slug: 'x', allowedScopes: ['org:read'] } as any)

      // No service account, and no complaint: this grant acts as the person
      // who authorised it, so there is nothing to inherit.
      await service.createApp(fakeOrgId, fakeUserId, true, {
        name: 'A normal app',
        allowedScopes: ['org:read'],
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE],
        redirectUris: ['https://example.com/cb'],
      })

      const args = createStub.firstCall.args[0] as any
      expect(args.tokenIdentityUserId).to.equal(undefined)
    })
  })

  describe('validateDcrRedirectUris', () => {
    const rejects = (uri: string) =>
      expect(() => service.validateDcrRedirectUris([uri])).to.throw(InvalidRedirectUriError)

    it('accepts https, loopback http and app schemes as real clients write them', () => {
      service.validateDcrRedirectUris([
        'https://claude.ai/api/mcp/auth_callback',
        'http://127.0.0.1:33418/callback',
        'http://localhost/callback',
        'cursor://anysphere.cursor-retrieval/oauth/user-pipeshub/callback',
        'vscode://vscode.github-authentication/did-authenticate',
        'com.example.app:/oauth2redirect',
      ])
    })

    it('refuses schemes that would hand the code to something other than the client', () => {
      for (const uri of [
        'mailto:client@example.com',
        'tel:+15550100',
        'sms:+15550100',
        'javascript:alert(1)',
        'data:text/html,hi',
        'blob:https://example.com/x',
        'about:blank',
        'wss://example.com/cb',
        'ftp://example.com/cb',
        'http://example.com/cb',
      ]) {
        rejects(uri)
      }
    })
  })

  describe('createApp', () => {
    it('should create an OAuth app and return with client secret', async () => {
      const mockApp = {
        _id: new Types.ObjectId(),
        slug: 'test-app',
        clientId: 'test-client-id',
        name: 'Test App',
        description: 'A test app',
        redirectUris: ['https://example.com/callback'],
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE],
        allowedScopes: ['org:read'],
        status: OAuthAppStatus.ACTIVE,
        isConfidential: true,
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 2592000,
        createdAt: new Date(),
        updatedAt: new Date(),
      }

      const create = sinon.stub(OAuthApp, 'create').resolves(mockApp as any)

      const result = await service.createApp(fakeOrgId, fakeUserId, true, {
        name: 'Test App',
        description: 'A test app',
        allowedScopes: ['org:read'],
        redirectUris: ['https://example.com/callback'],
      })

      // The one line for the event (the controller writes none); the app's name is a label an admin chose.
      expect(mockLogger.info.args.map(([message, meta]: [string, any]) => [message, { ...meta, app_id: String(meta.app_id) }]))
        .to.deep.equal([
          ['OAuth app created', {
            app_id: String(mockApp._id),
            client_id: (create.firstCall.args[0] as any).clientId,
            org_id: fakeOrgId,
            name: 'Test App',
          }],
        ])
      expect(result).to.have.property('clientSecret')
      expect(result).to.have.property('clientId')
      expect(result.name).to.equal('Test App')
      expect(mockScopeValidatorService.validateRequestedScopes.calledOnce).to.be.true
      expect(mockEncryptionService.encrypt.calledOnce).to.be.true
    })

    it('should use default grant types when not specified', async () => {
      const mockApp = {
        _id: new Types.ObjectId(),
        slug: 'test',
        clientId: 'cid',
        name: 'Test',
        redirectUris: ['https://example.com/cb'],
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE, OAuthGrantType.REFRESH_TOKEN],
        allowedScopes: ['org:read'],
        status: OAuthAppStatus.ACTIVE,
        isConfidential: true,
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 2592000,
        createdAt: new Date(),
        updatedAt: new Date(),
      }

      const createStub = sinon.stub(OAuthApp, 'create').resolves(mockApp as any)

      await service.createApp(fakeOrgId, fakeUserId, true, {
        name: 'Test',
        allowedScopes: ['org:read'],
        redirectUris: ['https://example.com/cb'],
      })

      const createArgs = createStub.firstCall.args[0] as any
      expect(createArgs.allowedGrantTypes).to.deep.include(OAuthGrantType.AUTHORIZATION_CODE)
      expect(createArgs.allowedGrantTypes).to.deep.include(OAuthGrantType.REFRESH_TOKEN)
    })

    it('should throw BadRequestError for invalid grant type', async () => {
      try {
        await service.createApp(fakeOrgId, fakeUserId, true, {
          name: 'Test',
          allowedScopes: ['org:read'],
          allowedGrantTypes: ['invalid_grant' as any],
          redirectUris: ['https://example.com/cb'],
        })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError)
      }
    })

    it('should throw InvalidRedirectUriError for non-HTTPS redirect URI', async () => {
      try {
        await service.createApp(fakeOrgId, fakeUserId, true, {
          name: 'Test',
          allowedScopes: ['org:read'],
          redirectUris: ['http://example.com/callback'],
        })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidRedirectUriError)
      }
    })

    it('should allow localhost redirect URIs', async () => {
      const mockApp = {
        _id: new Types.ObjectId(),
        slug: 'test',
        clientId: 'cid',
        name: 'Test',
        redirectUris: ['http://localhost:3000/callback'],
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE],
        allowedScopes: ['org:read'],
        status: OAuthAppStatus.ACTIVE,
        isConfidential: true,
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 2592000,
        createdAt: new Date(),
        updatedAt: new Date(),
      }
      sinon.stub(OAuthApp, 'create').resolves(mockApp as any)

      const result = await service.createApp(fakeOrgId, fakeUserId, true, {
        name: 'Test',
        allowedScopes: ['org:read'],
        redirectUris: ['http://localhost:3000/callback'],
      })

      expect(result).to.have.property('clientId')
    })

    it('should throw InvalidRedirectUriError for URI with fragment', async () => {
      try {
        await service.createApp(fakeOrgId, fakeUserId, true, {
          name: 'Test',
          allowedScopes: ['org:read'],
          redirectUris: ['https://example.com/callback#fragment'],
        })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidRedirectUriError)
      }
    })

    it('should throw InvalidRedirectUriError for invalid URL', async () => {
      try {
        await service.createApp(fakeOrgId, fakeUserId, true, {
          name: 'Test',
          allowedScopes: ['org:read'],
          redirectUris: ['not-a-valid-url'],
        })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidRedirectUriError)
      }
    })

    it('should call getAllowedScopeNamesForRole(true) when creating as org admin', async () => {
      const mockApp = {
        _id: new Types.ObjectId(),
        slug: 't',
        clientId: 'cid',
        name: 'T',
        redirectUris: ['https://example.com/cb'],
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE],
        allowedScopes: ['org:read'],
        status: OAuthAppStatus.ACTIVE,
        isConfidential: true,
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 2592000,
        createdAt: new Date(),
        updatedAt: new Date(),
      }
      sinon.stub(OAuthApp, 'create').resolves(mockApp as any)

      await service.createApp(fakeOrgId, fakeUserId, true, {
        name: 'T',
        allowedScopes: ['org:read'],
        redirectUris: ['https://example.com/cb'],
      })

      expect(mockScopeValidatorService.getAllowedScopeNamesForRole.calledWith(true)).to.be.true
    })

    it('should call getAllowedScopeNamesForRole(false) when creating as non-admin member', async () => {
      const mockApp = {
        _id: new Types.ObjectId(),
        slug: 't',
        clientId: 'cid',
        name: 'T',
        redirectUris: ['https://example.com/cb'],
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE],
        allowedScopes: ['org:read'],
        status: OAuthAppStatus.ACTIVE,
        isConfidential: true,
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 2592000,
        createdAt: new Date(),
        updatedAt: new Date(),
      }
      sinon.stub(OAuthApp, 'create').resolves(mockApp as any)

      await service.createApp(fakeOrgId, fakeUserId, false, {
        name: 'T',
        allowedScopes: ['org:read'],
        redirectUris: ['https://example.com/cb'],
      })

      expect(mockScopeValidatorService.getAllowedScopeNamesForRole.calledWith(false)).to.be.true
    })
  })

  describe('getAppById', () => {
    it('should return app when found', async () => {
      const mockApp = {
        _id: new Types.ObjectId(fakeAppId),
        slug: 'test',
        clientId: 'cid',
        name: 'Test',
        redirectUris: [],
        allowedGrantTypes: [],
        allowedScopes: [],
        status: OAuthAppStatus.ACTIVE,
        isConfidential: true,
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 2592000,
        createdAt: new Date(),
        updatedAt: new Date(),
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)

      const result = await service.getAppById(fakeAppId, fakeOrgId, fakeUserId)
      expect(result.name).to.equal('Test')
    })

    it('should throw NotFoundError when app not found', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(null)
      try {
        await service.getAppById(fakeAppId, fakeOrgId, fakeUserId)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })

    it('should include createdBy in findOne filter (creator-scoped access)', async () => {
      const findStub = sinon.stub(OAuthApp, 'findOne').resolves(null)
      try {
        await service.getAppById(fakeAppId, fakeOrgId, fakeUserId)
      } catch {
        // expected NotFoundError
      }
      const filter = findStub.firstCall.args[0] as Record<string, unknown>
      expect(filter.createdBy).to.deep.equal(new Types.ObjectId(fakeUserId))
    })

    it('should exclude the synthetic pat-system and svc-system apps from the filter', async () => {
      // The per-org PAT app (pat-system:<orgId>) and service-token app
      // (svc-system:<orgId>) are internal pseudo-clients (see PatService and
      // ServiceTokenService) — their creator must not be able to view, edit,
      // suspend, delete, or regenerate a secret for them through this CRUD
      // surface, since verifyAccessToken never checks app status and a working
      // secret would let them mint client_credentials tokens outside the
      // auditable token list.
      const findStub = sinon.stub(OAuthApp, 'findOne').resolves(null)
      try {
        await service.getAppById(fakeAppId, fakeOrgId, fakeUserId)
      } catch {
        // expected NotFoundError
      }
      const filter = findStub.firstCall.args[0] as Record<string, unknown>
      const clientIdFilter = filter.clientId as { $not: RegExp; $nin: string[] }
      // Asserting behaviour rather than the exact pattern, so adding a third
      // internal pseudo-client later does not break this test for no reason.
      expect(clientIdFilter.$not.test(`${PAT_APP_CLIENT_ID_PREFIX}${fakeOrgId}`)).to.be.true
      expect(
        clientIdFilter.$not.test(`${SERVICE_TOKEN_APP_CLIENT_ID_PREFIX}${fakeOrgId}`),
      ).to.be.true
      expect(clientIdFilter.$not.test('some-other-client-id')).to.be.false
      expect(clientIdFilter.$nin).to.deep.equal([FIRST_PARTY_DEVICE_CLIENT_ID])
    })

    it('should throw NotFoundError when app is not visible to caller (e.g. different creator in same org)', async () => {
      const callerUserId = new Types.ObjectId().toString()
      sinon.stub(OAuthApp, 'findOne').callsFake((filter: Record<string, unknown>) => {
        expect(filter.createdBy).to.deep.equal(new Types.ObjectId(callerUserId))
        return Promise.resolve(null)
      })
      try {
        await service.getAppById(fakeAppId, fakeOrgId, callerUserId)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
        expect((error as NotFoundError).message).to.equal('OAuth app not found')
      }
    })
  })

  describe('an org admin manages every app of the org', () => {
    const creatorId = new Types.ObjectId().toString()
    const adminId = new Types.ObjectId().toString()

    function membersApp(): any {
      return {
        _id: new Types.ObjectId(fakeAppId),
        slug: 'x',
        clientId: 'member-app',
        name: 'Look-alike',
        orgId: new Types.ObjectId(fakeOrgId),
        createdBy: new Types.ObjectId(creatorId),
        redirectUris: [],
        allowedGrantTypes: [],
        allowedScopes: [],
        status: OAuthAppStatus.ACTIVE,
        isConfidential: true,
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 2592000,
        createdAt: new Date(),
        updatedAt: new Date(),
        save: sinon.stub().resolves(),
      }
    }

    function stubFind(apps: unknown[]) {
      const chainable = {
        sort: sinon.stub().returnsThis(),
        skip: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        exec: sinon.stub().resolves(apps),
      }
      const findStub = sinon.stub(OAuthApp, 'find').returns(chainable as any)
      sinon.stub(OAuthApp, 'countDocuments').resolves(apps.length)
      return findStub
    }

    it('lists apps of every creator in the caller\'s org, with who created each', async () => {
      const findStub = stubFind([membersApp()])
      sinon.stub(Users, 'find').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({
            exec: sinon.stub().resolves([
              { _id: new Types.ObjectId(creatorId), fullName: 'Mallory', email: 'mallory@example.com' },
            ]),
          }),
        }),
      } as any)

      const result = await service.listApps(fakeOrgId, adminId, {}, true)

      const filter = findStub.firstCall.args[0] as Record<string, unknown>
      expect(filter).to.not.have.property('createdBy')
      expect(filter.orgId).to.deep.equal(new Types.ObjectId(fakeOrgId))
      expect(result.data[0]).to.include({
        createdBy: creatorId,
        createdByName: 'Mallory',
        createdByEmail: 'mallory@example.com',
      })
    })

    it('narrows to one person\'s apps with createdBy', async () => {
      const findStub = stubFind([])
      await service.listApps(fakeOrgId, adminId, { createdBy: creatorId }, true)
      const filter = findStub.firstCall.args[0] as Record<string, unknown>
      expect(filter.createdBy).to.deep.equal(new Types.ObjectId(creatorId))
    })

    it('gives a member nothing for someone else\'s createdBy', async () => {
      const findStub = stubFind([membersApp()])
      const result = await service.listApps(fakeOrgId, fakeUserId, { createdBy: creatorId })
      expect(findStub.called).to.equal(false)
      expect(result.data).to.deep.equal([])
      expect(result.pagination.total).to.equal(0)
    })

    it('still lists only a member\'s own apps', async () => {
      const findStub = stubFind([])
      await service.listApps(fakeOrgId, fakeUserId, {})
      const filter = findStub.firstCall.args[0] as Record<string, unknown>
      expect(filter.createdBy).to.deep.equal(new Types.ObjectId(fakeUserId))
    })

    it('suspends a member\'s app and revokes its tokens', async () => {
      const app = membersApp()
      const findOne = sinon.stub(OAuthApp, 'findOne').resolves(app)

      await service.suspendApp(fakeAppId, fakeOrgId, adminId, true)

      // Found by org alone, then written as the app's own creator: the admin is not the owner.
      const first = findOne.firstCall.args[0] as Record<string, unknown>
      expect(first).to.not.have.property('createdBy')
      expect(first.orgId).to.deep.equal(new Types.ObjectId(fakeOrgId))
      const write = findOne.secondCall.args[0] as unknown as Record<string, unknown>
      expect(write.createdBy).to.deep.equal(new Types.ObjectId(creatorId))
      expect(app.status).to.equal(OAuthAppStatus.SUSPENDED)
      expect(mockOAuthTokenService.revokeAllTokensForApp.calledOnceWith('member-app')).to.be.true
    })

    it('deletes a member\'s app, recording the admin as who deleted it', async () => {
      const app = membersApp()
      sinon.stub(OAuthApp, 'findOne').resolves(app)

      await service.deleteApp(fakeAppId, fakeOrgId, adminId, true)

      expect(app.isDeleted).to.equal(true)
      expect(String(app.deletedBy)).to.equal(adminId)
      expect(mockOAuthTokenService.revokeAllTokensForApp.calledWith('member-app')).to.be.true
    })

    /** A store that holds the member's app: found by org alone, or by its own creator, never by anyone else as owner. */
    function storeWithMembersApp() {
      const app = membersApp()
      sinon.stub(OAuthApp, 'findOne').callsFake(((filter: Record<string, unknown>) => {
        const owner = filter.createdBy
        const found = owner === undefined || (owner as { toString(): string }).toString() === creatorId
        return Promise.resolve(found ? app : null)
      }) as any)
      return app
    }

    async function expectNotFound(call: () => Promise<unknown>) {
      try {
        await call()
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    }

    it('refuses an admin editing a member\'s app (redirect URIs would capture codes)', async () => {
      const app = storeWithMembersApp()
      await expectNotFound(() =>
        service.updateApp(fakeAppId, fakeOrgId, adminId, true, {
          redirectUris: ['https://attacker.example/cb'],
        }),
      )
      expect(app.save.called).to.equal(false)
      expect(mockOAuthTokenService.revokeAllTokensForApp.called).to.equal(false)
    })

    it('refuses an admin regenerating a member\'s secret', async () => {
      const app = storeWithMembersApp()
      await expectNotFound(() => service.regenerateSecret(fakeAppId, fakeOrgId, adminId))
      expect(app.save.called).to.equal(false)
    })

    it('refuses an admin re-pointing a member\'s app at another identity', async () => {
      const app = storeWithMembersApp()
      await expectNotFound(() =>
        service.setTokenIdentity(fakeAppId, fakeOrgId, adminId, new Types.ObjectId().toString()),
      )
      expect(app.save.called).to.equal(false)
      expect(mockOAuthTokenService.revokeAllTokensForApp.called).to.equal(false)
    })

    it('lets an admin view and reactivate a member\'s app', async () => {
      const app = storeWithMembersApp()
      expect((await service.getAppById(fakeAppId, fakeOrgId, adminId, true)).clientId).to.equal('member-app')
      app.status = OAuthAppStatus.SUSPENDED
      await service.activateApp(fakeAppId, fakeOrgId, adminId, true)
      expect(app.status).to.equal(OAuthAppStatus.ACTIVE)
    })

    it('does not let a member reach another member\'s app', async () => {
      const findOne = sinon.stub(OAuthApp, 'findOne').resolves(null)
      try {
        await service.suspendApp(fakeAppId, fakeOrgId, fakeUserId, false)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
      const filter = findOne.firstCall.args[0] as unknown as Record<string, unknown>
      expect(filter.createdBy).to.deep.equal(new Types.ObjectId(fakeUserId))
    })
  })

  describe('getAppByClientId', () => {
    it('should return app when found and active', async () => {
      const mockApp = {
        _id: new Types.ObjectId(),
        clientId: 'test-client-id',
        status: OAuthAppStatus.ACTIVE,
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)

      const result = await service.getAppByClientId('test-client-id')
      expect(result.clientId).to.equal('test-client-id')
    })

    it('should throw InvalidClientError when not found', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(null)
      try {
        await service.getAppByClientId('nonexistent')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidClientError)
      }
    })

    it('should throw InvalidClientError when app is suspended', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({
        _id: new Types.ObjectId(),
        clientId: 'cid',
        status: OAuthAppStatus.SUSPENDED,
      } as any)
      try {
        await service.getAppByClientId('cid')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidClientError)
        expect((error as InvalidClientError).message).to.include('suspended')
      }
    })
  })

  describe('listApps', () => {
    it('should return paginated results', async () => {
      const mockApps = [{
        _id: new Types.ObjectId(),
        slug: 'test',
        clientId: 'cid',
        name: 'App1',
        redirectUris: [],
        allowedGrantTypes: [],
        allowedScopes: [],
        status: OAuthAppStatus.ACTIVE,
        isConfidential: true,
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 2592000,
        createdAt: new Date(),
        updatedAt: new Date(),
      }]

      const chainable = {
        sort: sinon.stub().returnsThis(),
        skip: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        exec: sinon.stub().resolves(mockApps),
      }
      sinon.stub(OAuthApp, 'find').returns(chainable as any)
      sinon.stub(OAuthApp, 'countDocuments').resolves(1)

      const result = await service.listApps(fakeOrgId, fakeUserId, { page: 1, limit: 10 })
      expect(result.data).to.have.lengthOf(1)
      expect(result.pagination.total).to.equal(1)
      expect(result.pagination.page).to.equal(1)
    })

    it('should filter by status when provided', async () => {
      const chainable = {
        sort: sinon.stub().returnsThis(),
        skip: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        exec: sinon.stub().resolves([]),
      }
      const findStub = sinon.stub(OAuthApp, 'find').returns(chainable as any)
      sinon.stub(OAuthApp, 'countDocuments').resolves(0)

      await service.listApps(fakeOrgId, fakeUserId, { status: OAuthAppStatus.ACTIVE })
      const filter = findStub.firstCall.args[0] as any
      expect(filter.status).to.deep.equal({ $eq: OAuthAppStatus.ACTIVE })
    })

    it('should support search query', async () => {
      const chainable = {
        sort: sinon.stub().returnsThis(),
        skip: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        exec: sinon.stub().resolves([]),
      }
      const findStub = sinon.stub(OAuthApp, 'find').returns(chainable as any)
      sinon.stub(OAuthApp, 'countDocuments').resolves(0)

      await service.listApps(fakeOrgId, fakeUserId, { search: 'test' })
      const filter = findStub.firstCall.args[0] as any
      expect(filter.$or).to.be.an('array')
    })

    it('should use default pagination values', async () => {
      const chainable = {
        sort: sinon.stub().returnsThis(),
        skip: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        exec: sinon.stub().resolves([]),
      }
      sinon.stub(OAuthApp, 'find').returns(chainable as any)
      sinon.stub(OAuthApp, 'countDocuments').resolves(0)

      const result = await service.listApps(fakeOrgId, fakeUserId, {})
      expect(result.pagination.page).to.equal(1)
      expect(result.pagination.limit).to.equal(20)
    })

    it('should restrict listApps to apps created by the user when not org admin', async () => {
      const chainable = {
        sort: sinon.stub().returnsThis(),
        skip: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        exec: sinon.stub().resolves([]),
      }
      const findStub = sinon.stub(OAuthApp, 'find').returns(chainable as any)
      const countStub = sinon.stub(OAuthApp, 'countDocuments').resolves(0)

      await service.listApps(fakeOrgId, fakeUserId, {})

      const expectedCreatedBy = new Types.ObjectId(fakeUserId)
      const findFilter = findStub.firstCall.args[0] as unknown as Record<string, unknown>
      const countFilter = countStub.firstCall.args[0] as unknown as Record<string, unknown>
      expect(findFilter.createdBy).to.deep.equal(expectedCreatedBy)
      expect(countFilter.createdBy).to.deep.equal(expectedCreatedBy)
    })

    it('should set createdBy on listApps filter when caller is org admin (same as members)', async () => {
      const chainable = {
        sort: sinon.stub().returnsThis(),
        skip: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        exec: sinon.stub().resolves([]),
      }
      const findStub = sinon.stub(OAuthApp, 'find').returns(chainable as any)
      sinon.stub(OAuthApp, 'countDocuments').resolves(0)

      await service.listApps(fakeOrgId, fakeUserId, {})

      const findFilter = findStub.firstCall.args[0] as unknown as Record<string, unknown>
      expect(findFilter.createdBy).to.deep.equal(new Types.ObjectId(fakeUserId))
    })
  })

  // RFC 6749 §4.4: the client credentials grant MUST only be used by confidential clients.
  describe('client_credentials is for confidential clients only', () => {
    it('refuses to create a public client that allows client_credentials', async () => {
      const createStub = sinon.stub(OAuthApp, 'create')

      const error = await service
        .createApp(fakeOrgId, fakeUserId, true, {
          name: 'Nightly export',
          allowedScopes: ['org:read'],
          allowedGrantTypes: [OAuthGrantType.CLIENT_CREDENTIALS],
          tokenIdentityUserId: new Types.ObjectId().toString(),
          isConfidential: false,
        })
        .then(() => expect.fail('Should have thrown'), (e: unknown) => e)

      expect(error).to.be.instanceOf(BadRequestError)
      expect((error as Error).message).to.contain('confidential')
      expect(createStub.called).to.equal(false)
    })

    it('still creates a public authorization_code client', async () => {
      const createStub = sinon
        .stub(OAuthApp, 'create')
        .resolves({ _id: new Types.ObjectId(), slug: 'x', allowedScopes: ['org:read'] } as any)

      await service.createApp(fakeOrgId, fakeUserId, false, {
        name: 'A CLI',
        allowedScopes: ['org:read'],
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE],
        redirectUris: ['https://example.com/cb'],
        isConfidential: false,
      })

      expect((createStub.firstCall.args[0] as any).isConfidential).to.equal(false)
    })

    it('refuses to add client_credentials to a public client', async () => {
      const app = {
        _id: fakeAppId,
        isConfidential: false,
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE],
        allowedScopes: ['org:read'],
        tokenIdentityUserId: new Types.ObjectId(),
        save: sinon.stub().resolves(),
      }
      sinon.stub(OAuthApp, 'findOne').resolves(app as any)
      sinon.stub(Users, 'findOne').returns({
        select: sinon.stub().returns({
          lean: sinon.stub().returns({ exec: sinon.stub().resolves({ isDisabled: false }) }),
        }),
      } as any)

      const error = await service
        .updateApp(fakeAppId, fakeOrgId, fakeUserId, true, {
          allowedGrantTypes: [OAuthGrantType.CLIENT_CREDENTIALS],
        })
        .then(() => expect.fail('Should have thrown'), (e: unknown) => e)

      expect(error).to.be.instanceOf(BadRequestError)
      expect((error as Error).message).to.contain('confidential')
      expect(app.save.called).to.equal(false)
    })
  })

  describe('updateApp', () => {

    /**
     * Adding the grant is the same decision as making it at creation, and
     * this route has no admin check of its own — so without these the gate on
     * creation is bypassed by making an authorization_code app and editing it
     * a moment later.
     */
    describe('gaining client_credentials', () => {
      function appAllowing(grants: OAuthGrantType[], bound?: string) {
        return {
          _id: fakeAppId,
          allowedGrantTypes: grants,
          allowedScopes: ['org:read'],
          tokenIdentityUserId: bound ? new Types.ObjectId(bound) : undefined,
          knowledgeLimit: undefined,
          save: sinon.stub().resolves(),
        }
      }

      async function failureFrom(isAdmin: boolean, app: any): Promise<string> {
        sinon.stub(OAuthApp, 'findOne').resolves(app)
        try {
          await service.updateApp(fakeAppId, fakeOrgId, fakeUserId, isAdmin, {
            allowedGrantTypes: [OAuthGrantType.CLIENT_CREDENTIALS],
          })
          return ''
        } catch (error: any) {
          return error.message ?? ''
        }
      }

      it('refuses a member', async () => {
        const app = appAllowing([OAuthGrantType.AUTHORIZATION_CODE])
        const message = await failureFrom(false, app)

        expect(message.toLowerCase()).to.contain('admin')
        expect(app.save.called).to.equal(false)
      })

      it('refuses an admin when nothing is bound', async () => {
        const app = appAllowing([OAuthGrantType.AUTHORIZATION_CODE])
        const message = await failureFrom(true, app)

        expect(message).to.contain('service account')
        expect(app.save.called).to.equal(false)
      })

      it('refuses an instance app, even for an admin with a usable bound account', async () => {
        for (const extra of [{ isDynamic: true, clientId: 'dcr-client' }, { clientId: FIRST_PARTY_DEVICE_CLIENT_ID }]) {
          const app: any = {
            ...appAllowing([OAuthGrantType.AUTHORIZATION_CODE], new Types.ObjectId().toString()),
            ...extra,
          }
          const users = sinon.stub(Users, 'findOne').returns({
            select: sinon.stub().returns({
              lean: sinon.stub().returns({ exec: sinon.stub().resolves({ isDisabled: false }) }),
            }),
          } as any)

          const message = await failureFrom(true, app)

          expect(message, extra.clientId).to.contain('cannot use client_credentials')
          expect(users.called, extra.clientId).to.equal(false)
          expect(app.save.called, extra.clientId).to.equal(false)
          users.restore()
          ;(OAuthApp.findOne as sinon.SinonStub).restore()
        }
      })

      it('refuses when the bound account has since been disabled', async () => {
        const app = appAllowing(
          [OAuthGrantType.AUTHORIZATION_CODE],
          new Types.ObjectId().toString(),
        )
        sinon.stub(Users, 'findOne').returns({
          select: sinon.stub().returns({
            lean: sinon.stub().returns({
              exec: sinon.stub().resolves({ isDisabled: true }),
            }),
          }),
        } as any)

        const message = await failureFrom(true, app)

        // Otherwise the update succeeds and every token request afterwards
        // fails, which is a confusing way to find out.
        expect(message).to.contain('disabled')
        expect(app.save.called).to.equal(false)
      })
    })

    it('should throw NotFoundError when app not found', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(null)
      try {
        await service.updateApp(fakeAppId, fakeOrgId, fakeUserId, true, { name: 'Updated' })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })

    it('should update app fields and save', async () => {
      const mockApp = {
        _id: new Types.ObjectId(fakeAppId),
        slug: 'test',
        clientId: 'cid',
        name: 'Old Name',
        description: 'Old Desc',
        redirectUris: [],
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE],
        allowedScopes: ['org:read'],
        status: OAuthAppStatus.ACTIVE,
        isConfidential: true,
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 2592000,
        createdAt: new Date(),
        updatedAt: new Date(),
        save: sinon.stub().resolves(),
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)

      const result = await service.updateApp(fakeAppId, fakeOrgId, fakeUserId, true, { name: 'New Name' })
      expect(mockApp.name).to.equal('New Name')
      expect(mockApp.save.calledOnce).to.be.true
    })

    it('should validate scopes when provided', async () => {
      const mockApp = {
        _id: new Types.ObjectId(fakeAppId),
        slug: 'test',
        clientId: 'cid',
        name: 'Test',
        redirectUris: [],
        allowedGrantTypes: [],
        allowedScopes: [],
        status: OAuthAppStatus.ACTIVE,
        isConfidential: true,
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 2592000,
        createdAt: new Date(),
        updatedAt: new Date(),
        save: sinon.stub().resolves(),
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)

      await service.updateApp(fakeAppId, fakeOrgId, fakeUserId, true, { allowedScopes: ['org:read'] })
      expect(mockScopeValidatorService.validateRequestedScopes.calledOnce).to.be.true
    })

    it('should pass isAdmin to scope allow-list when updating allowedScopes', async () => {
      const mockApp = {
        _id: new Types.ObjectId(fakeAppId),
        slug: 'test',
        clientId: 'cid',
        name: 'Test',
        redirectUris: [],
        allowedGrantTypes: [],
        allowedScopes: [],
        status: OAuthAppStatus.ACTIVE,
        isConfidential: true,
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 2592000,
        createdAt: new Date(),
        updatedAt: new Date(),
        save: sinon.stub().resolves(),
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)

      await service.updateApp(fakeAppId, fakeOrgId, fakeUserId, false, { allowedScopes: ['org:read'] })
      expect(mockScopeValidatorService.getAllowedScopeNamesForRole.calledWith(false)).to.be.true
    })

    it('should apply createdBy to findOne when non-admin updates an app', async () => {
      const mockApp = {
        _id: new Types.ObjectId(fakeAppId),
        slug: 'test',
        clientId: 'cid',
        name: 'Test',
        redirectUris: [],
        allowedGrantTypes: [],
        allowedScopes: [],
        status: OAuthAppStatus.ACTIVE,
        isConfidential: true,
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 2592000,
        createdAt: new Date(),
        updatedAt: new Date(),
        save: sinon.stub().resolves(),
      }
      const findStub = sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)

      await service.updateApp(fakeAppId, fakeOrgId, fakeUserId, false, { name: 'X' })

      const filter = findStub.firstCall.args[0] as unknown as Record<string, unknown>
      expect(filter.createdBy).to.deep.equal(new Types.ObjectId(fakeUserId))
    })
  })

  describe('deleteApp', () => {
    it('should soft-delete the app', async () => {
      const mockApp = {
        _id: new Types.ObjectId(fakeAppId),
        clientId: 'cid',
        isDeleted: false,
        status: OAuthAppStatus.ACTIVE,
        save: sinon.stub().resolves(),
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)

      await service.deleteApp(fakeAppId, fakeOrgId, fakeUserId)
      expect(mockOAuthTokenService.revokeAllTokensForApp.calledOnceWith('cid')).to.be.true
      expect(mockApp.isDeleted).to.be.true
      expect(mockApp.deletedBy).to.deep.equal(new Types.ObjectId(fakeUserId))
      expect(mockApp.status).to.equal(OAuthAppStatus.REVOKED)
      expect((mockApp as Record<string, unknown>).clientSecretEncrypted).to.equal('')
      expect(mockApp.save.calledTwice).to.be.true
    })

    it('should leave the app as it was when its tokens cannot be revoked, so the delete can be retried', async () => {
      const mockApp = {
        _id: new Types.ObjectId(fakeAppId),
        clientId: 'cid',
        isDeleted: false,
        status: OAuthAppStatus.ACTIVE,
        save: sinon.stub().resolves(),
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)
      mockOAuthTokenService.revokeAllTokensForApp.rejects(new Error('redis down'))

      try {
        await service.deleteApp(fakeAppId, fakeOrgId, fakeUserId)
        expect.fail('Should have thrown')
      } catch (error) {
        expect((error as Error).message).to.equal('redis down')
      }
      expect(mockApp.isDeleted).to.be.false
      expect(mockApp.status).to.equal(OAuthAppStatus.ACTIVE)
    })

    it('should throw NotFoundError when app not found', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(null)
      try {
        await service.deleteApp(fakeAppId, fakeOrgId, fakeUserId)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })
  })

  describe('an app acting as a service account: only an administrator widens it or takes its secret', () => {
    const boundApp = (over: Record<string, unknown> = {}) => ({
      _id: new Types.ObjectId(fakeAppId),
      slug: 'bound',
      clientId: 'cid',
      clientSecretEncrypted: 'old-encrypted',
      name: 'Bound',
      orgId: new Types.ObjectId(fakeOrgId),
      createdBy: new Types.ObjectId(fakeUserId),
      tokenIdentityUserId: new Types.ObjectId(),
      redirectUris: ['https://app.example/cb'],
      allowedGrantTypes: [OAuthGrantType.CLIENT_CREDENTIALS],
      allowedScopes: ['org:read', 'user:read'],
      status: OAuthAppStatus.ACTIVE,
      isConfidential: true,
      accessTokenLifetime: 3600,
      refreshTokenLifetime: 2592000,
      createdAt: new Date(),
      updatedAt: new Date(),
      save: sinon.stub().resolves(),
      ...over,
    })

    const refused = async (call: () => Promise<unknown>, app: { save: sinon.SinonStub }) => {
      const error = await call().then(() => null, (e: unknown) => e)
      expect(error).to.be.instanceOf(ForbiddenError)
      expect(app.save.called).to.equal(false)
      expect(mockOAuthTokenService.revokeAllTokensForApp.called).to.equal(false)
    }

    it('refuses a member regenerating its secret', async () => {
      const app = boundApp()
      sinon.stub(OAuthApp, 'findOne').resolves(app as any)
      await refused(() => service.regenerateSecret(fakeAppId, fakeOrgId, fakeUserId), app)
    })

    it('lets an administrator who created it regenerate', async () => {
      const app = boundApp()
      sinon.stub(OAuthApp, 'findOne').resolves(app as any)
      const result = await service.regenerateSecret(fakeAppId, fakeOrgId, fakeUserId, true)
      expect(result.clientSecret).to.be.a('string')
      expect(app.save.calledOnce).to.equal(true)
    })

    it('saves a member\'s new secret only while the app is still unbound', async () => {
      const app = boundApp({ tokenIdentityUserId: undefined, allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE] })
      sinon.stub(OAuthApp, 'findOne').resolves(app as any)
      await service.regenerateSecret(fakeAppId, fakeOrgId, fakeUserId)
      expect((app as any).$where).to.deep.equal({
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE],
        tokenIdentityUserId: null,
        clientSecretEncrypted: { $eq: 'old-encrypted' },
      })
    })

    for (const [what, data] of [
      ['adds a scope', { allowedScopes: ['org:read', 'user:read', 'kb:write'] }],
      ['swaps a scope', { allowedScopes: ['org:read', 'kb:write'] }],
      ['adds a grant type', { allowedGrantTypes: [OAuthGrantType.CLIENT_CREDENTIALS, OAuthGrantType.REFRESH_TOKEN] }],
      ['adds a redirect URI', { redirectUris: ['https://app.example/cb', 'https://other.example/cb'] }],
    ] as const) {
      it(`refuses a member's update that ${what}`, async () => {
        const app = boundApp()
        sinon.stub(OAuthApp, 'findOne').resolves(app as any)
        await refused(() => service.updateApp(fakeAppId, fakeOrgId, fakeUserId, false, data as any), app)
      })
    }

    it('lets a member rename it and remove a scope, saved over the lists it was judged with', async () => {
      const app = boundApp()
      sinon.stub(OAuthApp, 'findOne').resolves(app as any)
      await service.updateApp(fakeAppId, fakeOrgId, fakeUserId, false, {
        name: 'Renamed',
        allowedScopes: ['org:read'],
        redirectUris: [],
      })
      expect(app.name).to.equal('Renamed')
      expect(app.allowedScopes).to.deep.equal(['org:read'])
      expect((app as any).$where).to.deep.include({ allowedScopes: ['org:read', 'user:read'] })
      expect(mockOAuthTokenService.revokeAllTokensForApp.calledOnce).to.equal(true)
    })

    it('lets an administrator add a scope', async () => {
      const app = boundApp()
      sinon.stub(OAuthApp, 'findOne').resolves(app as any)
      await service.updateApp(fakeAppId, fakeOrgId, fakeUserId, true, { allowedScopes: ['org:read', 'user:read', 'kb:write'] })
      expect(app.allowedScopes).to.include('kb:write')
    })
  })

  describe('regenerateSecret', () => {
    it('should regenerate and return new secret', async () => {
      const mockApp = {
        _id: new Types.ObjectId(fakeAppId),
        slug: 'test',
        clientId: 'cid',
        clientSecretEncrypted: 'old-encrypted',
        name: 'Test',
        redirectUris: [],
        allowedGrantTypes: [],
        allowedScopes: [],
        status: OAuthAppStatus.ACTIVE,
        isConfidential: true,
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 2592000,
        createdAt: new Date(),
        updatedAt: new Date(),
        save: sinon.stub().resolves(),
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)

      const result = await service.regenerateSecret(fakeAppId, fakeOrgId, fakeUserId)
      expect(result).to.have.property('clientSecret')
      expect(mockEncryptionService.encrypt.called).to.be.true
      expect(mockApp.save.calledOnce).to.be.true
      expect(mockOAuthTokenService.revokeAllTokensForApp.calledOnceWithExactly('cid')).to.be.true
    })

    it('writes the new secret only over the one it read, for an administrator too', async () => {
      const mockApp: Record<string, unknown> = {
        _id: new Types.ObjectId(fakeAppId),
        slug: 'test',
        clientId: 'cid',
        clientSecretEncrypted: 'old-encrypted',
        name: 'Test',
        redirectUris: [],
        allowedGrantTypes: [],
        allowedScopes: [],
        status: OAuthAppStatus.ACTIVE,
        isConfidential: true,
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 2592000,
        createdAt: new Date(),
        updatedAt: new Date(),
        save: sinon.stub().resolves(),
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)

      await service.regenerateSecret(fakeAppId, fakeOrgId, fakeUserId, true)
      // A rotation that replaced the secret meanwhile makes the save miss, not overwrite it.
      expect((mockApp.$where as Record<string, unknown>).clientSecretEncrypted).to.deep.equal({ $eq: 'old-encrypted' })
    })

    it('keeps the new secret, never the old one, and returns none when revocation fails', async () => {
      const mockApp = {
        _id: new Types.ObjectId(fakeAppId),
        slug: 'test',
        clientId: 'cid',
        clientSecretEncrypted: 'old-encrypted',
        name: 'Test',
        redirectUris: [],
        allowedGrantTypes: [],
        allowedScopes: [],
        status: OAuthAppStatus.ACTIVE,
        isConfidential: true,
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 2592000,
        createdAt: new Date(),
        updatedAt: new Date(),
        save: sinon.stub().resolves(),
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)
      mockOAuthTokenService.revokeAllTokensForApp.rejects(new Error('redis down'))

      let thrown: unknown
      try {
        await service.regenerateSecret(fakeAppId, fakeOrgId, fakeUserId)
      } catch (error) {
        thrown = error
      }
      expect((thrown as Error)?.message).to.equal('redis down')
      // Restoring the old secret would revive it, and could undo a concurrent rotation.
      expect(mockApp.clientSecretEncrypted).to.not.equal('old-encrypted')
      expect(mockApp.save.calledOnce).to.be.true
    })

    it('should throw NotFoundError when app not found', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(null)
      try {
        await service.regenerateSecret(fakeAppId, fakeOrgId, fakeUserId)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })
  })

  describe('suspendApp', () => {
    it('should suspend an active app', async () => {
      const mockApp = {
        _id: new Types.ObjectId(fakeAppId),
        slug: 'test',
        clientId: 'cid',
        name: 'Test',
        redirectUris: [],
        allowedGrantTypes: [],
        allowedScopes: [],
        status: OAuthAppStatus.ACTIVE,
        isConfidential: true,
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 2592000,
        createdAt: new Date(),
        updatedAt: new Date(),
        save: sinon.stub().resolves(),
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)

      await service.suspendApp(fakeAppId, fakeOrgId, fakeUserId)
      expect(mockApp.status).to.equal(OAuthAppStatus.SUSPENDED)
      // Suspending stops the tokens it already issued, not only new sign-ins.
      expect(mockOAuthTokenService.revokeAllTokensForApp.calledOnceWith('cid')).to.be.true
    })

    it('should put the status back when its tokens cannot be revoked, so the suspend can be retried', async () => {
      const mockApp = {
        _id: new Types.ObjectId(fakeAppId),
        clientId: 'cid',
        status: OAuthAppStatus.ACTIVE,
        save: sinon.stub().resolves(),
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)
      mockOAuthTokenService.revokeAllTokensForApp.rejects(new Error('redis down'))

      try {
        await service.suspendApp(fakeAppId, fakeOrgId, fakeUserId)
        expect.fail('Should have thrown')
      } catch (error) {
        expect((error as Error).message).to.equal('redis down')
      }
      expect(mockApp.status).to.equal(OAuthAppStatus.ACTIVE)
    })

    it('should throw ConflictError when already suspended', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({
        _id: new Types.ObjectId(fakeAppId),
        status: OAuthAppStatus.SUSPENDED,
      } as any)
      try {
        await service.suspendApp(fakeAppId, fakeOrgId, fakeUserId)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(ConflictError)
      }
    })
  })

  describe('activateApp', () => {
    it('should activate a suspended app', async () => {
      const mockApp = {
        _id: new Types.ObjectId(fakeAppId),
        slug: 'test',
        clientId: 'cid',
        name: 'Test',
        redirectUris: [],
        allowedGrantTypes: [],
        allowedScopes: [],
        status: OAuthAppStatus.SUSPENDED,
        isConfidential: true,
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 2592000,
        createdAt: new Date(),
        updatedAt: new Date(),
        save: sinon.stub().resolves(),
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)

      await service.activateApp(fakeAppId, fakeOrgId, fakeUserId)
      expect(mockApp.status).to.equal(OAuthAppStatus.ACTIVE)
    })

    it('should throw BadRequestError when app is revoked', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({
        _id: new Types.ObjectId(fakeAppId),
        status: OAuthAppStatus.REVOKED,
      } as any)
      try {
        await service.activateApp(fakeAppId, fakeOrgId, fakeUserId)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError)
      }
    })

    it('should throw ConflictError when already active', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({
        _id: new Types.ObjectId(fakeAppId),
        status: OAuthAppStatus.ACTIVE,
      } as any)
      try {
        await service.activateApp(fakeAppId, fakeOrgId, fakeUserId)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(ConflictError)
      }
    })
  })

  describe('verifyClientCredentials', () => {
    it('refuses a missing secret as invalid_client before any lookup', async () => {
      const findOne = sinon.stub(OAuthApp, 'findOne')
      for (const secret of [undefined, '']) {
        try {
          await service.verifyClientCredentials('cid', secret as any)
          expect.fail('should have thrown')
        } catch (error) {
          expect(error).to.be.instanceOf(InvalidClientError)
        }
      }
      expect(findOne.called).to.be.false
    })

    it('should return app when credentials match', async () => {
      const secret = 'test-secret'
      const mockApp = {
        _id: new Types.ObjectId(),
        clientId: 'cid',
        clientSecretEncrypted: 'encrypted',
        status: OAuthAppStatus.ACTIVE,
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)
      mockEncryptionService.decrypt.returns(secret)

      const result = await service.verifyClientCredentials('cid', secret)
      expect(result.clientId).to.equal('cid')
    })

    it('should throw InvalidClientError when credentials do not match', async () => {
      const mockApp = {
        _id: new Types.ObjectId(),
        clientId: 'cid',
        clientSecretEncrypted: 'encrypted',
        status: OAuthAppStatus.ACTIVE,
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)
      mockEncryptionService.decrypt.returns('stored-secret')

      try {
        await service.verifyClientCredentials('cid', 'wrong-secret')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidClientError)
      }
    })

    it('should refuse an app with no stored secret as invalid_client, without decrypting', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({
        _id: new Types.ObjectId(),
        clientId: 'cid',
        clientSecretEncrypted: '',
        status: OAuthAppStatus.ACTIVE,
      } as any)
      mockEncryptionService.decrypt.resetHistory()
      try {
        await service.verifyClientCredentials('cid', 'any-secret')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidClientError)
      }
      expect(mockEncryptionService.decrypt.called).to.equal(false)
    })

    // Without the guard, hashing an absent secret throws a TypeError, which the endpoints answer as their own failure.
    for (const secret of [undefined, null, '', 42]) {
      it(`should refuse a client_secret of ${JSON.stringify(secret)} as invalid_client, before any read`, async () => {
        const findOne = sinon.stub(OAuthApp, 'findOne')
        try {
          await service.verifyClientCredentials('cid', secret as never)
          expect.fail('Should have thrown')
        } catch (error) {
          expect(error).to.be.instanceOf(InvalidClientError)
        }
        expect(findOne.called).to.equal(false)
      })
    }
  })

  describe('validateRedirectUriForApp', () => {
    it('should not throw for valid redirect URI', () => {
      const app = { redirectUris: ['https://example.com/cb'] } as any
      expect(() => service.validateRedirectUriForApp(app, 'https://example.com/cb')).to.not.throw()
    })

    it('should throw InvalidRedirectUriError for unregistered URI', () => {
      const app = { redirectUris: ['https://example.com/cb'] } as any
      try {
        service.validateRedirectUriForApp(app, 'https://other.com/cb')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidRedirectUriError)
      }
    })
  })

  describe('redirect URI scheme rules', () => {
    const bad = [
      'javascript://localhost/x',
      'java\tscript://localhost/x',
      'javascript:alert(1)',
      'data:text/html,hi',
      'vbscript://127.0.0.1/x',
      'file://localhost/x',
      'http://example.com/cb',
    ]
    const notScriptCapable = ['http://example.com/cb', 'ftp://localhost/x', 'ws://localhost/x', 'wss://localhost/x']
    const scriptCapable = bad.filter((uri) => !notScriptCapable.includes(uri))
    const good = [
      'https://a.test/cb',
      'http://localhost:3000/cb',
      'http://127.0.0.1/cb',
      'http://[::1]/cb',
      ...ALLOWED_CUSTOM_REDIRECT_URIS,
    ]
    const create = (redirectUris: string[]) =>
      (service as any).validateRedirectUris(redirectUris)

    it('refuses non web-safe URIs on create and update', () => {
      for (const uri of bad) {
        expect(() => create([uri]), uri).to.throw(InvalidRedirectUriError)
      }
    })

    it('accepts an app scheme on a loopback host on create and update', () => {
      for (const uri of ['myapp://localhost/cb', 'myapp://127.0.0.1:9000/cb', 'myapp://[::1]/cb']) {
        expect(() => create([uri]), uri).to.not.throw()
        expect(() => (service as any).validateRedirectUris([uri], ['https://a.test/cb']), uri).to.not.throw()
      }
    })

    it('still refuses blocked schemes on a loopback host', () => {
      for (const uri of ['javascript://localhost/cb', 'data://localhost/cb', 'file://localhost/etc/passwd', 'ftp://localhost/cb', 'ws://localhost/cb']) {
        expect(() => create([uri]), uri).to.throw(InvalidRedirectUriError)
      }
    })

    it('still refuses an app scheme on another host', () => {
      expect(() => create(['myapp://evil.test/cb'])).to.throw(InvalidRedirectUriError)
    })

    it('accepts https, loopback http and the allow-listed custom URIs', () => {
      for (const uri of good) {
        expect(() => create([uri]), uri).to.not.throw()
      }
    })

    it('keeps the OpenAPI redirect URI pattern in step with the service', () => {
      const spec = readFileSync(
        pathJoin(__dirname, '../../../../src/modules/api-docs/pipeshub-openapi.yaml'),
        'utf8',
      )
      const patterns = [...spec.matchAll(/^\s+pattern: '(\^\(\?:cursor:\/\/anysphere.*)'$/gm)]
        .map((m) => new RegExp(m[1]!.replace(/''/g, "'")))
      expect(patterns).to.have.length(2)
      const refused = [
        'javascript://localhost/x',
        'data://localhost/cb',
        'file://localhost/x',
        'ftp://localhost/cb',
        'ws://localhost/cb',
        'WSS://127.0.0.1/cb',
        'vbscript://[::1]/cb',
        'myapp://evil.test/cb',
        'http://example.com/cb',
      ]
      const accepted = ['https://a.test/cb', 'http://localhost:3000/cb', 'http://[::1]/cb', 'myapp://[::1]/cb', 'myapp://127.0.0.1:9000/cb']
      for (const pattern of patterns) {
        for (const uri of refused) {
          expect(pattern.test(uri), uri).to.equal(false)
          expect(() => create([uri]), uri).to.throw(InvalidRedirectUriError)
        }
        for (const uri of accepted) {
          expect(pattern.test(uri), uri).to.equal(true)
          expect(() => create([uri]), uri).to.not.throw()
        }
      }
    })

    it('refuses a stored URI that does not parse at authorize time', () => {
      for (const uri of ['not a uri', '//no-scheme/cb', 'http://[::1/cb']) {
        expect(() => service.validateRedirectUriForApp({ redirectUris: [uri] } as any, uri), uri)
          .to.throw(InvalidRedirectUriError)
      }
    })

    it('does not keep a stored URI that does not parse on update', () => {
      expect(() => (service as any).validateRedirectUris(['not a uri'], ['not a uri']))
        .to.throw(InvalidRedirectUriError)
    })

    it('refuses a stored script-capable URI at authorize time', () => {
      for (const uri of scriptCapable) {
        expect(() => service.validateRedirectUriForApp({ redirectUris: [uri] } as any, uri), uri)
          .to.throw(InvalidRedirectUriError)
      }
    })

    it('keeps accepting a stored URI that is not script-capable at authorize time', () => {
      for (const uri of notScriptCapable) {
        expect(() => service.validateRedirectUriForApp({ redirectUris: [uri] } as any, uri), uri).to.not.throw()
      }
    })

    it('keeps a stored URI on update even if creation would refuse it', () => {
      for (const uri of notScriptCapable) {
        expect(() => (service as any).validateRedirectUris([uri], [uri]), uri).to.not.throw()
      }
    })

    it('refuses a stored script-capable URI on update', () => {
      for (const uri of scriptCapable) {
        expect(() => (service as any).validateRedirectUris([uri], [uri]), uri).to.throw(InvalidRedirectUriError)
      }
    })

    it('refuses on update a URI that is not stored on that app', () => {
      for (const uri of notScriptCapable) {
        expect(() => (service as any).validateRedirectUris([uri], ['https://a.test/cb']), uri).to.throw(InvalidRedirectUriError)
      }
    })

    it('still accepts an app-specific scheme registered through DCR', () => {
      for (const uri of ['com.example.app:/cb', 'cursor://anysphere.cursor-mcp/oauth/callback', 'vscode://x.y/cb']) {
        expect(() => service.validateRedirectUriForApp({ redirectUris: [uri] } as any, uri), uri).to.not.throw()
      }
    })
  })

  describe('validateRedirectUriForApp loopback ports (RFC 8252)', () => {
    const app = { redirectUris: ['http://localhost/callback', 'http://127.0.0.1:8080/cb', 'https://example.com/cb'] } as any

    it('accepts any port for a loopback URI registered without one', () => {
      expect(() => service.validateRedirectUriForApp(app, 'http://localhost:53682/callback')).to.not.throw()
    })

    it('keeps exact matching for everything else', () => {
      for (const uri of [
        'http://localhost:53682/other',
        'http://localhost:53682/callback?x=1',
        'http://127.0.0.1:9090/cb',
        'https://example.com:8443/cb',
        'http://evil.example/callback',
        'https://localhost:53682/callback',
      ]) {
        expect(() => service.validateRedirectUriForApp(app, uri), uri).to.throw(InvalidRedirectUriError)
      }
    })
  })

  describe('isGrantTypeAllowed', () => {
    it('should return true when grant type is allowed', () => {
      const app = { allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE] } as any
      expect(service.isGrantTypeAllowed(app, 'authorization_code')).to.be.true
    })

    it('should return false when grant type is not allowed', () => {
      const app = { allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE] } as any
      expect(service.isGrantTypeAllowed(app, 'client_credentials')).to.be.false
    })

    it('refuses client_credentials to an instance app that holds it from before', () => {
      const grants = [OAuthGrantType.CLIENT_CREDENTIALS, OAuthGrantType.AUTHORIZATION_CODE]
      for (const app of [
        { allowedGrantTypes: grants, isDynamic: true, clientId: 'dcr-client' },
        { allowedGrantTypes: grants, clientId: FIRST_PARTY_DEVICE_CLIENT_ID },
      ] as any[]) {
        expect(service.isGrantTypeAllowed(app, 'client_credentials'), app.clientId).to.be.false
        expect(service.isGrantTypeAllowed(app, 'authorization_code'), app.clientId).to.be.true
      }
      expect(service.isGrantTypeAllowed({ allowedGrantTypes: grants, clientId: 'own' } as any, 'client_credentials')).to.be.true
    })
  })
})

{
const VALID_APP_ID = new Types.ObjectId().toString()
const VALID_ORG_ID = new Types.ObjectId().toString()
const VALID_USER_ID = new Types.ObjectId().toString()

describe('OAuthAppService - branch coverage', () => {
  let service: OAuthAppService
  let mockLogger: any
  let mockEncryptionService: any
  let mockScopeValidatorService: any

  beforeEach(() => {
    mockLogger = createMockLogger()
    mockEncryptionService = {
      encrypt: sinon.stub().returns('encrypted-secret'),
      decrypt: sinon.stub().returns('decrypted-secret'),
    }
    mockScopeValidatorService = {
      validateRequestedScopes: sinon.stub(),
      getAllowedScopeNamesForRole: sinon.stub().returns(['org:read', 'user:read']),
    }
    service = new OAuthAppService(
      mockLogger as any,
      mockEncryptionService as any,
      mockScopeValidatorService as any,
    )
  })

  const snakeCaseKeys = createSnakeCaseLogKeyGuard()
  after(() => snakeCaseKeys.report())

  afterEach(function () {
    snakeCaseKeys.check(this, mockLogger)
    sinon.restore()
  })

  // =========================================================================
  // getAppByClientId - branches
  // =========================================================================
  describe('getAppByClientId', () => {
    it('should throw InvalidClientError when app not found', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(null)

      try {
        await service.getAppByClientId('nonexistent-client-id')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidClientError)
        expect((error as Error).message).to.equal('Invalid client_id')
      }
    })

    it('should throw InvalidClientError when app is not active', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({
        status: OAuthAppStatus.SUSPENDED,
        clientId: 'client-1',
      } as any)

      try {
        await service.getAppByClientId('client-1')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidClientError)
        expect((error as Error).message).to.include('suspended')
      }
    })

    it('should throw InvalidClientError when app is revoked', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({
        status: OAuthAppStatus.REVOKED,
        clientId: 'client-1',
      } as any)

      try {
        await service.getAppByClientId('client-1')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidClientError)
      }
    })

    it('should return app when active', async () => {
      const mockApp = {
        status: OAuthAppStatus.ACTIVE,
        clientId: 'client-1',
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)

      const result = await service.getAppByClientId('client-1')
      expect(result).to.deep.equal(mockApp)
    })
  })

  // =========================================================================
  // getAppById
  // =========================================================================
  describe('getAppById', () => {
    it('should throw NotFoundError when app not found', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(null)

      try {
        await service.getAppById(VALID_APP_ID, VALID_ORG_ID, VALID_USER_ID)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })
  })

  // =========================================================================
  // listApps - query branches
  // =========================================================================
  describe('listApps', () => {
    it('should use default page and limit when not provided', async () => {
      const mockExec = sinon.stub().resolves([])
      const mockLimit = sinon.stub().returns({ exec: mockExec })
      const mockSkip = sinon.stub().returns({ limit: mockLimit })
      const mockSort = sinon.stub().returns({ skip: mockSkip })
      sinon.stub(OAuthApp, 'find').returns({ sort: mockSort } as any)
      sinon.stub(OAuthApp, 'countDocuments').resolves(0)

      const result = await service.listApps(VALID_ORG_ID, VALID_USER_ID, {})
      expect(result.pagination.page).to.equal(1)
      expect(result.pagination.limit).to.equal(20)
    })

    it('should apply status filter when provided', async () => {
      const mockExec = sinon.stub().resolves([])
      const mockLimit = sinon.stub().returns({ exec: mockExec })
      const mockSkip = sinon.stub().returns({ limit: mockLimit })
      const mockSort = sinon.stub().returns({ skip: mockSkip })
      const findStub = sinon.stub(OAuthApp, 'find').returns({ sort: mockSort } as any)
      sinon.stub(OAuthApp, 'countDocuments').resolves(0)

      await service.listApps(VALID_ORG_ID, VALID_USER_ID, { status: OAuthAppStatus.ACTIVE })
      // Check the filter contains status
      const filterArg = findStub.firstCall.args[0]
      expect(filterArg!.status).to.deep.equal({ $eq: OAuthAppStatus.ACTIVE })
    })

    it('should apply search filter with regex escaping when provided', async () => {
      const mockExec = sinon.stub().resolves([])
      const mockLimit = sinon.stub().returns({ exec: mockExec })
      const mockSkip = sinon.stub().returns({ limit: mockLimit })
      const mockSort = sinon.stub().returns({ skip: mockSkip })
      const findStub = sinon.stub(OAuthApp, 'find').returns({ sort: mockSort } as any)
      sinon.stub(OAuthApp, 'countDocuments').resolves(0)

      await service.listApps(VALID_ORG_ID, VALID_USER_ID, { search: 'test.app' })
      // Check the filter contains $or with regex
      const filterArg = findStub.firstCall.args[0]
      expect(filterArg!.$or).to.exist
      expect(filterArg!.$or).to.have.length(2)
    })

    it('should calculate totalPages correctly', async () => {
      const mockExec = sinon.stub().resolves([])
      const mockLimit = sinon.stub().returns({ exec: mockExec })
      const mockSkip = sinon.stub().returns({ limit: mockLimit })
      const mockSort = sinon.stub().returns({ skip: mockSkip })
      sinon.stub(OAuthApp, 'find').returns({ sort: mockSort } as any)
      sinon.stub(OAuthApp, 'countDocuments').resolves(45)

      const result = await service.listApps(VALID_ORG_ID, VALID_USER_ID, { page: 1, limit: 10 })
      expect(result.pagination.totalPages).to.equal(5)
      expect(result.pagination.total).to.equal(45)
    })
  })

  // =========================================================================
  // updateApp - conditional field updates
  // =========================================================================
  describe('updateApp', () => {
    it('should throw NotFoundError when app not found', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(null)

      try {
        await service.updateApp(VALID_APP_ID, VALID_ORG_ID, VALID_USER_ID, true, { name: 'New Name' })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })

    it('should validate scopes when allowedScopes is provided', async () => {
      const mockApp = {
        _id: { toString: () => 'app-1' },
        name: 'Old',
        save: sinon.stub().resolves(),
        redirectUris: [],
        allowedGrantTypes: [],
        allowedScopes: [],
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)

      await service.updateApp(VALID_APP_ID, VALID_ORG_ID, VALID_USER_ID, true, { allowedScopes: ['user:read'] })
      expect(mockScopeValidatorService.validateRequestedScopes.calledOnce).to.be.true
    })

    it('should validate redirectUris when provided', async () => {
      const mockApp = {
        _id: { toString: () => 'app-1' },
        name: 'Old',
        save: sinon.stub().resolves(),
        redirectUris: [],
        allowedGrantTypes: [],
        allowedScopes: [],
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)

      // Valid https redirect URI
      await service.updateApp(VALID_APP_ID, VALID_ORG_ID, VALID_USER_ID, true, { redirectUris: ['https://example.com/callback'] })
    })

    it('should validate grantTypes when allowedGrantTypes is provided', async () => {
      const mockApp = {
        _id: { toString: () => 'app-1' },
        name: 'Old',
        save: sinon.stub().resolves(),
        redirectUris: [],
        allowedGrantTypes: [],
        allowedScopes: [],
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)

      // Invalid grant type
      try {
        await service.updateApp(VALID_APP_ID, VALID_ORG_ID, VALID_USER_ID, true, { allowedGrantTypes: ['invalid_grant'] })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError)
      }
    })

    it('should update all optional fields when provided', async () => {
      const mockApp = {
        _id: { toString: () => 'app-1' },
        name: 'Old',
        description: 'Old desc',
        redirectUris: [],
        allowedGrantTypes: [],
        allowedScopes: [],
        homepageUrl: undefined,
        privacyPolicyUrl: undefined,
        termsOfServiceUrl: undefined,
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 2592000,
        save: sinon.stub().resolves(),
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)

      await service.updateApp(VALID_APP_ID, VALID_ORG_ID, VALID_USER_ID, true, {
        name: 'New',
        description: 'New desc',
        homepageUrl: 'https://home.com',
        privacyPolicyUrl: 'https://privacy.com',
        termsOfServiceUrl: 'https://terms.com',
        accessTokenLifetime: 7200,
        refreshTokenLifetime: 5184000,
      })

      expect(mockApp.name).to.equal('New')
      expect(mockApp.description).to.equal('New desc')
      expect(mockApp.homepageUrl).to.equal('https://home.com')
      expect(mockApp.accessTokenLifetime).to.equal(7200)
    })

    it('should handle null homepageUrl (set to undefined)', async () => {
      const mockApp = {
        _id: { toString: () => 'app-1' },
        name: 'Old',
        homepageUrl: 'https://old.com',
        privacyPolicyUrl: 'https://old-privacy.com',
        termsOfServiceUrl: 'https://old-terms.com',
        save: sinon.stub().resolves(),
        redirectUris: [],
        allowedGrantTypes: [],
        allowedScopes: [],
      }
      sinon.stub(OAuthApp, 'findOne').resolves(mockApp as any)

      await service.updateApp(VALID_APP_ID, VALID_ORG_ID, VALID_USER_ID, true, {
        homepageUrl: null,
        privacyPolicyUrl: null,
        termsOfServiceUrl: null,
      })

      expect(mockApp.homepageUrl).to.be.undefined
      expect(mockApp.privacyPolicyUrl).to.be.undefined
      expect(mockApp.termsOfServiceUrl).to.be.undefined
    })
  })

  // =========================================================================
  // suspendApp - branches
  // =========================================================================
  describe('suspendApp', () => {
    it('should throw NotFoundError when app not found', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(null)

      try {
        await service.suspendApp(VALID_APP_ID, VALID_ORG_ID, VALID_USER_ID)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })

    it('should throw ConflictError when already suspended', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({
        _id: { toString: () => 'app-1' },
        status: OAuthAppStatus.SUSPENDED,
        save: sinon.stub().resolves(),
      } as any)

      try {
        await service.suspendApp(VALID_APP_ID, VALID_ORG_ID, VALID_USER_ID)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(ConflictError)
        expect((error as Error).message).to.include('already suspended')
      }
    })
  })

  // =========================================================================
  // activateApp - branches
  // =========================================================================
  describe('activateApp', () => {
    it('should throw NotFoundError when app not found', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(null)

      try {
        await service.activateApp(VALID_APP_ID, VALID_ORG_ID, VALID_USER_ID)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })

    it('should throw BadRequestError when app is revoked', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({
        _id: { toString: () => 'app-1' },
        status: OAuthAppStatus.REVOKED,
        save: sinon.stub().resolves(),
      } as any)

      try {
        await service.activateApp(VALID_APP_ID, VALID_ORG_ID, VALID_USER_ID)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError)
        expect((error as Error).message).to.include('Cannot activate a revoked app')
      }
    })

    it('should throw ConflictError when already active', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({
        _id: { toString: () => 'app-1' },
        status: OAuthAppStatus.ACTIVE,
        save: sinon.stub().resolves(),
      } as any)

      try {
        await service.activateApp(VALID_APP_ID, VALID_ORG_ID, VALID_USER_ID)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(ConflictError)
        expect((error as Error).message).to.include('already active')
      }
    })
  })

  // =========================================================================
  // validateRedirectUris - branches
  // =========================================================================
  describe('validateRedirectUris (private)', () => {
    it('should accept localhost HTTP', () => {
      // Valid: http://localhost/callback
      expect(() => {
        ;(service as any).validateRedirectUris(['http://localhost/callback'])
      }).to.not.throw()
    })

    it('should accept 127.0.0.1 HTTP', () => {
      expect(() => {
        ;(service as any).validateRedirectUris(['http://127.0.0.1/callback'])
      }).to.not.throw()
    })

    it('should accept HTTPS URLs', () => {
      expect(() => {
        ;(service as any).validateRedirectUris(['https://example.com/callback'])
      }).to.not.throw()
    })

    it('should reject non-HTTPS non-localhost URLs', () => {
      try {
        ;(service as any).validateRedirectUris(['http://example.com/callback'])
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidRedirectUriError)
        expect((error as Error).message).to.include('must use HTTPS')
      }
    })

    for (const uri of [
      'https://ok.example/cb#',
      'https://user:pw@ok.example/cb',
      'https://*.example/cb',
      'https:ok.example/cb',
      'https://ok.example/c b',
    ]) {
      it(`refuses ${uri} in both checks, and an app keeps it if it has it`, () => {
        const check = service as any
        expect(() => check.validateRedirectUris([uri])).to.throw(InvalidRedirectUriError)
        expect(() => check.validateDcrRedirectUris([uri])).to.throw(InvalidRedirectUriError)
        expect(() => check.validateRedirectUris([uri], [uri])).to.not.throw()
      })
    }

    it('should reject URLs with fragments', () => {
      try {
        ;(service as any).validateRedirectUris(['https://example.com/callback#fragment'])
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidRedirectUriError)
        expect((error as Error).message).to.include('fragment')
      }
    })

    it('should reject completely invalid URIs', () => {
      try {
        ;(service as any).validateRedirectUris(['not-a-url'])
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidRedirectUriError)
        expect((error as Error).message).to.include('Invalid redirect URI')
      }
    })

    it('should accept whitelisted custom redirect URIs', () => {
      // This tests the ALLOWED_CUSTOM_REDIRECT_URIS continue branch
      expect(() => {
        ;(service as any).validateRedirectUris(['cursor://anysphere.cursor-mcp/oauth/callback'])
      }).to.not.throw()
    })
  })

  // =========================================================================
  // validateGrantTypes - branches
  // =========================================================================
  describe('validateGrantTypes (private)', () => {
    it('should accept valid grant types', () => {
      expect(() => {
        ;(service as any).validateGrantTypes([OAuthGrantType.AUTHORIZATION_CODE, OAuthGrantType.REFRESH_TOKEN])
      }).to.not.throw()
    })

    it('should reject invalid grant type', () => {
      try {
        ;(service as any).validateGrantTypes(['invalid_grant'])
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError)
        expect((error as Error).message).to.include('Invalid grant type')
      }
    })
  })

  // =========================================================================
  // validateRedirectUriForApp
  // =========================================================================
  describe('validateRedirectUriForApp', () => {
    it('should throw InvalidRedirectUriError when URI not in app redirectUris', () => {
      const app = { redirectUris: ['https://a.com/callback'] } as any

      try {
        service.validateRedirectUriForApp(app, 'https://b.com/callback')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidRedirectUriError)
      }
    })

    it('should pass when URI is in app redirectUris', () => {
      const app = { redirectUris: ['https://a.com/callback'] } as any
      expect(() => service.validateRedirectUriForApp(app, 'https://a.com/callback')).to.not.throw()
    })
  })

  // =========================================================================
  // isGrantTypeAllowed
  // =========================================================================
  describe('isGrantTypeAllowed', () => {
    it('should return true when grant type is allowed', () => {
      const app = { allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE] } as any
      expect(service.isGrantTypeAllowed(app, OAuthGrantType.AUTHORIZATION_CODE)).to.be.true
    })

    it('should return false when grant type is not allowed', () => {
      const app = { allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE] } as any
      expect(service.isGrantTypeAllowed(app, 'client_credentials')).to.be.false
    })
  })

  describe('createDynamicClient', () => {
    it('should reject client_credentials', async () => {
      try {
        await service.createDynamicClient({
          orgId: VALID_ORG_ID,
          createdBy: VALID_USER_ID,
          name: 'Cursor',
          redirectUris: ['https://example.com/cb'],
          allowedGrantTypes: [OAuthGrantType.CLIENT_CREDENTIALS],
          allowedScopes: ['user:read'],
          isConfidential: false,
        })
        expect.fail('should have thrown')
      } catch (err: any) {
        expect(err).to.be.instanceOf(BadRequestError)
      }
    })

    it('should allow a private-use redirect URI', async () => {
      const mockApp = {
        _id: new Types.ObjectId(),
        slug: 'dcr',
        clientId: 'cid',
        name: 'Cursor',
        redirectUris: ['cursor://anysphere.cursor-mcp/oauth/callback'],
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE, OAuthGrantType.REFRESH_TOKEN],
        allowedScopes: ['user:read'],
        status: OAuthAppStatus.ACTIVE,
        isConfidential: false,
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 2592000,
        createdAt: new Date(),
        updatedAt: new Date(),
      }
      const createStub = sinon.stub(OAuthApp, 'create').resolves(mockApp as any)
      await service.createDynamicClient({
          orgId: VALID_ORG_ID,
          createdBy: VALID_USER_ID,
        name: 'Cursor',
        redirectUris: ['cursor://anysphere.cursor-mcp/oauth/callback'],
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE, OAuthGrantType.REFRESH_TOKEN],
        allowedScopes: ['user:read'],
        isConfidential: false,
      })
      expect(createStub.calledOnce).to.be.true
      expect(createStub.firstCall.args[0]!.isDynamic).to.be.true
    })
  })

  // =========================================================================
  // deleteApp
  // =========================================================================
  describe('deleteApp', () => {
    it('should throw NotFoundError when app not found', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(null)

      try {
        await service.deleteApp(VALID_APP_ID, VALID_ORG_ID, VALID_USER_ID)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })
  })

  // =========================================================================
  // regenerateSecret
  // =========================================================================
  describe('regenerateSecret', () => {
    it('should throw NotFoundError when app not found', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(null)

      try {
        await service.regenerateSecret(VALID_APP_ID, VALID_ORG_ID, VALID_USER_ID)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })
  })
})
}

describe('isAppUsableInOrg', () => {
  const appOrgId = new Types.ObjectId()
  const otherOrgId = new Types.ObjectId().toString()

  it('allows the workspace that owns the app and refuses another one', () => {
    const app = { orgId: appOrgId.toString(), clientId: 'c1' } as any
    expect(isAppUsableInOrg(app, appOrgId.toString())).to.be.true
    expect(isAppUsableInOrg(app, otherOrgId)).to.be.false
  })

  it('allows every workspace for dynamic apps and the first-party device app', () => {
    expect(isAppUsableInOrg({ orgId: appOrgId, clientId: 'c1', isDynamic: true } as any, otherOrgId)).to.be.true
    expect(isAppUsableInOrg({ orgId: appOrgId, clientId: FIRST_PARTY_DEVICE_CLIENT_ID } as any, otherOrgId)).to.be.true
  })
})
