import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import jwt from 'jsonwebtoken'
import { Types } from 'mongoose'
import { OAuthTokenService, isGrantCoveredBy } from '../../../../src/modules/oauth_provider/services/oauth_token.service'
import { OAuthAccessToken } from '../../../../src/modules/oauth_provider/schema/oauth.access_token.schema'
import { OAuthRefreshToken } from '../../../../src/modules/oauth_provider/schema/oauth.refresh_token.schema'
import { OAuthApp } from '../../../../src/modules/oauth_provider/schema/oauth.app.schema'
import {
  InvalidTokenError,
  ExpiredTokenError,
  InvalidGrantError,
  InvalidScopeError,
  InvalidTargetError,
} from '../../../../src/libs/errors/oauth.errors'
import { createMockLogger, createSnakeCaseLogKeyGuard } from '../../../helpers/mock-logger'
import { FIRST_PARTY_DEVICE_CLIENT_ID } from '../../../../src/modules/oauth_provider/constants/constants'
import { NO_APP_CREATOR } from '../../../../src/libs/repositories/oauth-app'
import { setIdentityLookup, type IdentityLookup } from '../../../../src/libs/repositories/identity-lookup'
import { setOAuthTokenRepository, type OAuthTokenRepository } from '../../../../src/libs/repositories/oauth-token'
import { forOrg, getCurrentOrgId } from '../../../../src/libs/context/orgContext'

// OAuthAccessToken.findOne is read with .lean(); a fake has to answer it.
const leanResult = (value: unknown): any => ({ lean: () => Promise.resolve(value) })

// The re-read after a user grant stores its tokens.
function stubCurrentApp(doc: { allowedScopes: string[]; knowledgeLimit?: unknown; clientSecretEncrypted?: string } | null) {
  return sinon.stub(OAuthApp, 'findOne').returns({
    select: sinon.stub().returns({
      lean: sinon.stub().returns({ exec: sinon.stub().resolves(doc) }),
    }),
  } as any)
}

describe('isGrantCoveredBy', () => {
  it('is false for an empty grant, true for a subset, and false when a scope was removed', () => {
    expect(isGrantCoveredBy([], ['org:read'])).to.equal(false)
    expect(isGrantCoveredBy(['org:read'], ['org:read', 'kb:read'])).to.equal(true)
    expect(isGrantCoveredBy(['org:read', 'kb:write'], ['org:read'])).to.equal(false)
    expect(isGrantCoveredBy(['org:read'], undefined)).to.equal(false)
  })
})

