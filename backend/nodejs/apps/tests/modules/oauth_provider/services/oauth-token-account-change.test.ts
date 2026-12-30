/**
 * Pointing an app at another service account revokes the tokens it has issued. The revocation can fail, never run
 * because the process stopped, or finish before a refresh in flight has stored its new pair. No token of before works
 * after the change in any of the three.
 */
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Types } from 'mongoose'
import { setIdentityLookup } from '../../../../src/libs/repositories/identity-lookup'
import { setOAuthAppRepository } from '../../../../src/libs/repositories/oauth-app'
import { setOAuthTokenRepository } from '../../../../src/libs/repositories/oauth-token'
import { OAuthTokenService } from '../../../../src/modules/oauth_provider/services/oauth_token.service'
import { ServiceUnavailableError } from '../../../../src/libs/errors/http.errors'
import { createMockLogger } from '../../../helpers/mock-logger'

const id = () => new Types.ObjectId().toString()
const SCOPES = ['org:read', 'offline_access']

describe('tokens of an app that was pointed at another service account', () => {
  const [creator, before, after, person, org] = [id(), id(), id(), id(), id()]
  let app: Record<string, unknown>
  let reads: number
  let rows: Map<string, Record<string, any>>
  let service: OAuthTokenService
  /** Runs once, when the refresh has used up the old token and stored nothing yet. */
  let betweenRotationAndStore: () => void

  beforeEach(() => {
    reads = 0
    rows = new Map()
    betweenRotationAndStore = () => undefined
    app = {
      _id: id(), clientId: 'client-1', orgId: org, createdBy: creator, tokenIdentityUserId: before,
      allowedScopes: SCOPES, clientSecretEncrypted: 'e', accessTokenLifetime: 3600, refreshTokenLifetime: 86400,
      updatedAt: new Date(Date.now() - 3_600_000),
    }
    setOAuthAppRepository({
      findLiveIdentity: async () => {
        reads += 1
        return { createdBy: app.createdBy, tokenIdentityUserId: app.tokenIdentityUserId }
      },
      findLiveAllowedScopes: async () => ({ ...app }),
    } as never)
    const store = async (row: Record<string, any>) => {
      const kept = { ...row, _id: id(), isRevoked: false, rotationCount: 0 }
      rows.set(row.tokenHash, kept)
      return kept
    }
    setOAuthTokenRepository({
      issueAccess: store,
      issueRefresh: store,
      findRefreshByHash: async (hash: string) => rows.get(hash) ?? null,
      rotateRefresh: async (rowId: string) => {
        for (const row of rows.values()) if (row._id === rowId) row.isRevoked = true
        betweenRotationAndStore()
        return true
      },
      revokeIssued: async (...hashes: string[]) => {
        for (const hash of hashes) if (rows.has(hash)) rows.get(hash)!.isRevoked = true
      },
      touchAccessLastUsed: async () => undefined,
    } as never)
    const live = async (hash: string) => {
      const row = rows.get(hash)
      return row && !row.isRevoked ? row : null
    }
    setIdentityLookup({ resolveToken: live, resolveRefresh: live } as never)
    service = new OAuthTokenService(
      createMockLogger() as never,
      { algorithm: 'HS256', secret: 'test-secret-key-for-signing-tokens-at-least-32-bytes', useAsymmetric: false } as never,
      'http://test-issuer.com',
    )
  })

  afterEach(() => {
    setOAuthAppRepository()
    setOAuthTokenRepository()
    setIdentityLookup()
    sinon.restore()
  })

  const signIn = () =>
    service.generateTokens({ ...app } as never, person, org, SCOPES, true, undefined, undefined, { recheckAppScopes: true })
  const refresh = (token: string) => service.refreshTokens({ ...app } as never, token)
  const refusal = async (work: Promise<unknown>): Promise<string> =>
    work.then(
      () => 'accepted',
      (error: Error) => error.message,
    )

  for (const [what, had] of [['another account', before], ['none before', undefined]] as const) {
    it(`refuses a person's tokens although their revocation never ran (${what})`, async () => {
      app.tokenIdentityUserId = had
      const tokens = await signIn()
      expect((await service.verifyAccessToken(tokens.accessToken)).userId).to.equal(person)

      app.tokenIdentityUserId = after

      expect(await refusal(service.verifyAccessToken(tokens.accessToken))).to.equal('Token has been revoked')
      expect(await refusal(refresh(tokens.refreshToken!))).to.contain('acts as another account now')
      expect([...rows.values()].some((row) => row.isRevoked), 'the refresh used the token up').to.equal(false)
      expect(await service.introspectToken(tokens.accessToken, 'client-1')).to.deep.equal({ active: false })
      expect(await service.introspectToken(tokens.refreshToken!, 'client-1')).to.deep.equal({ active: false })
    })
  }

  it('asks a client to retry a refresh while the change may still be taken back', async () => {
    const tokens = await signIn()
    app.tokenIdentityUserId = after
    app.updatedAt = new Date()
    const error = await refresh(tokens.refreshToken!).then(() => undefined, (e: unknown) => e)
    expect(error).to.be.instanceOf(ServiceUnavailableError)

    app.tokenIdentityUserId = before // the revocation failed and the change was taken back
    expect(await refusal(refresh(tokens.refreshToken!))).to.equal('accepted')
  })

  it('takes back the pair of a refresh that was under way during the change', async () => {
    const tokens = await signIn()
    betweenRotationAndStore = () => {
      app.tokenIdentityUserId = after
    }

    expect(await refusal(refresh(tokens.refreshToken!))).to.contain('changed during sign-in')

    const issued = [...rows.values()].slice(2)
    expect(issued.map((row) => row.isRevoked)).to.deep.equal([true, true])
  })

  it('does the same when the app was taken off its account meanwhile', async () => {
    const tokens = await signIn()
    betweenRotationAndStore = () => {
      app.tokenIdentityUserId = undefined
    }

    expect(await refusal(refresh(tokens.refreshToken!))).to.contain('changed during sign-in')
  })

  it('leaves tokens issued after the change alone', async () => {
    app.tokenIdentityUserId = after
    const tokens = await refresh((await signIn()).refreshToken!)

    expect((await service.verifyAccessToken(tokens.accessToken)).userId).to.equal(person)
    expect((await service.introspectToken(tokens.accessToken, 'client-1')).active).to.equal(true)
  })

  it('ends no sign-in when an app without an account passes to a new owner', async () => {
    app.tokenIdentityUserId = undefined
    const tokens = await signIn()
    app.createdBy = id()

    expect((await service.verifyAccessToken(tokens.accessToken)).userId).to.equal(person)
    expect((await refresh(tokens.refreshToken!)).accessToken).to.be.a('string')
  })

  it("reads no app for a personal access token or a service token", async () => {
    for (const clientId of ['pat-system:o', 'svc-system:o']) {
      app = { ...app, clientId, tokenIdentityUserId: undefined }
      const token = (await signIn()).accessToken
      reads = 0
      await service.verifyAccessToken(token)
      expect(reads, clientId).to.equal(0)
    }
  })
})
