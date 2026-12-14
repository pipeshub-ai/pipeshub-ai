import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { randomUUID } from 'crypto'
import { OAuthProviderController } from '../../../../src/modules/oauth_provider/controller/oauth.provider.controller'
import {
  OAuthAppService,
  setWorkspaceMismatchDetails,
} from '../../../../src/modules/oauth_provider/services/oauth.app.service'
import { OAuthDcrService } from '../../../../src/modules/oauth_provider/services/oauth.dcr.service'
import { ScopeValidatorService } from '../../../../src/modules/oauth_provider/services/scope.validator.service'
import {
  OAuthAppStatus,
  setOAuthAppRepository,
  type OAuthAppDto,
  type OAuthAppRepository,
} from '../../../../src/libs/repositories/oauth-app'
import { setOrgRepository, type OrgRepository } from '../../../../src/libs/repositories/org'
import { setUserRepository, type UserRepository } from '../../../../src/libs/repositories/user'
import { createMockLogger } from '../../../helpers/mock-logger'
import { makeOrgContext, runWithOrgContext } from '../../../../src/libs/context/orgContext'

// Two workspaces. The caller belongs to OWN_ORG only; FOREIGN_ORG's apps must look exactly like
// client ids that do not exist, whatever else the request carries.
const OWN_ORG = '64b000000000000000000b0b'
const FOREIGN_ORG = '64a000000000000000000a0a'
const OWN_CB = 'https://own.example.com/cb'
const FOREIGN_CB = 'https://foreign.example.com/cb'

function app(fields: Partial<OAuthAppDto>): OAuthAppDto {
  return {
    _id: randomUUID(),
    slug: 'x',
    name: 'App',
    description: 'An app',
    clientSecretEncrypted: 'enc',
    redirectUris: [],
    allowedGrantTypes: ['authorization_code'],
    allowedScopes: ['org:read'],
    status: OAuthAppStatus.ACTIVE,
    isConfidential: true,
    createdBy: '64c000000000000000000c0c',
    isDeleted: false,
    ...fields,
  } as unknown as OAuthAppDto
}

const APPS: Record<string, OAuthAppDto> = {
  'own-client': app({ clientId: 'own-client', orgId: OWN_ORG, redirectUris: [OWN_CB] }),
  'foreign-client': app({ clientId: 'foreign-client', orgId: FOREIGN_ORG, redirectUris: [FOREIGN_CB] }),
  'foreign-public': app({
    clientId: 'foreign-public', orgId: FOREIGN_ORG, redirectUris: [FOREIGN_CB], isConfidential: false,
  }),
  'foreign-suspended': app({
    clientId: 'foreign-suspended', orgId: FOREIGN_ORG, redirectUris: [FOREIGN_CB], status: OAuthAppStatus.SUSPENDED,
  }),
  'foreign-revoked': app({
    clientId: 'foreign-revoked', orgId: FOREIGN_ORG, redirectUris: [FOREIGN_CB], status: OAuthAppStatus.REVOKED,
  }),
  'foreign-deleted': app({
    clientId: 'foreign-deleted', orgId: FOREIGN_ORG, redirectUris: [FOREIGN_CB], isDeleted: true,
  }),
}

// Only the lookups the authorize endpoints make; a deleted app is not live.
const fakeRepo = {
  findLiveByClientId: async (clientId: string) => {
    const found = APPS[clientId]
    return found && !found.isDeleted ? found : null
  },
} as unknown as OAuthAppRepository

type Caller = { userId: string; orgId: string; email: string; fullName?: string }
const CALLER: Caller = { userId: '64d000000000000000000d0d', orgId: OWN_ORG, email: 'b.m1@example.com' }

type Answer = { status: number | undefined; body: unknown; forwarded: unknown }

// The session middleware binds the signed-in person's org; nothing is bound without one.
function asCaller<T>(user: Caller | null, fn: () => T): T {
  if (!user?.orgId) return fn()
  return runWithOrgContext(makeOrgContext({ orgId: user.orgId, userId: user.userId, kind: 'user', source: 'test' }), fn)
}

