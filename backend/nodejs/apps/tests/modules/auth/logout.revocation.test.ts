import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import jwt from 'jsonwebtoken'
import { AuthMiddleware } from '../../../src/libs/middlewares/auth.middleware'
import { UnauthorizedError } from '../../../src/libs/errors/http.errors'
import { UserActivities } from '../../../src/modules/auth/schema/userActivities.schema'
import { Users } from '../../../src/modules/user_management/schema/users.schema'
import { UserAccountController } from '../../../src/modules/auth/controller/userAccount.controller'
import { authJwtGenerator, refreshTokenJwtGenerator } from '../../../src/libs/utils/createJwt'
import { deriveUserActionSecret } from '../../../src/libs/utils/jwtKeys'
import { setOrgRepository } from '../../../src/libs/repositories/org'
import { userActivitiesType } from '../../../src/libs/utils/userActivities.utils'
import { sessionNow, setSessionClockSource, syncSessionClock } from '../../../src/libs/utils/session-clock'
import { asRequestUser } from '../../helpers/request-org-context'

// After a sign-out, or anything else that ends a session, every token of that session is refused at once: the access
// token, the refresh token, and any token minted from them while the sign-out was happening. A session ends when an
// ending event has a time at or after the session's start; no event has an allowance and no later event undoes it.

const SECRET = 'logout-revocation-secret'
const ORG = 'org1'
const ORG_OTHER = 'org2'

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))

// A session starts and ends on the shared session clock, so the rows this test stores are stamped on it too, and the
// clock is measured before each test: left to measure itself on first use, its offset arrives between the sign-out and
// the sign-in, and under load it is several milliseconds behind, which put the sign-in before the sign-out.
const waitUntilAfter = async (ms: number): Promise<void> => {
  while (sessionNow() <= ms) await sleep(1)
}

function query(value: unknown) {
  const q: any = { select: sinon.stub(), sort: sinon.stub(), lean: sinon.stub(), exec: sinon.stub().resolves(value) }
  q.select.returns(q)
  q.sort.returns(q)
  q.lean.returns(q)
  return q
}

