import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import mongoose, { Types } from 'mongoose'
import { OAuthAppService } from '../../../../src/modules/oauth_provider/services/oauth.app.service'
import {
  CLIENT_CREDENTIALS_GAIN_WITH_UNREADABLE_LIMIT_MESSAGE,
  CLIENT_CREDENTIALS_KNOWLEDGE_LIMIT_UNAVAILABLE_MESSAGE,
  clientCredentialsKnowledgeLimitDefault,
  setClientCredentialsKnowledgeLimit,
} from '../../../../src/modules/oauth_provider/services/client-credentials-knowledge-limit'
import {
  OAuthApp,
  OAuthAppStatus,
  OAuthGrantType,
} from '../../../../src/modules/oauth_provider/schema/oauth.app.schema'
import { BadRequestError, ForbiddenError } from '../../../../src/libs/errors/http.errors'
import { UnauthorizedClientError } from '../../../../src/libs/errors/oauth.errors'
import { Users } from '../../../../src/modules/user_management/schema/users.schema'
import { createMockLogger } from '../../../helpers/mock-logger'

/**
 * A knowledge limit on an app that uses client_credentials: no new or changed
 * limit, while a limit the app already had with the grant stays, unchanged,
 * and can be removed.
 */
describe('OAuthAppService - knowledge limit on client_credentials apps', () => {
  const orgId = new Types.ObjectId().toString()
  const userId = new Types.ObjectId().toString()
  const appId = new Types.ObjectId().toString()
  const serviceAccountId = new Types.ObjectId().toString()
  const limit = { apps: [new Types.ObjectId().toString()], recordGroups: [], records: [] }
  const otherLimit = { apps: [new Types.ObjectId().toString()], recordGroups: [], records: [] }

  let service: OAuthAppService

  beforeEach(() => {
    service = new OAuthAppService(
      createMockLogger() as any,
      { encrypt: sinon.stub().returns('encrypted') } as any,
      { validateRequestedScopes: sinon.stub(), getAllowedScopeNamesForRole: sinon.stub().returns(['org:read']) } as any,
      {
        revokeAllTokensForApp: sinon.stub().resolves(),
        revokeRefreshTokensWithoutKnowledgeLimit: sinon.stub().resolves(),
      } as any,
    )
    setClientCredentialsKnowledgeLimit(clientCredentialsKnowledgeLimitDefault)
    sinon.stub(Users, 'findOne').returns({
      select: sinon.stub().returns({
        lean: sinon.stub().returns({ exec: sinon.stub().resolves({ isDisabled: false }) }),
      }),
    } as any)
  })

  afterEach(() => sinon.restore())

  async function refusal(run: () => Promise<unknown>): Promise<unknown> {
    try {
      await run()
      return undefined
    } catch (error) {
      return error
    }
  }

  describe('createApp', () => {
    function create(grants: OAuthGrantType[], knowledgeLimit?: typeof limit) {
      return service.createApp(orgId, userId, true, {
        name: 'Support bot',
        allowedScopes: ['org:read'],
        allowedGrantTypes: grants,
        redirectUris: grants.includes(OAuthGrantType.AUTHORIZATION_CODE) ? ['https://app.example.com/cb'] : [],
        ...(grants.includes(OAuthGrantType.CLIENT_CREDENTIALS) && { tokenIdentityUserId: serviceAccountId }),
        knowledgeLimit,
      })
    }

    it('refuses a client_credentials app with a limit, and writes nothing', async () => {
      const createStub = sinon.stub(OAuthApp, 'create')

      const error = await refusal(() => create([OAuthGrantType.CLIENT_CREDENTIALS], limit))

      expect(error).to.be.instanceOf(ForbiddenError)
      expect((error as Error).message).to.equal(CLIENT_CREDENTIALS_KNOWLEDGE_LIMIT_UNAVAILABLE_MESSAGE)
      expect(createStub.called).to.equal(false)
    })

    it('creates a client_credentials app without a limit', async () => {
      const createStub = sinon.stub(OAuthApp, 'create').resolves({ _id: new Types.ObjectId(), allowedScopes: ['org:read'] } as any)

      await create([OAuthGrantType.CLIENT_CREDENTIALS])

      expect(createStub.calledOnce).to.equal(true)
    })

    it('tells the client_credentials policy which account the app acts as', async () => {
      sinon.stub(OAuthApp, 'create').resolves({ _id: new Types.ObjectId(), allowedScopes: ['org:read'] } as any)
      const checkSave = sinon.stub().resolves()
      setClientCredentialsKnowledgeLimit({ checkSave, tokenLimit: () => undefined })

      await create([OAuthGrantType.CLIENT_CREDENTIALS], limit)

      expect(checkSave.firstCall.args).to.deep.equal([
        limit, undefined, false, { orgId, identityUserId: serviceAccountId, identityChanged: true },
      ])
    })

    it('creates an authorization_code app with a limit', async () => {
      const createStub = sinon.stub(OAuthApp, 'create').resolves({ _id: new Types.ObjectId(), allowedScopes: ['org:read'] } as any)

      await create([OAuthGrantType.AUTHORIZATION_CODE], limit)

      expect((createStub.firstCall.args[0] as any).knowledgeLimit).to.deep.equal(limit)
    })
  })

  describe('updateApp', () => {
    function storedApp(grants: OAuthGrantType[], knowledgeLimit?: typeof limit) {
      return {
        _id: new Types.ObjectId(appId),
        clientId: 'cid',
        name: 'Support bot',
        redirectUris: [],
        allowedGrantTypes: grants,
        allowedScopes: ['org:read'],
        tokenIdentityUserId: new Types.ObjectId(serviceAccountId),
        knowledgeLimit,
        status: OAuthAppStatus.ACTIVE,
        isConfidential: true,
        accessTokenLifetime: 3600,
        refreshTokenLifetime: 2592000,
        createdAt: new Date(),
        updatedAt: new Date(),
        save: sinon.stub().resolves(),
      }
    }

    function update(app: ReturnType<typeof storedApp>, data: Record<string, unknown>) {
      sinon.stub(OAuthApp, 'findOne').resolves(app as any)
      return refusal(() => service.updateApp(appId, orgId, userId, true, data as any))
    }

    it('keeps a limit the app already had with the grant, unchanged', async () => {
      const app = storedApp([OAuthGrantType.CLIENT_CREDENTIALS], limit)

      const error = await update(app, { name: 'Renamed', knowledgeLimit: { ...limit } })

      expect(error).to.equal(undefined)
      expect(app.save.calledOnce).to.equal(true)
    })

    it('removes a limit the app already had', async () => {
      const app = storedApp([OAuthGrantType.CLIENT_CREDENTIALS], limit)

      const error = await update(app, { knowledgeLimit: null })

      expect(error).to.equal(undefined)
      expect(app.knowledgeLimit).to.equal(undefined)
      expect(app.save.calledOnce).to.equal(true)
    })

    it('refuses to change a limit the app already had', async () => {
      const app = storedApp([OAuthGrantType.CLIENT_CREDENTIALS], limit)

      const error = await update(app, { knowledgeLimit: otherLimit })

      expect(error).to.be.instanceOf(ForbiddenError)
      expect(app.save.called).to.equal(false)
    })

    it('refuses to add a limit to a client_credentials app', async () => {
      const app = storedApp([OAuthGrantType.CLIENT_CREDENTIALS])

      const error = await update(app, { knowledgeLimit: limit })

      expect(error).to.be.instanceOf(ForbiddenError)
      expect(app.save.called).to.equal(false)
    })

    // Otherwise a limit set on an authorization_code app reaches a service
    // account one edit later.
    it('refuses to gain client_credentials while keeping a limit', async () => {
      const app = storedApp([OAuthGrantType.AUTHORIZATION_CODE], limit)

      const error = await update(app, {
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE, OAuthGrantType.CLIENT_CREDENTIALS],
      })

      expect(error).to.be.instanceOf(ForbiddenError)
      expect(app.save.called).to.equal(false)
    })

    it('tells the client_credentials policy the account the app already acts as', async () => {
      const app = storedApp([OAuthGrantType.CLIENT_CREDENTIALS])
      const checkSave = sinon.stub().resolves()
      setClientCredentialsKnowledgeLimit({ checkSave, tokenLimit: () => undefined })

      await update(app, { knowledgeLimit: limit })

      expect(checkSave.firstCall.args).to.deep.equal([
        limit, undefined, true, { orgId, identityUserId: serviceAccountId, identityChanged: false },
      ])
    })

    it('changes the limit of an authorization_code app', async () => {
      const app = storedApp([OAuthGrantType.AUTHORIZATION_CODE], limit)

      const error = await update(app, { knowledgeLimit: otherLimit })

      expect(error).to.equal(undefined)
      expect(app.save.calledOnce).to.equal(true)
    })

    // Two edits from one snapshot: one adding the grant, one adding a limit.
    it('saves a change to the grants or the limit only over the grant it read', async () => {
      const app = storedApp([OAuthGrantType.AUTHORIZATION_CODE], limit) as ReturnType<typeof storedApp> & {
        $where?: Record<string, unknown>
      }

      await update(app, { knowledgeLimit: otherLimit })

      expect(app.$where).to.deep.include({
        allowedGrantTypes: { $ne: OAuthGrantType.CLIENT_CREDENTIALS },
        'knowledgeLimit.apps': limit.apps,
      })
    })

    it('matches a limit stored with a list missing as stored, not as filled in', async () => {
      const partial = { apps: limit.apps } as unknown as typeof limit
      const app = storedApp([OAuthGrantType.AUTHORIZATION_CODE], partial) as ReturnType<typeof storedApp> & {
        $where?: Record<string, unknown>
      }

      const error = await update(app, { knowledgeLimit: null })

      expect(error).to.equal(undefined)
      expect(app.$where).to.deep.include({
        'knowledgeLimit.apps': limit.apps,
        'knowledgeLimit.recordGroups': { $in: [null, []] },
      })
    })

    it('saves a rename without a guard', async () => {
      const app = storedApp([OAuthGrantType.CLIENT_CREDENTIALS]) as ReturnType<typeof storedApp> & {
        $where?: unknown
      }

      await update(app, { name: 'Renamed' })

      expect(app.$where).to.equal(undefined)
    })

    // Giving client_credentials back is gaining it again: only while the app
    // keeps the grants this save left, its binding, and the limit it had.
    it('gives client_credentials back after the old limit, and only over what it was judged with', async () => {
      const app = storedApp([OAuthGrantType.AUTHORIZATION_CODE, OAuthGrantType.CLIENT_CREDENTIALS]) as ReturnType<
        typeof storedApp
      > & { $where?: Record<string, unknown> }
      ;((service as any).oauthTokenService.revokeAllTokensForApp as sinon.SinonStub).rejects(new Error('down'))
      const filters: Array<Record<string, unknown> | undefined> = []
      app.save.callsFake(async () => {
        filters.push(app.$where)
        return app
      })

      const error = await update(app, {
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE],
        knowledgeLimit: limit,
      })

      expect((error as Error).message).to.equal('down')
      expect(app.allowedGrantTypes).to.deep.equal([
        OAuthGrantType.AUTHORIZATION_CODE,
        OAuthGrantType.CLIENT_CREDENTIALS,
      ])
      expect(app.knowledgeLimit).to.equal(undefined)
      expect(filters).to.have.length(3)
      expect(filters[1]).to.deep.equal({
        'knowledgeLimit.apps': limit.apps,
        'knowledgeLimit.recordGroups': { $in: [null, []] },
        'knowledgeLimit.records': { $in: [null, []] },
        allowedGrantTypes: { $ne: OAuthGrantType.CLIENT_CREDENTIALS },
      })
      const { tokenIdentityUserId, ...grantFilter } = filters[2]!
      expect(String(tokenIdentityUserId)).to.equal(serviceAccountId)
      expect(grantFilter).to.deep.equal({
        knowledgeLimit: null,
        allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE],
      })
    })

    // Another edit lands while this one waits on revocation, and revocation
    // then fails. The store below applies each save's guard the way MongoDB
    // applies the filter, so what is left stored is what a real store keeps.
    describe('when another edit lands while revoking fails', () => {
      type Stored = Record<string, unknown>
      const AUTH = OAuthGrantType.AUTHORIZATION_CODE
      const CC = OAuthGrantType.CLIENT_CREDENTIALS
      const REFRESH = OAuthGrantType.REFRESH_TOKEN

      const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b)
      const empty = (v: unknown) => v === undefined || v === null
      const has = (v: unknown, item: unknown) => v === item || (Array.isArray(v) && v.includes(item))
      function holds(value: unknown, cond: unknown): boolean {
        if (cond === null) return empty(value)
        if (Array.isArray(cond)) return same(value, cond)
        if (cond instanceof Types.ObjectId) return String(value) === String(cond)
        if (typeof cond !== 'object') return has(value, cond)
        return Object.entries(cond as Stored).every(([op, arg]) => {
          if (op === '$ne') return !has(value, arg)
          if (op === '$eq') return same(value, arg)
          if (op === '$all') return (arg as unknown[]).every((item) => has(value, item))
          if (op === '$in') {
            return (arg as unknown[]).some((item) =>
              item === null ? empty(value) : Array.isArray(item) ? same(value, item) : has(value, item),
            )
          }
          throw new Error(`no fake for ${op}`)
        })
      }
      const at = (doc: Stored, path: string) =>
        path.split('.').reduce<unknown>((v, key) => (v && typeof v === 'object' ? (v as Stored)[key] : undefined), doc)
      const copy = (doc: Stored): Stored => ({
        ...Object.fromEntries(Object.entries(doc).filter(([key]) => key !== 'save' && key !== '$where')),
        allowedGrantTypes: [...(doc.allowedGrantTypes as string[])],
        allowedScopes: [...(doc.allowedScopes as string[])],
        knowledgeLimit: doc.knowledgeLimit === undefined ? undefined : JSON.parse(JSON.stringify(doc.knowledgeLimit)),
      })

      /** One stored app: each read is a fresh document whose save keeps its guard. */
      function store(initial: ReturnType<typeof storedApp>) {
        let stored = copy(initial)
        sinon.stub(OAuthApp, 'findOne').callsFake((async () => ({
          ...copy(stored),
          async save(this: Stored) {
            const filter = (this.$where ?? {}) as Stored
            if (!Object.entries(filter).every(([path, cond]) => holds(at(stored, path), cond))) {
              throw new mongoose.Error.DocumentNotFoundError({}, 'oauthApp', 0, {})
            }
            stored = copy(this)
            return this
          },
        })) as any)
        return {
          now: () => stored,
          edit: (patch: Stored) => {
            stored = copy({ ...stored, ...patch })
          },
        }
      }

      function failRevokingAfter(edit: () => void) {
        ;((service as any).oauthTokenService.revokeAllTokensForApp as sinon.SinonStub).callsFake(async () => {
          edit()
          throw new Error('down')
        })
      }

      const run = (data: Record<string, unknown>) =>
        refusal(() => service.updateApp(appId, orgId, userId, true, data as any))

      it('keeps a limit removed while client_credentials was added since', async () => {
        const malformed = { apps: 'bad' } as unknown as typeof limit
        const db = store(storedApp([AUTH], malformed))
        failRevokingAfter(() => db.edit({ allowedGrantTypes: [AUTH, CC] }))

        const error = await run({ knowledgeLimit: null })

        expect((error as Error).message).to.equal('down')
        expect(db.now().allowedGrantTypes).to.deep.equal([AUTH, CC])
        expect(db.now().knowledgeLimit).to.equal(undefined)
      })

      it('keeps a grant added since, and does not give client_credentials back over it', async () => {
        const db = store(storedApp([AUTH, CC]))
        failRevokingAfter(() => db.edit({ allowedGrantTypes: [AUTH, REFRESH] }))

        const error = await run({ allowedGrantTypes: [AUTH], knowledgeLimit: limit })

        expect((error as Error).message).to.equal('down')
        expect(db.now().allowedGrantTypes).to.deep.equal([AUTH, REFRESH])
        expect(db.now().knowledgeLimit).to.equal(undefined)
      })

      it('does not give client_credentials back to an app unbound since', async () => {
        const db = store(storedApp([AUTH, CC]))
        failRevokingAfter(() => db.edit({ tokenIdentityUserId: undefined }))

        const error = await run({ allowedGrantTypes: [AUTH], knowledgeLimit: limit })

        expect((error as Error).message).to.equal('down')
        expect(db.now().allowedGrantTypes).to.deep.equal([AUTH])
        expect(db.now().knowledgeLimit).to.equal(undefined)
      })

      it('does not give client_credentials back beside a limit set since', async () => {
        const db = store(storedApp([AUTH, CC]))
        failRevokingAfter(() => db.edit({ knowledgeLimit: otherLimit }))

        const error = await run({ allowedGrantTypes: [AUTH], knowledgeLimit: limit })

        expect((error as Error).message).to.equal('down')
        expect(db.now().allowedGrantTypes).to.deep.equal([AUTH])
        expect(db.now().knowledgeLimit).to.deep.equal(otherLimit)
      })

      it('puts back the grant and the limit when nothing landed since', async () => {
        const db = store(storedApp([AUTH, CC]))
        failRevokingAfter(() => undefined)

        const error = await run({ allowedGrantTypes: [AUTH], knowledgeLimit: limit })

        expect((error as Error).message).to.equal('down')
        expect(db.now().allowedGrantTypes).to.deep.equal([AUTH, CC])
        expect(db.now().knowledgeLimit).to.equal(undefined)
      })
    })

    describe('with a stored limit that cannot be read', () => {
      const malformed = { apps: 'bad' } as unknown as typeof limit
      const empty = { apps: [], recordGroups: [], records: [] }
      const revokeAll = () => (service as any).oauthTokenService.revokeAllTokensForApp as sinon.SinonStub

      it('still saves an edit that leaves the limit alone', async () => {
        const app = storedApp([OAuthGrantType.CLIENT_CREDENTIALS], malformed)

        const error = await update(app, { name: 'Renamed' })

        expect(error).to.equal(undefined)
        expect(app.save.calledOnce).to.equal(true)
        expect(revokeAll().called).to.equal(false)
      })

      it('removes it, and revokes every token issued under it', async () => {
        const app = storedApp([OAuthGrantType.CLIENT_CREDENTIALS], malformed)

        const error = await update(app, { knowledgeLimit: null })

        expect(error).to.equal(undefined)
        expect(app.knowledgeLimit).to.equal(undefined)
        expect(app.save.calledOnce).to.equal(true)
        expect(revokeAll().calledOnceWith('cid')).to.equal(true)
      })

      it('replaces it on an authorization_code app, and revokes every token issued under it', async () => {
        const app = storedApp([OAuthGrantType.AUTHORIZATION_CODE], malformed)

        const error = await update(app, { knowledgeLimit: limit })

        expect(error).to.equal(undefined)
        expect(app.knowledgeLimit).to.deep.equal(limit)
        expect(revokeAll().calledOnceWith('cid')).to.equal(true)
      })

      for (const [name, stored] of [['malformed', malformed], ['naming nothing', empty]] as const) {
        it(`refuses to gain client_credentials while keeping one ${name}`, async () => {
          const app = storedApp([OAuthGrantType.AUTHORIZATION_CODE], stored)

          const error = await update(app, {
            allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE, OAuthGrantType.CLIENT_CREDENTIALS],
          })

          expect(error).to.be.instanceOf(BadRequestError)
          expect((error as Error).message).to.equal(CLIENT_CREDENTIALS_GAIN_WITH_UNREADABLE_LIMIT_MESSAGE)
          expect(app.save.called).to.equal(false)
        })
      }

      // Putting back only the limit would leave client_credentials with it.
      it('puts the grant back with the limit when revoking fails', async () => {
        const app = storedApp([OAuthGrantType.AUTHORIZATION_CODE], malformed) as ReturnType<typeof storedApp> & {
          $where?: Record<string, unknown>
        }
        revokeAll().rejects(new Error('down'))
        const filters: Array<Record<string, unknown> | undefined> = []
        app.save.callsFake(async () => {
          filters.push(app.$where)
          return app
        })

        const error = await update(app, {
          allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE, OAuthGrantType.CLIENT_CREDENTIALS],
          knowledgeLimit: null,
        })

        expect((error as Error).message).to.equal('down')
        expect(app.allowedGrantTypes).to.deep.equal([OAuthGrantType.AUTHORIZATION_CODE])
        expect(app.knowledgeLimit).to.deep.equal(malformed)
        expect(app.save.callCount).to.equal(3)
        // The grant goes first, and only over the list this save left; the
        // limit follows only while the app is still without the grant.
        expect(filters[0]).to.deep.include({ 'knowledgeLimit.apps': 'bad' })
        expect(filters[1]).to.deep.equal({
          allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE, OAuthGrantType.CLIENT_CREDENTIALS],
        })
        expect(filters[2]).to.deep.equal({
          knowledgeLimit: null,
          allowedGrantTypes: { $ne: OAuthGrantType.CLIENT_CREDENTIALS },
        })
      })

      it('gains client_credentials when the same save removes it', async () => {
        const app = storedApp([OAuthGrantType.AUTHORIZATION_CODE], malformed)

        const error = await update(app, {
          allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE, OAuthGrantType.CLIENT_CREDENTIALS],
          knowledgeLimit: null,
        })

        expect(error).to.equal(undefined)
        expect(app.save.calledOnce).to.equal(true)
      })
    })
  })

  describe('client_credentials tokens', () => {
    it('carry no limit', () => {
      expect(clientCredentialsKnowledgeLimitDefault.tokenLimit(undefined)).to.equal(undefined)
    })

    // Issuing one without the stored limit would reach more than the app may.
    it('are refused while the app still stores a limit', () => {
      expect(() => clientCredentialsKnowledgeLimitDefault.tokenLimit(limit)).to.throw(UnauthorizedClientError)
    })
  })
})