describe('OAuth authorize: another workspace\'s client answers as an unknown client', () => {
  let controller: OAuthProviderController
  let generateCode: sinon.SinonStub
  let logger: ReturnType<typeof createMockLogger>

  beforeEach(() => {
    setOAuthAppRepository(fakeRepo)
    // The consent page names the caller's own workspace and the app's registrant.
    setOrgRepository({ getNames: async () => ({ registeredName: 'Own Inc.' }) } as unknown as OrgRepository)
    setUserRepository({ listNamesByIds: async () => [] } as unknown as UserRepository)
    logger = createMockLogger()
    const scopes = new ScopeValidatorService()
    const appService = new OAuthAppService(logger, {} as any, scopes, {} as any)
    const dcr = new OAuthDcrService(logger, appService, scopes, {} as any)
    generateCode = sinon.stub().resolves('code-1')
    controller = new OAuthProviderController(
      logger,
      appService,
      { audienceFor: sinon.stub().returns(undefined) } as any,
      { generateCode } as any,
      scopes,
      dcr,
      {} as any,
      {} as any,
      {} as any,
    )
  })

  afterEach(() => {
    setOAuthAppRepository(undefined)
    setOrgRepository(undefined)
    setUserRepository(undefined)
    setWorkspaceMismatchDetails(async () => null)
    sinon.restore()
  })

  // `null` is a request with no signed-in person (a default parameter would replace `undefined`).
  async function authorize(clientId: string, redirectUri: string, user: Caller | null = CALLER): Promise<Answer> {
    let status: number | undefined
    let body: unknown
    let forwarded: unknown
    const res = {
      status(code: number) { status = code; return res },
      json(b: unknown) { body = b; return res },
    }
    const req = {
      query: {
        client_id: clientId, redirect_uri: redirectUri, response_type: 'code', scope: 'org:read', state: 's',
        code_challenge: 'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM', code_challenge_method: 'S256',
      },
      user: user ?? undefined,
    }
    await asCaller(user, () => controller.authorize(req as any, res as any, (e?: unknown) => { forwarded = e }))
    return { status, body, forwarded }
  }

  async function consent(clientId: string, redirectUri: string, user: Caller | null = CALLER): Promise<Answer> {
    let status: number | undefined
    let body: unknown
    let forwarded: unknown
    const res = {
      status(code: number) { status = code; return res },
      json(b: unknown) { body = b; return res },
    }
    const req = {
      body: {
        client_id: clientId, redirect_uri: redirectUri, scope: 'org:read', state: 's', consent: 'granted',
        code_challenge: 'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM', code_challenge_method: 'S256',
      },
      user: user ?? undefined,
    }
    await asCaller(user, () => controller.authorizeConsent(req as any, res as any, (e?: unknown) => { forwarded = e }))
    return { status, body, forwarded }
  }

  /** What the caller can observe: status, body and the error handed to the error middleware. */
  function observed(a: Answer) {
    const err = a.forwarded as { name?: string; message?: string; code?: string; statusCode?: number; metadata?: unknown } | undefined
    return {
      status: a.status,
      body: a.body,
      error: err && { name: err.name, message: err.message, code: err.code, statusCode: err.statusCode, metadata: err.metadata },
    }
  }

  function expectNoForeignTrace(a: Answer) {
    const text = JSON.stringify(observed(a))
    expect(text).to.not.include(FOREIGN_ORG)
    expect(text).to.not.include('workspace')
    expect(text).to.not.include('suspended')
    expect(text).to.not.include('revoked')
    expect(text).to.not.include('redirect_uri')
  }

  describe('GET /authorize', () => {
    let unknown: Answer
    beforeEach(async () => {
      unknown = await authorize('no-such-client', FOREIGN_CB)
    })

    it('answers an unknown client with 400 invalid_client', () => {
      expect(unknown.status).to.equal(400)
      expect(unknown.body).to.deep.equal({ error: 'invalid_client', error_description: 'Invalid client_id' })
    })

    for (const [label, clientId, redirectUri] of [
      ['another workspace\'s client with its registered redirect_uri', 'foreign-client', FOREIGN_CB],
      ['another workspace\'s client with a redirect_uri it never registered', 'foreign-client', 'https://evil.example.com/cb'],
      ['another workspace\'s client with a script redirect_uri', 'foreign-client', 'javascript:alert(1)'],
      ['another workspace\'s public client', 'foreign-public', FOREIGN_CB],
      ['another workspace\'s suspended client', 'foreign-suspended', FOREIGN_CB],
      ['another workspace\'s revoked client', 'foreign-revoked', FOREIGN_CB],
      ['another workspace\'s deleted client', 'foreign-deleted', FOREIGN_CB],
      ['a guessed client id', randomUUID(), FOREIGN_CB],
    ] as const) {
      it(`answers ${label} exactly as an unknown client`, async () => {
        const answer = await authorize(clientId, redirectUri)
        expect(observed(answer)).to.deep.equal(observed(unknown))
        expectNoForeignTrace(answer)
      })
    }

    it('answers a caller with no workspace as an unknown client, even for a real client', async () => {
      const answer = await authorize('own-client', OWN_CB, { ...CALLER, orgId: '' })
      expect(observed(answer)).to.deep.equal(observed(unknown))
    })

    it('answers a request with no signed-in person as an unknown client', async () => {
      const answer = await authorize('foreign-client', FOREIGN_CB, null)
      expect(observed(answer)).to.deep.equal(observed(unknown))
      expectNoForeignTrace(answer)
    })

    it('still shows the consent page for the caller\'s own client', async () => {
      const answer = await authorize('own-client', OWN_CB)
      expect((answer.body as { requiresConsent?: boolean }).requiresConsent).to.equal(true)
    })

    it('still refuses an unregistered redirect_uri for the caller\'s own client', async () => {
      const answer = await authorize('own-client', 'https://evil.example.com/cb')
      expect(answer.status).to.equal(400)
      expect((answer.body as { error: string }).error).to.equal('invalid_request')
    })

    it('gives a build hook the caller, and adds its fields only when it returns some', async () => {
      const seen: Array<{ appOrg: string; caller: Caller }> = []
      setWorkspaceMismatchDetails(async (a, caller) => {
        seen.push({ appOrg: a.orgId, caller })
        return caller.email === 'member-of-both@example.com' ? { org_id: a.orgId } : null
      })

      const outsider = await authorize('foreign-client', FOREIGN_CB)
      expect(observed(outsider)).to.deep.equal(observed(unknown))
      expectNoForeignTrace(outsider)

      const member = await authorize('foreign-client', FOREIGN_CB, { ...CALLER, email: 'member-of-both@example.com' })
      expect(member.status).to.equal(403)
      expect(member.body).to.include({ error: 'access_denied', org_id: FOREIGN_ORG })

      expect(logger.debug.calledWith('oauth.request.refused', { code: 'access_denied' })).to.equal(true)
      expect(seen.map((s) => s.appOrg)).to.deep.equal([FOREIGN_ORG, FOREIGN_ORG])
      expect(seen[0]?.caller.email).to.equal(CALLER.email)
    })

    it('never asks the hook about an unknown, inactive or own client', async () => {
      const hook = sinon.stub().resolves({ org_id: 'leak' })
      setWorkspaceMismatchDetails(hook)
      for (const id of ['no-such-client', 'foreign-suspended', 'foreign-deleted']) {
        expect(observed(await authorize(id, FOREIGN_CB))).to.deep.equal(observed(unknown))
      }
      await authorize('own-client', OWN_CB)
      expect(hook.called).to.equal(false)
    })

    it('answers as an unknown client when the hook fails', async () => {
      setWorkspaceMismatchDetails(async () => { throw new Error(`lookup failed for ${FOREIGN_ORG}`) })
      const answer = await authorize('foreign-client', FOREIGN_CB)
      expect(observed(answer)).to.deep.equal(observed(unknown))
      expectNoForeignTrace(answer)
    })
  })

  describe('POST /authorize (consent)', () => {
    let unknown: Answer
    beforeEach(async () => {
      unknown = await consent('no-such-client', FOREIGN_CB)
    })

    it('refuses an unknown client with invalid_client', () => {
      expect((unknown.forwarded as Error).message).to.equal('Invalid client_id')
      expect((unknown.forwarded as { code?: string }).code).to.equal('OAUTH_INVALID_CLIENT')
    })

    for (const [label, clientId, redirectUri] of [
      ['another workspace\'s client', 'foreign-client', FOREIGN_CB],
      ['another workspace\'s client with an unregistered redirect_uri', 'foreign-client', 'https://evil.example.com/cb'],
      ['another workspace\'s suspended client', 'foreign-suspended', FOREIGN_CB],
      ['another workspace\'s deleted client', 'foreign-deleted', FOREIGN_CB],
      ['a guessed client id', randomUUID(), FOREIGN_CB],
    ] as const) {
      it(`refuses ${label} exactly as an unknown client and issues no code`, async () => {
        const answer = await consent(clientId, redirectUri)
        expect(observed(answer)).to.deep.equal(observed(unknown))
        expectNoForeignTrace(answer)
        expect(generateCode.called).to.equal(false)
      })
    }

    it('refuses a request with no signed-in person as an unknown client and issues no code', async () => {
      const answer = await consent('own-client', OWN_CB, null)
      expect(observed(answer)).to.deep.equal(observed(unknown))
      expect(generateCode.called).to.equal(false)
    })

    it('refuses a caller with no workspace as an unknown client and issues no code', async () => {
      const answer = await consent('own-client', OWN_CB, { ...CALLER, orgId: '' })
      expect(observed(answer)).to.deep.equal(observed(unknown))
      expect(generateCode.called).to.equal(false)
    })

    it('still issues a code for the caller\'s own client', async () => {
      const answer = await consent('own-client', OWN_CB)
      expect((answer.body as { redirectUrl?: string }).redirectUrl).to.include('code=code-1')
      expect(generateCode.calledOnce).to.equal(true)
      expect(generateCode.firstCall.args[2]).to.equal(OWN_ORG)
    })
  })
})