describe('OAuthTokenService', () => {
  let service: OAuthTokenService
  let mockLogger: any
  const testSecret = 'test-secret-for-jwt-signing-minimum-length'
  const testIssuer = 'http://test-issuer.com'

  beforeEach(() => {
    mockLogger = {
      info: sinon.stub(),
      warn: sinon.stub(),
      error: sinon.stub(),
      debug: sinon.stub(),
    }
    const jwtConfig = { secret: testSecret } as any
    service = new OAuthTokenService(mockLogger, jwtConfig, testIssuer)
  })

  const snakeCaseKeys = createSnakeCaseLogKeyGuard()
  after(() => snakeCaseKeys.report())

  afterEach(function () {
    snakeCaseKeys.check(this, mockLogger)
    sinon.restore()
  })

  describe('getAlgorithm', () => {
    it('should return HS256 for secret-based config', () => {
      expect(service.getAlgorithm()).to.equal('HS256')
    })
  })

  describe('getKeyId', () => {
    it('should return undefined for HS256', () => {
      expect(service.getKeyId()).to.be.undefined
    })
  })

  describe('getPublicKey', () => {
    it('should return undefined for HS256 config', () => {
      expect(service.getPublicKey()).to.be.undefined
    })
  })

  describe('generateTokens', () => {
    const mockApp = {
      clientId: 'client-1',
      accessTokenLifetime: 3600,
      refreshTokenLifetime: 2592000,
      createdBy: new Types.ObjectId(),
    } as any

    describe('resource indicators (RFC 8707)', () => {
      const mcp = 'http://test-issuer.com/mcp'

      it('names the /mcp audience for that resource, and none when no resource is named', () => {
        expect(service.mcpResource).to.equal(mcp)
        expect(service.audienceFor(undefined)).to.be.undefined
        expect(service.audienceFor('')).to.be.undefined
        expect(service.audienceFor(mcp)).to.equal(mcp)
        expect(service.audienceFor(`${mcp}/`)).to.equal(mcp)
        expect(service.audienceFor([mcp, mcp])).to.equal(mcp)
      })

      it('refuses a resource it does not issue tokens for', () => {
        for (const resource of ['https://other.example/api', [mcp, 'https://other.example/api']]) {
          expect(() => service.audienceFor(resource)).to.throw(InvalidTargetError)
        }
      })

      it('stamps the audience on the access token and keeps it in the refresh token', async () => {
        sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
        sinon.stub(OAuthRefreshToken, 'create').resolves({} as any)

        const result = await service.generateTokens(
          mockApp, new Types.ObjectId().toString(), new Types.ObjectId().toString(),
          ['kb:read', 'offline_access'], true, undefined, undefined, { audience: mcp },
        )

        expect((jwt.decode(result.accessToken) as any).aud).to.equal(mcp)
        expect((jwt.decode(result.refreshToken!) as any).resource).to.equal(mcp)
      })

      it('issues tokens without an audience when none is asked for, as before', async () => {
        sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
        const result = await service.generateTokens(mockApp, null, new Types.ObjectId().toString(), ['org:read'], false)
        expect(jwt.decode(result.accessToken)).to.not.have.property('aud')
      })

      it('refuses a refresh that swaps the resource, before touching the stored token', async () => {
        const refreshToken = jwt.sign(
          { isRefreshToken: true, userId: 'u1', orgId: 'o1', resource: mcp },
          testSecret,
        )
        const findOne = sinon.stub(OAuthRefreshToken, 'findOne').resolves(null)
        try {
          await service.refreshTokens({ clientId: 'c1', orgId: 'o1' } as any, refreshToken, undefined, 'https://other.example/api')
          expect.fail('Should have thrown')
        } catch (error) {
          expect(error).to.be.instanceOf(InvalidTargetError)
        }
        expect(findOne.called).to.be.false
      })
    })

    it('should generate access token without refresh token', async () => {
      sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)

      const result = await service.generateTokens(
        mockApp,
        null,
        new Types.ObjectId().toString(),
        ['org:read'],
        false,
      )

      expect(result.accessToken).to.be.a('string')
      expect(result.tokenType).to.equal('Bearer')
      expect(result.expiresIn).to.equal(3600)
      expect(result.refreshToken).to.be.undefined
    })

    it('names no creator in the tokens of a client registered once for the instance; an app a person made keeps theirs', async () => {
      sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
      sinon.stub(OAuthRefreshToken, 'create').resolves({} as any)
      const userId = new Types.ObjectId().toString()
      const org = new Types.ObjectId().toString()
      const claims = async (app: any) => {
        const t = await service.generateTokens(app, userId, org, ['org:read', 'offline_access'], true)
        return [jwt.decode(t.accessToken) as any, jwt.decode(t.refreshToken as string) as any]
      }

      // A dynamic client stored before this change still names the person it borrowed.
      for (const app of [
        { ...mockApp, isDynamic: true, createdBy: new Types.ObjectId().toString() },
        { ...mockApp, clientId: FIRST_PARTY_DEVICE_CLIENT_ID, createdBy: NO_APP_CREATOR },
        { ...mockApp, createdBy: NO_APP_CREATOR },
      ]) {
        for (const payload of await claims(app)) {
          expect(payload, app.clientId).to.not.have.property('createdBy')
          expect(payload.userId).to.equal(userId)
        }
      }

      const creator = new Types.ObjectId().toString()
      for (const payload of await claims({ ...mockApp, createdBy: creator })) {
        expect(payload.createdBy).to.equal(creator)
      }
    })

    it('marks only a token that acts as the app\'s service account', async () => {
      sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
      const org = new Types.ObjectId().toString()
      const serviceAccount = new Types.ObjectId()
      const marker = async (app: any, userId: string | null) =>
        (jwt.decode((await service.generateTokens(app, userId, org, ['org:read'], false)).accessToken) as any)
          .actsAsServiceAccount

      expect(await marker({ ...mockApp, tokenIdentityUserId: serviceAccount }, null)).to.equal(true)
      // An app that still acts as its creator speaks as a person.
      expect(await marker(mockApp, null)).to.equal(undefined)
      // A user grant on the same app speaks as the user who granted it.
      expect(await marker({ ...mockApp, tokenIdentityUserId: serviceAccount }, new Types.ObjectId().toString()))
        .to.equal(undefined)
      // An instance app names no identity at all.
      expect(await marker({ ...mockApp, tokenIdentityUserId: serviceAccount, isDynamic: true }, null))
        .to.equal(undefined)
    })

    it('stamps the agent registration on the access token only when asked', async () => {
      sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
      const org = new Types.ObjectId().toString()
      const withReg = await service.generateTokens(
        mockApp, null, org, ['org:read'], false, undefined, undefined,
        { agentRegistrationId: 'reg_' + 'a'.repeat(24) },
      )
      expect((jwt.decode(withReg.accessToken) as any).agent_registration_id).to.equal('reg_' + 'a'.repeat(24))
      const without = await service.generateTokens(mockApp, null, org, ['org:read'], false)
      expect(jwt.decode(without.accessToken)).to.not.have.property('agent_registration_id')
    })

    it('should generate access and refresh tokens when offline_access scope present', async () => {
      sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
      sinon.stub(OAuthRefreshToken, 'create').resolves({} as any)

      const userId = new Types.ObjectId().toString()
      const result = await service.generateTokens(
        mockApp,
        userId,
        new Types.ObjectId().toString(),
        ['org:read', 'offline_access'],
        true,
      )

      expect(result.accessToken).to.be.a('string')
      expect(result.refreshToken).to.be.a('string')
    })

    describe('recheckAppScopes', () => {
      const userId = new Types.ObjectId().toString()
      const orgId = new Types.ObjectId().toString()
      const mint = () =>
        service.generateTokens(
          mockApp, userId, orgId, ['org:read', 'offline_access'], true,
          undefined, undefined, { recheckAppScopes: true },
        )

      beforeEach(() => {
        sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
        sinon.stub(OAuthRefreshToken, 'create').resolves({} as any)
      })

      it('returns the tokens when the app still allows every scope', async () => {
        stubCurrentApp({ allowedScopes: ['org:read', 'offline_access', 'kb:read'] })
        const accessRevoke = sinon.stub(OAuthAccessToken, 'updateOne').resolves({} as any)

        const result = await mint()

        expect(result.accessToken).to.be.a('string')
        expect(accessRevoke.called).to.be.false
      })

      it('revokes the new tokens and fails when the app lost a scope while they were minted', async () => {
        stubCurrentApp({ allowedScopes: ['offline_access'] })
        const accessRevoke = sinon.stub(OAuthAccessToken, 'updateOne').resolves({} as any)
        const refreshRevoke = sinon.stub(OAuthRefreshToken, 'updateOne').resolves({} as any)

        try {
          await mint()
          expect.fail('Should have thrown')
        } catch (error) {
          expect(error).to.be.instanceOf(InvalidGrantError)
        }

        expect(accessRevoke.calledOnce).to.be.true
        expect(accessRevoke.firstCall.args[1]).to.include({ isRevoked: true })
        expect(refreshRevoke.calledOnce).to.be.true
      })

      it('revokes the new tokens when the client secret was rotated while they were minted', async () => {
        stubCurrentApp({ allowedScopes: ['org:read', 'offline_access'], clientSecretEncrypted: 'rotated' })
        const accessRevoke = sinon.stub(OAuthAccessToken, 'updateOne').resolves({} as any)
        sinon.stub(OAuthRefreshToken, 'updateOne').resolves({} as any)

        try {
          await service.generateTokens(
            { ...mockApp, clientSecretEncrypted: 'read-by-the-grant' }, userId, orgId, ['org:read', 'offline_access'],
            true, undefined, undefined, { recheckAppScopes: true },
          )
          expect.fail('Should have thrown')
        } catch (error) {
          expect(error).to.be.instanceOf(InvalidGrantError)
        }
        expect(accessRevoke.calledOnce).to.be.true
      })

      it('revokes the new tokens when the app was deleted while they were minted', async () => {
        stubCurrentApp(null)
        const accessRevoke = sinon.stub(OAuthAccessToken, 'updateOne').resolves({} as any)
        sinon.stub(OAuthRefreshToken, 'updateOne').resolves({} as any)

        try {
          await mint()
          expect.fail('Should have thrown')
        } catch (error) {
          expect(error).to.be.instanceOf(InvalidGrantError)
        }
        expect(accessRevoke.calledOnce).to.be.true
      })

      it("revokes the new tokens when the app's knowledge limit narrowed while they were minted", async () => {
        stubCurrentApp({
          allowedScopes: ['org:read', 'offline_access'],
          knowledgeLimit: { apps: ['app-1'], recordGroups: [], records: [] },
        })
        const accessRevoke = sinon.stub(OAuthAccessToken, 'updateOne').resolves({} as any)
        sinon.stub(OAuthRefreshToken, 'updateOne').resolves({} as any)

        try {
          await mint()
          expect.fail('Should have thrown')
        } catch (error) {
          expect(error).to.be.instanceOf(InvalidGrantError)
        }
        expect(accessRevoke.calledOnce).to.be.true
      })

      it("keeps the new tokens when the app's knowledge limit only widened while they were minted", async () => {
        stubCurrentApp({
          allowedScopes: ['org:read', 'offline_access'],
          knowledgeLimit: { apps: ['app-1', 'app-2'], recordGroups: [], records: [] },
        })
        const accessRevoke = sinon.stub(OAuthAccessToken, 'updateOne').resolves({} as any)

        const result = await service.generateTokens(
          { ...mockApp, knowledgeLimit: { apps: ['app-1'], recordGroups: [], records: [] } },
          userId, orgId, ['org:read', 'offline_access'], true, undefined, undefined,
          { recheckAppScopes: true },
        )

        expect(result.accessToken).to.be.a('string')
        expect(accessRevoke.called).to.be.false
      })

      it("leaves a personal access token's own limit out of the recheck", async () => {
        stubCurrentApp({ allowedScopes: ['org:read'] })
        const accessRevoke = sinon.stub(OAuthAccessToken, 'updateOne').resolves({} as any)

        await service.generateTokens(
          mockApp, userId, orgId, ['org:read'], false, undefined, undefined,
          { recheckAppScopes: true, knowledgeLimit: { apps: ['app-1'], recordGroups: [], records: [] } },
        )

        expect(accessRevoke.called).to.be.false
      })

      it('does not read the app again without the option', async () => {
        const findApp = stubCurrentApp(null)

        await service.generateTokens(mockApp, userId, orgId, ['org:read'], false)

        expect(findApp.called).to.be.false
      })
    })

    it("signs the app's knowledge limit into every token of the app", async () => {
      const create = sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
      const knowledgeLimit = { apps: ['app-1'], recordGroups: [], records: ['folder-1'] }

      const result = await service.generateTokens(
        { ...mockApp, knowledgeLimit }, new Types.ObjectId().toString(), new Types.ObjectId().toString(),
        ['kb:read'], false,
      )

      expect((jwt.decode(result.accessToken) as any).knowledgeLimit).to.deep.equal(knowledgeLimit)
      expect(create.firstCall.args[0]).to.deep.include({ knowledgeLimit })
    })

    it('signs the knowledge limit a personal access token names into the token and stores it on the token row', async () => {
      const create = sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
      const knowledgeLimit = { apps: ['app-1'], recordGroups: ['group-1'], records: [] }

      const result = await service.generateTokens(
        mockApp, new Types.ObjectId().toString(), new Types.ObjectId().toString(),
        ['kb:read'], false, undefined, undefined, { knowledgeLimit },
      )

      expect((jwt.decode(result.accessToken) as any).knowledgeLimit).to.deep.equal(knowledgeLimit)
      expect(create.firstCall.args[0]).to.deep.include({ knowledgeLimit })
    })

    it('signs the limit a user agreed to over the app\'s wider one, and keeps it on the refresh token', async () => {
      const accessCreate = sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
      const refreshCreate = sinon.stub(OAuthRefreshToken, 'create').resolves({} as any)
      const agreed = { apps: ['app-1'], recordGroups: [], records: [] }

      const result = await service.generateTokens(
        { ...mockApp, knowledgeLimit: { apps: ['app-1', 'app-2'], recordGroups: [], records: [] } },
        new Types.ObjectId().toString(), new Types.ObjectId().toString(),
        ['kb:read', 'offline_access'], true, undefined, undefined, { grantedKnowledgeLimit: agreed },
      )

      expect((jwt.decode(result.accessToken) as any).knowledgeLimit).to.deep.equal(agreed)
      expect(accessCreate.firstCall.args[0]).to.deep.include({ knowledgeLimit: agreed })
      expect(refreshCreate.firstCall.args[0]).to.deep.include({ knowledgeLimit: agreed })
    })

    it('signs no limit when the user agreed to none, whatever the app has now', async () => {
      sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
      const refreshCreate = sinon.stub(OAuthRefreshToken, 'create').resolves({} as any)

      const result = await service.generateTokens(
        { ...mockApp, knowledgeLimit: { apps: ['app-1'], recordGroups: [], records: [] } },
        new Types.ObjectId().toString(), new Types.ObjectId().toString(),
        ['kb:read', 'offline_access'], true, undefined, undefined, { grantedKnowledgeLimit: null },
      )

      expect(jwt.decode(result.accessToken) as any).not.to.have.property('knowledgeLimit')
      // null, not absent: absent marks a refresh token stored before limits were kept.
      expect(refreshCreate.firstCall.args[0]).to.have.property('knowledgeLimit', null)
    })

    it('leaves the knowledge limit out of a token that may see everything', async () => {
      sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)

      const result = await service.generateTokens(
        mockApp, null, new Types.ObjectId().toString(), ['kb:read'], false,
      )

      expect(jwt.decode(result.accessToken) as any).not.to.have.property('knowledgeLimit')
    })

    it('should not generate refresh token without offline_access scope', async () => {
      sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)

      const userId = new Types.ObjectId().toString()
      const result = await service.generateTokens(
        mockApp,
        userId,
        new Types.ObjectId().toString(),
        ['org:read'],
        true,
      )

      expect(result.refreshToken).to.be.undefined
    })

    it('should not generate refresh token without userId', async () => {
      sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)

      const result = await service.generateTokens(
        mockApp,
        null,
        new Types.ObjectId().toString(),
        ['org:read', 'offline_access'],
        true,
      )

      expect(result.refreshToken).to.be.undefined
    })

    it('refuses to store a token when the grant has no scopes', async () => {
      const create = sinon.stub(OAuthAccessToken, 'create')

      try {
        await service.generateTokens(
          mockApp,
          null,
          new Types.ObjectId().toString(),
          [],
          false,
        )
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidScopeError)
      }

      expect(create.called).to.be.false
    })
  })

  describe('verifyAccessToken', () => {
    it('should verify a valid access token', async () => {
      const payload = {
        userId: 'user-1',
        orgId: 'org-1',
        iss: testIssuer,
        scope: 'org:read',
        client_id: 'client-1',
        tokenType: 'oauth',
        jti: 'jti-1',
      }
      const token = jwt.sign(payload, testSecret, { algorithm: 'HS256' })

      sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult({ _id: 'row-1', isRevoked: false } as any))

      const result = await service.verifyAccessToken(token)
      expect(result.userId).to.equal('user-1')
      expect(result.client_id).to.equal('client-1')
      // The stored row's id, which token lists and revocation use, not the jti claim.
      expect(result.tokenRowId).to.equal('row-1')
    })

    it('rejects a signed token whose scope claim is empty or missing', async () => {
      const base = {
        userId: 'user-1',
        orgId: 'org-1',
        iss: testIssuer,
        client_id: 'client-1',
        tokenType: 'oauth',
        jti: 'jti-1',
      }
      sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult({ isRevoked: false } as any))

      for (const claims of [{ ...base, scope: '' }, base]) {
        const token = jwt.sign(claims, testSecret, { algorithm: 'HS256' })
        try {
          await service.verifyAccessToken(token)
          expect.fail('Should have thrown')
        } catch (error) {
          expect(error).to.be.instanceOf(InvalidTokenError)
          expect((error as Error).message).to.equal('Token carries no scopes')
        }
      }
    })

    it('refuses a token whose payload is not JSON as invalid, not as our failure', async () => {
      const [header, , signature] = jwt.sign({ userId: 'user-1' }, testSecret).split('.')
      const damaged = `${header}.${Buffer.from('{"userId":"us\u0001').toString('base64url')}.${signature}`
      for (const read of [() => service.verifyAccessToken(damaged), () => service.verifyRefreshToken(damaged)]) {
        const error = await read().then(() => null, (e: unknown) => e)
        expect(error).to.be.instanceOf(InvalidTokenError)
      }
    })

    it('should verify a personal access token carrying the phpat_ prefix', async () => {
      const payload = {
        userId: 'user-1',
        orgId: 'org-1',
        iss: testIssuer,
        scope: 'org:read',
        client_id: 'client-1',
        tokenType: 'oauth',
        jti: 'jti-1',
      }
      const token = jwt.sign(payload, testSecret, { algorithm: 'HS256' })

      const findOneStub = sinon
        .stub(OAuthAccessToken, 'findOne')
        .returns(leanResult({ isRevoked: false } as any))

      const result = await service.verifyAccessToken(`phpat_${token}`)
      expect(result.userId).to.equal('user-1')

      // The prefix must never leak into the hash lookup — a phpat_-prefixed
      // token has to resolve to the same stored hash as its bare JWT.
      const bareResult = await service.verifyAccessToken(token)
      expect(findOneStub.firstCall.args[0]!.tokenHash).to.deep.equal(
        findOneStub.secondCall.args[0]!.tokenHash,
      )
      expect(bareResult.userId).to.equal('user-1')
    })

    describe('knowledge limit', () => {
      const signedLimit = { apps: ['signed-app'], recordGroups: [], records: [] }
      const storedLimit = { apps: [], recordGroups: ['stored-rg'], records: [] }
      const signed = (clientId: string) =>
        jwt.sign(
          {
            userId: 'user-1', orgId: 'org-1', iss: testIssuer, scope: 'org:read',
            client_id: clientId, tokenType: 'oauth', jti: 'jti-kl', knowledgeLimit: signedLimit,
          },
          testSecret,
          { algorithm: 'HS256' },
        )

      it("answers with a personal access token's stored limit, which its owner may have changed", async () => {
        sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult({ isRevoked: false, knowledgeLimit: storedLimit } as any))

        const result = await service.verifyAccessToken(`phpat_${signed('pat-system:org-1')}`)

        expect(result.knowledgeLimit).to.deep.equal(storedLimit)
      })

      it('drops the signed limit of a personal access token whose owner removed it', async () => {
        sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult({ isRevoked: false } as any))

        const result = await service.verifyAccessToken(signed('pat-system:org-1'))

        expect(result.knowledgeLimit).to.equal(undefined)
      })

      // A stored value that is neither absent nor a readable limit must not
      // be read as "everything": the token is refused until its owner saves it again.
      const unreadable: Array<[string, unknown]> = [
        ['false', false],
        ['a string', 'app-1'],
        ['a list that is not an array', { apps: 'app-1', recordGroups: [], records: [] }],
        ['ids that are not strings', { apps: [1], recordGroups: [], records: [] }],
        ['three empty lists', { apps: [], recordGroups: [], records: [] }],
      ]
      for (const [what, stored] of unreadable) {
        it(`refuses a personal access token whose stored limit is ${what}`, async () => {
          sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult({ isRevoked: false, knowledgeLimit: stored } as any))

          try {
            await service.verifyAccessToken(signed('pat-system:org-1'))
            expect.fail('Should have thrown')
          } catch (error) {
            expect(error).to.be.instanceOf(InvalidTokenError)
          }
        })
      }

      it('reads a stored limit that leaves out an empty list', async () => {
        sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult({ isRevoked: false, knowledgeLimit: { apps: ['app-1'] } } as any))

        const result = await service.verifyAccessToken(signed('pat-system:org-1'))

        expect(result.knowledgeLimit).to.deep.equal({ apps: ['app-1'], recordGroups: [], records: [] })
      })

      it('treats a stored null as everything', async () => {
        sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult({ isRevoked: false, knowledgeLimit: null } as any))

        const result = await service.verifyAccessToken(signed('pat-system:org-1'))

        expect(result.knowledgeLimit).to.equal(undefined)
      })

      it('verifies a token signed without a client id, leaving its claims alone', async () => {
        sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult({ isRevoked: false, knowledgeLimit: storedLimit } as any))
        const token = jwt.sign(
          { userId: 'user-1', orgId: 'org-1', iss: testIssuer, scope: 'org:read', tokenType: 'oauth', jti: 'jti-nc' },
          testSecret,
          { algorithm: 'HS256' },
        )

        const result = await service.verifyAccessToken(token)

        expect(result.userId).to.equal('user-1')
        expect(result.knowledgeLimit).to.equal(undefined)
      })

      it("keeps an OAuth app token's signed limit, the one its user agreed to", async () => {
        sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult({ isRevoked: false, knowledgeLimit: storedLimit } as any))

        const result = await service.verifyAccessToken(signed('client-1'))

        expect(result.knowledgeLimit).to.deep.equal(signedLimit)
      })
    })

    it('should throw InvalidTokenError for refresh token used as access token', async () => {
      const payload = {
        userId: 'user-1',
        orgId: 'org-1',
        iss: testIssuer,
        scope: 'org:read',
        client_id: 'client-1',
        tokenType: 'oauth',
        isRefreshToken: true,
        jti: 'jti-1',
      }
      const token = jwt.sign(payload, testSecret, { algorithm: 'HS256' })

      try {
        await service.verifyAccessToken(token)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidTokenError)
      }
    })

    it('should throw InvalidTokenError for revoked token', async () => {
      const payload = {
        userId: 'user-1',
        orgId: 'org-1',
        iss: testIssuer,
        scope: 'org:read',
        client_id: 'client-1',
        tokenType: 'oauth',
        jti: 'jti-1',
      }
      const token = jwt.sign(payload, testSecret, { algorithm: 'HS256' })

      sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult(null))

      try {
        await service.verifyAccessToken(token)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidTokenError)
      }
    })

    it('stops a token minted with a lifetime override when that lifetime runs out, even if its row is still there', async () => {
      // Service tokens are minted this way with the admin's chosen number of
      // days. The signed expiry ends the token on its own: the row is still
      // found here, as it would be before MongoDB's TTL sweep removes it.
      const clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date'] })
      try {
        sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
        sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult({ isRevoked: false } as any))
        const sevenDays = 7 * 24 * 60 * 60
        const { accessToken } = await service.generateTokens(
          { clientId: 'svc-system:org-1', allowedScopes: ['kb:read'], accessTokenLifetime: 3600 } as any,
          new Types.ObjectId().toString(), new Types.ObjectId().toString(),
          ['kb:read'], false, 'Nightly sync', undefined,
          { accessTokenLifetimeOverrideSeconds: sevenDays, name: 'nightly' },
        )

        clock.tick((sevenDays - 60) * 1000)
        expect((await service.verifyAccessToken(accessToken)).scope).to.equal('kb:read')

        clock.tick(61 * 1000)
        try {
          await service.verifyAccessToken(accessToken)
          expect.fail('a token past its lifetime must be refused')
        } catch (error) {
          expect(error).to.be.instanceOf(ExpiredTokenError)
        }
      } finally {
        clock.restore()
      }
    })

    it('should throw ExpiredTokenError for expired token', async () => {
      const payload = {
        userId: 'user-1',
        orgId: 'org-1',
        iss: testIssuer,
        exp: Math.floor(Date.now() / 1000) - 100,
        scope: 'org:read',
        client_id: 'client-1',
        tokenType: 'oauth',
        jti: 'jti-1',
      }
      // Sign with noTimestamp to allow custom exp
      const token = jwt.sign(payload, testSecret, { algorithm: 'HS256', noTimestamp: true })

      try {
        await service.verifyAccessToken(token)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(ExpiredTokenError)
      }
    })

    it('should throw InvalidTokenError for invalid token', async () => {
      try {
        await service.verifyAccessToken('invalid-token')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidTokenError)
      }
    })
  })

  describe('verifyRefreshToken', () => {
    it('should verify a valid refresh token', async () => {
      const payload = {
        userId: 'user-1',
        orgId: 'org-1',
        iss: testIssuer,
        scope: 'org:read offline_access',
        client_id: 'client-1',
        tokenType: 'oauth',
        isRefreshToken: true,
        jti: 'jti-1',
      }
      const token = jwt.sign(payload, testSecret, { algorithm: 'HS256' })

      sinon.stub(OAuthRefreshToken, 'findOne').resolves({ isRevoked: false } as any)

      const result = await service.verifyRefreshToken(token)
      expect(result.isRefreshToken).to.be.true
    })

    it('should throw InvalidTokenError for access token used as refresh', async () => {
      const payload = {
        userId: 'user-1',
        orgId: 'org-1',
        iss: testIssuer,
        scope: 'org:read',
        client_id: 'client-1',
        tokenType: 'oauth',
        jti: 'jti-1',
      }
      const token = jwt.sign(payload, testSecret, { algorithm: 'HS256' })

      try {
        await service.verifyRefreshToken(token)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidTokenError)
      }
    })
  })

  describe('revokeToken', () => {
    it('should revoke an access token', async () => {
      sinon.stub(OAuthAccessToken, 'updateOne').resolves({ modifiedCount: 1 } as any)

      const result = await service.revokeToken('token', 'client-1', 'access_token')
      expect(result).to.be.true
    })

    it('should revoke a refresh token', async () => {
      sinon.stub(OAuthAccessToken, 'updateOne').resolves({ modifiedCount: 0 } as any)
      sinon.stub(OAuthRefreshToken, 'updateOne').resolves({ modifiedCount: 1 } as any)

      const result = await service.revokeToken('token', 'client-1')
      expect(result).to.be.true
    })

    it('should return false when token not found', async () => {
      sinon.stub(OAuthAccessToken, 'updateOne').resolves({ modifiedCount: 0 } as any)
      sinon.stub(OAuthRefreshToken, 'updateOne').resolves({ modifiedCount: 0 } as any)

      const result = await service.revokeToken('token', 'client-1')
      expect(result).to.be.false
    })

    it('should only check refresh token when hint is refresh_token', async () => {
      const refreshStub = sinon.stub(OAuthRefreshToken, 'updateOne').resolves({ modifiedCount: 1 } as any)

      const result = await service.revokeToken('token', 'client-1', 'refresh_token')
      expect(result).to.be.true
      expect(refreshStub.calledOnce).to.be.true
    })

    describe('on PostgreSQL, with no session', () => {
      const bound: Array<[string, string | undefined]> = []
      beforeEach(() => {
        bound.length = 0
        process.env.DOC_STORE = 'postgres'
        setOAuthTokenRepository({
          revokeAccessByHash: async () => {
            bound.push(['access', getCurrentOrgId()])
            return false
          },
          revokeRefreshByHash: async () => {
            bound.push(['refresh', getCurrentOrgId()])
            return true
          },
        } as unknown as OAuthTokenRepository)
      })
      afterEach(() => {
        delete process.env.DOC_STORE
        setOAuthTokenRepository()
        setIdentityLookup()
      })

      it('revokes as the org that holds both tokens', async () => {
        setIdentityLookup({
          resolveToken: async () => ({ orgId: 'org-a' }),
          resolveRefresh: async () => ({ orgId: 'org-a' }),
        } as unknown as IdentityLookup)

        expect(await service.revokeToken('token', 'client-1')).to.be.true
        expect(bound).to.deep.equal([['access', 'org-a'], ['refresh', 'org-a']])
      })

      it("refuses another org's token: the revoke runs as the bound org and finds no row", async () => {
        // The store matches a row only in its holder's org (org_id = the bound org), as the PostgreSQL repository does.
        const holder = 'org-other'
        setOAuthTokenRepository({
          revokeAccessByHash: async () => {
            bound.push(['access', getCurrentOrgId()])
            return getCurrentOrgId() === holder
          },
          revokeRefreshByHash: async () => {
            bound.push(['refresh', getCurrentOrgId()])
            return getCurrentOrgId() === holder
          },
        } as unknown as OAuthTokenRepository)
        setIdentityLookup({
          resolveToken: async () => ({ orgId: holder }),
          resolveRefresh: async () => ({ orgId: holder }),
        } as unknown as IdentityLookup)

        expect(await forOrg('org-a', 'test', () => service.revokeToken('token', 'client-1'))).to.be.false
        expect(bound).to.deep.equal([['access', 'org-a'], ['refresh', 'org-a']])
      })

      it('runs as before for a token no org holds', async () => {
        setIdentityLookup({ resolveToken: async () => null, resolveRefresh: async () => null } as unknown as IdentityLookup)

        expect(await service.revokeToken('token', 'client-1')).to.be.true
        expect(bound).to.deep.equal([['access', undefined], ['refresh', undefined]])
      })

      it('keeps an org already bound and asks no lookup', async () => {
        const refuse = async () => {
          throw new Error('no lookup with an org bound')
        }
        setIdentityLookup({ resolveToken: refuse, resolveRefresh: refuse } as unknown as IdentityLookup)

        expect(await forOrg('org-a', 'test', () => service.revokeToken('token', 'client-1'))).to.be.true
        expect(bound).to.deep.equal([['access', 'org-a'], ['refresh', 'org-a']])
      })
    })
  })

  describe('revokeAllTokensForApp', () => {
    it('should revoke all access and refresh tokens for an app', async () => {
      sinon.stub(OAuthAccessToken, 'updateMany').resolves({} as any)
      sinon.stub(OAuthRefreshToken, 'updateMany').resolves({} as any)

      await service.revokeAllTokensForApp('client-1')
      expect(mockLogger.info.args).to.deep.equal([['All tokens revoked for app', { client_id: 'client-1' }]])
    })
  })

  describe('revokeRefreshTokensWithoutKnowledgeLimit', () => {
    it("revokes only the app's live refresh tokens that have no stored limit", async () => {
      const refreshRevoke = sinon.stub(OAuthRefreshToken, 'updateMany').resolves({} as any)
      const accessRevoke = sinon.stub(OAuthAccessToken, 'updateMany').resolves({} as any)

      await service.revokeRefreshTokensWithoutKnowledgeLimit('client-1')

      expect(refreshRevoke.calledOnce).to.be.true
      expect(refreshRevoke.firstCall.args[0]).to.deep.equal({
        clientId: { $eq: 'client-1' },
        isRevoked: { $eq: false },
        knowledgeLimit: { $exists: false },
      })
      expect(refreshRevoke.firstCall.args[1]).to.include({ isRevoked: true })
      expect(accessRevoke.called).to.be.false
    })
  })

  describe('revokeAllTokensForUser', () => {
    it('should revoke all tokens for a user in an app', async () => {
      sinon.stub(OAuthAccessToken, 'updateMany').resolves({} as any)
      sinon.stub(OAuthRefreshToken, 'updateMany').resolves({} as any)

      const userId = new Types.ObjectId().toString()
      await service.revokeAllTokensForUser('client-1', userId)
      expect(mockLogger.info.args).to.deep.equal([
        ['All tokens revoked for user in app', { client_id: 'client-1', target_user_id: userId }],
      ])
    })
  })

  describe('introspectToken', () => {
    it('should return active for valid token owned by client', async () => {
      const payload = {
        userId: 'user-1',
        orgId: 'org-1',
        iss: testIssuer,
        scope: 'org:read',
        client_id: 'client-1',
        tokenType: 'oauth',
        jti: 'jti-1',
      }
      const token = jwt.sign(payload, testSecret, { algorithm: 'HS256' })

      sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult({
        isRevoked: false,
        userId: new Types.ObjectId(),
      } as any))

      const result = await service.introspectToken(token, 'client-1')
      expect(result.active).to.be.true
      expect(result.client_id).to.equal('client-1')
    })

    it('should return inactive for different client', async () => {
      const payload = {
        userId: 'user-1',
        orgId: 'org-1',
        iss: testIssuer,
        scope: 'org:read',
        client_id: 'client-1',
        tokenType: 'oauth',
        jti: 'jti-1',
      }
      const token = jwt.sign(payload, testSecret, { algorithm: 'HS256' })

      const result = await service.introspectToken(token, 'different-client')
      expect(result.active).to.be.false
    })

    it('returns inactive when the token carries no scopes', async () => {
      const token = jwt.sign(
        {
          userId: 'user-1',
          orgId: 'org-1',
          iss: testIssuer,
          scope: '',
          client_id: 'client-1',
          tokenType: 'oauth',
        },
        testSecret,
        { algorithm: 'HS256' },
      )

      const result = await service.introspectToken(token, 'client-1')
      expect(result).to.deep.equal({ active: false })
    })

    it('should return inactive for revoked token', async () => {
      const payload = {
        userId: 'user-1',
        orgId: 'org-1',
        iss: testIssuer,
        scope: 'org:read',
        client_id: 'client-1',
        tokenType: 'oauth',
        jti: 'jti-1',
      }
      const token = jwt.sign(payload, testSecret, { algorithm: 'HS256' })

      sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult(null))

      const result = await service.introspectToken(token, 'client-1')
      expect(result.active).to.be.false
    })

    it('should return inactive for invalid token', async () => {
      const result = await service.introspectToken('invalid-token', 'client-1')
      expect(result.active).to.be.false
    })

    it('returns inactive for an expired token', async () => {
      const token = jwt.sign(
        { userId: 'user-1', orgId: 'org-1', iss: testIssuer, scope: 'org:read', client_id: 'client-1', tokenType: 'oauth' },
        testSecret,
        { algorithm: 'HS256', expiresIn: -10 },
      )
      expect(await service.introspectToken(token, 'client-1')).to.deep.equal({ active: false })
    })

    // RFC 7662 2.3: a token we could not look up is not an inactive one; the controller answers 503.
    it('rejects when the store cannot be read, instead of calling the token inactive', async () => {
      const token = jwt.sign(
        { userId: 'user-1', orgId: 'org-1', iss: testIssuer, scope: 'org:read', client_id: 'client-1', tokenType: 'oauth', jti: 'jti-1' },
        testSecret,
        { algorithm: 'HS256' },
      )
      sinon.stub(OAuthAccessToken, 'findOne').throws(new Error('connection closed'))

      const error = await service.introspectToken(token, 'client-1').then(() => null, (e: unknown) => e)
      expect(error).to.be.instanceOf(Error)
      expect((error as Error).message).to.equal('connection closed')
    })

    it('rejects when the agent registration cannot be read, instead of calling the token inactive', async () => {
      const token = jwt.sign(
        { userId: 'user-1', orgId: 'org-1', iss: testIssuer, scope: 'org:read', client_id: 'client-1', tokenType: 'oauth', jti: 'jti-1', agent_registration_id: 'reg_r1' },
        testSecret,
        { algorithm: 'HS256' },
      )
      setIdentityLookup({ resolveToken: async () => ({ orgId: 'org-1', userId: 'user-1' }) } as unknown as IdentityLookup)
      setOAuthTokenRepository({
        findAgentRegistrationById: async () => { throw new Error('registration store down') },
      } as unknown as OAuthTokenRepository)
      try {
        const error = await service.introspectToken(token, 'client-1').then(() => null, (e: unknown) => e)
        expect((error as Error).message).to.equal('registration store down')
      } finally {
        setOAuthTokenRepository()
        setIdentityLookup()
      }
    })
  })

  describe('listTokensForApp', () => {
    it('should return combined access and refresh tokens sorted by date', async () => {
      const now = new Date()
      const accessChainable = {
        sort: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        exec: sinon.stub().resolves([{
          _id: new Types.ObjectId(),
          userId: new Types.ObjectId(),
          scopes: ['org:read'],
          createdAt: now,
          expiresAt: new Date(now.getTime() + 3600000),
          isRevoked: false,
        }]),
      }
      const refreshChainable = {
        sort: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        exec: sinon.stub().resolves([{
          _id: new Types.ObjectId(),
          userId: new Types.ObjectId(),
          scopes: ['org:read', 'offline_access'],
          createdAt: new Date(now.getTime() + 1000),
          expiresAt: new Date(now.getTime() + 2592000000),
          isRevoked: false,
        }]),
      }
      sinon.stub(OAuthAccessToken, 'find').returns(accessChainable as any)
      sinon.stub(OAuthRefreshToken, 'find').returns(refreshChainable as any)

      const tokens = await service.listTokensForApp('client-1')
      expect(tokens).to.have.lengthOf(2)
      // Should be sorted by createdAt desc
      expect(tokens[0]!.tokenType).to.equal('refresh')
    })
  })

  describe('generateTokens with opts', () => {
    const mockApp = {
      clientId: 'client-pat',
      accessTokenLifetime: 3600,
      refreshTokenLifetime: 2592000,
      createdBy: new Types.ObjectId(),
    } as any

    it('overrides the app accessTokenLifetime when accessTokenLifetimeOverrideSeconds is set', async () => {
      const createStub = sinon
        .stub(OAuthAccessToken, 'create')
        .resolves({ _id: new Types.ObjectId() } as any)

      const oneYearSeconds = 365 * 86400
      const result = await service.generateTokens(
        mockApp,
        new Types.ObjectId().toString(),
        new Types.ObjectId().toString(),
        ['org:read'],
        false,
        undefined,
        undefined,
        { accessTokenLifetimeOverrideSeconds: oneYearSeconds },
      )

      expect(result.expiresIn).to.equal(oneYearSeconds)
      const decoded = jwt.decode(result.accessToken) as { exp: number; iat: number }
      expect(decoded.exp - decoded.iat).to.equal(oneYearSeconds)
      // App's own accessTokenLifetime (3600) must not leak in when overridden.
      expect(result.expiresIn).to.not.equal(mockApp.accessTokenLifetime)
      createStub
    })

    it('passes opts.name through to the stored OAuthAccessToken document', async () => {
      const createStub = sinon
        .stub(OAuthAccessToken, 'create')
        .resolves({ _id: new Types.ObjectId() } as any)

      await service.generateTokens(
        mockApp,
        new Types.ObjectId().toString(),
        new Types.ObjectId().toString(),
        ['org:read'],
        false,
        undefined,
        undefined,
        { name: 'my laptop' },
      )

      expect(createStub.firstCall.args[0]).to.include({ name: 'my laptop' })
    })

    it('returns accessTokenId matching the created document id', async () => {
      const fakeId = new Types.ObjectId()
      sinon.stub(OAuthAccessToken, 'create').resolves({ _id: fakeId } as any)

      const result = await service.generateTokens(
        mockApp,
        new Types.ObjectId().toString(),
        new Types.ObjectId().toString(),
        ['org:read'],
        false,
      )

      expect(result.accessTokenId).to.equal(fakeId.toString())
    })
  })

  describe('listAccessTokensForUser', () => {
    it('scopes the query by both clientId and userId, and maps name/lastUsedAt', async () => {
      const userId = new Types.ObjectId()
      const now = new Date()
      const chainable = {
        sort: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        exec: sinon.stub().resolves([
          {
            _id: new Types.ObjectId(),
            userId,
            scopes: ['kb:read'],
            createdAt: now,
            expiresAt: new Date(now.getTime() + 3600000),
            isRevoked: false,
            name: 'ci token',
            lastUsedAt: now,
          },
        ]),
      }
      const findStub = sinon.stub(OAuthAccessToken, 'find').returns(chainable as any)

      const tokens = await service.listAccessTokensForUser('client-1', userId.toString())

      expect(findStub.firstCall.args[0]).to.deep.include({
        clientId: { $eq: 'client-1' },
      })
      expect(tokens).to.have.lengthOf(1)
      expect(tokens[0]!.name).to.equal('ci token')
      expect(tokens[0]!.lastUsedAt).to.equal(now)
      expect(mockLogger.warn.called).to.be.false
    })

    it('warns, naming whose list, when the list reaches its limit', async () => {
      const userId = new Types.ObjectId().toString()
      const row = { _id: new Types.ObjectId(), userId, scopes: [], createdAt: new Date(), expiresAt: new Date(), isRevoked: false }
      const chainable = { sort: sinon.stub().returnsThis(), limit: sinon.stub().returnsThis(), exec: sinon.stub().resolves([row]) }
      sinon.stub(OAuthAccessToken, 'find').returns(chainable as any)

      await service.listAccessTokensForUser('client-1', userId, 1)

      expect(mockLogger.warn.args).to.deep.equal([
        ['Token list reached its limit; older tokens are not shown', { client_id: 'client-1', target_user_id: userId, limit: 1 }],
      ])
    })
  })

  describe('listAccessTokensForClientPaginated', () => {
    it('applies skip/limit from page/limit and returns the total count', async () => {
      const now = new Date()
      const chainable = {
        sort: sinon.stub().returnsThis(),
        skip: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        exec: sinon.stub().resolves([
          {
            _id: new Types.ObjectId(),
            userId: new Types.ObjectId(),
            scopes: ['kb:read'],
            createdAt: now,
            expiresAt: new Date(now.getTime() + 3600000),
            isRevoked: false,
            name: 'tok',
          },
        ]),
      }
      const findStub = sinon.stub(OAuthAccessToken, 'find').returns(chainable as any)
      sinon.stub(OAuthAccessToken, 'countDocuments').resolves(150)

      const result = await service.listAccessTokensForClientPaginated('client-1', 2, 50)

      expect(findStub.firstCall.args[0]).to.deep.include({ clientId: { $eq: 'client-1' } })
      expect(chainable.skip.calledWith(50)).to.be.true
      expect(chainable.limit.calledWith(50)).to.be.true
      expect(result.total).to.equal(150)
      expect(result.tokens).to.have.lengthOf(1)
    })

    it('does not cap at a fixed 100 rows the way listTokensForApp does — total reflects the full count', async () => {
      const chainable = {
        sort: sinon.stub().returnsThis(),
        skip: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        exec: sinon.stub().resolves([]),
      }
      sinon.stub(OAuthAccessToken, 'find').returns(chainable as any)
      sinon.stub(OAuthAccessToken, 'countDocuments').resolves(342)

      const result = await service.listAccessTokensForClientPaginated('client-1', 1, 100)

      expect(result.total).to.equal(342)
    })

    it('lists the knowledge limit of each token, and none for an unlimited one', async () => {
      const knowledgeLimit = { apps: ['app-1'], recordGroups: [], records: ['folder-1'] }
      const chainable = {
        sort: sinon.stub().returnsThis(),
        skip: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        exec: sinon.stub().resolves([
          { _id: new Types.ObjectId(), scopes: [], knowledgeLimit },
          { _id: new Types.ObjectId(), scopes: [] },
        ]),
      }
      sinon.stub(OAuthAccessToken, 'find').returns(chainable as any)
      sinon.stub(OAuthAccessToken, 'countDocuments').resolves(2)

      const result = await service.listAccessTokensForClientPaginated('client-1', 1, 50)

      expect(result.tokens[0]!.knowledgeLimit).to.deep.equal(knowledgeLimit)
      expect(result.tokens[1]!.knowledgeLimit).to.be.undefined
    })
  })

  describe('revokeAccessTokenById', () => {
    it('returns true and scopes the filter by id/clientId/userId when a token is revoked', async () => {
      const updateStub = sinon
        .stub(OAuthAccessToken, 'updateOne')
        .resolves({ modifiedCount: 1 } as any)

      const id = new Types.ObjectId().toString()
      const userId = new Types.ObjectId().toString()
      const result = await service.revokeAccessTokenById(id, 'client-1', userId, userId, 'no longer needed')

      expect(result).to.be.true
      // The token's owner: a service account's, when an admin revokes its key.
      expect(mockLogger.info.args).to.deep.equal([
        ['Access token revoked by id', { id, client_id: 'client-1', target_user_id: userId }],
      ])
      const filter = updateStub.firstCall.args[0] as Record<string, unknown>
      expect(filter).to.have.property('clientId')
      expect(filter).to.have.property('userId')
      expect(filter).to.have.property('isRevoked')
    })

    it('returns false when no document matched (not found, not owned, or already revoked)', async () => {
      sinon.stub(OAuthAccessToken, 'updateOne').resolves({ modifiedCount: 0 } as any)

      const result = await service.revokeAccessTokenById(
        new Types.ObjectId().toString(),
        'client-1',
        new Types.ObjectId().toString(),
        new Types.ObjectId().toString(),
      )

      expect(result).to.be.false
    })

    it('returns false for a malformed id without touching the database', async () => {
      const updateStub = sinon.stub(OAuthAccessToken, 'updateOne')

      const result = await service.revokeAccessTokenById(
        'not-a-valid-object-id',
        'client-1',
        new Types.ObjectId().toString(),
        new Types.ObjectId().toString(),
      )

      expect(result).to.be.false
      expect(updateStub.called).to.be.false
    })
  })

  describe('revokeAccessTokenByIdForClient', () => {
    it('returns true and scopes the filter by id/clientId only, not userId', async () => {
      const updateStub = sinon
        .stub(OAuthAccessToken, 'updateOne')
        .resolves({ modifiedCount: 1 } as any)

      const id = new Types.ObjectId().toString()
      const adminId = new Types.ObjectId().toString()
      const result = await service.revokeAccessTokenByIdForClient(
        id,
        'client-1',
        adminId,
        'departed employee',
      )

      expect(result).to.be.true
      const filter = updateStub.firstCall.args[0] as Record<string, unknown>
      expect(filter).to.have.property('clientId')
      expect(filter).to.have.property('isRevoked')
      // Deliberately not scoped by userId — an admin revoking must be able
      // to target a token owned by someone else.
      expect(filter).to.not.have.property('userId')
      const update = updateStub.firstCall.args[1] as Record<string, unknown>
      expect(update.revokedBy).to.deep.equal(new Types.ObjectId(adminId))
      expect(mockLogger.info.args).to.deep.equal([
        ['Access token revoked by id (admin)', { id, client_id: 'client-1', user_id: adminId }],
      ])
    })

    it('returns false when no document matched', async () => {
      sinon.stub(OAuthAccessToken, 'updateOne').resolves({ modifiedCount: 0 } as any)

      const result = await service.revokeAccessTokenByIdForClient(
        new Types.ObjectId().toString(),
        'client-1',
        new Types.ObjectId().toString(),
      )

      expect(result).to.be.false
    })

    it('returns false for a malformed id without touching the database', async () => {
      const updateStub = sinon.stub(OAuthAccessToken, 'updateOne')

      const result = await service.revokeAccessTokenByIdForClient(
        'not-a-valid-object-id',
        'client-1',
        new Types.ObjectId().toString(),
      )

      expect(result).to.be.false
      expect(updateStub.called).to.be.false
    })
  })

  describe('touchLastUsed via verifyAccessToken', () => {
    const flushMicrotasks = () => new Promise((resolve) => setImmediate(resolve))

    const signValidToken = () =>
      jwt.sign(
        {
          userId: 'user-1',
          orgId: 'org-1',
          iss: testIssuer,
          scope: 'org:read',
          client_id: 'client-1',
          tokenType: 'oauth',
          jti: 'jti-1',
        },
        testSecret,
        { algorithm: 'HS256' },
      )

    it('updates lastUsedAt, as the token org, when the stored token has never been touched', async () => {
      const orgId = new Types.ObjectId()
      const tokenDoc = { _id: new Types.ObjectId(), orgId, isRevoked: false, lastUsedAt: undefined }
      sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult(tokenDoc as any))
      const stampedAs: Array<string | undefined> = []
      const updateStub = sinon.stub(OAuthAccessToken, 'updateOne').callsFake((() => {
        stampedAs.push(getCurrentOrgId())
        return Promise.resolve({})
      }) as any)

      await service.verifyAccessToken(signValidToken())
      await flushMicrotasks()

      expect(updateStub.calledOnce).to.be.true
      expect(updateStub.firstCall.args[0]).to.deep.equal({ _id: tokenDoc._id })
      expect(stampedAs).to.deep.equal([String(orgId)])
    })

    it('does not stamp a stored token that names no org', async () => {
      const tokenDoc = { _id: new Types.ObjectId(), isRevoked: false, lastUsedAt: undefined }
      sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult(tokenDoc as any))
      const updateStub = sinon.stub(OAuthAccessToken, 'updateOne').resolves({} as any)

      await service.verifyAccessToken(signValidToken()).catch(() => undefined)
      await flushMicrotasks()

      expect(updateStub.called).to.be.false
    })

    it('skips the update when lastUsedAt is within the throttle window', async () => {
      const tokenDoc = {
        _id: new Types.ObjectId(),
        orgId: new Types.ObjectId(),
        isRevoked: false,
        lastUsedAt: new Date(Date.now() - 60 * 1000), // 1 minute ago
      }
      sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult(tokenDoc as any))
      const updateStub = sinon.stub(OAuthAccessToken, 'updateOne').resolves({} as any)

      await service.verifyAccessToken(signValidToken())
      await flushMicrotasks()

      expect(updateStub.called).to.be.false
    })

    it('updates lastUsedAt again once the throttle window has passed', async () => {
      const tokenDoc = {
        _id: new Types.ObjectId(),
        orgId: new Types.ObjectId(),
        isRevoked: false,
        lastUsedAt: new Date(Date.now() - 6 * 60 * 1000), // 6 minutes ago
      }
      sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult(tokenDoc as any))
      const updateStub = sinon.stub(OAuthAccessToken, 'updateOne').resolves({} as any)

      await service.verifyAccessToken(signValidToken())
      await flushMicrotasks()

      expect(updateStub.calledOnce).to.be.true
    })
  })

  describe('decodeToken', () => {
    it('should decode a valid token without verification', () => {
      const token = jwt.sign({ userId: 'user-1' }, 'some-secret')
      const result = service.decodeToken(token)
      expect(result).to.have.property('userId', 'user-1')
    })

    it('should return null for invalid token', () => {
      const result = service.decodeToken('not-a-token')
      expect(result).to.be.null
    })
  })
})