describe('a sign-out, or any other ending of a session, revokes it at once', () => {
  // The activity store every instance shares: what is written is what the next request reads.
  let store: Array<Record<string, any>>
  let orgActive: boolean
  let middleware: AuthMiddleware
  let controller: any

  const access = (userId: string, orgId = ORG) =>
    authJwtGenerator(SECRET, `${userId}@x.test`, userId, orgId, 'Name', 'individual', 'member')
  const refresh = (userId: string, orgId = ORG) => refreshTokenJwtGenerator(userId, orgId, SECRET)
  const record = (userId: string, activityType: string, orgId = ORG) => {
    store.push({ userId, orgId, activityType, createdAt: new Date(sessionNow()) })
  }

  async function authenticate(token: string): Promise<Error | undefined> {
    const req: any = { headers: { authorization: `Bearer ${token}` }, path: '/x', method: 'GET', ip: '1.1.1.1', get: sinon.stub() }
    const next = sinon.stub()
    await middleware.authenticate(req, {} as any, next)
    return next.firstCall.args[0]
  }

  async function signOut(userId: string, orgId = ORG) {
    const res: any = { status: sinon.stub().returnsThis(), end: sinon.stub().returnsThis(), locals: {} }
    const next = sinon.stub()
    await controller.logoutSession({ user: { userId, orgId }, ip: '1.1.1.1', headers: {} }, res, next)
    expect(next.called, 'logoutSession failed').to.equal(false)
    expect(res.status.calledWith(200)).to.equal(true)
  }

  const refreshRefusal = async (token: string) => {
    const claims = jwt.verify(token, deriveUserActionSecret(SECRET)) as any
    try {
      await controller.refuseIfSessionEnded(claims.userId, claims.orgId, claims.sst)
      return undefined
    } catch (error) {
      return error as Error
    }
  }

  beforeEach(async () => {
    setSessionClockSource(async () => Date.now())
    await syncSessionClock()
    store = []
    orgActive = true
    setOrgRepository({ isActive: async () => orgActive } as never)
    sinon.stub(UserActivities, 'create').callsFake((async (entry: any) => {
      store.push({ ...entry, createdAt: new Date(sessionNow()) })
      return {}
    }) as never)
    sinon.stub(UserActivities, 'findOne').callsFake(((filter: any) => {
      const rows = store
        .filter((r) => String(r.userId) === String(filter.userId) && String(r.orgId) === String(filter.orgId))
        .filter((r) => filter.activityType.$in.includes(r.activityType))
      return query(rows.length ? rows[rows.length - 1] : null)
    }) as never)
    sinon.stub(Users, 'findOne').callsFake((() => query({ _id: 'u', isDisabled: false })) as never)
    const tokenService: any = { verifyToken: async (token: string) => jwt.verify(token, SECRET) }
    middleware = new AuthMiddleware({ debug() {}, info() {}, warn() {}, error() {} } as never, tokenService, (() => null) as never)
    controller = Object.create(UserAccountController.prototype)
    controller.sessions = { endSignedOut: async () => 0 }
  })

  afterEach(() => {
    sinon.restore()
    setOrgRepository()
    setSessionClockSource(async () => Date.now())
  })

  it('refuses the access token straight after the sign-out, however soon after it was issued', async () => {
    const token = access('u1')
    expect(await authenticate(token)).to.equal(undefined)
    await signOut('u1')
    const refused = await authenticate(token)
    expect(refused).to.be.instanceOf(UnauthorizedError)
    expect(refused?.message).to.equal('Session expired, please login again')
  })

  it('refuses the refresh token straight after the sign-out', async () => {
    const token = refresh('u1')
    expect(await refreshRefusal(token)).to.equal(undefined)
    await signOut('u1')
    expect(await refreshRefusal(token)).to.be.instanceOf(UnauthorizedError)
  })

  it('refuses both when the sign-out came a second or more later', async () => {
    const a = access('u1')
    const r = refresh('u1')
    await sleep(1100)
    await signOut('u1')
    expect(await authenticate(a)).to.be.instanceOf(UnauthorizedError)
    expect(await refreshRefusal(r)).to.be.instanceOf(UnauthorizedError)
  })

  it('accepts a sign-in made after the sign-out, in the same second', async () => {
    await signOut('u1')
    await waitUntilAfter((store[store.length - 1]?.createdAt as Date).getTime())
    expect(await authenticate(access('u1'))).to.equal(undefined)
    expect(await refreshRefusal(refresh('u1'))).to.equal(undefined)
  })

  it('refuses a token minted from the old session while the sign-out was landing: it keeps the start of its session', async () => {
    const old = refresh('u1')
    const sessionStart = (jwt.decode(old) as any).sst
    await sleep(3)
    await signOut('u1')
    await sleep(3)
    // A refresh that was in flight passed its checks before the sign-out and mints afterwards: the token is new, its session is not.
    const minted = jwt.sign(
      { userId: 'u1', orgId: ORG, email: 'u1@x.test', role: 'member', sst: sessionStart },
      SECRET,
      { expiresIn: '1h' },
    )
    expect(await authenticate(minted)).to.be.instanceOf(UnauthorizedError)
  })

  it('is not undone by a role change, a lock or a password change recorded after it', async () => {
    for (const later of [userActivitiesType.ROLE_CHANGED, userActivitiesType.ACCOUNT_BLOCKED, userActivitiesType.PASSWORD_CHANGED]) {
      store.length = 0
      const a = access('u1')
      const r = refresh('u1')
      await sleep(2)
      await signOut('u1')
      record('u1', later)
      expect(await authenticate(a), `access after ${later}`).to.be.instanceOf(UnauthorizedError)
      expect(await refreshRefusal(r), `refresh after ${later}`).to.be.instanceOf(UnauthorizedError)
    }
  })

  it('ends a session at once for every kind of event, with no allowance for a token issued a moment before it', async () => {
    for (const type of [
      userActivitiesType.PASSWORD_CHANGED,
      userActivitiesType.ROLE_CHANGED,
      userActivitiesType.ACCOUNT_BLOCKED,
      userActivitiesType.ACCOUNT_DELETED,
      userActivitiesType.ACCOUNT_RESTORED,
    ]) {
      store.length = 0
      const a = access('u1')
      record('u1', type)
      expect(await authenticate(a), type).to.be.instanceOf(UnauthorizedError)
      await sleep(3)
      expect(await authenticate(access('u1')), `${type}: signed in afresh`).to.equal(undefined)
    }
  })

  it("refuses a demoted admin's token even when it was issued less than a second before the demotion", async () => {
    const adminToken = authJwtGenerator(SECRET, 'a@x.test', 'u9', ORG, 'Admin', 'individual', 'admin')
    expect(await authenticate(adminToken)).to.equal(undefined)
    record('u9', userActivitiesType.ROLE_CHANGED)
    expect(await authenticate(adminToken)).to.be.instanceOf(UnauthorizedError)
  })

  it('leaves another user, and the same user id in another organisation, signed in', async () => {
    const other = access('u2')
    const otherOrg = access('u1', ORG_OTHER)
    const otherRefresh = refresh('u2')
    await signOut('u1')
    expect(await authenticate(other)).to.equal(undefined)
    expect(await authenticate(otherOrg)).to.equal(undefined)
    expect(await refreshRefusal(otherRefresh)).to.equal(undefined)
  })

  it('ends every session of the account that signed out, wherever it was started (account-wide by design)', async () => {
    const laptop = access('u1')
    const phone = access('u1')
    await signOut('u1')
    expect(await authenticate(laptop)).to.be.instanceOf(UnauthorizedError)
    expect(await authenticate(phone)).to.be.instanceOf(UnauthorizedError)
  })

  it('is decided from the shared activity store, so another instance refuses it too', async () => {
    const token = access('u1')
    const second = new AuthMiddleware(
      { debug() {}, info() {}, warn() {}, error() {} } as never,
      { verifyToken: async (t: string) => jwt.verify(t, SECRET) } as never,
      (() => null) as never,
    )
    await signOut('u1') // this instance writes the sign-out
    const req: any = { headers: { authorization: `Bearer ${token}` }, path: '/x', method: 'GET', ip: '1.1.1.1', get: sinon.stub() }
    const next = sinon.stub()
    await second.authenticate(req, {} as any, next) // another instance reads it
    expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError)
  })

  it('refuses a token that does not say when its session began, even when nothing has ended it', async () => {
    const legacy = jwt.sign({ userId: 'u1', orgId: ORG, email: 'u1@x.test', role: 'member' }, SECRET, { expiresIn: '1h' })
    expect(await authenticate(legacy)).to.be.instanceOf(UnauthorizedError)
    const legacyRefresh = jwt.sign({ userId: 'u1', orgId: ORG }, deriveUserActionSecret(SECRET), { expiresIn: '1h' })
    expect(await refreshRefusal(legacyRefresh)).to.be.instanceOf(UnauthorizedError)
  })

  it('refuses every token of an organisation that was removed, at once', async () => {
    const token = access('u1')
    expect(await authenticate(token)).to.equal(undefined)
    orgActive = false
    const refused = await authenticate(token)
    expect(refused).to.be.instanceOf(UnauthorizedError)
    expect(refused?.message).to.equal('Organization not found or has been removed')
  })

  it('does not read the session activities for an OAuth or personal access token (separate credentials)', async () => {
    const oauth: any = { verifyAccessToken: sinon.stub().resolves({ userId: 'u1', orgId: ORG, client_id: 'c', scope: 'user:read' }) }
    const withOauth = new AuthMiddleware(
      { debug() {}, info() {}, warn() {}, error() {} } as never,
      { verifyToken: sinon.stub() } as never,
      (() => oauth) as never,
    )
    await signOut('u1')
    ;(UserActivities.findOne as sinon.SinonStub).resetHistory()
    sinon.stub(jwt, 'decode').returns({ tokenType: 'oauth', client_id: 'c', iss: 'https://example.com' })
    const req: any = { headers: { authorization: 'Bearer oauth-token' }, path: '/x', method: 'GET', ip: '1.1.1.1', get: sinon.stub() }
    const next = sinon.stub()
    await withOauth.authenticate(req, {} as any, next)
    expect(next.firstCall.args[0], 'an OAuth token must survive the user signing out').to.equal(undefined)
    expect((UserActivities.findOne as sinon.SinonStub).called).to.equal(false)
  })
})

