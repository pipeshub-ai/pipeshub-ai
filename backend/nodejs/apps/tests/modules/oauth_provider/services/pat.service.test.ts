import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Types } from 'mongoose'
import { PatService } from '../../../../src/modules/oauth_provider/services/pat.service'
import { OAuthApp, OAuthAppStatus } from '../../../../src/modules/oauth_provider/schema/oauth.app.schema'
import { ScopeValidatorService } from '../../../../src/modules/oauth_provider/services/scope.validator.service'
import { DefaultMcpScopes } from '../../../../src/modules/oauth_provider/config/scopes.config'
import { InvalidScopeError } from '../../../../src/libs/errors/oauth.errors'
import { NotFoundError } from '../../../../src/libs/errors/http.errors'
import { Users } from '../../../../src/modules/user_management/schema/users.schema'
import { createMockLogger, createSnakeCaseLogKeyGuard } from '../../../helpers/mock-logger'
import { Logger } from '../../../../src/libs/services/logger.service'
import { captureLogRecords, inRequestContext, newRequestId, recordsOf } from '../../../helpers/log-capture'
import * as userAdminService from '../../../../src/modules/user_management/services/user-admin.service'

const SECONDS_PER_DAY = 86400

describe('PatService', () => {
  let service: PatService
  let mockLogger: any
  let mockEncryptionService: any
  let mockConfigService: any
  let mockOAuthTokenService: any
  // Real ScopeValidatorService — no external deps, and this is the one
  // place PAT scope authorization is actually enforced.
  let scopeValidatorService: ScopeValidatorService

  const orgId = new Types.ObjectId().toString()
  const userId = new Types.ObjectId().toString()
  const patClientId = `pat-system:${orgId}`

  beforeEach(() => {
    mockLogger = createMockLogger()
    mockEncryptionService = {
      encrypt: sinon.stub().returns('encrypted-secret'),
    }
    mockConfigService = {
      getMcpScopes: sinon.stub().resolves(DefaultMcpScopes),
      getMcpScopesVersion: sinon.stub().resolves(undefined),
    }
    mockOAuthTokenService = {
      generateTokens: sinon.stub().resolves({
        accessToken: 'raw-token',
        accessTokenId: new Types.ObjectId().toString(),
        tokenType: 'Bearer',
        expiresIn: 90 * SECONDS_PER_DAY,
        scope: DefaultMcpScopes.join(' '),
      }),
      listAccessTokensForUser: sinon.stub().resolves([]),
      revokeAccessTokenById: sinon.stub().resolves(true),
      listAccessTokensForClientPaginated: sinon.stub().resolves({ tokens: [], total: 0 }),
      revokeAccessTokenByIdForClient: sinon.stub().resolves(true),
    }
    scopeValidatorService = new ScopeValidatorService()

    service = new PatService(
      mockLogger,
      mockEncryptionService,
      mockConfigService,
      mockOAuthTokenService,
      scopeValidatorService,
    )
    sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(false)
  })

  const snakeCaseKeys = createSnakeCaseLogKeyGuard()
  after(() => snakeCaseKeys.report())

  afterEach(function () {
    snakeCaseKeys.check(this, mockLogger)
    sinon.restore()
  })

  describe('getDefaultScopes', () => {
    it('delegates to ConfigService.getMcpScopes', async () => {
      const scopes = await service.getDefaultScopes()
      expect(scopes).to.deep.equal(DefaultMcpScopes)
      expect(mockConfigService.getMcpScopes.calledOnce).to.be.true
    })
  })

  describe('createToken', () => {
    const existingApp = {
      clientId: patClientId,
      accessTokenLifetime: 3600,
      createdBy: new Types.ObjectId(),
    } as any

    it('defaults to the full MCP scope set when no scopes are requested', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(existingApp)

      await service.createToken(orgId, userId, 'Test User', { name: 'my token' })

      const scopesArg = mockOAuthTokenService.generateTokens.firstCall.args[3]
      expect(scopesArg).to.deep.equal(DefaultMcpScopes)
    })

    it('throws InvalidScopeError when a member requests an admin-only scope', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(existingApp)

      try {
        await service.createToken(orgId, userId, 'Test User', {
          name: 'my token',
          scopes: ['org:admin'],
        })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidScopeError)
      }
      expect(mockOAuthTokenService.generateTokens.called).to.be.false
    })

    it('creates the org PAT app with a deterministic clientId when none exists yet', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(null)
      const createStub = sinon.stub(OAuthApp, 'create').resolves(existingApp)

      await service.createToken(orgId, userId, 'Test User', { name: 'my token' })

      expect(createStub.calledOnce).to.be.true
      expect(createStub.firstCall.args[0]).to.include({ clientId: patClientId })
      expect(mockEncryptionService.encrypt.calledOnce).to.be.true
    })

    it('recovers from a concurrent create race by re-fetching the winner app', async () => {
      const findOneStub = sinon.stub(OAuthApp, 'findOne')
      findOneStub.onCall(0).resolves(null)
      findOneStub.onCall(1).resolves(existingApp)
      sinon.stub(OAuthApp, 'create').rejects(new Error('E11000 duplicate key'))

      const result = await service.createToken(orgId, userId, 'Test User', { name: 'my token' })

      expect(result.accessToken).to.equal('phpat_raw-token')
      expect(findOneStub.callCount).to.equal(2)
    })

    it('propagates the create error when no app exists after a failed create (not a race)', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(null)
      sinon.stub(OAuthApp, 'create').rejects(new Error('some other db error'))

      try {
        await service.createToken(orgId, userId, 'Test User', { name: 'my token' })
        expect.fail('Should have thrown')
      } catch (error) {
        expect((error as Error).message).to.equal('some other db error')
      }
    })

    const expiryCases: Array<[7 | 30 | 90 | 365 | undefined, number]> = [
      [7, 7 * SECONDS_PER_DAY],
      [30, 30 * SECONDS_PER_DAY],
      [90, 90 * SECONDS_PER_DAY],
      [365, 365 * SECONDS_PER_DAY],
      [undefined, 30 * SECONDS_PER_DAY],
    ]
    for (const [expiryDays, expectedSeconds] of expiryCases) {
      it(`resolves expiryDays=${expiryDays} to a ${expectedSeconds}s lifetime`, async () => {
        sinon.stub(OAuthApp, 'findOne').resolves(existingApp)

        await service.createToken(orgId, userId, 'Test User', {
          name: 'my token',
          expiryDays,
        })

        const opts = mockOAuthTokenService.generateTokens.firstCall.args[7]
        expect(opts.accessTokenLifetimeOverrideSeconds).to.equal(expectedSeconds)
      })
    }

    it('always mints without a refresh token', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(existingApp)

      await service.createToken(orgId, userId, 'Test User', { name: 'my token' })

      expect(mockOAuthTokenService.generateTokens.firstCall.args[4]).to.equal(false)
    })

    it('returns a PatWithSecret whose id matches the minted accessTokenId', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(existingApp)
      const accessTokenId = new Types.ObjectId().toString()
      mockOAuthTokenService.generateTokens.resolves({
        accessToken: 'raw-token-2',
        accessTokenId,
        tokenType: 'Bearer',
        expiresIn: 90 * SECONDS_PER_DAY,
        scope: DefaultMcpScopes.join(' '),
      })

      const result = await service.createToken(orgId, userId, 'Test User', { name: 'my token' })

      expect(result.id).to.equal(accessTokenId)
      expect(result.accessToken).to.equal('phpat_raw-token-2')
      expect(result.name).to.equal('my token')
    })

    it("logs one INFO with the scopes and the expiry, never the token's name", async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(existingApp)

      await service.createToken(orgId, userId, 'Test User', { name: 'n5a7-pat-label', expiryDays: 7 })

      expect(mockLogger.info.args).to.deep.equal([
        ['Personal access token created', { org_id: orgId, user_id: userId, scopes: DefaultMcpScopes, expiry_days: 7 }],
      ])
    })

    it('prefixes the returned access token with phpat_', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(existingApp)

      const result = await service.createToken(orgId, userId, 'Test User', { name: 'my token' })

      expect(result.accessToken).to.equal('phpat_raw-token')
      expect(result.accessToken.startsWith('phpat_')).to.be.true
    })

    const asAdmin = () => (userAdminService.isUserOrgAdmin as sinon.SinonStub).resolves(true)
    const mintedScopes = () => mockOAuthTokenService.generateTokens.firstCall.args[3]
    const mint = async (scopes?: string[]) => {
      sinon.stub(OAuthApp, 'findOne').resolves(existingApp)
      await service.createToken(orgId, userId, 'Test User', { name: 't', scopes })
      return mintedScopes()
    }
    const refusal = async (scopes: string[]) => {
      try {
        await mint(scopes)
      } catch (error) {
        expect(mockOAuthTokenService.generateTokens.called).to.be.false
        return error
      }
      return expect.fail('Should have thrown')
    }

    it("reads the caller's role from the store", async () => {
      await mint()
      expect((userAdminService.isUserOrgAdmin as sinon.SinonStub).calledOnceWith(userId, orgId)).to.be.true
    })

    it('stores every scope any PAT may hold, admin-only ones included, on a new PAT app', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(null)
      const createStub = sinon.stub(OAuthApp, 'create').resolves(existingApp)

      await service.createToken(orgId, userId, 'Test User', { name: 'my token' })

      const stored = createStub.firstCall.args[0] as any
      expect(stored.allowedScopes).to.include.members(['org:admin', 'agent:write', 'kb:read', 'openid'])
    })

    it('lets a member mint non-admin scopes outside the MCP set', async () => {
      expect(await mint(['agent:write', 'conversation:read'])).to.deep.equal(['agent:write', 'conversation:read'])
    })

    it('lets a member still mint openid, profile, email and offline_access', async () => {
      const oidc = ['openid', 'profile', 'email', 'offline_access', 'kb:read']
      expect(await mint(oidc)).to.deep.equal(oidc)
    })

    it('lets an org admin mint admin-only scopes', async () => {
      asAdmin()
      expect(await mint(['org:admin', 'kb:read'])).to.deep.equal(['org:admin', 'kb:read'])
    })

    it('refuses a stock MCP scope the operator removed from MCP_SCOPES, even for an admin', async () => {
      asAdmin()
      mockConfigService.getMcpScopes.resolves(DefaultMcpScopes.filter((s) => s !== 'kb:write'))
      expect(await refusal(['kb:write'])).to.be.instanceOf(InvalidScopeError)
    })

    it('leaves scopes outside the stock MCP set to the role when MCP_SCOPES is narrowed', async () => {
      mockConfigService.getMcpScopes.resolves(['kb:read'])
      expect(await mint(['agent:write'])).to.deep.equal(['agent:write'])
    })

    it('defaults to the same scopes as before for a member on the stock MCP_SCOPES', async () => {
      expect(await mint()).to.deep.equal(DefaultMcpScopes)
    })

    it('defaults to MCP_SCOPES cut to what the role may hold', async () => {
      mockConfigService.getMcpScopes.resolves(['kb:read', 'org:admin'])
      expect(await mint()).to.deep.equal(['kb:read'])
    })

    it('refuses a no-scopes request when nothing in MCP_SCOPES is left for the role', async () => {
      mockConfigService.getMcpScopes.resolves(['org:admin'])
      expect(await refusal([])).to.be.instanceOf(InvalidScopeError)
    })
  })

  describe('getAllowedScopes', () => {
    it('gives a member every non-admin scope, OIDC ones included, on the stock MCP_SCOPES', async () => {
      const scopes = await service.getAllowedScopes(false)

      expect(scopes).to.include.members(['agent:write', 'conversation:read', 'kb:read', 'openid', 'offline_access'])
      expect(scopes).to.not.include.any.members(['org:admin', 'user:delete', 'data_explorer:read'])
    })

    it('gives an org admin the admin-only scopes too', async () => {
      expect(await service.getAllowedScopes(true)).to.include.members(['org:admin', 'user:delete'])
    })

    // The stock list an earlier release shipped (the env templates and every Compose file), before semantic:read and conversation:read were added.
    const OLD_STOCK = [
      'openid', 'profile', 'email', 'offline_access', 'semantic:write', 'conversation:write', 'conversation:chat', 'kb:read', 'kb:write',
      'kb:upload', 'team:read', 'user:read', 'usergroup:read', 'config:read', 'agent:read', 'agent:execute', 'connector:read',
      'connector:write', 'connector:sync', 'code:read', 'project:read', 'project:write', 'project:delete',
    ]

    it('an old line with no MCP_SCOPES_VERSION still gets the scopes added later', async () => {
      mockConfigService.getMcpScopes.resolves(OLD_STOCK)
      const scopes = await service.getAllowedScopes(false)

      expect(scopes).to.include.members(['semantic:read', 'conversation:read', 'kb:write'])
    })

    it('a current-version line that omits the two new scopes keeps them removed', async () => {
      mockConfigService.getMcpScopesVersion.resolves('2')
      mockConfigService.getMcpScopes.resolves(OLD_STOCK)
      const scopes = await service.getAllowedScopes(false)

      expect(scopes).to.not.include.members(['semantic:read'])
      expect(scopes).to.not.include('conversation:read')
      expect(scopes).to.include('kb:write')
    })

    it('a version-1 removal is still honoured, and the later scopes are still granted', async () => {
      mockConfigService.getMcpScopes.resolves(OLD_STOCK.filter((s) => s !== 'kb:write'))
      const scopes = await service.getAllowedScopes(false)

      expect(scopes).to.not.include('kb:write')
      expect(scopes).to.include.members(['conversation:read', 'semantic:read'])
    })

    it('an unknown or future version fails closed: every stock scope missing from the line is removed, with one warning', async () => {
      for (const version of ['3', 'abc', '2.5', '-1']) {
        mockConfigService.getMcpScopesVersion.resolves(version)
        mockConfigService.getMcpScopes.resolves(OLD_STOCK)
        const scopes = await service.getAllowedScopes(false)

        expect(scopes, version).to.not.include('conversation:read')
        expect(scopes, version).to.include('kb:write')
      }
      expect(mockLogger.warn.callCount).to.equal(1)
    })

    it('drops only the stock scopes MCP_SCOPES leaves out', async () => {
      mockConfigService.getMcpScopes.resolves(['kb:read', 'org:admin'])
      const scopes = await service.getAllowedScopes(false)

      expect(scopes).to.include.members(['kb:read', 'agent:write', 'conversation:read'])
      expect(scopes).to.not.include.any.members(['kb:write', 'openid', 'org:admin'])
    })
  })

  describe('listTokens', () => {
    it('returns an empty list without querying tokens when the org has no PAT app yet', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(null)

      const tokens = await service.listTokens(orgId, userId)

      expect(tokens).to.deep.equal([])
      expect(mockOAuthTokenService.listAccessTokensForUser.called).to.be.false
    })

    it('maps TokenListItem[] to PatListItem[], defaulting an unnamed token', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: patClientId } as any)
      const now = new Date()
      mockOAuthTokenService.listAccessTokensForUser.resolves([
        {
          id: 'tok-1',
          tokenType: 'access',
          scopes: ['kb:read'],
          createdAt: now,
          expiresAt: now,
          isRevoked: false,
          name: 'named token',
          lastUsedAt: now,
        },
        {
          id: 'tok-2',
          tokenType: 'access',
          scopes: ['kb:read'],
          createdAt: now,
          expiresAt: now,
          isRevoked: false,
        },
      ])

      const tokens = await service.listTokens(orgId, userId)

      expect(tokens).to.have.lengthOf(2)
      expect(tokens[0]!.name).to.equal('named token')
      expect(tokens[1]!.name).to.equal('(unnamed token)')
      expect(mockOAuthTokenService.listAccessTokensForUser.firstCall.args).to.deep.equal([
        patClientId,
        userId,
      ])
    })

    it('lists tokens issued with a 365-day or never-expiring lifetime with their stored expiry', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: patClientId } as any)
      const now = Date.now()
      const year = new Date(now + 365 * SECONDS_PER_DAY * 1000)
      const never = new Date(now + 365 * 100 * SECONDS_PER_DAY * 1000)
      mockOAuthTokenService.listAccessTokensForUser.resolves(
        [year, never].map((expiresAt, i) => ({
          id: `old-${i}`,
          tokenType: 'access',
          scopes: ['kb:read'],
          createdAt: new Date(now),
          expiresAt,
          isRevoked: false,
        })),
      )

      const tokens = await service.listTokens(orgId, userId)

      expect(tokens.map((t) => t.expiresAt)).to.deep.equal([year, never])
    })
  })

  describe('revokeToken', () => {
    it('throws NotFoundError when the org has no PAT app yet', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(null)

      try {
        await service.revokeToken(orgId, userId, 'tok-1')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })

    it('throws NotFoundError when revokeAccessTokenById finds nothing to revoke', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: patClientId } as any)
      mockOAuthTokenService.revokeAccessTokenById.resolves(false)

      try {
        await service.revokeToken(orgId, userId, 'tok-1')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })

    it('revokes and logs on success', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: patClientId } as any)
      mockOAuthTokenService.revokeAccessTokenById.resolves(true)

      await service.revokeToken(orgId, userId, 'tok-1', 'no longer needed')

      expect(mockOAuthTokenService.revokeAccessTokenById.firstCall.args).to.deep.equal([
        'tok-1',
        patClientId,
        userId,
        userId,
        'no longer needed',
      ])
      expect(mockLogger.info.args).to.deep.equal([
        ['Personal access token revoked', { org_id: orgId, user_id: userId, pat_id: 'tok-1' }],
      ])
    })
  })

  it("takes a reason only the server sets as no reason, from the owner and from an administrator", async () => {
    sinon.stub(OAuthApp, 'findOne').resolves({ clientId: patClientId } as any)
    mockOAuthTokenService.revokeAccessTokenById.resolves(true)
    mockOAuthTokenService.revokeAccessTokenByIdForClient.resolves(true)

    for (const reserved of ['owner_removed', 'owner_deactivated', 'owner_\u0000removed\u0000']) {
      await service.revokeToken(orgId, userId, 'tok-1', reserved)
      await service.adminRevokeToken(orgId, userId, 'tok-1', reserved)
    }

    expect(mockOAuthTokenService.revokeAccessTokenById.args.map((a: unknown[]) => a[4])).to.deep.equal(Array(3).fill('Revoked by owner'))
    expect(mockOAuthTokenService.revokeAccessTokenByIdForClient.args.map((a: unknown[]) => a[3])).to.deep.equal(Array(3).fill('Revoked by org admin'))
  })

  describe('listAllTokens', () => {
    function stubUsersFind(users: any[]) {
      sinon.stub(Users, 'find').returns({
        select: sinon.stub().returnsThis(),
        lean: sinon.stub().returnsThis(),
        exec: sinon.stub().resolves(users),
      } as any)
    }

    it('returns an empty page without querying tokens when the org has no PAT app yet', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(null)

      const result = await service.listAllTokens(orgId)

      expect(result).to.deep.equal({
        data: [],
        pagination: { page: 1, limit: 100, total: 0, totalPages: 0 },
      })
      expect(mockOAuthTokenService.listAccessTokensForClientPaginated.called).to.be.false
    })

    it('lists tokens across all users and attaches owner info', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: patClientId } as any)
      const now = new Date()
      const ownerId = new Types.ObjectId().toString()
      mockOAuthTokenService.listAccessTokensForClientPaginated.resolves({
        tokens: [
          {
            id: 'tok-1',
            tokenType: 'access',
            userId: ownerId,
            scopes: ['kb:read'],
            createdAt: now,
            expiresAt: now,
            isRevoked: false,
            name: 'named token',
            lastUsedAt: now,
          },
        ],
        total: 1,
      })
      stubUsersFind([
        { _id: new Types.ObjectId(ownerId), email: 'owner@example.com', fullName: 'Owner', isDeleted: false },
      ])

      const result = await service.listAllTokens(orgId)

      expect(result.data).to.have.lengthOf(1)
      expect(result.data[0]).to.include({
        id: 'tok-1',
        userId: ownerId,
        ownerEmail: 'owner@example.com',
        ownerFullName: 'Owner',
        ownerDeleted: false,
        isRevoked: false,
      })
      expect(result.pagination).to.deep.equal({ page: 1, limit: 100, total: 1, totalPages: 1 })
      expect(mockOAuthTokenService.listAccessTokensForClientPaginated.firstCall.args).to.deep.equal([
        patClientId,
        1,
        100,
      ])
    })

    it('passes through the requested page/limit', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: patClientId } as any)
      stubUsersFind([])

      await service.listAllTokens(orgId, 2, 25)

      expect(mockOAuthTokenService.listAccessTokensForClientPaginated.firstCall.args).to.deep.equal([
        patClientId,
        2,
        25,
      ])
    })

    it('marks a token owned by a deleted user as ownerDeleted, keeping it in the list', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: patClientId } as any)
      const now = new Date()
      const deletedOwnerId = new Types.ObjectId().toString()
      mockOAuthTokenService.listAccessTokensForClientPaginated.resolves({
        tokens: [
          {
            id: 'tok-1',
            tokenType: 'access',
            userId: deletedOwnerId,
            scopes: ['kb:read'],
            createdAt: now,
            expiresAt: now,
            isRevoked: true,
            name: 'named token',
          },
        ],
        total: 1,
      })
      // Deliberately still returned by Users.find — the fix is that
      // listAllTokens no longer filters isDeleted: false out of that
      // query, so a soft-deleted owner's name/email still resolve.
      stubUsersFind([
        {
          _id: new Types.ObjectId(deletedOwnerId),
          email: 'gone@example.com',
          fullName: 'Departed Employee',
          isDeleted: true,
        },
      ])

      const result = await service.listAllTokens(orgId)

      expect(result.data[0]).to.include({
        ownerEmail: 'gone@example.com',
        ownerFullName: 'Departed Employee',
        ownerDeleted: true,
        isRevoked: true,
      })
    })

    it('marks a token as ownerDeleted when the owner no longer resolves at all', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: patClientId } as any)
      const now = new Date()
      mockOAuthTokenService.listAccessTokensForClientPaginated.resolves({
        tokens: [
          {
            id: 'tok-1',
            tokenType: 'access',
            userId: new Types.ObjectId().toString(),
            scopes: ['kb:read'],
            createdAt: now,
            expiresAt: now,
            isRevoked: false,
          },
        ],
        total: 1,
      })
      stubUsersFind([])

      const result = await service.listAllTokens(orgId)

      expect(result.data[0]!.ownerDeleted).to.be.true
      expect(result.data[0]!.ownerEmail).to.be.undefined
    })
  })

  describe('adminRevokeToken', () => {
    it('throws NotFoundError when the org has no PAT app yet', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(null)

      try {
        await service.adminRevokeToken(orgId, userId, 'tok-1')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })

    it('throws NotFoundError when revokeAccessTokenByIdForClient finds nothing to revoke', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: patClientId } as any)
      mockOAuthTokenService.revokeAccessTokenByIdForClient.resolves(false)

      try {
        await service.adminRevokeToken(orgId, userId, 'tok-1')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })

    it('revokes any user\'s token, not just the admin\'s own', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: patClientId } as any)
      mockOAuthTokenService.revokeAccessTokenByIdForClient.resolves(true)

      await service.adminRevokeToken(orgId, userId, 'tok-1', 'departed employee')

      expect(mockOAuthTokenService.revokeAccessTokenByIdForClient.firstCall.args).to.deep.equal([
        'tok-1',
        patClientId,
        userId,
        'departed employee',
      ])
      expect(mockLogger.info.args).to.deep.equal([
        ['Personal access token revoked by admin', { org_id: orgId, user_id: userId, pat_id: 'tok-1' }],
      ])
    })
  })

  describe('knowledge limit', () => {
    it('mints the token with the picked limit and returns it', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({
        clientId: patClientId, accessTokenLifetime: 3600, createdBy: new Types.ObjectId(),
      } as any)
      const knowledgeLimit = { apps: ['app-1'], recordGroups: [], records: ['folder-1'] }

      const created = await service.createToken(orgId, userId, 'Test User', { name: 'limited', knowledgeLimit })

      expect(mockOAuthTokenService.generateTokens.firstCall.args[7]).to.deep.include({ knowledgeLimit })
      expect(created.knowledgeLimit).to.deep.equal(knowledgeLimit)
    })
  })

  describe('updateKnowledgeLimit', () => {
    const tokenId = new Types.ObjectId().toString()
    const stored = {
      id: tokenId,
      tokenType: 'access',
      userId,
      scopes: ['kb:read'],
      createdAt: new Date('2026-01-01'),
      expiresAt: new Date('2026-02-01'),
      isRevoked: false,
      name: 'ci',
      lastUsedAt: undefined,
    }

    it('throws NotFoundError when the org has no PAT app yet', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves(null)
      mockOAuthTokenService.setAccessTokenKnowledgeLimit = sinon.stub()

      let caught: unknown
      try {
        await service.updateKnowledgeLimit(orgId, userId, tokenId, null)
      } catch (e) {
        caught = e
      }
      expect(caught).to.be.instanceOf(NotFoundError)
      expect(mockOAuthTokenService.setAccessTokenKnowledgeLimit.called).to.be.false
    })

    it('throws NotFoundError when the caller has no such live token', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: patClientId } as any)
      mockOAuthTokenService.setAccessTokenKnowledgeLimit = sinon.stub().resolves(null)

      let caught: unknown
      try {
        await service.updateKnowledgeLimit(orgId, userId, tokenId, null)
      } catch (e) {
        caught = e
      }
      expect(caught).to.be.instanceOf(NotFoundError)
    })

    it("changes only the caller's own token under the org's PAT client and returns it", async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: patClientId } as any)
      const knowledgeLimit = { apps: [], recordGroups: ['rg-1'], records: [] }
      mockOAuthTokenService.setAccessTokenKnowledgeLimit = sinon
        .stub()
        .resolves({ ...stored, knowledgeLimit })

      const updated = await service.updateKnowledgeLimit(orgId, userId, tokenId, knowledgeLimit)

      expect(mockOAuthTokenService.setAccessTokenKnowledgeLimit.firstCall.args).to.deep.equal([
        tokenId,
        patClientId,
        userId,
        knowledgeLimit,
      ])
      expect(updated).to.deep.equal({
        id: tokenId,
        name: 'ci',
        scopes: ['kb:read'],
        createdAt: stored.createdAt,
        expiresAt: stored.expiresAt,
        lastUsedAt: undefined,
        knowledgeLimit,
      })
      expect(mockLogger.info.args).to.deep.equal([
        [
          'Personal access token knowledge limit changed',
          { org_id: orgId, user_id: userId, pat_id: tokenId, limited: true, item_count: 1 },
        ],
      ])
    })

    it('removes the limit when given null, so the token sees everything its owner can', async () => {
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: patClientId } as any)
      mockOAuthTokenService.setAccessTokenKnowledgeLimit = sinon.stub().resolves({ ...stored })

      const updated = await service.updateKnowledgeLimit(orgId, userId, tokenId, null)

      expect(mockOAuthTokenService.setAccessTokenKnowledgeLimit.firstCall.args[3]).to.equal(null)
      expect(updated.knowledgeLimit).to.equal(undefined)
    })
  })

  describe('the log record (real Logger)', () => {
    it('shows which token was revoked; a key with "token" in it was masked', async () => {
      const records = captureLogRecords()
      const logged = new PatService(
        Logger.getInstance({ service: 'PatService' }),
        mockEncryptionService,
        mockConfigService,
        mockOAuthTokenService,
        scopeValidatorService,
      )
      sinon.stub(OAuthApp, 'findOne').resolves({ clientId: patClientId } as any)
      const tokenId = new Types.ObjectId().toString()
      const id = newRequestId('pat')

      await inRequestContext(id, () => logged.revokeToken(orgId, userId, tokenId))

      const [line, ...others] = recordsOf(records, id)
      expect(line?.message).to.equal('Personal access token revoked')
      expect(others).to.deep.equal([])
      expect(line?.metadata.pat_id).to.equal(tokenId)
      expect(JSON.stringify(line)).to.not.include('[REDACTED]')
    })
  })
})