{
const VALID_USER_ID = new Types.ObjectId().toString()
const VALID_ORG_ID = new Types.ObjectId().toString()

describe('OAuthTokenService - branch coverage', () => {
  let service: OAuthTokenService
  let mockLogger: any

  beforeEach(() => {
    mockLogger = createMockLogger()
    // Create with HMAC key config
    service = new OAuthTokenService(
      mockLogger as any,
      { algorithm: 'HS256', secret: 'test-secret-key-for-signing-tokens-at-least-32-bytes' } as any,
      'https://test-issuer.com',
    )
  })

  const snakeCaseKeys = createSnakeCaseLogKeyGuard()
  after(() => snakeCaseKeys.report())

  afterEach(function () {
    snakeCaseKeys.check(this, mockLogger)
    sinon.restore()
  })

  // =========================================================================
  // getAlgorithm, getKeyId, getPublicKey
  // =========================================================================
  describe('getters', () => {
    it('should return algorithm', () => {
      const alg = service.getAlgorithm()
      expect(alg).to.be.a('string')
    })

    it('should return keyId (may be undefined for HMAC)', () => {
      const keyId = service.getKeyId()
      // For HMAC config, keyId is undefined
      expect(keyId).to.satisfy((v: any) => v === undefined || typeof v === 'string')
    })

    it('should return publicKey (undefined for HMAC)', () => {
      const pubKey = service.getPublicKey()
      expect(pubKey).to.be.undefined
    })
  })

  // =========================================================================
  // generateTokens - branches
  // =========================================================================
  describe('generateTokens', () => {
    it('should generate access token without refresh token when includeRefreshToken is false', async () => {
      sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)

      const app = {
        clientId: 'client-1',
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 86400,
        createdBy: new Types.ObjectId(),
      } as any

      const result = await service.generateTokens(app, VALID_USER_ID, VALID_ORG_ID, ['user:read'], false)

      expect(result.accessToken).to.be.a('string')
      expect(result.refreshToken).to.be.undefined
      expect(result.tokenType).to.equal('Bearer')
      expect(mockLogger.info.args).to.deep.equal([
        ['OAuth tokens generated', {
          client_id: 'client-1', target_user_id: VALID_USER_ID, scopes: ['user:read'], refresh_issued: false,
        }],
      ])
    })

    it('should generate refresh token when includeRefreshToken is true, userId exists, and scope includes offline_access', async () => {
      sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
      sinon.stub(OAuthRefreshToken, 'create').resolves({} as any)

      const app = {
        clientId: 'client-1',
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 86400,
        createdBy: new Types.ObjectId(),
      } as any

      const result = await service.generateTokens(
        app, VALID_USER_ID, VALID_ORG_ID, ['user:read', 'offline_access'], true,
      )

      expect(result.accessToken).to.be.a('string')
      expect(result.refreshToken).to.be.a('string')
      // `target_user_id`: a token minted for a service account by an admin names the account, not the admin.
      expect(mockLogger.info.args).to.deep.equal([
        ['OAuth tokens generated', {
          client_id: 'client-1', target_user_id: VALID_USER_ID, scopes: ['user:read', 'offline_access'], refresh_issued: true,
        }],
      ])
    })

    it('should NOT generate refresh token when userId is null', async () => {
      sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)

      const app = {
        clientId: 'client-1',
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 86400,
      } as any

      const result = await service.generateTokens(app, null, VALID_ORG_ID, ['offline_access'], true)

      // userId null means no refresh token (even though includeRefreshToken is true)
      expect(result.refreshToken).to.be.undefined
    })

    it('should NOT generate refresh token when scopes dont include offline_access', async () => {
      sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)

      const app = {
        clientId: 'client-1',
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 86400,
        createdBy: new Types.ObjectId(),
      } as any

      const result = await service.generateTokens(app, VALID_USER_ID, VALID_ORG_ID, ['user:read'], true)

      expect(result.refreshToken).to.be.undefined
    })

    it('should use clientId as userId when userId is null (client_credentials)', async () => {
      sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)

      const app = {
        clientId: 'client-1',
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 86400,
      } as any

      const result = await service.generateTokens(app, null, VALID_ORG_ID, ['user:read'], false)

      // Verify the token payload has userId = clientId
      const decoded = jwt.decode(result.accessToken) as any
      expect(decoded.userId).to.equal('client-1')
    })

    it('should include fullName and accountType when provided', async () => {
      sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)

      const app = {
        clientId: 'client-1',
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 86400,
        createdBy: new Types.ObjectId(),
      } as any

      const result = await service.generateTokens(
        app, VALID_USER_ID, VALID_ORG_ID, ['user:read'], false, 'Test User', 'premium',
      )

      const decoded = jwt.decode(result.accessToken) as any
      expect(decoded.fullName).to.equal('Test User')
      expect(decoded.accountType).to.equal('premium')
    })
  })

  // =========================================================================
  // verifyAccessToken - branches
  // =========================================================================
  describe('verifyAccessToken', () => {
    it('should throw InvalidTokenError when token is a refresh token', async () => {
      // Create a token with isRefreshToken: true
      const token = jwt.sign({ isRefreshToken: true, userId: 'u1', orgId: 'o1' }, 'test-secret-key-for-signing-tokens-at-least-32-bytes')

      sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult({} as any))

      try {
        await service.verifyAccessToken(token)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidTokenError)
        expect((error as Error).message).to.equal('Invalid token type')
      }
    })

    it('should throw InvalidTokenError when token is revoked (not found)', async () => {
      const token = jwt.sign(
        { userId: 'u1', orgId: 'o1', scope: 'org:read' },
        'test-secret-key-for-signing-tokens-at-least-32-bytes',
      )

      sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult(null))

      try {
        await service.verifyAccessToken(token)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidTokenError)
        expect((error as Error).message).to.equal('Token has been revoked')
      }
    })

    it('should throw ExpiredTokenError for expired tokens', async () => {
      const token = jwt.sign(
        { userId: 'u1', orgId: 'o1', exp: Math.floor(Date.now() / 1000) - 100 },
        'test-secret-key-for-signing-tokens-at-least-32-bytes',
      )

      try {
        await service.verifyAccessToken(token)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(ExpiredTokenError)
      }
    })

    it('should throw InvalidTokenError for malformed tokens', async () => {
      try {
        await service.verifyAccessToken('not-a-valid-jwt')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidTokenError)
      }
    })

    it('should return payload for valid non-revoked access token', async () => {
      const token = jwt.sign(
        { userId: 'u1', orgId: 'o1', scope: 'org:read' },
        'test-secret-key-for-signing-tokens-at-least-32-bytes',
      )

      sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult({ tokenHash: 'hash' } as any))

      const payload = await service.verifyAccessToken(token)
      expect(payload.userId).to.equal('u1')
      expect(payload.orgId).to.equal('o1')
    })
  })

  // =========================================================================
  // verifyRefreshToken - branches
  // =========================================================================
  describe('verifyRefreshToken', () => {
    it('should throw InvalidTokenError when token is not a refresh token', async () => {
      const token = jwt.sign({ userId: 'u1', orgId: 'o1' }, 'test-secret-key-for-signing-tokens-at-least-32-bytes')

      try {
        await service.verifyRefreshToken(token)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidTokenError)
        expect((error as Error).message).to.equal('Invalid token type')
      }
    })

    it('should throw InvalidTokenError when refresh token is revoked', async () => {
      const token = jwt.sign({ isRefreshToken: true, userId: 'u1', orgId: 'o1' }, 'test-secret-key-for-signing-tokens-at-least-32-bytes')

      sinon.stub(OAuthRefreshToken, 'findOne').resolves(null)

      try {
        await service.verifyRefreshToken(token)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidTokenError)
        expect((error as Error).message).to.equal('Refresh token has been revoked')
      }
    })

    it('should throw ExpiredTokenError for expired refresh tokens', async () => {
      const token = jwt.sign(
        { isRefreshToken: true, userId: 'u1', orgId: 'o1', exp: Math.floor(Date.now() / 1000) - 100 },
        'test-secret-key-for-signing-tokens-at-least-32-bytes',
      )

      try {
        await service.verifyRefreshToken(token)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(ExpiredTokenError)
      }
    })

    it('should throw InvalidTokenError for malformed refresh tokens', async () => {
      try {
        await service.verifyRefreshToken('invalid-jwt')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidTokenError)
      }
    })
  })

  // =========================================================================
  // revokeToken - branches
  // =========================================================================
  describe('revokeToken', () => {
    it('should revoke access token when tokenType is access_token', async () => {
      sinon.stub(OAuthAccessToken, 'updateOne').resolves({ modifiedCount: 1 } as any)

      const result = await service.revokeToken('token', 'client-1', 'access_token')
      expect(result).to.be.true
    })

    it('should revoke refresh token when tokenType is refresh_token', async () => {
      sinon.stub(OAuthRefreshToken, 'updateOne').resolves({ modifiedCount: 1 } as any)

      const result = await service.revokeToken('token', 'client-1', 'refresh_token')
      expect(result).to.be.true
    })

    it('should try both when tokenType is not specified', async () => {
      sinon.stub(OAuthAccessToken, 'updateOne').resolves({ modifiedCount: 0 } as any)
      sinon.stub(OAuthRefreshToken, 'updateOne').resolves({ modifiedCount: 1 } as any)

      const result = await service.revokeToken('token', 'client-1')
      expect(result).to.be.true
    })

    it('should return false when no token is revoked', async () => {
      sinon.stub(OAuthAccessToken, 'updateOne').resolves({ modifiedCount: 0 } as any)
      sinon.stub(OAuthRefreshToken, 'updateOne').resolves({ modifiedCount: 0 } as any)

      const result = await service.revokeToken('token', 'client-1')
      expect(result).to.be.false
    })

    it('should return true when access token is found without type hint', async () => {
      sinon.stub(OAuthAccessToken, 'updateOne').resolves({ modifiedCount: 1 } as any)

      const result = await service.revokeToken('token', 'client-1')
      expect(result).to.be.true
    })

    it('should revoke a refresh token sent with an access_token hint', async () => {
      const accessStub = sinon.stub(OAuthAccessToken, 'updateOne').resolves({ modifiedCount: 0 } as any)
      const refreshStub = sinon.stub(OAuthRefreshToken, 'updateOne').resolves({ modifiedCount: 1 } as any)

      const result = await service.revokeToken('token', 'client-1', 'access_token')
      expect(result).to.be.true
      expect(accessStub.calledBefore(refreshStub)).to.be.true
      expect(refreshStub.firstCall.args[0]).to.deep.include({ clientId: { $eq: 'client-1' } })
    })

    it('should revoke an access token sent with a refresh_token hint', async () => {
      const accessStub = sinon.stub(OAuthAccessToken, 'updateOne').resolves({ modifiedCount: 1 } as any)
      const refreshStub = sinon.stub(OAuthRefreshToken, 'updateOne').resolves({ modifiedCount: 0 } as any)

      const result = await service.revokeToken('token', 'client-1', 'refresh_token')
      expect(result).to.be.true
      expect(refreshStub.calledBefore(accessStub)).to.be.true
      expect(accessStub.firstCall.args[0]).to.deep.include({ clientId: { $eq: 'client-1' } })
    })

    it('should return false without throwing for an unknown token with a hint', async () => {
      sinon.stub(OAuthAccessToken, 'updateOne').resolves({ modifiedCount: 0 } as any)
      sinon.stub(OAuthRefreshToken, 'updateOne').resolves({ modifiedCount: 0 } as any)

      const result = await service.revokeToken('token', 'client-1', 'refresh_token')
      expect(result).to.be.false
    })
  })

  // =========================================================================
  // refreshTokens - scope narrowing
  // =========================================================================
  describe('refreshTokens', () => {
    it('should throw InvalidGrantError when the token is for another workspace than the app', async () => {
      const refreshToken = jwt.sign(
        { isRefreshToken: true, userId: 'u1', orgId: 'o2' },
        'test-secret-key-for-signing-tokens-at-least-32-bytes',
      )
      const findOne = sinon.stub(OAuthRefreshToken, 'findOne').resolves({} as any)

      try {
        await service.refreshTokens({ clientId: 'c1', orgId: 'o1' } as any, refreshToken)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidGrantError)
      }
      expect(findOne.called).to.be.false
    })

    it('should throw InvalidTokenError when stored refresh token not found', async () => {
      const refreshToken = jwt.sign(
        { isRefreshToken: true, userId: 'u1', orgId: 'o1' },
        'test-secret-key-for-signing-tokens-at-least-32-bytes',
      )

      sinon.stub(OAuthRefreshToken, 'findOne').resolves(null)

      try {
        await service.refreshTokens({ clientId: 'c1', orgId: 'o1' } as any, refreshToken)
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidTokenError)
      }
    })

    describe('client binding', () => {
      const secret = 'test-secret-key-for-signing-tokens-at-least-32-bytes'
      const userId = new Types.ObjectId()
      const orgId = new Types.ObjectId()

      function signRefreshToken(clientId: string): string {
        return jwt.sign(
          {
            isRefreshToken: true,
            userId: userId.toString(),
            orgId: orgId.toString(),
            client_id: clientId,
            scope: 'user:read offline_access',
          },
          secret,
        )
      }

      function storedRefreshToken(clientId: string) {
        return {
          _id: new Types.ObjectId(),
          clientId,
          userId,
          orgId,
          scopes: ['user:read', 'offline_access'],
          isRevoked: false,
          rotationCount: 0,
        }
      }

      let rotate: sinon.SinonStub
      let rotateAs: Array<string | undefined>

      beforeEach(() => {
        rotateAs = []
        rotate = sinon.stub(OAuthRefreshToken, 'updateOne').callsFake((() => {
          rotateAs.push(getCurrentOrgId())
          return Promise.resolve({ modifiedCount: 1 })
        }) as any)
        stubCurrentApp({ allowedScopes: ['user:read', 'offline_access'] })
      })

      const app = (
        clientId: string,
        allowedScopes: string[] = ['user:read', 'offline_access'],
      ) => ({
        clientId,
        allowedScopes,
        orgId: orgId.toString(),
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 86400,
        createdBy: new Types.ObjectId(),
      }) as any

      it('revokes the live grant when an already-rotated refresh token is presented again', async () => {
        const stored = {
          ...storedRefreshToken('client-a'),
          isRevoked: true,
          revokedReason: 'rotated',
        }
        sinon.stub(OAuthRefreshToken, 'findOne').resolves(stored as any)
        const accessCreate = sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
        const refreshCreate = sinon.stub(OAuthRefreshToken, 'create').resolves({} as any)
        const accessFamily = sinon.stub(OAuthAccessToken, 'updateMany').resolves({ modifiedCount: 1 } as any)
        const refreshFamily = sinon.stub(OAuthRefreshToken, 'updateMany').resolves({ modifiedCount: 1 } as any)

        let error: unknown
        try {
          await service.refreshTokens(app('client-a'), signRefreshToken('client-a'))
        } catch (e) {
          error = e
        }
        expect(error).to.be.instanceOf(InvalidGrantError)
        expect((error as Error).message).to.include('already been used')
        expect(accessCreate.called).to.be.false
        expect(refreshCreate.called).to.be.false
        expect(accessFamily.calledOnce).to.be.true
        expect(refreshFamily.calledOnce).to.be.true
      })

      it('ends only the sign-in a replayed refresh token belongs to', async () => {
        const signIn = new Types.ObjectId().toString()
        sinon.stub(OAuthRefreshToken, 'findOne').resolves({
          ...storedRefreshToken('client-a'),
          previousTokenHash: signIn,
          isRevoked: true,
          revokedReason: 'rotated',
        } as any)
        const access = sinon.stub(OAuthAccessToken, 'updateMany').resolves({ modifiedCount: 1 } as any)
        const refresh = sinon.stub(OAuthRefreshToken, 'updateMany').resolves({ modifiedCount: 1 } as any)

        let error: unknown
        try {
          await service.refreshTokens(app('client-a'), signRefreshToken('client-a'))
        } catch (e) {
          error = e
        }
        expect(error).to.be.instanceOf(InvalidGrantError)
        expect(access.callCount + refresh.callCount).to.equal(2)
        expect(String((access.firstCall.args[0] as any).parentRefreshTokenId)).to.equal(signIn)
        expect((refresh.firstCall.args[0] as any).previousTokenHash).to.deep.equal({ $eq: signIn })
      })

      it('keeps the sign-in through a refresh, on both new tokens', async () => {
        const signIn = new Types.ObjectId().toString()
        sinon.stub(OAuthRefreshToken, 'findOne').resolves({ ...storedRefreshToken('client-a'), previousTokenHash: signIn } as any)
        const accessCreate = sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
        const refreshCreate = sinon.stub(OAuthRefreshToken, 'create').resolves({} as any)

        await service.refreshTokens(app('client-a'), signRefreshToken('client-a'))

        expect(String((accessCreate.firstCall.args[0] as any).parentRefreshTokenId)).to.equal(signIn)
        expect((refreshCreate.firstCall.args[0] as any).previousTokenHash).to.equal(signIn)
      })

      it('a refresh that asks for less still gives a new refresh token, with the scopes of the used one', async () => {
        sinon.stub(OAuthRefreshToken, 'findOne').resolves(storedRefreshToken('client-a') as any)
        const accessCreate = sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
        const refreshCreate = sinon.stub(OAuthRefreshToken, 'create').resolves({} as any)

        const result = await service.refreshTokens(app('client-a'), signRefreshToken('client-a'), ['user:read'])

        expect(result.scope).to.equal('user:read')
        expect((accessCreate.firstCall.args[0] as any).scopes).to.deep.equal(['user:read'])
        expect((jwt.decode(result.refreshToken as string) as any).scope).to.equal('user:read offline_access')
        expect((refreshCreate.firstCall.args[0] as any).scopes).to.deep.equal(['user:read', 'offline_access'])
      })

      it('does not family-revoke when a different client presents a rotated token', async () => {
        const stored = {
          ...storedRefreshToken('client-a'),
          isRevoked: true,
          revokedReason: 'rotated',
        }
        sinon.stub(OAuthRefreshToken, 'findOne').resolves(stored as any)
        const accessFamily = sinon.stub(OAuthAccessToken, 'updateMany').resolves({ modifiedCount: 1 } as any)
        const refreshFamily = sinon.stub(OAuthRefreshToken, 'updateMany').resolves({ modifiedCount: 1 } as any)

        let error: unknown
        try {
          await service.refreshTokens(app('client-b'), signRefreshToken('client-a'))
        } catch (e) {
          error = e
        }
        expect(error).to.be.instanceOf(InvalidGrantError)
        expect((error as Error).message).to.include('not issued to this client')
        expect(accessFamily.called).to.be.false
        expect(refreshFamily.called).to.be.false
      })

      it('does not family-revoke when the refresh token was revoked by the user', async () => {
        const stored = {
          ...storedRefreshToken('client-a'),
          isRevoked: true,
        }
        sinon.stub(OAuthRefreshToken, 'findOne').resolves(stored as any)
        const accessFamily = sinon.stub(OAuthAccessToken, 'updateMany').resolves({ modifiedCount: 1 } as any)
        const refreshFamily = sinon.stub(OAuthRefreshToken, 'updateMany').resolves({ modifiedCount: 1 } as any)

        let error: unknown
        try {
          await service.refreshTokens(app('client-a'), signRefreshToken('client-a'))
        } catch (e) {
          error = e
        }
        expect(error).to.be.instanceOf(InvalidTokenError)
        expect((error as Error).message).to.equal('Refresh token has been revoked')
        expect(accessFamily.called).to.be.false
        expect(refreshFamily.called).to.be.false
      })

      it('refuses the second of two refreshes presenting the same token and issues nothing', async () => {
        const stored = storedRefreshToken('client-a')
        sinon.stub(OAuthRefreshToken, 'findOne').resolves(stored as any)
        rotate.resolves({ modifiedCount: 0 } as any)
        const accessCreate = sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
        const refreshCreate = sinon.stub(OAuthRefreshToken, 'create').resolves({} as any)
        const accessFamily = sinon.stub(OAuthAccessToken, 'updateMany').resolves({ modifiedCount: 1 } as any)
        const refreshFamily = sinon.stub(OAuthRefreshToken, 'updateMany').resolves({ modifiedCount: 1 } as any)

        let error: unknown
        try {
          await service.refreshTokens(app('client-a'), signRefreshToken('client-a'))
        } catch (e) {
          error = e
        }
        expect(error).to.be.instanceOf(InvalidGrantError)
        expect((error as Error).message).to.include('already been used')
        expect(accessCreate.called).to.be.false
        expect(refreshCreate.called).to.be.false
        expect(accessFamily.calledOnce).to.be.true
        expect(refreshFamily.calledOnce).to.be.true
        expect(accessFamily.firstCall.args[1]).to.include({
          revokedReason: 'refresh_reuse_detected',
        })
      })

      it('revokes the minted pair when the old token is replayed during rotation', async () => {
        const stored = storedRefreshToken('client-a')
        const replayed = {
          ...stored,
          isRevoked: true,
          revokedReason: 'refresh_reuse_detected',
        }
        sinon.stub(OAuthRefreshToken, 'findOne')
          .onFirstCall().resolves(stored as any)
          .onSecondCall().resolves(replayed as any)
        const accessCreate = sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
        const refreshCreate = sinon.stub(OAuthRefreshToken, 'create').resolves({} as any)
        sinon.stub(OAuthAccessToken, 'updateOne').resolves({ modifiedCount: 1 } as any)
        const accessFamily = sinon.stub(OAuthAccessToken, 'updateMany').resolves({ modifiedCount: 1 } as any)
        const refreshFamily = sinon.stub(OAuthRefreshToken, 'updateMany').resolves({ modifiedCount: 1 } as any)

        let error: unknown
        try {
          await service.refreshTokens(app('client-a'), signRefreshToken('client-a'))
        } catch (e) {
          error = e
        }
        expect(error).to.be.instanceOf(InvalidGrantError)
        expect((error as Error).message).to.include('already been used')
        expect(accessCreate.calledOnce).to.be.true
        expect(refreshCreate.calledOnce).to.be.true
        expect(accessFamily.calledOnce).to.be.true
        expect(refreshFamily.calledOnce).to.be.true
      })

      it('rotates and issues new tokens when the presenting client matches the issuing client', async () => {
        const stored = storedRefreshToken('client-a')
        sinon.stub(OAuthRefreshToken, 'findOne').resolves(stored as any)
        const accessCreate = sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
        const refreshCreate = sinon.stub(OAuthRefreshToken, 'create').resolves({} as any)

        const result = await service.refreshTokens(app('client-a'), signRefreshToken('client-a'))

        expect(result.accessToken).to.be.a('string')
        expect(result.refreshToken).to.be.a('string')
        const [filter, update] = rotate.firstCall.args as any[]
        expect(filter).to.deep.equal({ _id: stored._id, isRevoked: false })
        // as the org the stored token names: the token endpoint binds none of its own
        expect(rotateAs).to.deep.equal([orgId.toString()])
        expect(update.$set.isRevoked).to.equal(true)
        expect(update.$set.revokedReason).to.equal('rotated')
        expect(accessCreate.calledOnce).to.be.true
        expect(refreshCreate.calledOnce).to.be.true
        // The token endpoint has no signed-in user: `user_id` fills the line's identity with the user the grant acts for.
        expect(mockLogger.info.args.filter(([message]: [string]) => message === 'Tokens refreshed')).to.deep.equal([
          ['Tokens refreshed', { client_id: 'client-a', user_id: userId.toString(), rotation_count: 1 }],
        ])
      })

      it('keeps the limit the user agreed to when the app has widened since', async () => {
        const agreed = { apps: ['app-1'], recordGroups: [], records: [] }
        const widened = { apps: ['app-1', 'app-2'], recordGroups: [], records: [] }
        const stored = { ...storedRefreshToken('client-a'), knowledgeLimit: agreed }
        sinon.stub(OAuthRefreshToken, 'findOne').resolves(stored as any)
        const accessCreate = sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
        const refreshCreate = sinon.stub(OAuthRefreshToken, 'create').resolves({} as any)
        const accessRevoke = sinon.stub(OAuthAccessToken, 'updateOne').resolves({} as any)
        ;(OAuthApp.findOne as sinon.SinonStub).restore()
        stubCurrentApp({ allowedScopes: ['user:read', 'offline_access'], knowledgeLimit: widened })

        const result = await service.refreshTokens(
          { ...app('client-a'), knowledgeLimit: widened }, signRefreshToken('client-a'),
        )

        expect((jwt.decode(result.accessToken) as any).knowledgeLimit).to.deep.equal(agreed)
        expect(accessCreate.firstCall.args[0]).to.deep.include({ knowledgeLimit: agreed })
        expect(refreshCreate.firstCall.args[0]).to.deep.include({ knowledgeLimit: agreed })
        expect(accessRevoke.called).to.be.false
      })

      it('refuses a refresh whose agreed limit the app no longer holds', async () => {
        const agreed = { apps: ['app-1', 'app-2'], recordGroups: [], records: [] }
        const narrowed = { apps: ['app-1'], recordGroups: [], records: [] }
        const stored = { ...storedRefreshToken('client-a'), knowledgeLimit: agreed }
        sinon.stub(OAuthRefreshToken, 'findOne').resolves(stored as any)
        sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
        sinon.stub(OAuthRefreshToken, 'create').resolves({} as any)
        const accessRevoke = sinon.stub(OAuthAccessToken, 'updateOne').resolves({} as any)
        ;(OAuthApp.findOne as sinon.SinonStub).restore()
        stubCurrentApp({ allowedScopes: ['user:read', 'offline_access'], knowledgeLimit: narrowed })

        try {
          await service.refreshTokens({ ...app('client-a'), knowledgeLimit: narrowed }, signRefreshToken('client-a'))
          expect.fail('Should have thrown')
        } catch (error) {
          expect(error).to.be.instanceOf(InvalidGrantError)
        }
        expect(accessRevoke.calledOnce).to.be.true
      })

      it("gives a refresh token stored without a limit the app's current one", async () => {
        const stored = storedRefreshToken('client-a')
        sinon.stub(OAuthRefreshToken, 'findOne').resolves(stored as any)
        const accessCreate = sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
        sinon.stub(OAuthRefreshToken, 'create').resolves({} as any)
        const knowledgeLimit = { apps: ['app-1'], recordGroups: [], records: ['folder-1'] }
        ;(OAuthApp.findOne as sinon.SinonStub).restore()
        stubCurrentApp({ allowedScopes: ['user:read', 'offline_access'], knowledgeLimit })

        // Stored before refresh tokens kept a limit, so it has none of its own.
        const result = await service.refreshTokens(
          { ...app('client-a'), knowledgeLimit }, signRefreshToken('client-a'),
        )

        expect((jwt.decode(result.accessToken) as any).knowledgeLimit).to.deep.equal(knowledgeLimit)
        expect(accessCreate.firstCall.args[0]).to.deep.include({ knowledgeLimit })
      })

      it('drops scopes the app no longer allows from the refreshed tokens', async () => {
        const stored = storedRefreshToken('client-a')
        sinon.stub(OAuthRefreshToken, 'findOne').resolves(stored as any)
        sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
        sinon.stub(OAuthRefreshToken, 'create').resolves({} as any)

        const result = await service.refreshTokens(
          app('client-a', ['offline_access']),
          signRefreshToken('client-a'),
        )

        expect(result.scope).to.equal('offline_access')
      })

      it('does not rotate when the app no longer allows any granted scope', async () => {
        const stored = storedRefreshToken('client-a')
        sinon.stub(OAuthRefreshToken, 'findOne').resolves(stored as any)
        const accessCreate = sinon.stub(OAuthAccessToken, 'create')

        try {
          await service.refreshTokens(
            app('client-a', ['kb:read']),
            signRefreshToken('client-a'),
          )
          expect.fail('Should have thrown')
        } catch (error) {
          expect(error).to.be.instanceOf(InvalidScopeError)
        }

        expect(rotate.called).to.be.false
        expect(stored.isRevoked).to.be.false
        expect(accessCreate.called).to.be.false
      })

      it('does not rotate when the requested scopes do not overlap the grant', async () => {
        const stored = storedRefreshToken('client-a')
        sinon.stub(OAuthRefreshToken, 'findOne').resolves(stored as any)

        try {
          await service.refreshTokens(
            app('client-a'),
            signRefreshToken('client-a'),
            ['kb:write'],
          )
          expect.fail('Should have thrown')
        } catch (error) {
          expect(error).to.be.instanceOf(InvalidScopeError)
        }

        expect(rotate.called).to.be.false
        expect(stored.isRevoked).to.be.false
      })

      it('rejects a refresh token issued to a different client with invalid_grant', async () => {
        const stored = storedRefreshToken('client-a')
        sinon.stub(OAuthRefreshToken, 'findOne').resolves(stored as any)
        const accessCreate = sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
        const refreshCreate = sinon.stub(OAuthRefreshToken, 'create').resolves({} as any)

        try {
          await service.refreshTokens(app('client-b'), signRefreshToken('client-a'))
          expect.fail('Should have thrown')
        } catch (error) {
          expect(error).to.be.instanceOf(InvalidGrantError)
        }

        expect(accessCreate.called).to.be.false
        expect(refreshCreate.called).to.be.false
        expect(mockLogger.warn.args).to.deep.equal([
          ['Refresh token presented by a different client', {
            issued_to: 'client-a', presented_by: 'client-b', user_id: userId.toString(),
          }],
        ])
      })

      it('does not rotate or revoke the stored token when a different client is rejected', async () => {
        const stored = storedRefreshToken('client-a')
        sinon.stub(OAuthRefreshToken, 'findOne').resolves(stored as any)
        sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
        sinon.stub(OAuthRefreshToken, 'create').resolves({} as any)

        try {
          await service.refreshTokens(app('client-b'), signRefreshToken('client-a'))
        } catch {
          // asserted in the previous case
        }

        expect(stored.isRevoked).to.be.false
        expect(stored.revokedAt).to.be.undefined
        expect(rotate.called).to.be.false
      })

      it('binds to the stored clientId, not the client_id claim inside the JWT', async () => {
        // A token whose JWT claim says client-b but whose stored record says
        // client-a must still be rejected for client-b: the database row is
        // the source of truth for who the grant was issued to.
        const stored = storedRefreshToken('client-a')
        sinon.stub(OAuthRefreshToken, 'findOne').resolves(stored as any)
        sinon.stub(OAuthAccessToken, 'create').resolves({ _id: new Types.ObjectId() } as any)
        sinon.stub(OAuthRefreshToken, 'create').resolves({} as any)

        try {
          await service.refreshTokens(app('client-b'), signRefreshToken('client-b'))
          expect.fail('Should have thrown')
        } catch (error) {
          expect(error).to.be.instanceOf(InvalidGrantError)
        }
        expect(stored.isRevoked).to.be.false
      })
    })
  })

  // =========================================================================
  // introspectToken - branches
  // =========================================================================
  describe('introspectToken', () => {
    it('should return inactive for token with different client_id', async () => {
      const token = jwt.sign(
        { client_id: 'client-1', userId: 'u1', orgId: 'o1', scope: 'user:read' },
        'test-secret-key-for-signing-tokens-at-least-32-bytes',
      )

      const result = await service.introspectToken(token, 'other-client')
      expect(result.active).to.be.false
    })

    it('should return inactive for revoked token', async () => {
      const token = jwt.sign(
        { client_id: 'client-1', userId: 'u1', orgId: 'o1', scope: 'user:read' },
        'test-secret-key-for-signing-tokens-at-least-32-bytes',
      )

      sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult(null))

      const result = await service.introspectToken(token, 'client-1')
      expect(result.active).to.be.false
    })

    it('should return active with token info for valid access token', async () => {
      const token = jwt.sign(
        { client_id: 'client-1', userId: 'u1', orgId: 'o1', scope: 'user:read', jti: 'j1' },
        'test-secret-key-for-signing-tokens-at-least-32-bytes',
      )

      sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult({
        userId: new Types.ObjectId(),
      } as any))

      const result = await service.introspectToken(token, 'client-1')
      expect(result.active).to.be.true
      expect(result.client_id).to.equal('client-1')
      expect(result.token_type).to.equal('Bearer')
    })

    it('should check refresh token collection for refresh tokens', async () => {
      const token = jwt.sign(
        { client_id: 'client-1', userId: 'u1', orgId: 'o1', scope: 'user:read', isRefreshToken: true },
        'test-secret-key-for-signing-tokens-at-least-32-bytes',
      )

      sinon.stub(OAuthRefreshToken, 'findOne').resolves({
        userId: new Types.ObjectId(),
      } as any)

      const result = await service.introspectToken(token, 'client-1')
      expect(result.active).to.be.true
      expect(result.token_type).to.equal('refresh_token')
    })

    it('should return inactive for invalid/expired tokens', async () => {
      const result = await service.introspectToken('invalid-token', 'client-1')
      expect(result.active).to.be.false
    })

    it('should include username when storedToken has userId', async () => {
      const token = jwt.sign(
        { client_id: 'client-1', userId: 'u1', orgId: 'o1', scope: 'user:read' },
        'test-secret-key-for-signing-tokens-at-least-32-bytes',
      )

      const userId = new Types.ObjectId()
      sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult({ userId } as any))

      const result = await service.introspectToken(token, 'client-1')
      expect(result.username).to.equal(userId.toString())
    })

    it('should not include username when storedToken has no userId', async () => {
      const token = jwt.sign(
        { client_id: 'client-1', userId: 'u1', orgId: 'o1', scope: 'user:read' },
        'test-secret-key-for-signing-tokens-at-least-32-bytes',
      )

      sinon.stub(OAuthAccessToken, 'findOne').returns(leanResult({ userId: null } as any))

      const result = await service.introspectToken(token, 'client-1')
      expect(result.username).to.be.undefined
    })
  })

  // =========================================================================
  // decodeToken
  // =========================================================================
  describe('decodeToken', () => {
    it('should decode a valid token without verification', () => {
      const token = jwt.sign({ userId: 'u1' }, 'any-secret')
      const result = service.decodeToken(token)
      expect(result).to.exist
      expect(result!.userId).to.equal('u1')
    })

    it('should return null for invalid token', () => {
      const result = service.decodeToken('')
      expect(result).to.be.null
    })
  })
})
}