// A person who changes their own password gets a new session in the answer. That is right only when nothing else ended the
// old one meanwhile: a sign-out that lands during the change must not be outlived by the token minted after it.
describe('a password change does not mint a session over a sign-out that landed during it', () => {
  const STARTED = 1_800_000_000_000
  let rows: Array<Record<string, any>>
  let controller: any

  beforeEach(() => {
    rows = []
    sinon.stub(UserActivities, 'find').callsFake((() => {
      const q: any = { select: sinon.stub(), sort: sinon.stub(), lean: sinon.stub(), exec: sinon.stub().resolves(rows) }
      q.select.returns(q)
      q.sort.returns(q)
      q.lean.returns(q)
      return q
    }) as never)
    controller = Object.create(UserAccountController.prototype)
  })
  afterEach(() => sinon.restore())

  const row = (activityType: string, userId = 'u1', orgId = ORG) => ({ userId, orgId, activityType, createdAt: new Date(STARTED + 100) })
  // As the password-change route runs it: in the org of the signed-in request.
  const check = (sst: number | undefined = STARTED) =>
    asRequestUser({ orgId: ORG }, () => controller.refuseIfSessionEndedBesidesOwnPasswordChange('u1', ORG, sst)).then(() => undefined, (e: Error) => e)

  it('accepts when the only thing that ended the session is the change itself', async () => {
    rows = [row(userActivitiesType.PASSWORD_CHANGED)]
    expect(await check()).to.equal(undefined)
  })

  it('refuses when a sign-out landed as well', async () => {
    rows = [row(userActivitiesType.PASSWORD_CHANGED), row(userActivitiesType.LOGOUT)]
    expect(await check()).to.be.instanceOf(UnauthorizedError)
  })

  for (const type of [userActivitiesType.ROLE_CHANGED, userActivitiesType.ACCOUNT_BLOCKED, userActivitiesType.ACCOUNT_DELETED]) {
    it(`refuses when a ${type} landed as well`, async () => {
      rows = [row(userActivitiesType.PASSWORD_CHANGED), row(type)]
      expect(await check()).to.be.instanceOf(UnauthorizedError)
    })
  }

  it('refuses when a second password change landed as well', async () => {
    rows = [row(userActivitiesType.PASSWORD_CHANGED), row(userActivitiesType.PASSWORD_CHANGED)]
    expect(await check()).to.be.instanceOf(UnauthorizedError)
  })

  it('refuses a session that does not say when it began', async () => {
    rows = [row(userActivitiesType.PASSWORD_CHANGED)]
    expect(await check(Number.NaN)).to.be.instanceOf(UnauthorizedError)
  })

  it("does not count another person's or another organisation's events", async () => {
    rows = [row(userActivitiesType.PASSWORD_CHANGED), row(userActivitiesType.LOGOUT, 'u2'), row(userActivitiesType.LOGOUT, 'u1', ORG_OTHER)]
    expect(await check()).to.equal(undefined)
  })
})
